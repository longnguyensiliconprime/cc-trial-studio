"""The app's clock. Every business rule and job must use now() instead of timezone.now()."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from core.models import ClockOverride

# Dates the app accepts from users (clock override, class times, listing ranges). The margin to Python's
# date limits (years 1..9999) keeps every "± minutes/days" computation from overflowing.
MIN_DATE = date(1970, 1, 1)
MAX_DATE = date(9000, 12, 31)

WEEKDAYS_VI = ["Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật"]


def now() -> datetime:
    if settings.TEST_HOOKS:
        override = ClockOverride.objects.filter(pk=1).values_list("now", flat=True).first()
        if override is not None:
            return override
    return timezone.now()


def supported(value: date | datetime) -> bool:
    day = value.date() if isinstance(value, datetime) else value
    return MIN_DATE <= day <= MAX_DATE


def set_override(value: datetime | None) -> None:
    ClockOverride.objects.update_or_create(pk=1, defaults={"now": value})


def studio_tz() -> ZoneInfo:
    return ZoneInfo(settings.STUDIO_TIMEZONE)


def local(dt: datetime) -> datetime:
    return dt.astimezone(studio_tz())


def today():
    return local(now()).date()


def iso(dt: datetime | None) -> str | None:
    """ISO-8601 with the studio's UTC offset."""
    return local(dt).isoformat() if dt else None


def format_vi(dt: datetime, *, include_weekday: bool = True) -> str:
    """E.g. 'Thứ Bảy, 14/03/2026 lúc 07:00' in the studio timezone."""
    d = local(dt)
    label = f"{d:%d/%m/%Y} lúc {d:%H:%M}"
    return f"{WEEKDAYS_VI[d.weekday()]}, {label}" if include_weekday else label
