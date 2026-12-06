import type {
  ConfidenceLevel,
  Device,
  Severity,
  ViolationBulkFilter,
  ViolationStatus,
  ViolationsQueryParams,
} from '../../state/api';
import { typeFilterToParams } from '../../utils/violationLabels';
import { SEVERITY_LEVELS } from '../../utils/violationDisplay';

/**
 * Filter state interface
 */
export interface AlertFilters {
  /** Selected statuses (empty = all) */
  statuses: ViolationStatus[];
  /**
   * Date range. Relative ranges ("last 7 days") are resolved when the list
   * is fetched, so a bookmarked or shared link stays relative instead of
   * freezing the dates it was made on.
   */
  range: DateRange;
  /** Custom range start, YYYY-MM-DD in local time (range === 'custom') */
  dateFrom: string | null;
  /** Custom range end, YYYY-MM-DD in local time, inclusive (range === 'custom') */
  dateTo: string | null;
  /** Selected camera ID (null = all) */
  cameraId: string | null;
  /**
   * Selected violation type ('' = all): a family ('ppe_violation') or one
   * specific type ('ppe_violation:missing_gloves'). See violationLabels.
   */
  violationType: string;
  /** Selected severities (empty = all) */
  severities: Severity[];
  /**
   * Selected confidence buckets (empty = all). Applied to each violation
   * before grouping, like every other filter, so an incident holds only the
   * members that match.
   */
  confidences: ConfidenceLevel[];
  /** Selected camera area / manway (null = all) */
  area: string | null;
}


export type DateRange = 'today' | 'shift' | '7d' | '30d' | 'all' | 'custom';

/**
 * The site's clock, from GET /shifts/current, for the presets that follow
 * it. "Today" is the current shift day, exactly as reports define a day:
 * from the first shift's start (site time zone; midnight without shifts) to
 * the same time the next day, so at 02:00 it is still yesterday's shift
 * day. "Last 7 / 30 days" are that many shift days, today's included.
 * "Current shift" is the shift window. The server resolves all of them.
 */
export interface SiteClock {
  /** IANA time zone, e.g. "Asia/Kolkata". */
  timeZone?: string;
  /** The current shift window (ISO, start inclusive). */
  shift?: { start: string; end: string; name?: string } | null;
  /** Start of the current shift day (ISO). */
  dayStart?: string;
  /** Local time shift days start, "07:00" ("00:00" without shifts). */
  dayStartTime?: string;
}

/**
 * Default filter state: open violations from the last 7 days. The window
 * keeps incident grouping cheap as history grows; widen it with the date
 * filter.
 */
export const DEFAULT_FILTERS: AlertFilters = {
  statuses: ['open'], // Default to open violations
  range: '7d',
  dateFrom: null,
  dateTo: null,
  cameraId: null,
  violationType: '',
  severities: [],
  confidences: [],
  area: null,
};

export const PAGE_SIZE_OPTIONS = [10, 25, 50];
export const DEFAULT_PAGE_SIZE = 10;

const STATUSES: ViolationStatus[] = ['open', 'reviewed', 'dismissed', 'resolved'];
/** Most to least confident, as the sidebar lists them. */
export const CONFIDENCE_LEVELS: ConfidenceLevel[] = ['high', 'medium', 'low'];
const RANGES: DateRange[] = ['today', 'shift', '7d', '30d', 'all', 'custom'];
const DAY_MS = 24 * 60 * 60 * 1000;

function parseLocalDate(value: string | null): Date | null {
  const match = value ? /^(\d{4})-(\d{2})-(\d{2})$/.exec(value) : null;
  if (!match) return null;
  const date = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
  return Number.isNaN(date.getTime()) ? null : date;
}

/** Milliseconds `timeZone` is ahead of UTC at `at`. Throws on an unknown zone. */
function zoneOffsetMs(at: Date, timeZone: string): number {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone,
    hourCycle: 'h23',
    year: 'numeric',
    month: 'numeric',
    day: 'numeric',
    hour: 'numeric',
    minute: 'numeric',
    second: 'numeric',
  }).formatToParts(at);
  const get = (type: Intl.DateTimeFormatPartTypes) => Number(parts.find((p) => p.type === type)?.value);
  const wall = Date.UTC(get('year'), get('month') - 1, get('day'), get('hour'), get('minute'), get('second'));
  return wall - Math.floor(at.getTime() / 1000) * 1000;
}

/**
 * A wall-clock time in `timeZone` (given as the UTC fields of `wallMs`) as an
 * instant, using the offset in force at that time (DST-safe).
 */
function wallToInstant(wallMs: number, timeZone: string): Date {
  const guess = wallMs - zoneOffsetMs(new Date(wallMs), timeZone);
  return new Date(wallMs - zoneOffsetMs(new Date(guess), timeZone));
}

/**
 * Midnight at the start of `now`'s day in `timeZone`, as an instant. Without
 * a zone (or with one the browser does not know), the browser's local day.
 */
export function startOfDayInZone(now: Date, timeZone?: string): Date {
  const local = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  if (!timeZone) return local;
  try {
    const wall = new Date(now.getTime() + zoneOffsetMs(now, timeZone)); // UTC fields = site wall clock
    return wallToInstant(Date.UTC(wall.getUTCFullYear(), wall.getUTCMonth(), wall.getUTCDate()), timeZone);
  } catch {
    return local;
  }
}

/**
 * The start of the shift day `days` before the one starting at `dayStart`:
 * the same wall-clock time in `timeZone`, `days` calendar days earlier.
 */
export function shiftDaysBefore(dayStart: string, days: number, timeZone?: string): Date {
  const start = new Date(dayStart);
  if (!timeZone) return new Date(start.getTime() - days * DAY_MS);
  try {
    const wall = start.getTime() + zoneOffsetMs(start, timeZone);
    return wallToInstant(wall - days * DAY_MS, timeZone);
  } catch {
    return new Date(start.getTime() - days * DAY_MS);
  }
}

const BASE_LABELS: Record<DateRange, string> = {
  today: 'Today',
  shift: 'Current shift',
  '7d': 'Last 7 days',
  '30d': 'Last 30 days',
  all: 'All time',
  custom: 'Custom range',
};

/**
 * The range as the summary strip names it: "Today (shift day, from 07:00)",
 * "Last 7 shift days (from 07:00)", "Current shift (Shift 2, from 7:00 PM)".
 * Plain names until the site clock is known.
 */
export function dateRangeLabel(range: DateRange, site: SiteClock = {}): string {
  const t = site.dayStartTime;
  const midnight = t === '00:00';
  switch (range) {
    case 'today':
      return !t ? BASE_LABELS.today : midnight ? 'Today (since midnight)' : `Today (shift day, from ${t})`;
    case '7d':
    case '30d': {
      const n = range === '7d' ? 7 : 30;
      return !t ? BASE_LABELS[range] : midnight ? `Last ${n} days (from midnight)` : `Last ${n} shift days (from ${t})`;
    }
    case 'shift': {
      if (!site.shift) return BASE_LABELS.shift;
      const opts: Intl.DateTimeFormatOptions = { hour: 'numeric', minute: '2-digit' };
      let from: string;
      try {
        from = new Date(site.shift.start).toLocaleTimeString('en-US', { ...opts, timeZone: site.timeZone });
      } catch {
        from = new Date(site.shift.start).toLocaleTimeString('en-US', opts);
      }
      return `Current shift (${site.shift.name ? `${site.shift.name}, ` : ''}from ${from})`;
    }
    default:
      return BASE_LABELS[range];
  }
}

/**
 * The range as timestamps.
 *
 * With the site clock (see SiteClock): "Today" from the current shift day's
 * start, "Last 7 / 30 days" from the start of the shift day 6 / 29 days
 * before it, "Current shift" from the shift's start; the same for every
 * browser whatever its own zone. Without it (older backend, endpoint down):
 * today from midnight in the site zone or the browser's, and 7 / 30 days
 * rolling back from now, rounded to the minute so the query key holds still
 * between polls. Custom dates are whole local days.
 */
export function resolveDateRange(
  filters: Pick<AlertFilters, 'range' | 'dateFrom' | 'dateTo'>,
  now: Date = new Date(),
  site: SiteClock = {}
): { since?: string; until?: string } {
  const minute = new Date(Math.floor(now.getTime() / 60_000) * 60_000);
  switch (filters.range) {
    case 'today':
      return {
        since: site.dayStart
          ? new Date(site.dayStart).toISOString()
          : startOfDayInZone(now, site.timeZone).toISOString(),
      };
    case 'shift':
      return {
        since: site.shift
          ? new Date(site.shift.start).toISOString()
          : (site.dayStart ? new Date(site.dayStart) : startOfDayInZone(now, site.timeZone)).toISOString(),
      };
    case '7d':
    case '30d': {
      const days = filters.range === '7d' ? 7 : 30;
      return {
        since: site.dayStart
          ? shiftDaysBefore(site.dayStart, days - 1, site.timeZone).toISOString()
          : new Date(minute.getTime() - days * DAY_MS).toISOString(),
      };
    }
    case 'all':
      return {};
    case 'custom': {
      const from = parseLocalDate(filters.dateFrom);
      const to = parseLocalDate(filters.dateTo);
      return {
        since: from?.toISOString(),
        // Inclusive end: the last millisecond of that local day.
        until: to ? new Date(new Date(to.getFullYear(), to.getMonth(), to.getDate() + 1).getTime() - 1).toISOString() : undefined,
      };
    }
  }
}

/**
 * Sidebar filters -> incidents/violations query params. Every filter is
 * applied by the backend, so paging and totals count what is shown.
 */
export function alertFiltersToParams(
  filters: AlertFilters,
  page: number,
  pageSize: number,
  now: Date = new Date(),
  site: SiteClock = {}
): ViolationsQueryParams {
  const { since, until } = resolveDateRange(filters, now, site);
  return {
    status: filters.statuses.length ? [...filters.statuses] : undefined,
    camera_id: filters.cameraId || undefined,
    since,
    until,
    severity: filters.severities.length ? [...filters.severities] : undefined,
    confidence: filters.confidences.length ? [...filters.confidences] : undefined,
    area: filters.area || undefined,
    ...typeFilterToParams(filters.violationType),
    offset: (page - 1) * pageSize,
    limit: pageSize,
  };
}

/**
 * "Select all matching", frozen at `now`.
 *
 * The range is closed at `now` (or the custom end, if earlier) so the
 * count the operator confirms cannot drift while the dialog is open: new
 * repeats land after `until` and are neither counted nor changed. Status
 * is always open — the bulk endpoint forces it too — whatever the page
 * shows, so `countParams` asks the incidents endpoint for exactly the set
 * `filter` will change.
 */
export function frozenOpenSelection(
  filters: AlertFilters,
  now: Date = new Date(),
  site: SiteClock = {}
): { filter: ViolationBulkFilter; countParams: ViolationsQueryParams } {
  const params = alertFiltersToParams(filters, 1, 1, now, site);
  const nowIso = now.toISOString();
  // Both are toISOString() output (UTC, same width), so they sort as strings.
  const until = params.until && params.until < nowIso ? params.until : nowIso;
  const filter: ViolationBulkFilter = {
    camera_id: params.camera_id ?? null,
    since: params.since ?? null,
    until,
    violation_type: params.type ?? null,
    type_detail: params.type_detail ?? null,
    severities: params.severity ?? null,
    confidences: params.confidence ?? null,
    area: params.area ?? null,
  };
  return { filter, countParams: { ...params, status: ['open'], until, offset: 0, limit: 1 } };
}

/**
 * Violations in the period that the status filter hides, from the
 * response's per-status counts (taken under every filter but status). With
 * no status selected nothing is hidden. `text` reads after the count:
 * "1,268 more detections in this period were reviewed or dismissed".
 */
export function hiddenByStatus(
  statuses: ViolationStatus[],
  counts: Partial<Record<string, number>> | undefined
): { count: number; statuses: ViolationStatus[]; text: string } {
  if (!counts || statuses.length === 0) return { count: 0, statuses: [], text: '' };
  const hidden = STATUSES.filter((s) => !statuses.includes(s) && (counts[s] ?? 0) > 0);
  const count = hidden.reduce((sum, s) => sum + (counts[s] ?? 0), 0);
  const words = hidden.map((s) => (s === 'open' ? 'still open' : s));
  const list = words.length > 1 ? `${words.slice(0, -1).join(', ')} or ${words[words.length - 1]}` : (words[0] ?? '');
  const verb = hidden.includes('open') ? 'are' : 'were';
  return { count, statuses: hidden, text: count ? `more detections in this period ${verb} ${list}` : '' };
}

/** Distinct camera areas (manways), sorted, for the Area filter. */
export function cameraAreas(cameras: Pick<Device, 'manway'>[]): string[] {
  const areas = new Set<string>();
  for (const camera of cameras) {
    const area = camera.manway?.trim();
    if (area) areas.add(area);
  }
  return [...areas].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
}

// ============================================================================
// URL state
// ============================================================================
// The list's filters, page, page size and expanded incident live in the
// query string, so Back from a violation, a refresh and a shared link all
// restore it. Defaults are left out to keep URLs short:
//
//   ?status=open&status=reviewed&range=30d&severity=critical&confidence=low&area=REFORMER1
//    &type=ppe_violation:missing_gloves&camera=<id>&page=3&per_page=25&open=<incident>
//
// status=any means "no status filter" (an empty selection), since an absent
// status means the default (open).

export interface AlertsListState {
  filters: AlertFilters;
  page: number;
  pageSize: number;
  /** The expanded incident, if any */
  expanded: string | null;
}

/**
 * `defaultRange` is the range when the URL names none: the last 7 days, or
 * the whole project when a past project is open (its data is all older).
 */
export function listStateFromSearch(
  search: URLSearchParams,
  defaultPageSize = DEFAULT_PAGE_SIZE,
  defaultRange: DateRange = DEFAULT_FILTERS.range
): AlertsListState {
  const statusValues = search.getAll('status');
  const statuses = statusValues.includes('any')
    ? []
    : statusValues.length
      ? STATUSES.filter((s) => statusValues.includes(s))
      : [...DEFAULT_FILTERS.statuses];
  const range = search.get('range') as DateRange | null;
  const page = Number.parseInt(search.get('page') ?? '', 10);
  const perPage = Number.parseInt(search.get('per_page') ?? '', 10);

  return {
    filters: {
      statuses,
      range: range && RANGES.includes(range) ? range : defaultRange,
      dateFrom: parseLocalDate(search.get('from')) ? search.get('from') : null,
      dateTo: parseLocalDate(search.get('to')) ? search.get('to') : null,
      cameraId: search.get('camera') || null,
      violationType: search.get('type') ?? '',
      severities: SEVERITY_LEVELS.filter((level) => search.getAll('severity').includes(level)) as Severity[],
      confidences: CONFIDENCE_LEVELS.filter((level) => search.getAll('confidence').includes(level)),
      area: search.get('area') || null,
    },
    page: page >= 1 ? page : 1,
    pageSize: PAGE_SIZE_OPTIONS.includes(perPage)
      ? perPage
      : PAGE_SIZE_OPTIONS.includes(defaultPageSize)
        ? defaultPageSize
        : DEFAULT_PAGE_SIZE,
    expanded: search.get('open') || null,
  };
}

export function listStateToSearch(
  state: AlertsListState,
  defaultPageSize = DEFAULT_PAGE_SIZE,
  defaultRange: DateRange = DEFAULT_FILTERS.range
): URLSearchParams {
  const { filters } = state;
  const search = new URLSearchParams();
  const isDefaultStatus =
    filters.statuses.length === DEFAULT_FILTERS.statuses.length &&
    filters.statuses.every((s) => DEFAULT_FILTERS.statuses.includes(s));
  if (filters.statuses.length === 0) search.append('status', 'any');
  else if (!isDefaultStatus) filters.statuses.forEach((s) => search.append('status', s));
  if (filters.range !== defaultRange) search.set('range', filters.range);
  if (filters.range === 'custom') {
    if (filters.dateFrom) search.set('from', filters.dateFrom);
    if (filters.dateTo) search.set('to', filters.dateTo);
  }
  if (filters.cameraId) search.set('camera', filters.cameraId);
  if (filters.violationType) search.set('type', filters.violationType);
  filters.severities.forEach((level) => search.append('severity', level));
  filters.confidences.forEach((level) => search.append('confidence', level));
  if (filters.area) search.set('area', filters.area);
  if (state.page > 1) search.set('page', String(state.page));
  if (state.pageSize !== defaultPageSize) search.set('per_page', String(state.pageSize));
  if (state.expanded) search.set('open', state.expanded);
  return search;
}
