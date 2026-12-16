"""FakePay's side of membership renewals: /fakepay/renewals lists the attempts waiting for an answer, and a
button press (or POST /__test/fakepay/renewal) signs renewal.succeeded / renewal.failed and delivers it to the
webhook over HTTP, like billing.fakepay does for checkouts.

The page needs a login: a member sees and answers only their own attempts (the payer approving the charge),
the admin sees every attempt. Rows show the membership and renewal ids, plan and amount, never who the member is.
Anyone else gets the login page (anonymous) or a 404."""

import json
import uuid

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from billing import fakepay as provider
from billing.services import sign, vnd
from memberships.models import Renewal

OUTCOMES = {"success": "renewal.succeeded", "fail": "renewal.failed",
            "succeeded": "renewal.succeeded", "failed": "renewal.failed"}


def deliver(r: Renewal, outcome: str) -> int:
    event = {"eventId": f"evt_{uuid.uuid4().hex}", "type": OUTCOMES[outcome], "renewalId": str(r.id),
             "membershipId": r.membership_id, "amountVnd": r.amount_vnd}
    body = json.dumps(event).encode()
    return provider.deliver(body, sign(body))


def _visible(request):
    """The renewals this user may see and answer, or None when they may not use the page at all."""
    user = request.user
    if not user.is_authenticated or user.role not in ("member", "admin"):
        return None
    qs = Renewal.objects.all()
    return qs if user.role == "admin" else qs.filter(membership__user=user)


def page(request):
    visible = _visible(request)
    if visible is None:
        if not request.user.is_authenticated:
            return redirect("/login?next=/fakepay/renewals")
        raise Http404
    rows = visible.filter(status=Renewal.Status.PENDING).select_related("membership__plan").order_by("created_at")
    return render(request, "memberships/renewals.html",
                  {"rows": [{"r": r, "amount": vnd(r.amount_vnd)} for r in rows]})


@require_POST
def press(request, renewal_id, result):
    visible = _visible(request)
    if visible is None and not request.user.is_authenticated:
        return redirect("/login?next=/fakepay/renewals")
    r = visible.filter(pk=renewal_id).first() if visible is not None else None
    if r is None or result not in ("success", "fail"):
        raise Http404
    status = deliver(r, result)
    r.refresh_from_db()
    if r.status == Renewal.Status.SUCCEEDED:
        messages.success(request, "Gia hạn thành công.")
    elif r.status == Renewal.Status.FAILED:
        messages.error(request, "Gia hạn thất bại.")
    else:
        messages.error(request, f"Không ghi nhận được kết quả ({r.status}, HTTP {status}).")
    return redirect("/fakepay/renewals")
