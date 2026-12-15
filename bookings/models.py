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
