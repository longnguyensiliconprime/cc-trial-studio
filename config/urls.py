from django.http import HttpResponseNotFound
from django.urls import include, path, register_converter

from billing import fakepay
from core import views as core_views
from core.converters import IdConverter
from core.errors import json_error
from memberships import fakepay as membership_fakepay

register_converter(IdConverter, "id")  # before the include()s below import the app URLconfs

urlpatterns = [
    path("healthz", core_views.healthz),
    path("__test/reset", core_views.test_reset),
    path("__test/clock", core_views.test_clock),
    path("__test/jobs/run", core_views.test_jobs_run),
    path("__test/fakepay/renewal", core_views.test_fakepay_renewal),
    path("api/", include("accounts.urls")),
    path("api/", include("classes.urls")),
    path("api/", include("billing.urls")),
    path("api/", include("bookings.urls")),
    path("api/", include("calendars.urls")),
    path("api/", include("memberships.urls")),
    path("fakepay/renewals", membership_fakepay.page),
    path("fakepay/renewals/<uuid:renewal_id>/<str:result>", membership_fakepay.press),
    path("fakepay/<uuid:checkout_id>", fakepay.page),
    path("fakepay/<uuid:checkout_id>/<str:result>", fakepay.press),
    path("", include("calendars.web_urls")),
    path("", include("web.urls")),
]


def handler404(request, exception=None):
    if request.path.startswith(("/api/", "/__test/")):
        return json_error(404, "NOT_FOUND", "Không tìm thấy.")
    return HttpResponseNotFound("<h1>404 – Không tìm thấy trang</h1>")


def handler500(request):
    return json_error(500, "INTERNAL_ERROR", "Lỗi máy chủ.")
