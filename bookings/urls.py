from django.urls import path

from bookings import api

urlpatterns = [
    path("classes/<int:pk>/bookings", api.BookClassView.as_view()),
    path("bookings/<int:pk>", api.BookingView.as_view()),
    path("me/bookings", api.MyBookingsView.as_view()),
]
