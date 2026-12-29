import threading
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.core import mail
from django.db import connection
from django.db.models import Sum

from accounts.models import User
from billing import services as billing_services
from billing.models import Checkout, CreditLedger, CreditTransfer
from bookings.models import Booking
from classes.models import StudioClass
from core import clock, emails
from core.errors import ApiError
from memberships.models import Membership, Plan

pytestmark = pytest.mark.django_db


@pytest.fixture
def in_thread():
    threads, errors = [], []

    def start(fn):
        def run():
            try:
                fn()
            except Exception as e:  # noqa: BLE001 - reported by the test
                errors.append(e)
            finally:
                connection.close()

        threads.append(threading.Thread(target=run))
        threads[-1].start()

    def join():
        for t in threads:
            t.join(timeout=20)
            assert not t.is_alive()
        assert errors == []

    start.join = join
    return start


def _ledger_sum(user_id) -> int:
    return CreditLedger.objects.filter(user_id=user_id).aggregate(total=Sum("delta"))["total"] or 0


def test_r9_d01_member_gifts_one_paid_credit_and_rejects_invalid_transfers(
    make_user, client_for, give_credits, make_class
):
    now = datetime(2026, 2, 2, 9, 0, tzinfo=UTC)
    clock.set_override(now)

    sender = make_user("member", name="Lan Nguyễn")
    recipient = make_user("member", name="Minh Trần")
    inactive = make_user("member", name="Hùng Lê")
    inactive.is_active = False
    inactive.save(update_fields=["is_active"])
    admin_user = make_user("admin", name="Admin")
    instructor_user = make_user("instructor", name="Cô Mai")

    give_credits(sender, 3)

    # Active paid membership + an existing membership booking for sender.
    plan = Plan.objects.create(name="Không giới hạn", price_vnd=1200000, max_bookings_per_day=2)
    checkout = Checkout.objects.create(
        user=sender,
        plan=plan,
        credits=0,
        amount_vnd=plan.price_vnd,
        status=Checkout.Status.PAID,
        created_at=now - timedelta(days=5),
        expires_at=now - timedelta(days=5) + timedelta(minutes=30),
        paid_at=now - timedelta(days=5),
    )
    membership = Membership.objects.create(
        user=sender,
        plan=plan,
        checkout=checkout,
        price_vnd=plan.price_vnd,
        max_bookings_per_day=plan.max_bookings_per_day,
        status=Membership.Status.ACTIVE,
        started_at=now - timedelta(days=5),
        period_start=now - timedelta(days=5),
        period_end=now + timedelta(days=25),
    )
    cls = make_class(starts_at=now + timedelta(days=2))
    m_booking = Booking.objects.create(
        user=sender, studio_class=cls, credits_paid=0, membership=membership, created_at=now
    )

    sender_api = client_for(sender)
    recipient_api = client_for(recipient)

    tid = str(uuid.uuid4())
    r = sender_api.post(
        "/api/me/credits/transfers",
        {"transferId": tid, "recipientId": recipient.id, "credits": 1},
        format="json",
    )
    assert r.status_code == 201
    body = r.json()
    assert body["balance"] == 2
    assert body["transfer"]["transferId"] == tid
    assert body["transfer"]["direction"] == "sent"
    assert body["transfer"]["credits"] == 1
    assert body["transfer"]["counterparty"] == {"fullName": "Minh Trần"}

    sender.refresh_from_db()
    recipient.refresh_from_db()
    assert sender.credit_balance == 2
    assert recipient.credit_balance == 1
    assert CreditLedger.objects.filter(user=sender, reason="transfer_out", delta=-1, ref=f"transfer:{tid}").count() == 1
    assert (
        CreditLedger.objects.filter(user=recipient, reason="transfer_in", delta=1, ref=f"transfer:{tid}").count() == 1
    )

    # Sender's membership and membership booking are untouched; recipient gets no membership.
    membership.refresh_from_db()
    assert membership.status == Membership.Status.ACTIVE
    assert membership.period_end == now + timedelta(days=25)
    assert membership.pause_offset_days == 0
    assert membership.pauses.count() == 0
    m_booking.refresh_from_db()
    assert m_booking.status == Booking.Status.BOOKED and m_booking.membership_id == membership.id
    assert not Membership.objects.filter(user=recipient).exists()

    # Recipient whose only credit is an unexpired gifted credit cannot re-gift it.
    third = make_user("member", name="An Phạm")
    regift = recipient_api.post(
        "/api/me/credits/transfers",
        {"transferId": str(uuid.uuid4()), "recipientId": third.id},
        format="json",
    )
    assert regift.status_code == 402
    assert regift.json()["error"]["code"] == "INSUFFICIENT_CREDITS"

    # Snapshot DB counts before testing all rejections.
    ledger_count = CreditLedger.objects.count()
    transfer_count = CreditTransfer.objects.count()

    # Self-transfer rejected with 422 on recipientId.
    r_self = sender_api.post(
        "/api/me/credits/transfers",
        {"transferId": str(uuid.uuid4()), "recipientId": sender.id},
        format="json",
    )
    assert r_self.status_code == 422 and "recipientId" in r_self.json()["error"]["fields"]

    # Unknown, inactive, and non-member recipients rejected with 422 on recipientId (uniform error).
    for bad_recipient_id in (99999999, inactive.id, admin_user.id, instructor_user.id):
        res = sender_api.post(
            "/api/me/credits/transfers",
            {"transferId": str(uuid.uuid4()), "recipientId": bad_recipient_id},
            format="json",
        )
        assert res.status_code == 422
        assert "recipientId" in res.json()["error"]["fields"]
        assert res.json()["error"]["fields"]["recipientId"] == r_self.json()["error"]["fields"]["recipientId"]

    # credits != 1 rejected with 422.
    for bad_credits in (0, 2, -1, "1", True):
        res = sender_api.post(
            "/api/me/credits/transfers",
            {"transferId": str(uuid.uuid4()), "recipientId": recipient.id, "credits": bad_credits},
            format="json",
        )
        assert res.status_code == 422 and "credits" in res.json()["error"]["fields"]

    # Zero paid balance (including a membership-only member) -> 402 INSUFFICIENT_CREDITS.
    member_only = make_user("member", name="Thành Viên Gói")
    checkout_only = Checkout.objects.create(
        user=member_only,
        plan=plan,
        credits=0,
        amount_vnd=plan.price_vnd,
        status=Checkout.Status.PAID,
        created_at=now - timedelta(days=1),
        expires_at=now - timedelta(days=1) + timedelta(minutes=30),
        paid_at=now - timedelta(days=1),
    )
    Membership.objects.create(
        user=member_only,
        plan=plan,
        checkout=checkout_only,
        price_vnd=plan.price_vnd,
        max_bookings_per_day=plan.max_bookings_per_day,
        status=Membership.Status.ACTIVE,
        started_at=now - timedelta(days=1),
        period_start=now - timedelta(days=1),
        period_end=now + timedelta(days=29),
    )
    res_zero = client_for(member_only).post(
        "/api/me/credits/transfers",
        {"transferId": str(uuid.uuid4()), "recipientId": recipient.id},
        format="json",
    )
    assert res_zero.status_code == 402
    assert res_zero.json()["error"]["code"] == "INSUFFICIENT_CREDITS"

    # None of the rejections altered balances, ledger, or transfers.
    sender.refresh_from_db()
    recipient.refresh_from_db()
    assert sender.credit_balance == 2
    assert recipient.credit_balance == 1
    assert CreditLedger.objects.count() == ledger_count
    assert CreditTransfer.objects.count() == transfer_count


@pytest.mark.django_db(transaction=True)
def test_r9_d02_transfer_is_atomic_idempotent_and_race_safe(
    make_user, client_for, give_credits, monkeypatch, in_thread
):
    now = datetime(2026, 2, 2, 9, 0, tzinfo=UTC)
    clock.set_override(now)

    alice = make_user("member", name="Alice")
    bob = make_user("member", name="Bob")
    carol = make_user("member", name="Carol")
    give_credits(alice, 1)

    alice_api = client_for(alice)
    carol_api = client_for(carol)

    # (a) Success writes both ledger rows with ref transfer:<id> and balance == ledger sum.
    tid1 = str(uuid.uuid4())
    r = alice_api.post("/api/me/credits/transfers", {"transferId": tid1, "recipientId": bob.id}, format="json")
    assert r.status_code == 201
    alice.refresh_from_db()
    bob.refresh_from_db()
    assert alice.credit_balance == _ledger_sum(alice.id) == 0
    assert bob.credit_balance == _ledger_sum(bob.id) == 1
    assert CreditLedger.objects.filter(user=alice, reason="transfer_out", ref=f"transfer:{tid1}").count() == 1
    assert CreditLedger.objects.filter(user=bob, reason="transfer_in", ref=f"transfer:{tid1}").count() == 1

    # (b) Replay same transferId with same parties returns original transfer (even at balance 0), no new ledger rows.
    ledger_before = CreditLedger.objects.count()
    replay = alice_api.post("/api/me/credits/transfers", {"transferId": tid1, "recipientId": bob.id}, format="json")
    assert replay.status_code == 200
    assert replay.json()["transfer"]["transferId"] == tid1
    assert replay.json()["balance"] == 0
    assert CreditLedger.objects.count() == ledger_before

    # Reusing transferId with a different recipient or different sender returns 409 TRANSFER_ID_REUSED.
    diff_recip = alice_api.post(
        "/api/me/credits/transfers", {"transferId": tid1, "recipientId": carol.id}, format="json"
    )
    assert diff_recip.status_code == 409 and diff_recip.json()["error"]["code"] == "TRANSFER_ID_REUSED"
    give_credits(carol, 2)
    diff_sender = carol_api.post(
        "/api/me/credits/transfers", {"transferId": tid1, "recipientId": bob.id}, format="json"
    )
    assert diff_sender.status_code == 409 and diff_sender.json()["error"]["code"] == "TRANSFER_ID_REUSED"

    # (c) Forced failure while writing recipient credit rolls back everything.
    real_adjust = billing_services.adjust_balance

    def fail_on_transfer_in(user_id, delta, reason, ref, *, at=None):
        if reason == "transfer_in":
            raise RuntimeError("boom on recipient credit")
        return real_adjust(user_id, delta, reason, ref, at=at)

    tid_fail = str(uuid.uuid4())
    carol_before = User.objects.get(pk=carol.id).credit_balance
    bob_before = User.objects.get(pk=bob.id).credit_balance
    with monkeypatch.context() as mp:
        mp.setattr(billing_services, "adjust_balance", fail_on_transfer_in)
        with pytest.raises(RuntimeError, match="boom"):
            billing_services.transfer_credit(carol, {"transferId": tid_fail, "recipientId": bob.id})
    assert User.objects.get(pk=carol.id).credit_balance == carol_before
    assert User.objects.get(pk=bob.id).credit_balance == bob_before
    assert not CreditTransfer.objects.filter(pk=tid_fail).exists()
    assert not CreditLedger.objects.filter(ref=f"transfer:{tid_fail}").exists()

    # (d) Sender with 1 credit: two concurrent threads send different transferIds to different recipients.
    dave = make_user("member", name="Dave")
    eve = make_user("member", name="Eve")
    frank = make_user("member", name="Frank")
    give_credits(dave, 1)
    total_before = sum(User.objects.values_list("credit_balance", flat=True))

    outcomes_d = []
    barrier_d = threading.Barrier(2)

    def send_diff(recip_id):
        barrier_d.wait(timeout=10)
        try:
            t, created = billing_services.transfer_credit(
                dave, {"transferId": str(uuid.uuid4()), "recipientId": recip_id}
            )
            outcomes_d.append(("ok", str(t.id), created))
        except ApiError as e:
            outcomes_d.append(("err", e.status_code, e.code))

    in_thread(lambda: send_diff(eve.id))
    in_thread(lambda: send_diff(frank.id))
    in_thread.join()

    assert len([o for o in outcomes_d if o[0] == "ok"]) == 1
    assert len([o for o in outcomes_d if o == ("err", 402, "INSUFFICIENT_CREDITS")]) == 1
    assert User.objects.get(pk=dave.id).credit_balance == 0
    assert sum(User.objects.values_list("credit_balance", flat=True)) == total_before

    # (e) Two threads send the same transferId concurrently: single debit, both get the same transfer.
    give_credits(dave, 2)
    same_tid = str(uuid.uuid4())
    outcomes_e = []
    barrier_e = threading.Barrier(2)

    def send_same():
        barrier_e.wait(timeout=10)
        t, created = billing_services.transfer_credit(dave, {"transferId": same_tid, "recipientId": eve.id})
        outcomes_e.append((str(t.id), created))

    in_thread(send_same)
    in_thread(send_same)
    in_thread.join()

    assert len(outcomes_e) == 2
    assert {o[0] for o in outcomes_e} == {same_tid}
    assert sorted(o[1] for o in outcomes_e) == [False, True]
    assert User.objects.get(pk=dave.id).credit_balance == 1
    assert CreditLedger.objects.filter(ref=f"transfer:{same_tid}", reason="transfer_out").count() == 1
    assert CreditLedger.objects.filter(ref=f"transfer:{same_tid}", reason="transfer_in").count() == 1

    # (f) Opposite concurrent transfers between two members do not deadlock.
    m1 = make_user("member", name="M1")
    m2 = make_user("member", name="M2")
    give_credits(m1, 2)
    give_credits(m2, 2)
    barrier_f = threading.Barrier(2)
    outcomes_f = []

    def send_opp(s, r_id):
        barrier_f.wait(timeout=10)
        t, created = billing_services.transfer_credit(s, {"transferId": str(uuid.uuid4()), "recipientId": r_id})
        outcomes_f.append((s.id, r_id, str(t.id), created))

    in_thread(lambda: send_opp(m1, m2.id))
    in_thread(lambda: send_opp(m2, m1.id))
    in_thread.join()

    assert len(outcomes_f) == 2
    assert User.objects.get(pk=m1.id).credit_balance == 2
    assert User.objects.get(pk=m2.id).credit_balance == 2


def test_r9_d03_recipient_books_with_gifted_credit_until_30_day_expiry(
    settings, make_user, client_for, give_credits, make_class
):
    # Start at T0 in UTC.
    t0 = datetime(2026, 2, 2, 9, 0, tzinfo=UTC)
    clock.set_override(t0)

    sender = make_user("member", name="Sender")
    recipient = make_user("member", name="Recipient")
    other = make_user("member", name="Other")
    give_credits(sender, 10)
    give_credits(other, 5)

    sender_api = client_for(sender)
    recipient_api = client_for(recipient)
    other_api = client_for(other)

    # Transfer #1: recipient books a class under unchanged rules.
    tid1 = str(uuid.uuid4())
    assert sender_api.post(
        "/api/me/credits/transfers", {"transferId": tid1, "recipientId": recipient.id}, format="json"
    ).status_code == 201

    # Existing booking errors still apply to gifted credit without spending it.
    started_cls = make_class(starts_at=t0 - timedelta(minutes=1))
    assert recipient_api.post(f"/api/classes/{started_cls.id}/bookings").json()["error"]["code"] == "CLASS_STARTED"

    cancelled_cls = make_class(starts_at=t0 + timedelta(days=2), status=StudioClass.Status.CANCELLED)
    assert recipient_api.post(f"/api/classes/{cancelled_cls.id}/bookings").json()["error"]["code"] == "CLASS_CANCELLED"

    full_cls = make_class(starts_at=t0 + timedelta(days=2), capacity=1)
    assert other_api.post(f"/api/classes/{full_cls.id}/bookings").status_code == 201
    assert recipient_api.post(f"/api/classes/{full_cls.id}/bookings").json()["error"]["code"] == "CLASS_FULL"
    assert recipient_api.get("/api/me/credits").json()["balance"] == 1

    # Normal booking succeeds with gifted credit; balance goes to 0 and booking ledger row is written.
    open_cls = make_class(starts_at=t0 + timedelta(days=2))
    booked = recipient_api.post(f"/api/classes/{open_cls.id}/bookings")
    assert booked.status_code == 201
    assert recipient_api.get("/api/me/credits").json()["balance"] == 0
    assert CreditLedger.objects.filter(user=recipient, reason="booking", delta=-1).count() == 1

    # Transfer #2: usable at T0 + 30 days - 1 microsecond.
    tid2 = str(uuid.uuid4())
    assert sender_api.post(
        "/api/me/credits/transfers", {"transferId": tid2, "recipientId": recipient.id}, format="json"
    ).status_code == 201
    just_before = t0 + timedelta(days=30) - timedelta(microseconds=1)
    clock.set_override(just_before)
    cls_far = make_class(starts_at=t0 + timedelta(days=35))
    b2 = recipient_api.post(f"/api/classes/{cls_far.id}/bookings")
    assert b2.status_code == 201
    booking2_id = b2.json()["id"]
    assert recipient_api.get("/api/me/credits").json()["balance"] == 0

    # Spent gift is NOT expired after T0 + 30 days.
    clock.set_override(t0 + timedelta(days=31))
    assert recipient_api.get("/api/me/credits").json()["balance"] == 0
    assert CreditLedger.objects.filter(user=recipient, reason="gift_expired").count() == 0

    # Refund after expiry returns an ordinary credit that does NOT expire.
    cancel_r = recipient_api.delete(f"/api/bookings/{booking2_id}")
    assert cancel_r.status_code == 200
    assert cancel_r.json()["refundedCredits"] == 1
    clock.set_override(t0 + timedelta(days=100))
    assert recipient_api.get("/api/me/credits").json()["balance"] == 1
    assert CreditLedger.objects.filter(user=recipient, reason="gift_expired").count() == 0

    # Transfer #3: unused gift expires at exactly T + 30*24h across a DST change (America/New_York spring forward).
    settings.STUDIO_TIMEZONE = "America/New_York"
    ny = ZoneInfo("America/New_York")
    t_dst = datetime(2026, 3, 1, 9, 0, tzinfo=ny)  # EST (UTC-5); DST starts 2026-03-08 -> EDT (UTC-4)
    clock.set_override(t_dst)

    r_dst = make_user("member", name="DST Member")
    r_dst_api = client_for(r_dst)
    tid3 = str(uuid.uuid4())
    assert sender_api.post(
        "/api/me/credits/transfers", {"transferId": tid3, "recipientId": r_dst.id}, format="json"
    ).status_code == 201

    # 30 calendar days at 09:00 EDT is only 719 elapsed hours -> still usable!
    t_719h = datetime(2026, 3, 31, 9, 0, tzinfo=ny)
    assert (t_719h.astimezone(UTC) - t_dst.astimezone(UTC)) == timedelta(hours=719)
    clock.set_override(t_719h)
    assert r_dst_api.get("/api/me/credits").json()["balance"] == 1

    # Exactly 30*24h elapsed (2026-03-31 10:00 EDT) -> expired; sender sees remaining=0 even before recipient reads.
    t_720h = datetime(2026, 3, 31, 10, 0, tzinfo=ny)
    assert (t_720h.astimezone(UTC) - t_dst.astimezone(UTC)) == timedelta(days=30)
    clock.set_override(t_720h)
    sender_view = sender_api.get(f"/api/me/credits/transfers/{tid3}").json()
    assert sender_view["transfer"]["remaining"] == 0
    cls_after_dst = make_class(starts_at=t_720h + timedelta(days=2))
    expired_book = r_dst_api.post(f"/api/classes/{cls_after_dst.id}/bookings")
    assert expired_book.status_code == 402
    assert expired_book.json()["error"]["code"] == "INSUFFICIENT_CREDITS"
    assert CreditLedger.objects.filter(user=r_dst, reason="gift_expired", delta=-1, ref=f"transfer:{tid3}").count() == 1
    assert r_dst_api.get("/api/me/credits").json()["balance"] == 0

    # Repeating read or booking writes no second expiry row.
    assert r_dst_api.post(f"/api/classes/{cls_after_dst.id}/bookings").status_code == 402
    assert r_dst_api.get("/api/me/credits/transfers").json()["balance"] == 0
    assert CreditLedger.objects.filter(user=r_dst, reason="gift_expired").count() == 1

    # Gift to recipient who also has purchased credits spends gift first and keeps ordinary balance.
    combo = make_user("member", name="Combo")
    combo_api = client_for(combo)
    give_credits(combo, 2)
    clock.set_override(t0)
    tid4 = str(uuid.uuid4())
    assert sender_api.post(
        "/api/me/credits/transfers", {"transferId": tid4, "recipientId": combo.id}, format="json"
    ).status_code == 201
    assert combo_api.get("/api/me/credits").json()["balance"] == 3
    cls_combo = make_class(starts_at=t0 + timedelta(days=2), credit_cost=1)
    assert combo_api.post(f"/api/classes/{cls_combo.id}/bookings").status_code == 201
    assert CreditTransfer.objects.get(pk=tid4).gift_remaining == 0
    # After 30 days, the remaining 2 ordinary credits do NOT expire.
    clock.set_override(t0 + timedelta(days=31))
    assert combo_api.get("/api/me/credits").json()["balance"] == 2
    assert CreditLedger.objects.filter(user=combo, reason="gift_expired").count() == 0


def test_r9_d04_both_members_see_own_transfer_and_balance_within_auth_boundaries(
    api, admin, instructor, make_user, client_for, give_credits, client, outbox, monkeypatch
):
    now = datetime(2026, 2, 2, 9, 0, tzinfo=UTC)
    clock.set_override(now)

    email_calls = []
    monkeypatch.setattr(emails, "send", lambda *a, **kw: email_calls.append(("send", a, kw)))
    monkeypatch.setattr(emails, "send_quietly", lambda *a, **kw: email_calls.append(("send_quietly", a, kw)))

    sender = make_user("member", email="sender_secret@example.com", name="Lan Nguyễn")
    recipient = make_user("member", email="recipient_secret@example.com", name="Minh Trần")
    bystander = make_user("member", email="bystander@example.com", name="Người Thứ Ba")
    give_credits(sender, 4)

    sender_api = client_for(sender)
    recipient_api = client_for(recipient)
    bystander_api = client_for(bystander)

    # POST that tries to name another sender is ignored (authenticated user is always the sender).
    tid = str(uuid.uuid4())
    r = sender_api.post(
        "/api/me/credits/transfers",
        {"transferId": tid, "recipientId": recipient.id, "senderId": bystander.id, "sender": bystander.id},
        format="json",
    )
    assert r.status_code == 201
    assert CreditTransfer.objects.get(pk=tid).sender_id == sender.id

    # No emails or external messages sent.
    assert outbox == [] and mail.outbox == [] and email_calls == []

    # Sender sees transfer, counterparty fullName only, updated balance & ledger.
    s_list = sender_api.get("/api/me/credits/transfers").json()
    assert s_list["balance"] == 3
    assert s_list["nextCursor"] is None
    assert len(s_list["items"]) == 1
    assert s_list["items"][0]["transferId"] == tid
    assert s_list["items"][0]["direction"] == "sent"
    assert s_list["items"][0]["counterparty"] == {"fullName": "Minh Trần"}
    assert set(s_list["items"][0]["counterparty"].keys()) == {"fullName"}
    assert sender_api.get(f"/api/me/credits/transfers/{tid}").status_code == 200
    s_credits = sender_api.get("/api/me/credits").json()
    assert s_credits["balance"] == 3
    assert any(row["reason"] == "transfer_out" and row["delta"] == -1 for row in s_credits["ledger"])

    # Recipient sees transfer, counterparty fullName only, updated balance & ledger.
    r_list = recipient_api.get("/api/me/credits/transfers").json()
    assert r_list["balance"] == 1
    assert len(r_list["items"]) == 1
    assert r_list["items"][0]["transferId"] == tid
    assert r_list["items"][0]["direction"] == "received"
    assert r_list["items"][0]["counterparty"] == {"fullName": "Lan Nguyễn"}
    assert set(r_list["items"][0]["counterparty"].keys()) == {"fullName"}
    assert recipient_api.get(f"/api/me/credits/transfers/{tid}").status_code == 200
    r_credits = recipient_api.get("/api/me/credits").json()
    assert r_credits["balance"] == 1
    assert any(row["reason"] == "transfer_in" and row["delta"] == 1 for row in r_credits["ledger"])

    # Third member sees no trace in list or detail (404 NOT_FOUND).
    b_list = bystander_api.get("/api/me/credits/transfers").json()
    assert b_list == {"balance": 0, "items": [], "nextCursor": None}
    b_detail = bystander_api.get(f"/api/me/credits/transfers/{tid}")
    assert b_detail.status_code == 404 and b_detail.json()["error"]["code"] == "NOT_FOUND"

    # Web /me page for sender, recipient, and bystander.
    client.force_login(sender)
    s_page = client.get("/me").content.decode()
    assert 'data-testid="credit-balance">3<' in s_page
    assert "Minh Trần" in s_page and "Tặng buổi tập" in s_page
    assert "recipient_secret@example.com" not in s_page

    client.force_login(recipient)
    r_page = client.get("/me").content.decode()
    assert 'data-testid="credit-balance">1<' in r_page
    assert f'data-testid="member-id">Mã thành viên của bạn: {recipient.id}<' in r_page
    assert "Lan Nguyễn" in r_page and "Nhận tặng buổi tập" in r_page
    assert "sender_secret@example.com" not in r_page

    client.force_login(bystander)
    b_page = client.get("/me").content.decode()
    assert tid not in b_page and "Lan Nguyễn" not in b_page and "Minh Trần" not in b_page

    # Web POST action on /me/credits/transfers works and sends no email.
    clock.set_override(now + timedelta(seconds=1))
    client.force_login(sender)
    web_tid = str(uuid.uuid4())
    web_post = client.post(
        "/me/credits/transfers",
        {"transferId": web_tid, "recipientId": str(bystander.id)},
        follow=True,
    )
    assert web_post.status_code == 200
    assert b'data-testid="toast-success"' in web_post.content
    assert b'data-testid="credit-balance">2<' in web_post.content
    assert outbox == [] and mail.outbox == [] and email_calls == []

    # Cursor pagination on GET /api/me/credits/transfers.
    assert sender_api.get("/api/me/credits/transfers?limit=100").status_code == 200
    for bad_limit in ("0", "101", "abc"):
        bad = sender_api.get(f"/api/me/credits/transfers?limit={bad_limit}")
        assert bad.status_code == 422 and "limit" in bad.json()["error"]["fields"]
    bad_cur = sender_api.get("/api/me/credits/transfers?cursor=not-a-valid-cursor")
    assert bad_cur.status_code == 422 and "cursor" in bad_cur.json()["error"]["fields"]

    seen_ids = []
    cursor = None
    while True:
        url = "/api/me/credits/transfers?limit=1" + (f"&cursor={cursor}" if cursor else "")
        page = sender_api.get(url)
        assert page.status_code == 200
        data = page.json()
        seen_ids.extend(it["transferId"] for it in data["items"])
        cursor = data["nextCursor"]
        if cursor is None:
            break
    assert seen_ids == [web_tid, tid]


@pytest.mark.parametrize("role, status", [(None, 401), ("admin", 403), ("instructor", 403), ("member", 200)])
def test_r9_d04_transfers_list_and_detail_authorization(
    api, admin, instructor, make_user, client_for, give_credits, role, status
):
    sender = make_user("member", name="Auth Sender")
    recipient = make_user("member", name="Auth Recipient")
    give_credits(sender, 2)
    tid = str(uuid.uuid4())
    assert client_for(sender).post(
        "/api/me/credits/transfers", {"transferId": tid, "recipientId": recipient.id}, format="json"
    ).status_code == 201

    if role is None:
        c = api
    elif role == "admin":
        c = client_for(admin)
    elif role == "instructor":
        c = client_for(instructor)
    else:
        c = client_for(sender)

    r_list = c.get("/api/me/credits/transfers")
    assert r_list.status_code == status
    r_detail = c.get(f"/api/me/credits/transfers/{tid}")
    assert r_detail.status_code == status
    if status in (401, 403):
        expected_code = {401: "UNAUTHENTICATED", 403: "FORBIDDEN"}[status]
        assert r_list.json()["error"]["code"] == expected_code
        assert r_detail.json()["error"]["code"] == expected_code


@pytest.mark.parametrize("role, status", [(None, 401), ("admin", 403), ("instructor", 403), ("member", 201)])
def test_r9_d04_transfers_post_authorization(api, admin, instructor, make_user, client_for, give_credits, role, status):
    sender = make_user("member", name="Post Sender")
    recipient = make_user("member", name="Post Recipient")
    give_credits(sender, 2)

    if role is None:
        c = api
    elif role == "admin":
        c = client_for(admin)
    elif role == "instructor":
        c = client_for(instructor)
    else:
        c = client_for(sender)

    res = c.post(
        "/api/me/credits/transfers",
        {"transferId": str(uuid.uuid4()), "recipientId": recipient.id},
        format="json",
    )
    assert res.status_code == status
    if status in (401, 403):
        expected_code = {401: "UNAUTHENTICATED", 403: "FORBIDDEN"}[status]
        assert res.json()["error"]["code"] == expected_code
