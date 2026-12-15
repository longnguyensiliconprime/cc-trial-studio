"""Job functions. Each takes the app's current time and returns how many items it handled."""

import logging
from datetime import timedelta

from django.db import transaction

from billing.models import Checkout
from bookings.models import Booking
from classes.models import StudioClass
from core import clock, emails

log = logging.getLogger(__name__)

REMINDER_LEAD = timedelta(hours=24)
REMINDER_TOLERANCE = timedelta(minutes=5)


def send_reminders(now) -> int:
    """One reminder per active booking whose class starts in 24h ± 5 min."""
    lo, hi = now + REMINDER_LEAD - REMINDER_TOLERANCE, now + REMINDER_LEAD + REMINDER_TOLERANCE
    due = Booking.objects.filter(
        status=Booking.Status.BOOKED,
        reminder_sent_at__isnull=True,
        studio_class__status=StudioClass.Status.SCHEDULED,
        studio_class__starts_at__gte=lo,
        studio_class__starts_at__lte=hi,
    ).order_by("studio_class__starts_at", "pk").values_list("pk", flat=True)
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
