"""Analytics API endpoints.

From API Contract - Analytics APIs:
- GET    /analytics/summary (Enhanced with time range, granularity, breakdowns)
- GET    /analytics/violations/trends (Time series trends)
- GET    /analytics/devices/status (Per-device analytics)
- POST   /analytics/export (CSV/XLSX/PDF exports)

Aligned with analytics-design.md Section 8.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query, status
from sqlalchemy import func, select

from fastapi.responses import Response

from app.core.logging import get_logger
from app.deps import DBSession, ProjectScopeDep
from app.models import Device, StreamSession, StreamState, Violation, ViolationStatus
from app.services.product_branding import file_slug
from app.services.product_branding import get_active as get_active_brand
from app.services.coverage import has_membership, member_device_ids, monitored_hours, per_camera_hour
from app.schemas import (
    AnalyticsComparison,
    AnalyticsNotImplementedResponse,
    AnalyticsSummaryResponse,
    AnalyticsTotals,
    CameraBreakdown,
    DeviceAnalytics,
    DeviceStatusResponse,
    DeviceStatusSummary,
    ErrorResponse,
    ExportRequest,
    StatusBreakdown,
    TimeRange,
    TimeSeriesBucket,
    TypeBreakdown,
    ViolationTrendBucket,
    ViolationTrendsResponse,
    PeopleCountCamera,
    PeopleCountPoint,
    PeopleCountResponse,
    PeopleCountSeries,
    PeopleCountShiftPeak,
)
from app.services import people_count as pc
from app.services.shift_service import ShiftService
from app.services.export_service import ExportService
from app.services.incidents import GroupingRule, Incident, load_grouping_rule
from app.services.violation_labels import ViolationLabeler

router = APIRouter(tags=["Analytics"])
logger = get_logger(__name__)


async def _member_devices(db, scope, start: datetime, end: datetime) -> list[Device]:
    """The project's cameras during [start, end) (see app/services/coverage.py).

    A current project with no membership recorded at all (a fresh install
    that never went through Start) falls back to the cameras enabled now.
    """
    ids = await member_device_ids(db, scope.project_id, start, end)
    if ids:
        # Membership alone decides: a camera counts for the period it was a
        # member, retired since or not, in current and past projects alike.
        # (Retiring ends its membership: project_lifecycle.close_device_memberships.)
        return list(
            (await db.execute(select(Device).where(Device.id.in_(ids)).order_by(Device.name))).scalars().all()
        )
    if scope.is_current and not await has_membership(db, scope.project_id):
        return list((await db.execute(
            select(Device)
            .where(Device.is_active.is_(True), Device.enabled.is_(True), Device.retired_at.is_(None))
            .order_by(Device.name)
        )).scalars().all())
    return []


@router.get(
    "/analytics/summary",
    response_model=AnalyticsSummaryResponse,
    status_code=status.HTTP_200_OK,
    summary="Get analytics summary",
    description="Returns aggregated analytics summary with breakdowns and time series. Per analytics-design.md §8.1.",
    responses={
        200: {"model": AnalyticsSummaryResponse, "description": "Analytics summary"},
        500: {"model": ErrorResponse, "description": "Internal server error"},
    },
)
async def get_analytics_summary(
    db: DBSession,
    scope: ProjectScopeDep,
    from_time: datetime | None = Query(
        None, alias="from", description="Start of time range (ISO 8601)"
    ),
    to_time: datetime | None = Query(
        None, alias="to", description="End of time range (ISO 8601)"
    ),
    granularity: Literal["hour", "day"] = Query(
        "hour", description="Time series granularity"
    ),
) -> AnalyticsSummaryResponse:
    """Get analytics summary with enhanced breakdowns.

    Returns aggregated counts, per-camera/type/status breakdowns, and time series.
    Aligned with analytics-design.md §8.1.

    Args:
        db: Database session
        from_time: Start of time range (default: 24h ago)
        to_time: End of time range (default: now)
        granularity: Time series granularity (hour or day)

    Returns:
        Enhanced analytics summary
    """
    now = datetime.now(timezone.utc)
    to_time = to_time or now
    from_time = from_time or (to_time - timedelta(hours=24))

    logger.info(
        "Analytics summary requested",
        from_time=from_time.isoformat(),
        to_time=to_time.isoformat(),
        granularity=granularity,
    )

    # Violations are detections grouped by the site rule, exactly as on the
    # Violations page and in reports; detections are the rows behind them.
    rule = await load_grouping_rule(db)
    g = _group(rule, await _detections(db, from_time, to_time))
    violations_total = len(g.groups)

    # Count active cameras (with LIVE streams)
    active_cameras_stmt = (
        select(func.count(func.distinct(StreamSession.device_id)))
        .select_from(StreamSession)
        .where(StreamSession.state == StreamState.LIVE)
        # Sessions are not auto-scoped (project_scope.SCOPED_MODELS): a past
        # project has no live cameras, so filter explicitly.
        .where(StreamSession.project_id == scope.project_id)
    )
    result = await db.execute(active_cameras_stmt)
    cameras_active = result.scalar() or 0

    # Cameras: the project's members at any point of the period, so a
    # camera removed mid-project still counts for the time it was in (and a
    # past project is not measured against today's cameras). Rates are per
    # monitored camera-hour: time cameras actually ran inference.
    members = await _member_devices(db, scope, from_time, to_time)
    cameras_total = len(members)
    hours_by_camera = await monitored_hours(db, scope.project_id, from_time, to_time)
    camera_hours = round(sum(hours_by_camera.values()), 2)

    detections_by_status = Counter(_status(r) for r in g.rows)
    totals = AnalyticsTotals(
        violations_total=violations_total,
        violations_open=len(g.by_status["open"]),
        violations_reviewed=len(g.by_status["reviewed"]),
        violations_dismissed=len(g.by_status["dismissed"]),
        violations_resolved=len(g.by_status["resolved"]),
        detections_total=len(g.rows),
        detections_open=detections_by_status["open"],
        detections_reviewed=detections_by_status["reviewed"],
        detections_dismissed=detections_by_status["dismissed"],
        detections_resolved=detections_by_status["resolved"],
        cameras_active=cameras_active,
        cameras_total=cameras_total,
        monitored_camera_hours=camera_hours,
        violations_per_camera_hour=per_camera_hour(violations_total, camera_hours),
        detections_per_camera_hour=per_camera_hour(len(g.rows), camera_hours),
    )

    # Comparison to the previous period of the same length
    period = to_time - from_time
    prev_total = len(rule.group(await _detections(db, from_time - period, from_time)))
    comparison = None
    if prev_total:
        change = violations_total - prev_total
        comparison = AnalyticsComparison(
            violations_total_change=change,
            violations_total_change_percent=round(change / prev_total * 100, 1),
        )

    return AnalyticsSummaryResponse(
        time_range=TimeRange(from_=from_time, to=to_time),
        totals=totals,
        comparison=comparison,
        by_camera=await _camera_breakdown(db, g),
        by_type=_type_breakdown(g),
        by_status=_status_breakdown(g),
        time_series=[
            TimeSeriesBucket(bucket=b.bucket, total=b.total, detections=b.detections, by_type=b.by_type)
            for b in _buckets(g, granularity, rule)
        ],
        generated_at=now,
    )


#: The columns grouping and the breakdowns need.
_LIGHT = (
    Violation.id,
    Violation.device_id,
    Violation.type,
    Violation.type_detail,
    Violation.timestamp,
    Violation.status,
    Violation.severity,
    Violation.confidence,
)


def _status(row) -> str:
    return getattr(row.status, "value", row.status)


def _type(row) -> str:
    return getattr(row.type, "value", row.type)


async def _detections(db: DBSession, from_time: datetime, to_time: datetime, *where) -> list:
    """Detections in [from_time, to_time), light columns."""
    stmt = select(*_LIGHT).where(
        Violation.timestamp >= from_time, Violation.timestamp < to_time, *where
    )
    return list((await db.execute(stmt)).all())


@dataclass
class _Grouped:
    rows: list
    #: All detections grouped.
    groups: list[Incident]
    #: Each status's detections grouped alone, as the Violations page's
    #: status filter groups them; a violation with mixed statuses counts
    #: under each status it has.
    by_status: dict[str, list[Incident]]


def _group(rule: GroupingRule, rows: list) -> _Grouped:
    return _Grouped(
        rows=rows,
        groups=rule.group(rows),
        by_status={
            s.value: rule.group([r for r in rows if _status(r) == s.value]) for s in ViolationStatus
        },
    )


async def _camera_breakdown(db: DBSession, g: _Grouped) -> list[CameraBreakdown]:
    """Per camera: violations, by status, and detections; most first."""
    totals = Counter(i.device_id for i in g.groups)
    if not totals:
        return []
    names = dict(
        (await db.execute(select(Device.id, Device.name).where(Device.id.in_(totals)))).all()
    )
    per_status = {s: Counter(i.device_id for i in groups) for s, groups in g.by_status.items()}
    detections = Counter(r.device_id for r in g.rows)
    return sorted(
        (
            CameraBreakdown(
                camera_id=str(device_id),
                camera_name=names.get(device_id, "Unknown camera"),
                violations_total=n,
                violations_open=per_status["open"][device_id],
                violations_reviewed=per_status["reviewed"][device_id],
                violations_dismissed=per_status["dismissed"][device_id],
                violations_resolved=per_status["resolved"][device_id],
                detections_total=detections[device_id],
            )
            for device_id, n in totals.items()
        ),
        key=lambda c: (-c.violations_total, c.camera_name),
    )


def _type_breakdown(g: _Grouped) -> list[TypeBreakdown]:
    counts = Counter((i.type, i.type_detail) for i in g.groups)
    detections = Counter((_type(r), r.type_detail) for r in g.rows)
    rows = [
        SimpleNamespace(type=t, type_detail=d, count=n, detections=detections[(t, d)])
        for (t, d), n in counts.items()
    ]
    return build_type_breakdown(rows, len(g.groups), ViolationLabeler.current())


def build_type_breakdown(rows, total: int, labeler: ViolationLabeler) -> list[TypeBreakdown]:
    """(type, type_detail, count[, detections]) rows -> labelled breakdown, largest first."""
    breakdown = [
        TypeBreakdown(
            type=getattr(row.type, "value", row.type),
            type_detail=row.type_detail,
            type_display=labeler.combined_label(row.type, row.type_detail),
            type_label=labeler.family_label(row.type),
            detail_label=labeler.detail_label(row.type_detail),
            count=row.count,
            percentage=round((row.count / total * 100) if total > 0 else 0, 1),
            detections=getattr(row, "detections", None),
        )
        for row in rows
    ]
    return sorted(breakdown, key=lambda b: (-b.count, b.type_display))


def _status_breakdown(g: _Grouped) -> list[StatusBreakdown]:
    """Violations per status. Shares are of the status counts' sum, which
    can exceed the total: a violation with mixed statuses counts under each."""
    counts = {s: len(groups) for s, groups in g.by_status.items() if groups}
    detections = Counter(_status(r) for r in g.rows)
    whole = sum(counts.values())
    return sorted(
        (
            StatusBreakdown(
                status=s,
                count=n,
                percentage=round(n / whole * 100, 1) if whole else 0,
                detections=detections[s],
            )
            for s, n in counts.items()
        ),
        key=lambda b: -b.count,
    )


def _bucket_of(ts: datetime, granularity: str, rule: GroupingRule) -> datetime:
    """The bucket start for ts on the site's wall clock (UTC). A day is a
    shift day (the rule's day start, as reports); an hour a local hour."""
    if granularity == "day":
        day = rule.shift_day(ts)
        start = datetime.combine(
            day, time(rule.day_offset // 60, rule.day_offset % 60), tzinfo=rule.tz
        )
    else:
        local = ts.astimezone(rule.tz)
        start = local.replace(second=0, microsecond=0)
        if granularity == "hour":
            start = start.replace(minute=0)
    return start.astimezone(timezone.utc)


@dataclass
class _Bucket:
    bucket: datetime
    total: int = 0
    detections: int = 0
    by_type: dict = field(default_factory=dict)
    by_status: dict = field(default_factory=dict)


def _buckets(g: _Grouped, granularity: str, rule: GroupingRule) -> list[_Bucket]:
    """Violations per bucket, each in the bucket it started in."""
    out: dict[datetime, _Bucket] = {}

    def at(ts):
        key = _bucket_of(ts, granularity, rule)
        return out.setdefault(key, _Bucket(key))

    for inc in g.groups:
        b = at(inc.first_at)
        b.total += 1
        b.by_type[inc.type] = b.by_type.get(inc.type, 0) + 1
    for s, groups in g.by_status.items():
        for inc in groups:
            b = at(inc.first_at)
            b.by_status[s] = b.by_status.get(s, 0) + 1
    for r in g.rows:
        at(r.timestamp).detections += 1
    return [out[k] for k in sorted(out)]


@router.get(
    "/analytics/violations/trends",
    response_model=ViolationTrendsResponse,
    status_code=status.HTTP_200_OK,
    summary="Violation trends analytics",
    description="Returns violation trends over time with granularity control. Per analytics-design.md §8.2.",
    responses={
        200: {"model": ViolationTrendsResponse, "description": "Violation trends"},
        500: {"model": ErrorResponse, "description": "Internal server error"},
    },
)
async def get_violations_trends(
    db: DBSession,
    from_time: datetime | None = Query(
        None, alias="from", description="Start of time range (ISO 8601)"
    ),
    to_time: datetime | None = Query(
        None, alias="to", description="End of time range (ISO 8601)"
    ),
    granularity: Literal["minute", "hour", "day"] = Query(
        "hour", description="Time bucket granularity"
    ),
    camera_id: str | None = Query(None, description="Filter by camera ID"),
    violation_type: str | None = Query(None, description="Filter by violation type"),
) -> ViolationTrendsResponse:
    """Get violation trends over time.

    Returns time-bucketed violation counts with breakdowns by type and status.

    Args:
        db: Database session
        from_time: Start of time range (default: 24h ago)
        to_time: End of time range (default: now)
        granularity: Time bucket size (minute, hour, or day)
        camera_id: Optional camera filter
        violation_type: Optional violation type filter

    Returns:
        Violation trends data
    """
    now = datetime.now(timezone.utc)
    to_time = to_time or now
    from_time = from_time or (to_time - timedelta(hours=24))

    logger.info(
        "Violation trends requested",
        from_time=from_time.isoformat(),
        to_time=to_time.isoformat(),
        granularity=granularity,
        camera_id=camera_id,
        violation_type=violation_type,
    )

    where = []
    if camera_id:
        where.append(Violation.device_id == camera_id)
    if violation_type:
        where.append(Violation.type == violation_type)

    rule = await load_grouping_rule(db)
    g = _group(rule, await _detections(db, from_time, to_time, *where))
    data = [
        ViolationTrendBucket(
            bucket=b.bucket,
            total=b.total,
            detections=b.detections,
            by_type=b.by_type,
            by_status=b.by_status,
        )
        for b in _buckets(g, granularity, rule)
        if b.total
    ]

    return ViolationTrendsResponse(
        time_range=TimeRange(from_=from_time, to=to_time),
        granularity=granularity,
        data=data,
        generated_at=now,
    )


#: Longest range served at each granularity; longer ranges use the next one up.
PEOPLE_COUNT_MAX_SPAN = {"minute": timedelta(days=2), "hour": timedelta(days=93)}


def people_count_granularity(granularity: str, source: str, span: timedelta) -> str:
    if granularity == "minute" and (source != pc.SOURCE_MINUTES or span > PEOPLE_COUNT_MAX_SPAN["minute"]):
        granularity = "hour"
    if granularity == "hour" and span > PEOPLE_COUNT_MAX_SPAN["hour"]:
        granularity = "day"
    return granularity


#: Per manway: Inside, then At entrance, then cameras without a role.
_ROLE_ORDER = {"Inside": 0, "At entrance": 1}


def _series_order(series: list[PeopleCountSeries], group: str) -> list[PeopleCountSeries]:
    if group == "camera":
        return series
    return sorted(series, key=lambda s: (s.area or pc.UNASSIGNED_AREA, _ROLE_ORDER.get(s.role or "", 2), s.label))


def _device_area(d: Device) -> str | None:
    return (d.manway or "").strip() or None


@router.get(
    "/analytics/people-count",
    response_model=PeopleCountResponse,
    status_code=status.HTTP_200_OK,
    summary="People count over time",
    description=(
        "Max and average people count per camera over time, and the peak per shift, from "
        "count-only models (people_count). group=area keeps each manway's cameras apart, "
        "labelled Inside (IN) and At entrance (OUT); they are never combined. Buckets and shifts follow the "
        "site's shift schedule and time zone. Cameras with no count data are listed in "
        "no_data, never reported as zero."
    ),
    responses={
        200: {"model": PeopleCountResponse, "description": "People count history"},
        500: {"model": ErrorResponse, "description": "Internal server error"},
    },
)
async def get_people_count(
    db: DBSession,
    scope: ProjectScopeDep,
    from_time: datetime | None = Query(None, alias="from", description="Start of time range (ISO 8601)"),
    to_time: datetime | None = Query(None, alias="to", description="End of time range (ISO 8601)"),
    granularity: Literal["minute", "hour", "day"] = Query("hour", description="Time bucket granularity"),
    group: Literal["camera", "area"] = Query("camera", description="Series per camera, or per manway and camera (Inside / At entrance)"),
    camera_id: list[UUID] | None = Query(None, description="Only these cameras (repeatable)"),
    area: str | None = Query(None, max_length=64, description="Only this manway"),
    model_id: str = Query(pc.DEFAULT_COUNT_MODEL, max_length=64, description="Count model"),
) -> PeopleCountResponse:
    now = datetime.now(timezone.utc)
    to_time = to_time or now
    from_time = from_time or (to_time - timedelta(hours=24))
    schedule = await ShiftService(db).get_schedule()
    source = pc.source_for(from_time, now)
    used = people_count_granularity(granularity, source, to_time - from_time)
    f = pc.CountFilter(
        project_id=scope.project_id,
        model_id=model_id,
        device_ids=tuple(camera_id or ()),
        area=area,
    )
    common = dict(start=from_time, end=to_time, group=group, schedule=schedule, f=f, source=source)

    rows = await pc.aggregate(db, by=used, **common)
    labels = pc.camera_labels(rows)
    series: dict[str, PeopleCountSeries] = {}
    for r in rows:
        s = series.get(r["key"])
        if s is None:
            s = series[r["key"]] = PeopleCountSeries(key=r["key"], label=r["key"], camera_id=r["device"])
        # rows are in time order: latest stamp wins
        s.area, s.camera_name, s.in_out = r["area"], r["name"], r["in_out"]
        s.role = pc.role_label(r["in_out"])
        s.label = (
            (r["name"] or r["key"]) if group == "camera"
            else f"{r['area'] or pc.UNASSIGNED_AREA} · {labels[r['key']]}"
        )
        s.points.append(PeopleCountPoint(
            bucket=r["bucket"], max_count=r["max_count"], avg_count=round(r["avg_count"], 2),
            peak_at=r["peak_at"], samples=r["samples"],
        ))

    shift_peaks = []
    for r in await pc.aggregate(db, by=pc.BY_SHIFT, **common):
        if r["shift"] is None:  # schedule changed since; minute outside every shift
            continue
        start, end = pc.shift_window(r["shift_day"], r["shift"], schedule)
        shift_peaks.append(PeopleCountShiftPeak(
            key=r["key"],
            label=series[r["key"]].label if r["key"] in series else (r["name"] or r["key"]),
            shift_day=r["shift_day"].isoformat(),
            shift=r["shift"],
            shift_start=start,
            shift_end=end,
            max_count=r["max_count"],
            peak_at=r["peak_at"],
            avg_count=round(r["avg_count"], 2),
        ))
    shift_peaks.sort(key=lambda p: (-p.shift_start.timestamp(), p.label))  # newest shift first

    # Cameras in scope that never counted in the period: "no count data", not zero.
    with_data = await pc.devices_with_data(db, start=from_time, end=to_time, f=f, source=source)
    wanted = set(camera_id or ())
    no_data = []
    for d in await _member_devices(db, scope, from_time, to_time):
        if d.id in with_data or (wanted and d.id not in wanted):
            continue
        if area is not None and (_device_area(d) or pc.UNASSIGNED_AREA) != area.strip():
            continue
        no_data.append(PeopleCountCamera(
            camera_id=str(d.id), camera_name=d.display_name or d.name, area=_device_area(d),
        ))

    return PeopleCountResponse(
        time_range=TimeRange(from_=from_time, to=to_time),
        granularity=used,
        group=group,
        source=source,
        model_id=model_id,
        timezone=schedule.timezone,
        series=_series_order(list(series.values()), group),
        shift_peaks=shift_peaks,
        no_data=no_data,
        generated_at=now,
    )


@router.get(
    "/analytics/devices/status",
    response_model=DeviceStatusResponse,
    status_code=status.HTTP_200_OK,
    summary="Device status analytics",
    description="Returns per-device analytics summary. Per analytics-design.md §8.2.",
    responses={
        200: {"model": DeviceStatusResponse, "description": "Device status analytics"},
        500: {"model": ErrorResponse, "description": "Internal server error"},
    },
)
async def get_devices_status(
    db: DBSession,
    scope: ProjectScopeDep,
    from_time: datetime | None = Query(
        None, alias="from", description="Start of time range (ISO 8601)"
    ),
    to_time: datetime | None = Query(
        None, alias="to", description="End of time range (ISO 8601)"
    ),
) -> DeviceStatusResponse:
    """Get device status analytics.

    Returns per-device violation breakdown and summary.

    Args:
        db: Database session
        from_time: Start of time range (default: 24h ago)
        to_time: End of time range (default: now)

    Returns:
        Device status analytics
    """
    now = datetime.now(timezone.utc)
    to_time = to_time or now
    from_time = from_time or (to_time - timedelta(hours=24))

    logger.info(
        "Device status analytics requested",
        from_time=from_time.isoformat(),
        to_time=to_time.isoformat(),
    )

    # Query per-device statistics
    # For each device, get: violation counts by status, by type, avg confidence, last violation time
    devices_data = []

    # The project's cameras during the period (membership), including
    # cameras removed mid-project for the time they were in, and members
    # with no violations (a quiet camera is information too).
    all_devices = await _member_devices(db, scope, from_time, to_time)
    hours_by_camera = await monitored_hours(db, scope.project_id, from_time, to_time)

    rule = await load_grouping_rule(db)
    rows = await _detections(db, from_time, to_time)
    g = _group(rule, rows)
    groups_of: dict = {}
    for inc in g.groups:
        groups_of.setdefault(inc.device_id, []).append(inc)
    status_of: dict = {}
    for s_value, groups in g.by_status.items():
        for inc in groups:
            per = status_of.setdefault(inc.device_id, {})
            per[s_value] = per.get(s_value, 0) + 1
    rows_of: dict = {}
    for r in rows:
        rows_of.setdefault(r.device_id, []).append(r)

    total_violations = 0
    total_detections = 0
    for device in all_devices:
        hours = round(hours_by_camera.get(device.id, 0.0), 2)
        detections = rows_of.get(device.id, [])
        if not detections:
            devices_data.append(DeviceAnalytics(
                camera_id=str(device.id),
                camera_name=device.name,
                monitored_hours=hours,
                violations_per_camera_hour=per_camera_hour(0, hours),
            ))
            continue
        groups = groups_of.get(device.id, [])
        total_violations += len(groups)
        total_detections += len(detections)
        devices_data.append(
            DeviceAnalytics(
                camera_id=str(device.id),
                camera_name=device.name,
                violations_total=len(groups),
                violations_by_status=status_of.get(device.id, {}),
                violations_by_type=dict(Counter(i.type for i in groups)),
                avg_confidence=round(sum(r.confidence for r in detections) / len(detections), 2),
                last_violation_at=max(r.timestamp for r in detections),
                detections_total=len(detections),
                monitored_hours=hours,
                violations_per_camera_hour=per_camera_hour(len(groups), hours),
            )
        )

    # Sort by violation count (descending)
    devices_data.sort(key=lambda d: d.violations_total, reverse=True)

    # Count active cameras
    active_cameras_stmt = (
        select(func.count(func.distinct(StreamSession.device_id)))
        .select_from(StreamSession)
        .where(StreamSession.state == StreamState.LIVE)
        # Sessions are not auto-scoped (project_scope.SCOPED_MODELS): a past
        # project has no live cameras, so filter explicitly.
        .where(StreamSession.project_id == scope.project_id)
    )
    active_result = await db.execute(active_cameras_stmt)
    active_cameras = active_result.scalar() or 0

    camera_hours = round(sum(hours_by_camera.get(d.id, 0.0) for d in all_devices), 2)
    summary = DeviceStatusSummary(
        total_violations=total_violations,
        total_detections=total_detections,
        total_cameras=len(all_devices),
        active_cameras=active_cameras,
        monitored_camera_hours=camera_hours,
        violations_per_camera_hour=per_camera_hour(total_violations, camera_hours),
    )

    return DeviceStatusResponse(
        time_range=TimeRange(from_=from_time, to=to_time),
        devices=devices_data,
        summary=summary,
        generated_at=now,
    )


@router.post(
    "/analytics/export",
    status_code=status.HTTP_200_OK,
    summary="Export analytics data",
    description="Generate and download analytics export in CSV, XLSX, or PDF format. Per analytics-design.md §8.2.",
    responses={
        200: {"description": "Export file download"},
        400: {"model": ErrorResponse, "description": "Invalid export configuration"},
        503: {"model": ErrorResponse, "description": "Export generation failed"},
    },
)
async def export_analytics(
    db: DBSession,
    request: ExportRequest,
) -> Response:
    """Export analytics data.

    Generates a downloadable file in the requested format (CSV, XLSX, or PDF)
    containing violations data matching the specified filters.

    Args:
        db: Database session
        request: Export configuration

    Returns:
        Binary file download with appropriate Content-Type and Content-Disposition
    """
    from_time = request.time_range.from_
    to_time = request.time_range.to

    # Validate time range
    max_range_days = 90
    if (to_time - from_time).days > max_range_days:
        logger.warning(
            "Export time range exceeds maximum",
            from_time=from_time.isoformat(),
            to_time=to_time.isoformat(),
            max_days=max_range_days,
        )
        return Response(
            content='{"error":"INVALID_EXPORT_CONFIG","error_description":"Time range exceeds maximum allowed (90 days)","status_code":400}',
            status_code=400,
            media_type="application/json",
        )

    logger.info(
        "Export requested",
        format=request.format,
        from_time=from_time.isoformat(),
        to_time=to_time.isoformat(),
        scope_all=request.scope.all,
    )

    try:
        # Initialize export service
        product = await get_active_brand(db)
        export_service = ExportService(db, file_prefix=file_slug(product.product_name))

        # Prepare filters
        camera_ids = None if request.scope.all else request.scope.camera_ids or None
        violation_types = None if request.scope.all else request.scope.violation_types or None
        statuses = None if request.scope.all else request.scope.statuses or None

        # Generate export
        file_bytes, content_type, filename = await export_service.export_violations(
            format=request.format,
            from_time=from_time,
            to_time=to_time,
            camera_ids=camera_ids,
            violation_types=violation_types,
            statuses=statuses,
            include_headers=request.options.include_headers,
            include_timestamps=request.options.include_timestamps,
            include_raw_confidence=request.options.include_raw_confidence,
            include_evidence_urls=request.options.include_evidence_urls,
            include_bounding_boxes=request.options.include_bounding_boxes,
        )

        logger.info(
            "Export generated",
            format=request.format,
            filename=filename,
            size_bytes=len(file_bytes),
        )

        # Return file as download
        return Response(
            content=file_bytes,
            media_type=content_type,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    except Exception as e:
        logger.error(
            "Export generation failed",
            error=str(e),
            format=request.format,
        )
        return Response(
            content='{"error":"EXPORT_GENERATION_FAILED","error_description":"Could not generate export. Please try again.","status_code":503}',
            status_code=503,
            media_type="application/json",
        )
