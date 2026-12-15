import re
from datetime import timedelta

import pytest

from accounts.models import User
from core import clock

pytestmark = pytest.mark.django_db


def reg(api, **kw):
    body = {"email": "Lan@Example.com", "password": "secret-pass-1", "fullName": "Lan"} | kw
    return api.post("/api/auth/register", body, format="json")


def test_register_login_me_logout(api, outbox):
    r = reg(api)
    assert r.status_code == 201
    assert r.json()["email"] == "lan@example.com" and r.json()["role"] == "member"
    assert [m.subject for m in outbox] == ["Chào mừng đến Studio"]

    r = api.post("/api/auth/login", {"email": "LAN@example.com", "password": "secret-pass-1"}, format="json")
    assert r.status_code == 200
    token = r.json()["token"]
    assert r.json()["user"]["fullName"] == "Lan"

    api.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    assert api.get("/api/me").json()["email"] == "lan@example.com"
    assert api.post("/api/auth/logout").status_code == 204
    r = api.get("/api/me")
    assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHENTICATED"


def test_register_duplicate_case_insensitive(api):
    reg(api)
    r = reg(api, email="LAN@EXAMPLE.COM")
    assert r.status_code == 409 and r.json()["error"]["code"] == "EMAIL_TAKEN"


def test_register_validation(api):
    r = reg(api, password="short", email="bad", fullName="")
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"
    assert set(err["fields"]) == {"password", "email", "fullName"}


def test_login_wrong_password(api):
    reg(api)
    r = api.post("/api/auth/login", {"email": "lan@example.com", "password": "nope-nope-nope"}, format="json")
    assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_CREDENTIALS"


def test_bad_token_401(api):
    api.credentials(HTTP_AUTHORIZATION="Bearer garbage")
    assert api.get("/api/me").status_code == 401


def _link_token(message):
    return re.search(r"/reset-password\?token=(\S+)", message.body).group(1)


def test_password_reset_flow(api, member, outbox):
    r = api.post("/api/auth/password-reset", {"email": member.email}, format="json")
    assert r.status_code == 202
    assert api.post("/api/auth/password-reset", {"email": "x@y.z"}, format="json").status_code == 202
    assert [m.subject for m in outbox] == ["Đặt lại mật khẩu"]
    assert "http://testserver/reset-password?token=" in outbox[0].body
    token = _link_token(outbox[0])

    body = {"token": token, "newPassword": "brand-new-pass"}
    assert api.post("/api/auth/password-reset/confirm", body, format="json").status_code == 200
    r = api.post("/api/auth/password-reset/confirm", body, format="json")
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_TOKEN"
    login = api.post("/api/auth/login", {"email": member.email, "password": "brand-new-pass"}, format="json")
    assert login.status_code == 200


def test_password_reset_expires_after_60_minutes(api, member, outbox):
    clock.set_override(clock.now())
    api.post("/api/auth/password-reset", {"email": member.email}, format="json")
    clock.set_override(clock.now() + timedelta(minutes=61))
    r = api.post(
        "/api/auth/password-reset/confirm", {"token": _link_token(outbox[0]), "newPassword": "x" * 12}, format="json"
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_TOKEN"


def test_admin_creates_instructor(admin_api, api, outbox):
    r = admin_api.post("/api/admin/instructors", {"email": "Coach@x.com", "fullName": "Coach"}, format="json")
    assert r.status_code == 201 and r.json()["role"] == "instructor"
    assert [m.subject for m in outbox] == ["Lời mời giảng dạy"]
    assert [i["email"] for i in admin_api.get("/api/admin/instructors").json()] == ["coach@x.com"]

    clock.set_override(clock.now() + timedelta(hours=71))
    body = {"token": _link_token(outbox[0]), "newPassword": "coach-pass-123"}
    assert api.post("/api/auth/password-reset/confirm", body, format="json").status_code == 200
    r = api.post("/api/auth/login", {"email": "coach@x.com", "password": "coach-pass-123"}, format="json")
    assert r.json()["user"]["role"] == "instructor"


def test_admin_endpoints_need_admin(member_api, api):
    assert api.get("/api/admin/instructors").status_code == 401
    r = member_api.get("/api/admin/instructors")
    assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN"


def test_admin_seeded_by_migration(db, settings):
    assert User.objects.filter(email=settings.ADMIN_EMAIL, role="admin").exists()


def test_web_register_and_login(client, db):
    r = client.post("/register", {"email": "a@b.com", "password": "short", "fullName": "A"})
    assert r.status_code == 400 and b'data-testid="error-message"' in r.content
    r = client.post("/register", {"email": "a@b.com", "password": "long-enough-1", "fullName": "A"}, follow=True)
    assert b'data-testid="toast-success"' in r.content
    client.post("/logout")
    r = client.post("/login", {"email": "a@b.com", "password": "wrong-password"})
    assert b'data-testid="error-message"' in r.content
    r = client.post("/login", {"email": "a@b.com", "password": "long-enough-1"})
    assert r.status_code == 302


@pytest.mark.parametrize("local_len", [243, 250, 308])  # 254 is the limit: 243 + len("@example.com") = 255
def test_overlong_email_is_422(api, admin_api, client, local_len):
    email = "a" * local_len + "@example.com"
    r = reg(api, email=email)
    assert r.status_code == 422 and set(r.json()["error"]["fields"]) == {"email"}
    r = admin_api.post("/api/admin/instructors", {"email": email, "fullName": "Coach"}, format="json")
    assert r.status_code == 422 and set(r.json()["error"]["fields"]) == {"email"}
    r = client.post("/register", {"email": email, "password": "long-enough-1", "fullName": "A"})
    assert r.status_code == 400 and b'data-testid="error-message"' in r.content


def test_email_at_max_length_is_accepted(api):
    email = "a" * 242 + "@example.com"
    assert len(email) == 254 and reg(api, email=email).status_code == 201
