"""Analytics, the Violations page and a customer report count the same
violations for the same period.

All three group detections with one rule (incidents.GroupingRule): same
camera and specific type, each within 5 minutes of the previous, at most 60
minutes long, never across a shift day. The data below has runs that cross
the 07:00 shift-day start, exceed the 60-minute cap, mix statuses, and span
two cameras and two types.
"""

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.api.v1.analytics import get_analytics_summary, get_devices_status
from app.api.v1.violations import list_incidents
from app.core.project_scope import resolve_scope
from app.models import Device, Violation, ViolationStatus, ViolationType
from app.models.app_setting import SHIFT_SCHEDULE_KEY, AppSetting
from app.services.report.data import load_report

pytestmark = pytest.mark.skipif(
    not os.environ.get("PROJECT_TEST_DATABASE_URL"),
    reason="PROJECT_TEST_DATABASE_URL not set",
)

IST = timezone(timedelta(hours=5, minutes=30))
START = datetime(2026, 12, 5, 7, 0, tzinfo=IST)  # two whole shift days
END = datetime(2026, 12, 7, 7, 0, tzinfo=IST)
O, R, D = ViolationStatus.OPEN, ViolationStatus.REVIEWED, ViolationStatus.DISMISSED


def _runs():
    """(camera index, type_detail, start, count, step minutes, statuses cycle)."""
    return [
        (0, "no_hardhat", datetime(2026, 12, 5, 9, 0, tzinfo=IST), 10, 1, [O]),       # one violation
        (0, "no_hardhat", datetime(2026, 12, 5, 9, 30, tzinfo=IST), 3, 2, [O, D]),    # gap > 5: another
        (0, "missing_gloves", datetime(2026, 12, 5, 9, 1, tzinfo=IST), 4, 1, [R]),    # other type
        (1, "no_hardhat", datetime(2026, 12, 5, 12, 0, tzinfo=IST), 40, 3, [O]),      # 117 min: cap cuts
        (1, "no_hardhat", datetime(2026, 12, 6, 6, 50, tzinfo=IST), 11, 2, [O, R]),   # crosses 07:00
        (0, "missing_gloves", datetime(2026, 12, 6, 20, 0, tzinfo=IST), 5, 4, [D]),   # all dismissed
        (0, "no_hardhat", datetime(2026, 12, 7, 1, 0, tzinfo=IST), 6, 5, [O, O, D]),  # night shift
    ]


async def _seed(db, *, with_dismissed: bool):
    db.add(AppSetting(key=SHIFT_SCHEDULE_KEY, value={
        "mode": "shifts", "timezone": "Asia/Kolkata",
        "shifts": [{"name": "Day", "start": "07:00", "end": "19:00"},
                   {"name": "Night", "start": "19:00", "end": "07:00"}],
    }))
    cams = [Device(vas_device_id=f"vas-{uuid.uuid4()}", name=f"CAM{i}", is_active=True, enabled=True)
            for i in range(2)]
    db.add_all(cams)
    await db.flush()
    for cam, detail, t0, n, step, statuses in _runs():
        for k in range(n):
            st = statuses[k % len(statuses)]
            if st == D and not with_dismissed:
                st = O
            db.add(Violation(
                device_id=cams[cam].id, type=ViolationType.PPE_VIOLATION, type_detail=detail,
                status=st, confidence=0.9, timestamp=t0 + timedelta(minutes=k * step, seconds=7),
                camera_name=cams[cam].name, model_id="ppe", model_version="1",
            ))
    await db.commit()


async def _page(db, statuses=None):
    return await list_incidents(
        db, violation_status=statuses, camera_id=None, since=START, until=END - timedelta(microseconds=1),
        violation_type=None, type_detail=None, severity=None, area=None, confidence=None, limit=200, offset=0,
    )


async def _analytics(db):
    scope = await resolve_scope(db, "/api/v1/analytics/summary", None)
    return await get_analytics_summary(db, scope, from_time=START, to_time=END, granularity="day")


async def test_same_count_everywhere_without_dismissals(db) -> None:
    await _seed(db, with_dismissed=False)
    page = await _page(db)
    analytics = await _analytics(db)
    report = await load_report(db, start=START, end=END)

    # 10/1 + 3/2 + 4/1 + 40x3min (cap: 2) + crossing 07:00 (2) + 5x4min + 6x5min -> 9
    assert page.total == analytics.totals.violations_total == report.current.incidents == 9
    assert page.violations_total == analytics.totals.detections_total == 79
    # Per-day figures add up to the same total in Analytics.
    assert sum(b.total for b in analytics.time_series) == 9
    assert [b.total for b in analytics.time_series] == [6, 3]
    # Camera Performance agrees too.
    scope = await resolve_scope(db, "/api/v1/analytics/devices/status", None)
    devices = await get_devices_status(db, scope, from_time=START, to_time=END)
    assert devices.summary.total_violations == 9


async def test_same_count_with_mixed_statuses(db) -> None:
    await _seed(db, with_dismissed=True)
    analytics = await _analytics(db)

    # All statuses: Analytics total == the page with no status filter.
    assert analytics.totals.violations_total == (await _page(db)).total
    # Each status: Analytics == the page filtered to that status.
    for status, value in [(O, analytics.totals.violations_open), (R, analytics.totals.violations_reviewed),
                          (D, analytics.totals.violations_dismissed)]:
        assert value == (await _page(db, [status])).total, status
    # The report counts all but dismissed: == the page without Dismissed.
    report = await load_report(db, start=START, end=END)
    assert report.current.incidents == (await _page(db, [O, R, ViolationStatus.RESOLVED])).total
