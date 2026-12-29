"""Class ratings and comment moderation (KAN-1480).

All eligibility, window, validation, aggregation and moderation rules live here and are shared by
the JSON API and the web UI. Never writes to bookings, attendance, credits, waitlist or cancellations.
"""

import re
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Count, Q, Sum

from accounts.models import User
from bookings.models import Booking
from classes.models import ClassRating, StudioClass
from core import clock
from core.errors import ApiError, validation_error
from core.pagination import from_micros, to_micros

OPENS_AFTER_END = timedelta(hours=24)
WINDOW_DURATION = timedelta(days=7)  # 168 elapsed hours, unaffected by DST
PUBLIC_MIN_RATERS = 3
MAX_COMMENT_LENGTH = 500  # Unicode code points, after normalize_comment
ADMIN_PAGE_SIZE = 100


def rating_window(cls: StudioClass) -> tuple[datetime, datetime]:
    opens = cls.ends_at + OPENS_AFTER_END
    closes = opens + WINDOW_DURATION
    return opens, closes


def is_window_open(cls: StudioClass, now: datetime | None = None) -> bool:
    now = clock.now() if now is None else now
    opens, closes = rating_window(cls)
    return opens <= now < closes


def is_eligible(member, cls: StudioClass) -> bool:
    if not member or not getattr(member, "is_authenticated", False) or member.role != User.Role.MEMBER:
        return False
    if cls.status != StudioClass.Status.SCHEDULED:
        return False
    return Booking.objects.filter(
        user_id=member.id,
        studio_class_id=cls.id,
        status=Booking.Status.ATTENDED,
    ).exists()


def round_average(total_stars: int, count: int) -> float | None:
    if count <= 0:
        return None
    return round(total_stars / count, 1)


def normalize_comment(text: str) -> str:
    """LF line breaks (browsers submit CRLF, API clients may send any), then trimmed. me.html mirrors this in JS."""
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def validate_rating_input(data) -> tuple[int, str]:
    if not isinstance(data, dict):
        raise validation_error({"stars": "Phải là số nguyên từ 1 đến 5."})
    errors: dict[str, str] = {}
    raw_stars = data.get("stars")
    if not isinstance(raw_stars, int) or isinstance(raw_stars, bool):
        errors["stars"] = "Phải là số nguyên từ 1 đến 5."
    elif not 1 <= raw_stars <= 5:
        errors["stars"] = "Phải trong khoảng 1–5."

    raw_comment = data.get("comment")
    trimmed_comment = ""
    if raw_comment is None:
        trimmed_comment = ""
    elif not isinstance(raw_comment, str):
        errors["comment"] = "Phải là chuỗi ký tự."
    else:
        trimmed_comment = normalize_comment(raw_comment)
        if len(trimmed_comment) > MAX_COMMENT_LENGTH:
            errors["comment"] = f"Tối đa {MAX_COMMENT_LENGTH} ký tự."

    if errors:
        raise validation_error(errors)
    return raw_stars, trimmed_comment


def submit_rating(member, class_id, data) -> ClassRating:
    """Create or update the authenticated member's rating for one class occurrence."""
    if not member or not getattr(member, "is_authenticated", False) or member.role != User.Role.MEMBER:
        raise ApiError(403, "FORBIDDEN", "Không có quyền truy cập.")

    now = clock.now()
    with transaction.atomic():
        cls = StudioClass.objects.filter(pk=class_id).first()
        if cls is None:
            raise ApiError(404, "NOT_FOUND", "Không tìm thấy lớp học.")
        if cls.status != StudioClass.Status.SCHEDULED:
            raise ApiError(409, "CLASS_CANCELLED", "Lớp học đã bị hủy.")
        if not is_eligible(member, cls):
            raise ApiError(409, "RATING_NOT_ELIGIBLE", "Chỉ học viên đã tham gia lớp học mới có thể đánh giá.")
        if not is_window_open(cls, now):
            raise ApiError(
                409,
                "RATING_WINDOW_CLOSED",
                "Chỉ có thể đánh giá trong vòng 7 ngày kể từ 24 giờ sau khi lớp kết thúc.",
            )
        stars, comment = validate_rating_input(data)
        ClassRating.objects.bulk_create(
            [
                ClassRating(
                    member=member,
                    studio_class=cls,
                    stars=stars,
                    comment=comment,
                    created_at=now,
                    updated_at=now,
                )
            ],
            update_conflicts=True,
            unique_fields=["member", "studio_class"],
            update_fields=["stars", "comment", "updated_at"],
        )
        return ClassRating.objects.get(member=member, studio_class=cls)


def rating_response(rating: ClassRating) -> dict:
    return {"id": rating.id, "stars": rating.stars}


def instructor_class_ratings(instructor, class_id, now: datetime | None = None) -> dict:
    """Return ratingCount, average, and visible comments (without member identity) for an instructor's past class."""
    cls = StudioClass.objects.filter(pk=class_id, instructor_id=instructor.id).first()
    if cls is None:
        raise ApiError(404, "NOT_FOUND", "Không tìm thấy lớp học.")
    now = clock.now() if now is None else now
    if cls.ends_at > now:
        raise ApiError(409, "CLASS_NOT_ENDED", "Lớp học chưa kết thúc.")
    return _aggregate_for_class(cls.id)


def _aggregate_for_class(class_id: int) -> dict:
    rows = list(ClassRating.objects.filter(studio_class_id=class_id).order_by("created_at", "id"))
    count = len(rows)
    total = sum(r.stars for r in rows)
    comments = [
        {"id": r.id, "text": r.comment}
        for r in rows
        if not r.comment_hidden and r.comment
    ]
    return {
        "ratingCount": count,
        "average": round_average(total, count),
        "comments": comments,
    }


def instructor_past_ratings(instructor, now: datetime | None = None) -> list[dict]:
    """Past classes taught by `instructor` with aggregates and visible comments (not limited to attendance pages)."""
    now = clock.now() if now is None else now
    candidates = StudioClass.objects.filter(instructor=instructor, starts_at__lte=now).order_by("-starts_at", "-id")
    past = [c for c in candidates if c.ends_at <= now]
    if not past:
        return []
    class_ids = [c.id for c in past]
    ratings_by_class: dict[int, list[ClassRating]] = {cid: [] for cid in class_ids}
    for r in ClassRating.objects.filter(studio_class_id__in=class_ids).order_by("created_at", "id"):
        ratings_by_class[r.studio_class_id].append(r)
    items = []
    for c in past:
        rows = ratings_by_class[c.id]
        if not rows:
            continue
        count = len(rows)
        total = sum(r.stars for r in rows)
        comments = [{"id": r.id, "text": r.comment} for r in rows if not r.comment_hidden and r.comment]
        items.append({
            "c": c,
            "time": clock.format_vi(c.starts_at),
            "ratingCount": count,
            "average": round_average(total, count),
            "comments": comments,
        })
    return items


def hide_comment(admin_user, rating_id) -> ClassRating:
    """Admin moderation: hide a rating's comment while keeping its stars in aggregates."""
    now = clock.now()
    with transaction.atomic():
        rating = ClassRating.objects.select_for_update().filter(pk=rating_id).first()
        if rating is None:
            raise ApiError(404, "NOT_FOUND", "Không tìm thấy đánh giá.")
        if not rating.comment_hidden:
            rating.comment_hidden = True
            rating.hidden_at = now
            rating.hidden_by = admin_user
            rating.save(update_fields=["comment_hidden", "hidden_at", "hidden_by"])
        return rating


def hide_response(rating: ClassRating) -> dict:
    return {
        "id": rating.id,
        "classId": rating.studio_class_id,
        "stars": rating.stars,
        "commentHidden": rating.comment_hidden,
    }


def public_averages(class_ids: list[int]) -> dict[int, float]:
    """Map studio_class_id -> 1-decimal rounded average for occurrences with >= PUBLIC_MIN_RATERS unique raters."""
    if not class_ids:
        return {}
    agg = (
        ClassRating.objects.filter(studio_class_id__in=class_ids)
        .values("studio_class_id")
        .annotate(cnt=Count("id"), total=Sum("stars"))
    )
    return {
        row["studio_class_id"]: round_average(row["total"], row["cnt"])
        for row in agg
        if row["cnt"] >= PUBLIC_MIN_RATERS
    }


def attach_public_averages(classes_list: list[StudioClass]) -> list[StudioClass]:
    avgs = public_averages([c.id for c in classes_list])
    for c in classes_list:
        c.public_rating_average = avgs.get(c.id)
    return classes_list


def parse_admin_cursor(raw: str | None) -> tuple[datetime, int] | None:
    """The (updated_at, id) an /admin ratings page continues after; None (the first page) when absent or malformed."""
    match = re.fullmatch(r"([0-9]{1,18})-([0-9]{1,18})", raw or "")
    if match is None:
        return None
    try:
        return from_micros(int(match[1])), int(match[2])
    except OverflowError:
        return None


def admin_ratings_page(
    after: tuple[datetime, int] | None = None, limit: int = ADMIN_PAGE_SIZE
) -> tuple[list[ClassRating], str | None]:
    """One page of all ratings, most recently updated first, and the cursor of the next (older) page or None."""
    qs = ClassRating.objects.select_related("studio_class", "studio_class__instructor").order_by("-updated_at", "-id")
    if after is not None:
        updated_at, pk = after
        qs = qs.filter(Q(updated_at__lt=updated_at) | Q(updated_at=updated_at, id__lt=pk))
    rows = list(qs[: limit + 1])
    if len(rows) <= limit:
        return rows, None
    rows = rows[:limit]
    return rows, f"{to_micros(rows[-1].updated_at)}-{rows[-1].id}"
