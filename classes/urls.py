from django.urls import path

from classes import api

urlpatterns = [
    path("classes", api.PublicClassesView.as_view()),
    path("classes/<id:pk>/rating", api.ClassRatingView.as_view()),
    path("admin/classes", api.AdminClassesView.as_view()),
    path("admin/classes/<id:pk>", api.AdminClassView.as_view()),
    path("admin/classes/<id:pk>/cancel", api.AdminClassCancelView.as_view()),
    path("admin/classes/<id:pk>/waitlist", api.AdminClassWaitlistView.as_view()),
    path("admin/class-ratings/<id:pk>/hide", api.AdminHideRatingView.as_view()),
    path("admin/series", api.AdminSeriesListView.as_view()),
    path("admin/series/<id:pk>", api.AdminSeriesView.as_view()),
    path("instructor/classes", api.InstructorClassesView.as_view()),
    path("instructor/classes/<id:pk>/roster", api.InstructorRosterView.as_view()),
    path("instructor/classes/<id:pk>/attendance", api.AttendanceView.as_view()),
    path("instructor/classes/<id:pk>/ratings", api.InstructorClassRatingsView.as_view()),
]
