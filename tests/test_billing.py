import json
from datetime import timedelta

import pytest

from billing.services import sign
from core import clock

pytestmark = pytest.mark.django_db


@pytest.fixture
def pack(admin_api):
    r = admin_api.post("/api/admin/packs", {"name": "Gói 10 buổi", "credits": 10, "priceVnd": 1500000}, format="json")
    assert r.status_code == 201
    return r.json()


def hook(api, checkout_id, amount=1500000, event_id="evt_1", type_="checkout.succeeded", secret_ok=True):
    raw = json.dumps({"eventId": event_id, "type": type_, "checkoutId": checkout_id, "amountVnd": amount}).encode()
    sig = sign(raw) if secret_ok else "00" * 32
    return api.post("/api/payments/webhook", raw, content_type="application/json", HTTP_X_FAKEPAY_SIGNATURE=sig)


def test_packs_admin_and_public(admin_api, api, pack):
    assert [p["name"] for p in api.get("/api/packs").json()] == ["Gói 10 buổi"]
    r = admin_api.patch(f"/api/admin/packs/{pack['id']}", {"active": False}, format="json")
    assert r.json()["active"] is False
    assert api.get("/api/packs").json() == []
    assert len(admin_api.get("/api/admin/packs").json()) == 1
    r = admin_api.post("/api/admin/packs", {"name": "x", "credits": 0, "priceVnd": "1"}, format="json")
    assert r.status_code == 422 and set(r.json()["error"]["fields"]) == {"credits", "priceVnd"}


def test_checkout_and_webhook(member_api, api, pack, outbox):
    r = member_api.post(f"/api/packs/{pack['id']}/checkout")
    assert r.status_code == 201
    cid = r.json()["checkoutId"]
    assert r.json()["payUrl"] == f"/fakepay/{cid}"

    assert hook(api, cid, secret_ok=False).status_code == 401
    missing = api.post("/api/payments/webhook", {"eventId": "x"}, format="json")
    assert missing.status_code == 401 and missing.json()["error"]["code"] == "INVALID_SIGNATURE"
    assert member_api.get("/api/me/credits").json()["balance"] == 0

    assert hook(api, cid).status_code == 200
    assert hook(api, cid).status_code == 200  # same eventId again: no effect
    credits = member_api.get("/api/me/credits").json()
    assert credits["balance"] == 10
    assert credits["ledger"][0]["delta"] == 10 and credits["ledger"][0]["reason"] == "purchase"
    assert [m.subject for m in outbox] == ["Biên nhận thanh toán"]
    # a different event for an already-paid checkout grants nothing more
    hook(api, cid, event_id="evt_2")
    assert member_api.get("/api/me/credits").json()["balance"] == 10


def test_amount_mismatch_grants_nothing(member_api, api, pack):
    cid = member_api.post(f"/api/packs/{pack['id']}/checkout").json()["checkoutId"]
    r = hook(api, cid, amount=1)
    assert r.status_code == 200 and r.json()["outcome"] == "amount_mismatch"
    assert member_api.get("/api/me/credits").json()["balance"] == 0


def test_expired_checkout_grants_nothing(member_api, api, pack):
    clock.set_override(clock.now())
    cid = member_api.post(f"/api/packs/{pack['id']}/checkout").json()["checkoutId"]
    clock.set_override(clock.now() + timedelta(minutes=31))
    assert hook(api, cid).json()["outcome"] == "ignored_expired"
    assert member_api.get("/api/me/credits").json()["balance"] == 0


def test_failed_event(member_api, api, pack):
    cid = member_api.post(f"/api/packs/{pack['id']}/checkout").json()["checkoutId"]
    assert hook(api, cid, type_="checkout.failed").json()["outcome"] == "failed"
    assert hook(api, cid, event_id="evt_9").json()["outcome"] == "ignored_failed"
    assert member_api.get("/api/me/credits").json()["balance"] == 0


def test_checkout_needs_member_and_active_pack(admin_api, member_api, pack):
    assert admin_api.post(f"/api/packs/{pack['id']}/checkout").status_code == 403
    admin_api.patch(f"/api/admin/packs/{pack['id']}", {"active": False}, format="json")
    assert member_api.post(f"/api/packs/{pack['id']}/checkout").status_code == 404


def test_fakepay_page_round_trip(client, member, pack, monkeypatch):
    """The FakePay page delivers a signed webhook over 'HTTP' (here: the test client)."""
    from billing import fakepay

    def deliver(body, signature):
        return client.post("/api/payments/webhook", body, content_type="application/json",
                           HTTP_X_FAKEPAY_SIGNATURE=signature).status_code

    monkeypatch.setattr(fakepay, "deliver", deliver)
    client.force_login(member)
    r = client.post(f"/packs/{pack['id']}/buy")
    assert r.status_code == 302 and r.url.startswith("/fakepay/")
    page = client.get(r.url)
    assert b'data-testid="fakepay-success"' in page.content and b'data-testid="fakepay-fail"' in page.content
    r = client.post(f"{r.url}/success", follow=True)
    assert b'data-testid="toast-success"' in r.content
    assert b'data-testid="credit-balance">10<' in r.content
