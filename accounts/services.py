"""Account use cases, shared by the JSON API and the web UI."""

import secrets
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction

from accounts.models import AuthToken, SetPasswordToken, User, hash_token
from core import clock, emails
from core.errors import ApiError, validation_error

MIN_PASSWORD = 10
EMAIL_MAX = User._meta.get_field("email").max_length  # 254
RESET_TTL = timedelta(minutes=60)
INVITE_TTL = timedelta(hours=72)


def _check_email(email) -> str:
    if not isinstance(email, str) or not email.strip():
        raise validation_error({"email": "Email là bắt buộc."})
    email = email.strip().lower()
    if len(email) > EMAIL_MAX:  # validate_email allows 320; the column (and RFC 5321 paths) allow 254
        raise validation_error({"email": f"Email tối đa {EMAIL_MAX} ký tự."})
    try:
        validate_email(email)
    except DjangoValidationError:
        raise validation_error({"email": "Email không hợp lệ."}) from None
    return email


def _check_password(password, field="password"):
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        raise validation_error({field: f"Mật khẩu cần ít nhất {MIN_PASSWORD} ký tự."})


def _check_name(full_name) -> str:
    if not isinstance(full_name, str) or not full_name.strip():
        raise validation_error({"fullName": "Họ tên là bắt buộc."})
    if len(full_name.strip()) > 200:
        raise validation_error({"fullName": "Họ tên quá dài."})
    return full_name.strip()


def _create_user(email, full_name, role, password=None) -> User:
    if User.objects.filter(email=email).exists():
        raise ApiError(409, "EMAIL_TAKEN", "Email đã được sử dụng.")
    try:
        with transaction.atomic():
            return User.objects.create_user(email, password, full_name=full_name, role=role)
    except IntegrityError:
        raise ApiError(409, "EMAIL_TAKEN", "Email đã được sử dụng.") from None


def register_member(email, password, full_name) -> User:
    fields = {}
    for check, args in ((_check_email, (email,)), (_check_password, (password,)), (_check_name, (full_name,))):
        try:
            check(*args)
        except ApiError as e:
            fields.update(e.fields)
    if fields:
        raise validation_error(fields)
    user = _create_user(_check_email(email), _check_name(full_name), User.Role.MEMBER, password)
    emails.send_quietly(
        user.email,
        "Chào mừng đến Studio",
        f"Xin chào {user.full_name},\n\nTài khoản của bạn đã được tạo. Hãy mua gói buổi tập và "
        f"đặt lớp tại {settings.APP_BASE_URL}/classes\n\nStudio",
    )
    return user


def authenticate(email, password) -> User:
    user = None
    if isinstance(email, str) and isinstance(password, str):
        user = User.objects.filter(email=email.strip().lower(), is_active=True).first()
    if user is None or not user.check_password(password):
        raise ApiError(401, "INVALID_CREDENTIALS", "Email hoặc mật khẩu không đúng.")
    return user


def login_token(email, password) -> tuple[str, User]:
    user = authenticate(email, password)
    return AuthToken.issue(user), user


def _issue_link(user, purpose, ttl) -> str:
    raw = secrets.token_urlsafe(32)
    SetPasswordToken.objects.create(
        token_hash=hash_token(raw), user=user, purpose=purpose, expires_at=clock.now() + ttl
    )
    return f"{settings.APP_BASE_URL}/reset-password?token={raw}"


def request_password_reset(email) -> None:
    """Always succeeds silently so the endpoint never reveals whether an account exists."""
    if not isinstance(email, str):
        return
    user = User.objects.filter(email=email.strip().lower(), is_active=True).first()
    if user is None:
        return
    link = _issue_link(user, SetPasswordToken.Purpose.RESET, RESET_TTL)
    emails.send_quietly(
        user.email,
        "Đặt lại mật khẩu",
        f"Xin chào {user.full_name},\n\nNhấn vào liên kết sau để đặt lại mật khẩu (hiệu lực 60 phút, "
        f"dùng một lần):\n{link}\n\nNếu bạn không yêu cầu, hãy bỏ qua email này.\n\nStudio",
    )


def confirm_password_reset(token, new_password) -> User:
    if not isinstance(token, str) or not token:
        raise validation_error({"token": "Token là bắt buộc."})
    _check_password(new_password, "newPassword")
    with transaction.atomic():
        row = (
            SetPasswordToken.objects.select_for_update()
            .select_related("user")
            .filter(token_hash=hash_token(token))
            .first()
        )
        if row is None or row.used_at is not None or row.expires_at <= clock.now():
            raise ApiError(400, "INVALID_TOKEN", "Liên kết không hợp lệ hoặc đã hết hạn.")
        row.used_at = clock.now()
        row.save(update_fields=["used_at"])
        user = row.user
        user.set_password(new_password)
        user.save(update_fields=["password"])
        AuthToken.objects.filter(user=user).delete()  # a new password ends old API sessions
    return user


def invite_instructor(email, full_name) -> User:
    fields = {}
    for key, check, value in (("email", _check_email, email), ("fullName", _check_name, full_name)):
        try:
            check(value)
        except ApiError as e:
            fields[key] = e.fields[key]
    if fields:
        raise validation_error(fields)
    user = _create_user(_check_email(email), _check_name(full_name), User.Role.INSTRUCTOR)
    link = _issue_link(user, SetPasswordToken.Purpose.INVITE, INVITE_TTL)
    emails.send_quietly(
        user.email,
        "Lời mời giảng dạy",
        f"Xin chào {user.full_name},\n\nBạn được mời làm giảng viên tại Studio. Hãy đặt mật khẩu "
        f"(liên kết hiệu lực 72 giờ):\n{link}\n\nStudio",
    )
    return user


def ensure_admin() -> User:
    """Create (or reset) the admin account from ADMIN_EMAIL / ADMIN_PASSWORD."""
    email = settings.ADMIN_EMAIL.strip().lower()
    user = User.objects.filter(email=email).first()
    if user is None:
        user = User(email=email, full_name="Quản trị viên")
    user.role = User.Role.ADMIN
    user.is_active = True
    user.set_password(settings.ADMIN_PASSWORD)
    user.save()
    return user
