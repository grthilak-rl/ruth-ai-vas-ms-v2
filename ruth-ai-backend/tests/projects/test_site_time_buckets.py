"""Violations page status counts, and analytics buckets in the site time zone.

- GET /violations/incidents returns ``status_counts``: violations per status
  under every filter but status, so the page can say how many the Open filter
  hides ("N more in this period were reviewed/dismissed").
- Analytics time buckets follow the site's wall clock (the shift schedule's
  time zone), not the database session's UTC: a day bucket is a shift day
  (from the first shift's start, as report days are; midnight without
  shifts), an hour bucket the local hour (IST is UTC+5:30).

The endpoint functions are called directly with the test session.
"""

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.api.v1.analytics import _get_time_series, get_violations_trends
from app.api.v1.violations import list_incidents
from app.models import Device, Violation, ViolationStatus, ViolationType
from app.models.app_setting import SHIFT_SCHEDULE_KEY, AppSetting

pytestmark = pytest.mark.skipif(
    not os.environ.get("PROJECT_TEST_DATABASE_URL"),
    reason="PROJECT_TEST_DATABASE_URL not set",
)

IST = timezone(timedelta(hours=5, minutes=30))
# 6 Dec, IST: 03:45 is still 5 Dec in UTC.
EARLY = datetime(2026, 12, 6, 3, 45, tzinfo=IST)
MORNING = datetime(2026, 12, 6, 10, 0, tzinfo=IST)
AFTERNOON = datetime(2026, 12, 6, 15, 41, tzinfo=IST)


TWO_SHIFTS = [
    {"name": "Shift 1", "start": "07:00", "end": "19:00"},
    {"name": "Shift 2", "start": "19:00", "end": "07:00"},
]
THREE_SHIFTS = [
    {"name": "A", "start": "06:00", "end": "14:00"},
    {"name": "B", "start": "14:00", "end": "22:00"},
    {"name": "C", "start": "22:00", "end": "06:00"},
]


async def _setup(db, *, schedule_tz: str = "Asia/Kolkata", shifts=TWO_SHIFTS):
    db.add(AppSetting(
        key=SHIFT_SCHEDULE_KEY,
        value={"mode": "shifts" if shifts else "continuous", "timezone": schedule_tz, "shifts": shifts},
    ))
    device = Device(vas_device_id=f"vas-{uuid.uuid4()}", name="CAM", is_active=True, enabled=True)
    db.add(device)
    await db.flush()
    for when, st in [
        (EARLY, ViolationStatus.DISMISSED),
        (MORNING, ViolationStatus.REVIEWED),
        (MORNING + timedelta(minutes=1), ViolationStatus.DISMISSED),
        (AFTERNOON, ViolationStatus.OPEN),
    ]:
        db.add(Violation(
            device_id=device.id,
            type=ViolationType.PPE_VIOLATION,
            type_detail="no_hardhat",
            status=st,
            confidence=0.9,
            timestamp=when,
            camera_name=device.name,
            model_id="hard_hat",
            model_version="1",
        ))
    await db.commit()
    return device


def _incident_args(**overrides):
    args = dict(
        violation_status=None, camera_id=None, since=None, until=None, violation_type=None,
        type_detail=None, severity=None, area=None, confidence=None, limit=20, offset=0,
    )
    args.update(overrides)
    return args


async def test_status_counts_ignore_the_status_filter(db) -> None:
    await _setup(db)
    since = datetime(2026, 12, 6, 0, 0, tzinfo=IST)

    resp = await list_incidents(db, **_incident_args(violation_status=[ViolationStatus.OPEN], since=since))

    assert resp.violations_total == 1  # only the open one is listed
    assert resp.status_counts == {"open": 1, "reviewed": 1, "dismissed": 2, "resolved": 0}


async def test_status_counts_keep_the_other_filters(db) -> None:
    device = await _setup(db)
    since = datetime(2026, 12, 6, 9, 0, tzinfo=IST)  # drops the 03:45 one

    resp = await list_incidents(db, **_incident_args(violation_status=[ViolationStatus.OPEN], since=since))
    assert resp.status_counts == {"open": 1, "reviewed": 1, "dismissed": 1, "resolved": 0}

    other = await list_incidents(db, **_incident_args(camera_id=uuid.uuid4()))
    assert sum(other.status_counts.values()) == 0
    assert set(other.status_counts) == {"open", "reviewed", "dismissed", "resolved"}

    mine = await list_incidents(db, **_incident_args(camera_id=device.id))
    assert sum(mine.status_counts.values()) == mine.violations_total == 4


async def test_day_buckets_are_shift_days(db) -> None:
    await _setup(db)
    frm, to = EARLY - timedelta(days=1), AFTERNOON + timedelta(hours=1)
    dec5, dec6 = datetime(2026, 12, 5, 7, 0, tzinfo=IST), datetime(2026, 12, 6, 7, 0, tzinfo=IST)

    series = await _get_time_series(db, frm, to, "day")
    # 03:45 IST belongs to the shift day that began at 07:00 the day before.
    assert [(b.bucket, b.total) for b in series] == [(dec5, 1), (dec6, 3)]

    trends = await get_violations_trends(
        db, from_time=frm, to_time=to, granularity="day", camera_id=None, violation_type=None
    )
    assert [(b.bucket, b.total) for b in trends.data] == [(dec5, 1), (dec6, 3)]


async def test_day_buckets_with_three_eight_hour_shifts(db) -> None:
    await _setup(db, shifts=THREE_SHIFTS)
    series = await _get_time_series(db, EARLY - timedelta(days=1), AFTERNOON + timedelta(hours=1), "day")
    assert [(b.bucket, b.total) for b in series] == [
        (datetime(2026, 12, 5, 6, 0, tzinfo=IST), 1),
        (datetime(2026, 12, 6, 6, 0, tzinfo=IST), 3),
    ]


async def test_day_buckets_without_shifts_are_local_days(db) -> None:
    await _setup(db, shifts=[])
    series = await _get_time_series(db, EARLY - timedelta(days=1), AFTERNOON + timedelta(hours=1), "day")
    assert [(b.bucket, b.total) for b in series] == [(datetime(2026, 12, 6, tzinfo=IST), 4)]


async def test_hour_buckets_are_local_hours(db) -> None:
    await _setup(db)
    series = await _get_time_series(db, EARLY - timedelta(hours=1), AFTERNOON + timedelta(hours=1), "hour")
    assert [b.bucket for b in series] == [
        datetime(2026, 12, 6, 3, 0, tzinfo=IST),
        datetime(2026, 12, 6, 10, 0, tzinfo=IST),
        datetime(2026, 12, 6, 15, 0, tzinfo=IST),
    ]


async def test_buckets_follow_the_configured_zone(db) -> None:
    await _setup(db, schedule_tz="UTC")
    series = await _get_time_series(db, EARLY - timedelta(days=1), AFTERNOON + timedelta(hours=1), "day")
    # 07:00 UTC days: 03:45, 10:00 and 10:01 IST are all before 07:00 UTC on 6 Dec.
    assert [(b.bucket, b.total) for b in series] == [
        (datetime(2026, 12, 5, 7, 0, tzinfo=timezone.utc), 3),
        (datetime(2026, 12, 6, 7, 0, tzinfo=timezone.utc), 1),
    ]
