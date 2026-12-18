import uuid

from django.conf import settings
from django.db import models


class CreditPack(models.Model):
    name = models.CharField(max_length=200)
    credits = models.PositiveIntegerField()
    price_vnd = models.PositiveBigIntegerField()
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Checkout(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending"
        PAID = "paid"
        FAILED = "failed"
        EXPIRED = "expired"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="checkouts")
    # Exactly one of pack (credits) and plan (a membership, F4) is set.
    pack = models.ForeignKey(CreditPack, on_delete=models.PROTECT, related_name="checkouts", null=True, blank=True)
    plan = models.ForeignKey("memberships.Plan", on_delete=models.PROTECT, related_name="checkouts", null=True,
                             blank=True)
    # Snapshot of the pack or plan at checkout time: the webhook amount is checked against amount_vnd.
    credits = models.PositiveIntegerField()  # 0 for a plan
    amount_vnd = models.PositiveBigIntegerField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(pack__isnull=False, plan__isnull=True)
                | models.Q(pack__isnull=True, plan__isnull=False),
                name="checkout_pack_xor_plan",
            )
        ]

    @property
    def item_name(self) -> str:
        return self.pack.name if self.pack_id else self.plan.name


class PaymentEvent(models.Model):
    """Every accepted (correctly signed) webhook delivery; event_id makes processing idempotent."""

    event_id = models.CharField(max_length=200, unique=True)
    type = models.CharField(max_length=50)
    checkout_ref = models.CharField(max_length=100)
    amount_vnd = models.BigIntegerField()
    outcome = models.CharField(max_length=100, blank=True)
    received_at = models.DateTimeField()


class CreditLedger(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ledger")
    at = models.DateTimeField()
    delta = models.IntegerField()
    reason = models.CharField(max_length=50)
    ref = models.CharField(max_length=100)

    class Meta:
        ordering = ["-at", "-id"]


class CreditLot(models.Model):
    """Credits from one grant (R2): a purchase, a refund whose lot had expired, or the balance carried over by the
    upgrade. Spending takes from the lot that expires first. A lot counts until `expires_at` (exclusive: midnight
    at the end of its last studio-local day). The sum of `remaining` is cached in `User.credit_balance`;
    expired credits are written off before reading or changing the balance under the user row lock (billing.lots)."""

    class Source(models.TextChoices):
        PURCHASE = "purchase"
        REFUND = "refund"
        UPGRADE = "upgrade"  # the balance a member had when credit lots were introduced
        OTHER = "other"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="credit_lots")
    source = models.CharField(max_length=20, choices=Source.choices)
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)
    granted = models.PositiveIntegerField()
    remaining = models.PositiveIntegerField()
    # When the "Credit sắp hết hạn" email went out (once per lot).
    warned_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["expires_at", "id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(remaining__lte=models.F("granted")),
                                   name="credit_lot_remaining_lte_granted"),
        ]


class CreditLotMove(models.Model):
    """How one ledger row changed one lot: which lots a booking was paid from, so a refund can go back to them."""

    entry = models.ForeignKey(CreditLedger, on_delete=models.CASCADE, related_name="lot_moves")
    lot = models.ForeignKey(CreditLot, on_delete=models.CASCADE, related_name="moves")
    delta = models.IntegerField()
