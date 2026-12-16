"""FakePay: a stand-in for an external payment provider, served inside this app at /fakepay/<checkoutId>.

It behaves like a real provider: on a button press it signs a webhook event with FAKEPAY_SECRET and POSTs
it over HTTP to FAKEPAY_WEBHOOK_URL. It never touches balances itself.
"""

import json
import urllib.error
import urllib.request
import uuid

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from billing.models import Checkout
from billing.services import sign, vnd


def _checkout(checkout_id) -> Checkout:
    c = Checkout.objects.select_related("pack", "plan").filter(pk=checkout_id).first()
    if c is None:
        raise Http404
    return c


def deliver(body: bytes, signature: str) -> int:
    """POST the webhook like an external provider would. Patched in tests."""
    from django.conf import settings

    req = urllib.request.Request(
        settings.FAKEPAY_WEBHOOK_URL, data=body, method="POST",
        headers={"Content-Type": "application/json", "X-FakePay-Signature": signature},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


def page(request, checkout_id):
    c = _checkout(checkout_id)
    return render(request, "billing/fakepay.html", {"c": c, "amount": vnd(c.amount_vnd)})


@require_POST
def press(request, checkout_id, result):
    c = _checkout(checkout_id)
    if result not in ("success", "fail"):
        raise Http404
    event = {
        "eventId": f"evt_{uuid.uuid4().hex}",
        "type": f"{'subscription' if c.plan_id else 'checkout'}.{'succeeded' if result == 'success' else 'failed'}",
        "checkoutId": str(c.id),
        "amountVnd": c.amount_vnd,
    }
    body = json.dumps(event).encode()
    status = deliver(body, sign(body))
    c.refresh_from_db()
    if c.status == Checkout.Status.PAID:
        messages.success(request, f"Đã đăng ký gói thành viên \"{c.plan.name}\"." if c.plan_id
                         else f"Thanh toán thành công: +{c.credits} buổi.")
    elif result == "fail":
        messages.error(request, "Thanh toán thất bại.")
    else:
        messages.error(request, f"Thanh toán không được ghi nhận ({c.status}, HTTP {status}).")
    return redirect("/me")
