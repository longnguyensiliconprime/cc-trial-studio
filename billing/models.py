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
    pack = models.ForeignKey(CreditPack, on_delete=models.PROTECT, related_name="checkouts")
    # Snapshot of the pack at checkout time: the webhook amount is checked against amount_vnd.
    credits = models.PositiveIntegerField()
    amount_vnd = models.PositiveBigIntegerField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)
    paid_at = models.DateTimeField(null=True, blank=True)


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
