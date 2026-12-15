from django.urls import path

from web import member, views

urlpatterns = [
    path("", views.home),
    path("register", views.register_page),
    path("login", views.login_page),
    path("logout", views.logout_page),
    path("forgot-password", views.forgot_password_page),
    path("reset-password", views.reset_password_page),
    path("classes", member.classes_page),
    path("classes/<id:pk>/book", member.book_action),
    path("me", member.me_page),
    path("bookings/<id:pk>/cancel", member.cancel_booking_action),
    path("packs/<id:pk>/buy", member.buy_action),
]
