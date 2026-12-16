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
    path("classes/<id:pk>/book", member.book_action),
    path("classes/<id:pk>/waitlist", member.join_waitlist_action),
    path("waitlist/<id:pk>/leave", member.leave_waitlist_action),
    path("waitlist/<id:pk>/accept", member.accept_offer_action),
    path("me", member.me_page),
    path("bookings/<id:pk>/cancel", member.cancel_booking_action),
    path("packs/<id:pk>/buy", member.buy_action),
    path("plans/<id:pk>/subscribe", member.subscribe_action),
    path("me/membership/auto-renew", member.auto_renew_action),
    path("admin", staff.admin_page),
    path("admin/classes", staff.admin_save_class),
    path("admin/classes/<id:pk>", staff.admin_save_class),
    path("admin/classes/<id:pk>/cancel", staff.admin_cancel_class),
    path("admin/classes/<id:pk>/delete", staff.admin_delete_class),
    path("admin/packs", staff.admin_create_pack),
    path("admin/packs/<id:pk>/active", staff.admin_toggle_pack),
    path("admin/plans", staff.admin_create_plan),
    path("admin/instructors", staff.admin_invite_instructor),
    path("instructor", staff.instructor_page),
    path("instructor/classes/<id:pk>/attendance", staff.instructor_mark_attendance),
]
