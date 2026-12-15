from django.conf import settings
from django.db import models

from classes.models import StudioClass


class Booking(models.Model):
    class Status(models.TextChoices):
        BOOKED = "booked"
        CANCELLED = "cancelled"  # by the member
        CLASS_CANCELLED = "class_cancelled"  # the studio cancelled the class

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="bookings")
    studio_class = models.ForeignKey(StudioClass, on_delete=models.CASCADE, related_name="bookings")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.BOOKED)
    credits_paid = models.PositiveIntegerField()
    created_at = models.DateTimeField()
    cancelled_at = models.DateTimeField(null=True, blank=True)
    reminder_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "studio_class"], condition=models.Q(status="booked"), name="one_active_booking"
            )
        ]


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
