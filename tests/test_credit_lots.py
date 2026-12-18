"""R2: credits live in lots that expire."""

import json
from datetime import datetime, timedelta

import pytest
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor

from billing.lots import expire_all, warn_expiring
from billing.models import CreditLedger, CreditLot
from billing.services import adjust_balance, sign
from bookings.models import Booking
from core import clock

pytestmark = pytest.mark.django_db

T0 = datetime.fromisoformat("2026-01-10T00:30:00+07:00")  # 2026-01-09 17:30 UTC: the studio-local day is 10 Jan
END_OF_60 = "2026-03-12T00:00:00+07:00"  # 10 Jan + 60 days = 11 Mar, usable to the end of that day
WARNING = "Credit sắp hết hạn"


@pytest.fixture
def now():
    clock.set_override(T0)
    return T0


def at(t):
    clock.set_override(t)


def credits(api):
    r = api.get("/api/me/credits")
    assert r.status_code == 200, r.json()
    return r.json()


def lots_of(user):
    return list(CreditLot.objects.filter(user=user).order_by("id").values_list("remaining", "expires_at"))


def buy(api, member_api, admin_api, n=10, event_id="evt_1"):
    pack = admin_api.post("/api/admin/packs", {"name": f"Gói {n}", "credits": n, "priceVnd": 100000 * n},
                          format="json").json()
    cid = member_api.post(f"/api/packs/{pack['id']}/checkout").json()["checkoutId"]
    raw = json.dumps({"eventId": event_id, "type": "checkout.succeeded", "checkoutId": cid,
                      "amountVnd": 100000 * n}).encode()
    r = api.post("/api/payments/webhook", raw, content_type="application/json", HTTP_X_FAKEPAY_SIGNATURE=sign(raw))
    assert r.json()["outcome"] == "paid"


def test_purchase_is_a_lot_until_the_end_of_the_60th_local_day(now, api, member_api, admin_api):
    buy(api, member_api, admin_api, n=10)
    c = credits(member_api)
    assert c["balance"] == 10 and c["lots"] == [{"remaining": 10, "expiresAt": END_OF_60}]
    assert CreditLot.objects.get().source == "purchase"

    at(datetime.fromisoformat(END_OF_60) - timedelta(seconds=1))  # 11 Mar 23:59:59: still usable
    assert credits(member_api)["balance"] == 10
    at(datetime.fromisoformat(END_OF_60))
    c = credits(member_api)  # expired lots are excluded at once, before the job has run
    assert c["balance"] == 0 and c["lots"] == []
    lot_id = CreditLot.objects.get().id
    assert c["ledger"][0] == {"at": END_OF_60, "delta": -10, "reason": "expired", "ref": f"lot:{lot_id}"}
    assert expire_all(clock.now()) == 0  # already written off, never twice
    assert CreditLedger.objects.filter(reason="expired").count() == 1


def test_expiry_job_writes_off_once(now, member, give_credits, make_user):
    other = make_user()
    give_credits(member, 3)
    give_credits(other, 2)
    at(T0 + timedelta(days=30))
    give_credits(member, 4)  # a later lot, not yet due
    at(T0 + timedelta(days=61))
    assert expire_all(clock.now()) == 2
    assert expire_all(clock.now()) == 0
    member.refresh_from_db()
    other.refresh_from_db()
    assert (member.credit_balance, other.credit_balance) == (4, 0)
    assert list(member.ledger.filter(reason="expired").values_list("delta", flat=True)) == [-3]


def test_spending_takes_the_lot_expiring_first(now, member, member_api, give_credits, make_class):
    give_credits(member, 1)
    at(T0 + timedelta(days=5))
    give_credits(member, 5)
    c = make_class(credit_cost=2, starts_at=T0 + timedelta(days=10))
    assert member_api.post(f"/api/classes/{c.id}/bookings").status_code == 201
    assert [r for r, _ in lots_of(member)] == [0, 4]
    assert credits(member_api)["lots"] == [{"remaining": 4, "expiresAt": "2026-03-17T00:00:00+07:00"}]


def test_each_purchase_creates_its_own_lot(now, api, member_api, admin_api):
    buy(api, member_api, admin_api, n=2)
    at(T0 + timedelta(days=5))
    buy(api, member_api, admin_api, n=3, event_id="evt_2")
    assert credits(member_api)["lots"] == [
        {"remaining": 2, "expiresAt": END_OF_60},
        {"remaining": 3, "expiresAt": "2026-03-17T00:00:00+07:00"},
    ]


def test_expired_credits_cannot_be_spent(now, member, member_api, give_credits, make_class):
    give_credits(member, 1)
    at(T0 + timedelta(days=61))
    c = make_class(starts_at=T0 + timedelta(days=62))
    r = member_api.post(f"/api/classes/{c.id}/bookings")
    assert r.status_code == 402 and r.json()["error"]["code"] == "INSUFFICIENT_CREDITS"
    assert credits(member_api)["balance"] == 0 and member.ledger.first().reason == "expired"


def test_refund_goes_back_to_the_lot_it_came_from(now, member, member_api, give_credits, make_class):
    give_credits(member, 2)
    at(T0 + timedelta(days=5))
    give_credits(member, 2)
    c = make_class(credit_cost=1, starts_at=T0 + timedelta(days=10))
    b = member_api.post(f"/api/classes/{c.id}/bookings").json()
    assert [r for r, _ in lots_of(member)] == [1, 2]
    assert member_api.delete(f"/api/bookings/{b['id']}").json()["refundedCredits"] == 1
    assert [r for r, _ in lots_of(member)] == [2, 2] and CreditLot.objects.count() == 2


def test_partial_refund_keeps_the_longest_lived_credits(now, member, member_api, give_credits, make_class):
    give_credits(member, 1)
    at(T0 + timedelta(days=5))
    give_credits(member, 1)
    c = make_class(credit_cost=2, starts_at=T0 + timedelta(days=5, hours=12))
    b = member_api.post(f"/api/classes/{c.id}/bookings").json()
    assert [r for r, _ in lots_of(member)] == [0, 0]
    at(c.starts_at - timedelta(hours=3))  # 50%: one of two credits back
    assert member_api.delete(f"/api/bookings/{b['id']}").json()["refundedCredits"] == 1
    assert [r for r, _ in lots_of(member)] == [0, 1]


def test_refund_from_an_expired_lot_becomes_a_14_day_lot(now, member, member_api, give_credits, make_class):
    give_credits(member, 1)  # expires at END_OF_60
    at(T0 + timedelta(days=5))
    give_credits(member, 1)  # expires 5 days later
    c = make_class(credit_cost=2, starts_at=T0 + timedelta(days=80))
    b = member_api.post(f"/api/classes/{c.id}/bookings").json()
    refund_time = datetime.fromisoformat("2026-03-14T08:00:00+07:00")  # first lot expired, second not
    at(refund_time)
    assert member_api.delete(f"/api/bookings/{b['id']}").json()["refundedCredits"] == 2
    assert credits(member_api)["lots"] == [
        {"remaining": 1, "expiresAt": "2026-03-17T00:00:00+07:00"},  # back to the lot it came from
        {"remaining": 1, "expiresAt": "2026-03-29T00:00:00+07:00"},  # 14 Mar + 14 days, to the end of that day
    ]
    new = CreditLot.objects.order_by("-id").first()
    assert new.source == "refund" and new.created_at == refund_time
    member.refresh_from_db()
    assert member.credit_balance == 2 and not member.ledger.filter(reason="expired").exists()


def test_class_cancellation_refunds_into_the_source_lot(now, member, member_api, admin_api, give_credits, make_class):
    give_credits(member, 3)
    c = make_class(credit_cost=2, starts_at=T0 + timedelta(days=10))
    member_api.post(f"/api/classes/{c.id}/bookings")
    assert admin_api.post(f"/api/admin/classes/{c.id}/cancel").status_code == 200
    assert lots_of(member) == [(3, datetime.fromisoformat(END_OF_60))]


def test_class_cancellation_combines_expired_sources_into_one_refund_lot(
    now, member, member_api, admin_api, give_credits, make_class,
):
    give_credits(member, 2)
    at(T0 + timedelta(days=5))
    give_credits(member, 2)
    c = make_class(credit_cost=3, starts_at=T0 + timedelta(days=80))
    assert member_api.post(f"/api/classes/{c.id}/bookings").status_code == 201
    at(datetime.fromisoformat("2026-03-18T08:00:00+07:00"))
    assert admin_api.post(f"/api/admin/classes/{c.id}/cancel").status_code == 200
    assert credits(member_api)["lots"] == [{"remaining": 3, "expiresAt": "2026-04-02T00:00:00+07:00"}]
    assert list(member.ledger.filter(reason="expired").values_list("delta", flat=True)) == [-1]
    refund = CreditLot.objects.get(source="refund")
    assert (refund.granted, refund.remaining) == (3, 3)


def test_refund_of_a_booking_paid_before_lots_existed(now, member, member_api, make_class):
    """A booking paid from the old balance has no lot history; its refund lasts as long as the upgrade lot."""
    c = make_class(credit_cost=1, starts_at=T0 + timedelta(days=10))
    upgrade_end = datetime.fromisoformat("2026-03-01T00:00:00+07:00")
    member.credit_balance = 2
    member.save(update_fields=["credit_balance"])
    CreditLot.objects.create(user=member, source="upgrade", created_at=T0, expires_at=upgrade_end, granted=2,
                             remaining=2)
    b = Booking.objects.create(user=member, studio_class=c, credits_paid=1, created_at=T0 - timedelta(days=1))
    CreditLedger.objects.create(user=member, at=b.created_at, delta=-1, reason="booking", ref=f"booking:{b.id}")
    assert member_api.delete(f"/api/bookings/{b.id}").status_code == 200
    assert credits(member_api) | {"ledger": None} == {
        "balance": 3, "ledger": None,
        "lots": [{"remaining": 2, "expiresAt": clock.iso(upgrade_end)},
                 {"remaining": 1, "expiresAt": clock.iso(upgrade_end)}]}


def test_legacy_refund_for_member_with_empty_upgrade_lot(now, member, member_api, make_class):
    c = make_class(credit_cost=1, starts_at=T0 + timedelta(days=10))
    CreditLot.objects.create(user=member, source="upgrade", created_at=T0,
                             expires_at=datetime.fromisoformat(END_OF_60), granted=0, remaining=0)
    b = Booking.objects.create(user=member, studio_class=c, credits_paid=1, created_at=T0 - timedelta(days=1))
    CreditLedger.objects.create(user=member, at=b.created_at, delta=1, reason="purchase", ref="checkout:old")
    CreditLedger.objects.create(user=member, at=b.created_at, delta=-1, reason="booking", ref=f"booking:{b.id}")
    assert member_api.delete(f"/api/bookings/{b.id}").status_code == 200
    assert credits(member_api)["lots"] == [{"remaining": 1, "expiresAt": END_OF_60}]


def test_waitlist_skips_a_member_whose_credits_expired(now, member, member_api, make_user, client_for, give_credits,
                                                       make_class, outbox):
    first = make_user()
    give_credits(first, 1)
    give_credits(member, 1)
    c = make_class(capacity=1, starts_at=T0 + timedelta(days=70))
    b = client_for(first).post(f"/api/classes/{c.id}/bookings").json()
    assert member_api.post(f"/api/classes/{c.id}/waitlist").status_code == 201
    at(T0 + timedelta(days=61))  # member's lot has expired, nothing written off yet
    assert client_for(first).delete(f"/api/bookings/{b['id']}").status_code == 200
    assert not Booking.objects.filter(user=member).exists()
    member.refresh_from_db()
    assert member.credit_balance == 0 and member.ledger.first().reason == "expired"


def test_waitlist_offer_rechecks_lot_expiry_on_accept(now, member_api, member, make_user, client_for,
                                                     give_credits, make_class):
    first = make_user()
    give_credits(first, 1)
    give_credits(member, 1)
    expires = datetime.fromisoformat(END_OF_60)
    c = make_class(capacity=1, starts_at=expires + timedelta(hours=1))
    b = client_for(first).post(f"/api/classes/{c.id}/bookings").json()
    entry = member_api.post(f"/api/classes/{c.id}/waitlist").json()["entryId"]
    at(expires - timedelta(minutes=10))
    assert client_for(first).delete(f"/api/bookings/{b['id']}").status_code == 200
    at(expires)
    r = member_api.post(f"/api/waitlist/{entry}/accept")
    assert r.status_code == 402 and r.json()["error"]["code"] == "INSUFFICIENT_CREDITS"
    assert member_api.get("/api/me/waitlist").json()[0]["status"] == "offered"
    assert credits(member_api)["balance"] == 0


def test_warning_seven_days_before_once_per_lot(now, member, make_user, give_credits, outbox):
    empty = make_user()
    give_credits(member, 3)
    give_credits(empty, 1)
    with transaction.atomic():
        adjust_balance(empty.id, -1, "booking", "booking:x")  # nothing left in that lot: no email
    expires = datetime.fromisoformat(END_OF_60)
    assert warn_expiring(expires - timedelta(days=7, seconds=1)) == 0
    assert warn_expiring(expires - timedelta(days=7)) == 1
    assert warn_expiring(expires - timedelta(days=3)) == 0
    assert [(m.subject, m.to) for m in outbox] == [(WARNING, [member.email])]
    assert "3 buổi" in outbox[0].body and "11/03/2026" in outbox[0].body


def test_each_lot_warns_independently(now, member, give_credits, outbox):
    give_credits(member, 2)
    at(T0 + timedelta(days=5))
    give_credits(member, 3)
    first = datetime.fromisoformat(END_OF_60) - timedelta(days=7)
    assert warn_expiring(first) == 1
    assert warn_expiring(first + timedelta(days=5)) == 1
    assert warn_expiring(first + timedelta(days=6)) == 0
    assert [(m.subject, m.to) for m in outbox] == [(WARNING, [member.email])] * 2
    assert "2 buổi" in outbox[0].body and "3 buổi" in outbox[1].body


def test_jobs_run_from_the_worker(now, client, member, give_credits, outbox):
    give_credits(member, 2)
    at(datetime.fromisoformat(END_OF_60) - timedelta(days=6))
    assert client.post("/__test/jobs/run").status_code == 200
    assert [m.subject for m in outbox] == [WARNING]
    at(datetime.fromisoformat(END_OF_60))
    client.post("/__test/jobs/run")
    member.refresh_from_db()
    assert member.credit_balance == 0 and member.ledger.first().reason == "expired"
    assert [m.subject for m in outbox] == [WARNING]


def test_me_page_shows_lots_and_expired_rows(now, client, member, give_credits):
    give_credits(member, 2)
    client.force_login(member)
    html = client.get("/me").content.decode()
    assert 'data-testid="credit-lot-row" data-remaining="2"' in html and "hết hạn cuối ngày 11/03/2026" in html
    at(datetime.fromisoformat(END_OF_60))
    html = client.get("/me").content.decode()
    assert "credit-lot-row" not in html and "Hết hạn" in html


@pytest.mark.parametrize("role, status", [(None, 401), ("admin", 403), ("instructor", 403), ("member", 200)])
def test_my_credits_authorization(api, client_for, make_user, admin, role, status):
    client = api if role is None else client_for(admin if role == "admin" else make_user(role))
    r = client.get("/api/me/credits")
    assert r.status_code == status
    if status in (401, 403):
        assert r.json()["error"]["code"] == {401: "UNAUTHENTICATED", 403: "FORBIDDEN"}[status]
    else:
        assert r.json() == {"balance": 0, "lots": [], "ledger": []}


def test_credit_history_and_lots_are_private(now, member_api, make_user, give_credits):
    give_credits(make_user(), 5)
    assert credits(member_api) == {"balance": 0, "lots": [], "ledger": []}


def test_upgrade_turns_each_balance_into_one_lot(make_user, settings):
    settings.STUDIO_TIMEZONE = "Asia/Ho_Chi_Minh"
    executor = MigrationExecutor(connection)
    executor.migrate([("billing", "0003_credit_lots")])
    at(T0)
    rich, poor = make_user(), make_user()
    make_user("instructor")
    for user, n in ((rich, 7), (poor, 0)):
        user.credit_balance = n
        user.save(update_fields=["credit_balance"])
    CreditLedger.objects.create(user=rich, at=clock.now(), delta=7, reason="purchase", ref="checkout:old")

    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate([("billing", "0004_lots_from_balances")])

    rich.refresh_from_db()
    poor.refresh_from_db()
    assert (rich.credit_balance, poor.credit_balance) == (7, 0)  # no balance changes
    assert list(rich.ledger.values_list("delta", "reason")) == [(7, "purchase")]  # history untouched
    lot = CreditLot.objects.get(user=rich)
    assert (lot.user, lot.source, lot.granted, lot.remaining) == (rich, "upgrade", 7, 7)
    empty = CreditLot.objects.get(user=poor)
    assert (empty.source, empty.granted, empty.remaining, empty.expires_at) == ("upgrade", 0, 0, lot.expires_at)
    assert CreditLot.objects.count() == 2
    assert lot.created_at == T0
    assert clock.local(lot.expires_at).isoformat() == END_OF_60
