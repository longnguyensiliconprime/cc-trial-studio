"""Well-formed but out-of-range input must be a 422/404, never a 500 from the parser or the database."""

import json

import pytest

from billing.services import sign

pytestmark = pytest.mark.django_db
BIG = 10**20
CLASS = {"title": "A", "description": "", "startsAt": "2030-03-14T07:00:00+07:00", "durationMinutes": 60,
         "capacity": 5, "creditCost": 1}


@pytest.mark.parametrize(("change", "field"), [
    ({"startsAt": "2030-13-14T07:00:00+07:00"}, "startsAt"),
    ({"startsAt": "2030-02-30T07:00:00+07:00"}, "startsAt"),
    ({"creditCost": 10**10}, "creditCost"),
    ({"instructorId": BIG}, "instructorId"),
])
def test_class_input_out_of_range(admin_api, instructor, change, field):
    body = CLASS | {"instructorId": instructor.id} | change
    r = admin_api.post("/api/admin/classes", body, format="json")
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert field in r.json()["error"]["fields"]
    cid = admin_api.post("/api/admin/classes", CLASS | {"instructorId": instructor.id}, format="json").json()["id"]
    r = admin_api.patch(f"/api/admin/classes/{cid}", change, format="json")
    assert r.status_code == 422 and field in r.json()["error"]["fields"]


@pytest.mark.parametrize("price", [BIG, 2**63, 10**12 + 1])
def test_pack_price_out_of_range(admin_api, price):
    r = admin_api.post("/api/admin/packs", {"name": "X", "credits": 1, "priceVnd": price}, format="json")
    assert r.status_code == 422 and "priceVnd" in r.json()["error"]["fields"]


def test_webhook_amount_out_of_range(api):
    raw = json.dumps({"eventId": "e", "type": "checkout.succeeded", "checkoutId": "x", "amountVnd": BIG}).encode()
    r = api.post("/api/payments/webhook", raw, content_type="application/json", HTTP_X_FAKEPAY_SIGNATURE=sign(raw))
    assert r.status_code == 422 and "amountVnd" in r.json()["error"]["fields"]


@pytest.mark.parametrize(("who", "method", "path"), [
    ("admin", "get", f"/api/admin/classes/{BIG}"),
    ("admin", "patch", f"/api/admin/packs/{BIG}"),
    ("admin", "post", f"/api/admin/classes/{BIG}/cancel"),
    ("member", "post", f"/api/classes/{BIG}/bookings"),
    ("member", "post", f"/api/packs/{BIG}/checkout"),
    ("member", "delete", f"/api/bookings/{BIG}"),
    ("member", "post", f"/api/bookings/{10**18 - 1}"),  # in range: the router matches, method is wrong
])
def test_huge_ids_in_paths_are_404(admin_api, member_api, who, method, path):
    client = admin_api if who == "admin" else member_api
    r = getattr(client, method)(path, {}, format="json")
    expected = 405 if path.endswith(str(10**18 - 1)) else 404
    assert r.status_code == expected and "error" in r.json()


def test_huge_ids_in_web_paths_are_404(client, member):
    client.force_login(member)
    assert client.post(f"/classes/{BIG}/book").status_code == 404
    assert client.post(f"/bookings/{10**17}/cancel", follow=True).status_code == 200  # in range: toast, not 500
