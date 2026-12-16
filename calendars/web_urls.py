from django.urls import path

from calendars import views

urlpatterns = [
    path("cal/<str:token>.ics", views.feed),
    path("me/calendar/rotate", views.rotate_action),
]
