/**
 * People count (Analytics -> Occupancy): pure helpers for the chart and table.
 *
 * Series only have points where count data exists. A bucket without data
 * stays a gap in the line (null), never a zero: a camera that was not
 * counting is not an empty room.
 */

import type {
  PeopleCountCamera,
  PeopleCountGranularity,
  PeopleCountResponse,
  PeopleCountSeries,
} from '../types/analytics';

/** Fixed categorical order (validated on the white chart surface). */
export const SERIES_COLORS = [
  '#257de0', // blue
  '#f47230', // orange
  '#00b894', // aqua
  '#f2a600', // yellow
  '#ee7fac', // magenta
  '#008a17', // green
  '#6a4ce2', // violet
  '#ec4647', // red
] as const;

/** More series than colours are not drawn (the table still lists them). */
export const MAX_CHART_SERIES = SERIES_COLORS.length;

export interface ChartRow {
  t: number; // bucket start, ms since epoch
  [seriesKey: string]: number | null;
}

export const maxKey = (key: string) => `${key}::max`;
export const avgKey = (key: string) => `${key}::avg`;

/**
 * Series to draw: the busiest first, at most MAX_CHART_SERIES, in response
 * order (sorted by key). Up to MAX_CHART_SERIES series, colour follows the
 * series' position in the response, so dropping the quietest from the chart
 * does not repaint the others. Beyond that, the drawn ones get distinct
 * colours in order.
 */
export function chartSeries(series: readonly PeopleCountSeries[]): {
  series: PeopleCountSeries;
  color: string;
}[] {
  const peak = (s: PeopleCountSeries) => Math.max(0, ...s.points.map((p) => p.max_count));
  const kept = series
    .map((s, index) => ({ s, index }))
    .sort((a, b) => peak(b.s) - peak(a.s) || a.index - b.index)
    .slice(0, MAX_CHART_SERIES)
    .sort((a, b) => a.index - b.index);
  const byPosition = series.length <= MAX_CHART_SERIES;
  return kept.map(({ s, index }, i) => ({ series: s, color: SERIES_COLORS[byPosition ? index : i] }));
}

/** One row per bucket, with each series' max and average (null where it has no data). */
export function chartRows(series: readonly PeopleCountSeries[]): ChartRow[] {
  const rows = new Map<number, ChartRow>();
  for (const s of series) {
    for (const p of s.points) {
      const t = new Date(p.bucket).getTime();
      let row = rows.get(t);
      if (!row) {
        row = { t };
        for (const other of series) {
          row[maxKey(other.key)] = null;
          row[avgKey(other.key)] = null;
        }
        rows.set(t, row);
      }
      row[maxKey(s.key)] = p.max_count;
      row[avgKey(s.key)] = p.avg_count;
    }
  }
  return [...rows.values()].sort((a, b) => a.t - b.t);
}

/**
 * How far back "has this camera ever counted?" looks: the hourly rollup's
 * retention (2 years), which covers any project. Requests are scoped to the
 * viewed project by the X-Ruth-Project header, so only that project counts.
 */
export const COUNT_HISTORY_DAYS = 730;

export function countHistoryRange(now: Date = new Date()): { from: string; to: string } {
  const from = new Date(now.getTime() - COUNT_HISTORY_DAYS * 86_400_000);
  return { from: from.toISOString(), to: now.toISOString() };
}

/** Cameras with count data anywhere in a (per-camera) response. */
export function camerasThatCounted(history: PeopleCountResponse | undefined): Set<string> {
  return new Set(
    (history?.series ?? []).map((s) => s.camera_id).filter((id): id is string => Boolean(id))
  );
}

/**
 * "No count data" cameras worth listing: those that have counted at some
 * point in the project but not in this period. A camera that never ran a
 * count model is not missing data, so it is not listed.
 */
export function missingCountData(
  noData: readonly PeopleCountCamera[],
  counted: ReadonlySet<string>
): PeopleCountCamera[] {
  return noData.filter((c) => counted.has(c.camera_id));
}

/** A granularity that keeps the chart readable for the range. */
export function defaultGranularity(from: string, to: string): PeopleCountGranularity {
  const days = (new Date(to).getTime() - new Date(from).getTime()) / 86_400_000;
  return days <= 8 ? 'hour' : 'day';
}

/** Local (site) time for a bucket label, tick or peak time. */
export function formatSiteTime(
  iso: string | number,
  timeZone: string,
  granularity: PeopleCountGranularity | 'peak'
): string {
  const options: Intl.DateTimeFormatOptions =
    granularity === 'day'
      ? { day: 'numeric', month: 'short' }
      : granularity === 'peak'
        ? { weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }
        : { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' };
  try {
    return new Intl.DateTimeFormat('en-GB', { ...options, timeZone }).format(new Date(iso));
  } catch {
    return new Intl.DateTimeFormat('en-GB', options).format(new Date(iso));
  }
}
