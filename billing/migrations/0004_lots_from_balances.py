"""R2 upgrade: every member's current balance becomes one credit lot expiring 60 days after the upgrade, at the
end of that studio-local day. Balances and the existing ledger are left untouched (no ledger row is written)."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import migrations
from django.utils import timezone

UPGRADE_LOT_DAYS = 60


def lots_from_balances(apps, schema_editor):
    User = apps.get_model("accounts", "User")
    CreditLot = apps.get_model("billing", "CreditLot")
    now = timezone.now()
    if settings.TEST_HOOKS:
        ClockOverride = apps.get_model("core", "ClockOverride")
        override = ClockOverride.objects.filter(pk=1).values_list("now", flat=True).first()
        if override is not None:
            now = override
    tz = ZoneInfo(settings.STUDIO_TIMEZONE)
    last_day = now.astimezone(tz).date() + timedelta(days=UPGRADE_LOT_DAYS)
    expires_at = datetime.combine(last_day + timedelta(days=1), time.min, tz)
    CreditLot.objects.bulk_create(
        CreditLot(user_id=pk, source="upgrade", created_at=now, expires_at=expires_at, granted=balance,
                  remaining=balance)
        for pk, balance in User.objects.filter(role="member").order_by("pk").values_list("pk", "credit_balance")
    )


def balances_from_lots(apps, schema_editor):
    """Going back: lots are dropped with their table; balances never changed, so there is nothing to undo."""


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0003_user_credit_balance"),
        ("billing", "0003_credit_lots"),
        ("core", "0001_initial"),
    ]

    operations = [migrations.RunPython(lots_from_balances, balances_from_lots)]
