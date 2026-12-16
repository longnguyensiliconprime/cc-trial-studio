from django.conf import settings
from django.db import models


class CalendarToken(models.Model):
    """A member's private calendar-feed token (one per member).

    Stored in plain text on purpose: the feed URL is a long-lived subscription link the member must be able to
    look up again (GET /api/me/calendar-token, /me). It grants read-only access to that member's schedule and
    nothing else; rotating it replaces the value, so the old URL stops working at once.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="calendar_token")
    token = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField()
