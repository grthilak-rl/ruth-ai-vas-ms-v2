/**
 * Analytics Domain Types
 *
 * Aligned with analytics-design.md §8 and backend schemas.
 * Per F6 §6 Analytics Domain.
 */

export interface TimeRange {
  from: string; // ISO 8601
  to: string; // ISO 8601
}

/**
 * violations_* count violations: detections grouped by the site rule (same
 * camera and type, 5 min gap, 60 min cap, never across a shift day), as on
 * the Violations page and in reports. A status count groups that status's
 * detections alone, like the Violations page's status filter.
 * detections_* are the individual records behind them (absent from older
 * backends).
 */
export interface AnalyticsTotals {
  violations_total: number;
  violations_open: number;
  violations_reviewed: number;
  violations_dismissed: number;
  violations_resolved: number;
  cameras_active: number;
  /** Cameras that were members of the project at any point of the period. */
  cameras_total: number;
  /** Hours the project's cameras ran AI detection in the period. */
  monitored_camera_hours: number;
  /** Violations per monitored camera-hour; null when nothing was monitored. */
  violations_per_camera_hour: number | null;
  detections_total?: number;
  detections_open?: number;
  detections_reviewed?: number;
  detections_dismissed?: number;
  detections_resolved?: number;
  detections_per_camera_hour?: number | null;
}

export interface AnalyticsComparison {
  violations_total_change: number;
  violations_total_change_percent: number;
}

export interface CameraBreakdown {
  camera_id: string;
  camera_name: string;
  violations_total: number;
  violations_open: number;
  violations_reviewed: number;
  violations_dismissed: number;
  violations_resolved: number;
  detections_total?: number;
}

export interface TypeBreakdown {
  /** Family (fall_detected, ppe_violation, ...) */
  type: string;
  /** Specific type within the family; null/absent for a family-only row */
  type_detail?: string | null;
  /** "PPE Violation · Missing gloves", or just "Fall Detected" */
  type_display: string;
  /** Family label ("PPE Violation"); absent from older backends */
  type_label?: string;
  /** Specific label ("Missing gloves"); null for a family-only row */
  detail_label?: string | null;
  count: number;
  percentage: number;
  detections?: number | null;
}

export interface StatusBreakdown {
  status: string;
  count: number;
  percentage: number;
  detections?: number | null;
}

export interface TimeSeriesBucket {
  bucket: string; // ISO 8601
  total: number;
  detections?: number;
  by_type: Record<string, number>;
}

export interface AnalyticsSummaryResponse {
  time_range: TimeRange;
  totals: AnalyticsTotals;
  comparison: AnalyticsComparison | null;
  by_camera: CameraBreakdown[];
  by_type: TypeBreakdown[];
  by_status: StatusBreakdown[];
  time_series: TimeSeriesBucket[];
  generated_at: string; // ISO 8601
}

// Violation Trends API

export interface ViolationTrendBucket {
  bucket: string; // ISO 8601
  total: number;
  by_type: Record<string, number>;
  by_status: Record<string, number>;
}

export interface ViolationTrendsResponse {
  time_range: TimeRange;
  granularity: 'minute' | 'hour' | 'day';
  data: ViolationTrendBucket[];
  generated_at: string; // ISO 8601
}

// Device Status API

export interface DeviceAnalytics {
  camera_id: string;
  camera_name: string;
  violations_total: number;
  violations_by_status: Record<string, number>;
  violations_by_type: Record<string, number>;
  avg_confidence: number;
  last_violation_at: string | null; // ISO 8601
  detections_total?: number;
  monitored_hours: number;
  violations_per_camera_hour: number | null;
}

export interface DeviceStatusSummary {
  total_violations: number;
  total_detections?: number;
  total_cameras: number;
  active_cameras: number;
  monitored_camera_hours: number;
  violations_per_camera_hour: number | null;
}

export interface DeviceStatusResponse {
  time_range: TimeRange;
  devices: DeviceAnalytics[];
  summary: DeviceStatusSummary;
  generated_at: string; // ISO 8601
}

// Export API

export type ExportFormat = 'csv' | 'xlsx' | 'pdf';

export interface ExportScope {
  all: boolean;
  camera_ids?: string[];
  violation_types?: string[];
  statuses?: string[];
}

export interface ExportOptions {
  include_headers: boolean;
  include_timestamps: boolean;
  include_raw_confidence: boolean;
  include_evidence_urls: boolean;
  include_bounding_boxes: boolean;
}

export interface ExportRequest {
  format: ExportFormat;
  time_range: TimeRange;
  scope: ExportScope;
  options: ExportOptions;
}

// Time range presets

export type TimeRangePreset = '24h' | '7d' | '30d' | 'custom';

export interface TimeRangeSelection {
  preset: TimeRangePreset;
  from?: Date;
  to?: Date;
}

// Chart data helpers

export interface ChartDataPoint {
  label: string;
  value: number;
}

export interface LineChartSeries {
  name: string;
  data: Array<{ x: Date; y: number }>;
  color?: string;
}

// ============================================================================
// People count (GET /api/v1/analytics/people-count)
// ============================================================================

export type PeopleCountGranularity = 'minute' | 'hour' | 'day';
export type PeopleCountGroup = 'camera' | 'area';

export interface PeopleCountPoint {
  bucket: string; // ISO 8601, bucket start on the site's clock
  max_count: number;
  avg_count: number;
  peak_at: string; // ISO 8601
  samples: number;
}

export interface PeopleCountSeries {
  key: string; // camera id (group=camera) or "manway|camera id" (group=area)
  label: string; // camera name; per manway "MW01 · Inside" / "MW01 · At entrance"
  area: string | null;
  camera_id: string | null;
  camera_name: string | null;
  in_out: string | null; // IN / OUT at the manway
  role: string | null; // "Inside" (IN), "At entrance" (OUT)
  points: PeopleCountPoint[]; // buckets with data only: a gap is no data, not zero
}

export interface PeopleCountShiftPeak {
  key: string;
  label: string;
  shift_day: string; // YYYY-MM-DD
  shift: string;
  shift_start: string; // ISO 8601
  shift_end: string; // ISO 8601
  max_count: number;
  peak_at: string; // ISO 8601
  avg_count: number;
}

export interface PeopleCountCamera {
  camera_id: string;
  camera_name: string;
  area: string | null;
}

export interface PeopleCountResponse {
  time_range: TimeRange;
  granularity: PeopleCountGranularity; // may be coarser than asked for long ranges
  group: PeopleCountGroup;
  source: 'minutes' | 'hours';
  model_id: string;
  timezone: string;
  series: PeopleCountSeries[];
  shift_peaks: PeopleCountShiftPeak[];
  no_data: PeopleCountCamera[]; // cameras with no count data in the period
  generated_at: string; // ISO 8601
}
