"""Group repeated violations into incidents.

A busy camera raises the same violation every few seconds while one person
stands in view: the median gap between repeats was measured at 53 s and 75%
fall within 5 minutes. Listing each one buries everything else, so the
Violations page shows incidents instead.

An incident is a run of violations with the same camera and the same
specific type (type_detail, or the family when there is none) where each one
follows the previous within ``gap`` — and the run never spans more than
``max_span`` from its first violation, so a camera that fires all day is cut
into hour-sized incidents rather than one card.

Computed on the fly from the filtered violations, never stored: filters
change what an incident contains (viewing "Open" groups only the open ones),
and new repeats extend the newest incident as they arrive.

Users call these groups "violations" and the rows "detections". Every count
of them (Violations page, Analytics, reports, the snapshot export) goes
through ``GroupingRule.group``: the gap and span from settings, and never
across a shift-day boundary (the first shift's start, as report days), so a
day's figure is the same everywhere and per-day counts add up.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from typing import Iterable, Protocol
from uuid import UUID

from app.services.violation_severity import worst_severity


class IncidentRow(Protocol):
    id: UUID
    device_id: UUID
    type: object
    type_detail: str | None
    timestamp: datetime
    status: object
    severity: str | None


@dataclass
class Incident:
    device_id: UUID
    type: str
    type_detail: str | None
    first_at: datetime
    last_at: datetime
    #: Oldest first.
    members: list = field(default_factory=list)

    @property
    def key(self) -> str:
        """Stable while the incident grows: camera, type, first violation."""
        return f"{self.device_id}:{self.type_detail or self.type}:{self.members[0].id}"

    @property
    def latest(self):
        return self.members[-1]

    @property
    def count(self) -> int:
        return len(self.members)

    def count_with_status(self, status_value: str) -> int:
        return sum(1 for m in self.members if _value(m.status) == status_value)

    def severity(self, resolve) -> str:
        """Worst member severity; ``resolve(row)`` fills NULLs."""
        return worst_severity(m.severity or resolve(m) for m in self.members)


def _value(v) -> str:
    return getattr(v, "value", v)


def group_incidents(
    rows: Iterable[IncidentRow],
    gap: timedelta,
    max_span: timedelta,
) -> list[Incident]:
    """Rows in any order -> incidents, most recently active first."""
    by_key: dict[tuple, list] = {}
    for row in rows:
        family = _value(row.type)
        by_key.setdefault((row.device_id, family, row.type_detail), []).append(row)

    incidents: list[Incident] = []
    for (device_id, family, detail), members in by_key.items():
        members.sort(key=lambda r: (r.timestamp, str(r.id)))
        current: Incident | None = None
        for row in members:
            if (
                current is None
                or row.timestamp - current.last_at > gap
                or row.timestamp - current.first_at > max_span
            ):
                current = Incident(device_id, family, detail, row.timestamp, row.timestamp)
                incidents.append(current)
            current.members.append(row)
            current.last_at = row.timestamp

    incidents.sort(key=lambda i: (i.last_at, i.key), reverse=True)
    return incidents


@dataclass(frozen=True)
class GroupingRule:
    """How detections form violations, site-wide."""

    gap: timedelta
    max_span: timedelta
    tz: tzinfo
    #: Shift-day start, minutes after local midnight.
    day_offset: int

    def shift_day(self, ts: datetime):
        return (ts.astimezone(self.tz) - timedelta(minutes=self.day_offset)).date()

    def group(self, rows: Iterable[IncidentRow]) -> list[Incident]:
        """group_incidents within each shift day; most recently active first."""
        by_day: dict = {}
        for row in rows:
            by_day.setdefault(self.shift_day(row.timestamp), []).append(row)
        incidents: list[Incident] = []
        for members in by_day.values():
            incidents += group_incidents(members, self.gap, self.max_span)
        incidents.sort(key=lambda i: (i.last_at, i.key), reverse=True)
        return incidents


def grouping_rule(schedule, settings=None) -> GroupingRule:
    """The rule for a shift schedule and the incident settings."""
    from app.core.config import get_settings
    from app.services.shift_schedule import day_offset_minutes

    settings = settings or get_settings()
    return GroupingRule(
        gap=timedelta(minutes=settings.incident_gap_minutes),
        max_span=timedelta(minutes=settings.incident_max_span_minutes),
        tz=schedule.tzinfo,
        day_offset=day_offset_minutes(schedule),
    )


async def load_grouping_rule(db) -> GroupingRule:
    """The site's rule: the stored shift schedule and current settings."""
    from app.services.shift_service import ShiftService

    return grouping_rule(await ShiftService(db).get_schedule())
