"""Recurring classes (F3-A): creating a series, editing "this and future" occurrences, and the extend job.

Every occurrence is created by `create_occurrence`, and every change to an existing class goes through
`services.apply_changes`. The series row lock serializes generation and future edits for one series.
"""

import logging
import re
from datetime import UTC, date, datetime, time, timedelta

from django.db import transaction
from django.db.models import F, Q

from bookings.models import HELD
from classes import conflicts, services
from classes.models import Series, StudioClass
from core import clock
from core.errors import ApiError
from core.validation import Fields, parse_day

log = logging.getLogger(__name__)

HORIZON = timedelta(weeks=8)  # occurrences exist for studio-local dates up to today + 8 weeks
MAX_COUNT = 1000
SCHEDULE_FIELDS = ("starts_at", "duration_minutes", "capacity", "credit_cost")  # blocked by bookings
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


# --- validation ---------------------------------------------------------------------------------------------

def _day(f: Fields, key: str) -> date | None:
    try:
        return parse_day(f.data.get(key), key)
    except ApiError as e:
        f.error(key, e.fields[key])
        return None


def _validate_new(data) -> dict:
    f = Fields(data)
    services.collect_fields(f, partial=False, keys={"title", "description", "instructorId", "durationMinutes",
                                                     "capacity", "creditCost"})
    days = f.data.get("weekdays")
    if (not isinstance(days, list) or not days
            or any(not isinstance(d, int) or isinstance(d, bool) or not 1 <= d <= 7 for d in days)):
        f.error("weekdays", "Cần danh sách thứ trong tuần 1–7 (1 = Thứ Hai).")
    else:
        f.out["weekdays"] = sorted(set(days))
    raw = f.data.get("localTime")
    m = _HHMM.match(raw) if isinstance(raw, str) else None
    if m is None:
        f.error("localTime", "Cần giờ dạng HH:MM.")
    else:
        f.out["local_time"] = time(int(m[1]), int(m[2]))
    start = _day(f, "startDate")
    if start is not None:
        if start < clock.today():
            f.error("startDate", "Không được trước hôm nay.")
        f.out["start_date"] = start
    has_end, has_count = f.data.get("endDate") is not None, f.data.get("count") is not None
    if has_end == has_count:
        msg = "Cần đúng một trong hai: endDate hoặc count."
        f.error("endDate", msg)
        f.error("count", msg)
    elif has_end:
        end = _day(f, "endDate")
        if end is not None and start is not None and end < start:
            f.error("endDate", "Phải sau hoặc bằng startDate.")
        f.out["end_date"] = end
    else:
        f.integer("count", "count", lo=1, hi=MAX_COUNT)
    return f.check()


# --- generation ---------------------------------------------------------------------------------------------

def local_start(day: date, at: time) -> datetime:
    """`day` at wall-clock `at` in the studio timezone, as UTC. zoneinfo handles DST: a time that falls in a
    spring-forward gap lands after the gap, an ambiguous one takes the first (fold=0) instant."""
    return datetime.combine(day, at, tzinfo=clock.studio_tz()).astimezone(UTC)


def create_occurrence(series: Series, slot_date: date) -> StudioClass:
    """The one factory for series occurrences (POST /api/admin/series and the extend job). Raises 409
    INSTRUCTOR_CONFLICT (F3-B, creating nothing) when the instructor already has a class at that time."""
    starts_at = local_start(slot_date, series.local_time)
    conflicts.check_instructor_free(series.instructor_id, starts_at,
                                    starts_at + timedelta(minutes=series.duration_minutes))
    return StudioClass.objects.create(
        series=series, slot_date=slot_date, starts_at=starts_at,
        title=series.title, description=series.description, instructor_id=series.instructor_id,
        duration_minutes=series.duration_minutes, capacity=series.capacity, credit_cost=series.credit_cost,
    )


def _generate(series: Series, today: date) -> tuple[list[StudioClass], list[tuple[date, list[dict]]]]:
    """Create the missing occurrences up to today + 8 weeks. Caller holds the series row lock (or just created
    it). Days already in the past are skipped, never back-filled, and don't count towards `count`.

    Returns (created, skipped): a slot whose instructor is busy then is not created (F3-B) and is returned in
    `skipped` as (slot_date, clashing class summaries). It still counts towards `count` and is never retried,
    like a deleted occurrence."""
    last = today + HORIZON
    if series.end_date is not None:
        last = min(last, series.end_date)
    day = max(series.generated_until + timedelta(days=1), today)
    created, skipped = [], []
    while day <= last and (series.count is None or series.generated_count < series.count):
        if day.isoweekday() in series.weekdays:
            try:
                created.append(create_occurrence(series, day))
            except ApiError as e:
                if e.code != conflicts.CODE:
                    raise
                skipped.append((day, e.extra["classes"]))
            series.generated_count += 1
        series.generated_until = day
        day += timedelta(days=1)
    if day > last:  # also when the loop never ran (e.g. endDate passed while the worker was down)
        series.generated_until = max(series.generated_until, last)
    series.save(update_fields=["generated_until", "generated_count"])
    return created, skipped


def create_series(data) -> tuple[Series, list[StudioClass]]:
    values = _validate_new(data)
    with transaction.atomic():
        series = Series.objects.create(generated_until=values["start_date"] - timedelta(days=1), **values)
        created, skipped = _generate(series, clock.today())
        if skipped:  # F3-B: reject the whole series (the transaction rolls back), listing every clash
            raise conflicts.conflict_error([c for _, found in skipped for c in found])
    return series, created


def _needs_more(today: date):
    horizon = today + HORIZON
    return (Q(generated_until__lt=horizon)
            & (Q(end_date__isnull=True) | Q(end_date__gt=F("generated_until")))
            & (Q(count__isnull=True) | Q(count__gt=F("generated_count"))))


def extend_all(now) -> int:
    """Job: keep every open series generated 8 weeks ahead. Returns the number of occurrences created.

    Each series is extended in its own transaction under its row lock, so the worker and /__test/jobs/run can
    run at the same time without duplicates (the unique (series, slot_date) index is the backstop)."""
    today = clock.local(now).date()
    created = 0
    for pk in list(Series.objects.filter(_needs_more(today)).order_by("pk").values_list("pk", flat=True)):
        try:
            with transaction.atomic():
                series = Series.objects.select_for_update().filter(_needs_more(today), pk=pk).first()
                if series is not None:
                    made, skipped = _generate(series, today)
                    created += len(made)
                    for day, found in skipped:  # F3-B: never create an overlap; skip that occurrence
                        log.warning("series %s: skipped %s, instructor %s already teaches %s", pk, day,
                                    series.instructor_id, [c["id"] for c in found])
        except Exception:  # noqa: BLE001 - one broken series must not stop the others
            log.exception("extending series %s failed", pk)
    return created


# --- scope=future edits ---------------------------------------------------------------------------------------

def _brief(cls: StudioClass) -> dict:
    return {"id": cls.id, "title": cls.title, "startsAt": clock.iso(cls.starts_at), "endsAt": clock.iso(cls.ends_at)}


def update_future(pk, data) -> StudioClass:
    """PATCH /api/admin/classes/{id}?scope=future: change this occurrence and every later one of its series.

    Check order: 404 → 422 → CLASS_CANCELLED → SERIES_EDIT_CONFLICT → INSTRUCTOR_CONFLICT; all or nothing.
    A new `startsAt` must keep the class's studio-local date: its wall-clock time is applied to each class on
    that class's own date.
    """
    target = services.get_class(pk)
    values = services.validate(data, partial=True)
    if target.series_id is None:
        raise ApiError(422, "VALIDATION_ERROR", "Dữ liệu không hợp lệ.", {"scope": "Lớp không thuộc chuỗi nào."})
    new_time = None
    if "starts_at" in values:
        new_local = clock.local(values.pop("starts_at"))
        if new_local.date() != clock.local(target.starts_at).date():
            raise ApiError(422, "VALIDATION_ERROR", "Dữ liệu không hợp lệ.",
                           {"startsAt": "Với scope=future chỉ được đổi giờ, không đổi ngày."})
        new_time = new_local.time().replace(tzinfo=None)

    with transaction.atomic():
        series = Series.objects.select_for_update().get(pk=target.series_id)  # blocks the extend job
        target = services.lock_many([pk])[0]
        if target.status == StudioClass.Status.CANCELLED:
            raise ApiError(409, "CLASS_CANCELLED", "Lớp học đã bị hủy.")
        later = StudioClass.objects.filter(
            series=series, status=StudioClass.Status.SCHEDULED, slot_date__gte=target.slot_date
        ).values_list("pk", flat=True)
        classes = services.lock_many(later)  # all locked before any change, then no new locks but members'

        plans, blocked = [], []
        for cls in classes:
            changes = dict(values)
            if new_time is not None:
                changes["starts_at"] = local_start(clock.local(cls.starts_at).date(), new_time)
            schedule = [k for k in SCHEDULE_FIELDS if k in changes and changes[k] != getattr(cls, k)]
            if schedule and cls.bookings.filter(status__in=HELD).exists():
                blocked.append(cls)
            plans.append((cls, changes))
        if blocked:
            raise ApiError(409, "SERIES_EDIT_CONFLICT",
                           "Một số buổi đã có người đặt nên không thể đổi giờ, sức chứa hay số credit.",
                           extra={"classes": [_brief(c) for c in sorted(blocked, key=lambda c: (c.starts_at, c.pk))]})
        conflicts.check_edits(plans)  # F3-B: 409 INSTRUCTOR_CONFLICT listing every clash, siblings moving too

        notices = []
        for cls, changes in plans:
            notices += services.apply_changes(cls, changes, conflicts_checked=True)
        template = {k: v for k, v in values.items() if k != "starts_at"}
        if new_time is not None:
            template["local_time"] = new_time
        if template:
            Series.objects.filter(pk=series.pk).update(**template)
    for send_email in notices:  # after commit
        send_email()
    return services.get_class(pk)


# --- reading --------------------------------------------------------------------------------------------------

def get_series(pk) -> Series:
    series = Series.objects.filter(pk=pk).first()
    if series is None:
        raise ApiError(404, "NOT_FOUND", "Không tìm thấy chuỗi lớp.")
    return series


def occurrences(series: Series) -> list[StudioClass]:
    return list(services.with_spots(series.occurrences.all()).order_by("starts_at", "id"))


def to_dict(series: Series, classes: list[StudioClass]) -> dict:
    return {
        "id": series.id,
        "title": series.title,
        "description": series.description,
        "instructorId": series.instructor_id,
        "weekdays": series.weekdays,
        "localTime": series.local_time.strftime("%H:%M"),
        "durationMinutes": series.duration_minutes,
        "capacity": series.capacity,
        "creditCost": series.credit_cost,
        "startDate": series.start_date.isoformat(),
        "endDate": series.end_date.isoformat() if series.end_date else None,
        "count": series.count,
        "generatedUntil": series.generated_until.isoformat(),
        "classes": [services.to_dict(c) for c in classes],
    }
