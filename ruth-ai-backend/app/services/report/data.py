"""Everything the customer report says, computed once from the database.

The headline unit is the incident (``app.services.incidents``), not the raw
detection: one person without gloves for ten minutes is one incident and a
dozen detections. Counting rules:

- Dismissed detections never count: false alarms, duplicates and
  exemptions alike. Operators only dismiss the obvious ones, so everything
  else counts by default.
- "verified" mode keeps only incidents with at least one member reviewed or
  resolved. It is optional and labelled as such on every page.
- Dismissed detections are grouped the same way and reported per type as a
  small note, so the customer sees how many alarms were set aside.

Presets set the windows (``report_windows``):

- daily: one shift day (start of the first shift -> same time next day),
  compared with the average of the 7 shift days before it; the over-time
  chart shows the last 30 days; a project-to-date block is added.
- weekly: 7 shift days, compared with the 7 before.
- custom: any range, compared with the same length immediately before.

Incidents never cross a report-day boundary (midnight, or the first shift's
start for daily/weekly), so a day's figure is the same in every report and
the per-day bars add up to the headline.

Comparisons use incidents per covered day, not totals: the baseline may
start before the current project (its data archived), and the current
period may run past now. A baseline with less than a day of data has no
comparison at all.

``build_report`` is pure (rows in, ReportData out) so it is unit-tested
without a database; ``load_report`` does the queries.
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models import Device, Violation
from app.models.enums import EvidenceStatus, EvidenceType, ViolationStatus
from app.models.evidence import Evidence
from app.models.project import Project
from app.services.incidents import GroupingRule
from app.services.product_branding import ReportProductBrand, report_brand
from app.services.report.branding import ReportBranding, branding_of
from app.services.shift_schedule import ShiftSchedule, day_offset_minutes  # noqa: F401 (re-exported)
from app.services.shift_service import ShiftService
from app.services.violation_labels import ViolationLabeler
from app.services.violation_severity import SEVERITY_RANK

logger = get_logger(__name__)

MODE_ALL = "all"
MODE_VERIFIED = "verified"

MODE_LABELS = {
    MODE_ALL: "All violations, excluding those dismissed by an operator",
    MODE_VERIFIED: "Verified violations only (reviewed or resolved by an operator)",
}

PRESET_DAILY = "daily"
PRESET_WEEKLY = "weekly"
PRESET_CUSTOM = "custom"
PRESET_SHIFT = "shift"
PRESETS = (PRESET_DAILY, PRESET_WEEKLY, PRESET_CUSTOM, PRESET_SHIFT)
#: One period compared with the average of the 7 before it.
SINGLE_PERIOD_PRESETS = (PRESET_DAILY, PRESET_SHIFT)

#: Daily reports compare with the average of this many days before.
DAILY_BASELINE_DAYS = 7
#: Daily reports chart this many days, ending with the report day.
DAILY_TREND_DAYS = 30

VERIFIED_STATUSES = {ViolationStatus.REVIEWED.value, ViolationStatus.RESOLVED.value}
DISMISSED = ViolationStatus.DISMISSED.value
UNASSIGNED_AREA = "Unassigned"
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

#: A baseline with less coverage than this has no comparison.
MIN_COMPARISON_DAYS = 1.0
#: A type first seen this soon after the project started was there from the
#: start: the partial-coverage note covers it, not a rollout note.
ROLLOUT_GRACE = timedelta(days=1)
#: Silence this long before the period ends reads as a type that stopped.
STOPPED_AFTER = timedelta(hours=48)


def _value(v) -> str:
    return getattr(v, "value", v)


@dataclass(frozen=True)
class Camera:
    name: str
    area: str


@dataclass
class ReportIncident:
    key: str
    area: str
    camera: str
    #: ViolationType value, e.g. "ppe_violation".
    family: str
    type_label: str
    severity: str
    #: Local (report timezone).
    started_at: datetime
    ended_at: datetime
    detections: int
    verified: bool
    shift: str | None
    #: Member ids, highest confidence first: the gallery's frame candidates.
    frame_candidates: list[UUID] = field(default_factory=list)

    @property
    def duration_minutes(self) -> float:
        return (self.ended_at - self.started_at).total_seconds() / 60


@dataclass
class Window:
    start: datetime
    end: datetime
    #: Units of [start, end) that have data (inside the project, before
    #: now): days, or for shift reports, shift occurrences.
    covered_days: float
    #: How many units a complete window holds, when not its length in days
    #: (shift reports: 1 for the shift, 7 for its baseline).
    units: float | None = None

    @property
    def days(self) -> float:
        return (self.end - self.start).total_seconds() / 86400

    @property
    def expected(self) -> float:
        return self.units if self.units is not None else self.days


@dataclass(frozen=True)
class Windows:
    """Where a preset reads data; all UTC, ends exclusive."""

    start: datetime
    end: datetime
    baseline_start: datetime
    trend_start: datetime
    #: Minutes after local midnight that a report day starts.
    day_offset: int
    project_to_date: bool
    #: Shift reports: the same shift on the 7 days before, and on the last
    #: 30 days (report day last). None for the other presets.
    baseline_windows: tuple[tuple[datetime, datetime], ...] | None = None
    trend_windows: tuple[tuple[datetime, datetime], ...] | None = None

    def fetch_from(self, data_from: datetime | None) -> datetime:
        lo = min(self.start, self.baseline_start, self.trend_start)
        if self.project_to_date and data_from:
            lo = min(lo, data_from)
        return lo


@dataclass
class ShiftStat:
    name: str
    start: str
    end: str
    incidents: int
    #: Hours this shift ran during the covered part of the period.
    hours: float

    @property
    def per_hour(self) -> float:
        return self.incidents / self.hours if self.hours else 0.0

    @property
    def hours_label(self) -> str:
        return f"{self.start}–{self.end}"


@dataclass
class PeriodTotals:
    incidents: int
    detections: int
    by_area: Counter
    by_type: Counter
    by_shift: Counter
    #: (area, type label) -> incidents.
    by_area_type: Counter = field(default_factory=Counter)


@dataclass
class AreaSummary:
    name: str
    incidents: int
    baseline_incidents: int
    by_type: Counter
    by_camera: Counter


@dataclass(frozen=True)
class RolloutNote:
    type_label: str
    #: "began" or "stopped".
    kind: str
    #: Local.
    at: datetime


@dataclass
class GalleryItem:
    incident: ReportIncident
    #: JPEG of the inferred frame cropped around the boxes; None without one.
    image: bytes | None


@dataclass
class ProjectToDate:
    since: datetime
    days: float
    totals: PeriodTotals


@dataclass
class OccupancyShift:
    """A camera's peak in one shift of the schedule, over the whole period."""

    name: str
    #: "HH:MM–HH:MM".
    hours_label: str
    peak: int
    #: Local.
    peak_at: datetime
    average: float


@dataclass
class CameraOccupancy:
    """People counted by one camera at a manway (count-only models such as people_count)."""

    #: "Inside" (IN camera), "At entrance" (OUT camera); the camera name
    #: when it has no role (or "Inside (name)" when two share one).
    label: str
    camera_name: str
    peak: int
    #: Local; when the peak was first reached.
    peak_at: datetime
    #: Mean of the per-minute averages (per-hour, past minute retention).
    average: float
    #: In schedule order; empty without shifts (continuous mode).
    shifts: list[OccupancyShift] = field(default_factory=list)


@dataclass
class AreaOccupancy:
    """A manway's counting cameras, each on its own: never combined into one number.

    A manway with one counting camera has just that one.
    """

    name: str
    #: Inside first, then At entrance, then others by name.
    cameras: list[CameraOccupancy]


@dataclass
class ReportData:
    branding: ReportBranding
    project_name: str | None
    mode: str
    preset: str
    timezone: str
    period: Window
    previous: Window
    generated_at: datetime
    gap_minutes: int
    max_span_minutes: int
    day_offset: int

    #: Oldest first.
    incidents: list[ReportIncident]
    current: PeriodTotals
    prev: PeriodTotals
    areas: list[AreaSummary]
    #: Type label -> incidents dismissed by an operator in the period.
    dismissed_by_type: Counter
    #: Report days of the over-time chart (the period, or the last 30 for daily).
    by_day: list[tuple[date, int]]
    #: [weekday 0=Mon][hour] incident starts.
    heatmap: list[list[int]]
    shifts: list[ShiftStat]
    rollout: list[RolloutNote]
    project_to_date: ProjectToDate | None
    #: Filled by ``load_gallery``; empty when the gallery is off.
    gallery: list[GalleryItem] = field(default_factory=list)
    #: Shift reports: the shift (name, "HH:MM" start, "HH:MM" end).
    shift: tuple[str, str, str] | None = None
    #: Shift reports: incident starts per hour of the shift, in shift order.
    by_hour: list[tuple[int, int]] = field(default_factory=list)
    #: Hours the report's cameras ran AI inference in the period (stream
    #: sessions; see app/services/coverage.py). Filled by ``load_report``.
    monitored_camera_hours: float | None = None
    #: Whose product prepared the report (white-label brand), as of building it.
    product: ReportProductBrand = field(default_factory=ReportProductBrand.builtin)
    #: People count per manway and camera (``load_occupancy``); empty hides the section.
    occupancy: list[AreaOccupancy] = field(default_factory=list)

    @property
    def incidents_per_camera_hour(self) -> float | None:
        """Incidents per monitored camera-hour, or None when nothing was monitored."""
        hours = self.monitored_camera_hours
        return self.current.incidents / hours if hours else None

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def mode_label(self) -> str:
        return MODE_LABELS[self.mode]

    @property
    def is_daily(self) -> bool:
        return self.preset == PRESET_DAILY

    @property
    def is_shift(self) -> bool:
        return self.preset == PRESET_SHIFT

    @property
    def single_period(self) -> bool:
        """One day or one shift, compared with the average of the 7 before."""
        return self.preset in SINGLE_PERIOD_PRESETS

    @property
    def unit(self) -> str:
        """What a rate is per: "shift" for shift reports, else "day"."""
        return "shift" if self.is_shift else "day"

    @property
    def report_day(self) -> date:
        return report_day_of(self.period.start.astimezone(self.tz), self.day_offset)

    @property
    def baseline_label(self) -> str:
        """How the comparison is named in sentences: 'the previous period'."""
        if self.is_shift:
            return f"this shift's {DAILY_BASELINE_DAYS}-day average"
        if self.is_daily:
            return f"the {DAILY_BASELINE_DAYS}-day average"
        return "the previous period"

    @property
    def has_comparison(self) -> bool:
        return self.previous.covered_days >= MIN_COMPARISON_DAYS

    @property
    def comparison_partial(self) -> bool:
        return self.has_comparison and self.previous.covered_days < self.previous.expected - 0.01

    @property
    def period_incomplete(self) -> bool:
        return self.period.covered_days < self.period.expected - 0.01

    def per_day(self, count: int, window: Window) -> float:
        return count / window.covered_days if window.covered_days else 0.0

    @property
    def incidents_per_day(self) -> float:
        return self.per_day(self.current.incidents, self.period)

    @property
    def prev_incidents_per_day(self) -> float | None:
        return self.per_day(self.prev.incidents, self.previous) if self.has_comparison else None

    def change(self, current: int, previous: int) -> float | None:
        """Relative change of the per-covered-day rate, or None."""
        if not self.has_comparison:
            return None
        prev_rate = self.per_day(previous, self.previous)
        if prev_rate == 0:
            return None
        return self.per_day(current, self.period) / prev_rate - 1

    @property
    def by_area(self) -> list[tuple[str, int]]:
        return self.current.by_area.most_common()

    @property
    def by_type(self) -> list[tuple[str, int]]:
        return self.current.by_type.most_common()

    @property
    def rollout_types(self) -> set[str]:
        return {n.type_label for n in self.rollout}


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------


def report_day_of(local: datetime, offset: int) -> date:
    return (local - timedelta(minutes=offset)).date()


def day_start(day: date, schedule: ShiftSchedule) -> datetime:
    """UTC start of a report day: the first shift's start, local time."""
    offset = day_offset_minutes(schedule)
    local = datetime.combine(day, time(offset // 60, offset % 60), tzinfo=schedule.tzinfo)
    return local.astimezone(timezone.utc)


def find_shift(schedule: ShiftSchedule, name: str | None):
    for s in schedule.shifts if schedule.mode == "shifts" else []:
        if s.name == name:
            return s
    raise ValueError(f"No shift named {name!r} in the schedule")


def shift_occurrence(day: date, schedule: ShiftSchedule, name: str) -> tuple[datetime, datetime]:
    """[start, end) UTC of shift ``name`` within report day ``day``.

    A report day starts with the first shift, so a shift that starts earlier
    on the clock (19:00 -> 07:00 with days starting 07:00 is not one; a
    03:00 shift with days starting 07:00 is) falls on the next calendar day.
    """
    shift = find_shift(schedule, name)
    offset = day_offset_minutes(schedule)
    on = day if shift.start_minute >= offset else day + timedelta(days=1)
    local = datetime.combine(on, time(shift.start_minute // 60, shift.start_minute % 60), tzinfo=schedule.tzinfo)
    start = local.astimezone(timezone.utc)
    return start, start + timedelta(minutes=shift.duration_minutes)


def preset_range(
    preset: str, day: date, schedule: ShiftSchedule, shift: str | None = None
) -> tuple[datetime, datetime]:
    """[start, end) of a daily report for ``day``, a weekly one ending on
    it, or one shift of it."""
    if preset == PRESET_SHIFT:
        return shift_occurrence(day, schedule, shift)
    if preset == PRESET_DAILY:
        return day_start(day, schedule), day_start(day + timedelta(days=1), schedule)
    if preset == PRESET_WEEKLY:
        return day_start(day - timedelta(days=6), schedule), day_start(day + timedelta(days=1), schedule)
    raise ValueError(f"No preset range for {preset!r}")


def report_windows(
    preset: str, start: datetime, end: datetime, schedule: ShiftSchedule, shift: str | None = None
) -> Windows:
    if preset not in PRESETS:
        raise ValueError(f"Unknown report preset: {preset!r}")
    if preset == PRESET_SHIFT:
        offset = day_offset_minutes(schedule)
        day = report_day_of(start.astimezone(schedule.tzinfo), offset)
        occ = lambda k: shift_occurrence(day - timedelta(days=k), schedule, shift)  # noqa: E731
        baseline = tuple(occ(k) for k in range(DAILY_BASELINE_DAYS, 0, -1))
        trend = tuple(occ(k) for k in range(DAILY_TREND_DAYS - 1, -1, -1))
        return Windows(
            start=start,
            end=end,
            baseline_start=baseline[0][0],
            trend_start=trend[0][0],
            day_offset=offset,
            project_to_date=True,
            baseline_windows=baseline,
            trend_windows=trend,
        )
    if preset == PRESET_DAILY:
        return Windows(
            start=start,
            end=end,
            baseline_start=start - timedelta(days=DAILY_BASELINE_DAYS),
            trend_start=end - timedelta(days=DAILY_TREND_DAYS),
            day_offset=day_offset_minutes(schedule),
            project_to_date=True,
        )
    return Windows(
        start=start,
        end=end,
        baseline_start=start - (end - start),
        trend_start=start,
        day_offset=day_offset_minutes(schedule) if preset == PRESET_WEEKLY else 0,
        project_to_date=False,
    )


# ---------------------------------------------------------------------------
# Pure part
# ---------------------------------------------------------------------------


def covered_days(start: datetime, end: datetime, data_from: datetime | None, now: datetime) -> float:
    lo = max(start, data_from) if data_from else start
    hi = min(end, now)
    return max((hi - lo).total_seconds(), 0) / 86400


def shift_of(local: datetime, schedule: ShiftSchedule) -> str | None:
    if schedule.mode != "shifts":
        return None
    minute = local.hour * 60 + local.minute
    for s in schedule.shifts:
        if (minute - s.start_minute) % 1440 < s.duration_minutes:
            return s.name
    return None


def _shift_hours(schedule: ShiftSchedule, start: datetime, end: datetime, tz: ZoneInfo) -> Counter:
    """Hours each shift ran in [start, end), walked at 15-minute resolution."""
    hours: Counter = Counter()
    if schedule.mode != "shifts" or end <= start:
        return hours
    step = timedelta(minutes=15)
    t = start
    while t < end:
        name = shift_of(t.astimezone(tz), schedule)
        if name:
            hours[name] += min(step, end - t).total_seconds() / 3600
        t += step
    return hours


def rollout_notes(
    seen: dict[str, tuple[datetime, datetime]],
    baseline_start: datetime,
    end: datetime,
    data_from: datetime | None,
    tz: ZoneInfo,
) -> list[RolloutNote]:
    """Types whose detection began or stopped inside [baseline_start, end).

    ``seen`` is each type's first and last detection ever (any status), so a
    quiet stretch inside the window is not mistaken for a start.
    """
    notes: list[RolloutNote] = []
    for label, (first, last) in sorted(seen.items()):
        from_start = data_from is not None and first < data_from + ROLLOUT_GRACE
        if baseline_start < first < end and not from_start:
            notes.append(RolloutNote(label, "began", first.astimezone(tz)))
        if baseline_start <= last and end - last >= STOPPED_AFTER:
            notes.append(RolloutNote(label, "stopped", last.astimezone(tz)))
    return notes


def build_report(
    *,
    rows: Sequence,
    cameras: dict[UUID, Camera],
    labeler: ViolationLabeler,
    schedule: ShiftSchedule,
    branding: ReportBranding,
    project_name: str | None,
    start: datetime,
    end: datetime,
    preset: str = PRESET_CUSTOM,
    mode: str = MODE_ALL,
    data_from: datetime | None = None,
    now: datetime | None = None,
    gap_minutes: int = 5,
    max_span_minutes: int = 60,
    type_seen: dict[str, tuple[datetime, datetime]] | None = None,
    shift: str | None = None,
    product: ReportProductBrand | None = None,
) -> ReportData:
    """``rows`` cover ``report_windows(...).fetch_from(data_from)`` to ``end``."""
    if mode not in MODE_LABELS:
        raise ValueError(f"Unknown report mode: {mode!r}")
    now = now or datetime.now(timezone.utc)
    tz = schedule.tzinfo
    win = report_windows(preset, start, end, schedule, shift)

    def occurrences_covered(windows) -> float:
        """Shift occurrences with data, as fractions of a whole shift."""
        return sum(
            covered_days(a, b, data_from, now) / ((b - a).total_seconds() / 86400)
            for a, b in windows
        )

    if win.baseline_windows is not None:
        period = Window(start, end, occurrences_covered([(start, end)]), units=1)
        previous = Window(
            win.baseline_start, start, occurrences_covered(win.baseline_windows),
            units=len(win.baseline_windows),
        )
    else:
        period = Window(start, end, covered_days(start, end, data_from, now))
        previous = Window(
            win.baseline_start, start, covered_days(win.baseline_start, start, data_from, now)
        )
    gap, span = timedelta(minutes=gap_minutes), timedelta(minutes=max_span_minutes)

    def camera_of(inc) -> Camera:
        """Camera name and area where the incident HAPPENED.

        Taken from the location stored on the incident's first violation
        (a camera reinstalled at another manway must not move its past
        incidents); the device's current values only for unstamped rows.
        """
        return camera_from_row(inc.members[0], cameras.get(inc.device_id))

    def label(row) -> str:
        return labeler.short_label(row.type, row.type_detail, row.model_id)

    kept = sorted(
        (r for r in rows if _value(r.status) != DISMISSED), key=lambda r: r.timestamp
    )
    stamps = [r.timestamp for r in kept]
    dismissed = [
        r for r in rows if _value(r.status) == DISMISSED and start <= r.timestamp < end
    ]

    # The site-wide rule (incidents.GroupingRule), as on the Violations page
    # and in Analytics: never across a shift day, so a day's figure is the
    # same in the daily report, the weekly one, the project-to-date total and
    # the app, and the per-day bars always add up to the headline.
    rule = GroupingRule(gap=gap, max_span=span, tz=tz, day_offset=day_offset_minutes(schedule))

    def incidents_in(lo, hi) -> list:
        grouped = rule.group(kept[bisect_left(stamps, lo):bisect_left(stamps, hi)])
        if mode == MODE_VERIFIED:
            grouped = [
                i for i in grouped if any(_value(m.status) in VERIFIED_STATUSES for m in i.members)
            ]
        return grouped

    def totals(grouped: list) -> PeriodTotals:
        by_area, by_type, by_shift, by_area_type = Counter(), Counter(), Counter(), Counter()
        for inc in grouped:
            area, kind = camera_of(inc).area, label(inc.members[0])
            by_area[area] += 1
            by_type[kind] += 1
            by_area_type[(area, kind)] += 1
            if name := shift_of(inc.first_at.astimezone(tz), schedule):
                by_shift[name] += 1
        return PeriodTotals(
            incidents=len(grouped),
            detections=sum(i.count for i in grouped),
            by_area=by_area,
            by_type=by_type,
            by_shift=by_shift,
            by_area_type=by_area_type,
        )

    current_groups = incidents_in(start, end)
    if win.baseline_windows is not None:
        prev_groups = [i for a, b in win.baseline_windows for i in incidents_in(a, b)]
    else:
        prev_groups = incidents_in(win.baseline_start, start)

    incidents: list[ReportIncident] = []
    for inc in current_groups:
        first = inc.members[0]
        cam = camera_of(inc)
        local_start = inc.first_at.astimezone(tz)
        incidents.append(
            ReportIncident(
                key=inc.key,
                area=cam.area,
                camera=cam.name,
                family=inc.type,
                type_label=label(first),
                severity=inc.severity(labeler.severity),
                started_at=local_start,
                ended_at=inc.last_at.astimezone(tz),
                detections=inc.count,
                verified=any(_value(m.status) in VERIFIED_STATUSES for m in inc.members),
                shift=shift_of(local_start, schedule),
                frame_candidates=[
                    m.id for m in sorted(inc.members, key=lambda m: -(m.confidence or 0))
                ],
            )
        )
    incidents.sort(key=lambda i: (i.started_at, i.key))

    current = totals(current_groups)
    prev = totals(prev_groups)

    offset = win.day_offset
    if win.trend_windows is not None:
        # One bar per occurrence of this shift; occurrences that ended before
        # the project started have no data, not zero incidents.
        by_day = [
            (report_day_of(a.astimezone(tz), offset),
             current.incidents if (a, b) == (start, end) else len(incidents_in(a, b)))
            for a, b in win.trend_windows
            if not data_from or b > data_from
        ]
    else:
        # Over-time chart: report days from trend_start, bucketed by day offset.
        trend_groups = current_groups if win.trend_start == start else incidents_in(win.trend_start, end)
        # Days before the project started have no data, not zero incidents.
        trend_from = max(win.trend_start, data_from) if data_from else win.trend_start
        first_day = report_day_of(min(trend_from, start).astimezone(tz), offset)
        last_day = report_day_of((end - timedelta(microseconds=1)).astimezone(tz), offset)
        per_day = Counter(report_day_of(i.first_at.astimezone(tz), offset) for i in trend_groups)
        by_day = [
            (first_day + timedelta(days=n), per_day[first_day + timedelta(days=n)])
            for n in range((last_day - first_day).days + 1)
        ]

    heatmap = [[0] * 24 for _ in range(7)]
    for i in incidents:
        heatmap[i.started_at.weekday()][i.started_at.hour] += 1

    covered_start = max(start, data_from) if data_from else start
    shift_hours = _shift_hours(schedule, covered_start, min(end, now), tz)
    shifts = [
        ShiftStat(
            name=s.name,
            start=s.start,
            end=s.end,
            incidents=current.by_shift[s.name],
            hours=shift_hours[s.name],
        )
        for s in (schedule.shifts if schedule.mode == "shifts" and preset != PRESET_SHIFT else [])
    ]

    shift_info, by_hour = None, []
    if preset == PRESET_SHIFT:
        s = find_shift(schedule, shift)
        shift_info = (s.name, s.start, s.end)
        hours = [(s.start_minute // 60 + k) % 24 for k in range(-(-s.duration_minutes // 60))]
        counts = Counter(i.started_at.hour for i in incidents)
        by_hour = [(h, counts[h]) for h in hours]

    areas: list[AreaSummary] = []
    for name, n in current.by_area.most_common():
        mine = [i for i in incidents if i.area == name]
        areas.append(
            AreaSummary(
                name=name,
                incidents=n,
                baseline_incidents=prev.by_area.get(name, 0),
                by_type=Counter(i.type_label for i in mine),
                by_camera=Counter(i.camera for i in mine),
            )
        )

    ptd = None
    if win.project_to_date and data_from and data_from < end:
        ptd = ProjectToDate(
            since=data_from.astimezone(tz),
            days=covered_days(data_from, end, data_from, now),
            totals=totals(incidents_in(data_from, end)),
        )

    dismissed_by_type = Counter(
        label(i.members[0]) for i in rule.group(dismissed)
    )

    return ReportData(
        branding=branding,
        product=product or ReportProductBrand.builtin(),
        project_name=project_name,
        mode=mode,
        preset=preset,
        timezone=schedule.timezone,
        period=period,
        previous=previous,
        generated_at=now,
        gap_minutes=gap_minutes,
        max_span_minutes=max_span_minutes,
        day_offset=offset,
        incidents=incidents,
        current=current,
        prev=prev,
        areas=areas,
        dismissed_by_type=dismissed_by_type,
        by_day=by_day,
        heatmap=heatmap,
        shifts=shifts,
        rollout=rollout_notes(type_seen or {}, win.baseline_start, end, data_from, tz),
        project_to_date=ptd,
        shift=shift_info,
        by_hour=by_hour,
    )


def gallery_order(incidents: Iterable[ReportIncident]) -> list[ReportIncident]:
    """Most severe, then longest, then most detections."""
    return sorted(
        incidents,
        key=lambda i: (-SEVERITY_RANK.get(i.severity, 0), -i.duration_minutes, -i.detections, i.key),
    )


def rank_for_gallery(
    incidents: Iterable[ReportIncident],
    limit: int,
    usable: Callable[[ReportIncident], bool] = lambda i: True,
) -> list[ReportIncident]:
    """``gallery_order``, spread across cameras and areas.

    First one per camera and a fair share per area (at least two), so one
    busy camera cannot fill the page with near-identical frames; the caps
    then relax in turn until ``limit`` is reached, preferring ``usable``
    incidents (those with a saved frame) throughout.
    """
    ordered = gallery_order(incidents)
    area_cap = max(2, math.ceil(limit / max(len({i.area for i in ordered}), 1)))
    passes = ((True, 1, area_cap), (True, None, area_cap), (True, None, None), (False, None, None))
    picked: list[ReportIncident] = []
    keys: set[str] = set()
    per_area: Counter = Counter()
    per_camera: Counter = Counter()
    for need_usable, camera_cap, cap in passes:
        for inc in ordered:
            if len(picked) == limit:
                return picked
            if inc.key in keys or (need_usable and not usable(inc)):
                continue
            if camera_cap is not None and per_camera[inc.camera] >= camera_cap:
                continue
            if cap is not None and per_area[inc.area] >= cap:
                continue
            picked.append(inc)
            keys.add(inc.key)
            per_area[inc.area] += 1
            per_camera[inc.camera] += 1
    return picked


# ---------------------------------------------------------------------------
# Database part
# ---------------------------------------------------------------------------


def camera_from_row(row, current: Camera | None) -> Camera:
    """Camera for one violation row: its stored location when stamped.

    A stamped row with no area means the camera was not placed at a manway
    then: UNASSIGNED_AREA, never the camera's current manway.
    """
    if getattr(row, "location_stamped_at", None) is None:
        return current or Camera(name="Unknown camera", area=UNASSIGNED_AREA)
    name = (
        (getattr(row, "camera_display_name", None) or "").strip()
        or (getattr(row, "camera_name", None) or "").strip()
        or (current.name if current else "Unknown camera")
    )
    area = (getattr(row, "area", None) or "").strip() or UNASSIGNED_AREA
    return Camera(name=name, area=area)


def camera_from_device(device: Device) -> Camera:
    """Area is the manway; without one, the location, then the camera itself."""
    name = (device.display_name or "").strip() or device.name
    area = (device.manway or "").strip() or (device.location or "").strip() or UNASSIGNED_AREA
    return Camera(name=name, area=area)


async def _project_for(db: AsyncSession, project: Project | None = None) -> Project | None:
    """The report's project.

    A report covers one project's data (the session is scoped to it), so
    the project is known when given. Without one, the site's project: the
    current one, or the last one between End and the next Start. Its name,
    start and branding (customer name, logo) go on the report.
    """
    if project is None:
        from app.core.project_scope import site_project

        project = await site_project(db)
    return project


async def _type_seen(db: AsyncSession, labeler: ViolationLabeler) -> dict[str, tuple[datetime, datetime]]:
    """First and last detection of each type label, over all live data."""
    rows = (
        await db.execute(
            select(
                Violation.type,
                Violation.type_detail,
                Violation.model_id,
                func.min(Violation.timestamp),
                func.max(Violation.timestamp),
            ).group_by(Violation.type, Violation.type_detail, Violation.model_id)
        )
    ).all()
    seen: dict[str, tuple[datetime, datetime]] = {}
    for type_, detail, model_id, first, last in rows:
        key = labeler.short_label(type_, detail, model_id)
        if key in seen:
            first, last = min(first, seen[key][0]), max(last, seen[key][1])
        seen[key] = (first, last)
    return seen


async def load_report(
    db: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    preset: str = PRESET_CUSTOM,
    mode: str = MODE_ALL,
    camera_ids: list[str] | None = None,
    violation_types: list[str] | None = None,
    now: datetime | None = None,
    shift: str | None = None,
    project: Project | None = None,
) -> ReportData:
    """One project's report. The caller's session must be scoped to `project`
    (request sessions are; report jobs scope theirs to the row's project)."""
    settings = get_settings()
    schedule = await ShiftService(db).get_schedule()
    project = await _project_for(db, project)
    project_name = project.name if project else None
    data_from = project.started_at if project else None
    labeler = ViolationLabeler.current()
    win = report_windows(preset, start, end, schedule, shift)

    filters = [Violation.timestamp >= win.fetch_from(data_from), Violation.timestamp < end]
    if camera_ids:
        filters.append(Violation.device_id.in_(camera_ids))
    if violation_types:
        filters.append(Violation.type.in_(violation_types))

    # Only the columns grouping and labelling read: a month is tens of
    # thousands of rows, and bounding boxes are fetched for the gallery only.
    rows = (
        await db.execute(
            select(
                Violation.id,
                Violation.device_id,
                Violation.type,
                Violation.type_detail,
                Violation.model_id,
                Violation.timestamp,
                Violation.status,
                Violation.severity,
                Violation.confidence,
                Violation.camera_name,
                Violation.area,
                Violation.camera_display_name,
                Violation.location_stamped_at,
            ).where(and_(*filters))
        )
    ).all()

    device_ids = {r.device_id for r in rows}
    devices = (
        (await db.execute(select(Device).where(Device.id.in_(device_ids)))).scalars().all()
        if device_ids
        else []
    )

    report = build_report(
        rows=rows,
        cameras={d.id: camera_from_device(d) for d in devices},
        labeler=labeler,
        schedule=schedule,
        branding=branding_of(project),
        product=await report_brand(db),
        project_name=project_name,
        start=start,
        end=end,
        preset=preset,
        mode=mode,
        data_from=data_from,
        now=now,
        gap_minutes=settings.incident_gap_minutes,
        max_span_minutes=settings.incident_max_span_minutes,
        type_seen=await _type_seen(db, labeler),
        shift=shift,
    )
    report.monitored_camera_hours = await _monitored_hours(db, project, start, end, camera_ids)
    report.occupancy = await load_occupancy(db, project, start, end, schedule, camera_ids)
    return report


#: Camera order within a manway.
_ROLE_ORDER = {"Inside": 0, "At entrance": 1}


def build_occupancy(
    totals: Sequence[dict],
    by_shift: Sequence[dict],
    schedule: ShiftSchedule,
) -> list[AreaOccupancy]:
    """Occupancy per manway and camera from people_count.aggregate rows (group=area).

    ``totals``: by=all; ``by_shift``: by=shift_name. Manways in name order.
    """
    from app.services import people_count as pc

    tz = schedule.tzinfo
    labels = pc.camera_labels(totals)
    shifts_on = schedule.mode == "shifts" and bool(schedule.shifts)
    order = {sh.name: i for i, sh in enumerate(schedule.shifts)} if shifts_on else {}
    hours = {sh.name: f"{sh.start}–{sh.end}" for sh in schedule.shifts} if shifts_on else {}
    per_shift: dict[str, list[OccupancyShift]] = {}
    for r in by_shift:
        if not shifts_on or r["shift"] not in order:
            continue
        per_shift.setdefault(r["key"], []).append(OccupancyShift(
            name=r["shift"],
            hours_label=hours[r["shift"]],
            peak=r["max_count"],
            peak_at=r["peak_at"].astimezone(tz),
            average=r["avg_count"],
        ))
    areas: dict[str, list[CameraOccupancy]] = {}
    for r in totals:
        areas.setdefault(r["area"] or UNASSIGNED_AREA, []).append(CameraOccupancy(
            label=labels[r["key"]],
            camera_name=r["name"] or r["key"],
            peak=r["max_count"],
            peak_at=r["peak_at"].astimezone(tz),
            average=r["avg_count"],
            shifts=sorted(per_shift.get(r["key"], []), key=lambda s: order[s.name]),
        ))
    return [
        AreaOccupancy(name, sorted(cams, key=lambda c: (_ROLE_ORDER.get(c.label.split(" (")[0], 2), c.label)))
        for name, cams in sorted(areas.items())
    ]


async def load_occupancy(
    db: AsyncSession,
    project: Project | None,
    start: datetime,
    end: datetime,
    schedule: ShiftSchedule,
    camera_ids: list[str] | None = None,
) -> list[AreaOccupancy]:
    """The report's Occupancy section; empty (section hidden) without count data."""
    from app.services import people_count as pc

    if project is None:
        from app.core.project_scope import site_project

        project = await site_project(db)
    f = pc.CountFilter(
        project_id=project.id if project else None,
        device_ids=tuple(UUID(str(c)) for c in camera_ids or ()),
    )
    common = dict(start=start, end=end, schedule=schedule, f=f, source=pc.source_for(start))
    totals = await pc.aggregate(db, by=pc.BY_ALL, group=pc.GROUP_AREA, **common)
    if not totals:
        return []
    by_shift = await pc.aggregate(db, by=pc.BY_SHIFT_NAME, group=pc.GROUP_AREA, **common)
    return build_occupancy(totals, by_shift, schedule)


async def _monitored_hours(
    db: AsyncSession, project: Project | None, start: datetime, end: datetime,
    camera_ids: list[str] | None,
) -> float | None:
    """Monitored camera-hours of the report's project (and camera filter) in the period."""
    from app.services.coverage import monitored_hours

    if project is None:
        from app.core.project_scope import site_project

        project = await site_project(db)
    if project is None:
        return None
    hours = await monitored_hours(db, project.id, start, end)
    if camera_ids:
        wanted = {str(c) for c in camera_ids}
        hours = {k: v for k, v in hours.items() if str(k) in wanted}
    return round(sum(hours.values()), 2)


#: Gallery crops, 4:3; printed at about 240 pt wide, so ~190 dpi.
GALLERY_PX = (640, 480)
#: Members per incident tried for a saved frame, best confidence first.
FRAME_CANDIDATES = 5
#: Incidents considered for the gallery, in gallery order.
GALLERY_POOL = 300


def _gallery_image(frame_path: Path, boxes) -> bytes | None:
    from io import BytesIO

    from app.services.frame_thumbnails import annotated_crop

    try:
        crop = annotated_crop(frame_path, boxes, GALLERY_PX, line=3)
    except Exception as exc:  # noqa: BLE001 - one bad frame must not sink the report
        logger.warning("Gallery frame unreadable", path=str(frame_path), error=str(exc))
        return None
    out = BytesIO()
    crop.save(out, "JPEG", quality=82)
    return out.getvalue()


@dataclass(frozen=True)
class GalleryPick:
    incident: ReportIncident
    #: The member whose saved frame represents the incident, and the file.
    violation_id: UUID | None
    frame_path: Path | None


async def select_gallery(
    db: AsyncSession,
    report: ReportData,
    size: int,
    exclude: Iterable[str] = (),
) -> list[GalleryPick]:
    """The top ``size`` incidents and the frame for each, in gallery order.

    ``exclude`` holds incident keys an admin removed; the next candidates
    fill in. Incidents with a saved frame are preferred; frameless ones only
    top up when there are not enough. Shared by the preview and the build,
    so what the admin approved is what the PDF shows.
    """
    removed = set(exclude)
    if size <= 0 or not report.incidents:
        return []
    pool = [i for i in gallery_order(report.incidents) if i.key not in removed][:GALLERY_POOL]
    ids = {vid for inc in pool for vid in inc.frame_candidates[:FRAME_CANDIDATES]}
    frames = dict(
        (
            await db.execute(
                select(Evidence.violation_id, Evidence.file_path).where(
                    Evidence.violation_id.in_(ids),
                    Evidence.evidence_type == EvidenceType.FRAME,
                    Evidence.status == EvidenceStatus.READY,
                    Evidence.file_path.isnot(None),
                )
            )
        ).all()
    ) if ids else {}
    root = Path(get_settings().evidence_frame_dir).resolve()

    def best_frame(inc: ReportIncident) -> tuple[UUID, Path] | None:
        for vid in inc.frame_candidates[:FRAME_CANDIDATES]:
            if rel := frames.get(vid):
                path = (root / rel).resolve()
                if path.is_relative_to(root) and path.is_file():
                    return vid, path
        return None

    chosen = {inc.key: best_frame(inc) for inc in pool}
    picked = rank_for_gallery(pool, size, usable=lambda i: chosen[i.key] is not None)
    return [
        GalleryPick(i, *(chosen[i.key] or (None, None))) for i in gallery_order(picked)
    ]


async def load_gallery(
    db: AsyncSession, report: ReportData, size: int, exclude: Iterable[str] = ()
) -> list[GalleryItem]:
    """``select_gallery``, with each frame cropped for print (in a thread)."""
    from starlette.concurrency import run_in_threadpool

    picks = await select_gallery(db, report, size, exclude)
    framed = [p.violation_id for p in picks if p.violation_id]
    boxes = dict(
        (
            await db.execute(
                select(Violation.id, Violation.bounding_boxes).where(Violation.id.in_(framed))
            )
        ).all()
    ) if framed else {}

    items: list[GalleryItem] = []
    for pick in picks:
        image = (
            await run_in_threadpool(_gallery_image, pick.frame_path, boxes.get(pick.violation_id))
            if pick.frame_path
            else None
        )
        items.append(GalleryItem(incident=pick.incident, image=image))
    return items
