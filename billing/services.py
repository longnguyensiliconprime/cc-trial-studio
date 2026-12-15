import hashlib
import hmac
import json
import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction

from accounts.models import User
from billing.models import Checkout, CreditLedger, CreditPack, PaymentEvent
from core import clock, emails
from core.errors import ApiError
from core.validation import BIGINT_MAX, Fields

log = logging.getLogger(__name__)
CHECKOUT_TTL = timedelta(minutes=30)
MAX_PRICE_VND = 10**12
EVENT_TYPES = ("checkout.succeeded", "checkout.failed")


def vnd(amount: int) -> str:
    return f"{amount:,}".replace(",", ".") + " ₫"


# --- credits -------------------------------------------------------------------------------------------------


def adjust_balance(user_id, delta: int, reason: str, ref: str) -> User:
    """Change a balance and write the ledger row. Must run inside transaction.atomic(); locks the user row."""
    user = User.objects.select_for_update().get(pk=user_id)
    if user.credit_balance + delta < 0:
        raise ApiError(402, "INSUFFICIENT_CREDITS", "Không đủ buổi tập trong tài khoản.")
    user.credit_balance += delta
    user.save(update_fields=["credit_balance"])
    CreditLedger.objects.create(user=user, at=clock.now(), delta=delta, reason=reason, ref=ref)
    return user


def credits_for(user) -> dict:
    user.refresh_from_db(fields=["credit_balance"])
    rows = user.ledger.all()[:200]
    return {
        "balance": user.credit_balance,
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
    f.text("checkoutId", "checkout_ref", max_len=100)
    f.integer("amountVnd", "amount_vnd", hi=BIGINT_MAX)
    if not isinstance(data, dict) or data.get("type") not in EVENT_TYPES:
        f.error("type", "Phải là checkout.succeeded hoặc checkout.failed.")
    else:
        f.out["type"] = data["type"]
    return f.check()


def handle_webhook(raw: bytes, signature: str | None) -> str:
    """Process one FakePay delivery; returns the outcome. The only code path that grants purchased credits."""
    if not signature or not hmac.compare_digest(signature.strip().lower(), sign(raw)):
        raise ApiError(401, "INVALID_SIGNATURE", "Chữ ký webhook không hợp lệ.")
    ev = _parse_event(raw)
    now = clock.now()
    paid = None
    with transaction.atomic():
        try:
            with transaction.atomic():
                event = PaymentEvent.objects.create(received_at=now, **ev)
        except IntegrityError:
            return "duplicate"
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
        elif ev["type"] == "checkout.failed":
            checkout.status = Checkout.Status.FAILED
            checkout.save(update_fields=["status"])
            outcome = "failed"
        elif ev["amount_vnd"] != checkout.amount_vnd:
            outcome = "amount_mismatch"
        else:
            checkout.status, checkout.paid_at = Checkout.Status.PAID, now
            checkout.save(update_fields=["status", "paid_at"])
            adjust_balance(checkout.user_id, checkout.credits, "purchase", f"checkout:{checkout.id}")
            outcome, paid = "paid", checkout
        event.outcome = outcome
        event.save(update_fields=["outcome"])
    level = logging.INFO if outcome in ("paid", "failed") else logging.WARNING
    log.log(level, "fakepay webhook event=%s checkout=%s amount=%s outcome=%s",
            ev["event_id"], ev["checkout_ref"], ev["amount_vnd"], outcome)
    if paid:
        _send_receipt(paid)
    return outcome


def _send_receipt(c: Checkout) -> None:
    emails.send_quietly(
        c.user.email,
        "Biên nhận thanh toán",
        f"Xin chào {c.user.full_name},\n\nCảm ơn bạn đã thanh toán.\n\nGói: {c.pack.name}\n"
        f"Số buổi: {c.credits}\nSố tiền: {vnd(c.amount_vnd)}\nMã giao dịch: {c.id}\n"
        f"Thời gian: {clock.format_vi(c.paid_at)}\n\nStudio",
    )
