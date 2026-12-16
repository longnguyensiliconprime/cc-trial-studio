"""F3-A: recurring classes (series), scope=one|future edits and the extend job."""

import threading
from datetime import date, datetime, timedelta

import pytest
from django.db import connection

from classes.models import Series, StudioClass
from core import clock

pytestmark = pytest.mark.django_db

MONDAY = datetime(2030, 3, 4, 6, 0)  # studio-local; 2030-03-04 is a Monday


@pytest.fixture
def now_monday():
    clock.set_override(MONDAY.replace(tzinfo=clock.studio_tz()))


def series_payload(instructor, **kw):
    return {"title": "Yoga sáng", "description": "Chuỗi", "instructorId": instructor.id, "weekdays": [1, 3],
            "localTime": "07:00", "durationMinutes": 60, "capacity": 10, "creditCost": 1,
            "startDate": "2030-03-04", "count": 6} | kw


def create(admin_api, instructor, **kw):
    r = admin_api.post("/api/admin/series", series_payload(instructor, **kw), format="json")
    assert r.status_code == 201, r.json()
    return r.json()


def set_clock(dt):
    clock.set_override(dt.replace(tzinfo=clock.studio_tz()))


def run_jobs(client):
    return client.post("/__test/jobs/run").json()["ran"]


def test_create_with_count(admin_api, instructor, now_monday):
    s = create(admin_api, instructor)
    starts = [c["startsAt"] for c in s["classes"]]
    assert starts == ["2030-03-04T07:00:00+07:00", "2030-03-06T07:00:00+07:00", "2030-03-11T07:00:00+07:00",
                      "2030-03-13T07:00:00+07:00", "2030-03-18T07:00:00+07:00", "2030-03-20T07:00:00+07:00"]
    assert {c["seriesId"] for c in s["classes"]} == {s["id"]}
    assert s["weekdays"] == [1, 3] and s["localTime"] == "07:00" and s["count"] == 6 and s["endDate"] is None
    c = s["classes"][0]
    assert (c["title"], c["capacity"], c["creditCost"], c["durationMinutes"]) == ("Yoga sáng", 10, 1, 60)
    assert admin_api.get(f"/api/admin/series/{s['id']}").json()["classes"] == s["classes"]


def test_end_date_generates_8_weeks_and_job_keeps_ahead(client, admin_api, instructor, now_monday):
    s = create(admin_api, instructor, weekdays=[5], count=None, endDate="2030-12-31")
    days = [c["startsAt"][:10] for c in s["classes"]]
    assert days[0] == "2030-03-08" and days[-1] == "2030-04-26" and len(days) == 8  # Fridays up to +8 weeks
    assert s["generatedUntil"] == "2030-04-29"

    assert run_jobs(client) == 0  # nothing new on the same day; idempotent
    set_clock(MONDAY + timedelta(days=7))
    assert run_jobs(client) == 1
    assert run_jobs(client) == 0
    assert StudioClass.objects.filter(series_id=s["id"]).count() == 9

    set_clock(datetime(2030, 12, 1, 8, 0))  # a long outage: no back-fill, never past endDate
    run_jobs(client)
    days = sorted(c.slot_date for c in StudioClass.objects.filter(series_id=s["id"]))
    assert days[8] == date(2030, 5, 3) and days[9] == date(2030, 12, 6) and days[-1] == date(2030, 12, 27)
    assert Series.objects.get(pk=s["id"]).generated_until == date(2030, 12, 31)


def test_count_is_respected_across_job_runs(client, admin_api, instructor, now_monday):
    s = create(admin_api, instructor, weekdays=[1], count=10)
    assert len(s["classes"]) == 9  # Mondays 03-04 … 04-29 (today + 56 days inclusive)
    set_clock(MONDAY + timedelta(days=21))
    run_jobs(client)
    assert StudioClass.objects.filter(series_id=s["id"]).count() == 10


@pytest.mark.parametrize("change, fields", [
    ({"endDate": "2030-05-01"}, {"endDate", "count"}),  # both
    ({"count": None}, {"endDate", "count"}),  # neither
    ({"weekdays": []}, {"weekdays"}),
    ({"weekdays": [0, 8]}, {"weekdays"}),
    ({"weekdays": "1,3"}, {"weekdays"}),
    ({"localTime": "7:00"}, {"localTime"}),
    ({"localTime": "24:00"}, {"localTime"}),
    ({"startDate": "2030-03-03"}, {"startDate"}),  # yesterday
    ({"startDate": "2030-02-30"}, {"startDate"}),
    ({"count": 0}, {"count"}),
    ({"count": None, "endDate": "2030-03-01"}, {"endDate"}),  # before startDate
    ({"capacity": 0, "title": ""}, {"capacity", "title"}),
])
def test_create_validation(admin_api, instructor, now_monday, change, fields):
    r = admin_api.post("/api/admin/series", series_payload(instructor, **change), format="json")
    assert r.status_code == 422 and set(r.json()["error"]["fields"]) == fields
    assert not Series.objects.exists() and not StudioClass.objects.exists()


def test_series_requires_admin(member_api, instructor, now_monday, client_for):
    assert member_api.post("/api/admin/series", series_payload(instructor), format="json").status_code == 403
    assert client_for(instructor).post("/api/admin/series", series_payload(instructor),
                                       format="json").status_code == 403


def test_dst_keeps_wall_clock_time(settings, admin_api, instructor):
    settings.STUDIO_TIMEZONE = "Europe/Berlin"  # DST starts 2030-03-31
    set_clock(datetime(2030, 3, 25, 8, 0))
    s = create(admin_api, instructor, weekdays=[1, 7], startDate="2030-03-25", count=4)
    assert [c["startsAt"] for c in s["classes"]] == [
        "2030-03-25T07:00:00+01:00", "2030-03-31T07:00:00+02:00",
        "2030-04-01T07:00:00+02:00", "2030-04-07T07:00:00+02:00"]
    gap = create(admin_api, instructor, weekdays=[7], localTime="02:30", startDate="2030-03-31", count=2)
    assert [c["startsAt"] for c in gap["classes"]] == ["2030-03-31T03:30:00+02:00", "2030-04-07T02:30:00+02:00"]


def book(client_for, make_user, give_credits, class_id):
    m = make_user("member")
    give_credits(m, 5)
    assert client_for(m).post(f"/api/classes/{class_id}/bookings").status_code == 201


def test_scope_one_is_default(admin_api, instructor, now_monday):
    s = create(admin_api, instructor)
    ids = [c["id"] for c in s["classes"]]
    r = admin_api.patch(f"/api/admin/classes/{ids[1]}", {"capacity": 4}, format="json")
    assert r.status_code == 200 and r.json()["capacity"] == 4
    r = admin_api.patch(f"/api/admin/classes/{ids[2]}?scope=one", {"title": "Khác"}, format="json")
    assert r.json()["title"] == "Khác"
    assert [c.capacity for c in StudioClass.objects.order_by("starts_at")] == [10, 4, 10, 10, 10, 10]
    assert Series.objects.get().capacity == 10


def test_scope_future_moves_time_and_template(client, admin_api, instructor, now_monday):
    s = create(admin_api, instructor, count=None, endDate="2030-12-31")
    ids = [c["id"] for c in s["classes"]]
    r = admin_api.patch(f"/api/admin/classes/{ids[2]}?scope=future",
                        {"startsAt": "2030-03-11T18:30:00+07:00", "capacity": 8, "creditCost": 2, "title": "Tối"},
                        format="json")
    assert r.status_code == 200, r.json()
    assert r.json()["startsAt"] == "2030-03-11T18:30:00+07:00" and r.json()["capacity"] == 8
    rows = list(StudioClass.objects.order_by("slot_date"))
    assert [clock.local(c.starts_at).strftime("%H:%M") for c in rows[:4]] == ["07:00", "07:00", "18:30", "18:30"]
    assert all((c.capacity, c.credit_cost, c.title) == (8, 2, "Tối") for c in rows[2:])
    assert all((c.capacity, c.title) == (10, "Yoga sáng") for c in rows[:2])
    series = Series.objects.get()
    assert series.local_time.strftime("%H:%M") == "18:30" and series.capacity == 8 and series.title == "Tối"

    set_clock(MONDAY + timedelta(days=14))
    run_jobs(client)  # new occurrences use the new template; none come back at 07:00
    later = StudioClass.objects.filter(slot_date__gt=rows[-1].slot_date)
    assert later.count() == 4
    assert {clock.local(c.starts_at).strftime("%H:%M") for c in later} == {"18:30"}
    assert StudioClass.objects.filter(slot_date=rows[-1].slot_date).count() == 1


def test_scope_future_conflict_changes_nothing(admin_api, instructor, now_monday, client_for, make_user,
                                               give_credits):
    s = create(admin_api, instructor)
    ids = [c["id"] for c in s["classes"]]
    book(client_for, make_user, give_credits, ids[0])  # before the edited one: not in scope
    book(client_for, make_user, give_credits, ids[3])
    book(client_for, make_user, give_credits, ids[5])
    before = list(StudioClass.objects.order_by("pk").values())

    for change in ({"startsAt": "2030-03-06T09:00:00+07:00"}, {"capacity": 12}, {"creditCost": 3},
                   {"durationMinutes": 90}):
        r = admin_api.patch(f"/api/admin/classes/{ids[1]}?scope=future", change | {"title": "Mới"}, format="json")
        assert r.status_code == 409, change
        err = r.json()["error"]
        assert err["code"] == "SERIES_EDIT_CONFLICT"
        assert [c["id"] for c in err["classes"]] == [ids[3], ids[5]]
        assert set(err["classes"][0]) == {"id", "title", "startsAt", "endsAt"}
    assert list(StudioClass.objects.order_by("pk").values()) == before
    assert Series.objects.get().title == "Yoga sáng"


def test_scope_future_text_changes_apply_to_booked(admin_api, instructor, now_monday, client_for, make_user,
                                                   give_credits):
    s = create(admin_api, instructor)
    ids = [c["id"] for c in s["classes"]]
    book(client_for, make_user, give_credits, ids[4])
    other = make_user("instructor")
    r = admin_api.patch(f"/api/admin/classes/{ids[1]}?scope=future",
                        {"title": "Hatha", "description": "Mới", "instructorId": other.id, "capacity": 10},
                        format="json")  # capacity unchanged: not a change, so no conflict
    assert r.status_code == 200, r.json()
    rows = list(StudioClass.objects.order_by("starts_at"))
    assert [c.title for c in rows] == ["Yoga sáng"] + ["Hatha"] * 5
    assert {c.instructor_id for c in rows[1:]} == {other.id} and rows[0].instructor_id == instructor.id


def test_scope_future_skips_cancelled_and_check_order(admin_api, instructor, now_monday, make_class):
    s = create(admin_api, instructor)
    ids = [c["id"] for c in s["classes"]]
    assert admin_api.post(f"/api/admin/classes/{ids[3]}/cancel").status_code == 200
    r = admin_api.patch(f"/api/admin/classes/{ids[1]}?scope=future", {"capacity": 5}, format="json")
    assert r.status_code == 200
    assert StudioClass.objects.get(pk=ids[3]).capacity == 10  # cancelled occurrence untouched

    assert admin_api.patch("/api/admin/classes/999999?scope=future", {"capacity": 0},
                           format="json").status_code == 404
    assert admin_api.patch("/api/admin/classes/999999?scope=bogus", {}, format="json").status_code == 404
    r = admin_api.patch(f"/api/admin/classes/{ids[1]}?scope=bogus", {}, format="json")
    assert r.status_code == 422 and set(r.json()["error"]["fields"]) == {"scope"}
    r = admin_api.patch(f"/api/admin/classes/{ids[3]}?scope=future", {"capacity": 0}, format="json")
    assert r.status_code == 422  # 422 before CLASS_CANCELLED
    r = admin_api.patch(f"/api/admin/classes/{ids[3]}?scope=future", {"capacity": 5}, format="json")
    assert r.status_code == 409 and r.json()["error"]["code"] == "CLASS_CANCELLED"
    r = admin_api.patch(f"/api/admin/classes/{ids[1]}?scope=future", {"startsAt": "2030-03-07T07:00:00+07:00"},
                        format="json")
    assert r.status_code == 422 and set(r.json()["error"]["fields"]) == {"startsAt"}
    single = make_class()
    r = admin_api.patch(f"/api/admin/classes/{single.id}?scope=future", {"capacity": 5}, format="json")
    assert r.status_code == 422 and set(r.json()["error"]["fields"]) == {"scope"}


def test_scope_one_move_is_not_recreated(client, admin_api, instructor, now_monday):
    s = create(admin_api, instructor, weekdays=[1], count=None, endDate="2030-12-31")
    last = s["classes"][-1]
    r = admin_api.patch(f"/api/admin/classes/{last['id']}", {"startsAt": "2030-04-30T09:00:00+07:00"},
                        format="json")
    assert r.status_code == 200
    set_clock(MONDAY + timedelta(days=7))
    run_jobs(client)
    assert StudioClass.objects.filter(series_id=s["id"], slot_date=date(2030, 4, 29)).count() == 1
    assert StudioClass.objects.filter(series_id=s["id"]).count() == 10


@pytest.mark.django_db(transaction=True)
def test_concurrent_job_runs_do_not_duplicate(admin_api, instructor, now_monday):
    from classes import series as series_mod

    create(admin_api, instructor, weekdays=[1, 2, 3, 4, 5, 6, 7], count=None, endDate="2030-12-31")
    later = clock.now() + timedelta(days=30)
    barrier, results = threading.Barrier(3), []

    def run():
        try:
            barrier.wait()
            results.append(series_mod.extend_all(later))
        finally:
            connection.close()

    threads = [threading.Thread(target=run) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [0, 0, 30]
    slots = list(StudioClass.objects.values_list("slot_date", flat=True))
    assert len(slots) == len(set(slots)) == 57 + 30
