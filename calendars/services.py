"""Calendar feed rules: one private token per member, the feed of their held bookings, the email attachment."""

import secrets

from django.conf import settings
from django.db import IntegrityError, transaction

from bookings.models import HELD, Booking
from calendars import ics
from calendars.models import CalendarToken
from classes.models import StudioClass
from core import clock

FEED_NAME = "Studio – lịch tập của tôi"
CONTENT_TYPE = "text/calendar; charset=utf-8"


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def feed_url(token: str) -> str:
    return f"{settings.APP_BASE_URL}/cal/{token}.ics"


def to_dict(t: CalendarToken) -> dict:
    return {"url": feed_url(t.token), "token": t.token, "createdAt": clock.iso(t.created_at)}


def _existing(user) -> CalendarToken | None:
    return CalendarToken.objects.filter(user=user).first()


def token_for(user) -> CalendarToken:
    """The member's current token, created on first use."""
    t = _existing(user)
    if t is not None:
        return t
    try:
        with transaction.atomic():
            return CalendarToken.objects.create(user=user, token=_new_token(), created_at=clock.now())
    except IntegrityError:  # a concurrent first request created it
        return CalendarToken.objects.get(user=user)


def rotate(user) -> CalendarToken:
    """Replace the member's token; the old feed URL stops working immediately."""
    # Make sure the row exists first: SELECT ... FOR UPDATE on no rows locks nothing, so creating it here would
    # race a concurrent first token_for(); token_for() already handles that race.
    token_for(user)
    with transaction.atomic():
        t = CalendarToken.objects.select_for_update().get(user=user)
        t.token, t.created_at = _new_token(), clock.now()
        t.save(update_fields=["token", "created_at"])
        return t


def user_for_token(token: str):
    """The active member the token belongs to, or None (unknown, rotated, or the account is disabled)."""
    t = CalendarToken.objects.select_related("user").filter(token=token).first()
    if t is None or not t.user.is_active or t.user.role != "member":
        return None
    return t.user


def feed_bookings(user):
    """Active bookings on scheduled classes, times read live from the class row."""
    return (
        Booking.objects.filter(user=user, status__in=HELD, studio_class__status=StudioClass.Status.SCHEDULED)
        .select_related("studio_class__instructor")
        .order_by("studio_class__starts_at", "id")
    )


def feed(user) -> str:
    return ics.calendar(feed_bookings(user), clock.now(), name=FEED_NAME)


def booking_attachment(booking) -> tuple[str, bytes, str]:
    """(filename, content, mimetype) for the confirmation email: the one booked class, same UID as the feed."""
    body = ics.calendar([booking], clock.now(), method="PUBLISH")
    return f"booking-{booking.id}.ics", body.encode(), "text/calendar; charset=utf-8; method=PUBLISH"
