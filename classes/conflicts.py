"""An instructor never holds two overlapping classes (F3-B).

Overlap means the half-open intervals [startsAt, endsAt) intersect. Only `scheduled` classes count, and a class
never conflicts with itself. The check locks the instructor's user row first, so two concurrent creates or edits
for one instructor are serialized and can't both pass. Lock order: class row (if any) -> instructor row -> members.
"""

from datetime import timedelta

from accounts.models import User
from classes.models import StudioClass
from core import clock
from core.errors import ApiError

MAX_DURATION = timedelta(minutes=240)  # the longest class _validate allows; bounds the overlap query


def summary(cls: StudioClass) -> dict:
    return {"id": cls.id, "title": cls.title, "startsAt": clock.iso(cls.starts_at), "endsAt": clock.iso(cls.ends_at)}


def clashes(instructor_id, starts_at, ends_at, exclude_id=None) -> list[StudioClass]:
    """The instructor's scheduled classes overlapping [starts_at, ends_at), ordered by start."""
    qs = StudioClass.objects.filter(
        instructor_id=instructor_id, status=StudioClass.Status.SCHEDULED,
        starts_at__lt=ends_at, starts_at__gt=starts_at - MAX_DURATION,
    )
    if exclude_id is not None:
        qs = qs.exclude(pk=exclude_id)
    return [c for c in qs.order_by("starts_at", "id") if c.ends_at > starts_at]


def check_instructor_free(instructor_id, starts_at, ends_at, exclude_id=None) -> None:
    """Lock the instructor row, then raise 409 INSTRUCTOR_CONFLICT if the slot clashes. Needs a transaction."""
    list(User.objects.select_for_update().filter(pk=instructor_id).values_list("pk", flat=True))
    found = clashes(instructor_id, starts_at, ends_at, exclude_id)
    if found:
        raise ApiError(
            409, "INSTRUCTOR_CONFLICT", "Giảng viên đã có lớp khác trùng giờ.",
            extra={"classes": [summary(c) for c in found]},
        )


def check_edit(cls: StudioClass, values: dict) -> None:
    """For an edit of `cls` (validated `values`): check only when the instructor or the time actually changes, so
    editing the title of an older class never fails on data from before this rule."""
    keys = ("instructor_id", "starts_at", "duration_minutes")
    if all(values.get(k, getattr(cls, k)) == getattr(cls, k) for k in keys):
        return
    starts_at = values.get("starts_at", cls.starts_at)
    ends_at = starts_at + timedelta(minutes=values.get("duration_minutes", cls.duration_minutes))
    check_instructor_free(values.get("instructor_id", cls.instructor_id), starts_at, ends_at, exclude_id=cls.pk)
