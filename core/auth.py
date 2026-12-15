from rest_framework import authentication, exceptions, permissions


class BearerAuthentication(authentication.BaseAuthentication):
    """`Authorization: Bearer <token>`; tokens are opaque and stored hashed (accounts.AuthToken)."""

    def authenticate(self, request):
        header = request.META.get("HTTP_AUTHORIZATION", "")
        if not header:
            return None
        scheme, _, key = header.partition(" ")
        if scheme.lower() != "bearer" or not key.strip():
            raise exceptions.AuthenticationFailed()
        from accounts.models import AuthToken

        token = AuthToken.lookup(key.strip())
        if token is None or not token.user.is_active:
            raise exceptions.AuthenticationFailed()
        return token.user, token

    def authenticate_header(self, request):
        return "Bearer"


class _RolePermission(permissions.BasePermission):
    role = ""

    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and user.role == self.role)


class IsAdmin(_RolePermission):
    role = "admin"


class IsInstructor(_RolePermission):
    role = "instructor"


class IsMember(_RolePermission):
    role = "member"


class IsInstructorOrAdmin(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and user.role in ("instructor", "admin"))
