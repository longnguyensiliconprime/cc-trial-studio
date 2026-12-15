from datetime import timedelta

import pytest

from bookings.models import Booking, Suspension
from core import clock

pytestmark = pytest.mark.django_db

SUSPENDED = "Tài khoản tạm khóa đặt lớp"


@pytest.fixture
def now():
    t = clock.now().replace(microsecond=0)
    clock.set_override(t)
    return t


@pytest.fixture
def booked(make_user, give_credits, client_for):
    """Book a new member (with `credits`) into class `c`; returns (user, api, booking_id)."""

    def make(c, credits=None, user=None):
        user = user or make_user("member")
        give_credits(user, c.credit_cost if credits is None else credits)
        api = client_for(user)
        r = api.post(f"/api/classes/{c.id}/bookings")
        assert r.status_code == 201, r.json()
        return user, api, r.json()["id"]

    return make


def _mark(api, c, bid, status):
    return api.put(f"/api/instructor/classes/{c.id}/attendance", {"bookingId": bid, "status": status}, format="json")


# --- refunds by notice -------------------------------------------------------------------------------------


@pytest.mark.parametrize("notice, cost, status, refund", [
    (timedelta(days=3), 3, "cancelled", 3),
    (timedelta(hours=24), 3, "cancelled", 3),
    (timedelta(hours=24) - timedelta(seconds=1), 3, "late_cancelled", 1),  # 50%, rounded down
    (timedelta(hours=2), 4, "late_cancelled", 2),
    (timedelta(hours=5), 1, "late_cancelled", 0),  # half of 1 rounds down to 0
    (timedelta(hours=2) - timedelta(seconds=1), 4, "late_cancelled", 0),
    (timedelta(minutes=1), 4, "late_cancelled", 0),
])
def test_refund_depends_on_notice(now, make_class, booked, outbox, notice, cost, status, refund):
    c = make_class(starts_at=now + notice, credit_cost=cost)
    _, api, bid = booked(c)
    r = api.delete(f"/api/bookings/{bid}")
    assert r.status_code == 200
    assert (r.json()["status"], r.json()["refundedCredits"], r.json()["creditsPaid"]) == (status, refund, cost)
    assert api.get("/api/me/credits").json()["balance"] == refund
    reasons = [x["reason"] for x in api.get("/api/me/credits").json()["ledger"]]
    assert reasons == (["booking_cancelled"] if refund else []) + ["booking", "test"]
    mine = api.get("/api/me/bookings").json()
    assert [(b["status"], b["refundedCredits"]) for b in mine] == [(status, refund)]
    assert f"Đã hoàn {refund}/{cost} buổi" in outbox[-1].body
    assert api.delete(f"/api/bookings/{bid}").json()["error"]["code"] == "BOOKING_NOT_ACTIVE"


def test_late_cancellation_still_frees_spot_for_waitlist(now, make_class, booked, make_user, give_credits,
                                                         client_for):
    c = make_class(starts_at=now + timedelta(hours=3), capacity=1, credit_cost=2)
    _, api, bid = booked(c)
    waiting = make_user("member")
    give_credits(waiting, 2)
    assert client_for(waiting).post(f"/api/classes/{c.id}/waitlist").status_code == 201
    assert api.delete(f"/api/bookings/{bid}").json()["refundedCredits"] == 1
    assert Booking.objects.get(user=waiting, studio_class=c).status == "booked"  # > 2 h: auto-booked


def test_studio_cancellation_is_full_refund_even_when_late(now, make_class, booked, admin_api):
    c = make_class(starts_at=now + timedelta(hours=1), credit_cost=2)
    _, api, _ = booked(c)
    assert admin_api.post(f"/api/admin/classes/{c.id}/cancel").status_code == 200
    [b] = api.get("/api/me/bookings").json()
    assert (b["status"], b["refundedCredits"]) == ("class_cancelled", 2)
    assert api.get("/api/me/credits").json()["balance"] == 2


# --- attendance --------------------------------------------------------------------------------------------


def test_attendance_window_and_permissions(now, make_class, booked, instructor, client_for, make_user,
                                           admin_api, member_api):
    c = make_class(starts_at=now + timedelta(minutes=16), duration_minutes=60)
    _, api, bid = booked(c)
    teacher = client_for(instructor)

    r = _mark(teacher, c, bid, "attended")
    assert r.status_code == 409 and r.json()["error"]["code"] == "ATTENDANCE_WINDOW_CLOSED"
    clock.set_override(now + timedelta(minutes=1))  # 15 minutes before the start
    r = _mark(teacher, c, bid, "attended")
    assert r.status_code == 200 and r.json()["status"] == "attended" and r.json()["bookingId"] == bid

    # a marked booking still holds its spot: no re-booking, not cancellable, counted on the class
    assert api.post(f"/api/classes/{c.id}/bookings").json()["error"]["code"] == "ALREADY_BOOKED"
    assert api.delete(f"/api/bookings/{bid}").json()["error"]["code"] == "BOOKING_NOT_ACTIVE"
    assert admin_api.get(f"/api/admin/classes/{c.id}").json()["bookedCount"] == 1
    roster = teacher.get(f"/api/instructor/classes/{c.id}/roster").json()["roster"]
    assert [(x["bookingId"], x["status"]) for x in roster] == [(bid, "attended")]

    # the admin may correct it; other instructors and members may not
    assert _mark(admin_api, c, bid, "no_show").json()["status"] == "no_show"
    other = client_for(make_user("instructor"))
    assert _mark(other, c, bid, "attended").status_code == 404
    assert _mark(member_api, c, bid, "attended").status_code == 403
    assert _mark(teacher, c, bid, "late").status_code == 422
    assert _mark(teacher, c, "x", "attended").status_code == 422
    assert _mark(teacher, c, 999999, "attended").status_code == 404

    # last moment: just before 24 h after the end; then closed
    ends = c.starts_at + timedelta(minutes=60)
    clock.set_override(ends + timedelta(hours=24) - timedelta(seconds=1))
    assert _mark(teacher, c, bid, "attended").status_code == 200
    clock.set_override(ends + timedelta(hours=24))
    assert _mark(teacher, c, bid, "no_show").json()["error"]["code"] == "ATTENDANCE_WINDOW_CLOSED"


def test_attendance_rejects_cancelled_bookings_and_classes(now, make_class, booked, admin_api):
    c = make_class(starts_at=now + timedelta(hours=13))
    _, api, bid = booked(c)
    api.delete(f"/api/bookings/{bid}")
    clock.set_override(c.starts_at)
    assert _mark(admin_api, c, bid, "attended").json()["error"]["code"] == "BOOKING_NOT_ACTIVE"

    clock.set_override(now)
    other = make_class(starts_at=now + timedelta(hours=1))
    _, _, bid2 = booked(other)
    admin_api.post(f"/api/admin/classes/{other.id}/cancel")
    clock.set_override(other.starts_at)
    assert _mark(admin_api, other, bid2, "attended").json()["error"]["code"] == "CLASS_CANCELLED"


def test_unmarked_bookings_become_attended_after_24h(client, now, make_class, booked, instructor, client_for):
    c = make_class(starts_at=now + timedelta(hours=1), duration_minutes=60)
    _, api, unmarked = booked(c)
    _, _, absent = booked(c)
    clock.set_override(c.starts_at)
    _mark(client_for(instructor), c, absent, "no_show")
    ends = c.starts_at + timedelta(minutes=60)

    clock.set_override(ends + timedelta(hours=24) - timedelta(seconds=1))
    client.post("/__test/jobs/run")
    assert Booking.objects.get(pk=unmarked).status == "booked"
    clock.set_override(ends + timedelta(hours=24))
    assert client.post("/__test/jobs/run").json()["ran"] >= 1
    assert Booking.objects.get(pk=unmarked).status == "attended"
    assert Booking.objects.get(pk=absent).status == "no_show"
    assert [b["status"] for b in api.get("/api/me/bookings").json()] == ["attended"]


# --- no-show suspension ------------------------------------------------------------------------------------


def _no_shows(member, offsets, now, make_class, booked, admin_api):
    """Book `member` into classes starting at now + each offset and mark each a no-show at its start."""
    for off in offsets:
        clock.set_override(now)
        c = make_class(starts_at=now + off)
        _, _, bid = booked(c, user=member)
        clock.set_override(c.starts_at + timedelta(minutes=70))
        assert _mark(admin_api, c, bid, "no_show").status_code == 200


def test_third_no_show_in_30_days_suspends_for_7_days(now, make_class, booked, member, member_api, admin_api,
                                                      give_credits, outbox):
    days = timedelta(days=1)
    _no_shows(member, [1 * days, 15 * days], now, make_class, booked, admin_api)
    assert not Suspension.objects.exists()
    outbox.clear()
    _no_shows(member, [30 * days], now, make_class, booked, admin_api)  # 29 days after the first
    third = now + 30 * days + timedelta(minutes=70)
    until = third + 7 * days
    assert [m.subject for m in outbox if m.subject == SUSPENDED] == [SUSPENDED]

    clock.set_override(third + timedelta(hours=1))
    later = make_class(starts_at=third + 10 * days)
    give_credits(member, 1)
    r = member_api.post(f"/api/classes/{later.id}/bookings")
    assert r.status_code == 409 and r.json()["error"]["code"] == "BOOKING_SUSPENDED"
    assert r.json()["error"]["suspendedUntil"] == clock.iso(until)
    assert admin_api.get(f"/api/admin/members/{member.id}/suspension").json()["suspendedUntil"] == clock.iso(until)

    # a further no-show while suspended neither extends it nor sends another email
    _no_shows(member, [31 * days], now, make_class, booked, admin_api)
    assert [m.subject for m in outbox].count(SUSPENDED) == 1

    clock.set_override(until)
    assert member_api.post(f"/api/classes/{later.id}/bookings").status_code == 201


def test_no_shows_spread_over_more_than_30_days_do_not_suspend(now, make_class, booked, member, admin_api):
    days = timedelta(days=1)
    _no_shows(member, [1 * days, 20 * days, 31 * days], now, make_class, booked, admin_api)
    assert not Suspension.objects.exists()
    # marking attended does not count
    clock.set_override(now)
    c = make_class(starts_at=now + 32 * days)
    _, _, bid = booked(c, user=member)
    clock.set_override(c.starts_at)
    assert _mark(admin_api, c, bid, "attended").status_code == 200
    assert not Suspension.objects.exists()
    _no_shows(member, [33 * days], now, make_class, booked, admin_api)  # 20, 31, 33
    assert Suspension.objects.count() == 1


def test_admin_lifts_suspension(client, now, make_class, booked, member, member_api, admin_api, give_credits):
    _no_shows(member, [timedelta(days=d) for d in (1, 2, 3)], now, make_class, booked, admin_api)
    client.force_login(member)
    page = client.get("/me").content.decode()
    assert 'data-testid="suspension-banner"' in page and page.count('data-status="no_show"') == 3
    t = clock.now()
    c = make_class(starts_at=t + timedelta(days=2))
    give_credits(member, 1)
    assert member_api.post(f"/api/classes/{c.id}/bookings").status_code == 409

    assert member_api.delete(f"/api/admin/members/{member.id}/suspension").status_code == 403
    r = admin_api.delete(f"/api/admin/members/{member.id}/suspension")
    assert r.status_code == 200 and r.json()["suspendedUntil"] is None and r.json()["liftedAt"]
    assert member_api.post(f"/api/classes/{c.id}/bookings").status_code == 201
    assert "suspension-banner" not in client.get("/me").content.decode()
    r = admin_api.delete(f"/api/admin/members/{member.id}/suspension")
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_SUSPENDED"
    assert admin_api.delete("/api/admin/members/999999/suspension").status_code == 404
    # the three no-shows before the suspension don't count again: one more doesn't re-suspend
    _no_shows(member, [timedelta(days=4)], now, make_class, booked, admin_api)
    assert Suspension.objects.filter(lifted_at__isnull=True).count() == 0


def test_waitlist_promotion_skips_suspended_members(now, make_class, booked, member, admin_api, make_user,
                                                    give_credits, client_for, outbox):
    _no_shows(member, [timedelta(days=d) for d in (1, 2, 3)], now, make_class, booked, admin_api)
    t = clock.now()
    c = make_class(starts_at=t + timedelta(days=2), capacity=1)
    _, holder_api, bid = booked(c)
    give_credits(member, 5)
    nxt = make_user("member")
    give_credits(nxt, 5)
    assert client_for(member).post(f"/api/classes/{c.id}/waitlist").status_code == 201
    assert client_for(nxt).post(f"/api/classes/{c.id}/waitlist").status_code == 201
    outbox.clear()
    assert holder_api.delete(f"/api/bookings/{bid}").status_code == 200
    assert Booking.objects.get(user=nxt, studio_class=c).status == "booked"
    assert not Booking.objects.filter(user=member, studio_class=c).exists()
    assert client_for(member).get("/api/me/waitlist").json()[0]["position"] == 1  # keeps their place
    assert not any(member.email in m.to for m in outbox)


# --- web ---------------------------------------------------------------------------------------------------


def test_instructor_page_marks_attendance(client, now, make_class, booked, instructor, member):
    instructor.set_password("pw-123456")
    instructor.save()
    c = make_class(starts_at=now + timedelta(hours=2))
    _, _, bid = booked(c, user=member)
    client.force_login(instructor)
    page = client.get("/instructor").content.decode()
    assert 'data-testid="roster-row"' in page and "btn-mark-attended" not in page

    clock.set_override(c.starts_at + timedelta(hours=5))  # ended, still markable
    page = client.get("/instructor").content.decode()
    assert "btn-mark-attended" in page and "btn-mark-noshow" in page
    r = client.post(f"/instructor/classes/{c.id}/attendance", {"bookingId": bid, "status": "no_show"}, follow=True)
    assert "toast-success" in r.content.decode()
    assert Booking.objects.get(pk=bid).status == "no_show"

    clock.set_override(c.starts_at + timedelta(days=2))
    assert f'data-class-id="{c.id}"' not in client.get("/instructor").content.decode()
    r = client.post(f"/instructor/classes/{c.id}/attendance", {"bookingId": bid, "status": "attended"}, follow=True)
    assert "toast-error" in r.content.decode()
