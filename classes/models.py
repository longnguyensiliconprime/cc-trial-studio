from datetime import timedelta

from django.conf import settings
from django.db import models


class Series(models.Model):
    """A weekly pattern of classes (F3-A). Its fields are the template for occurrences not generated yet."""

    title = models.CharField(max_length=200)
    description = models.TextField(blank=True, default="")
    instructor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="series")
    weekdays = models.JSONField()  # sorted ISO weekdays, 1 = Monday
    local_time = models.TimeField()  # wall-clock time in STUDIO_TIMEZONE
    duration_minutes = models.PositiveSmallIntegerField()
    capacity = models.PositiveSmallIntegerField()
    credit_cost = models.PositiveIntegerField()
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)  # inclusive; exactly one of end_date/count is set
    count = models.PositiveIntegerField(null=True, blank=True)
    generated_until = models.DateField()  # last studio-local date already considered for occurrences
    generated_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(end_date__isnull=True) ^ models.Q(count__isnull=True), name="series_end_xor_count"
            ),
        ]


class StudioClass(models.Model):
    class Status(models.TextChoices):
        SCHEDULED = "scheduled"
        CANCELLED = "cancelled"

    title = models.CharField(max_length=200)
    description = models.TextField(blank=True, default="")
    instructor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="taught_classes")
    starts_at = models.DateTimeField(db_index=True)
    duration_minutes = models.PositiveSmallIntegerField()
    capacity = models.PositiveSmallIntegerField()
    credit_cost = models.PositiveIntegerField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SCHEDULED)
    created_at = models.DateTimeField(auto_now_add=True)
    series = models.ForeignKey(Series, null=True, blank=True, on_delete=models.PROTECT, related_name="occurrences")
    # The series slot (studio-local date) this occurrence was generated for. It stays the same when the class
    # is moved, so the extend job never recreates it; unique per series so concurrent jobs can't duplicate it.
    slot_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["starts_at", "id"]
        constraints = [
            models.UniqueConstraint(fields=["series", "slot_date"], name="class_unique_series_slot"),
        ]

    @property
    def ends_at(self):
        return self.starts_at + timedelta(minutes=self.duration_minutes)


class ClassRating(models.Model):
    """A member's rating (1..5 stars + optional comment) for a single class occurrence."""

    member = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="class_ratings")
    studio_class = models.ForeignKey(StudioClass, on_delete=models.CASCADE, related_name="ratings")
    stars = models.PositiveSmallIntegerField()
    comment = models.TextField(blank=True, default="")
    comment_hidden = models.BooleanField(default=False)
    hidden_at = models.DateTimeField(null=True, blank=True)
    hidden_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["member", "studio_class"], name="one_rating_per_member_class"),
            models.CheckConstraint(condition=models.Q(stars__gte=1, stars__lte=5), name="rating_stars_1_to_5"),
        ]
        indexes = [
            models.Index(fields=["studio_class", "id"], name="class_rating_class_id"),
        ]
