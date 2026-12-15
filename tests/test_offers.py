"""Waitlist offers for spots freed within 2 hours of the start, and the cancel refund preview."""

from datetime import timedelta

import pytest

from bookings.models import Booking, WaitlistEntry
from core import clock

pytestmark = pytest.mark.django_db

OFFER = "Có chỗ trống — xác nhận trong 30 phút"
SHORT = "Không đủ credit để nhận chỗ"


@pytest.fixture
def now():
    t = clock.now().replace(microsecond=0)
    clock.set_override(t)
    return t


@pytest.fixture
def member_with(make_user, give_credits, client_for):
    def make(credits):
        u = make_user("member")
        if credits:
            give_credits(u, credits)
        return u, client_for(u)

    return make


@pytest.fixture
def full_class(make_class, member_with):
    """A full class (capacity 1, cost 2) starting in `hours`, plus `waiters` members in line with `credits`."""

    def make(hours=1, waiters=(2, 2)):
        c = make_class(starts_at=clock.now() + timedelta(hours=hours), capacity=1, credit_cost=2)
        holder = member_with(2)
        bid = holder[1].post(f"/api/classes/{c.id}/bookings").json()["id"]
        line = []
        for credits in waiters:
            u, api = member_with(credits)
            entry = api.post(f"/api/classes/{c.id}/waitlist").json()["entryId"]
            line.append((u, api, entry))
        return c, holder, bid, line

    return make


def _subjects(outbox, user):
    return [m.subject for m in outbox if m.to == [user.email]]


def test_spot_freed_within_two_hours_is_offered_then_accepted(now, full_class, member_with, outbox, admin_api):
    c, (_, holder_api), bid, [(first, first_api, e1), (second, _, _)] = full_class(hours=1, waiters=(2, 2))
    outbox.clear()
    assert holder_api.delete(f"/api/bookings/{bid}").status_code == 200

    # offered, not booked: no credits taken yet, the spot is held for the offer
    assert not Booking.objects.filter(user=first, studio_class=c).exists()
    assert first_api.get("/api/me/credits").json()["balance"] == 2
    assert _subjects(outbox, first) == [OFFER] and _subjects(outbox, second) == []
    mail = next(m for m in outbox if m.subject == OFFER)
    assert f"http://testserver/me?offer={e1}" in mail.body
    [mine] = first_api.get("/api/me/waitlist").json()
    assert mine["status"] == "offered" and mine["offerExpiresAt"] == clock.iso(now + timedelta(minutes=30))
    assert admin_api.get(f"/api/admin/classes/{c.id}").json()["spotsLeft"] == 0
    line = admin_api.get(f"/api/admin/classes/{c.id}/waitlist").json()
    assert [(x["status"], x["position"]) for x in line] == [("offered", None), ("waiting", 1)]
    _, outsider = member_with(2)
    assert outsider.post(f"/api/classes/{c.id}/bookings").json()["error"]["code"] == "CLASS_FULL"

    clock.set_override(now + timedelta(minutes=29))
    r = first_api.post(f"/api/waitlist/{e1}/accept")
    assert r.status_code == 201 and r.json()["status"] == "booked" and r.json()["class"]["id"] == c.id
    assert first_api.get("/api/me/credits").json()["balance"] == 0
    assert WaitlistEntry.objects.get(pk=e1).status == "accepted"
    assert _subjects(outbox, first)[-1] == "Xác nhận đặt lớp"
    assert first_api.post(f"/api/waitlist/{e1}/accept").json()["error"]["code"] == "WAITLIST_NOT_ACTIVE"


def test_unaccepted_offer_passes_to_next_member(client, now, full_class, outbox):
    c, (_, holder_api), bid, [(first, first_api, e1), (second, second_api, e2)] = full_class(hours=1)
    holder_api.delete(f"/api/bookings/{bid}")
    outbox.clear()

    clock.set_override(now + timedelta(minutes=29, seconds=59))
    client.post("/__test/jobs/run")
    assert WaitlistEntry.objects.get(pk=e1).status == "offered"

    clock.set_override(now + timedelta(minutes=30))
    # expired by time even before the job has run
    r = first_api.post(f"/api/waitlist/{e1}/accept")
    assert r.status_code == 409 and r.json()["error"]["code"] == "OFFER_EXPIRED"
    assert client.post("/__test/jobs/run").json()["ran"] >= 1
    assert WaitlistEntry.objects.get(pk=e1).status == "offer_expired"
    assert WaitlistEntry.objects.get(pk=e2).status == "offered"
    assert _subjects(outbox, second) == [OFFER]
    assert first_api.post(f"/api/waitlist/{e1}/accept").json()["error"]["code"] == "OFFER_EXPIRED"
    assert first_api.get("/api/me/waitlist").json() == []
    assert second_api.post(f"/api/waitlist/{e2}/accept").status_code == 201


def test_offer_skips_members_who_cannot_book(now, full_class, outbox):
    c, (_, holder_api), bid, [(poor, poor_api, e1), (rich, _, e2)] = full_class(hours=1, waiters=(1, 2))
    outbox.clear()
    holder_api.delete(f"/api/bookings/{bid}")
    assert _subjects(outbox, poor) == [SHORT] and _subjects(outbox, rich) == [OFFER]
    assert WaitlistEntry.objects.get(pk=e1).status == "waiting"  # keeps their place
    r = poor_api.post(f"/api/waitlist/{e1}/accept")
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_OFFER"
    assert poor_api.post(f"/api/waitlist/{e2}/accept").status_code == 404


def test_accept_needs_credits_at_accept_time(now, full_class, make_class):
    c, (_, holder_api), bid, [(first, first_api, e1)] = full_class(hours=1, waiters=(2,))
    holder_api.delete(f"/api/bookings/{bid}")
    other = make_class(starts_at=now + timedelta(days=2), credit_cost=1)
    assert first_api.post(f"/api/classes/{other.id}/bookings").status_code == 201  # spends a credit
    r = first_api.post(f"/api/waitlist/{e1}/accept")
    assert r.status_code == 402 and r.json()["error"]["code"] == "INSUFFICIENT_CREDITS"
    assert WaitlistEntry.objects.get(pk=e1).status == "offered"  # still theirs until it expires


def test_declining_an_offer_passes_it_on_at_once(now, full_class, outbox):
    c, (_, holder_api), bid, [(first, first_api, e1), (second, _, e2)] = full_class(hours=1)
    holder_api.delete(f"/api/bookings/{bid}")
    outbox.clear()
    assert first_api.delete(f"/api/waitlist/{e1}").json()["status"] == "left"
    assert WaitlistEntry.objects.get(pk=e2).status == "offered" and _subjects(outbox, second) == [OFFER]


def test_more_than_two_hours_before_start_auto_books(now, full_class, outbox):
    c, (_, holder_api), bid, [(first, _, e1), _] = full_class(hours=2)  # exactly 2 h: not "within"
    holder_api.delete(f"/api/bookings/{bid}")
    assert WaitlistEntry.objects.get(pk=e1).status == "promoted"
    assert Booking.objects.get(user=first, studio_class=c).status == "booked"
    assert OFFER not in [m.subject for m in outbox]


def test_capacity_increase_within_two_hours_offers(now, full_class, admin_api):
    c, _, _, [(_, _, e1), (_, _, e2)] = full_class(hours=1)
    assert admin_api.patch(f"/api/admin/classes/{c.id}", {"capacity": 3}, format="json").status_code == 200
    assert {WaitlistEntry.objects.get(pk=e).status for e in (e1, e2)} == {"offered"}


def test_open_offer_closes_when_class_starts(client, now, full_class, outbox):
    c, (_, holder_api), bid, [(first, first_api, e1)] = full_class(hours=0.25, waiters=(2,))
    holder_api.delete(f"/api/bookings/{bid}")
    clock.set_override(c.starts_at)
    r = first_api.post(f"/api/waitlist/{e1}/accept")
    assert r.status_code == 409 and r.json()["error"]["code"] == "CLASS_STARTED"
    client.post("/__test/jobs/run")
    assert WaitlistEntry.objects.get(pk=e1).status in ("closed", "offer_expired")


def test_web_offer_accept(client, now, full_class):
    c, (_, holder_api), bid, [(first, _, e1)] = full_class(hours=1, waiters=(2,))
    holder_api.delete(f"/api/bookings/{bid}")
    client.force_login(first)
    page = client.get(f"/me?offer={e1}").content.decode()
    assert 'data-testid="btn-accept-offer"' in page and 'data-testid="waitlist-offer"' in page
    r = client.post(f"/waitlist/{e1}/accept", follow=True).content.decode()
    assert 'data-testid="toast-success"' in r and 'data-testid="btn-accept-offer"' not in r
    assert Booking.objects.get(user=first, studio_class=c).status == "booked"


@pytest.mark.parametrize("hours, refund", [(30, 4), (5, 2), (1, 0)])
def test_web_cancel_confirmation_shows_refund(client, now, make_class, member, give_credits, hours, refund):
    c = make_class(starts_at=now + timedelta(hours=hours), credit_cost=4)
    give_credits(member, 4)
    from bookings.services import book

    b = book(member, c.id)
    client.force_login(member)
    page = client.get("/me").content.decode()
    assert 'data-testid="btn-cancel-booking"' in page and "cancel-refund-preview" not in page
    page = client.get(f"/me?cancel={b.id}").content.decode()
    assert f'data-testid="cancel-refund-preview" data-refund="{refund}"' in page
    assert f"hoàn {refund}/4 buổi" in page and 'data-testid="btn-confirm-cancel"' in page
    r = client.post(f"/bookings/{b.id}/cancel", follow=True).content.decode()
    assert 'data-testid="toast-success"' in r and f"hoàn {refund}/4 buổi" in r
    assert Booking.objects.get(pk=b.id).refunded_credits == refund


def test_classes_page_shows_open_offer(client, now, full_class):
    """Review R1-1: an offered member sees their offer on /classes, not the join button."""
    c, (_, holder_api), bid, [(first, _, e1), (second, _, _)] = full_class(hours=1.5)
    holder_api.delete(f"/api/bookings/{bid}")
    url = "/classes?from=" + str(clock.local(c.starts_at).date())
    client.force_login(first)
    page = client.get(url).content.decode()
    assert 'data-testid="waitlist-status" data-status="offered"' in page
    assert 'data-testid="btn-join-waitlist"' not in page and 'data-testid="btn-accept-offer"' in page
    assert "Đang giữ chỗ cho bạn" in page
    r = client.post(f"/waitlist/{e1}/accept", {"back": url}, follow=True)
    assert r.redirect_chain[-1][0] == url
    assert 'data-testid="toast-success"' in r.content.decode()
    assert Booking.objects.get(user=first, studio_class=c).status == "booked"

    client.force_login(second)  # still waiting: position as before
    page = client.get(url).content.decode()
    assert 'data-status="waiting">Đang chờ · vị trí 1<' in page and "btn-join-waitlist" not in page
