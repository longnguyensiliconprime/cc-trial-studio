import hashlib
import hmac
import json
import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction

from accounts.models import User
from billing import lots
from billing.models import Checkout, CreditLedger, CreditLot, CreditPack, PaymentEvent
from core import clock, emails
from core.errors import ApiError
from core.validation import BIGINT_MAX, Fields
from memberships import services as memberships

log = logging.getLogger(__name__)
CHECKOUT_TTL = timedelta(minutes=30)
MAX_PRICE_VND = 10**12
# Event types for a checkout, by what was bought; renewal events refer to a membership renewal attempt (F4).
CHECKOUT_TYPES = {"checkout.succeeded": "pack", "checkout.failed": "pack",
                  "subscription.succeeded": "plan", "subscription.failed": "plan"}
RENEWAL_TYPES = ("renewal.succeeded", "renewal.failed")
EVENT_TYPES = (*CHECKOUT_TYPES, *RENEWAL_TYPES)


def vnd(amount: int) -> str:
    return f"{amount:,}".replace(",", ".") + " ₫"


# --- credits -------------------------------------------------------------------------------------------------


def adjust_balance(user_id, delta: int, reason: str, ref: str, *, refund: bool = False, now=None) -> User:
    """Change a balance and write the ledger row. Must run inside transaction.atomic(); locks the user row, then
    their credit lots. Expired lots are written off first. A spend takes from the lots expiring first; a grant
    is a new 60-day lot, or with refund=True goes back to the lots that `ref` was paid from (billing.lots)."""
    user = User.objects.select_for_update().get(pk=user_id)
    if now is None:
        now = clock.now()
    lots.expire_due(user, now)
    if user.credit_balance + delta < 0:
        raise ApiError(402, "INSUFFICIENT_CREDITS", "Không đủ buổi tập trong tài khoản.")
    user.credit_balance += delta
    user.save(update_fields=["credit_balance"])
    entry = CreditLedger.objects.create(user=user, at=now, delta=delta, reason=reason, ref=ref)
    if delta < 0:
        lots.spend(user, -delta, entry, now)
    elif delta > 0 and refund:
        lots.refund(user, delta, entry, ref, now)
    elif delta > 0:
        source = CreditLot.Source.PURCHASE if reason == "purchase" else CreditLot.Source.OTHER
        lots.grant(user, delta, entry, now, source)
    return user


def available(user_id, now) -> int:
    """The balance a decision may rely on. Locks the user row (inside a transaction) and writes off expired lots."""
    user = User.objects.select_for_update().get(pk=user_id)
    lots.expire_due(user, now)
    return user.credit_balance


def credit_snapshot(user):
    """Read the balance, lots and ledger together under the same lock used by credit writers."""
    with transaction.atomic():
        locked = User.objects.select_for_update().get(pk=user.id)
        now = clock.now()
        lots.expire_due(locked, now)
        active = list(lots.unexpired(user.id, now).order_by("expires_at", "id"))
        rows = list(locked.ledger.all()[:200])
    user.credit_balance = locked.credit_balance
    return locked.credit_balance, active, rows


def credits_for(user) -> dict:
    balance, active, rows = credit_snapshot(user)
    return {
        "balance": balance,
        "lots": [{"remaining": lot.remaining, "expiresAt": clock.iso(lot.expires_at)} for lot in active],
        "ledger": [{"at": clock.iso(r.at), "delta": r.delta, "reason": r.reason, "ref": r.ref} for r in rows],
    }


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
        adjust_balance(checkout.user_id, checkout.credits, "purchase", f"checkout:{checkout.id}", now=now)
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
