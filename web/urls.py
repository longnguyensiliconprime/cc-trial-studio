from django.urls import path

from web import member, staff, views

urlpatterns = [
    path("", views.home),
    path("register", views.register_page),
    path("login", views.login_page),
    path("logout", views.logout_page),
    path("forgot-password", views.forgot_password_page),
    path("reset-password", views.reset_password_page),
    path("classes", member.classes_page),
    path("classes/<int:pk>/book", member.book_action),
    path("me", member.me_page),
    path("bookings/<int:pk>/cancel", member.cancel_booking_action),
    path("packs/<int:pk>/buy", member.buy_action),
    path("admin", staff.admin_page),
    path("admin/classes", staff.admin_save_class),
    path("admin/classes/<int:pk>", staff.admin_save_class),
    path("admin/classes/<int:pk>/cancel", staff.admin_cancel_class),
    path("admin/classes/<int:pk>/delete", staff.admin_delete_class),
    path("admin/packs", staff.admin_create_pack),
    path("admin/packs/<int:pk>/active", staff.admin_toggle_pack),
    path("admin/instructors", staff.admin_invite_instructor),
    path("instructor", staff.instructor_page),
]
