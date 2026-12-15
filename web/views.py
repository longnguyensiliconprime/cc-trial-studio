from django.contrib import messages
from django.contrib.auth import login, logout
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from accounts import services
from core.errors import ApiError

HOME_BY_ROLE = {"admin": "/admin", "instructor": "/instructor", "member": "/classes"}


def _form(request, heading, submit, fields, error=None, **extra):
    for f in fields:
        f.setdefault("value", request.POST.get(f["name"], "") if f["type"] != "password" else "")
    ctx = {"heading": heading, "submit": submit, "fields": fields, "error": error, **extra}
    return render(request, "web/form_page.html", ctx, status=400 if error else 200)


def _error_text(e: ApiError) -> str:
    return " ".join(e.fields.values()) if e.fields else e.message


def home(request):
    return render(request, "web/home.html")


EMAIL = {"name": "email", "label": "Email", "type": "email", "testid": "email", "autocomplete": "email"}
PASSWORD = {"name": "password", "label": "Mật khẩu", "type": "password", "testid": "password"}
FULLNAME = {"name": "fullName", "label": "Họ và tên", "type": "text", "testid": "fullname"}


def register_page(request):
    fields = [dict(FULLNAME), dict(EMAIL), dict(PASSWORD, autocomplete="new-password")]
    links = [("/login", "Đã có tài khoản? Đăng nhập")]
    if request.method == "POST":
        p = request.POST
        try:
            user = services.register_member(p.get("email"), p.get("password"), p.get("fullName"))
        except ApiError as e:
            return _form(request, "Đăng ký", "Đăng ký", fields, _error_text(e), links=links)
        login(request, user)
        messages.success(request, "Đăng ký thành công. Chào mừng bạn!")
        return redirect(HOME_BY_ROLE[user.role])
    return _form(request, "Đăng ký", "Đăng ký", fields, links=links)


def login_page(request):
    fields = [dict(EMAIL), dict(PASSWORD, autocomplete="current-password")]
    links = [("/register", "Chưa có tài khoản? Đăng ký"), ("/forgot-password", "Quên mật khẩu?")]
    if request.method == "POST":
        try:
            user = services.authenticate(request.POST.get("email"), request.POST.get("password"))
        except ApiError as e:
            return _form(request, "Đăng nhập", "Đăng nhập", fields, e.message, links=links)
        login(request, user)
        messages.success(request, f"Xin chào {user.full_name}!")
        nxt = request.GET.get("next", "")
        return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else HOME_BY_ROLE[user.role])
    return _form(request, "Đăng nhập", "Đăng nhập", fields, links=links)


@require_POST
def logout_page(request):
    logout(request)
    return redirect("/login")


def forgot_password_page(request):
    if request.method == "POST":
        services.request_password_reset(request.POST.get("email"))
        messages.success(request, "Nếu email tồn tại, chúng tôi đã gửi liên kết đặt lại mật khẩu.")
        return redirect("/login")
    return _form(request, "Quên mật khẩu", "Gửi liên kết", [dict(EMAIL)])


def reset_password_page(request):
    token = request.POST.get("token") or request.GET.get("token", "")
    fields = [dict(PASSWORD, label="Mật khẩu mới", autocomplete="new-password")]
    if request.method == "POST":
        try:
            services.confirm_password_reset(token, request.POST.get("password"))
        except ApiError as e:
            return _form(request, "Đặt mật khẩu", "Lưu mật khẩu", fields, _error_text(e), token=token)
        messages.success(request, "Đã đặt mật khẩu. Vui lòng đăng nhập.")
        return redirect("/login")
    return _form(request, "Đặt mật khẩu", "Lưu mật khẩu", fields, token=token,
                 info="Mật khẩu cần ít nhất 10 ký tự.")
