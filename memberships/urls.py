from django.urls import path

from memberships import api

urlpatterns = [
    path("admin/plans", api.AdminPlansView.as_view()),
    path("plans", api.PlansView.as_view()),
    path("plans/<id:pk>/checkout", api.PlanCheckoutView.as_view()),
    path("me/membership", api.MyMembershipView.as_view()),
    path("me/membership/pause", api.MyMembershipPauseView.as_view()),
    path("admin/memberships", api.AdminMembershipsView.as_view()),
]
