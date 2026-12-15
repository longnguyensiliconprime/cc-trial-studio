"""Uniform error shape: {"error": {"code", "message"[, "fields"]}}."""

import logging

from django.http import Http404, JsonResponse
from rest_framework import exceptions
from rest_framework.response import Response

log = logging.getLogger(__name__)


class ApiError(exceptions.APIException):
    """A business error with an explicit HTTP status and UPPER_SNAKE_CASE code."""

    def __init__(self, status: int, code: str, message: str, fields: dict | None = None, extra: dict | None = None):
        super().__init__(message)
        self.status_code = status
        self.code = code
        self.message = message
        self.fields = fields
        self.extra = extra  # more keys for the error object, e.g. {"suspendedUntil": ...}


def validation_error(fields: dict) -> ApiError:
    return ApiError(422, "VALIDATION_ERROR", "Dữ liệu không hợp lệ.", fields)


def error_body(code: str, message: str, fields: dict | None = None) -> dict:
    body = {"error": {"code": code, "message": message}}
    if fields is not None:
        body["error"]["fields"] = fields
    return body


def _first_message(value) -> str:
    while isinstance(value, list | dict):
        if not value:
            return "invalid"
        value = value[0] if isinstance(value, list) else next(iter(value.values()))
    return str(value)


_SIMPLE = {
    exceptions.NotAuthenticated: (401, "UNAUTHENTICATED", "Cần đăng nhập."),
    exceptions.AuthenticationFailed: (401, "UNAUTHENTICATED", "Token không hợp lệ."),
    exceptions.PermissionDenied: (403, "FORBIDDEN", "Không có quyền truy cập."),
    exceptions.NotFound: (404, "NOT_FOUND", "Không tìm thấy."),
    exceptions.MethodNotAllowed: (405, "METHOD_NOT_ALLOWED", "Phương thức không được hỗ trợ."),
    exceptions.ParseError: (400, "BAD_REQUEST", "JSON không hợp lệ."),
    exceptions.UnsupportedMediaType: (415, "UNSUPPORTED_MEDIA_TYPE", "Chỉ hỗ trợ application/json."),
}


def api_exception_handler(exc, context):
    headers = {}
    if isinstance(exc, exceptions.APIException) and getattr(exc, "auth_header", None):
        headers["WWW-Authenticate"] = exc.auth_header
    if isinstance(exc, ApiError):
        body = error_body(exc.code, exc.message, exc.fields)
        body["error"].update(exc.extra or {})
        return Response(body, status=exc.status_code)
    if isinstance(exc, exceptions.ValidationError):
        detail = exc.detail if isinstance(exc.detail, dict) else {"non_field_errors": exc.detail}
        fields = {k: _first_message(v) for k, v in detail.items()}
        return Response(error_body("VALIDATION_ERROR", "Dữ liệu không hợp lệ.", fields), status=422)
    if isinstance(exc, Http404):
        exc = exceptions.NotFound()
    for cls, (status, code, message) in _SIMPLE.items():
        if isinstance(exc, cls):
            return Response(error_body(code, message), status=status, headers=headers)
    if isinstance(exc, exceptions.APIException):
        code = str(getattr(exc, "default_code", "error")).upper()
        return Response(error_body(code, _first_message(exc.detail)), status=exc.status_code)
    log.exception("Unhandled API error", exc_info=exc)
    return Response(error_body("INTERNAL_ERROR", "Lỗi máy chủ."), status=500)


def json_error(status: int, code: str, message: str) -> JsonResponse:
    return JsonResponse(error_body(code, message), status=status)
