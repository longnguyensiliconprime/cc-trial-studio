from django.urls import path

from billing import api

urlpatterns = [
    path("admin/packs", api.AdminPacksView.as_view()),
    path("admin/packs/<id:pk>", api.AdminPackView.as_view()),
    path("packs", api.PacksView.as_view()),
    path("packs/<id:pk>/checkout", api.CheckoutView.as_view()),
    path("payments/webhook", api.WebhookView.as_view()),
    path("me/credits", api.MyCreditsView.as_view()),
    path("me/credits/transfers", api.MyCreditTransfersView.as_view()),
    path("me/credits/transfers/<uuid:transfer_id>", api.MyCreditTransferView.as_view()),
]
