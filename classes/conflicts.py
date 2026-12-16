"""An instructor never holds two overlapping classes (F3-B).

Overlap means the half-open intervals [startsAt, endsAt) intersect. Only `scheduled` classes count, and a class
never conflicts with itself. The check locks the instructor's user row first, so two concurrent creates or edits
for one instructor are serialized and can't both pass.

Lock order: series row (series edits and the extend job) -> class rows -> instructor rows (in id order) -> members.
"""

from datetime import timedelta

from accounts.models import User
from classes.models import StudioClass
from core import clock
from core.errors import ApiError

MAX_DURATION = timedelta(minutes=240)  # the longest class validation allows; bounds the overlap query
CODE = "INSTRUCTOR_CONFLICT"
_KEYS = ("instructor_id", "starts_at", "duration_minutes")


def summary(cls: StudioClass) -> dict:
    return {"id": cls.id, "title": cls.title, "startsAt": clock.iso(cls.starts_at), "endsAt": clock.iso(cls.ends_at)}


def clashes(instructor_id, starts_at, ends_at, exclude_ids=()) -> list[StudioClass]:
    """The instructor's scheduled classes overlapping [starts_at, ends_at), ordered by start."""
    qs = StudioClass.objects.filter(
        instructor_id=instructor_id, status=StudioClass.Status.SCHEDULED,
        starts_at__lt=ends_at, starts_at__gt=starts_at - MAX_DURATION,
    ).exclude(pk__in=list(exclude_ids))
    return [c for c in qs.order_by("starts_at", "id") if c.ends_at > starts_at]


def conflict_error(found: list[dict]) -> ApiError:
    """409 INSTRUCTOR_CONFLICT listing the clashing classes (summaries), each once, by start."""
    unique = sorted({c["id"]: c for c in found}.values(), key=lambda c: (c["startsAt"], c["id"]))
    return ApiError(409, CODE, "Giảng viên đã có lớp khác trùng giờ.", extra={"classes": unique})


def check_slots(slots, exclude_ids=(), moving=()) -> None:
    """Lock the instructors' rows (id order), then raise one 409 listing every clash of every slot.

    `slots`: (instructor_id, starts_at, ends_at) triples. `exclude_ids`: classes being moved themselves, so their
    current place doesn't count (a class never conflicts with itself). `moving`: (class, instructor_id, starts_at,
    ends_at) for those classes, so they are also checked against each other's new place. Needs a transaction."""
    slots, moving = list(slots), list(moving)
    ids = sorted({s[0] for s in slots} | {m[1] for m in moving})
    list(User.objects.select_for_update().filter(pk__in=ids).order_by("pk").values_list("pk", flat=True))
    found = [summary(c) for iid, start, end in slots for c in clashes(iid, start, end, exclude_ids)]
    for i, (a, a_iid, a_start, a_end) in enumerate(moving):
        for b, b_iid, b_start, b_end in moving[i + 1:]:
            if a_iid == b_iid and a_start < b_end and b_start < a_end:
                found += [summary(a), summary(b)]
    if found:
        raise conflict_error(found)


def check_instructor_free(instructor_id, starts_at, ends_at, exclude_id=None) -> None:
    """Lock the instructor row, then raise 409 INSTRUCTOR_CONFLICT if the slot clashes. Needs a transaction."""
    check_slots([(instructor_id, starts_at, ends_at)], () if exclude_id is None else (exclude_id,))


def check_edits(plans) -> None:
    """For edits of several classes at once, `plans` = [(cls, validated values)]: check the new slot of every class
    whose instructor or time actually changes, all together. Those moving classes are left out of the clash
    query (a class doesn't clash with a sibling's old place) and compared with each other's new place instead.
    Unchanged classes are not checked, so editing the title of an older class never fails on data from before
    this rule; they still count, at their (unchanged) place, against the moving ones."""
    moving = []
    for cls, values in plans:
        if all(values.get(k, getattr(cls, k)) == getattr(cls, k) for k in _KEYS):
            continue
        starts_at = values.get("starts_at", cls.starts_at)
        ends_at = starts_at + timedelta(minutes=values.get("duration_minutes", cls.duration_minutes))
        moving.append((cls, values.get("instructor_id", cls.instructor_id), starts_at, ends_at))
    if moving:
        check_slots([m[1:] for m in moving], exclude_ids={m[0].pk for m in moving}, moving=moving)


def check_edit(cls: StudioClass, values: dict) -> None:
    """One class's edit (see check_edits)."""
    check_edits([(cls, values)])
