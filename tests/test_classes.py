from datetime import datetime, timedelta

import pytest

from core import clock

pytestmark = pytest.mark.django_db


def payload(instructor, **kw):
    return {"title": "Vinyasa", "description": "Lớp sáng", "instructorId": instructor.id,
            "startsAt": "2030-03-14T07:00:00+07:00", "durationMinutes": 60, "capacity": 12, "creditCost": 2} | kw


def test_admin_crud(admin_api, instructor):
    r = admin_api.post("/api/admin/classes", payload(instructor), format="json")
    assert r.status_code == 201, r.json()
    c = r.json()
    assert c["startsAt"] == "2030-03-14T07:00:00+07:00" and c["spotsLeft"] == 12 and c["status"] == "scheduled"

    r = admin_api.patch(f"/api/admin/classes/{c['id']}", {"capacity": 5, "title": "Hatha"}, format="json")
    assert r.json()["capacity"] == 5 and r.json()["title"] == "Hatha"
    assert admin_api.get(f"/api/admin/classes/{c['id']}").json()["title"] == "Hatha"
    assert len(admin_api.get("/api/admin/classes").json()) == 1
    assert admin_api.delete(f"/api/admin/classes/{c['id']}").status_code == 204
    assert admin_api.get(f"/api/admin/classes/{c['id']}").status_code == 404


def test_validation(admin_api, instructor, member):
    bad = payload(instructor, durationMinutes=10, capacity=101, creditCost=0, startsAt="2030-03-14T07:00:00",
                  instructorId=member.id, title="")
    r = admin_api.post("/api/admin/classes", bad, format="json")
    assert r.status_code == 422
    assert set(r.json()["error"]["fields"]) == {"durationMinutes", "capacity", "creditCost", "startsAt",
                                                "instructorId", "title"}


def test_roles(member_api, instructor, client_for):
    assert member_api.post("/api/admin/classes", payload(instructor), format="json").status_code == 403
    assert client_for(instructor).get("/api/admin/classes").status_code == 403
    assert member_api.get("/api/instructor/classes").status_code == 403


def test_public_listing_range_in_studio_tz(api, make_class):
    tz = clock.studio_tz()
    clock.set_override(datetime(2030, 3, 10, 12, 0, tzinfo=tz))
    make_class(title="late", starts_at=datetime(2030, 3, 12, 23, 30, tzinfo=tz))
    make_class(title="early", starts_at=datetime(2030, 3, 12, 0, 15, tzinfo=tz))
    make_class(title="next day", starts_at=datetime(2030, 3, 13, 0, 0, tzinfo=tz))
    make_class(title="far", starts_at=datetime(2030, 3, 17, 6, 0, tzinfo=tz))
    r = api.get("/api/classes?from=2030-03-12&to=2030-03-12")
    assert [c["title"] for c in r.json()] == ["early", "late"]
    # default: today (10th) + 6 days -> 10..16
    assert [c["title"] for c in api.get("/api/classes").json()] == ["early", "late", "next day"]
    assert api.get("/api/classes?from=2030-13-01").status_code == 422
    assert api.get("/api/classes?from=2030-03-12&to=2030-03-11").status_code == 422


def test_delete_with_bookings_and_cancel(admin_api, member, member_api, make_class, give_credits, outbox):
    c = make_class(credit_cost=3)
    give_credits(member, 5)
    assert member_api.post(f"/api/classes/{c.id}/bookings").status_code == 201
    r = admin_api.delete(f"/api/admin/classes/{c.id}")
    assert r.status_code == 409 and r.json()["error"]["code"] == "CLASS_HAS_BOOKINGS"

    outbox.clear()
    r = admin_api.post(f"/api/admin/classes/{c.id}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert member_api.get("/api/me/credits").json()["balance"] == 5
    assert [m.subject for m in outbox] == ["Lớp học đã bị hủy"]
    assert member_api.get("/api/me/bookings").json()[0]["status"] == "class_cancelled"
    assert admin_api.post(f"/api/admin/classes/{c.id}/cancel").status_code == 409
    listed = member_api.get(f"/api/classes?from={clock.local(c.starts_at).date()}").json()
    assert listed[0]["status"] == "cancelled"


def test_instructor_views(instructor, client_for, make_class, make_user, member, member_api, give_credits):
    mine = make_class()
    other = make_class(instructor=make_user("instructor"))
    make_class(starts_at=clock.now() - timedelta(days=1))  # past
    give_credits(member, 1)
    member_api.post(f"/api/classes/{mine.id}/bookings")
    api = client_for(instructor)
    assert [c["id"] for c in api.get("/api/instructor/classes").json()] == [mine.id]
    roster = api.get(f"/api/instructor/classes/{mine.id}/roster").json()["roster"]
    assert [r["fullName"] for r in roster] == ["Lan Nguyễn"]
    assert api.get(f"/api/instructor/classes/{other.id}/roster").status_code == 404
