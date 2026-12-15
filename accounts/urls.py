from django.urls import path

from accounts import api

urlpatterns = [
    path("auth/register", api.RegisterView.as_view()),
    path("auth/login", api.LoginView.as_view()),
    path("auth/logout", api.LogoutView.as_view()),
    path("auth/password-reset", api.PasswordResetView.as_view()),
    path("auth/password-reset/confirm", api.PasswordResetConfirmView.as_view()),
    path("me", api.MeView.as_view()),
    path("admin/instructors", api.AdminInstructorsView.as_view()),
]
