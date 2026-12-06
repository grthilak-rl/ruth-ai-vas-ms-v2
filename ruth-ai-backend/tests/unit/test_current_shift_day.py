"""GET /shifts/current carries the shift day: the first shift's start in the
site time zone (midnight without shifts), exactly as report days."""

from datetime import datetime, timedelta, timezone

from app.api.v1.shifts import _to_current_shift_response
from app.services.shift_schedule import ShiftSchedule, resolve_current_shift

IST = timezone(timedelta(hours=5, minutes=30))


def _schedule(shifts):
    return ShiftSchedule.model_validate(
        {"mode": "shifts" if shifts else "continuous", "timezone": "Asia/Kolkata", "shifts": shifts}
    )


def _day(schedule, now):
    resp = _to_current_shift_response(resolve_current_shift(schedule, now), now, schedule)
    return resp.day_start, resp.day_start_at


TWO = [{"name": "Day", "start": "07:00", "end": "19:00"}, {"name": "Night", "start": "19:00", "end": "07:00"}]
THREE = [
    {"name": "A", "start": "06:00", "end": "14:00"},
    {"name": "B", "start": "14:00", "end": "22:00"},
    {"name": "C", "start": "22:00", "end": "06:00"},
]


def test_two_twelve_hour_shifts():
    assert _day(_schedule(TWO), datetime(2026, 12, 6, 21, 20, tzinfo=IST)) == (
        "07:00", datetime(2026, 12, 6, 7, 0, tzinfo=IST))
    # 02:00 is still the previous shift day.
    assert _day(_schedule(TWO), datetime(2026, 12, 7, 2, 0, tzinfo=IST)) == (
        "07:00", datetime(2026, 12, 6, 7, 0, tzinfo=IST))
    # The rollover instant starts the new day.
    assert _day(_schedule(TWO), datetime(2026, 12, 7, 7, 0, tzinfo=IST))[1] == datetime(2026, 12, 7, 7, 0, tzinfo=IST)


def test_three_eight_hour_shifts():
    assert _day(_schedule(THREE), datetime(2026, 12, 7, 5, 59, tzinfo=IST)) == (
        "06:00", datetime(2026, 12, 6, 6, 0, tzinfo=IST))
    assert _day(_schedule(THREE), datetime(2026, 12, 7, 6, 0, tzinfo=IST))[1] == datetime(2026, 12, 7, 6, 0, tzinfo=IST)


def test_continuous_is_midnight():
    assert _day(_schedule([]), datetime(2026, 12, 7, 2, 0, tzinfo=IST)) == (
        "00:00", datetime(2026, 12, 7, 0, 0, tzinfo=IST))


def test_without_a_schedule_the_fields_are_absent():
    s = _schedule(TWO)
    now = datetime(2026, 12, 6, 21, 20, tzinfo=IST)
    resp = _to_current_shift_response(resolve_current_shift(s, now), now)
    assert resp.day_start is None and resp.day_start_at is None
