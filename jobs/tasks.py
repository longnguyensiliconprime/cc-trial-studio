"""Job functions. Each takes the app's current time and returns how many items it handled."""

import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Exists, OuterRef

from billing import lots
from billing.models import Checkout
from bookings.attendance import auto_attend
from bookings.models import Booking
from bookings.services import cancel_after_expiry
from bookings.waitlist import close_started, expire_offers
from classes import series
from classes.models import StudioClass
from core import clock, emails
from memberships import services as memberships

log = logging.getLogger(__name__)

REMINDER_LEAD = timedelta(hours=24)
REMINDER_TOLERANCE = timedelta(minutes=5)


def _already_reminded():
    """True when this member was already reminded about this class, e.g. on a booking they cancelled and redid."""
    return Exists(
        Booking.objects.filter(
            user_id=OuterRef("user_id"), studio_class_id=OuterRef("studio_class_id"), reminder_sent_at__isnull=False
        )
    )


def send_reminders(now) -> int:
    """One reminder per member and class, for active bookings whose class starts in 24h ± 5 min."""
    lo, hi = now + REMINDER_LEAD - REMINDER_TOLERANCE, now + REMINDER_LEAD + REMINDER_TOLERANCE
    due = Booking.objects.filter(
        status=Booking.Status.BOOKED,
        reminder_sent_at__isnull=True,
        studio_class__status=StudioClass.Status.SCHEDULED,
        studio_class__starts_at__gte=lo,
        studio_class__starts_at__lte=hi,
    ).exclude(_already_reminded()).order_by("studio_class__starts_at", "pk").values_list("pk", flat=True)
    sent = 0
    for pk in list(due):
        try:
            sent += _remind_one(pk, now)
        except Exception:  # noqa: BLE001 - one bad recipient/SMTP hiccup must not block the others
            log.exception("reminder failed for booking %s; will retry next tick", pk)
    return sent


def _remind_one(pk, now) -> int:
    with transaction.atomic():
        # Re-check under a row lock; skip rows another worker is handling right now.
        b = (
            Booking.objects.select_for_update(skip_locked=True, of=("self",))
            .select_related("user", "studio_class__instructor")
            .filter(pk=pk, status=Booking.Status.BOOKED, reminder_sent_at__isnull=True,
                    studio_class__status=StudioClass.Status.SCHEDULED)
            .exclude(_already_reminded())
            .first()
        )
        if b is None:
            return 0
        c = b.studio_class
        # Sent inside the transaction: if SMTP fails, this row stays unmarked and is retried next tick.
        emails.send(
            b.user.email,
            "Nhắc lịch: lớp học ngày mai",
            f"Xin chào {b.user.full_name},\n\nNhắc bạn lịch tập ngày mai:\n\n{c.title}\n"
            f"{clock.format_vi(c.starts_at)}\nThời lượng: {c.duration_minutes} phút\n"
            f"Giảng viên: {c.instructor.full_name}\n\nHẹn gặp bạn ở Studio!",
        )
        b.reminder_sent_at = now
        b.save(update_fields=["reminder_sent_at"])
        return 1


def expire_checkouts(now) -> int:
    n = Checkout.objects.filter(status=Checkout.Status.PENDING, expires_at__lte=now).update(
        status=Checkout.Status.EXPIRED
    )
    if n:
        log.info("expired %s checkouts", n)
    return n


def close_started_waitlists(now) -> int:
    """Close the waitlist of every class that has started; each member left in line gets one email."""
    return close_started(now)


def auto_mark_attended(now) -> int:
    """Bookings still unmarked 24 hours after their class ended count as attended."""
    return auto_attend(now)


def expire_waitlist_offers(now) -> int:
    """Offers not accepted within 30 minutes pass to the next member in line."""
    return expire_offers(now)


def extend_series(now) -> int:
    """Keep every recurring series generated 8 weeks ahead (studio-local dates)."""
    return series.extend_all(now)


def renew_memberships(now) -> int:
    """From 3 days before a membership's period ends, ask FakePay to charge the next month; retry daily."""
    return memberships.attempt_renewals(now)


def advance_memberships(now) -> int:
    """Period over without renewal -> grace (3 days) -> expired; no auto-renew -> expired at the period end."""
    return memberships.advance_statuses(now)


def cancel_expired_membership_bookings(now) -> int:
    """Bookings made through an expired membership, for classes from the expiry on, are cancelled (email)."""
    return cancel_after_expiry(now)


def expire_credit_lots(now) -> int:
    """Credit lots past their expiry are written off (ledger row "expired")."""
    return lots.expire_all(now)


def warn_expiring_credits(now) -> int:
    """Email "Credit sắp hết hạn" once per lot, 7 days before it expires with credits left."""
    return lots.warn_expiring(now)
