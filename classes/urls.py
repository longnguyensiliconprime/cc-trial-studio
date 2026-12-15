from django.urls import path

from classes import api

urlpatterns = [
    path("classes", api.PublicClassesView.as_view()),
    path("admin/classes", api.AdminClassesView.as_view()),
    path("admin/classes/<int:pk>", api.AdminClassView.as_view()),
    path("admin/classes/<int:pk>/cancel", api.AdminClassCancelView.as_view()),
    path("instructor/classes", api.InstructorClassesView.as_view()),
    path("instructor/classes/<int:pk>/roster", api.InstructorRosterView.as_view()),
]
