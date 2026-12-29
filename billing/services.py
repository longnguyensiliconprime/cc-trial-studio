import hashlib
import hmac
import json
import logging
import uuid
from datetime import UTC, timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q

from accounts.models import User
from billing.models import Checkout, CreditLedger, CreditPack, CreditTransfer, PaymentEvent
from core import clock, emails
from core.errors import ApiError, validation_error
from core.validation import BIGINT_MAX, Fields
from memberships import services as memberships

log = logging.getLogger(__name__)
CHECKOUT_TTL = timedelta(minutes=30)
GIFT_TTL = timedelta(days=30)
MAX_PRICE_VND = 10**12
# Event types for a checkout, by what was bought; renewal events refer to a membership renewal attempt (F4).
CHECKOUT_TYPES = {"checkout.succeeded": "pack", "checkout.failed": "pack",
                  "subscription.succeeded": "plan", "subscription.failed": "plan"}
RENEWAL_TYPES = ("renewal.succeeded", "renewal.failed")
EVENT_TYPES = (*CHECKOUT_TYPES, *RENEWAL_TYPES)


def vnd(amount: int) -> str:
    return f"{amount:,}".replace(",", ".") + " ₫"


# --- credits -------------------------------------------------------------------------------------------------


def expire_gifts(user_id, now) -> int:
    """Expire due gifted credits for `user_id` (expires_at <= now). Caller must hold the user row lock."""
    due = list(
        CreditTransfer.objects.select_for_update()
        .filter(recipient_id=user_id, gift_remaining=1, expires_at__lte=now)
        .order_by("expires_at", "id")
    )
    for transfer in due:
        transfer.gift_remaining = 0
        transfer.save(update_fields=["gift_remaining"])
        adjust_balance(user_id, -1, "gift_expired", f"transfer:{transfer.id}", at=now)
    return len(due)


def expire_gifts_for(user_id) -> int:
    """Lock the user row and expire any due gifted credits in their own transaction."""
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=user_id).values_list("pk", flat=True).first()
        return expire_gifts(user_id, clock.now())


def adjust_balance(user_id, delta: int, reason: str, ref: str, *, at=None) -> User:
    """Change a balance and write the ledger row. Must run inside transaction.atomic(); locks the user row."""
    user = User.objects.select_for_update().get(pk=user_id)
    now = at if at is not None else clock.now()
    if reason == "booking" and delta < 0:
        expire_gifts(user_id, now)
        user.refresh_from_db(fields=["credit_balance"])
    if user.credit_balance + delta < 0:
        raise ApiError(402, "INSUFFICIENT_CREDITS", "Không đủ buổi tập trong tài khoản.")
    if reason == "booking" and delta < 0:
        gifts = list(
            CreditTransfer.objects.select_for_update()
            .filter(recipient_id=user_id, gift_remaining=1)
            .order_by("expires_at", "id")[:-delta]
        )
        for gift in gifts:
            gift.gift_remaining = 0
            gift.save(update_fields=["gift_remaining"])
    user.credit_balance += delta
    user.save(update_fields=["credit_balance"])
    CreditLedger.objects.create(user=user, at=now, delta=delta, reason=reason, ref=ref)
    return user


def credits_for(user) -> dict:
    expire_gifts_for(user.id)
    user.refresh_from_db(fields=["credit_balance"])
    rows = user.ledger.all()[:200]
    return {
        "balance": user.credit_balance,
        "ledger": [{"at": clock.iso(r.at), "delta": r.delta, "reason": r.reason, "ref": r.ref} for r in rows],
    }


def transfer_to_dict(t: CreditTransfer, viewer_id: int, *, now=None) -> dict:
    sent = t.sender_id == viewer_id
    counterparty = t.recipient if sent else t.sender
    checked_at = now if now is not None else clock.now()
    remaining = 0 if t.expires_at <= checked_at else t.gift_remaining
    return {
        "transferId": str(t.id),
        "direction": "sent" if sent else "received",
        "credits": 1,
        "counterparty": {"fullName": counterparty.full_name},
        "createdAt": clock.iso(t.created_at),
        "expiresAt": clock.iso(t.expires_at),
        "remaining": remaining,
    }


def transfers_qs(user):
    return (
        CreditTransfer.objects.select_related("sender", "recipient")
        .filter(Q(sender=user) | Q(recipient=user))
        .order_by("-created_at", "-id")
    )


def transfers_for(user) -> list[CreditTransfer]:
    expire_gifts_for(user.id)
    user.refresh_from_db(fields=["credit_balance"])
    return list(transfers_qs(user)[:50])


def transfer_for(user, transfer_id) -> CreditTransfer:
    expire_gifts_for(user.id)
    user.refresh_from_db(fields=["credit_balance"])
    t = transfers_qs(user).filter(pk=transfer_id).first()
    if t is None:
        raise ApiError(404, "NOT_FOUND", "Không tìm thấy.")
    return t


def transfer_credit(sender: User, data) -> tuple[CreditTransfer, bool]:
    """Transfer 1 purchased class credit from `sender` to another active member. Returns (transfer, created)."""
    f = Fields(data)
    raw_tid = f.data.get("transferId")
    try:
        transfer_id = uuid.UUID(raw_tid.strip()) if isinstance(raw_tid, str) and raw_tid.strip() else None
    except ValueError:
        transfer_id = None
    if transfer_id is None:
        f.error("transferId", "Phải là mã UUID hợp lệ.")
    else:
        f.out["transfer_id"] = transfer_id
    f.integer("recipientId", "recipient_id", lo=1, hi=BIGINT_MAX)
    if f.has("credits"):
        f.integer("credits", "credits", lo=1, hi=1)
    v = f.check()

    recipient_id = v["recipient_id"]
    transfer_id = v["transfer_id"]
    invalid_recipient = validation_error({"recipientId": "Người nhận không hợp lệ."})
    if recipient_id == sender.id:
        raise invalid_recipient

    expired_before_402 = False
    try:
        with transaction.atomic():
            ids = sorted((sender.id, recipient_id))
            locked = {u.id: u for u in User.objects.select_for_update().filter(pk__in=ids).order_by("pk")}
            sender_row = locked.get(sender.id)
            recipient = locked.get(recipient_id)
            if (
                sender_row is None
                or recipient is None
                or not recipient.is_active
                or recipient.role != User.Role.MEMBER
            ):
                raise invalid_recipient

            now = clock.now().astimezone(UTC)
            expires_at = now + GIFT_TTL
            try:
                with transaction.atomic():
                    transfer = CreditTransfer.objects.create(
                        id=transfer_id,
                        sender=sender_row,
                        recipient=recipient,
                        created_at=now,
                        expires_at=expires_at,
                        gift_remaining=1,
                    )
            except IntegrityError:
                existing = CreditTransfer.objects.select_related("sender", "recipient").get(pk=transfer_id)
                if existing.sender_id == sender.id and existing.recipient_id == recipient.id:
                    expire_gifts(sender.id, now)
                    sender.refresh_from_db(fields=["credit_balance"])
                    return existing, False
                raise ApiError(409, "TRANSFER_ID_REUSED", "Mã chuyển buổi đã được sử dụng.") from None

            if expire_gifts(sender.id, now):
                expired_before_402 = True
                sender_row.refresh_from_db(fields=["credit_balance"])
            unspent_gifts = CreditTransfer.objects.filter(recipient_id=sender.id, gift_remaining=1).count()
            if sender_row.credit_balance - unspent_gifts < 1:
                raise ApiError(402, "INSUFFICIENT_CREDITS", "Không đủ buổi tập đã mua để tặng.")

            ref = f"transfer:{transfer.id}"
            adjust_balance(sender.id, -1, "transfer_out", ref, at=now)
            adjust_balance(recipient.id, 1, "transfer_in", ref, at=now)
            sender.refresh_from_db(fields=["credit_balance"])
            return transfer, True
    except ApiError as e:
        if e.code == "INSUFFICIENT_CREDITS" and expired_before_402:
            expire_gifts_for(sender.id)
        raise


# --- packs ---------------------------------------------------------------------------------------------------


def pack_to_dict(p: CreditPack) -> dict:
    return {"id": p.id, "name": p.name, "credits": p.credits, "priceVnd": p.price_vnd, "active": p.active}


def create_pack(data) -> CreditPack:
    f = Fields(data)
    f.text("name", "name")
    f.integer("credits", "credits", lo=1, hi=1000)
    f.integer("priceVnd", "price_vnd", lo=1, hi=MAX_PRICE_VND)
    if f.has("active"):
        f.boolean("active", "active")
    return CreditPack.objects.create(**f.check())


def update_pack(pk, data) -> CreditPack:
    """Only name and active can change; prices are immutable so open checkouts keep their meaning."""
    pack = CreditPack.objects.filter(pk=pk).first()
    if pack is None:
        raise ApiError(404, "NOT_FOUND", "Không tìm thấy gói.")
    f = Fields(data)
    for key in ("credits", "priceVnd"):
        if f.has(key):
            f.error(key, "Không thể thay đổi; hãy tạo gói mới.")
    if f.has("name"):
        f.text("name", "name")
    if f.has("active"):
        f.boolean("active", "active")
    for k, v in f.check().items():
        setattr(pack, k, v)
    pack.save()
    return pack


# --- checkout & webhook --------------------------------------------------------------------------------------


def start_checkout(user, pack_id) -> Checkout:
    pack = CreditPack.objects.filter(pk=pack_id, active=True).first()
    if pack is None:
        raise ApiError(404, "NOT_FOUND", "Không tìm thấy gói.")
    now = clock.now()
    return Checkout.objects.create(
        user=user, pack=pack, credits=pack.credits, amount_vnd=pack.price_vnd,
        created_at=now, expires_at=now + CHECKOUT_TTL,
    )


def sign(raw: bytes) -> str:
    return hmac.new(settings.FAKEPAY_SECRET.encode(), raw, hashlib.sha256).hexdigest()


def _parse_event(raw: bytes) -> dict:
    try:
        data = json.loads(raw)
    except ValueError:
        raise ApiError(400, "BAD_REQUEST", "JSON không hợp lệ.") from None
    f = Fields(data)
    f.text("eventId", "event_id")
    f.integer("amountVnd", "amount_vnd", hi=BIGINT_MAX)
    type_ = data.get("type") if isinstance(data, dict) else None
    if type_ not in EVENT_TYPES:
        f.error("type", "Phải là một trong: " + ", ".join(EVENT_TYPES) + ".")
    else:
        f.out["type"] = type_
    if type_ in RENEWAL_TYPES:
        f.text("renewalId", "checkout_ref", max_len=100)
        f.integer("membershipId", "membership_id", lo=1, hi=BIGINT_MAX)
    else:
        f.text("checkoutId", "checkout_ref", max_len=100)
    return f.check()


def handle_webhook(raw: bytes, signature: str | None) -> str:
    """Process one FakePay delivery; returns the outcome. The only code path that grants purchased credits,
    starts a membership or renews one."""
    if not signature or not hmac.compare_digest(signature.strip().lower(), sign(raw)):
        raise ApiError(401, "INVALID_SIGNATURE", "Chữ ký webhook không hợp lệ.")
    ev = _parse_event(raw)
    membership_id = ev.pop("membership_id", None)
    now = clock.now()
    paid = notice = None
    with transaction.atomic():
        try:
            with transaction.atomic():
                event = PaymentEvent.objects.create(received_at=now, **ev)
        except IntegrityError:
            return "duplicate"
        if ev["type"] in RENEWAL_TYPES:
            outcome, notice = memberships.on_renewal_event(ev | {"membership_id": membership_id}, now)
        else:
            outcome, paid, notice = _on_checkout_event(ev, now)
        event.outcome = outcome
        event.save(update_fields=["outcome"])
    level = logging.INFO if outcome in ("paid", "failed", "renewed", "renewal_failed") else logging.WARNING
    log.log(level, "fakepay webhook event=%s type=%s ref=%s amount=%s outcome=%s",
            ev["event_id"], ev["type"], ev["checkout_ref"], ev["amount_vnd"], outcome)
    if paid:
        _send_receipt(paid)
    if notice:
        notice()
    return outcome


def _on_checkout_event(ev, now):
    """A checkout/subscription event; returns (outcome, pack checkout to send a receipt for, other email)."""
    paid = notice = None
    try:
        checkout = Checkout.objects.select_for_update().filter(pk=uuid.UUID(ev["checkout_ref"])).first()
    except ValueError:
        checkout = None
    if checkout is None:
        outcome = "unknown_checkout"
    elif checkout.status != Checkout.Status.PENDING:
        outcome = f"ignored_{checkout.status}"
    elif checkout.expires_at <= now:
        checkout.status = Checkout.Status.EXPIRED
        checkout.save(update_fields=["status"])
        outcome = "ignored_expired"
    elif CHECKOUT_TYPES[ev["type"]] != ("plan" if checkout.plan_id else "pack"):
        outcome = "type_mismatch"
    elif ev["type"].endswith(".failed"):
        checkout.status = Checkout.Status.FAILED
        checkout.save(update_fields=["status"])
        outcome = "failed"
    elif ev["amount_vnd"] != checkout.amount_vnd:
        outcome = "amount_mismatch"
    elif checkout.plan_id:
        m = memberships.activate(checkout, now)
        if m is None:
            outcome = "already_subscribed"
        else:
            checkout.status, checkout.paid_at = Checkout.Status.PAID, now
            checkout.save(update_fields=["status", "paid_at"])
            outcome, notice = "paid", memberships.receipt(m, checkout.amount_vnd, checkout.id, renewed=False)
    else:
        checkout.status, checkout.paid_at = Checkout.Status.PAID, now
        checkout.save(update_fields=["status", "paid_at"])
        adjust_balance(checkout.user_id, checkout.credits, "purchase", f"checkout:{checkout.id}")
        outcome, paid = "paid", checkout
    return outcome, paid, notice


def _send_receipt(c: Checkout) -> None:
    emails.send_quietly(
        c.user.email,
        "Biên nhận thanh toán",
        f"Xin chào {c.user.full_name},\n\nCảm ơn bạn đã thanh toán.\n\nGói: {c.pack.name}\n"
        f"Số buổi: {c.credits}\nSố tiền: {vnd(c.amount_vnd)}\nMã giao dịch: {c.id}\n"
        f"Thời gian: {clock.format_vi(c.paid_at)}\n\nStudio",
    )
