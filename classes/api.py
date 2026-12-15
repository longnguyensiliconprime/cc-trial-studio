from datetime import timedelta

from rest_framework.response import Response
from rest_framework.views import APIView

from bookings import services as booking_services
from bookings import waitlist
from bookings.models import Booking
from classes import services
from classes.models import StudioClass
from core import clock
from core.auth import IsAdmin, IsInstructor
from core.errors import ApiError
from core.validation import parse_day


def _range(request):
    q = request.query_params
    day_from = parse_day(q["from"], "from") if "from" in q else clock.today()
    day_to = parse_day(q["to"], "to") if "to" in q else day_from + timedelta(days=6)
    return day_from, day_to


class PublicClassesView(APIView):
    authentication_classes = []

    def get(self, request):
        return Response([services.to_dict(c) for c in services.list_between(*_range(request))])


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
        return Response(services.to_dict(services.update_class(pk, request.data)))

    def delete(self, request, pk):
        services.delete_class(pk)
        return Response(status=204)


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


def roster(cls) -> list[dict]:
    rows = Booking.objects.filter(studio_class=cls, status=Booking.Status.BOOKED).select_related("user")
    return [
        {"bookingId": b.id, "memberId": b.user_id, "fullName": b.user.full_name, "email": b.user.email,
         "bookedAt": clock.iso(b.created_at)}
        for b in rows.order_by("created_at", "id")
    ]


class InstructorRosterView(APIView):
    permission_classes = [IsInstructor]

    def get(self, request, pk):
        cls = services.with_spots(StudioClass.objects.filter(pk=pk, instructor=request.user)).first()
        if cls is None:
            raise ApiError(404, "NOT_FOUND", "Không tìm thấy lớp học.")
        return Response({"class": services.to_dict(cls), "roster": roster(cls), "waitlist": waitlist.line_for(cls)})
