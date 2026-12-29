from rest_framework.response import Response
from rest_framework.views import APIView

from core.auth import IsAdmin, IsMember
from memberships import services


class AdminPlansView(APIView):
    permission_classes = [IsAdmin]

    def post(self, request):
        return Response(services.plan_to_dict(services.create_plan(request.data)), status=201)


class PlansView(APIView):
    authentication_classes = []

    def get(self, request):
        return Response(services.public_plans(request.query_params))


class PlanCheckoutView(APIView):
    permission_classes = [IsMember]

    def post(self, request, pk):
        c = services.start_checkout(request.user, pk)
        return Response({"checkoutId": str(c.id), "payUrl": f"/fakepay/{c.id}"}, status=201)


class MyMembershipView(APIView):
    permission_classes = [IsMember]

    def get(self, request):
        return Response(services.to_dict(services.latest(request.user)))

    def patch(self, request):
        return Response(services.to_dict(services.set_auto_renew(request.user, request.data)))


class MyMembershipPauseView(APIView):
    permission_classes = [IsMember]

    def post(self, request):
        return Response(services.to_dict(services.pause_membership(request.user, request.data)))


class AdminMembershipsView(APIView):
    permission_classes = [IsAdmin]

    def get(self, request):
        return Response(services.admin_list(request.query_params))
