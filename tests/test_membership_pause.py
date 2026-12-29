"""KAN-1481 r2: Bounded membership pause (criteria B-01 through B-08)."""

import json
import threading
from datetime import datetime, timedelta

import pytest
from django.db import IntegrityError, close_old_connections
from django.test import Client

from billing.models import Checkout, CreditLedger
from billing.services import sign
from bookings.models import Booking, Suspension, WaitlistEntry
from core import clock
from memberships import services as membership_services
from memberships.models import Membership, MembershipPause, MembershipPauseEvent, Renewal

pytestmark = pytest.mark.django_db

T0 = datetime.fromisoformat("2026-01-31T09:00:00+07:00")


@pytest.fixture
def now():
    clock.set_override(T0)
    return T0


def at(t):
    clock.set_override(t)


def webhook(api, **body):
    raw = json.dumps(body).encode()
    return api.post(
        "/api/payments/webhook",
        raw,
        content_type="application/json",
        HTTP_X_FAKEPAY_SIGNATURE=sign(raw),
    )


@pytest.fixture
def plan(admin_api):
    r = admin_api.post(
        "/api/admin/plans",
        {"name": "Không giới hạn", "priceVnd": 1200000, "maxBookingsPerDay": 1},
        format="json",
    )
    assert r.status_code == 201, r.json()
    return r.json()


def subscribe_user(api, user_api, plan, event_id):
    r = user_api.post(f"/api/plans/{plan['id']}/checkout")
    assert r.status_code == 201, r.json()
    cid = r.json()["checkoutId"]
    out = webhook(
        api,
        eventId=event_id,
        type="subscription.succeeded",
        checkoutId=cid,
        amountVnd=plan["priceVnd"],
    )
    assert out.status_code == 200 and out.json()["outcome"] == "paid"
    return Membership.objects.filter(checkout_id=cid).get()


@pytest.fixture
def subscribed(now, api, member_api, plan):
    return subscribe_user(api, member_api, plan, "evt_sub_pause_main")


def run_jobs(api):
    return api.post("/__test/jobs/run").json()["ran"]


def web_login(user, password="password-123") -> Client:
    c = Client()
    r = c.post("/login", {"email": user.email, "password": password})
    assert r.status_code == 302
    return c


# --- B-01: Pause request validation, eligibility, concurrency, authorization, no early resume ----------------


@pytest.mark.parametrize("days", [7, 14])
def test_b01_accepts_7_and_14_days(now, api, member_api, plan, days):
    m = subscribe_user(api, member_api, plan, f"evt_sub_b01_{days}")
    t_pause = T0 + timedelta(days=5)
    at(t_pause)
    r = member_api.post("/api/me/membership/pause", {"days": days}, format="json")
    assert r.status_code == 200, r.json()
    body = r.json()
    assert body["pauseStartsAt"] == clock.iso(t_pause)
    assert body["pauseEndsAt"] == clock.iso(t_pause + timedelta(days=days))
    assert body["periodEnd"] == clock.iso(m.period_end + timedelta(days=days))


@pytest.mark.parametrize("bad_days", [6, 15, 0, -3, 7.5, "7", "abc", True, None])
def test_b01_rejects_out_of_range_fractional_nonnumeric_days(now, subscribed, member_api, bad_days):
    orig_end = subscribed.period_end
    r = member_api.post("/api/me/membership/pause", {"days": bad_days}, format="json")
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "days" in r.json()["error"]["fields"]
    subscribed.refresh_from_db()
    assert subscribed.period_end == orig_end
    assert MembershipPause.objects.count() == 0


def test_b01_rejects_pending_renewal(now, subscribed, api, member_api):
    at(subscribed.period_end - timedelta(days=2))
    assert run_jobs(api) >= 1
    assert Renewal.objects.filter(membership=subscribed, status=Renewal.Status.PENDING).exists()
    orig_end = subscribed.period_end
    r = member_api.post("/api/me/membership/pause", {"days": 7}, format="json")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RENEWAL_PENDING"
    subscribed.refresh_from_db()
    assert subscribed.period_end == orig_end
    assert MembershipPause.objects.count() == 0


def test_b01_rejects_grace_expired_and_unpaid(now, api, make_user, client_for, plan):
    # Unpaid checkout only (no paid membership yet)
    u_unpaid = make_user("member", name="Unpaid")
    unpaid_api = client_for(u_unpaid)
    assert unpaid_api.post(f"/api/plans/{plan['id']}/checkout").status_code == 201
    r_unpaid = unpaid_api.post("/api/me/membership/pause", {"days": 7}, format="json")
    assert r_unpaid.status_code == 404
    assert r_unpaid.json()["error"]["code"] == "NOT_FOUND"

    # Unpaid checkout attached to membership row directly
    u_unpaid2 = make_user("member", name="Unpaid2")
    unpaid2_api = client_for(u_unpaid2)
    cid = unpaid2_api.post(f"/api/plans/{plan['id']}/checkout").json()["checkoutId"]
    ck = Checkout.objects.get(pk=cid)
    Membership.objects.create(
        user=u_unpaid2,
        plan_id=plan["id"],
        checkout=ck,
        price_vnd=plan["priceVnd"],
        max_bookings_per_day=1,
        started_at=T0,
        period_start=T0,
        period_end=T0 + timedelta(days=28),
    )
    r_unpaid2 = unpaid2_api.post("/api/me/membership/pause", {"days": 7}, format="json")
    assert r_unpaid2.status_code == 409
    assert r_unpaid2.json()["error"]["code"] == "MEMBERSHIP_NOT_ACTIVE"

    # Grace membership
    u_grace = make_user("member", name="Grace")
    grace_api = client_for(u_grace)
    m_grace = subscribe_user(api, grace_api, plan, "evt_sub_grace_b01")
    at(m_grace.period_end + timedelta(hours=1))
    run_jobs(api)
    m_grace.refresh_from_db()
    assert m_grace.status == Membership.Status.GRACE
    r_grace = grace_api.post("/api/me/membership/pause", {"days": 7}, format="json")
    assert r_grace.status_code == 409
    assert r_grace.json()["error"]["code"] == "MEMBERSHIP_IN_GRACE"

    # Expired membership
    at(m_grace.period_end + timedelta(days=4))
    run_jobs(api)
    m_grace.refresh_from_db()
    assert m_grace.status == Membership.Status.EXPIRED
    r_exp = grace_api.post("/api/me/membership/pause", {"days": 7}, format="json")
    assert r_exp.status_code == 409
    assert r_exp.json()["error"]["code"] == "MEMBERSHIP_EXPIRED"
    assert MembershipPause.objects.count() == 0


def test_b01_rejects_second_pause_same_paid_cycle(now, subscribed, member_api):
    at(T0 + timedelta(days=2))
    r1 = member_api.post("/api/me/membership/pause", {"days": 7}, format="json")
    assert r1.status_code == 200
    revised_end = r1.json()["periodEnd"]

    # During pause
    r2 = member_api.post("/api/me/membership/pause", {"days": 7}, format="json")
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "ALREADY_PAUSED"

    # After resume, still in the same paid cycle
    at(T0 + timedelta(days=10))
    r3 = member_api.post("/api/me/membership/pause", {"days": 7}, format="json")
    assert r3.status_code == 409
    assert r3.json()["error"]["code"] == "ALREADY_PAUSED"

    subscribed.refresh_from_db()
    assert clock.iso(subscribed.period_end) == revised_end
    assert MembershipPause.objects.filter(membership=subscribed).count() == 1


@pytest.mark.django_db(transaction=True)
def test_b01_concurrent_requests_one_succeeds_other_rejected(now, subscribed, member):
    orig_end = subscribed.period_end
    barrier = threading.Barrier(2)
    results = []

    def worker():
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            try:
                membership_services.pause_membership(member, {"days": 7})
                results.append(("ok", None))
            except Exception as exc:  # noqa: BLE001
                results.append(("err", getattr(exc, "code", type(exc).__name__)))
        finally:
            close_old_connections()

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert sorted(r[0] for r in results) == ["err", "ok"]
    assert [r[1] for r in results if r[0] == "err"] == ["ALREADY_PAUSED"]
    subscribed.refresh_from_db()
    assert subscribed.period_end == orig_end + timedelta(days=7)
    assert MembershipPause.objects.filter(membership=subscribed).count() == 1


def test_b01_cannot_pause_other_members_membership(now, subscribed, api, make_user, client_for, plan):
    other = make_user("member", name="Other Member")
    other_api = client_for(other)
    other_m = subscribe_user(api, other_api, plan, "evt_sub_other_b01")
    orig_sub_end = subscribed.period_end
    orig_other_end = other_m.period_end

    # Attempting to pass another memberId or membershipId is rejected with no state change
    r1 = other_api.post("/api/me/membership/pause", {"days": 7, "memberId": subscribed.user_id}, format="json")
    assert r1.status_code == 403
    assert r1.json()["error"]["code"] == "FORBIDDEN"

    r2 = other_api.post("/api/me/membership/pause", {"days": 7, "membershipId": subscribed.id}, format="json")
    assert r2.status_code == 403
    assert r2.json()["error"]["code"] == "FORBIDDEN"

    subscribed.refresh_from_db()
    other_m.refresh_from_db()
    assert subscribed.period_end == orig_sub_end
    assert other_m.period_end == orig_other_end
    assert MembershipPause.objects.count() == 0


@pytest.mark.parametrize("role, status", [(None, 401), ("admin", 403), ("instructor", 403), ("member", 200)])
def test_b01_pause_endpoint_authorization(now, subscribed, api, client_for, make_user, admin, member, role, status):
    if role is None:
        client = api
    elif role == "admin":
        client = client_for(admin)
    elif role == "member":
        client = client_for(member)
    else:
        client = client_for(make_user(role))
    r = client.post("/api/me/membership/pause", {"days": 7}, format="json")
    assert r.status_code == status
    if status in (401, 403):
        assert r.json()["error"]["code"] == {401: "UNAUTHENTICATED", 403: "FORBIDDEN"}[status]


def test_b01_no_early_or_retroactive_resume(now, subscribed, member_api):
    assert member_api.post("/api/me/membership/pause", {"days": 10}, format="json").status_code == 200
    assert member_api.post("/api/me/membership/resume", {}, format="json").status_code == 404
    assert member_api.delete("/api/me/membership/pause").status_code == 405
    assert member_api.patch("/api/me/membership/pause", {"days": 7}, format="json").status_code == 405
    assert membership_services.is_paused(subscribed, T0 + timedelta(days=5)) is True


# --- B-02: Pause timing, paid end extension, F4 anchor & accumulated offset, no renewal during pause ---------


def test_b02_pause_window_start_inclusive_resume_exclusive(now, subscribed, member_api):
    t_start = T0 + timedelta(days=3)
    at(t_start)
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    t_resume = t_start + timedelta(days=7)

    assert membership_services.is_paused(subscribed, t_start) is True
    assert membership_services.is_paused(subscribed, t_resume - timedelta(seconds=1)) is True
    assert membership_services.is_paused(subscribed, t_resume) is False
    assert membership_services.usable(subscribed.user_id, t_start) is None
    assert membership_services.usable(subscribed.user_id, t_resume - timedelta(seconds=1)) is None
    assert membership_services.usable(subscribed.user_id, t_resume) is not None


def test_b02_paid_end_extended_exactly_once(now, subscribed, member_api):
    orig_end = subscribed.period_end
    at(T0 + timedelta(days=4))
    r = member_api.post("/api/me/membership/pause", {"days": 9}, format="json")
    assert r.status_code == 200
    assert r.json()["periodEnd"] == clock.iso(orig_end + timedelta(days=9))
    subscribed.refresh_from_db()
    assert subscribed.period_end == orig_end + timedelta(days=9)
    assert subscribed.pause_offset_days == 9


def test_b02_renewal_follows_revised_end_f4_anchor_preserved(now, subscribed, api, member_api):
    # started_at = 2026-01-31T09:00+07:00, period_end = 2026-02-28T09:00+07:00
    at(T0 + timedelta(days=5))
    assert member_api.post("/api/me/membership/pause", {"days": 10}, format="json").status_code == 200
    subscribed.refresh_from_db()
    assert clock.iso(subscribed.period_end) == "2026-03-10T09:00:00+07:00"

    # Renew 2 days before revised period_end (2026-03-08)
    at(datetime.fromisoformat("2026-03-08T09:00:00+07:00"))
    run_jobs(api)
    ren = Renewal.objects.get(membership=subscribed, status=Renewal.Status.PENDING)
    out = webhook(
        api,
        eventId="evt_ren_b02_anchor",
        type="renewal.succeeded",
        renewalId=str(ren.id),
        membershipId=subscribed.id,
        amountVnd=subscribed.price_vnd,
    )
    assert out.json()["outcome"] == "renewed"
    subscribed.refresh_from_db()
    # F4 anchor for month 2 from Jan 31 is Mar 31, plus 10-day pause offset = Apr 10
    assert clock.iso(subscribed.period_start) == "2026-03-10T09:00:00+07:00"
    assert clock.iso(subscribed.period_end) == "2026-04-10T09:00:00+07:00"


def test_b02_accumulated_pause_offset_preserved(now, subscribed, api, member_api):
    # Cycle 1: pause 10 days -> period_end = Mar 10
    at(T0 + timedelta(days=5))
    assert member_api.post("/api/me/membership/pause", {"days": 10}, format="json").status_code == 200
    # Renew cycle 1 -> cycle 2 period_end = Mar 31 + 10d = Apr 10
    at(datetime.fromisoformat("2026-03-08T09:00:00+07:00"))
    run_jobs(api)
    ren1 = Renewal.objects.get(membership=subscribed, status=Renewal.Status.PENDING)
    assert webhook(
        api,
        eventId="evt_ren_b02_acc_1",
        type="renewal.succeeded",
        renewalId=str(ren1.id),
        membershipId=subscribed.id,
        amountVnd=subscribed.price_vnd,
    ).json()["outcome"] == "renewed"

    # Cycle 2: pause 7 days -> period_end = Apr 17, accumulated offset = 17 days
    at(datetime.fromisoformat("2026-03-15T09:00:00+07:00"))
    r2 = member_api.post("/api/me/membership/pause", {"days": 7}, format="json")
    assert r2.status_code == 200
    assert r2.json()["periodEnd"] == "2026-04-17T09:00:00+07:00"

    # Renew cycle 2 -> cycle 3 period_end = add_months(Jan 31, 3) + 17d = Apr 30 + 17d = May 17
    at(datetime.fromisoformat("2026-04-15T09:00:00+07:00"))
    run_jobs(api)
    ren2 = Renewal.objects.get(membership=subscribed, status=Renewal.Status.PENDING)
    assert webhook(
        api,
        eventId="evt_ren_b02_acc_2",
        type="renewal.succeeded",
        renewalId=str(ren2.id),
        membershipId=subscribed.id,
        amountVnd=subscribed.price_vnd,
    ).json()["outcome"] == "renewed"
    subscribed.refresh_from_db()
    assert subscribed.pause_offset_days == 17
    assert clock.iso(subscribed.period_end) == "2026-05-17T09:00:00+07:00"


def test_b02_no_renewal_attempt_during_pause(now, subscribed, api, member_api):
    # Pause 4 days before original period_end for 7 days
    at(subscribed.period_end - timedelta(days=4))
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    # Tick during the pause (even past the original period_end - 3 days)
    at(T0 + timedelta(days=26))
    run_jobs(api)
    assert Renewal.objects.filter(membership=subscribed).count() == 0
    # Even the FakePay test hook refuses to start a renewal during pause
    r = api.post("/__test/fakepay/renewal", {"membershipId": subscribed.id, "outcome": "succeeded"}, format="json")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "MEMBERSHIP_PAUSED"


# --- B-03: Direct booking during pause uses credits, rejects insufficient balance, enforces suspension -------


def test_b03_api_direct_booking_uses_credits_no_free_booking(
    now, subscribed, member, member_api, make_class, give_credits
):
    give_credits(member, 5)
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    cls = make_class(starts_at=T0 + timedelta(days=2), credit_cost=2)

    r = member_api.post(f"/api/classes/{cls.id}/bookings")
    assert r.status_code == 201, r.json()
    b = Booking.objects.get(pk=r.json()["id"])
    assert b.membership_id is None
    assert b.credits_paid == 2
    assert r.json()["creditsPaid"] == 2
    member.refresh_from_db()
    assert member.credit_balance == 3
    entry = CreditLedger.objects.get(user=member, reason="booking")
    assert entry.delta == -2 and entry.ref == f"booking:{b.id}"


def test_b03_web_shows_credit_option_during_pause(now, subscribed, member, member_api, make_class, give_credits):
    give_credits(member, 3)
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    cls = make_class(starts_at=T0 + timedelta(days=2), credit_cost=2)

    web = web_login(member)
    page = web.get("/classes")
    assert page.status_code == 200
    assert b'data-testid="pause-credit-notice"' in page.content
    assert "Đặt bằng 2 buổi".encode() in page.content

    book_res = web.post(f"/classes/{cls.id}/book", {"back": "/classes"})
    assert book_res.status_code == 302
    member.refresh_from_db()
    assert member.credit_balance == 1
    b = Booking.objects.get(user=member, studio_class=cls)
    assert b.membership_id is None and b.credits_paid == 2


def test_b03_insufficient_credits_rejected_as_usual(now, subscribed, member, member_api, make_class, give_credits):
    give_credits(member, 1)
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    cls = make_class(starts_at=T0 + timedelta(days=2), credit_cost=2)

    r = member_api.post(f"/api/classes/{cls.id}/bookings")
    assert r.status_code == 402
    assert r.json()["error"]["code"] == "INSUFFICIENT_CREDITS"
    assert Booking.objects.filter(user=member, studio_class=cls).count() == 0
    assert CreditLedger.objects.filter(user=member, reason="booking").count() == 0


def test_b03_existing_suspension_still_blocks_booking(now, subscribed, member, member_api, make_class, give_credits):
    give_credits(member, 5)
    Suspension.objects.create(user=member, started_at=T0 - timedelta(days=1), until=T0 + timedelta(days=10))
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    cls = make_class(starts_at=T0 + timedelta(days=2), credit_cost=1)

    r = member_api.post(f"/api/classes/{cls.id}/bookings")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "BOOKING_SUSPENDED"
    assert Booking.objects.filter(user=member, studio_class=cls).count() == 0


# --- B-04: Cancel future membership bookings inside pause, free seats, no penalty, keep outside & credit -----


def test_b04_cancels_membership_bookings_inside_pause(now, subscribed, member, member_api, make_class):
    cls_in_1 = make_class(title="Inside 1", starts_at=T0 + timedelta(hours=12))  # <24h notice
    cls_in_2 = make_class(title="Inside 2", starts_at=T0 + timedelta(days=6, hours=23))
    b1 = Booking.objects.get(pk=member_api.post(f"/api/classes/{cls_in_1.id}/bookings").json()["id"])
    b2 = Booking.objects.get(pk=member_api.post(f"/api/classes/{cls_in_2.id}/bookings").json()["id"])

    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    b1.refresh_from_db()
    b2.refresh_from_db()
    assert b1.status == Booking.Status.CANCELLED and b1.refund_reason == "MEMBERSHIP_PAUSED"
    assert b2.status == Booking.Status.CANCELLED and b2.refund_reason == "MEMBERSHIP_PAUSED"


def test_b04_seats_freed_via_normal_release_process(
    now, subscribed, member, member_api, make_user, client_for, make_class, give_credits
):
    waiter = make_user("member", name="Waiter")
    give_credits(waiter, 5)
    waiter_api = client_for(waiter)

    cls = make_class(starts_at=T0 + timedelta(days=2), capacity=1, credit_cost=1)
    assert member_api.post(f"/api/classes/{cls.id}/bookings").status_code == 201
    assert waiter_api.post(f"/api/classes/{cls.id}/waitlist").status_code == 201

    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    entry = WaitlistEntry.objects.get(user=waiter, studio_class=cls)
    assert entry.status == WaitlistEntry.Status.PROMOTED
    assert Booking.objects.filter(user=waiter, studio_class=cls, status=Booking.Status.BOOKED).exists()


def test_b04_no_penalty_and_zero_credits_returned(now, subscribed, member, member_api, make_class):
    # Class starts in 1 hour (normally <24h late cancel), must NOT be late_cancelled or penalised
    cls = make_class(starts_at=T0 + timedelta(hours=1), credit_cost=2)
    b = Booking.objects.get(pk=member_api.post(f"/api/classes/{cls.id}/bookings").json()["id"])

    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    b.refresh_from_db()
    assert b.status == Booking.Status.CANCELLED
    assert b.status != Booking.Status.LATE_CANCELLED
    assert b.refunded_credits == 0
    assert Suspension.objects.filter(user=member).count() == 0
    assert CreditLedger.objects.filter(user=member).count() == 0
    member.refresh_from_db()
    assert member.credit_balance == 0


def test_b04_bookings_outside_pause_unchanged(now, subscribed, member_api, make_class):
    cls_at_resume = make_class(title="At Resume", starts_at=T0 + timedelta(days=7))
    cls_after = make_class(title="After Resume", starts_at=T0 + timedelta(days=9))
    b_resume = Booking.objects.get(pk=member_api.post(f"/api/classes/{cls_at_resume.id}/bookings").json()["id"])
    b_after = Booking.objects.get(pk=member_api.post(f"/api/classes/{cls_after.id}/bookings").json()["id"])

    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    b_resume.refresh_from_db()
    b_after.refresh_from_db()
    assert b_resume.status == Booking.Status.BOOKED
    assert b_after.status == Booking.Status.BOOKED


def test_b04_credit_paid_bookings_unchanged(now, api, member, member_api, plan, make_class, give_credits):
    # Make a credit-paid booking before subscribing, then subscribe and pause
    give_credits(member, 5)
    cls_credit = make_class(title="Credit Class", starts_at=T0 + timedelta(days=2), credit_cost=2)
    b_credit = Booking.objects.get(pk=member_api.post(f"/api/classes/{cls_credit.id}/bookings").json()["id"])
    assert b_credit.membership_id is None and b_credit.credits_paid == 2

    subscribe_user(api, member_api, plan, "evt_sub_b04_credit")
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    b_credit.refresh_from_db()
    assert b_credit.status == Booking.Status.BOOKED
    assert b_credit.credits_paid == 2


def test_b04_cancellation_idempotent_on_retry(now, subscribed, member_api, make_class):
    cls = make_class(starts_at=T0 + timedelta(days=2))
    b = Booking.objects.get(pk=member_api.post(f"/api/classes/{cls.id}/bookings").json()["id"])
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200

    pause = MembershipPause.objects.get(membership=subscribed)
    assert membership_services.apply_pause_effects(pause.id, T0) == 0
    assert MembershipPauseEvent.objects.filter(
        pause=pause, event_type="booking_cancelled", target_key=f"booking:{b.id}"
    ).count() == 1


# --- B-05: Waitlist place & order kept, skip during pause, revoke held offer to next in line -----------------


def test_b05_waitlist_place_and_order_kept(
    now, subscribed, member, member_api, make_user, client_for, make_class, give_credits
):
    holder = make_user("member", name="Holder")
    other = make_user("member", name="Other")
    give_credits(holder, 5)
    give_credits(other, 5)
    cls = make_class(starts_at=T0 + timedelta(days=3), capacity=1)
    assert client_for(holder).post(f"/api/classes/{cls.id}/bookings").status_code == 201
    e1 = member_api.post(f"/api/classes/{cls.id}/waitlist").json()
    e2 = client_for(other).post(f"/api/classes/{cls.id}/waitlist").json()
    assert e1["position"] == 1 and e2["position"] == 2

    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    entry1 = WaitlistEntry.objects.get(pk=e1["entryId"])
    entry2 = WaitlistEntry.objects.get(pk=e2["entryId"])
    assert entry1.status == WaitlistEntry.Status.WAITING
    assert entry1.id < entry2.id


def test_b05_paused_member_skipped_on_promotion(
    now, subscribed, member, member_api, make_user, client_for, make_class, give_credits
):
    holder = make_user("member", name="Holder")
    next_m = make_user("member", name="Next")
    give_credits(holder, 5)
    give_credits(next_m, 5)
    give_credits(member, 5)  # even with credits, paused member is skipped on waitlist promotion
    holder_api = client_for(holder)
    next_api = client_for(next_m)

    cls = make_class(starts_at=T0 + timedelta(days=3), capacity=1)
    b_holder = holder_api.post(f"/api/classes/{cls.id}/bookings").json()["id"]
    e_paused = member_api.post(f"/api/classes/{cls.id}/waitlist").json()["entryId"]
    e_next = next_api.post(f"/api/classes/{cls.id}/waitlist").json()["entryId"]

    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    assert holder_api.delete(f"/api/bookings/{b_holder}").status_code == 200

    entry_paused = WaitlistEntry.objects.get(pk=e_paused)
    entry_next = WaitlistEntry.objects.get(pk=e_next)
    assert entry_paused.status == WaitlistEntry.Status.WAITING
    assert entry_next.status == WaitlistEntry.Status.PROMOTED
    assert Booking.objects.filter(user=next_m, studio_class=cls, status=Booking.Status.BOOKED).exists()
    assert not Booking.objects.filter(user=member, studio_class=cls, status=Booking.Status.BOOKED).exists()


def test_b05_held_offer_taken_back_and_reoffered_to_next(
    now, subscribed, member, member_api, make_user, client_for, make_class, give_credits
):
    holder = make_user("member", name="Holder")
    next_m = make_user("member", name="Next")
    give_credits(holder, 5)
    give_credits(next_m, 5)
    holder_api = client_for(holder)
    next_api = client_for(next_m)

    # Class starts within 2 hours -> freeing spot creates a 30-min offer
    cls = make_class(starts_at=T0 + timedelta(hours=1, minutes=30), capacity=1)
    b_holder = holder_api.post(f"/api/classes/{cls.id}/bookings").json()["id"]
    e_paused = member_api.post(f"/api/classes/{cls.id}/waitlist").json()["entryId"]
    e_next = next_api.post(f"/api/classes/{cls.id}/waitlist").json()["entryId"]

    assert holder_api.delete(f"/api/bookings/{b_holder}").status_code == 200
    entry_paused = WaitlistEntry.objects.get(pk=e_paused)
    assert entry_paused.status == WaitlistEntry.Status.OFFERED
    assert entry_paused.offered_via_membership is True

    # Pause starts -> held free offer is taken back, member stays WAITING at original id, next gets OFFERED
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    entry_paused.refresh_from_db()
    entry_next = WaitlistEntry.objects.get(pk=e_next)
    assert entry_paused.status == WaitlistEntry.Status.WAITING
    assert entry_paused.offered_at is None and entry_paused.offer_expires_at is None
    assert entry_next.status == WaitlistEntry.Status.OFFERED
    assert Suspension.objects.filter(user=member).count() == 0
    pause = MembershipPause.objects.get(membership=subscribed)
    assert MembershipPauseEvent.objects.filter(
        pause=pause, event_type="offer_revoked", target_key=f"waitlist:{e_paused}"
    ).count() == 1


def test_b05_no_free_offer_granted_during_pause(
    now, subscribed, member, member_api, make_user, client_for, make_class, give_credits
):
    holder = make_user("member", name="Holder")
    next_m = make_user("member", name="Next")
    give_credits(holder, 5)
    give_credits(next_m, 5)
    holder_api = client_for(holder)
    next_api = client_for(next_m)

    cls = make_class(starts_at=T0 + timedelta(hours=1, minutes=30), capacity=1)
    b_holder = holder_api.post(f"/api/classes/{cls.id}/bookings").json()["id"]
    e_paused = member_api.post(f"/api/classes/{cls.id}/waitlist").json()["entryId"]
    e_next = next_api.post(f"/api/classes/{cls.id}/waitlist").json()["entryId"]

    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    assert holder_api.delete(f"/api/bookings/{b_holder}").status_code == 200

    assert WaitlistEntry.objects.get(pk=e_paused).status == WaitlistEntry.Status.WAITING
    assert WaitlistEntry.objects.get(pk=e_next).status == WaitlistEntry.Status.OFFERED


def test_b05_queue_handling_idempotent_on_retry(
    now, subscribed, member, member_api, make_user, client_for, make_class, give_credits
):
    holder = make_user("member", name="Holder")
    next_m = make_user("member", name="Next")
    give_credits(holder, 5)
    give_credits(next_m, 5)
    holder_api = client_for(holder)
    next_api = client_for(next_m)

    cls = make_class(starts_at=T0 + timedelta(hours=1, minutes=30), capacity=1)
    b_holder = holder_api.post(f"/api/classes/{cls.id}/bookings").json()["id"]
    e_paused = member_api.post(f"/api/classes/{cls.id}/waitlist").json()["entryId"]
    e_next = next_api.post(f"/api/classes/{cls.id}/waitlist").json()["entryId"]
    assert holder_api.delete(f"/api/bookings/{b_holder}").status_code == 200

    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    pause = MembershipPause.objects.get(membership=subscribed)
    assert membership_services.apply_pause_effects(pause.id, T0) == 0
    assert MembershipPauseEvent.objects.filter(
        pause=pause, event_type="offer_revoked", target_key=f"waitlist:{e_paused}"
    ).count() == 1
    assert WaitlistEntry.objects.get(pk=e_next).status == WaitlistEntry.Status.OFFERED


# --- B-06: Automatic resume, daily limit, F4 grace/expiry, F1 order, credit booking stays credit -------------


def test_b06_benefits_resume_automatically_at_resume_time(now, subscribed, member, member_api, make_class):
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    at(T0 + timedelta(days=7))  # exact resume instant, no job run or member action needed
    cls = make_class(starts_at=T0 + timedelta(days=8), credit_cost=2)
    r = member_api.post(f"/api/classes/{cls.id}/bookings")
    assert r.status_code == 201
    b = Booking.objects.get(pk=r.json()["id"])
    assert b.membership_id == subscribed.id and b.credits_paid == 0


def test_b06_studio_local_daily_limit_preserved(now, subscribed, member_api, make_class):
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    at(T0 + timedelta(days=7))
    day = T0 + timedelta(days=8)
    c1 = make_class(title="Morning", starts_at=day)
    c2 = make_class(title="Evening", starts_at=day + timedelta(hours=6))
    assert member_api.post(f"/api/classes/{c1.id}/bookings").status_code == 201
    r2 = member_api.post(f"/api/classes/{c2.id}/bookings")
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "DAILY_LIMIT"


def test_b06_f4_grace_and_expiry_rules_preserved(now, subscribed, api, member_api):
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    subscribed.refresh_from_db()
    rev_end = subscribed.period_end  # Feb 28 + 7d = Mar 7

    # At revised period_end -> grace
    at(rev_end)
    run_jobs(api)
    subscribed.refresh_from_db()
    assert subscribed.status == Membership.Status.GRACE

    # At revised period_end + 3 days -> expired
    at(rev_end + timedelta(days=3))
    run_jobs(api)
    subscribed.refresh_from_db()
    assert subscribed.status == Membership.Status.EXPIRED


def test_b06_f1_order_for_other_members_preserved(
    now, subscribed, member, member_api, make_user, client_for, make_class, give_credits
):
    holder = make_user("member", name="Holder")
    m2 = make_user("member", name="M2")
    m3 = make_user("member", name="M3")
    for u in (holder, m2, m3):
        give_credits(u, 5)
    holder_api, m2_api, m3_api = client_for(holder), client_for(m2), client_for(m3)

    cls = make_class(starts_at=T0 + timedelta(days=10), capacity=2)
    b1 = holder_api.post(f"/api/classes/{cls.id}/bookings").json()["id"]
    b2 = m2_api.post(f"/api/classes/{cls.id}/bookings").json()["id"]
    e_paused = member_api.post(f"/api/classes/{cls.id}/waitlist").json()["entryId"]
    e_m3 = m3_api.post(f"/api/classes/{cls.id}/waitlist").json()["entryId"]

    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    # During pause, holder cancels -> m3 promoted (paused member skipped)
    assert holder_api.delete(f"/api/bookings/{b1}").status_code == 200
    assert WaitlistEntry.objects.get(pk=e_m3).status == WaitlistEntry.Status.PROMOTED
    assert WaitlistEntry.objects.get(pk=e_paused).status == WaitlistEntry.Status.WAITING

    # After resume, m2 cancels -> paused member is now promoted with free membership booking!
    at(T0 + timedelta(days=7))
    assert m2_api.delete(f"/api/bookings/{b2}").status_code == 200
    e_p = WaitlistEntry.objects.get(pk=e_paused)
    assert e_p.status == WaitlistEntry.Status.PROMOTED
    assert e_p.booking.membership_id == subscribed.id and e_p.booking.credits_paid == 0


def test_b06_pause_credit_booking_remains_credit(now, subscribed, member, member_api, make_class, give_credits, api):
    give_credits(member, 5)
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    cls = make_class(starts_at=T0 + timedelta(days=8), credit_cost=2)
    b_id = member_api.post(f"/api/classes/{cls.id}/bookings").json()["id"]

    at(T0 + timedelta(days=7))
    run_jobs(api)
    b = Booking.objects.get(pk=b_id)
    assert b.membership_id is None and b.credits_paid == 2
    member.refresh_from_db()
    assert member.credit_balance == 3


def test_b06_resume_idempotent(now, subscribed, api, member_api):
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    pause = MembershipPause.objects.get(membership=subscribed)
    at(T0 + timedelta(days=7))
    assert membership_services.resume_paused(clock.now()) == 1
    assert membership_services.resume_paused(clock.now()) == 0
    pause.refresh_from_db()
    assert pause.status == MembershipPause.Status.RESUMED
    assert MembershipPauseEvent.objects.filter(pause=pause, event_type="pause_resumed").count() == 1


# --- B-07: One pause per cycle, replay/worker/late-provider idempotency, API & web display -------------------


def test_b07_one_pause_record_per_paid_cycle(now, subscribed, member_api):
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    assert MembershipPause.objects.filter(membership=subscribed, paid_cycle_id=subscribed.periods).count() == 1
    with pytest.raises(IntegrityError):
        MembershipPause.objects.create(
            user=subscribed.user,
            membership=subscribed,
            paid_cycle_id=subscribed.periods,
            starts_at=T0,
            ends_at=T0 + timedelta(days=7),
            duration_days=7,
            original_period_end=subscribed.period_end,
            revised_period_end=subscribed.period_end + timedelta(days=7),
            created_at=T0,
        )


def test_b07_repeated_member_request_rejects_no_write(now, subscribed, member_api):
    r1 = member_api.post("/api/me/membership/pause", {"days": 8}, format="json")
    assert r1.status_code == 200
    end_after_first = r1.json()["periodEnd"]
    events_before = MembershipPauseEvent.objects.count()

    r2 = member_api.post("/api/me/membership/pause", {"days": 8}, format="json")
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "ALREADY_PAUSED"
    subscribed.refresh_from_db()
    assert clock.iso(subscribed.period_end) == end_after_first
    assert MembershipPauseEvent.objects.count() == events_before


def test_b07_worker_tick_replay_no_duplicate_writes(now, subscribed, api, member_api, make_class):
    cls = make_class(starts_at=T0 + timedelta(days=2))
    assert member_api.post(f"/api/classes/{cls.id}/bookings").status_code == 201
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    subscribed.refresh_from_db()
    revised_end = subscribed.period_end

    for _ in range(3):
        run_jobs(api)
    at(T0 + timedelta(days=7))
    for _ in range(3):
        run_jobs(api)

    subscribed.refresh_from_db()
    assert subscribed.period_end == revised_end
    pause = MembershipPause.objects.get(membership=subscribed)
    assert MembershipPauseEvent.objects.filter(pause=pause, event_type="pause_started").count() == 1
    assert MembershipPauseEvent.objects.filter(pause=pause, event_type="booking_cancelled").count() == 1
    assert MembershipPauseEvent.objects.filter(pause=pause, event_type="pause_resumed").count() == 1


def test_b07_late_provider_event_no_double_extension(now, subscribed, api, member_api):
    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    subscribed.refresh_from_db()
    # Renew after resume
    at(subscribed.period_end - timedelta(days=2))
    run_jobs(api)
    ren = Renewal.objects.get(membership=subscribed, status=Renewal.Status.PENDING)
    r1 = webhook(
        api,
        eventId="evt_b07_ren_1",
        type="renewal.succeeded",
        renewalId=str(ren.id),
        membershipId=subscribed.id,
        amountVnd=subscribed.price_vnd,
    )
    assert r1.json()["outcome"] == "renewed"
    subscribed.refresh_from_db()
    end_after_renew = subscribed.period_end

    # Duplicate eventId and new eventId for the already-succeeded renewal both do nothing
    r_dup = webhook(
        api,
        eventId="evt_b07_ren_1",
        type="renewal.succeeded",
        renewalId=str(ren.id),
        membershipId=subscribed.id,
        amountVnd=subscribed.price_vnd,
    )
    assert r_dup.json()["outcome"] == "duplicate"
    r_late = webhook(
        api,
        eventId="evt_b07_ren_2",
        type="renewal.succeeded",
        renewalId=str(ren.id),
        membershipId=subscribed.id,
        amountVnd=subscribed.price_vnd,
    )
    assert r_late.json()["outcome"] == "ignored_succeeded"
    subscribed.refresh_from_db()
    assert subscribed.period_end == end_after_renew


def test_b07_closed_renewal_not_resurrected(now, subscribed, api, member_api):
    # Create a renewal, cancel it via autoRenew=False, then pause, then deliver late webhook
    at(subscribed.period_end - timedelta(days=2))
    run_jobs(api)
    ren = Renewal.objects.get(membership=subscribed, status=Renewal.Status.PENDING)
    assert member_api.patch("/api/me/membership", {"autoRenew": False}, format="json").status_code == 200
    ren.refresh_from_db()
    assert ren.status == Renewal.Status.CANCELLED

    assert member_api.post("/api/me/membership/pause", {"days": 7}, format="json").status_code == 200
    subscribed.refresh_from_db()
    end_after_pause = subscribed.period_end

    late = webhook(
        api,
        eventId="evt_b07_closed_ren",
        type="renewal.succeeded",
        renewalId=str(ren.id),
        membershipId=subscribed.id,
        amountVnd=subscribed.price_vnd,
    )
    assert late.json()["outcome"] == "ignored_cancelled"
    ren.refresh_from_db()
    subscribed.refresh_from_db()
    assert ren.status == Renewal.Status.CANCELLED
    assert subscribed.period_end == end_after_pause


def test_b07_api_returns_period_end_pause_starts_at_pause_ends_at(now, subscribed, member_api):
    orig_end = subscribed.period_end
    at(T0 + timedelta(days=3))
    assert member_api.post("/api/me/membership/pause", {"days": 10}, format="json").status_code == 200
    body = member_api.get("/api/me/membership").json()
    assert body["pauseStartsAt"] == clock.iso(T0 + timedelta(days=3))
    assert body["pauseEndsAt"] == clock.iso(T0 + timedelta(days=13))
    assert body["periodEnd"] == clock.iso(orig_end + timedelta(days=10))


def test_b07_member_page_shows_pause_start_resume_and_revised_end(now, subscribed, member):
    orig_end = subscribed.period_end
    web = web_login(member)
    page_before = web.get("/me")
    assert page_before.status_code == 200
    assert b'name="days"' in page_before.content
    assert b'data-testid="pause-membership-form"' in page_before.content

    # Invalid days via web form shows error message and does not pause
    bad = web.post("/me/membership/pause", {"days": "6"}, follow=True)
    assert bad.status_code == 200
    assert MembershipPause.objects.count() == 0

    # Valid pause via web form
    ok = web.post("/me/membership/pause", {"days": "10"}, follow=True)
    assert ok.status_code == 200
    assert b'data-paused="1"' in ok.content
    assert b'data-testid="pause-starts-at"' in ok.content
    assert b'data-testid="pause-ends-at"' in ok.content
    assert clock.format_vi(T0).encode() in ok.content
    assert clock.format_vi(T0 + timedelta(days=10)).encode() in ok.content
    assert clock.format_vi(orig_end + timedelta(days=10)).encode() in ok.content


# --- B-08: Non-paused member representation unchanged apart from null pause fields ---------------------------


def test_b08_non_paused_member_representation_has_null_pause_fields(now, subscribed, member_api):
    body = member_api.get("/api/me/membership").json()
    assert body["pauseStartsAt"] is None
    assert body["pauseEndsAt"] is None
    assert body["periodEnd"] == "2026-02-28T09:00:00+07:00"
    assert set(body.keys()) == {
        "id",
        "memberId",
        "plan",
        "status",
        "priceVnd",
        "maxBookingsPerDay",
        "autoRenew",
        "startedAt",
        "periodStart",
        "periodEnd",
        "pauseStartsAt",
        "pauseEndsAt",
        "graceEndsAt",
        "expiredAt",
        "lastRenewal",
    }
