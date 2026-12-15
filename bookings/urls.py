from django.urls import path

from bookings import api

urlpatterns = [
    path("classes/<id:pk>/bookings", api.BookClassView.as_view()),
    path("bookings/<id:pk>", api.BookingView.as_view()),
    path("me/bookings", api.MyBookingsView.as_view()),
    path("classes/<id:pk>/waitlist", api.JoinWaitlistView.as_view()),
    path("waitlist/<id:pk>", api.WaitlistEntryView.as_view()),
    path("waitlist/<id:pk>/accept", api.AcceptOfferView.as_view()),
    path("me/waitlist", api.MyWaitlistView.as_view()),
    path("admin/members/<id:pk>/suspension", api.MemberSuspensionView.as_view()),
]
