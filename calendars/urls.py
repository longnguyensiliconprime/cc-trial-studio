from django.urls import path

from calendars import api

urlpatterns = [
    path("me/calendar-token", api.MyCalendarTokenView.as_view()),
]
