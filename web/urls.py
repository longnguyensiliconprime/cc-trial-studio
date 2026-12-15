from django.urls import path

from web import views

urlpatterns = [
    path("", views.home),
    path("register", views.register_page),
    path("login", views.login_page),
    path("logout", views.logout_page),
    path("forgot-password", views.forgot_password_page),
    path("reset-password", views.reset_password_page),
]
