"""The public feed (the token is the credential) and the /me rotate button."""

from django.contrib import messages
from django.http import HttpResponse, HttpResponseNotFound
from django.shortcuts import redirect
from django.views.decorators.http import require_POST, require_safe

from calendars import services
from web.member import role_required


@require_safe
def feed(request, token):
    user = services.user_for_token(token)
    if user is None:
        return HttpResponseNotFound("Không tìm thấy.", content_type="text/plain; charset=utf-8")
    resp = HttpResponse(services.feed(user).encode(), content_type=services.CONTENT_TYPE)
    resp["Content-Disposition"] = 'inline; filename="studio.ics"'
    resp["Cache-Control"] = "private, no-cache"
    return resp


@require_POST
@role_required("member", back="/me")
def rotate_action(request):
    services.rotate(request.user)
    messages.success(request, "Đã tạo liên kết lịch mới. Liên kết cũ không còn dùng được.")
    return redirect("/me")
