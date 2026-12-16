import hashlib
import secrets

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.db import models


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


class UserManager(BaseUserManager):
    def create_user(self, email, password=None, **extra):
        user = self.model(email=email.strip().lower(), **extra)
        user.set_password(password) if password else user.set_unusable_password()
        user.save(using=self._db)
        return user


class User(AbstractBaseUser):
    class Role(models.TextChoices):
        ADMIN = "admin"
        INSTRUCTOR = "instructor"
        MEMBER = "member"

    # Always stored lower-cased, which makes the unique index case-insensitive.
    email = models.EmailField(unique=True)
    full_name = models.CharField(max_length=200)
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.MEMBER)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Cached sum of billing.CreditLedger and of the credit lots' remaining (R2); only changed under
    # SELECT ... FOR UPDATE (billing.services / billing.lots).
    credit_balance = models.IntegerField(default=0)

    objects = UserManager()
    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(credit_balance__gte=0), name="credit_balance_gte_0")]

    def to_dict(self) -> dict:
        return {"id": self.id, "email": self.email, "fullName": self.full_name, "role": self.role}


class AuthToken(models.Model):
    key_hash = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="auth_tokens")
    created_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def issue(cls, user) -> str:
        raw = secrets.token_urlsafe(32)
        cls.objects.create(key_hash=hash_token(raw), user=user)
        return raw

    @classmethod
    def lookup(cls, raw: str):
        return cls.objects.select_related("user").filter(key_hash=hash_token(raw)).first()


class SetPasswordToken(models.Model):
    """One-use link token for password reset and instructor invitations."""

    class Purpose(models.TextChoices):
        RESET = "reset"
        INVITE = "invite"

    token_hash = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="set_password_tokens")
    purpose = models.CharField(max_length=10, choices=Purpose.choices)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
