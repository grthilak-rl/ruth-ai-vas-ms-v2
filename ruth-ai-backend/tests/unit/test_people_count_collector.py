"""People count history, without a database: collector, granularity, report section.

The collector keeps one minute per camera and count model in memory and
queues it when the minute rolls over; nothing is written per frame. DB
behaviour (upserts, rollup, purge, aggregation, endpoint) is in
tests/projects/test_people_count_history.py.
"""

import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.api.v1.analytics import people_count_granularity
from app.services import inference_loop as loop_mod
from app.services import people_count as pc
from app.services.report.data import AreaOccupancy, CameraOccupancy, OccupancyShift, build_occupancy
from app.services.report.pdf import render_pdf
from app.services.shift_schedule import ShiftDefinition, ShiftSchedule

T0 = datetime(2026, 12, 8, 4, 30, 0, tzinfo=timezone.utc)  # 10:00 IST
CAM = uuid.uuid4()
SCHEDULE = ShiftSchedule(
    mode="shifts",
    timezone="Asia/Kolkata",
    shifts=[
        ShiftDefinition(name="Shift 1", start="07:00", end="19:00"),
        ShiftDefinition(name="Shift 2", start="19:00", end="07:00"),
    ],
)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


class FakeWriter:
    """Stands in for write_minutes; can fail on demand."""

    def __init__(self, monkeypatch):
        self.batches: list[list[pc.MinuteRow]] = []
        self.fail = False
        monkeypatch.setattr(pc, "write_minutes", self)

    async def __call__(self, db, rows, schedule=None):
        if self.fail:
            raise RuntimeError("db down")
        self.batches.append(list(rows))
        return len(rows)

    @property
    def rows(self):
        return [r for b in self.batches for r in b]


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def commit(self):
        pass


@pytest.fixture
def writer(monkeypatch):
    return FakeWriter(monkeypatch)


@pytest.fixture
def collector():
    return pc.PeopleCountCollector(session_factory=FakeSession)


# --------------------------------------------------------------------------
# Collecting
# --------------------------------------------------------------------------


def test_a_minute_is_kept_in_memory_until_it_rolls_over(collector):
    for i, n in enumerate([2, 5, 3, 4]):
        collector.observe(CAM, "people_count", {"count": n}, now=at(i * 10))
    assert collector.pending == 0  # nothing queued, let alone written, per frame
    collector.observe(CAM, "people_count", {"count": 1}, now=at(61))  # next minute
    assert collector.pending == 1
    row = collector._pending[0]
    assert (row.minute_start, row.max_count, row.samples) == (T0, 5, 4)
    assert row.avg_count == pytest.approx(3.5)


@pytest.mark.parametrize("result", [
    {"violation_detected": False},  # an ordinary model: no count
    {"count": None},
    {"count": True},  # bool is an int in Python; not a count
    {"count": -1},
    {"count": 2.5},
    None,
    "7",
])
def test_results_without_a_count_are_ignored(collector, result):
    collector.observe(CAM, "ppe", result, now=T0)
    assert collector._open == {}


def test_zero_is_a_count(collector):
    collector.observe(CAM, "people_count", {"count": 0}, now=T0)
    collector.finish_all()
    assert collector._pending[0].max_count == 0 and collector._pending[0].samples == 1


def test_each_camera_and_model_has_its_own_minute(collector):
    other = uuid.uuid4()
    collector.observe(CAM, "people_count", {"count": 3}, now=T0)
    collector.observe(other, "people_count", {"count": 9}, now=T0)
    collector.observe(CAM, "crowd_count", {"count": 1}, now=T0)
    assert len(collector._open) == 3


async def test_flush_writes_ended_minutes_of_a_camera_that_stopped(collector, writer):
    collector.observe(CAM, "people_count", {"count": 4}, now=at(5))
    assert await collector.flush(now=at(30)) == 0  # minute still running
    assert await collector.flush(now=at(65)) == 1  # ended; no further result needed
    assert writer.rows[0].max_count == 4
    assert collector._open == {} and collector.pending == 0


async def test_a_failed_write_keeps_the_rows_for_the_next_flush(collector, writer):
    collector.observe(CAM, "people_count", {"count": 4}, now=at(5))
    writer.fail = True
    assert await collector.flush(now=at(65)) == 0
    assert collector.pending == 1
    writer.fail = False
    assert await collector.flush(now=at(70)) == 1
    assert collector.pending == 0 and len(writer.rows) == 1


async def test_buffer_is_bounded_while_the_db_is_down(collector, writer, monkeypatch):
    monkeypatch.setattr(collector, "MAX_PENDING", 3)
    writer.fail = True
    for minute in range(5):
        collector.observe(CAM, "people_count", {"count": minute}, now=at(60 * minute))
    await collector.flush(now=at(60 * 6))
    assert collector.pending == 3
    assert [r.max_count for r in collector._pending] == [2, 3, 4]  # oldest dropped


async def test_stop_writes_the_minute_in_progress(collector, writer):
    collector.start()
    collector.observe(CAM, "people_count", {"count": 6}, now=datetime.now(timezone.utc))
    await collector.stop()
    assert len(writer.rows) == 1 and writer.rows[0].max_count == 6
    assert collector._task is None


def test_duplicate_minutes_in_one_batch_are_merged():
    a = pc.MinuteRow(CAM, "people_count", T0, max_count=3, count_sum=6, samples=3)
    b = pc.MinuteRow(CAM, "people_count", T0, max_count=5, count_sum=5, samples=1)
    (m,) = pc._merge_duplicates([a, b])
    assert (m.max_count, m.count_sum, m.samples) == (5, 11, 4)


def test_local_hour_start_follows_the_site_clock():
    # 10:59 IST is 05:29 UTC; its hour starts 10:00 IST = 04:30 UTC.
    assert pc.local_hour_start(at(29 * 60 + 59), SCHEDULE.tzinfo) == T0


# --------------------------------------------------------------------------
# The inference loop feeds it
# --------------------------------------------------------------------------


class Recorder:
    def __init__(self):
        self.calls = []

    def observe(self, device_id, model_id, result, now=None):
        self.calls.append((device_id, model_id, result))


def test_published_results_go_to_the_collector(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(loop_mod, "people_count_collector", rec)
    loop = loop_mod.InferenceLoopService.__new__(loop_mod.InferenceLoopService)
    loop._latest_model_detections, loop._latest_detections = {}, {}
    result = {"violation_detected": False, "count": 3}
    assert loop._publish_model_result(CAM, "people_count", False, {"status": "success", "result": result})
    assert rec.calls == [(CAM, "people_count", result)]
    # A failed inference is not a count of zero: nothing is observed.
    assert not loop._publish_model_result(CAM, "people_count", False, {"status": "error"})
    assert len(rec.calls) == 1


# --------------------------------------------------------------------------
# Endpoint granularity
# --------------------------------------------------------------------------


@pytest.mark.parametrize("asked, source, days, used", [
    ("minute", pc.SOURCE_MINUTES, 1, "minute"),
    ("minute", pc.SOURCE_MINUTES, 3, "hour"),
    ("minute", pc.SOURCE_HOURS, 1, "hour"),  # the rollup has no minutes
    ("hour", pc.SOURCE_MINUTES, 30, "hour"),
    ("hour", pc.SOURCE_HOURS, 200, "day"),
    ("day", pc.SOURCE_HOURS, 700, "day"),
])
def test_long_ranges_fall_back_to_coarser_buckets(asked, source, days, used):
    assert people_count_granularity(asked, source, timedelta(days=days)) == used


def test_source_is_minutes_inside_retention_only():
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    assert pc.source_for(now - timedelta(days=89), now) == pc.SOURCE_MINUTES
    assert pc.source_for(now - timedelta(days=91), now) == pc.SOURCE_HOURS


# --------------------------------------------------------------------------
# Report: Occupancy section
# --------------------------------------------------------------------------


def agg(key, mx, when, avg, **kw):
    return {"key": key, "name": kw.pop("name", key), "area": kw.pop("area", key),
            "max_count": mx, "peak_at": when, "avg_count": avg, "samples": 100, "units": 10, **kw}


def test_role_labels():
    assert (pc.role_label("IN"), pc.role_label(" out "), pc.role_label(None), pc.role_label("X")) == (
        "Inside", "At entrance", None, None,
    )


def test_camera_labels_name_each_camera_in_its_manway():
    rows = [
        {"key": "MW01|a", "area": "MW01", "in_out": "IN", "name": "75130"},
        {"key": "MW01|b", "area": "MW01", "in_out": "OUT", "name": "75098"},
        {"key": "MW02|c", "area": "MW02", "in_out": "IN", "name": "75107"},
        {"key": "MW02|d", "area": "MW02", "in_out": "IN", "name": "75111"},  # two INs: names added
        {"key": "MW03|e", "area": "MW03", "in_out": None, "name": "GATE"},  # no role: its name
    ]
    assert pc.camera_labels(rows) == {
        "MW01|a": "Inside", "MW01|b": "At entrance",
        "MW02|c": "Inside (75107)", "MW02|d": "Inside (75111)",
        "MW03|e": "GATE",
    }


def cam_row(cam, area, in_out, mx, when, avg, **kw):
    return {"key": f"{area}|{cam}", "device": cam, "name": cam, "area": area, "in_out": in_out,
            "max_count": mx, "peak_at": when, "avg_count": avg, "samples": 100, "units": 10, **kw}


def test_build_occupancy_keeps_each_manway_camera_apart():
    totals = [
        cam_row("MW01_OUT", "MW01", "OUT", 7, at(3600), 2.5),
        cam_row("MW01_IN", "MW01", "IN", 4, at(7200), 1.5),
        cam_row("MW02_IN", "MW02", "IN", 3, at(0), 1.0),
    ]
    by_shift = [
        cam_row("MW01_OUT", "MW01", "OUT", 4, at(7200), 2.0, shift="Shift 2"),
        cam_row("MW01_OUT", "MW01", "OUT", 7, at(3600), 3.0, shift="Shift 1"),
        cam_row("MW01_IN", "MW01", "IN", 4, at(7200), 1.5, shift="Shift 1"),
        cam_row("MW02_IN", "MW02", "IN", 3, at(0), 1.0, shift="Old shift"),  # not in today's schedule
    ]
    out = build_occupancy(totals, by_shift, SCHEDULE)
    assert [a.name for a in out] == ["MW01", "MW02"]
    inside, entrance = out[0].cameras  # Inside first; never one number for the manway
    assert (inside.label, inside.camera_name, inside.peak, inside.average) == ("Inside", "MW01_IN", 4, 1.5)
    assert (entrance.label, entrance.peak, entrance.average) == ("At entrance", 7, 2.5)
    assert entrance.peak_at.utcoffset() == timedelta(hours=5, minutes=30)  # local time
    assert [(s.name, s.hours_label, s.peak) for s in entrance.shifts] == [
        ("Shift 1", "07:00–19:00", 7), ("Shift 2", "19:00–07:00", 4),
    ]
    # A manway with one counting camera shows just that one.
    assert [(c.label, c.shifts) for c in out[1].cameras] == [("Inside", [])]


def test_build_occupancy_without_shifts_has_no_shift_rows():
    continuous = ShiftSchedule(mode="continuous", timezone="Asia/Kolkata", shifts=[])
    out = build_occupancy(
        [cam_row("C", "MW01", "IN", 2, at(0), 1.0)],
        [cam_row("C", "MW01", "IN", 2, at(0), 1.0, shift="Continuous")],
        continuous,
    )
    assert out[0].cameras[0].shifts == []


def _pages(pdf: bytes) -> int:
    return len(re.findall(rb"/Type /Page\b(?!s)", pdf))


def test_occupancy_section_only_when_there_is_count_data():
    from datetime import date

    from app.services.report.branding import ReportBranding
    from app.services.report.data import PRESET_WEEKLY, build_report, preset_range
    from app.services.violation_labels import ViolationLabeler

    start, end = preset_range(PRESET_WEEKLY, date(2026, 12, 7), SCHEDULE)
    r = build_report(
        rows=[], cameras={}, labeler=ViolationLabeler({}), schedule=SCHEDULE,
        branding=ReportBranding(customer_name="ACME"), project_name="Turnaround",
        start=start, end=end, preset=PRESET_WEEKLY, now=end + timedelta(days=1),
    )
    without = render_pdf(r)
    tz = r.tz
    when = at(3600).astimezone(tz)
    r.occupancy = [
        AreaOccupancy("MW01", [
            CameraOccupancy("Inside", "MW01_IN", 4, when, 1.5, [OccupancyShift("Shift 1", "07:00–19:00", 4, when, 1.5)]),
            CameraOccupancy("At entrance", "MW01_OUT", 7, when, 2.5, [
                OccupancyShift("Shift 1", "07:00–19:00", 7, when, 3.0),
                OccupancyShift("Shift 2", "19:00–07:00", 4, when, 2.0),
            ]),
        ]),
        AreaOccupancy("MW02", [CameraOccupancy("Inside", "MW02_IN", 3, at(0).astimezone(tz), 1.0)]),
    ]
    with_occupancy = render_pdf(r)
    assert with_occupancy.startswith(b"%PDF")
    assert _pages(with_occupancy) == _pages(without) + 1
