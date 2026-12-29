from datetime import timedelta

from rest_framework.response import Response
from rest_framework.views import APIView

from bookings import attendance, waitlist
from bookings import services as booking_services
from bookings.attendance import roster
from classes import ratings, series, services
from classes.models import StudioClass
from core import clock
from core.auth import IsAdmin, IsInstructor, IsInstructorOrAdmin, IsMember
from core.errors import ApiError, validation_error
from core.pagination import paginate
from core.validation import parse_day


def _range(request):
    q = request.query_params
    day_from = parse_day(q["from"], "from") if "from" in q else clock.today()
    day_to = parse_day(q["to"], "to") if "to" in q else day_from + timedelta(days=6)
    return day_from, day_to


class PublicClassesView(APIView):
    authentication_classes = []

    def get(self, request):
        day_from, day_to = _range(request)
        params = request.query_params
        if "limit" not in params and "cursor" not in params:
            rows = ratings.attach_public_averages(services.list_between(day_from, day_to))
            return Response([services.to_dict(c) for c in rows])
        rows, next_cursor = paginate(
            params, services.between_qs(day_from, day_to), ("starts_at", "id"),
            scope=f"public-classes:{day_from}:{day_to}", datetime_keys=("starts_at",),
        )
        ratings.attach_public_averages(rows)
        return Response({"items": [services.to_dict(c) for c in rows], "nextCursor": next_cursor})


class AdminClassesView(APIView):
    permission_classes = [IsAdmin]

    def get(self, request):
        if "from" in request.query_params or "to" in request.query_params:
            rows = services.list_between(*_range(request))
        else:
            rows = services.with_spots(StudioClass.objects.all()).order_by("starts_at", "id")
        return Response([services.to_dict(c) for c in rows])

    def post(self, request):
        return Response(services.to_dict(services.create_class(request.data)), status=201)


class AdminClassView(APIView):
    permission_classes = [IsAdmin]

    def get(self, request, pk):
        return Response(services.to_dict(services.get_class(pk)))

    def patch(self, request, pk):
        scope = request.query_params.get("scope", "one")
        if scope == "future":
            return Response(services.to_dict(series.update_future(pk, request.data)))
        if scope != "one":
            services.get_class(pk)  # 404 before 422
            raise validation_error({"scope": "Phải là 'one' hoặc 'future'."})
        return Response(services.to_dict(services.update_class(pk, request.data)))

    def delete(self, request, pk):
        services.delete_class(pk)
        return Response(status=204)


class AdminSeriesListView(APIView):
    permission_classes = [IsAdmin]

    def post(self, request):
        created, _ = series.create_series(request.data)
        return Response(series.to_dict(created, series.occurrences(created)), status=201)


class AdminSeriesView(APIView):
    permission_classes = [IsAdmin]

    def get(self, request, pk):
        found = series.get_series(pk)
        return Response(series.to_dict(found, series.occurrences(found)))


class AdminClassCancelView(APIView):
    permission_classes = [IsAdmin]

    def post(self, request, pk):
        return Response(services.to_dict(booking_services.cancel_class(pk)))


class AdminClassWaitlistView(APIView):
    permission_classes = [IsAdmin]

    def get(self, request, pk):
        return Response(waitlist.line_for(services.get_class(pk)))


class InstructorClassesView(APIView):
    permission_classes = [IsInstructor]

    def get(self, request):
        return Response([services.to_dict(c) for c in services.instructor_upcoming(request.user)])


class InstructorRosterView(APIView):
    permission_classes = [IsInstructor]

    def get(self, request, pk):
        cls = services.with_spots(StudioClass.objects.filter(pk=pk, instructor=request.user)).first()
        if cls is None:
            raise ApiError(404, "NOT_FOUND", "Không tìm thấy lớp học.")
        return Response({"class": services.to_dict(cls), "roster": roster(cls), "waitlist": waitlist.line_for(cls)})


class AttendanceView(APIView):
    """PUT {bookingId, status: attended|no_show}: the class's instructor or the admin marks one booking."""

    permission_classes = [IsInstructorOrAdmin]

    def put(self, request, pk):
        d = request.data if isinstance(request.data, dict) else {}
        booking = attendance.mark(request.user, pk, d.get("bookingId"), d.get("status"))
        return Response(attendance.roster_row(booking))


class ClassRatingView(APIView):
    permission_classes = [IsMember]

    def put(self, request, pk):
        rating = ratings.submit_rating(request.user, pk, request.data)
        return Response(ratings.rating_response(rating))


class InstructorClassRatingsView(APIView):
    permission_classes = [IsInstructor]

    def get(self, request, pk):
        return Response(ratings.instructor_class_ratings(request.user, pk))


class AdminHideRatingView(APIView):
    permission_classes = [IsAdmin]

    def post(self, request, pk):
        rating = ratings.hide_comment(request.user, pk)
        return Response(ratings.hide_response(rating))
