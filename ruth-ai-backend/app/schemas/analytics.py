"""Pydantic schemas for analytics API endpoints.

From API Contract - Analytics APIs.
Aligned with F6 §6 Analytics Domain and analytics-design.md Section 8.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class AnalyticsNotImplementedResponse(BaseModel):
    """Response for unimplemented analytics endpoints."""

    message: str = Field(
        default="Analytics endpoints not yet implemented",
        description="Status message",
    )
    endpoint: str = Field(..., description="Requested endpoint")
    phase: str = Field(default="Phase 4", description="Implementation phase")


class TimeRange(BaseModel):
    """Time range for analytics queries."""

    from_: datetime = Field(..., alias="from", description="Start of time range")
    to: datetime = Field(..., description="End of time range")

    class Config:
        populate_by_name = True


class AnalyticsTotals(BaseModel):
    """Analytics totals breakdown.

    Aligned with F6 §6.1 AnalyticsTotals interface and analytics-design.md §8.1.
    """

    violations_total: int = Field(default=0, description="Total violation count")
    violations_open: int = Field(default=0, description="Open violations count")
    violations_reviewed: int = Field(default=0, description="Reviewed violations count")
    violations_dismissed: int = Field(
        default=0, description="Dismissed violations count"
    )
    violations_resolved: int = Field(default=0, description="Resolved violations count")
    monitored_camera_hours: float = Field(
        default=0.0, description="Hours the project's cameras ran inference in the period (stream sessions)"
    )
    violations_per_camera_hour: float | None = Field(
        default=None, description="Violations per monitored camera-hour; null when nothing was monitored"
    )
    cameras_active: int = Field(default=0, description="Active cameras count")
    cameras_total: int = Field(default=0, description="Total cameras count")
    # violations_* count violations: detections grouped by the site rule
    # (incidents.GroupingRule), as on the Violations page and in reports.
    # A status count groups that status's detections alone, as the page's
    # status filter does. detections_* are the raw rows behind them.
    detections_total: int = Field(default=0, description="Detections (raw records) in range")
    detections_open: int = Field(default=0, description="Open detections")
    detections_reviewed: int = Field(default=0, description="Reviewed detections")
    detections_dismissed: int = Field(default=0, description="Dismissed detections")
    detections_resolved: int = Field(default=0, description="Resolved detections")
    detections_per_camera_hour: float | None = Field(
        default=None, description="Detections per monitored camera-hour; null when not monitored"
    )


class AnalyticsComparison(BaseModel):
    """Comparison to previous period."""

    violations_total_change: int = Field(
        default=0, description="Change in total violations vs previous period"
    )
    violations_total_change_percent: float = Field(
        default=0.0, description="Percentage change vs previous period"
    )


class CameraBreakdown(BaseModel):
    """Per-camera violation breakdown."""

    camera_id: str = Field(..., description="Camera UUID")
    camera_name: str = Field(..., description="Camera name")
    violations_total: int = Field(default=0, description="Total violations")
    violations_open: int = Field(default=0, description="Open violations")
    violations_reviewed: int = Field(default=0, description="Reviewed violations")
    violations_dismissed: int = Field(default=0, description="Dismissed violations")
    violations_resolved: int = Field(default=0, description="Resolved violations")
    detections_total: int = Field(default=0, description="Detections behind them")


class TypeBreakdown(BaseModel):
    """Violation type breakdown."""

    type: str = Field(..., description="Violation type identifier (family)")
    type_detail: str | None = Field(
        None,
        description="Specific type within the family; null for the family's rows with none",
    )
    type_display: str = Field(
        ..., description="Human-readable name, e.g. 'PPE Violation · Missing gloves'"
    )
    type_label: str = Field("", description="Family label, e.g. 'PPE Violation'")
    detail_label: str | None = Field(
        None, description="Specific label, e.g. 'Missing gloves'; null for a family-only row"
    )
    count: int = Field(..., description="Number of violations")
    percentage: float = Field(..., description="Percentage of total (0-100)")
    detections: int | None = Field(default=None, description="Detections behind them")


class StatusBreakdown(BaseModel):
    """Violation status breakdown."""

    status: str = Field(..., description="Violation status")
    count: int = Field(..., description="Number of violations")
    percentage: float = Field(..., description="Percentage of total (0-100)")
    detections: int | None = Field(default=None, description="Detections behind them")


class TimeSeriesBucket(BaseModel):
    """Time series data bucket."""

    bucket: datetime = Field(..., description="Time bucket timestamp")
    total: int = Field(default=0, description="Total violations in this bucket")
    detections: int = Field(default=0, description="Detections in this bucket")
    by_type: dict[str, int] = Field(
        default_factory=dict, description="Breakdown by type"
    )


class AnalyticsSummaryResponse(BaseModel):
    """Response schema for GET /api/v1/analytics/summary.

    Aligned with F6 §6.1 AnalyticsSummaryResponse interface and analytics-design.md §8.1.
    """

    time_range: TimeRange = Field(..., description="Query time range")
    totals: AnalyticsTotals = Field(..., description="Aggregated counts")
    comparison: AnalyticsComparison | None = Field(
        None, description="Comparison to previous period"
    )
    by_camera: list[CameraBreakdown] = Field(
        default_factory=list, description="Per-camera breakdown"
    )
    by_type: list[TypeBreakdown] = Field(
        default_factory=list, description="By violation type"
    )
    by_status: list[StatusBreakdown] = Field(
        default_factory=list, description="By status"
    )
    time_series: list[TimeSeriesBucket] = Field(
        default_factory=list, description="Time series data"
    )
    generated_at: datetime = Field(..., description="When summary was computed")


# Violations Trends API (§8.2)


class ViolationTrendBucket(BaseModel):
    """Trend data bucket with status breakdown."""

    bucket: datetime = Field(..., description="Time bucket timestamp")
    total: int = Field(default=0, description="Total violations in this bucket")
    detections: int = Field(default=0, description="Detections in this bucket")
    by_type: dict[str, int] = Field(
        default_factory=dict, description="Breakdown by type"
    )
    by_status: dict[str, int] = Field(
        default_factory=dict, description="Breakdown by status"
    )


class ViolationTrendsResponse(BaseModel):
    """Response for GET /api/v1/analytics/violations/trends."""

    time_range: TimeRange = Field(..., description="Query time range")
    granularity: Literal["minute", "hour", "day"] = Field(
        ..., description="Time bucket granularity"
    )
    data: list[ViolationTrendBucket] = Field(..., description="Trend data")
    generated_at: datetime = Field(..., description="When data was computed")


# Device Status API (§8.2)


class DeviceAnalytics(BaseModel):
    """Analytics for a single device."""

    camera_id: str = Field(..., description="Camera UUID")
    camera_name: str = Field(..., description="Camera name")
    violations_total: int = Field(default=0, description="Total violations")
    violations_by_status: dict[str, int] = Field(
        default_factory=dict, description="Violations by status"
    )
    violations_by_type: dict[str, int] = Field(
        default_factory=dict, description="Violations by type"
    )
    avg_confidence: float = Field(default=0.0, description="Average confidence score")
    last_violation_at: datetime | None = Field(
        None, description="Timestamp of last violation"
    )
    detections_total: int = Field(default=0, description="Detections behind them")
    monitored_hours: float = Field(default=0.0, description="Hours this camera ran inference in the period")
    violations_per_camera_hour: float | None = Field(
        default=None, description="Violations per monitored camera-hour; null when not monitored"
    )


class DeviceStatusSummary(BaseModel):
    """Overall device status summary."""

    total_violations: int = Field(default=0, description="Total violations")
    total_detections: int = Field(default=0, description="Detections behind them")
    total_cameras: int = Field(default=0, description="Total cameras")
    active_cameras: int = Field(default=0, description="Active cameras")
    monitored_camera_hours: float = Field(default=0.0, description="Monitored camera-hours in the period")
    violations_per_camera_hour: float | None = Field(
        default=None, description="Violations per monitored camera-hour; null when nothing was monitored"
    )


class DeviceStatusResponse(BaseModel):
    """Response for GET /api/v1/analytics/devices/status."""

    time_range: TimeRange = Field(..., description="Query time range")
    devices: list[DeviceAnalytics] = Field(..., description="Per-device analytics")
    summary: DeviceStatusSummary = Field(..., description="Overall summary")
    generated_at: datetime = Field(..., description="When data was computed")


# Export API (§8.2)


class ExportScope(BaseModel):
    """Scope definition for exports."""

    all: bool = Field(default=True, description="Export all violations")
    camera_ids: list[str] = Field(default_factory=list, description="Filter by cameras")
    violation_types: list[str] = Field(
        default_factory=list, description="Filter by types"
    )
    statuses: list[str] = Field(default_factory=list, description="Filter by statuses")


class ExportOptions(BaseModel):
    """Export format-specific options."""

    include_headers: bool = Field(default=True, description="Include column headers")
    include_timestamps: bool = Field(
        default=True, description="Include ISO 8601 timestamps"
    )
    include_raw_confidence: bool = Field(
        default=False, description="Include raw confidence scores"
    )
    include_evidence_urls: bool = Field(
        default=False, description="Include evidence URLs"
    )
    include_bounding_boxes: bool = Field(
        default=False, description="Include bounding box coordinates"
    )


class ExportRequest(BaseModel):
    """Request for POST /api/v1/analytics/export."""

    format: Literal["csv", "xlsx", "pdf"] = Field(..., description="Export format")
    time_range: TimeRange = Field(..., description="Time range to export")
    scope: ExportScope = Field(
        default_factory=ExportScope, description="Data scope filters"
    )
    options: ExportOptions = Field(
        default_factory=ExportOptions, description="Format-specific options"
    )


# ---------------------------------------------------------------------------
# People count (GET /analytics/people-count)
# ---------------------------------------------------------------------------


class PeopleCountPoint(BaseModel):
    """One bucket of one series. Buckets without count data are absent."""

    bucket: datetime = Field(..., description="Bucket start (UTC), on the site's clock")
    max_count: int = Field(..., description="Highest count in the bucket")
    avg_count: float = Field(..., description="Average count over the bucket's stored minutes")
    peak_at: datetime = Field(..., description="When max_count was first reached")
    samples: int = Field(..., description="Model results the bucket is made of")


class PeopleCountSeries(BaseModel):
    """Count over time for one camera (per manway: one camera at that manway; never combined)."""

    key: str = Field(..., description='Camera ID (group=camera) or "manway|camera ID" (group=area)')
    label: str = Field(
        ..., description='Camera name (group=camera); "<manway> · Inside" / "<manway> · At entrance" (group=area)'
    )
    area: str | None = Field(None, description="Manway (latest stamped); null if none")
    camera_id: str | None = Field(None, description="Camera ID")
    camera_name: str | None = Field(None, description="Camera name (latest stamped)")
    in_out: str | None = Field(None, description="Camera's role at the manway: IN or OUT (latest stamped)")
    role: str | None = Field(None, description='"Inside" (IN), "At entrance" (OUT), else null')
    points: list[PeopleCountPoint] = Field(default_factory=list, description="Buckets with data")


class PeopleCountShiftPeak(BaseModel):
    """Peak of one series in one shift occurrence."""

    key: str = Field(..., description="Series key")
    label: str = Field(..., description="Series label")
    shift_day: str = Field(..., description="Shift day (YYYY-MM-DD)")
    shift: str = Field(..., description='Shift name ("Continuous" without shifts)')
    shift_start: datetime = Field(..., description="Shift start (UTC)")
    shift_end: datetime = Field(..., description="Shift end (UTC)")
    max_count: int = Field(..., description="Peak count in the shift")
    peak_at: datetime = Field(..., description="When the peak was first reached")
    avg_count: float = Field(..., description="Average count over the shift's data")


class PeopleCountCamera(BaseModel):
    """A camera with no count data in the period (not running a count model)."""

    camera_id: str = Field(..., description="Camera ID")
    camera_name: str = Field(..., description="Camera name")
    area: str | None = Field(None, description="Manway")


class PeopleCountResponse(BaseModel):
    """Response for GET /api/v1/analytics/people-count."""

    time_range: TimeRange = Field(..., description="Requested range")
    granularity: Literal["minute", "hour", "day"] = Field(
        ..., description="Granularity used (minute/hour fall back to coarser ones for long ranges)"
    )
    group: Literal["camera", "area"] = Field(..., description="Series per camera or per manway")
    source: Literal["minutes", "hours"] = Field(
        ..., description="minutes inside minute retention (90 days), else the hourly rollup"
    )
    model_id: str = Field(..., description="Count model")
    timezone: str = Field(..., description="Site time zone used for buckets and shifts")
    series: list[PeopleCountSeries] = Field(default_factory=list, description="Series with data")
    shift_peaks: list[PeopleCountShiftPeak] = Field(
        default_factory=list, description="Peak per series and shift occurrence, newest first"
    )
    no_data: list[PeopleCountCamera] = Field(
        default_factory=list, description="Cameras in scope with no count data in the period"
    )
    generated_at: datetime = Field(..., description="When the response was built")
