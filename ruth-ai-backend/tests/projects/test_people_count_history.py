"""People count history on Postgres: write, roll up, purge, aggregate, serve, report.

Site: Asia/Kolkata, Shift 1 07:00-19:00, Shift 2 19:00-07:00 (shift days start
07:00). Manway MW01 has an IN and an OUT camera, MW02 one camera, and a
fourth camera runs no count model at all.

Times are built two days back from now, so the minute table (90-day
retention) serves the endpoint whenever the suite runs.
"""

import os
import uuid
from datetime import datetime, time, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.v1.analytics import get_people_count
from app.core.project_scope import ProjectScope, scope_session
from app.models import Device, PeopleCountHour, PeopleCountMinute, Project
from app.models.app_setting import SHIFT_SCHEDULE_KEY, AppSetting
from app.services import people_count as pc
from app.services.report.data import load_occupancy
from app.services.shift_schedule import ShiftSchedule

pytestmark = pytest.mark.skipif(
    not os.environ.get("PROJECT_TEST_DATABASE_URL"),
    reason="PROJECT_TEST_DATABASE_URL not set",
)

IST = timezone(timedelta(hours=5, minutes=30))
DAY = (datetime.now(IST) - timedelta(days=2)).date()
SHIFTS = [
    {"name": "Shift 1", "start": "07:00", "end": "19:00"},
    {"name": "Shift 2", "start": "19:00", "end": "07:00"},
]
SCHEDULE = ShiftSchedule(mode="shifts", timezone="Asia/Kolkata", shifts=SHIFTS)


def ist(hh: int, mm: int = 0, day_offset: int = 0) -> datetime:
    return datetime.combine(DAY + timedelta(days=day_offset), time(hh, mm), tzinfo=IST).astimezone(timezone.utc)


def minute(device, t, mx, avg=None, samples=120, model="people_count"):
    return pc.MinuteRow(device.id, model, t, max_count=mx, count_sum=round((avg if avg is not None else mx) * samples), samples=samples)


async def _site(db):
    db.add(AppSetting(key=SHIFT_SCHEDULE_KEY, value={"mode": "shifts", "timezone": "Asia/Kolkata", "shifts": SHIFTS}))
    cams = {}
    for name, manway, in_out in [
        ("MW01_IN", "MW01", "IN"), ("MW01_OUT", "MW01", "OUT"), ("MW02_IN", "MW02", "IN"), ("GATE", "MW03", None),
    ]:
        cams[name] = Device(
            vas_device_id=f"vas-{uuid.uuid4()}", name=name, display_name=f"{name} cam",
            manway=manway, in_out=in_out, is_active=True, enabled=True,
        )
        db.add(cams[name])
    await db.commit()
    return cams


async def _project(db) -> Project:
    return (await db.execute(select(Project))).scalars().one()


async def _seed_counts(db, cams):
    """MW01: IN sees 3 and OUT sees 5 at 18:58 (Shift 1); OUT 2 at 19:05 and
    6 at 06:30 next morning (both Shift 2, same shift day). MW02: 1 at 10:00."""
    rows = [
        minute(cams["MW01_IN"], ist(18, 58), 3, avg=2.0),
        minute(cams["MW01_OUT"], ist(18, 58), 5, avg=4.0),
        minute(cams["MW01_OUT"], ist(19, 5), 2, avg=1.0),
        minute(cams["MW01_OUT"], ist(6, 30, day_offset=1), 6, avg=3.0),
        minute(cams["MW02_IN"], ist(10, 0), 1, avg=0.5),
    ]
    assert await pc.write_minutes(db, rows) == 5
    await db.commit()


# --------------------------------------------------------------------------
# Writing and the hourly rollup
# --------------------------------------------------------------------------


async def test_minutes_are_stamped_and_rolled_up_into_local_hours(db):
    cams = await _site(db)
    cam = cams["MW01_IN"]
    await pc.write_minutes(db, [
        minute(cam, ist(10, 0), 2, avg=1.5),
        minute(cam, ist(10, 1), 4, avg=2.5),
        minute(cam, ist(10, 59), 3, avg=2.0),
        minute(cam, ist(11, 0), 1, avg=1.0),
    ])
    await db.commit()

    m = (await db.execute(select(PeopleCountMinute).where(PeopleCountMinute.minute_start == ist(10, 1)))).scalar_one()
    assert (m.max_count, m.avg_count, m.samples) == (4, 2.5, 120)
    assert (m.area, m.in_out, m.camera_name) == ("MW01", "IN", "MW01_IN cam")  # stamped from the device (no VAS here)
    assert m.project_id == (await _project(db)).id  # tagged like violations

    hours = (await db.execute(select(PeopleCountHour).order_by(PeopleCountHour.hour_start))).scalars().all()
    assert [h.hour_start for h in hours] == [ist(10), ist(11)]  # 10:00 IST = 04:30 UTC
    h = hours[0]
    assert (h.max_count, h.max_at, h.minutes, h.samples, h.in_out) == (4, ist(10, 1), 3, 360, "IN")
    assert h.avg_sum / h.minutes == pytest.approx(2.0)


async def test_a_minute_split_by_a_restart_is_merged(db):
    cams = await _site(db)
    cam = cams["MW01_IN"]
    await pc.write_minutes(db, [minute(cam, ist(10, 1), 2, avg=2.0, samples=60)])
    await db.commit()
    await pc.write_minutes(db, [minute(cam, ist(10, 1), 6, avg=4.0, samples=60)])
    await db.commit()
    (m,) = (await db.execute(select(PeopleCountMinute))).scalars().all()
    assert (m.max_count, m.samples) == (6, 120)
    assert m.avg_count == pytest.approx(3.0)
    (h,) = (await db.execute(select(PeopleCountHour))).scalars().all()
    assert (h.max_count, h.max_at) == (6, ist(10, 1))


async def test_rows_of_a_deleted_camera_are_dropped(db):
    await _site(db)
    ghost = pc.MinuteRow(uuid.uuid4(), "people_count", ist(10), 3, 3, 1)
    assert await pc.write_minutes(db, [ghost]) == 0


async def test_collector_writes_one_row_per_minute(engine, db):
    cams = await _site(db)
    collector = pc.PeopleCountCollector(session_factory=async_sessionmaker(engine, expire_on_commit=False))
    cam = cams["MW02_IN"]
    for second in range(0, 60, 2):  # 0.5 fps: 30 results in the minute
        collector.observe(cam.id, "people_count", {"count": 1 + second % 3}, now=ist(9, 0) + timedelta(seconds=second))
    collector.observe(cam.id, "people_count", {"count": 0}, now=ist(9, 1))
    assert await collector.flush(now=ist(9, 1) + timedelta(seconds=5)) == 1
    (m,) = (await db.execute(select(PeopleCountMinute))).scalars().all()
    assert (m.minute_start, m.max_count, m.samples) == (ist(9, 0), 3, 30)


# --------------------------------------------------------------------------
# Retention
# --------------------------------------------------------------------------


async def test_purge_keeps_90_days_of_minutes_and_2_years_of_hours(db):
    cams = await _site(db)
    cam = cams["MW01_IN"]
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    for days in (91, 89):
        db.add(PeopleCountMinute(device_id=cam.id, model_id="people_count", minute_start=now - timedelta(days=days),
                                 max_count=1, avg_count=1.0, samples=1, camera_name="c"))
    for days in (731, 729):
        db.add(PeopleCountHour(device_id=cam.id, model_id="people_count", hour_start=now - timedelta(days=days),
                               max_count=1, max_at=now - timedelta(days=days), avg_sum=1.0, minutes=1, samples=1,
                               camera_name="c"))
    await db.commit()
    assert await pc.purge(db, now=now) == {"minutes": 1, "hours": 1}
    await db.commit()
    left_m = (await db.execute(select(PeopleCountMinute.minute_start))).scalars().all()
    left_h = (await db.execute(select(PeopleCountHour.hour_start))).scalars().all()
    assert left_m == [now - timedelta(days=89)] and left_h == [now - timedelta(days=729)]


# --------------------------------------------------------------------------
# Aggregation on the site clock
# --------------------------------------------------------------------------


def area_key(cam) -> str:
    return f"{cam.manway}|{cam.id}"


@pytest.mark.parametrize("source", [pc.SOURCE_MINUTES, pc.SOURCE_HOURS])
async def test_peak_per_shift_per_manway_keeps_its_cameras_apart(db, source):
    cams = await _site(db)
    await _seed_counts(db, cams)
    rows = await pc.aggregate(
        db, start=ist(7), end=ist(7, day_offset=1), by=pc.BY_SHIFT, group=pc.GROUP_AREA,
        schedule=SCHEDULE, source=source,
    )
    got = {(r["key"], r["shift"]): (r["in_out"], r["shift_day"], r["max_count"], r["peak_at"]) for r in rows}
    # IN's 3 and OUT's 5 at the same minute stay 3 and 5 (never 5 for the
    # manway, nor 8); 06:30 next morning is still this shift day's Shift 2.
    assert got == {
        (area_key(cams["MW01_IN"]), "Shift 1"): ("IN", DAY, 3, ist(18, 58)),
        (area_key(cams["MW01_OUT"]), "Shift 1"): ("OUT", DAY, 5, ist(18, 58)),
        (area_key(cams["MW01_OUT"]), "Shift 2"): ("OUT", DAY, 6, ist(6, 30, day_offset=1)),
        (area_key(cams["MW02_IN"]), "Shift 1"): ("IN", DAY, 1, ist(10, 0)),
    }


async def test_hour_and_day_buckets_are_local(db):
    cams = await _site(db)
    await _seed_counts(db, cams)
    f = pc.CountFilter(device_ids=(cams["MW01_OUT"].id,))
    hours = await pc.aggregate(db, start=ist(7), end=ist(7, day_offset=1), by=pc.BY_HOUR,
                               group=pc.GROUP_CAMERA, schedule=SCHEDULE, f=f)
    assert [(r["bucket"], r["max_count"]) for r in hours] == [(ist(18), 5), (ist(19), 2), (ist(6, day_offset=1), 6)]
    days = await pc.aggregate(db, start=ist(7), end=ist(7, day_offset=1), by=pc.BY_DAY,
                              group=pc.GROUP_CAMERA, schedule=SCHEDULE, f=f)
    assert [(r["bucket"], r["max_count"], r["name"], r["area"]) for r in days] == [(ist(7), 6, "MW01_OUT cam", "MW01")]
    assert days[0]["avg_count"] == pytest.approx((4.0 + 1.0 + 3.0) / 3)


async def test_area_filter(db):
    cams = await _site(db)
    await _seed_counts(db, cams)
    rows = await pc.aggregate(db, start=ist(7), end=ist(7, day_offset=1), by=pc.BY_ALL, group=pc.GROUP_CAMERA,
                              schedule=SCHEDULE, f=pc.CountFilter(area="MW02"))
    assert [r["name"] for r in rows] == ["MW02_IN cam"]


# --------------------------------------------------------------------------
# GET /analytics/people-count
# --------------------------------------------------------------------------


def _call(db, project, **kw):
    args = dict(from_time=ist(7), to_time=ist(7, day_offset=1), granularity="hour", group="camera",
                camera_id=None, area=None, model_id="people_count")
    args.update(kw)
    return get_people_count(db, ProjectScope(project=project, is_current=True), **args)


async def test_endpoint_series_shift_peaks_and_no_data(db):
    cams = await _site(db)
    await _seed_counts(db, cams)
    project = await _project(db)

    r = await _call(db, project, group="area")
    assert (r.granularity, r.source, r.timezone) == ("hour", "minutes", "Asia/Kolkata")
    by_label = {s.label: s for s in r.series}
    # Per manway, each camera on its own; MW02 has one camera, shown alone.
    assert [s.label for s in r.series] == ["MW01 · Inside", "MW01 · At entrance", "MW02 · Inside"]
    inside, entrance = by_label["MW01 · Inside"], by_label["MW01 · At entrance"]
    assert (inside.role, inside.in_out, inside.area, inside.camera_name, inside.camera_id) == (
        "Inside", "IN", "MW01", "MW01_IN cam", str(cams["MW01_IN"].id),
    )
    assert (entrance.role, entrance.key) == ("At entrance", area_key(cams["MW01_OUT"]))
    assert [(p.bucket, p.max_count) for p in inside.points] == [(ist(18), 3)]
    assert [(p.bucket, p.max_count) for p in entrance.points] == [
        (ist(18), 5), (ist(19), 2), (ist(6, day_offset=1), 6),
    ]
    assert [(p.label, p.shift, p.max_count) for p in r.shift_peaks] == [
        ("MW01 · At entrance", "Shift 2", 6),
        ("MW01 · At entrance", "Shift 1", 5), ("MW01 · Inside", "Shift 1", 3), ("MW02 · Inside", "Shift 1", 1),
    ]
    sp = r.shift_peaks[0]
    assert (sp.shift_day, sp.shift_start, sp.shift_end) == (DAY.isoformat(), ist(19), ist(7, day_offset=1))
    # The camera without people_count is "no count data", never a zero series.
    assert [c.camera_name for c in r.no_data] == ["GATE cam"]


async def test_endpoint_camera_filter_and_minute_fallback(db):
    cams = await _site(db)
    await _seed_counts(db, cams)
    project = await _project(db)
    r = await _call(db, project, camera_id=[cams["MW01_IN"].id, cams["GATE"].id], granularity="minute",
                    from_time=ist(7) - timedelta(days=2))
    assert r.granularity == "hour"  # 3 days of minutes is too many points
    assert [s.label for s in r.series] == ["MW01_IN cam"]
    assert (r.series[0].camera_id, r.series[0].role) == (str(cams["MW01_IN"].id), "Inside")
    assert [c.camera_name for c in r.no_data] == ["GATE cam"]


async def test_endpoint_only_reads_the_viewed_project(db):
    cams = await _site(db)
    await _seed_counts(db, cams)
    current = await _project(db)
    past = Project(name="Past", slug="past", state="ended", started_at=ist(0) - timedelta(days=20),
                   started_by="t", ended_at=ist(0) - timedelta(days=10), ended_by="t")
    db.add(past)
    await db.flush()
    db.add(PeopleCountMinute(device_id=cams["GATE"].id, model_id="people_count", minute_start=ist(12),
                             max_count=40, avg_count=40.0, samples=1, area="MW03", camera_name="GATE cam",
                             project_id=past.id))
    await db.commit()
    scope_session(db, current.id)  # as get_db does for the request
    r = await _call(db, current, group="area")
    assert "MW03" not in {s.area for s in r.series}
    scope_session(db, past.id)
    r = await _call(db, past, group="area")
    # No role stamped: labelled by the camera's name.
    assert [(s.label, s.points[0].max_count) for s in r.series] == [("MW03 · GATE cam", 40)]
    scope_session(db, None)


async def test_endpoint_with_no_count_data_lists_every_camera(db):
    await _site(db)
    r = await _call(db, await _project(db))
    assert r.series == [] and r.shift_peaks == []
    assert len(r.no_data) == 4


# --------------------------------------------------------------------------
# Report: Occupancy
# --------------------------------------------------------------------------


async def test_report_occupancy_per_manway(db):
    cams = await _site(db)
    await _seed_counts(db, cams)
    project = await _project(db)
    occ = await load_occupancy(db, project, ist(7), ist(7, day_offset=1), SCHEDULE)
    # Each camera on its own, Inside first; MW02's single camera alone.
    assert [(a.name, [(c.label, c.camera_name, c.peak) for c in a.cameras]) for a in occ] == [
        ("MW01", [("Inside", "MW01_IN cam", 3), ("At entrance", "MW01_OUT cam", 6)]),
        ("MW02", [("Inside", "MW02_IN cam", 1)]),
    ]
    inside, entrance = occ[0].cameras
    assert (inside.peak_at, entrance.peak_at) == (ist(18, 58), ist(6, 30, day_offset=1))
    assert inside.average == pytest.approx(2.0)
    assert [(s.name, s.peak) for s in inside.shifts] == [("Shift 1", 3)]
    assert [(s.name, s.peak) for s in entrance.shifts] == [("Shift 1", 5), ("Shift 2", 6)]


async def test_report_occupancy_is_empty_without_count_data(db):
    await _site(db)
    assert await load_occupancy(db, await _project(db), ist(7), ist(7, day_offset=1), SCHEDULE) == []
