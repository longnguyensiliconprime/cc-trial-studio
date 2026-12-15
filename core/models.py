from django.db import models


class ClockOverride(models.Model):
    """Single row (pk=1) holding the test-hook time override, shared by web and worker."""

    now = models.DateTimeField(null=True, blank=True)
