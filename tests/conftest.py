import pytest
from django.core import mail
from rest_framework.test import APIClient

from accounts.models import AuthToken, User
from accounts.services import ensure_admin


@pytest.fixture(autouse=True)
def _settings(settings):
    settings.TEST_HOOKS = True
    settings.APP_BASE_URL = "http://testserver"
    settings.FAKEPAY_SECRET = "test-secret"


@pytest.fixture
def api(db):
    return APIClient()


def _client_for(user) -> APIClient:
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {AuthToken.issue(user)}")
    return c


@pytest.fixture
def make_user(db):
    def make(role="member", email=None, password="password-123", name="Người Dùng"):
        n = User.objects.count()
        return User.objects.create_user(email or f"{role}{n}@example.com", password, full_name=name, role=role)

    return make


@pytest.fixture
def admin(db):
    return ensure_admin()


@pytest.fixture
def admin_api(admin):
    return _client_for(admin)


@pytest.fixture
def member(make_user):
    return make_user("member", name="Lan Nguyễn")


@pytest.fixture
def member_api(member):
    return _client_for(member)


@pytest.fixture
def client_for():
    return _client_for


@pytest.fixture
def outbox():
    mail.outbox.clear()
    return mail.outbox


@pytest.fixture
def instructor(make_user):
    return make_user("instructor", name="Cô Mai")


@pytest.fixture
def make_class(instructor):
    from datetime import timedelta

    from classes.models import StudioClass
    from core import clock

    def make(**kw):
        values = dict(title="Yoga sáng", instructor=instructor, starts_at=clock.now() + timedelta(days=2),
                      duration_minutes=60, capacity=10, credit_cost=1) | kw
        return StudioClass.objects.create(**values)

    return make


@pytest.fixture
def give_credits():
    from django.db import transaction

    from billing.services import adjust_balance

    def give(user, n):
        with transaction.atomic():
            adjust_balance(user.id, n, "test", "test")

    return give
