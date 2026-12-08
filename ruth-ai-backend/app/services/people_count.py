"""People count history: collect, store, purge and aggregate.

Count-only store models (people_count) return ``result["count"]`` on every
inference. This module turns that into history without writing per frame:

* :class:`PeopleCountCollector` (``collector``) keeps the current minute's
  max, sum and number of results per camera and count model, in memory.
  When a camera's minute rolls over (its next result is in a new minute, or
  the writer sees the minute has ended because the camera stopped), the
  minute is queued. A background task writes queued minutes every few
  seconds: about one row per camera per minute.
* :func:`write_minutes` upserts the minute rows and folds them into the
  hourly rollup in the same transaction, stamping manway and camera name as
  violations do. Upserts merge, so a minute split by a restart loses nothing.
* :class:`PeopleCountPurger` (``purger``) deletes minutes after 90 days and
  hours after 2 years, once a day.
* :func:`aggregate` is the one reader (Analytics and the customer report):
  max / average / peak time per camera, per minute, hour, shift day or
  shift, on the site's clock. It reads minutes when the period is inside
  minute retention, otherwise the hourly rollup.

A manway's cameras are never combined into one number: per manway, each
camera is its own series, labelled by its role there (:func:`role_label`:
IN is "Inside", OUT is "At entrance").
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Sequence
from uuid import UUID

from sqlalchemy import Date, DateTime, Integer, Interval, String, case, cast, delete, func, literal, or_, select
from sqlalchemy.dialects.postgresql import aggregate_order_by, array_agg, insert

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models import Device, PeopleCountHour, PeopleCountMinute
from app.services.shift_schedule import CONTINUOUS_SHIFT_NAME, ShiftSchedule, day_offset_minutes

logger = get_logger(__name__)

#: Rows with no manway (same label as the customer report).
UNASSIGNED_AREA = "Unassigned"
DEFAULT_COUNT_MODEL = "people_count"

SOURCE_MINUTES = "minutes"
SOURCE_HOURS = "hours"
GROUP_CAMERA = "camera"
GROUP_AREA = "area"
#: A camera's role at its manway (``in_out`` stamped at write time).
ROLE_LABELS = {"IN": "Inside", "OUT": "At entrance"}
#: aggregate(by=...): time buckets, shift occurrences, shift names, or the whole period.
BY_MINUTE, BY_HOUR, BY_DAY, BY_SHIFT, BY_SHIFT_NAME, BY_ALL = (
    "minute", "hour", "day", "shift", "shift_name", "all",
)


# ---------------------------------------------------------------------------
# Collecting
# ---------------------------------------------------------------------------


def count_of(result: Any) -> int | None:
    """The count in a model result, or None for a result that has none."""
    if not isinstance(result, dict):
        return None
    c = result.get("count")
    if isinstance(c, bool) or not isinstance(c, int) or c < 0:
        return None
    return c


def floor_minute(ts: datetime) -> datetime:
    return ts.replace(second=0, microsecond=0)


@dataclass
class MinuteRow:
    device_id: UUID
    model_id: str
    minute_start: datetime
    max_count: int = 0
    count_sum: int = 0
    samples: int = 0

    def add(self, count: int) -> None:
        self.max_count = max(self.max_count, count)
        self.count_sum += count
        self.samples += 1

    def merge(self, other: "MinuteRow") -> None:
        self.max_count = max(self.max_count, other.max_count)
        self.count_sum += other.count_sum
        self.samples += other.samples

    @property
    def avg_count(self) -> float:
        return self.count_sum / self.samples if self.samples else 0.0


class PeopleCountCollector:
    """Per camera and count model, the minute in progress; finished minutes go to the DB."""

    FLUSH_SECONDS = 5.0
    #: Finished minutes held while the DB is unreachable (~2 weeks of 2 cameras).
    MAX_PENDING = 50_000
    #: While writes keep failing, log at most this often.
    FAILURE_LOG_SECONDS = 600.0

    def __init__(self, session_factory: Callable | None = None) -> None:
        self._factory = session_factory
        self._open: dict[tuple[UUID, str], MinuteRow] = {}
        self._pending: list[MinuteRow] = []
        self._task: asyncio.Task | None = None
        self._write_lock = asyncio.Lock()
        self._last_failure_log: float | None = None

    # Called from the inference loop, synchronously, for every usable result.
    def observe(self, device_id: UUID, model_id: str, result: Any, now: datetime | None = None) -> None:
        count = count_of(result)
        if count is None:
            return
        minute = floor_minute(now or datetime.now(timezone.utc))
        key = (device_id, model_id)
        row = self._open.get(key)
        if row is not None and row.minute_start != minute:
            self._finish(key)  # the minute rolled over
            row = None
        if row is None:
            row = self._open[key] = MinuteRow(device_id, model_id, minute)
        row.add(count)

    def _finish(self, key: tuple[UUID, str]) -> None:
        self._pending.append(self._open.pop(key))
        self._trim()

    def _trim(self) -> None:
        overflow = len(self._pending) - self.MAX_PENDING
        if overflow > 0:
            del self._pending[:overflow]
            logger.warning("People count buffer full; oldest minutes dropped", dropped=overflow)

    def finish_elapsed(self, now: datetime | None = None) -> None:
        """Queue every minute that has ended (a camera that stopped sending results)."""
        minute = floor_minute(now or datetime.now(timezone.utc))
        for key, row in list(self._open.items()):
            if row.minute_start < minute:
                self._finish(key)

    def finish_all(self) -> None:
        for key in list(self._open):
            self._finish(key)

    @property
    def pending(self) -> int:
        return len(self._pending)

    async def flush(self, now: datetime | None = None) -> int:
        """Write every finished minute. Returns the rows written; keeps them on failure."""
        self.finish_elapsed(now)
        async with self._write_lock:
            if not self._pending:
                return 0
            from app.core.database import get_session_factory

            factory = self._factory or get_session_factory()
            if factory is None:
                return 0
            batch, self._pending = self._pending, []
            try:
                async with factory() as db:
                    written = await write_minutes(db, batch)
                    await db.commit()
            except Exception as e:  # noqa: BLE001 - keep the rows, retry next flush
                self._pending = batch + self._pending
                self._trim()
                mono = time.monotonic()
                if self._last_failure_log is None or mono - self._last_failure_log >= self.FAILURE_LOG_SECONDS:
                    self._last_failure_log = mono
                    logger.warning("People count write failed; will retry", rows=len(self._pending), error=str(e))
                return 0
            if self._last_failure_log is not None:
                logger.info("People count writes recovered", rows=written)
                self._last_failure_log = None
            return written

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.FLUSH_SECONDS)
            try:
                await self.flush()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - keep collecting
                logger.warning("People count flush failed", error=str(e))

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="people-count-writer")
            logger.info("People count collector started")

    async def stop(self) -> None:
        """Stop the writer and write what is held, including the minutes in progress.

        A minute in progress is written partial; if the camera keeps
        counting in the same minute after a restart, the upsert merges both
        halves into one row.
        """
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self.finish_all()
        await self.flush()


collector = PeopleCountCollector()


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def local_hour_start(ts: datetime, tz) -> datetime:
    return ts.astimezone(tz).replace(minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def _in_out(v: str | None) -> str | None:
    v = (v or "").strip().upper()
    return v[:8] or None


def role_label(in_out: str | None) -> str | None:
    """'Inside' (IN), 'At entrance' (OUT), else None."""
    return ROLE_LABELS.get((in_out or "").strip().upper())


def camera_labels(rows: Sequence[dict]) -> dict[str, str]:
    """Each camera's label within its manway, from aggregate rows (key, area, in_out, name).

    The role (Inside / At entrance) when it names the camera uniquely in
    its manway; with the camera name added when two share a role; the camera
    name when it has no role.
    """
    latest: dict[str, dict] = {}
    for r in rows:
        latest[r["key"]] = r  # rows are in time order per key: latest wins
    roles: dict[tuple, int] = {}
    for r in latest.values():
        role = role_label(r.get("in_out"))
        if role:
            roles[(r["area"], role)] = roles.get((r["area"], role), 0) + 1
    out = {}
    for key, r in latest.items():
        role, name = role_label(r.get("in_out")), (r.get("name") or key)
        if not role:
            out[key] = name
        elif roles[(r["area"], role)] > 1:
            out[key] = f"{role} ({name})"
        else:
            out[key] = role
    return out


def _merge_duplicates(rows: Sequence[MinuteRow]) -> list[MinuteRow]:
    """One row per (device, model, minute): an upsert may touch a row only once."""
    out: dict[tuple, MinuteRow] = {}
    for r in rows:
        key = (r.device_id, r.model_id, r.minute_start)
        if key in out:
            out[key].merge(r)
        else:
            out[key] = MinuteRow(r.device_id, r.model_id, r.minute_start, r.max_count, r.count_sum, r.samples)
    return sorted(out.values(), key=lambda r: r.minute_start)


async def write_minutes(db, rows: Sequence[MinuteRow], schedule: ShiftSchedule | None = None) -> int:
    """Upsert finished minutes and fold them into the hourly rollup. Caller commits.

    Rows of a camera that no longer exists are dropped. Returns the minute
    rows written.
    """
    from app.services.shift_service import ShiftService
    from app.services.violation_location import resolve

    rows = _merge_duplicates(rows)
    if not rows:
        return 0
    if schedule is None:
        schedule = await ShiftService(db).get_schedule()
    tz = schedule.tzinfo
    ids = {r.device_id for r in rows}
    devices = {d.id: d for d in (await db.execute(select(Device).where(Device.id.in_(ids)))).scalars()}

    minutes: list[dict] = []
    hours: dict[tuple, dict] = {}
    for r in rows:
        device = devices.get(r.device_id)
        if device is None:
            continue
        stamp = await resolve(device, r.minute_start)
        area, name, in_out = stamp.area, (stamp.display_name or device.name), _in_out(stamp.in_out)
        minutes.append(dict(
            device_id=r.device_id, model_id=r.model_id, minute_start=r.minute_start,
            max_count=r.max_count, avg_count=r.avg_count, samples=r.samples,
            area=area, in_out=in_out, camera_name=name,
        ))
        hour = local_hour_start(r.minute_start, tz)
        h = hours.get((r.device_id, r.model_id, hour))
        if h is None:
            hours[(r.device_id, r.model_id, hour)] = dict(
                device_id=r.device_id, model_id=r.model_id, hour_start=hour,
                max_count=r.max_count, max_at=r.minute_start, avg_sum=r.avg_count,
                minutes=1, samples=r.samples, area=area, in_out=in_out, camera_name=name,
            )
        else:
            if r.max_count > h["max_count"]:
                h["max_count"], h["max_at"] = r.max_count, r.minute_start
            h["avg_sum"] += r.avg_count
            h["minutes"] += 1
            h["samples"] += r.samples
            h["area"], h["in_out"], h["camera_name"] = area, in_out, name  # rows are in time order: latest wins
    if not minutes:
        return 0

    m = PeopleCountMinute.__table__
    stmt = insert(m).values(minutes)
    ex = stmt.excluded
    await db.execute(stmt.on_conflict_do_update(
        index_elements=[m.c.device_id, m.c.model_id, m.c.minute_start],
        set_={
            "max_count": func.greatest(m.c.max_count, ex.max_count),
            "avg_count": (m.c.avg_count * m.c.samples + ex.avg_count * ex.samples) / (m.c.samples + ex.samples),
            "samples": m.c.samples + ex.samples,
            "area": ex.area,
            "in_out": ex.in_out,
            "camera_name": ex.camera_name,
        },
    ))

    # A minute merged into an existing row (split by a restart) adds 1 to
    # `minutes` a second time; the hour's average is then off by a hair.
    h_t = PeopleCountHour.__table__
    stmt = insert(h_t).values(list(hours.values()))
    ex = stmt.excluded
    await db.execute(stmt.on_conflict_do_update(
        index_elements=[h_t.c.device_id, h_t.c.model_id, h_t.c.hour_start],
        set_={
            # SET reads the old row, so max_at compares against the old max_count.
            "max_at": case((ex.max_count > h_t.c.max_count, ex.max_at), else_=h_t.c.max_at),
            "max_count": func.greatest(h_t.c.max_count, ex.max_count),
            "avg_sum": h_t.c.avg_sum + ex.avg_sum,
            "minutes": h_t.c.minutes + ex.minutes,
            "samples": h_t.c.samples + ex.samples,
            "area": ex.area,
            "in_out": ex.in_out,
            "camera_name": ex.camera_name,
        },
    ))
    return len(minutes)


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


async def purge(db, now: datetime | None = None, settings=None) -> dict:
    """Delete minutes and hours past retention. Caller commits."""
    now = now or datetime.now(timezone.utc)
    s = settings or get_settings()
    m = await db.execute(
        delete(PeopleCountMinute)
        .where(PeopleCountMinute.minute_start < now - timedelta(days=s.people_count_minute_retention_days))
        .execution_options(synchronize_session=False)
    )
    h = await db.execute(
        delete(PeopleCountHour)
        .where(PeopleCountHour.hour_start < now - timedelta(days=s.people_count_hour_retention_days))
        .execution_options(synchronize_session=False)
    )
    return {"minutes": m.rowcount or 0, "hours": h.rowcount or 0}


class PeopleCountPurger:
    """Daily: drop people count history past retention (same shape as ExportSweeper)."""

    INTERVAL_SECONDS = 24 * 3600
    #: Not at startup: let a restart settle first.
    FIRST_RUN_SECONDS = 600

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None

    async def run_once(self) -> dict:
        from app.core.database import get_session_factory

        factory = get_session_factory()
        if factory is None:
            return {"minutes": 0, "hours": 0}
        async with factory() as db:
            removed = await purge(db)
            await db.commit()
        if removed["minutes"] or removed["hours"]:
            logger.info("Purged people count history", **removed)
        return removed

    async def _loop(self) -> None:
        await asyncio.sleep(self.FIRST_RUN_SECONDS)
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - try again tomorrow
                logger.warning("People count purge failed", error=str(e))
            await asyncio.sleep(self.INTERVAL_SECONDS)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="people-count-purger")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None


purger = PeopleCountPurger()


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def source_for(start: datetime, now: datetime | None = None, settings=None) -> str:
    """Minutes while the whole period is inside minute retention, else the hourly rollup."""
    now = now or datetime.now(timezone.utc)
    s = settings or get_settings()
    keep = timedelta(days=s.people_count_minute_retention_days)
    return SOURCE_MINUTES if start >= now - keep else SOURCE_HOURS


@dataclass(frozen=True)
class CountFilter:
    #: Explicit, as well as the session scope: background callers are unscoped.
    project_id: UUID | None = None
    model_id: str = DEFAULT_COUNT_MODEL
    device_ids: tuple[UUID, ...] = ()
    area: str | None = None


def _table(source: str):
    if source == SOURCE_MINUTES:
        return PeopleCountMinute, PeopleCountMinute.minute_start
    return PeopleCountHour, PeopleCountHour.hour_start


def _where(source: str, start: datetime, end: datetime, f: CountFilter) -> list:
    T, t = _table(source)
    where = [t >= start, t < end, T.model_id == f.model_id]
    if f.project_id is not None:
        where.append(T.project_id == f.project_id)
    if f.device_ids:
        where.append(T.device_id.in_(f.device_ids))
    if f.area is not None:
        area = f.area.strip()
        where.append(or_(T.area.is_(None), T.area == area) if area == UNASSIGNED_AREA else T.area == area)
    return where


def _units(source: str, group: str, start: datetime, end: datetime, f: CountFilter):
    """One row per camera and stored time unit: key, device, name, area, in_out, t, peak, peak_at, avg, samples.

    group=camera keys by camera; group=area by manway and camera, so a camera
    moved to another manway is a series in each. Cameras are never combined.
    """
    T, t = _table(source)
    where = _where(source, start, end, f)
    if source == SOURCE_MINUTES:
        avg, peak_at = T.avg_count, t
    else:
        avg, peak_at = T.avg_sum / func.nullif(T.minutes, 0), T.max_at
    device = cast(T.device_id, String)
    if group == GROUP_CAMERA:
        key = device
    else:
        key = func.coalesce(T.area, cast(literal(UNASSIGNED_AREA), String)).op("||")("|").op("||")(device)
    return select(
        key.label("key"),
        device.label("device"),
        T.camera_name.label("name"),
        T.area.label("area"),
        T.in_out.label("in_out"),
        t.label("t"),
        T.max_count.label("peak"),
        peak_at.label("peak_at"),
        avg.label("avg"),
        T.samples.label("samples"),
    ).where(*where).subquery("u")


def _shift_name(local, schedule: ShiftSchedule):
    if schedule.mode != "shifts" or not schedule.shifts:
        return cast(literal(CONTINUOUS_SHIFT_NAME), String)
    minute = cast(func.date_part("hour", local) * 60 + func.date_part("minute", local), Integer)
    return cast(case(
        *[
            (func.mod(minute - s.start_minute + 1440, 1440) < s.duration_minutes, literal(s.name, String))
            for s in schedule.shifts
        ],
        else_=None,
    ), String)


def _bucket_columns(u, by: str, schedule: ShiftSchedule) -> list:
    """Bucket columns for ``by``, computed from u.t on the site's clock."""
    tz = schedule.timezone
    offset = func.make_interval(0, 0, 0, 0, 0, day_offset_minutes(schedule), type_=Interval)
    local = func.timezone(tz, u.c.t, type_=DateTime)
    if by in (BY_MINUTE, BY_HOUR):
        return [func.timezone(tz, func.date_trunc(by, local, type_=DateTime), type_=DateTime(timezone=True)).label("bucket")]
    if by == BY_DAY:
        start = func.date_trunc("day", local - offset, type_=DateTime) + offset
        return [func.timezone(tz, start, type_=DateTime(timezone=True)).label("bucket")]
    if by == BY_SHIFT:
        return [cast(local - offset, Date).label("shift_day"), _shift_name(local, schedule).label("shift")]
    if by == BY_SHIFT_NAME:
        return [_shift_name(local, schedule).label("shift")]
    if by == BY_ALL:
        return []
    raise ValueError(f"Unknown bucket {by!r}")


async def aggregate(
    db,
    *,
    start: datetime,
    end: datetime,
    by: str,
    group: str,
    schedule: ShiftSchedule,
    f: CountFilter = CountFilter(),
    source: str | None = None,
) -> list[dict]:
    """Max, average and peak time per camera (group=camera) or manway and camera (group=area), per bucket.

    Each dict has: key (device id, or "manway|device id"), device, name,
    area, in_out (latest stamped), the bucket columns
    (bucket | shift_day and shift | shift | none), max_count, peak_at (first
    time the max was reached), avg_count (mean over the stored minutes or
    hours), samples, units. Sorted by key, then bucket. Buckets with no rows
    are absent: no data is not zero.
    """
    source = source or source_for(start)
    u = _units(source, group, start, end, f)
    b = select(u, *_bucket_columns(u, by, schedule)).subquery("b")
    keys = [b.c.key, b.c.device] + [b.c[name] for name in ("bucket", "shift_day", "shift") if name in b.c]
    q = (
        select(
            *keys,
            array_agg(aggregate_order_by(b.c.name, b.c.t.desc()))[1].label("name"),
            array_agg(aggregate_order_by(b.c.area, b.c.t.desc()))[1].label("area"),
            array_agg(aggregate_order_by(b.c.in_out, b.c.t.desc()))[1].label("in_out"),
            func.max(b.c.peak).label("max_count"),
            array_agg(aggregate_order_by(b.c.peak_at, b.c.peak.desc(), b.c.peak_at))[1].label("peak_at"),
            func.avg(b.c.avg).label("avg_count"),
            func.sum(b.c.samples).label("samples"),
            func.count().label("units"),
        )
        .group_by(*keys)
        .order_by(*keys)
    )
    rows = (await db.execute(q)).mappings().all()
    out = []
    for r in rows:
        d = dict(r)
        d["max_count"] = int(d["max_count"])
        d["avg_count"] = float(d["avg_count"] or 0.0)
        d["samples"] = int(d["samples"] or 0)
        out.append(d)
    return out


async def devices_with_data(db, *, start: datetime, end: datetime, f: CountFilter, source: str | None = None) -> set[UUID]:
    source = source or source_for(start)
    T, _ = _table(source)
    rows = await db.execute(select(T.device_id).where(*_where(source, start, end, f)).distinct())
    return {r[0] for r in rows}


def shift_window(day: date, shift: str, schedule: ShiftSchedule) -> tuple[datetime, datetime]:
    """[start, end) UTC of a shift occurrence; the whole day for Continuous."""
    from app.services.report.data import day_start, shift_occurrence

    if schedule.mode == "shifts" and schedule.shifts and shift != CONTINUOUS_SHIFT_NAME:
        return shift_occurrence(day, schedule, shift)
    return day_start(day, schedule), day_start(day + timedelta(days=1), schedule)
