from rest_framework.response import Response
from rest_framework.views import APIView

from billing import services
from billing.models import CreditPack
from core.auth import IsAdmin, IsMember


class AdminPacksView(APIView):
    permission_classes = [IsAdmin]

    def get(self, request):
        return Response([services.pack_to_dict(p) for p in CreditPack.objects.order_by("price_vnd", "id")])

    def post(self, request):
        return Response(services.pack_to_dict(services.create_pack(request.data)), status=201)


class AdminPackView(APIView):
    permission_classes = [IsAdmin]

    def patch(self, request, pk):
        return Response(services.pack_to_dict(services.update_pack(pk, request.data)))


class PacksView(APIView):
    authentication_classes = []

    def get(self, request):
        rows = CreditPack.objects.filter(active=True).order_by("price_vnd", "id")
        return Response([services.pack_to_dict(p) for p in rows])


class CheckoutView(APIView):
    permission_classes = [IsMember]

    def post(self, request, pk):
        c = services.start_checkout(request.user, pk)
        return Response({"checkoutId": str(c.id), "payUrl": f"/fakepay/{c.id}"}, status=201)


class WebhookView(APIView):
    authentication_classes = []

    def post(self, request):
        raw = request.body  # the signature covers the exact raw bytes
        outcome = services.handle_webhook(raw, request.headers.get("X-FakePay-Signature"))
        return Response({"received": True, "outcome": outcome})


class MyCreditsView(APIView):
    permission_classes = [IsMember]

    def get(self, request):
        return Response(services.credits_for(request.user))
