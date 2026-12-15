from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts import services
from accounts.models import User
from core.auth import IsAdmin


def _body(request) -> dict:
    return request.data if isinstance(request.data, dict) else {}


class RegisterView(APIView):
    authentication_classes = []

    def post(self, request):
        d = _body(request)
        user = services.register_member(d.get("email"), d.get("password"), d.get("fullName"))
        return Response(user.to_dict(), status=201)


class LoginView(APIView):
    authentication_classes = []

    def post(self, request):
        d = _body(request)
        token, user = services.login_token(d.get("email"), d.get("password"))
        return Response({"token": token, "user": user.to_dict()})


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        request.auth.delete()
        return Response(status=204)


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(request.user.to_dict())


class PasswordResetView(APIView):
    authentication_classes = []

    def post(self, request):
        services.request_password_reset(_body(request).get("email"))
        return Response({"status": "accepted"}, status=202)


class PasswordResetConfirmView(APIView):
    authentication_classes = []

    def post(self, request):
        d = _body(request)
        services.confirm_password_reset(d.get("token"), d.get("newPassword"))
        return Response({"status": "ok"})


class AdminInstructorsView(APIView):
    permission_classes = [IsAdmin]

    def get(self, request):
        rows = User.objects.filter(role=User.Role.INSTRUCTOR).order_by("full_name", "id")
        return Response([u.to_dict() for u in rows])

    def post(self, request):
        d = _body(request)
        user = services.invite_instructor(d.get("email"), d.get("fullName"))
        return Response(user.to_dict(), status=201)
