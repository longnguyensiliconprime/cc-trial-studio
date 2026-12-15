from datetime import timedelta

import pytest

from accounts.models import AuthToken
from bookings.models import Booking, WaitlistEntry
from core import clock
from tests.test_bookings import _race

pytestmark = pytest.mark.django_db

PROMOTED = "Bạn đã có chỗ trong lớp"
SHORT = "Không đủ credit để nhận chỗ"
CLOSED = "Lớp đã bắt đầu, bạn chưa có chỗ"


@pytest.fixture
def members(make_user, give_credits, client_for):
    """make n members with `credits` each; returns [(user, api)]."""

    def make(n, credits=1):
        out = []
        for _ in range(n):
            u = make_user("member")
            if credits:
                give_credits(u, credits)
            out.append((u, client_for(u)))
        return out

    return make


def _full_class(make_class, members, capacity=1, **kw):
    c = make_class(capacity=capacity, **kw)
    booked = members(capacity, credits=c.credit_cost)
    for _, api in booked:
        assert api.post(f"/api/classes/{c.id}/bookings").status_code == 201
    return c, booked


def test_join_rules_and_positions(make_class, members, member, member_api, admin_api):
    open_class = make_class(capacity=2)
    r = member_api.post(f"/api/classes/{open_class.id}/waitlist")
    assert r.status_code == 409 and r.json()["error"]["code"] == "CLASS_NOT_FULL"

    c, [(_, booked_api)] = _full_class(make_class, members)
    r = booked_api.post(f"/api/classes/{c.id}/waitlist")
    assert r.status_code == 409 and r.json()["error"]["code"] == "ALREADY_BOOKED"

    r = member_api.post(f"/api/classes/{c.id}/waitlist")  # no credits needed to join
    assert r.status_code == 201 and r.json() == {"entryId": r.json()["entryId"], "position": 1}
    first = r.json()["entryId"]
    r = member_api.post(f"/api/classes/{c.id}/waitlist")
    assert r.status_code == 409 and r.json()["error"]["code"] == "ALREADY_WAITLISTED"

    [(_, second_api)] = members(1, credits=0)
    assert second_api.post(f"/api/classes/{c.id}/waitlist").json()["position"] == 2
    assert member_api.get("/api/me/credits").json()["balance"] == 0

    mine = member_api.get("/api/me/waitlist").json()
    assert [(e["entryId"], e["position"], e["class"]["id"]) for e in mine] == [(first, 1, c.id)]

    line = admin_api.get(f"/api/admin/classes/{c.id}/waitlist").json()
    assert [e["position"] for e in line] == [1, 2] and line[0]["entryId"] == first
    assert admin_api.get("/api/admin/classes/999999/waitlist").status_code == 404
    assert member_api.get(f"/api/admin/classes/{c.id}/waitlist").status_code == 403

    # leaving moves the next member up
    assert member_api.delete(f"/api/waitlist/{first}").json()["status"] == "left"
    assert second_api.get("/api/me/waitlist").json()[0]["position"] == 1
    r = member_api.delete(f"/api/waitlist/{first}")
    assert r.status_code == 409 and r.json()["error"]["code"] == "WAITLIST_NOT_ACTIVE"
    assert second_api.delete(f"/api/waitlist/{first}").status_code == 404
    # rejoining goes to the back of the line
    assert member_api.post(f"/api/classes/{c.id}/waitlist").json()["position"] == 2


def test_join_started_or_cancelled_class(make_class, member_api):
    started = make_class(capacity=1, starts_at=clock.now() - timedelta(minutes=1))
    assert member_api.post(f"/api/classes/{started.id}/waitlist").json()["error"]["code"] == "CLASS_STARTED"
    cancelled = make_class(status="cancelled")
    assert member_api.post(f"/api/classes/{cancelled.id}/waitlist").json()["error"]["code"] == "CLASS_CANCELLED"
    assert member_api.post("/api/classes/999999/waitlist").status_code == 404


def test_cancellation_promotes_first_member_with_credits(make_class, members, give_credits, outbox):
    c, [(_, booked_api)] = _full_class(make_class, members, credit_cost=2)
    [(poor, poor_api), (rich, rich_api), (third, third_api)] = members(3, credits=0)
    for api in (poor_api, rich_api, third_api):
        assert api.post(f"/api/classes/{c.id}/waitlist").status_code == 201
    give_credits(poor, 1)  # less than the class costs
    give_credits(rich, 5)
    give_credits(third, 5)
    outbox.clear()

    bid = booked_api.get("/api/me/bookings").json()[0]["id"]
    assert booked_api.delete(f"/api/bookings/{bid}").status_code == 200

    rich_booking = Booking.objects.get(user=rich, studio_class=c)
    assert rich_booking.status == "booked" and rich_booking.credits_paid == 2
    assert rich_api.get("/api/me/credits").json()["balance"] == 3
    assert rich_api.get("/api/me/waitlist").json() == []
    assert WaitlistEntry.objects.get(user=rich).status == "promoted"
    # the skipped member stays first in line; the third moved up
    assert poor_api.get("/api/me/waitlist").json()[0]["position"] == 1
    assert third_api.get("/api/me/waitlist").json()[0]["position"] == 2
    got = sorted((m.to[0], m.subject) for m in outbox if m.subject != "Đã hủy đặt lớp")
    assert got == sorted([(poor.email, SHORT), (rich.email, "Xác nhận đặt lớp"), (rich.email, PROMOTED)])

    # another freed spot: the poor member is skipped again (no second email); the third member gets it
    outbox.clear()
    rb = rich_api.get("/api/me/bookings").json()[0]["id"]
    rich_api.delete(f"/api/bookings/{rb}")
    assert Booking.objects.get(user=third, studio_class=c).status == "booked"
    assert [m.subject for m in outbox if m.to == [poor.email]] == []
    # leaving and rejoining doesn't earn another "not enough credits" email for the same class
    poor_entry = poor_api.get("/api/me/waitlist").json()[0]["entryId"]
    poor_api.delete(f"/api/waitlist/{poor_entry}")
    poor_api.post(f"/api/classes/{c.id}/waitlist")
    outbox.clear()
    tb = third_api.get("/api/me/bookings").json()[0]["id"]
    third_api.delete(f"/api/bookings/{tb}")
    assert [m.subject for m in outbox if m.to == [poor.email]] == []
    # nobody could take the spot, so it stays open for anyone
    assert rich_api.get("/api/classes").json()[0]["spotsLeft"] == 1


def test_capacity_increase_promotes(make_class, members, admin_api, outbox):
    c, _ = _full_class(make_class, members)
    waiters = members(3)
    for _, api in waiters:
        api.post(f"/api/classes/{c.id}/waitlist")
    outbox.clear()
    r = admin_api.patch(f"/api/admin/classes/{c.id}", {"capacity": 3}, format="json")
    assert r.status_code == 200 and r.json()["spotsLeft"] == 0
    promoted = {e.user_id for e in WaitlistEntry.objects.filter(status="promoted")}
    assert promoted == {waiters[0][0].id, waiters[1][0].id}
    assert waiters[2][1].get("/api/me/waitlist").json()[0]["position"] == 1
    assert sorted(m.subject for m in outbox) == sorted([PROMOTED, PROMOTED, "Xác nhận đặt lớp", "Xác nhận đặt lớp"])


def test_direct_booking_leaves_the_line(make_class, members, give_credits):
    c, [(_, booked_api)] = _full_class(make_class, members, credit_cost=2)
    [(poor, poor_api)] = members(1, credits=0)
    poor_api.post(f"/api/classes/{c.id}/waitlist")
    booked_api.delete(f"/api/bookings/{booked_api.get('/api/me/bookings').json()[0]['id']}")
    assert poor_api.get("/api/me/waitlist").json()[0]["position"] == 1  # skipped, spot stays open
    give_credits(poor, 2)
    assert poor_api.post(f"/api/classes/{c.id}/bookings").status_code == 201
    assert poor_api.get("/api/me/waitlist").json() == []
    assert WaitlistEntry.objects.get(user=poor).status == "booked"


def test_no_promotion_after_class_start_or_for_cancelled_class(make_class, members, admin_api, outbox):
    c, _ = _full_class(make_class, members)
    [(w, w_api)] = members(1)
    w_api.post(f"/api/classes/{c.id}/waitlist")
    assert admin_api.post(f"/api/admin/classes/{c.id}/cancel").status_code == 200
    assert WaitlistEntry.objects.get(user=w).status == "class_cancelled"
    assert w_api.get("/api/me/waitlist").json() == []
    assert not Booking.objects.filter(user=w).exists()


def test_class_start_closes_the_line(client, make_class, members, outbox):
    c, _ = _full_class(make_class, members, starts_at=clock.now() + timedelta(hours=2))
    waiters = members(2)
    for _, api in waiters:
        api.post(f"/api/classes/{c.id}/waitlist")
    outbox.clear()
    clock.set_override(c.starts_at - timedelta(seconds=1))
    client.post("/__test/jobs/run")
    assert outbox == []
    clock.set_override(c.starts_at)
    assert client.post("/__test/jobs/run").json()["ran"] == 1
    assert sorted((m.to[0], m.subject) for m in outbox) == sorted((u.email, CLOSED) for u, _ in waiters)
    assert set(WaitlistEntry.objects.values_list("status", flat=True)) == {"closed"}
    assert client.post("/__test/jobs/run").json()["ran"] == 0 and len(outbox) == 2
    # nothing to cancel after start, and nobody gets promoted
    assert not Booking.objects.filter(user__in=[u for u, _ in waiters]).exists()


def test_instructor_roster_shows_line(make_class, members, instructor, client_for):
    c, _ = _full_class(make_class, members)
    [(w, w_api)] = members(1)
    w_api.post(f"/api/classes/{c.id}/waitlist")
    body = client_for(instructor).get(f"/api/instructor/classes/{c.id}/roster").json()
    assert [(e["position"], e["memberId"]) for e in body["waitlist"]] == [(1, w.id)]


@pytest.mark.django_db(transaction=True)
def test_simultaneous_cancellations_never_overfill_or_double_promote(make_class, make_user, give_credits):
    from rest_framework.test import APIClient

    c = make_class(capacity=4)
    booked, waiting = [], []
    for i in range(8):
        u = make_user("member")
        give_credits(u, 1)
        (booked if i < 4 else waiting).append(u)
    from bookings.services import book
    from bookings.waitlist import join

    bookings = [book(u, c.id) for u in booked]
    for u in waiting[:3]:  # 3 waiters, 4 spots freed at once
        join(u, c.id)
    tokens = [AuthToken.issue(u) for u in booked]

    def cancel(i):
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens[i]}")
        return api.delete(f"/api/bookings/{bookings[i].id}").status_code

    assert _race(4, cancel) == [200] * 4
    active = Booking.objects.filter(studio_class=c, status="booked")
    assert sorted(active.values_list("user_id", flat=True)) == sorted(u.id for u in waiting[:3])
    assert WaitlistEntry.objects.filter(status="promoted").count() == 3
    for u in waiting[:3]:
        u.refresh_from_db()
        assert u.credit_balance == 0


@pytest.mark.django_db(transaction=True)
def test_cancellations_racing_with_bookings_never_overfill(make_class, make_user, give_credits):
    from bookings.services import book, cancel_booking
    from bookings.waitlist import join

    c = make_class(capacity=2)
    users = []
    for _ in range(8):
        u = make_user("member")
        give_credits(u, 1)
        users.append(u)
    held = [book(u, c.id) for u in users[:2]]
    for u in users[2:5]:
        join(u, c.id)

    def act(i):
        try:
            if i < 2:
                cancel_booking(users[i], held[i].id)
            else:
                book(users[3 + i], c.id)  # outsiders 5..7 try to grab the freed spots
        except Exception as e:  # noqa: BLE001
            return getattr(e, "code", repr(e))
        return "ok"

    results = _race(5, act)
    assert all(r in ("ok", "CLASS_FULL") for r in results), results
    assert Booking.objects.filter(studio_class=c, status="booked").count() == 2


def test_web_waitlist_flow(client, make_class, members, member):
    c, _ = _full_class(make_class, members, title="Yoga đầy")
    client.force_login(member)
    page = client.get("/classes?from=" + str(clock.local(c.starts_at).date()))
    assert b'data-testid="btn-join-waitlist"' in page.content
    r = client.post(f"/classes/{c.id}/waitlist", follow=True)
    assert b'data-testid="toast-success"' in r.content and b'data-testid="waitlist-status"' in r.content
    assert b'data-testid="btn-join-waitlist"' not in r.content
    me = client.get("/me")
    assert b'data-testid="waitlist-row"' in me.content and b'data-testid="waitlist-position">1<' in me.content
    entry = WaitlistEntry.objects.get(user=member)
    r = client.post(f"/waitlist/{entry.id}/leave", follow=True)
    assert b'data-testid="toast-success"' in r.content and b'data-testid="waitlist-row"' not in r.content


@pytest.mark.django_db(transaction=True)
def test_crossing_cancellations_do_not_deadlock(make_class, make_user, give_credits):
    """A is booked in X and waits for Y; B the reverse. Both cancel at once: each promotion needs the other's row."""
    from bookings.services import book, cancel_booking
    from bookings.waitlist import join

    x, y = make_class(capacity=1), make_class(capacity=1)
    a, b = make_user("member"), make_user("member")
    give_credits(a, 2)
    give_credits(b, 2)
    held = {a: book(a, x.id), b: book(b, y.id)}
    join(a, y.id)
    join(b, x.id)

    def cancel(i):
        u = (a, b)[i]
        try:
            cancel_booking(u, held[u].id)
        except Exception as e:  # noqa: BLE001
            return repr(e)
        return "ok"

    assert _race(2, cancel) == ["ok", "ok"]
    assert set(Booking.objects.filter(status="booked").values_list("user_id", "studio_class_id")) == {
        (a.id, y.id), (b.id, x.id)}
