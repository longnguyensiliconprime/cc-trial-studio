import json

from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.http import Http404, JsonResponse
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from core import clock
from core.errors import json_error


def healthz(request):
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
    except Exception:  # noqa: BLE001
        return json_error(503, "UNAVAILABLE", "Database not ready.")
    return JsonResponse({"status": "ok"})


def _test_hook(view):
    """Hooks don't exist unless TEST_HOOKS=1: any method gets 404. Checked before the method check."""
    post_only = require_POST(view)

    def wrapped(request, *args, **kwargs):
        if not settings.TEST_HOOKS:
            raise Http404
        return post_only(request, *args, **kwargs)

    return csrf_exempt(wrapped)


@_test_hook
def test_reset(request):
    from accounts.services import ensure_admin

    call_command("flush", interactive=False, verbosity=0)
    ensure_admin()
    return JsonResponse({"status": "ok"})


@_test_hook
def test_clock(request):
    try:
        payload = json.loads(request.body or b"{}")
    except ValueError:
        return json_error(400, "BAD_REQUEST", "JSON không hợp lệ.")
    raw = payload.get("now") if isinstance(payload, dict) else None
    if raw is None:
        clock.set_override(None)
        return JsonResponse({"now": clock.iso(clock.now())})
    try:
        value = parse_datetime(raw) if isinstance(raw, str) else None
    except ValueError:  # well-formed but impossible, e.g. month 13
        value = None
    if value is None or value.tzinfo is None or not clock.supported(value):
        return JsonResponse(
            {"error": {"code": "VALIDATION_ERROR", "message": "Dữ liệu không hợp lệ.",
                       "fields": {"now": "ISO-8601 datetime with offset required"}}},
            status=422,
        )
    clock.set_override(value)
    return JsonResponse({"now": clock.iso(value)})


@_test_hook
def test_jobs_run(request):
    from jobs.runner import run_due_jobs

    return JsonResponse({"ran": run_due_jobs()})


@_test_hook
def test_fakepay_renewal(request):
    """FakePay answers the membership's open renewal attempt (starting one if none is open) with
    renewal.succeeded or renewal.failed, delivered to the webhook like a button press on /fakepay/renewals."""
    from core.errors import ApiError
    from memberships import fakepay, services

    try:
        payload = json.loads(request.body or b"{}")
    except ValueError:
        return json_error(400, "BAD_REQUEST", "JSON không hợp lệ.")
    payload = payload if isinstance(payload, dict) else {}
    mid, outcome = payload.get("membershipId"), payload.get("outcome")
    fields = {}
    if not isinstance(mid, int) or isinstance(mid, bool) or not 0 < mid < 2**63:
        fields["membershipId"] = "Phải là mã gói thành viên."
    if outcome not in ("succeeded", "failed"):
        fields["outcome"] = "Phải là 'succeeded' hoặc 'failed'."
    if fields:
        return JsonResponse({"error": {"code": "VALIDATION_ERROR", "message": "Dữ liệu không hợp lệ.",
                                       "fields": fields}}, status=422)
    try:
        renewal = services.pending_or_start(mid, clock.now())
    except ApiError as e:
        return json_error(e.status_code, e.code, e.message)
    status = fakepay.deliver(renewal, outcome)
    renewal.refresh_from_db()
    return JsonResponse({"renewalId": str(renewal.id), "webhookStatus": status, "renewalStatus": renewal.status})
