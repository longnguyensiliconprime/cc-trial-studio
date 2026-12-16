from rest_framework.response import Response
from rest_framework.views import APIView

from calendars import services
from core.auth import IsMember


class MyCalendarTokenView(APIView):
    """GET the member's feed URL (created on first use); POST rotates it, so the old URL returns 404."""

    permission_classes = [IsMember]

    def get(self, request):
        return Response(services.to_dict(services.token_for(request.user)))

    def post(self, request):
        return Response(services.to_dict(services.rotate(request.user)))
