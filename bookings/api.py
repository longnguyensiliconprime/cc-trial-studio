from rest_framework.response import Response
from rest_framework.views import APIView

from bookings import services, suspensions, waitlist
from core.auth import IsAdmin, IsMember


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


class JoinWaitlistView(APIView):
    permission_classes = [IsMember]

    def post(self, request, pk):
        entry = waitlist.join(request.user, pk)
        return Response({"entryId": entry.id, "position": waitlist.position(entry)}, status=201)


class WaitlistEntryView(APIView):
    permission_classes = [IsMember]

    def delete(self, request, pk):
        return Response(waitlist.to_dict(waitlist.leave(request.user, pk)))


class AcceptOfferView(APIView):
    permission_classes = [IsMember]

    def post(self, request, pk):
        return Response(services.to_dict(waitlist.accept(request.user, pk)), status=201)


class MyWaitlistView(APIView):
    permission_classes = [IsMember]

    def get(self, request):
        return Response([waitlist.to_dict(e) for e in waitlist.entries_for(request.user)])


class MemberSuspensionView(APIView):
    """GET the member's current booking suspension; DELETE lifts it."""

    permission_classes = [IsAdmin]

    def get(self, request, pk):
        return Response(suspensions.current(pk))

    def delete(self, request, pk):
        return Response(suspensions.lift(pk, request.user))
