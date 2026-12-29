from django.conf import settings
from django.db import models

from classes.models import StudioClass


class Booking(models.Model):
    class Status(models.TextChoices):
        BOOKED = "booked"
        CANCELLED = "cancelled"  # by the member
        CLASS_CANCELLED = "class_cancelled"  # the studio cancelled the class
        LATE_CANCELLED = "late_cancelled"  # by the member, under 24 h before the start: 50% or no refund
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
    # F3-B: when the admin last moved this class's start by more than 60 minutes while this booking was active.
    # The member may cancel with a full refund in [schedule_changed_at, schedule_changed_at + 48 h).
    schedule_changed_at = models.DateTimeField(null=True, blank=True)
    # Why refunded_credits is what it is, for member cancellations: "NOTICE" (the refund tiers) or
    # "SCHEDULE_CHANGED". Blank for older rows and other statuses (see services.refund_reason).
    refund_reason = models.CharField(max_length=20, blank=True, default="")
    # F4: set when the booking was made through a membership (credits_paid is then 0).
    membership = models.ForeignKey(
        "memberships.Membership", on_delete=models.PROTECT, null=True, blank=True, related_name="bookings"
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
        OFFERED = "offered"  # holds a freed spot until offer_expires_at (spots freed within 2 h of the start)
        PROMOTED = "promoted"  # booked automatically when a spot freed up
        ACCEPTED = "accepted"  # the member accepted an offer and was booked
        OFFER_EXPIRED = "offer_expired"  # an offer was not accepted in time; the member left the line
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
    offered_at = models.DateTimeField(null=True, blank=True)
    offer_expires_at = models.DateTimeField(null=True, blank=True)
    offered_via_membership = models.BooleanField(default=False)
    # F3-B: when the class's start last moved by more than 60 minutes while this entry was in line. A booking the
    # member gets from this entry inherits it (bookings.class_changes.inherit_window), so the same free-cancel
    # window [schedule_changed_at, + 48 h) applies to it.
    schedule_changed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "studio_class"], condition=models.Q(status__in=["waiting", "offered"]),
                name="one_open_entry",
            )
        ]
        indexes = [models.Index(fields=["studio_class", "status", "id"], name="waitlist_line")]


# Waitlist entries still in line: waiting, or holding an open offer.
IN_LINE = (WaitlistEntry.Status.WAITING, WaitlistEntry.Status.OFFERED)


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
