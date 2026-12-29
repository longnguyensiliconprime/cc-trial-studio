import uuid

from django.conf import settings
from django.db import models


class Plan(models.Model):
    """A monthly unlimited membership the admin sells. Price and limit are immutable (like credit packs)."""

    name = models.CharField(max_length=200)
    price_vnd = models.PositiveBigIntegerField()
    max_bookings_per_day = models.PositiveIntegerField(default=1)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Membership(models.Model):
    """One subscription of a member to a plan, from the first payment until it expires.

    The paid period is [period_start, period_end); renewals move it forward one month at a time, counted from
    `started_at` (month `periods`), so a membership started on the 31st keeps ending on the last day of short
    months without drifting.
    """

    class Status(models.TextChoices):
        ACTIVE = "active"
        GRACE = "grace"  # the period ended without a successful renewal; usable for 3 more days
        EXPIRED = "expired"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="memberships")
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="memberships")
    checkout = models.OneToOneField("billing.Checkout", on_delete=models.PROTECT, related_name="membership")
    # Snapshot of the plan at subscription time.
    price_vnd = models.PositiveBigIntegerField()
    max_bookings_per_day = models.PositiveIntegerField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    started_at = models.DateTimeField()
    periods = models.PositiveIntegerField(default=1)  # months paid so far
    period_start = models.DateTimeField()
    period_end = models.DateTimeField(db_index=True)
    pause_offset_days = models.PositiveIntegerField(default=0)
    auto_renew = models.BooleanField(default=True)
    expired_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user"], condition=models.Q(status__in=["active", "grace"]), name="one_live_membership"
            )
        ]


class Renewal(models.Model):
    """One attempt to charge the next month. FakePay answers with renewal.succeeded / renewal.failed."""

    class Status(models.TextChoices):
        PENDING = "pending"
        SUCCEEDED = "succeeded"
        FAILED = "failed"
        CANCELLED = "cancelled"  # the member turned auto-renew off before FakePay answered

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    membership = models.ForeignKey(Membership, on_delete=models.CASCADE, related_name="renewals")
    period_end = models.DateTimeField()  # the end of the period this attempt extends
    amount_vnd = models.PositiveBigIntegerField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["membership"], condition=models.Q(status="pending"), name="one_pending_renewal"
            )
        ]


class MembershipPause(models.Model):
    """One bounded pause of a membership within a paid cycle (`paid_cycle_id` == `Membership.periods`)."""

    class Status(models.TextChoices):
        ACTIVE = "active"
        RESUMED = "resumed"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="membership_pauses")
    membership = models.ForeignKey(Membership, on_delete=models.CASCADE, related_name="pauses")
    paid_cycle_id = models.PositiveIntegerField()
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(db_index=True)
    duration_days = models.PositiveIntegerField()
    original_period_end = models.DateTimeField()
    revised_period_end = models.DateTimeField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.ACTIVE)
    resumed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["membership", "paid_cycle_id"], name="one_pause_per_paid_cycle"
            )
        ]


class MembershipPauseEvent(models.Model):
    """Idempotent audit record for pause side effects (booking cancellations, offer revocations, resume)."""

    pause = models.ForeignKey(MembershipPause, on_delete=models.CASCADE, related_name="events")
    event_type = models.CharField(max_length=40)
    target_key = models.CharField(max_length=100, default="")
    created_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["pause", "event_type", "target_key"], name="unique_pause_event"
            )
        ]
