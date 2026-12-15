from django.conf import settings
from django.db import models

from classes.models import StudioClass


class Booking(models.Model):
    class Status(models.TextChoices):
        BOOKED = "booked"
        CANCELLED = "cancelled"  # by the member
        CLASS_CANCELLED = "class_cancelled"  # the studio cancelled the class
        LATE_CANCELLED = "late_cancelled"  # by the member, less than 12 h before the start: no refund
        ATTENDED = "attended"
        NO_SHOW = "no_show"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="bookings")
    studio_class = models.ForeignKey(StudioClass, on_delete=models.CASCADE, related_name="bookings")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.BOOKED)
    credits_paid = models.PositiveIntegerField()
    created_at = models.DateTimeField()
    cancelled_at = models.DateTimeField(null=True, blank=True)
    reminder_sent_at = models.DateTimeField(null=True, blank=True)
    refunded_credits = models.PositiveIntegerField(default=0)
    # Attendance: who set attended/no_show and when (marked_by is null when the auto-attend job did it).
    marked_at = models.DateTimeField(null=True, blank=True)
    marked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "studio_class"], condition=models.Q(status__in=["booked", "attended", "no_show"]),
                name="one_held_booking",
            )
        ]


# Statuses that hold a spot in the class: still booked, or already marked at the class.
HELD = (Booking.Status.BOOKED, Booking.Status.ATTENDED, Booking.Status.NO_SHOW)


class WaitlistEntry(models.Model):
    """A member's place in line for a full class. The line is ordered by id (join order)."""

    class Status(models.TextChoices):
        WAITING = "waiting"
        PROMOTED = "promoted"  # booked automatically when a spot freed up
        BOOKED = "booked"  # the member booked the class themselves (a spot was open)
        LEFT = "left"  # the member left the line
        CLOSED = "closed"  # the class started before a spot freed up
        CLASS_CANCELLED = "class_cancelled"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="waitlist_entries")
    studio_class = models.ForeignKey(StudioClass, on_delete=models.CASCADE, related_name="waitlist_entries")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.WAITING)
    created_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    booking = models.ForeignKey(Booking, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    # When the "not enough credits" email went out for this entry (sent at most once per member and class).
    short_notified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "studio_class"], condition=models.Q(status="waiting"), name="one_waiting_entry"
            )
        ]
        indexes = [models.Index(fields=["studio_class", "status", "id"], name="waitlist_line")]


class Suspension(models.Model):
    """A member may not book from started_at until `until` (3 no-shows in 30 days), unless an admin lifts it."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="suspensions")
    started_at = models.DateTimeField()
    until = models.DateTimeField()
    # The no-show that made it the third one.
    booking = models.ForeignKey(Booking, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    lifted_at = models.DateTimeField(null=True, blank=True)
    lifted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        indexes = [models.Index(fields=["user", "until"], name="suspension_user_until")]
