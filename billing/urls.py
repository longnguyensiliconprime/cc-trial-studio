from django.urls import path

from billing import api

urlpatterns = [
    path("admin/packs", api.AdminPacksView.as_view()),
    path("admin/packs/<int:pk>", api.AdminPackView.as_view()),
    path("packs", api.PacksView.as_view()),
    path("packs/<int:pk>/checkout", api.CheckoutView.as_view()),
    path("payments/webhook", api.WebhookView.as_view()),
    path("me/credits", api.MyCreditsView.as_view()),
]
