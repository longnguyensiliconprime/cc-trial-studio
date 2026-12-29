from datetime import datetime, time, timedelta

from django.db import transaction
from django.db.models import Count, Q

from accounts.models import User
from bookings import class_changes
from bookings.models import HELD, Booking
from classes import conflicts
from classes.models import StudioClass
from core import clock
from core.errors import ApiError, validation_error
from core.validation import Fields

MAX_RANGE_DAYS = 92


def with_spots(qs):
    return qs.select_related("instructor").annotate(
        booked_count=Count("bookings", filter=Q(bookings__status__in=HELD), distinct=True),
        offered_count=Count("waitlist_entries", filter=Q(waitlist_entries__status="offered"), distinct=True),
    )


def spots_left(cls) -> int:
    """Free spots: capacity minus bookings and open waitlist offers (which hold a spot for 30 minutes)."""
    booked = getattr(cls, "booked_count", None)
    if booked is None:
        booked = cls.bookings.filter(status__in=HELD).count()
    offered = getattr(cls, "offered_count", None)
    if offered is None:
        offered = cls.waitlist_entries.filter(status="offered").count()
    return max(cls.capacity - booked - offered, 0)


def get_class(pk) -> StudioClass:
    cls = with_spots(StudioClass.objects.filter(pk=pk)).first()
    if cls is None:
        raise ApiError(404, "NOT_FOUND", "Không tìm thấy lớp học.")
    return cls


def to_dict(cls: StudioClass) -> dict:
    booked = getattr(cls, "booked_count", None)
    if booked is None:
        booked = cls.bookings.filter(status__in=HELD).count()
    data = {
        "id": cls.id,
        "title": cls.title,
        "description": cls.description,
        "instructorId": cls.instructor_id,
        "instructor": {"id": cls.instructor_id, "fullName": cls.instructor.full_name},
        "startsAt": clock.iso(cls.starts_at),
        "endsAt": clock.iso(cls.ends_at),
        "durationMinutes": cls.duration_minutes,
        "capacity": cls.capacity,
        "creditCost": cls.credit_cost,
        "bookedCount": booked,
        "spotsLeft": spots_left(cls),
        "status": cls.status,
        "seriesId": cls.series_id,
    }
    avg = getattr(cls, "public_rating_average", None)
    if avg is not None:
        data["ratingAverage"] = avg
    return data


def collect_fields(f: Fields, partial: bool, keys=None) -> None:
    """Validate the class fields in `keys` (default: all) into `f` without raising; series.py reuses this."""
    specs = [
        ("title", lambda: f.text("title", "title")),
        ("description", lambda: f.text("description", "description", max_len=5000, required=False, blank=True)),
        ("instructorId", lambda: f.integer("instructorId", "instructor_id")),
        ("startsAt", lambda: f.datetime("startsAt", "starts_at")),
        ("durationMinutes", lambda: f.integer("durationMinutes", "duration_minutes", lo=15, hi=240)),
        ("capacity", lambda: f.integer("capacity", "capacity", lo=1, hi=100)),
        ("creditCost", lambda: f.integer("creditCost", "credit_cost", lo=1)),
    ]
    for key, run in specs:
        if (keys is None or key in keys) and (not partial or f.has(key)):
            run()
    iid = f.out.get("instructor_id")
    if iid is not None and not User.objects.filter(pk=iid, role=User.Role.INSTRUCTOR, is_active=True).exists():
        f.error("instructorId", "Không phải giảng viên hợp lệ.")


def validate(data, partial: bool) -> dict:
    f = Fields(data)
    collect_fields(f, partial)
    return f.check()


def create_class(data) -> StudioClass:
    values = validate(data, partial=False)
    with transaction.atomic():
        conflicts.check_instructor_free(values["instructor_id"], values["starts_at"], values["starts_at"]
                                        + timedelta(minutes=values["duration_minutes"]))
        cls = StudioClass.objects.create(**values)
    return get_class(cls.pk)


def _lock(pk) -> StudioClass:
    """Lock the class row, the same lock bookings.services.book takes, so checks below can't race a booking."""
    cls = StudioClass.objects.select_for_update().filter(pk=pk).first()
    if cls is None:
        raise ApiError(404, "NOT_FOUND", "Không tìm thấy lớp học.")
    return cls


def lock_many(pks) -> list[StudioClass]:
    """Lock several class rows in id order (so two multi-class edits can't deadlock); returns them in id order."""
    return list(StudioClass.objects.select_for_update().filter(pk__in=list(pks)).order_by("pk"))


def _active_bookings(cls) -> int:
    return cls.bookings.filter(status__in=HELD).count()


def apply_changes(cls: StudioClass, values: dict, conflicts_checked: bool = False) -> list:
    """The one write path for changing an existing class; returns notices to send after commit.

    Call it inside a transaction with the class row already locked (`_lock`/`lock_many`) and `values` already
    validated (model attribute names). It checks capacity against active bookings, saves, and promotes the
    waitlist into new spots. Both `update_class` (scope=one) and `series.update_future` (scope=future) call it
    for every class they change, so hooks that must run on any class change (e.g. emails to booked members)
    belong here. `conflicts_checked`: the caller already ran conflicts.check_edits for its whole batch.
    """
    booked = _active_bookings(cls)
    if values.get("capacity", cls.capacity) < booked:
        raise validation_error({"capacity": f"Đã có {booked} người đặt."})
    if not conflicts_checked:
        conflicts.check_edit(cls, values)  # F3-B: 409 INSTRUCTOR_CONFLICT; locks the instructor row
    before = class_changes.snapshot(cls)
    old_capacity = cls.capacity
    StudioClass.objects.filter(pk=cls.pk).update(**values)
    for attr, value in values.items():
        setattr(cls, attr, value)
    notices = class_changes.on_change(before, cls.pk, clock.now())  # F3-B; locks members before promotion does
    if values.get("capacity", old_capacity) > old_capacity:  # new spots go to the waitlist first
        from bookings import waitlist

        notices += waitlist.promote_now(cls.pk)  # re-reads the (still locked) row with the new capacity
    return notices


def update_class(pk, data) -> StudioClass:
    """Change one class (PATCH without scope, or scope=one)."""
    values = validate(data, partial=True)
    with transaction.atomic():
        cls = _lock(pk)
        if cls.status == StudioClass.Status.CANCELLED:
            raise ApiError(409, "CLASS_CANCELLED", "Lớp học đã bị hủy.")
        notices = apply_changes(cls, values)
    for send_email in notices:  # after commit
        send_email()
    return get_class(pk)


def _has_history(cls) -> bool:
    """True when deleting the class would destroy ratings or any booking other than one with status `cancelled`."""
    return cls.ratings.exists() or cls.bookings.exclude(status=Booking.Status.CANCELLED).exists()


def delete_class(pk) -> None:
    with transaction.atomic():
        cls = _lock(pk)
        if _active_bookings(cls):
            raise ApiError(409, "CLASS_HAS_BOOKINGS", "Lớp đã có người đặt; hãy hủy lớp thay vì xóa.")
        if _has_history(cls):
            raise ApiError(409, "CLASS_HAS_BOOKINGS", "Lớp đã có lịch sử đặt chỗ hoặc đánh giá nên không thể xóa.")
        cls.delete()


def day_range(day_from, day_to) -> tuple[datetime, datetime]:
    tz = clock.studio_tz()
    return datetime.combine(day_from, time.min, tz), datetime.combine(day_to + timedelta(days=1), time.min, tz)


def between_qs(day_from, day_to, qs=None):
    """Classes (with spots, unordered) starting on the studio-local days day_from..day_to, both inclusive."""
    if day_to < day_from:
        raise validation_error({"to": "Phải sau hoặc bằng 'from'."})
    if (day_to - day_from).days >= MAX_RANGE_DAYS:
        raise validation_error({"to": f"Tối đa {MAX_RANGE_DAYS} ngày."})
    start, end = day_range(day_from, day_to)
    qs = StudioClass.objects.all() if qs is None else qs
    return with_spots(qs.filter(starts_at__gte=start, starts_at__lt=end))


def list_between(day_from, day_to, qs=None) -> list[StudioClass]:
    return list(between_qs(day_from, day_to, qs).order_by("starts_at", "id"))


def instructor_recent(instructor, since) -> list[StudioClass]:
    """The instructor's classes that end after `since` (the roster page also shows recently ended ones)."""
    qs = with_spots(StudioClass.objects.filter(instructor=instructor, starts_at__gt=since - timedelta(minutes=240)))
    return [c for c in qs.order_by("starts_at", "id") if c.ends_at > since]


def instructor_upcoming(instructor) -> list[StudioClass]:
    now = clock.now()
    qs = with_spots(StudioClass.objects.filter(instructor=instructor, starts_at__gt=now - timedelta(minutes=240)))
    return [c for c in qs.order_by("starts_at", "id") if c.ends_at > now]
