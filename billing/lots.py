"""Credit lots (R2): credits expire.

Every grant of credits is a lot with its own expiry: a purchase lasts 60 days, counted from the studio-local day
of the purchase, and ends at midnight after that day. Spending takes from the unexpired lot that expires first.
A refund goes back to the lot(s) its booking was paid from; the part whose lot has expired meanwhile becomes a
new lot lasting 14 days from the refund. A lot past its expiry is written off with a ledger row `expired`.

`User.credit_balance` stays the cached sum of `remaining` over the member's lots, so expired lots are written
off (expire_due) before any balance is read for a decision or changed. Everything here runs inside a
transaction holding the member's user row lock, then locks their lot rows (the jobs at the end take that lock).
"""

import logging
from collections import defaultdict
from datetime import datetime, time, timedelta

from django.db import transaction

from accounts.models import User
from billing.models import CreditLedger, CreditLot, CreditLotMove
from core import clock, emails

log = logging.getLogger(__name__)

PURCHASE_DAYS = 60
REFUND_DAYS = 14
WARN_BEFORE = timedelta(days=7)
EXPIRED = "expired"  # ledger reason


def expiry(now: datetime, days: int) -> datetime:
    """End of the studio-local day `days` days after `now`'s day: midnight starting the day after it."""
    last_day = clock.local(now).date() + timedelta(days=days)
    return datetime.combine(last_day + timedelta(days=1), time.min, clock.studio_tz())


def last_day(lot: CreditLot):
    """The last studio-local day the lot can be used."""
    return clock.local(lot.expires_at - timedelta(microseconds=1)).date()


def unexpired(user_id, now):
    return CreditLot.objects.filter(user_id=user_id, expires_at__gt=now, remaining__gt=0)


def _move(entry, lot, delta) -> None:
    CreditLotMove.objects.create(entry=entry, lot=lot, delta=delta)


def expire_due(user, now) -> int:
    """Write off lots of a locked user that expired with credits left: one `expired` ledger row each, dated at
    the lot's expiry. Updates and saves user.credit_balance; returns how many lots were written off."""
    lots = list(CreditLot.objects.select_for_update().filter(user=user, expires_at__lte=now, remaining__gt=0)
                .order_by("expires_at", "id"))
    total = 0
    for lot in lots:
        n, lot.remaining = lot.remaining, 0
        lot.save(update_fields=["remaining"])
        entry = CreditLedger.objects.create(user=user, at=lot.expires_at, delta=-n, reason=EXPIRED, ref=f"lot:{lot.id}")
        _move(entry, lot, -n)
        total += n
    if total:
        user.credit_balance -= total
        user.save(update_fields=["credit_balance"])
    return len(lots)


def grant(user, n: int, entry, now, source=CreditLot.Source.PURCHASE, days=PURCHASE_DAYS) -> CreditLot:
    lot = CreditLot.objects.create(user=user, source=source, created_at=now, expires_at=expiry(now, days),
                                   granted=n, remaining=n)
    _move(entry, lot, n)
    return lot


def spend(user, n: int, entry, now) -> None:
    """Take n credits from the unexpired lots, the one expiring first first. The caller has checked the balance."""
    for lot in unexpired(user.id, now).select_for_update().order_by("expires_at", "id"):
        take = min(n, lot.remaining)
        lot.remaining -= take
        lot.save(update_fields=["remaining"])
        _move(entry, lot, -take)
        n -= take
        if n == 0:
            return
    raise AssertionError(f"credit lots of user {user.id} hold less than the balance")


def refund(user, n: int, entry, ref: str, now) -> None:
    """Give back n credits taken earlier under `ref` (e.g. "booking:12").

    They go back to the lots the credits came from, the unexpired lot that expires last first (a partial refund
    keeps the longest-lived credits). The part that came from lots expired by now becomes one new lot lasting
    14 days. Credits spent before lots existed (no lot history for `ref`) go to a new lot that lasts as long as
    the member's upgrade lot, and at least 14 days."""
    net: dict[int, int] = defaultdict(int)
    moves = CreditLotMove.objects.filter(entry__user=user, entry__ref=ref).exclude(entry=entry)
    for lot_id, delta in moves.values_list("lot_id", "delta"):
        net[lot_id] += delta
    still_owed = max(0, -sum(net.values()))  # what was spent under ref and not yet given back anywhere
    sources = CreditLot.objects.select_for_update().filter(pk__in=[k for k, v in net.items() if v < 0])
    left = n
    for lot in sorted(sources, key=lambda lot: (lot.expires_at, lot.id), reverse=True):
        back = min(left, still_owed, -net[lot.id])
        if back <= 0:
            continue
        if lot.expires_at > now:
            lot.remaining += back
            lot.save(update_fields=["remaining"])
            _move(entry, lot, back)
        else:
            _add_to_new_lot(user, back, entry, now, expiry(now, REFUND_DAYS))
        left -= back
        still_owed -= back
    if left:
        upgrade = CreditLot.objects.filter(user=user, source=CreditLot.Source.UPGRADE).order_by("-id").first()
        until = max(expiry(now, REFUND_DAYS), upgrade.expires_at if upgrade else now)
        _add_to_new_lot(user, left, entry, now, until)


def _add_to_new_lot(user, n, entry, now, expires_at) -> None:
    """Refunds of one ledger row that need a new lot share it (same expiry)."""
    lot = (CreditLot.objects.select_for_update()
           .filter(user=user, moves__entry=entry, source=CreditLot.Source.REFUND, expires_at=expires_at).first())
    if lot is None:
        lot = CreditLot.objects.create(user=user, source=CreditLot.Source.REFUND, created_at=now,
                                       expires_at=expires_at, granted=n, remaining=n)
        _move(entry, lot, n)
        return
    lot.granted += n
    lot.remaining += n
    lot.save(update_fields=["granted", "remaining"])
    move = lot.moves.get(entry=entry)
    move.delta += n
    move.save(update_fields=["delta"])


def lots_for(user_id, now) -> list[dict]:
    return [{"remaining": lot.remaining, "expiresAt": clock.iso(lot.expires_at)}
            for lot in unexpired(user_id, now).order_by("expires_at", "id")]



# --- jobs (each lot or member in its own transaction; failures are retried next tick) ---------------------------


def expire_all(now) -> int:
    """Job: write off every lot that expired with credits left (ledger row `expired`); returns lots written off."""
    users = (CreditLot.objects.filter(expires_at__lte=now, remaining__gt=0)
             .order_by("user_id").values_list("user_id", flat=True).distinct())
    done = 0
    for user_id in list(users):
        try:
            with transaction.atomic():
                done += expire_due(User.objects.select_for_update().get(pk=user_id), now)
        except Exception:  # noqa: BLE001 - one member must not block the others
            log.exception("expiring credit lots of user %s failed; will retry next tick", user_id)
    return done


def warn_expiring(now) -> int:
    """Job: email "Credit sắp hết hạn" once per lot, from 7 days before it expires while credits are left."""
    due = (CreditLot.objects.filter(warned_at__isnull=True, remaining__gt=0, expires_at__gt=now,
                                    expires_at__lte=now + WARN_BEFORE)
           .order_by("expires_at", "id").values_list("pk", flat=True))
    sent = 0
    for pk in list(due):
        try:
            sent += _warn_one(pk, now)
        except Exception:  # noqa: BLE001 - one bad recipient/SMTP hiccup must not block the others
            log.exception("credit expiry warning for lot %s failed; will retry next tick", pk)
    return sent


def _warn_one(pk, now) -> int:
    with transaction.atomic():
        lot = (CreditLot.objects.select_for_update(skip_locked=True, of=("self",)).select_related("user")
               .filter(pk=pk, warned_at__isnull=True, remaining__gt=0, expires_at__gt=now).first())
        if lot is None:
            return 0
        u = lot.user
        # Sent inside the transaction: if SMTP fails, the lot stays unmarked and is retried next tick.
        emails.send(
            u.email,
            "Credit sắp hết hạn",
            f"Xin chào {u.full_name},\n\n{lot.remaining} buổi tập trong tài khoản của bạn sẽ hết hạn vào cuối ngày "
            f"{last_day(lot):%d/%m/%Y}. Hãy đặt lớp trước thời điểm đó; buổi chưa dùng sẽ không còn tính vào số dư."
            f"\n\nStudio",
        )
        lot.warned_at = now
        lot.save(update_fields=["warned_at"])
        return 1
