"""F4: monthly unlimited membership."""

import json
from datetime import datetime, timedelta

import pytest

from billing.services import sign
from bookings.models import Booking
from core import clock
from memberships.models import Membership, Renewal
from memberships.services import add_months

pytestmark = pytest.mark.django_db

T0 = datetime.fromisoformat("2026-01-31T09:00:00+07:00")
FAILED = "Gia hạn thất bại"


@pytest.fixture
def now():
    clock.set_override(T0)
    return T0


def at(t):
    clock.set_override(t)


def event(api, **body):
    raw = json.dumps(body).encode()
    return api.post("/api/payments/webhook", raw, content_type="application/json", HTTP_X_FAKEPAY_SIGNATURE=sign(raw))


@pytest.fixture
def provider(api, monkeypatch):
    """FakePay delivers its webhooks through the test client instead of HTTP."""
    from billing import fakepay

    monkeypatch.setattr(fakepay, "deliver", lambda body, sig: api.post(
        "/api/payments/webhook", body, content_type="application/json", HTTP_X_FAKEPAY_SIGNATURE=sig).status_code)


@pytest.fixture
def plan(admin_api):
    r = admin_api.post("/api/admin/plans", {"name": "Không giới hạn", "priceVnd": 1200000}, format="json")
    assert r.status_code == 201, r.json()
    return r.json()


def subscribe(api, member_api, plan, event_id="evt_sub"):
    r = member_api.post(f"/api/plans/{plan['id']}/checkout")
    assert r.status_code == 201, r.json()
    cid = r.json()["checkoutId"]
    out = event(api, eventId=event_id, type="subscription.succeeded", checkoutId=cid, amountVnd=plan["priceVnd"])
    assert out.status_code == 200
    return cid, out.json()["outcome"]


@pytest.fixture
def subscribed(now, api, member_api, plan):
    assert subscribe(api, member_api, plan)[1] == "paid"
    return Membership.objects.get()


def run_jobs(api):
    return api.post("/__test/jobs/run").json()["ran"]


def hook(api, membership_id, outcome):
    return api.post("/__test/fakepay/renewal", {"membershipId": membership_id, "outcome": outcome}, format="json")


# --- periods -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("start, months, end", [
    ("2026-01-31T09:00:00+07:00", 1, "2026-02-28T09:00:00+07:00"),
    ("2028-01-31T09:00:00+07:00", 1, "2028-02-29T09:00:00+07:00"),  # leap year
    ("2026-01-31T09:00:00+07:00", 2, "2026-03-31T09:00:00+07:00"),  # counted from the start: no drift
    ("2026-03-31T23:30:00+07:00", 1, "2026-04-30T23:30:00+07:00"),  # 16:30 UTC on the 31st; local day counts
    ("2026-12-15T08:00:00+07:00", 1, "2027-01-15T08:00:00+07:00"),
])
def test_period_ends_same_local_day_next_month_clamped(start, months, end):
    got = add_months(datetime.fromisoformat(start).astimezone(clock.studio_tz()), months)
    assert got == datetime.fromisoformat(end)


# --- plans and subscribing -----------------------------------------------------------------------------------


def test_admin_creates_plan_with_default_daily_limit(admin_api, plan):
    assert plan == {"id": plan["id"], "name": "Không giới hạn", "priceVnd": 1200000, "maxBookingsPerDay": 1,
                    "active": True}
    r = admin_api.post("/api/admin/plans", {"name": " ", "priceVnd": 0, "maxBookingsPerDay": 0}, format="json")
    assert r.status_code == 422
    assert set(r.json()["error"]["fields"]) == {"name", "priceVnd", "maxBookingsPerDay"}


def test_subscribe_through_fakepay_webhook(now, api, member, member_api, plan, outbox):
    cid, outcome = subscribe(api, member_api, plan)
    assert outcome == "paid"
    m = member_api.get("/api/me/membership").json()
    assert m["status"] == "active" and m["autoRenew"] is True and m["maxBookingsPerDay"] == 1
    assert m["periodStart"] == "2026-01-31T09:00:00+07:00" and m["periodEnd"] == "2026-02-28T09:00:00+07:00"
    assert m["plan"] == {"id": plan["id"], "name": "Không giới hạn"} and m["lastRenewal"] is None
    assert [x.subject for x in outbox] == ["Biên nhận thanh toán"]
    assert member_api.get("/api/me/credits").json() == {"balance": 0, "lots": [], "ledger": []}
    # The same eventId again does nothing, whatever its type (idempotency is by eventId across all types).
    again = event(api, eventId="evt_sub", type="renewal.failed", renewalId=cid, membershipId=1, amountVnd=1)
    assert again.json()["outcome"] == "duplicate"
    assert member_api.post(f"/api/plans/{plan['id']}/checkout").json()["error"]["code"] == "ALREADY_SUBSCRIBED"


def test_subscription_webhook_checks_type_and_amount(now, api, member_api, plan):
    cid = member_api.post(f"/api/plans/{plan['id']}/checkout").json()["checkoutId"]
    r = event(api, eventId="e1", type="checkout.succeeded", checkoutId=cid, amountVnd=plan["priceVnd"])
    assert r.json()["outcome"] == "type_mismatch"
    assert event(api, eventId="e2", type="subscription.succeeded", checkoutId=cid, amountVnd=1).json()["outcome"] \
        == "amount_mismatch"
    assert event(api, eventId="e3", type="subscription.failed", checkoutId=cid, amountVnd=1).json()["outcome"] \
        == "failed"
    assert member_api.get("/api/me/membership").status_code == 404
    bad = event(api, eventId="e4", type="renewal.succeeded", amountVnd=1)
    assert bad.status_code == 422 and set(bad.json()["error"]["fields"]) == {"renewalId", "membershipId"}


def test_two_paid_checkouts_start_one_membership(now, api, member_api, plan):
    first = member_api.post(f"/api/plans/{plan['id']}/checkout").json()["checkoutId"]
    second = member_api.post(f"/api/plans/{plan['id']}/checkout").json()["checkoutId"]
    ok = event(api, eventId="a", type="subscription.succeeded", checkoutId=first, amountVnd=plan["priceVnd"])
    dup = event(api, eventId="b", type="subscription.succeeded", checkoutId=second, amountVnd=plan["priceVnd"])
    assert (ok.json()["outcome"], dup.json()["outcome"]) == ("paid", "already_subscribed")
    assert Membership.objects.count() == 1


# --- booking through the membership --------------------------------------------------------------------------


def test_booking_is_free_and_limited_per_local_day(subscribed, member_api, make_class, give_credits, member):
    give_credits(member, 5)
    tz = clock.studio_tz()
    late = make_class(starts_at=datetime(2026, 2, 3, 23, 30, tzinfo=tz), credit_cost=3)
    same_day = make_class(starts_at=datetime(2026, 2, 3, 7, 0, tzinfo=tz))
    next_day = make_class(starts_at=datetime(2026, 2, 4, 0, 30, tzinfo=tz))
    r = member_api.post(f"/api/classes/{late.id}/bookings")
    assert r.status_code == 201 and r.json()["creditsPaid"] == 0
    assert Booking.objects.get(pk=r.json()["id"]).membership_id == subscribed.id
    full = member_api.post(f"/api/classes/{same_day.id}/bookings")
    assert full.status_code == 409 and full.json()["error"]["code"] == "DAILY_LIMIT"
    assert full.json()["error"]["maxBookingsPerDay"] == 1
    assert member_api.post(f"/api/classes/{next_day.id}/bookings").status_code == 201  # 00:30 is the next day
    assert member_api.get("/api/me/credits").json()["balance"] == 5  # untouched


def test_cancelling_membership_booking_refunds_nothing_and_late_rule_applies(subscribed, member_api, make_class,
                                                                               outbox):
    c = make_class(starts_at=T0 + timedelta(hours=5))
    other = make_class(starts_at=T0 + timedelta(hours=8))
    bid = member_api.post(f"/api/classes/{c.id}/bookings").json()["id"]
    r = member_api.delete(f"/api/bookings/{bid}")
    assert (r.json()["status"], r.json()["refundedCredits"]) == ("late_cancelled", 0)
    assert "không hoàn buổi" in outbox[-1].body
    assert member_api.get("/api/me/credits").json()["ledger"] == []
    # the cancelled booking no longer counts towards the day
    assert member_api.post(f"/api/classes/{other.id}/bookings").status_code == 201


def test_studio_cancelling_class_writes_no_ledger_row(subscribed, member_api, admin_api, make_class, outbox):
    c = make_class()
    member_api.post(f"/api/classes/{c.id}/bookings")
    assert admin_api.post(f"/api/admin/classes/{c.id}/cancel").status_code == 200
    assert member_api.get("/api/me/credits").json()["ledger"] == []
    assert "không trừ buổi" in outbox[-1].body


def test_waitlist_promotion_books_through_membership(subscribed, member, member_api, make_class, make_user,
                                                     give_credits, client_for):
    c = make_class(capacity=1, credit_cost=2)
    other = make_user("member")
    give_credits(other, 2)
    other_api = client_for(other)
    bid = other_api.post(f"/api/classes/{c.id}/bookings").json()["id"]
    assert member_api.post(f"/api/classes/{c.id}/waitlist").status_code == 201
    other_api.delete(f"/api/bookings/{bid}")
    b = Booking.objects.get(user=member, studio_class=c)
    assert (b.status, b.credits_paid, b.membership_id) == ("booked", 0, subscribed.id)


# --- renewal, grace and expiry -------------------------------------------------------------------------------


def test_renewal_failure_retries_daily_then_success_extends(subscribed, api, member_api, provider, outbox):
    end = subscribed.period_end
    at(end - timedelta(days=3, minutes=1))
    run_jobs(api)
    assert not Renewal.objects.exists()
    at(end - timedelta(days=3))
    run_jobs(api)
    first = Renewal.objects.get()
    assert first.status == "pending" and first.amount_vnd == 1200000
    r = hook(api, subscribed.id, "failed")
    assert r.status_code == 200 and r.json()["renewalStatus"] == "failed"
    assert outbox[-1].subject == FAILED
    at(end - timedelta(days=2, minutes=1))
    run_jobs(api)
    assert Renewal.objects.count() == 1  # not again within a day
    at(end - timedelta(days=2))
    run_jobs(api)
    assert Renewal.objects.filter(status="pending").count() == 1
    assert hook(api, subscribed.id, "succeeded").json()["renewalStatus"] == "succeeded"
    m = member_api.get("/api/me/membership").json()
    assert (m["status"], m["periodStart"], m["periodEnd"]) == (
        "active", "2026-02-28T09:00:00+07:00", "2026-03-31T09:00:00+07:00")  # anchored on the 31st
    assert m["lastRenewal"]["status"] == "succeeded"
    assert outbox[-1].subject == "Biên nhận thanh toán"


def test_grace_then_expiry_cancels_later_bookings(subscribed, api, member_api, make_class, provider, outbox):
    end = subscribed.period_end
    in_grace = make_class(starts_at=end + timedelta(days=1))
    after = make_class(starts_at=end + timedelta(days=5))
    at(end)
    run_jobs(api)
    assert member_api.get("/api/me/membership").json()["status"] == "grace"
    assert member_api.get("/api/me/membership").json()["graceEndsAt"] == clock.iso(end + timedelta(days=3))
    # still usable during grace, at no cost
    assert member_api.post(f"/api/classes/{in_grace.id}/bookings").json()["creditsPaid"] == 0
    assert member_api.post(f"/api/classes/{after.id}/bookings").status_code == 201
    hook(api, subscribed.id, "failed")
    at(end + timedelta(days=3))
    run_jobs(api)
    m = member_api.get("/api/me/membership").json()
    assert (m["status"], m["expiredAt"]) == ("expired", clock.iso(end + timedelta(days=3)))
    by_class = {b["class"]["id"]: b for b in member_api.get("/api/me/bookings").json()}
    assert by_class[in_grace.id]["status"] == "attended"  # kept (and auto-marked after the class)
    assert (by_class[after.id]["status"], by_class[after.id]["refundReason"]) == ("cancelled", "MEMBERSHIP_EXPIRED")
    assert outbox[-1].subject == "Đã hủy đặt lớp" and "hết hạn" in outbox[-1].body
    run_jobs(api)
    assert sum(x.subject == "Đã hủy đặt lớp" for x in outbox) == 1
    # Expired: back to credits.
    late = make_class(starts_at=end + timedelta(days=6))
    assert member_api.post(f"/api/classes/{late.id}/bookings").json()["error"]["code"] == "INSUFFICIENT_CREDITS"
    assert hook(api, subscribed.id, "succeeded").json()["error"]["code"] == "NOT_RENEWABLE"


def test_auto_renew_off_stays_active_to_period_end(subscribed, api, member_api, make_class, provider):
    end = subscribed.period_end
    at(end - timedelta(days=3))
    run_jobs(api)  # an attempt is open ...
    r = member_api.patch("/api/me/membership", {"autoRenew": False}, format="json")
    assert r.status_code == 200 and r.json()["autoRenew"] is False and r.json()["status"] == "active"
    assert Renewal.objects.get().status == "cancelled"  # ... and is withdrawn
    assert hook(api, subscribed.id, "succeeded").json()["error"]["code"] == "NOT_RENEWABLE"
    after = make_class(starts_at=end + timedelta(hours=1))
    assert member_api.post(f"/api/classes/{after.id}/bookings").status_code == 201
    at(end - timedelta(days=1))
    run_jobs(api)
    assert Renewal.objects.count() == 1 and member_api.get("/api/me/membership").json()["status"] == "active"
    at(end)
    run_jobs(api)
    m = member_api.get("/api/me/membership").json()
    assert (m["status"], m["expiredAt"]) == ("expired", clock.iso(end))
    assert Booking.objects.get(studio_class=after).refund_reason == "MEMBERSHIP_EXPIRED"
    gone = member_api.patch("/api/me/membership", {"autoRenew": True}, format="json")
    assert gone.status_code == 409 and gone.json()["error"]["code"] == "MEMBERSHIP_EXPIRED"
    assert member_api.patch("/api/me/membership", {"autoRenew": "no"}, format="json").status_code == 422


def test_renewal_webhook_must_match_its_membership(subscribed, api, provider):
    at(subscribed.period_end - timedelta(days=1))
    run_jobs(api)
    r = Renewal.objects.get()
    body = {"type": "renewal.succeeded", "renewalId": str(r.id), "amountVnd": r.amount_vnd}
    assert event(api, eventId="x1", membershipId=subscribed.id + 1, **body).json()["outcome"] == "unknown_renewal"
    assert event(api, eventId="x2", membershipId=subscribed.id, **body | {"amountVnd": 5}).json()["outcome"] \
        == "amount_mismatch"
    assert event(api, eventId="x3", membershipId=subscribed.id, **body).json()["outcome"] == "renewed"
    assert event(api, eventId="x4", membershipId=subscribed.id, **body).json()["outcome"] == "ignored_succeeded"


def test_fakepay_renewals_page_round_trip(subscribed, api, client, member, provider):
    at(subscribed.period_end - timedelta(days=3))
    run_jobs(api)
    client.force_login(member)
    page = client.get("/fakepay/renewals")
    assert page.content.count(b'data-testid="renewal-row"') == 1
    assert member.email.encode() not in page.content
    r = Renewal.objects.get()
    out = client.post(f"/fakepay/renewals/{r.id}/fail", follow=True)
    assert b'data-testid="toast-error"' in out.content and b'data-testid="renewal-row"' not in out.content
    r.refresh_from_db()
    assert r.status == "failed"


def test_test_hook_validation(api, settings):
    r = hook(api, "x", "maybe")
    assert r.status_code == 422 and set(r.json()["error"]["fields"]) == {"membershipId", "outcome"}
    assert hook(api, 999, "failed").status_code == 404
    settings.TEST_HOOKS = False
    assert hook(api, 1, "failed").status_code == 404


# --- admin list ----------------------------------------------------------------------------------------------


def test_admin_lists_memberships_by_status(subscribed, api, admin_api, make_user, client_for, plan):
    other = make_user("member")
    subscribe(api, client_for(other), plan, event_id="evt_other")
    at(subscribed.period_end)
    run_jobs(api)  # both are in grace now
    Membership.objects.filter(user=other).update(status="expired", expired_at=clock.now())
    grace = admin_api.get("/api/admin/memberships?status=grace").json()
    assert [m["memberId"] for m in grace["items"]] == [subscribed.user_id] and grace["nextCursor"] is None
    assert len(admin_api.get("/api/admin/memberships").json()["items"]) == 2
    bad = admin_api.get("/api/admin/memberships?status=paused")
    assert bad.status_code == 422 and "status" in bad.json()["error"]["fields"]


@pytest.mark.parametrize("path", ["/api/plans", "/api/admin/memberships"])
def test_list_pagination(path, now, api, admin_api, make_user, client_for):
    from memberships.models import Plan

    def get(q=""):
        return admin_api.get(f"{path}{q}")

    assert get().json() == {"items": [], "nextCursor": None}
    plan = Plan.objects.create(name="P", price_vnd=1)
    for i in range(24):
        if path == "/api/plans":
            Plan.objects.create(name=f"P{i}", price_vnd=1 + i % 3)
        else:
            subscribe(api, client_for(make_user("member")), {"id": plan.id, "priceVnd": 1}, event_id=f"e{i}")
    assert len(get().json()["items"]) == 20
    assert get("?limit=100").status_code == 200
    for bad in ("101", "0", "abc"):
        r = get(f"?limit={bad}")
        assert r.status_code == 422 and "limit" in r.json()["error"]["fields"]
    assert get("?cursor=garbage").json()["error"]["fields"].keys() == {"cursor"}
    seen, cursor = [], None
    while True:
        page = get("?limit=7" + (f"&cursor={cursor}" if cursor else "")).json()
        seen += [x["id"] for x in page["items"]]
        cursor = page["nextCursor"]
        if cursor is None:
            break
    assert len(seen) == len(set(seen)) == (25 if path == "/api/plans" else 24)
    if path == "/api/admin/memberships":  # a cursor only works with the filters it was made for
        cursor = get("?limit=1").json()["nextCursor"]
        assert get(f"?status=active&cursor={cursor}").status_code == 422


# --- authorization -------------------------------------------------------------------------------------------

ROLES = [None, "admin", "instructor", "member"]
CODES = {401: "UNAUTHENTICATED", 403: "FORBIDDEN"}


@pytest.fixture
def as_role(api, admin, make_user, client_for, member):
    return lambda role: api if role is None else client_for(
        admin if role == "admin" else member if role == "member" else make_user(role))


def _check(r, status):
    assert r.status_code == status, r.json()
    if status in CODES:
        assert r.json()["error"]["code"] == CODES[status]


@pytest.mark.parametrize("role, status", zip(ROLES, [401, 201, 403, 403], strict=True))
def test_create_plan_authorization(as_role, role, status):
    _check(as_role(role).post("/api/admin/plans", {"name": "Gói", "priceVnd": 1}, format="json"), status)


@pytest.mark.parametrize("role", ROLES)
def test_public_plans_authorization(as_role, plan, role):
    r = as_role(role).get("/api/plans")
    assert r.status_code == 200 and r.json()["items"] == [plan]


@pytest.mark.parametrize("role, status", zip(ROLES, [401, 403, 403, 201], strict=True))
def test_plan_checkout_authorization(as_role, plan, role, status):
    _check(as_role(role).post(f"/api/plans/{plan['id']}/checkout"), status)


@pytest.mark.parametrize("role, status", zip(ROLES, [401, 403, 403, 200], strict=True))
def test_my_membership_authorization(subscribed, as_role, role, status, make_user, client_for):
    client = as_role(role)
    _check(client.get("/api/me/membership"), status)
    _check(client.patch("/api/me/membership", {"autoRenew": False}, format="json"), status)
    if role == "member":  # another member does not see this one's membership
        other = client_for(make_user("member"))
        assert other.get("/api/me/membership").json()["error"]["code"] == "NOT_FOUND"
        assert other.patch("/api/me/membership", {"autoRenew": False}, format="json").status_code == 404


@pytest.mark.parametrize("role, status", zip(ROLES, [401, 200, 403, 403], strict=True))
def test_admin_memberships_authorization(as_role, role, status):
    _check(as_role(role).get("/api/admin/memberships"), status)


@pytest.mark.parametrize("role, status", zip(ROLES, [401, 403, 403, 201], strict=True))
def test_book_class_authorization(subscribed, as_role, make_class, role, status):
    _check(as_role(role).post(f"/api/classes/{make_class().id}/bookings"), status)


@pytest.mark.parametrize("role", ROLES)
def test_webhook_is_public_and_signed(as_role, role):
    raw = json.dumps({"eventId": f"evt-{role}", "type": "renewal.failed", "renewalId": "x", "membershipId": 1,
                      "amountVnd": 1}).encode()
    r = as_role(role).post("/api/payments/webhook", raw, content_type="application/json",
                           HTTP_X_FAKEPAY_SIGNATURE=sign(raw))
    assert r.status_code == 200 and r.json() == {"received": True, "outcome": "unknown_renewal"}


# --- web -----------------------------------------------------------------------------------------------------


def test_web_subscribe_and_turn_off_auto_renew(now, client, member, plan, provider):
    client.force_login(member)
    me = client.get("/me")
    assert b'data-testid="plan-row"' in me.content
    r = client.post(f"/plans/{plan['id']}/subscribe")
    assert r.status_code == 302 and r.url.startswith("/fakepay/")
    assert "Không giới hạn".encode() in client.get(r.url).content
    out = client.post(f"{r.url}/success", follow=True)
    assert b'data-testid="toast-success"' in out.content
    assert b'data-testid="membership-status" data-status="active"' in out.content
    assert b'data-testid="plan-row"' not in out.content
    out = client.post("/me/membership/auto-renew", {"autoRenew": "0"}, follow=True)
    assert b'data-auto-renew="off"' in out.content


def test_web_admin_creates_plan(client, admin):
    client.force_login(admin)
    out = client.post("/admin/plans", {"name": "Gói tháng", "price": "900000", "maxPerDay": "2"}, follow=True)
    assert b'data-testid="toast-success"' in out.content and b'data-testid="admin-plan-row"' in out.content


def test_auto_renew_off_then_on_resumes_renewals(subscribed, api, member_api, make_class, provider):
    """Review R1-1: a withdrawn attempt must not block the attempts after auto-renew is turned back on."""
    end = subscribed.period_end
    after = make_class(starts_at=end + timedelta(days=5))
    assert member_api.post(f"/api/classes/{after.id}/bookings").status_code == 201
    at(end - timedelta(days=3))
    run_jobs(api)
    member_api.patch("/api/me/membership", {"autoRenew": False}, format="json")
    assert member_api.patch("/api/me/membership", {"autoRenew": True}, format="json").json()["autoRenew"] is True
    at(end - timedelta(days=2))
    run_jobs(api)
    assert list(Renewal.objects.order_by("created_at").values_list("status", flat=True)) == ["cancelled", "pending"]
    assert member_api.get("/api/me/membership").json()["lastRenewal"]["status"] == "pending"
    assert hook(api, subscribed.id, "succeeded").json()["renewalStatus"] == "succeeded"
    at(end + timedelta(days=4))
    run_jobs(api)
    assert member_api.get("/api/me/membership").json()["status"] == "active"
    assert Booking.objects.get(studio_class=after).status == "booked"


@pytest.mark.parametrize("notice, late, status", [(timedelta(hours=5), "1", "late_cancelled"),
                                                  (timedelta(days=2), "0", "cancelled")])
def test_web_cancel_preview_for_membership_booking(subscribed, client, member, member_api, make_class,
                                                   notice, late, status):
    """Review R1-2: the preview and the toast say whether the cancellation is late; nothing is refunded."""
    c = make_class(starts_at=T0 + notice)
    bid = member_api.post(f"/api/classes/{c.id}/bookings").json()["id"]
    client.force_login(member)
    page = client.get(f"/me?cancel={bid}").content.decode()
    assert f'data-testid="cancel-refund-preview" data-refund="0" data-late="{late}"' in page
    assert ("hủy muộn, dưới 24 giờ" in page) == (late == "1")
    assert ("hủy trước 24 giờ" in page) == (late == "0")
    assert "hoàn 0/0" not in page
    out = client.post(f"/bookings/{bid}/cancel", follow=True).content.decode()
    assert "không được hoàn buổi" in out and "hoàn 0/0" not in out
    assert ("hủy muộn" in out) == (late == "1")
    assert Booking.objects.get(pk=bid).status == status


def test_fakepay_renewals_page_is_not_public(subscribed, api, client, admin, member, make_user, plan, client_for,
                                             provider):
    """Review R2-1: no member data for anonymous visitors; members see and answer only their own renewals."""
    other = make_user("member", email="other@example.com")
    subscribe(api, client_for(other), plan, event_id="evt_other")
    at(subscribed.period_end - timedelta(days=3))
    run_jobs(api)
    mine = Renewal.objects.get(membership=subscribed)
    theirs = Renewal.objects.exclude(pk=mine.pk).get()

    anon = client.get("/fakepay/renewals")
    assert anon.status_code == 302 and anon.url.startswith("/login")
    assert client.post(f"/fakepay/renewals/{mine.id}/success").status_code == 302
    client.force_login(make_user("instructor"))
    assert client.get("/fakepay/renewals").status_code == 404
    assert client.post(f"/fakepay/renewals/{mine.id}/success").status_code == 404
    mine.refresh_from_db()
    assert mine.status == "pending"

    client.force_login(member)
    page = client.get("/fakepay/renewals").content
    assert page.count(b'data-testid="renewal-row"') == 1 and str(mine.id).encode() in page
    assert b"@example.com" not in page and str(theirs.id).encode() not in page
    assert client.post(f"/fakepay/renewals/{theirs.id}/success").status_code == 404
    theirs.refresh_from_db()
    assert theirs.status == "pending"

    client.force_login(admin)
    page = client.get("/fakepay/renewals").content
    assert page.count(b'data-testid="renewal-row"') == 2 and b"@example.com" not in page
    client.post(f"/fakepay/renewals/{theirs.id}/success")
    theirs.refresh_from_db()
    assert theirs.status == "succeeded"
