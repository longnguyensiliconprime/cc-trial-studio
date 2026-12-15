from rest_framework.response import Response
from rest_framework.views import APIView

from bookings import services
from core.auth import IsMember


class BookClassView(APIView):
    permission_classes = [IsMember]

    def post(self, request, pk):
        return Response(services.to_dict(services.book(request.user, pk)), status=201)


class BookingView(APIView):
    permission_classes = [IsMember]

    def delete(self, request, pk):
        return Response(services.to_dict(services.cancel_booking(request.user, pk)))


class MyBookingsView(APIView):
    permission_classes = [IsMember]

    def get(self, request):
        return Response([services.to_dict(b) for b in services.bookings_for(request.user)])
