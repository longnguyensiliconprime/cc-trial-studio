"""F3-B: changes to a booked class (notice email, 48-hour free cancel) and the instructor overlap rule."""

import re
from datetime import datetime, timedelta

import pytest

from bookings.models import Booking
from classes.models import StudioClass
from core import clock

pytestmark = pytest.mark.django_db

CHANGED = "Lớp học có thay đổi"


@pytest.fixture
def now():
    t = clock.now().replace(microsecond=0)
    clock.set_override(t)
    return t


@pytest.fixture
def booked(make_user, give_credits, client_for):
    """Book a new member into class `c`; returns (user, api, booking_id)."""

    def make(c, user=None):
        user = user or make_user("member")
        give_credits(user, c.credit_cost)
        api = client_for(user)
        r = api.post(f"/api/classes/{c.id}/bookings")
        assert r.status_code == 201, r.json()
        return user, api, r.json()["id"]

    return make


def _patch(admin_api, c, **body):
    return admin_api.patch(f"/api/admin/classes/{c.id}", body, format="json")


def _create(admin_api, instructor, starts_at, minutes=60):
    return admin_api.post("/api/admin/classes", {
        "title": "Pilates", "instructorId": instructor.id, "startsAt": starts_at.isoformat(),
        "durationMinutes": minutes, "capacity": 5, "creditCost": 1,
    }, format="json")


def _changed(outbox):
    return [m for m in outbox if m.subject == CHANGED]


# --- INSTRUCTOR_CONFLICT -------------------------------------------------------------------------------------


def test_create_overlapping_class_conflicts_and_lists_the_clash(now, admin_api, instructor, make_class):
    c = make_class(starts_at=now + timedelta(days=2), duration_minutes=60)
    r = _create(admin_api, instructor, c.starts_at + timedelta(minutes=30))
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "INSTRUCTOR_CONFLICT"
    assert err["classes"] == [{"id": c.id, "title": c.title, "startsAt": clock.iso(c.starts_at),
                               "endsAt": clock.iso(c.ends_at)}]
    assert StudioClass.objects.count() == 1


@pytest.mark.parametrize("offset, minutes, ok", [
    (timedelta(minutes=60), 60, True),  # starts exactly at the end: half-open intervals touch, no overlap
    (timedelta(minutes=-60), 60, True),  # ends exactly at the start
    (timedelta(minutes=-59), 60, False),
    (timedelta(minutes=-61), 60, True),
    (timedelta(minutes=59), 60, False),
    (timedelta(minutes=-30), 240, False),  # contains the existing class
    (timedelta(minutes=10), 15, False),  # inside it
])
def test_overlap_is_half_open(now, admin_api, instructor, make_class, offset, minutes, ok):
    c = make_class(starts_at=now + timedelta(days=2), duration_minutes=60)
    r = _create(admin_api, instructor, c.starts_at + offset, minutes)
    assert r.status_code == (201 if ok else 409), r.json()


def test_cancelled_classes_and_other_instructors_do_not_conflict(now, admin_api, instructor, make_class, make_user):
    c = make_class(starts_at=now + timedelta(days=2))
    other = make_user("instructor")
    assert _create(admin_api, other, c.starts_at).status_code == 201
    admin_api.post(f"/api/admin/classes/{c.id}/cancel")
    assert _create(admin_api, instructor, c.starts_at).status_code == 201


def test_edit_into_an_overlap_conflicts(now, admin_api, instructor, make_class, make_user):
    a = make_class(starts_at=now + timedelta(days=2))
    b = make_class(starts_at=now + timedelta(days=2, hours=2))
    r = _patch(admin_api, b, startsAt=(a.starts_at + timedelta(minutes=45)).isoformat())
    assert r.status_code == 409
    assert [x["id"] for x in r.json()["error"]["classes"]] == [a.id]
    r = _patch(admin_api, b, durationMinutes=60, startsAt=(a.starts_at - timedelta(minutes=59)).isoformat())
    assert r.json()["error"]["code"] == "INSTRUCTOR_CONFLICT"
    b.refresh_from_db()
    assert b.starts_at == now + timedelta(days=2, hours=2)  # nothing changed

    # Giving a class to an instructor who is busy then also conflicts.
    other = make_user("instructor")
    o = make_class(instructor=other, starts_at=a.starts_at + timedelta(minutes=30))
    r = _patch(admin_api, o, instructorId=instructor.id)
    assert r.json()["error"]["code"] == "INSTRUCTOR_CONFLICT"


def test_a_class_never_conflicts_with_itself(now, admin_api, make_class):
    c = make_class(starts_at=now + timedelta(days=2))
    assert _patch(admin_api, c, startsAt=(c.starts_at + timedelta(minutes=30)).isoformat()).status_code == 200
    assert _patch(admin_api, c, durationMinutes=120).status_code == 200


def test_edits_that_keep_instructor_and_time_skip_the_check(now, admin_api, make_class):
    """Overlaps from before the rule don't block unrelated edits (title, capacity, same values)."""
    a = make_class(starts_at=now + timedelta(days=2))
    b = make_class(starts_at=a.starts_at)  # legacy overlap, created directly
    assert _patch(admin_api, b, title="Mới", capacity=12, startsAt=b.starts_at.isoformat()).status_code == 200


def test_check_order_validation_then_cancelled_then_conflict(now, admin_api, make_class):
    a = make_class(starts_at=now + timedelta(days=2))
    b = make_class(starts_at=now + timedelta(days=3))
    clash = (a.starts_at + timedelta(minutes=10)).isoformat()
    assert _patch(admin_api, b, startsAt=clash, capacity=0).status_code == 422
    admin_api.post(f"/api/admin/classes/{b.id}/cancel")
    assert _patch(admin_api, b, startsAt=clash).json()["error"]["code"] == "CLASS_CANCELLED"
    assert admin_api.patch("/api/admin/classes/999999", {"startsAt": clash}, format="json").status_code == 404


# --- "Lớp học có thay đổi" ------------------------------------------------------------------------------------


def test_time_change_emails_booked_and_waitlisted_members(now, admin_api, make_class, booked, make_user,
                                                          client_for, outbox):
    c = make_class(starts_at=now + timedelta(days=2), capacity=1)
    first, _, _ = booked(c)
    waiting = make_user("member")
    assert client_for(waiting).post(f"/api/classes/{c.id}/waitlist").status_code == 201
    leaver, leaver_api, bid = booked(make_class(starts_at=now + timedelta(days=5)))
    outbox.clear()

    new_start = c.starts_at + timedelta(minutes=30)
    assert _patch(admin_api, c, startsAt=new_start.isoformat()).status_code == 200
    mails = _changed(outbox)
    assert sorted(m.to[0] for m in mails) == sorted([first.email, waiting.email])
    body = mails[0].body
    old_span = f"{clock.format_vi(c.starts_at)}–{clock.local(c.ends_at):%H:%M}"
    new_span = f"{clock.format_vi(new_start)}–{clock.local(new_start + timedelta(minutes=60)):%H:%M}"
    assert f"{old_span} → {new_span}" in body
    assert "hoàn 100%" not in body  # a 30-minute shift opens no free-cancel window


def test_instructor_change_shows_old_and_new_names(now, admin_api, make_class, booked, make_user, outbox):
    c = make_class(starts_at=now + timedelta(days=2))
    booked(c)
    other = make_user("instructor", name="Thầy Hùng")
    outbox.clear()
    assert _patch(admin_api, c, instructorId=other.id).status_code == 200
    [m] = _changed(outbox)
    assert "Giảng viên: Cô Mai → Thầy Hùng" in m.body
    assert "Thời gian" not in m.body


def test_duration_change_is_a_time_change(now, admin_api, make_class, booked, outbox):
    c = make_class(starts_at=now + timedelta(days=2))
    _, api, bid = booked(c)
    outbox.clear()
    _patch(admin_api, c, durationMinutes=90)
    [m] = _changed(outbox)
    assert "Thời gian:" in m.body
    assert Booking.objects.get(pk=bid).schedule_changed_at is None  # the start did not move


def test_other_edits_send_nothing(now, admin_api, make_class, booked, outbox):
    c = make_class(starts_at=now + timedelta(days=2))
    _, api, bid = booked(c)
    other, _, _ = booked(c)
    api.delete(f"/api/bookings/{bid}")  # cancelled members are not told either
    outbox.clear()
    _patch(admin_api, c, title="Yoga tối", capacity=20, startsAt=c.starts_at.isoformat())
    assert _changed(outbox) == []
    _patch(admin_api, c, startsAt=(c.starts_at + timedelta(minutes=5)).isoformat())
    assert [m.to[0] for m in _changed(outbox)] == [other.email]


# --- free cancel after a big time change ---------------------------------------------------------------------


def _move(admin_api, c, delta):
    r = _patch(admin_api, c, startsAt=(c.starts_at + delta).isoformat())
    assert r.status_code == 200, r.json()
    c.refresh_from_db()


def test_shift_over_60_minutes_gives_a_full_refund_inside_48_hours(now, admin_api, make_class, booked, outbox):
    c = make_class(starts_at=now + timedelta(hours=10), credit_cost=4)
    user, api, bid = booked(c)
    outbox.clear()
    _move(admin_api, c, timedelta(minutes=61))
    [m] = _changed(outbox)
    assert "hoàn 100%" in m.body
    assert api.get("/api/me/bookings").json()[0]["freeCancelUntil"] == clock.iso(now + timedelta(hours=48))

    clock.set_override(now + timedelta(hours=5))  # under 24 h notice: the tiers would give 50%
    r = api.delete(f"/api/bookings/{bid}")
    assert r.status_code == 200
    b = r.json()
    assert (b["status"], b["refundedCredits"], b["refundReason"]) == ("cancelled", 4, "SCHEDULE_CHANGED")
    assert api.get("/api/me/credits").json()["balance"] == 4


def test_earlier_start_counts_too(now, admin_api, make_class, booked):
    c = make_class(starts_at=now + timedelta(hours=20), credit_cost=2)
    _, api, bid = booked(c)
    _move(admin_api, c, -timedelta(minutes=90))
    b = api.delete(f"/api/bookings/{bid}").json()
    assert (b["status"], b["refundedCredits"], b["refundReason"]) == ("cancelled", 2, "SCHEDULE_CHANGED")


def test_shift_of_exactly_60_minutes_keeps_the_tiers(now, admin_api, make_class, booked):
    c = make_class(starts_at=now + timedelta(hours=10), credit_cost=4)
    _, api, bid = booked(c)
    _move(admin_api, c, timedelta(minutes=60))
    b = api.delete(f"/api/bookings/{bid}").json()
    assert (b["status"], b["refundedCredits"], b["refundReason"]) == ("late_cancelled", 2, "NOTICE")


def test_window_closes_after_48_hours(now, admin_api, make_class, booked):
    c = make_class(starts_at=now + timedelta(days=3), credit_cost=4)
    _, api, bid = booked(c)
    _move(admin_api, c, timedelta(hours=2))  # starts at now + 3 d 2 h
    clock.set_override(now + timedelta(hours=48))  # window is [change, change + 48 h): closed now; notice 26 h
    b = api.delete(f"/api/bookings/{bid}").json()
    assert (b["status"], b["refundedCredits"], b["refundReason"]) == ("cancelled", 4, "NOTICE")


def test_window_end_is_exclusive_and_tiers_apply_after(now, admin_api, make_class, booked):
    c = make_class(starts_at=now + timedelta(days=2), credit_cost=4)
    _, api_a, a = booked(c)
    _, api_b, b = booked(c)
    _move(admin_api, c, timedelta(hours=10))  # starts at now + 58 h
    clock.set_override(now + timedelta(hours=48) - timedelta(seconds=1))
    assert api_a.delete(f"/api/bookings/{a}").json()["refundReason"] == "SCHEDULE_CHANGED"
    clock.set_override(now + timedelta(hours=48))  # notice 10 h: 50%
    r = api_b.delete(f"/api/bookings/{b}").json()
    assert (r["status"], r["refundedCredits"], r["refundReason"]) == ("late_cancelled", 2, "NOTICE")


def test_only_bookings_active_at_the_change_get_the_window(now, admin_api, make_class, booked):
    c = make_class(starts_at=now + timedelta(hours=10), credit_cost=4)
    booked(c)
    _move(admin_api, c, timedelta(hours=2))
    _, api, late_bid = booked(c)  # booked after the change
    b = api.delete(f"/api/bookings/{late_bid}").json()
    assert (b["refundedCredits"], b["refundReason"]) == (2, "NOTICE")
    assert b["freeCancelUntil"] is None


def _wait(client_for, user, c):
    r = client_for(user).post(f"/api/classes/{c.id}/waitlist")
    assert r.status_code == 201, r.json()
    return r.json()["entryId"]


def test_waitlisted_member_promoted_by_the_same_edit_gets_the_window(now, admin_api, make_class, booked, make_user,
                                                                     give_credits, client_for, outbox):
    """Review R1-1: capacity up and start moved by 3 h in one PATCH; the promoted member keeps the window."""
    c = make_class(starts_at=now + timedelta(hours=3), capacity=1, credit_cost=4)
    booked(c)
    w = make_user("member")
    give_credits(w, 4)
    _wait(client_for, w, c)
    outbox.clear()
    r = _patch(admin_api, c, startsAt=(c.starts_at + timedelta(hours=3)).isoformat(), capacity=2)
    assert r.status_code == 200, r.json()
    [m] = [m for m in _changed(outbox) if m.to[0] == w.email]
    assert "nếu bạn nhận được chỗ từ danh sách chờ" in m.body
    api = client_for(w)
    [b] = api.get("/api/me/bookings").json()
    assert b["status"] == "booked" and b["freeCancelUntil"] == clock.iso(now + timedelta(hours=48))
    b = api.delete(f"/api/bookings/{b['id']}").json()  # ~6 h before the start: the tiers would give 50%
    assert (b["status"], b["refundedCredits"], b["refundReason"]) == ("cancelled", 4, "SCHEDULE_CHANGED")


def test_waitlisted_member_promoted_later_in_the_window_gets_it(now, admin_api, make_class, booked, make_user,
                                                                give_credits, client_for):
    c = make_class(starts_at=now + timedelta(hours=30), capacity=1, credit_cost=4)
    _, first_api, first = booked(c)
    w = make_user("member")
    give_credits(w, 4)
    _wait(client_for, w, c)
    _move(admin_api, c, timedelta(hours=2))  # starts at now + 32 h
    clock.set_override(now + timedelta(hours=20))  # 12 h notice: the first member's own window still applies
    assert first_api.delete(f"/api/bookings/{first}").json()["refundReason"] == "SCHEDULE_CHANGED"
    api = client_for(w)
    [b] = api.get("/api/me/bookings").json()  # promoted (more than 2 h before the start)
    b = api.delete(f"/api/bookings/{b['id']}").json()
    assert (b["status"], b["refundedCredits"], b["refundReason"]) == ("cancelled", 4, "SCHEDULE_CHANGED")


def test_accepted_offers_get_the_window(now, admin_api, make_class, booked, make_user,
                                                                     give_credits, client_for):
    c = make_class(starts_at=now + timedelta(hours=3), capacity=2, credit_cost=4)
    _, a_api, a = booked(c)
    booked(c)
    offered, own = make_user("member"), make_user("member")
    give_credits(offered, 4)
    give_credits(own, 4)
    offered_entry = _wait(client_for, offered, c)
    _wait(client_for, own, c)
    _move(admin_api, c, -timedelta(minutes=90))  # starts at now + 90 min: freed spots are offered now
    a_api.delete(f"/api/bookings/{a}")
    r = client_for(offered).post(f"/api/waitlist/{offered_entry}/accept")
    assert r.status_code in (200, 201), r.json()
    r = client_for(offered).delete(f"/api/bookings/{r.json()['id']}").json()
    assert (r["refundedCredits"], r["refundReason"]) == (4, "SCHEDULE_CHANGED")

    # The spot `offered` just gave back is offered to `own`, the next in line.
    [entry] = client_for(own).get("/api/me/waitlist").json()
    assert entry["status"] == "offered"
    r = client_for(own).post(f"/api/waitlist/{entry['entryId']}/accept")
    assert r.status_code in (200, 201), r.json()
    r = client_for(own).delete(f"/api/bookings/{r.json()['id']}").json()
    assert (r["refundedCredits"], r["refundReason"]) == (4, "SCHEDULE_CHANGED")


def test_waitlisted_member_booked_directly_while_in_line_gets_the_window(now, admin_api, make_class, booked,
                                                                         make_user, give_credits, client_for):
    """A spot freed while the member is short of credits stays open; booking it themselves keeps the window."""
    c = make_class(starts_at=now + timedelta(hours=10), capacity=1, credit_cost=4)
    _, a_api, a = booked(c)
    w = make_user("member")
    _wait(client_for, w, c)  # no credits yet: promotion skips them
    _move(admin_api, c, timedelta(hours=2))
    a_api.delete(f"/api/bookings/{a}")
    give_credits(w, 4)
    r = client_for(w).post(f"/api/classes/{c.id}/bookings")
    assert r.status_code == 201, r.json()
    r = client_for(w).delete(f"/api/bookings/{r.json()['id']}").json()
    assert (r["refundedCredits"], r["refundReason"]) == (4, "SCHEDULE_CHANGED")


def test_promotion_after_the_window_or_joining_after_the_change_gets_none(now, admin_api, make_class, booked,
                                                                         make_user, give_credits, client_for):
    c = make_class(starts_at=now + timedelta(days=4), capacity=1, credit_cost=4)
    _, first_api, first = booked(c)
    early, late = make_user("member"), make_user("member")
    give_credits(early, 4)
    give_credits(late, 4)
    _wait(client_for, early, c)
    _move(admin_api, c, timedelta(hours=2))
    _wait(client_for, late, c)  # joined after the change: not stamped
    clock.set_override(now + timedelta(hours=80))  # window over; ~18 h notice
    first_api.delete(f"/api/bookings/{first}")  # early is promoted now, after the window
    [b] = client_for(early).get("/api/me/bookings").json()
    r = client_for(early).delete(f"/api/bookings/{b['id']}").json()  # late is promoted
    assert (r["refundedCredits"], r["refundReason"]) == (2, "NOTICE")
    [b] = client_for(late).get("/api/me/bookings").json()
    assert b["freeCancelUntil"] is None


def test_a_later_big_change_restarts_the_window(now, admin_api, make_class, booked):
    c = make_class(starts_at=now + timedelta(days=4), credit_cost=4)
    _, api, bid = booked(c)
    _move(admin_api, c, timedelta(hours=2))
    clock.set_override(now + timedelta(hours=40))
    _move(admin_api, c, timedelta(minutes=30))  # small: the open window stays as it was
    assert Booking.objects.get(pk=bid).schedule_changed_at == now
    _move(admin_api, c, -timedelta(hours=3))  # big: new window from now + 40 h
    clock.set_override(now + timedelta(hours=60))
    assert api.delete(f"/api/bookings/{bid}").json()["refundReason"] == "SCHEDULE_CHANGED"


def test_ordinary_cancellations_report_notice_and_class_cancellations_their_own(now, admin_api, make_class, booked):
    c = make_class(starts_at=now + timedelta(days=3))
    _, api, bid = booked(c)
    assert api.get("/api/me/bookings").json()[0]["refundReason"] is None
    assert api.delete(f"/api/bookings/{bid}").json()["refundReason"] == "NOTICE"
    d = make_class(starts_at=now + timedelta(days=4))
    _, api2, _ = booked(d)
    admin_api.post(f"/api/admin/classes/{d.id}/cancel")
    assert api2.get("/api/me/bookings").json()[0]["refundReason"] == "CLASS_CANCELLED"


def test_me_refund_preview_matches_the_server(now, admin_api, make_class, booked, client):
    c = make_class(starts_at=now + timedelta(hours=10), credit_cost=4)
    user, api, bid = booked(c)
    client.force_login(user)
    page = client.get(f"/me?cancel={bid}").content.decode()
    assert re.search(r'data-testid="cancel-refund-preview" data-refund="2"', page)
    _move(admin_api, c, timedelta(hours=2))
    page = client.get(f"/me?cancel={bid}").content.decode()
    assert re.search(r'data-testid="cancel-refund-preview" data-refund="4"', page)
    assert "lớp đã đổi giờ" in page
    assert api.delete(f"/api/bookings/{bid}").json()["refundedCredits"] == 4


@pytest.mark.django_db(transaction=True)
def test_concurrent_overlapping_creates_let_only_one_through(instructor):
    """The instructor row lock serializes the check, so two overlapping classes can't both pass."""
    import threading

    from django.db import connection

    from accounts.services import ensure_admin
    from classes import services
    from core.errors import ApiError

    ensure_admin()
    start = clock.now() + timedelta(days=2)
    n = 6
    barrier, results = threading.Barrier(n), [None] * n

    def run(i):
        try:
            barrier.wait()
            services.create_class({"title": f"L{i}", "instructorId": instructor.id, "durationMinutes": 60,
                                   "startsAt": (start + timedelta(minutes=10 * i)).isoformat(),
                                   "capacity": 5, "creditCost": 1})
            results[i] = "ok"
        except ApiError as e:
            results[i] = e.code
        finally:
            connection.close()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["INSTRUCTOR_CONFLICT"] * (n - 1) + ["ok"]
    assert StudioClass.objects.count() == 1


# --- stage 2: INSTRUCTOR_CONFLICT on recurring series ----------------------------------------------------------

def _local(*args):
    return datetime(*args, tzinfo=clock.studio_tz())


@pytest.fixture
def monday():
    clock.set_override(_local(2030, 3, 4, 6, 0))


def _series(admin_api, instructor, expect=201, **kw):
    body = {"title": "Yoga sáng", "description": "", "instructorId": instructor.id, "weekdays": [1, 3],
            "localTime": "07:00", "durationMinutes": 60, "capacity": 10, "creditCost": 1,
            "startDate": "2030-03-04", "count": 6} | kw
    r = admin_api.post("/api/admin/series", body, format="json")
    assert r.status_code == expect, r.json()
    return r.json()


def _future(admin_api, class_id, **body):
    return admin_api.patch(f"/api/admin/classes/{class_id}?scope=future", body, format="json")


def test_series_that_clashes_is_rejected_whole_listing_every_clash(admin_api, instructor, monday, make_class,
                                                                   make_user):
    a = make_class(starts_at=_local(2030, 3, 6, 7, 30))  # Wednesday, inside the 07:00-08:00 occurrence
    b = make_class(starts_at=_local(2030, 3, 18, 6, 0), duration_minutes=90)  # Monday, overlaps by 30 min
    make_class(starts_at=_local(2030, 3, 11, 8, 0))  # back to back with an occurrence: fine
    make_class(instructor=make_user("instructor"), starts_at=_local(2030, 3, 13, 7, 0))  # someone else
    make_class(starts_at=_local(2030, 3, 20, 7, 0), status=StudioClass.Status.CANCELLED)  # cancelled: ignored
    before = StudioClass.objects.count()

    err = _series(admin_api, instructor, expect=409)["error"]
    assert err["code"] == "INSTRUCTOR_CONFLICT"
    assert [c["id"] for c in err["classes"]] == [a.id, b.id]
    assert set(err["classes"][0]) == {"id", "title", "startsAt", "endsAt"}
    from classes.models import Series

    assert Series.objects.count() == 0 and StudioClass.objects.count() == before  # nothing created

    assert _series(admin_api, instructor, localTime="09:00")["classes"]  # a free time works


def test_series_validation_comes_before_the_conflict(admin_api, instructor, monday, make_class):
    make_class(starts_at=_local(2030, 3, 4, 7, 0))
    r = admin_api.post("/api/admin/series", {"instructorId": instructor.id, "weekdays": [1], "localTime": "07:00",
                                             "startDate": "2030-03-04", "count": 2}, format="json")
    assert r.status_code == 422


def test_extend_job_skips_a_clashing_occurrence_and_logs(client, admin_api, instructor, monday, make_class, caplog):
    s = _series(admin_api, instructor, count=None, endDate="2030-12-31")
    last = max(c["startsAt"] for c in s["classes"])
    assert last.startswith("2030-04-29")  # generated through today + 8 weeks
    busy = make_class(title="Lớp riêng", starts_at=_local(2030, 5, 1, 6, 30))  # Wed 05-01, 06:30-07:30

    clock.set_override(_local(2030, 3, 11, 6, 0))  # one week later: the job adds 05-01 (clash) and 05-06
    with caplog.at_level("WARNING", logger="classes.series"):
        assert client.post("/__test/jobs/run").status_code == 200
    days = sorted(c.slot_date.isoformat() for c in StudioClass.objects.filter(series_id=s["id"]))
    assert "2030-05-01" not in days and days[-1] == "2030-05-06"
    assert [str(busy.id) in r.getMessage() and "2030-05-01" in r.getMessage() for r in caplog.records] == [True]
    assert StudioClass.objects.filter(instructor=instructor, starts_at__date__gte="2030-04-30").count() == 2

    caplog.clear()  # the skipped date is never retried
    client.post("/__test/jobs/run")
    assert not caplog.records


def test_scope_future_conflict_lists_every_clash_and_changes_nothing(admin_api, instructor, monday, make_class):
    s = _series(admin_api, instructor)
    ids = [c["id"] for c in s["classes"]]
    a = make_class(starts_at=_local(2030, 3, 11, 9, 30))  # Monday
    b = make_class(starts_at=_local(2030, 3, 20, 8, 45))  # Wednesday
    before = list(StudioClass.objects.order_by("pk").values())
    r = _future(admin_api, ids[1], startsAt="2030-03-06T09:00:00+07:00")  # 09:00-10:00 from Wed 03-06 on
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "INSTRUCTOR_CONFLICT" and [c["id"] for c in err["classes"]] == [a.id, b.id]
    assert list(StudioClass.objects.order_by("pk").values()) == before


def test_scope_future_instructor_change_into_a_busy_instructor(admin_api, instructor, monday, make_class,
                                                              make_user):
    s = _series(admin_api, instructor)
    ids = [c["id"] for c in s["classes"]]
    other = make_user("instructor")
    busy = make_class(instructor=other, starts_at=_local(2030, 3, 13, 7, 15))
    err = _future(admin_api, ids[1], instructorId=other.id).json()["error"]
    assert (err["code"], [c["id"] for c in err["classes"]]) == ("INSTRUCTOR_CONFLICT", [busy.id])
    assert _future(admin_api, ids[4], instructorId=other.id).status_code == 200  # 03-18 on: free


def test_scope_future_series_edit_conflict_comes_first(admin_api, instructor, monday, make_class, booked):
    s = _series(admin_api, instructor)
    ids = [c["id"] for c in s["classes"]]
    booked(StudioClass.objects.get(pk=ids[3]))
    make_class(starts_at=_local(2030, 3, 11, 9, 0))
    r = _future(admin_api, ids[1], startsAt="2030-03-06T09:00:00+07:00")
    assert r.json()["error"]["code"] == "SERIES_EDIT_CONFLICT"


def test_scope_future_moving_siblings_do_not_clash_with_their_old_places(admin_api, instructor, monday):
    """Daily 00:30-02:30; moving to 23:00 (same date) puts each class on top of the next day's old slot, which
    moves too. Checking one class at a time would report a false conflict."""
    s = _series(admin_api, instructor, weekdays=[1, 2, 3, 4, 5, 6, 7], localTime="00:30", durationMinutes=120,
                startDate="2030-03-05", count=4)
    ids = [c["id"] for c in s["classes"]]
    r = _future(admin_api, ids[0], startsAt="2030-03-05T23:00:00+07:00")
    assert r.status_code == 200, r.json()
    assert [clock.local(c.starts_at).strftime("%d %H:%M") for c in StudioClass.objects.order_by("slot_date")] == [
        "05 23:00", "06 23:00", "07 23:00", "08 23:00"]


def test_scope_future_still_clashes_with_an_earlier_sibling_that_stays(admin_api, instructor, monday):
    s = _series(admin_api, instructor, weekdays=[1, 2, 3, 4, 5, 6, 7], localTime="23:00", durationMinutes=120,
                startDate="2030-03-05", count=4)
    ids = [c["id"] for c in s["classes"]]
    r = _future(admin_api, ids[1], startsAt="2030-03-06T00:30:00+07:00")  # into 03-05 23:00-01:00, not moving
    assert r.status_code == 409
    assert [c["id"] for c in r.json()["error"]["classes"]] == [ids[0]]


def test_scope_future_catches_siblings_clashing_with_each_other(admin_api, instructor, monday):
    s = _series(admin_api, instructor, weekdays=[1, 2, 3, 4, 5, 6, 7], count=3, startDate="2030-03-05")
    ids = [c["id"] for c in s["classes"]]
    # An earlier one-off move puts the second occurrence on the first one's day, after it.
    assert _patch(admin_api, StudioClass.objects.get(pk=ids[1]),
                  startsAt="2030-03-05T09:00:00+07:00").status_code == 200
    r = _future(admin_api, ids[0], durationMinutes=180)  # 07:00-10:00 and 09:00-12:00: both moving
    assert r.status_code == 409
    assert [c["id"] for c in r.json()["error"]["classes"]] == [ids[0], ids[1]]
