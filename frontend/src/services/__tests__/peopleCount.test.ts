/**
 * Occupancy chart helpers: a bucket without count data is a gap, never zero;
 * colours follow the series, not their rank.
 */

import { describe, expect, it } from 'vitest';
import type { PeopleCountSeries } from '../../types/analytics';
import {
  MAX_CHART_SERIES,
  SERIES_COLORS,
  avgKey,
  chartRows,
  chartSeries,
  defaultGranularity,
  formatSiteTime,
  maxKey,
} from '../peopleCount';

function series(key: string, points: [string, number, number][]): PeopleCountSeries {
  return {
    key,
    label: key,
    area: null,
    camera_id: null,
    camera_name: null,
    in_out: null,
    role: null,
    points: points.map(([bucket, max_count, avg_count]) => ({
      bucket,
      max_count,
      avg_count,
      peak_at: bucket,
      samples: 120,
    })),
  };
}

const H10 = '2026-12-06T04:30:00Z'; // 10:00 IST
const H11 = '2026-12-06T05:30:00Z';

describe('chartRows', () => {
  it('leaves a gap (null) where a series has no data', () => {
    const rows = chartRows([series('A', [[H10, 3, 1.5], [H11, 0, 0]]), series('B', [[H11, 5, 2]])]);
    expect(rows.map((r) => r.t)).toEqual([Date.parse(H10), Date.parse(H11)]);
    expect(rows[0][maxKey('B')]).toBeNull();
    expect(rows[0][avgKey('B')]).toBeNull();
    // A real zero stays zero.
    expect(rows[1][maxKey('A')]).toBe(0);
    expect(rows[1][maxKey('B')]).toBe(5);
  });
});

describe('chartSeries', () => {
  it('keeps each series on its response colour', () => {
    const three = [series('A', [[H10, 1, 1]]), series('B', [[H10, 9, 1]]), series('C', [[H10, 4, 1]])];
    expect(chartSeries(three).map((d) => [d.series.key, d.color])).toEqual([
      ['A', SERIES_COLORS[0]],
      ['B', SERIES_COLORS[1]],
      ['C', SERIES_COLORS[2]],
    ]);
  });

  it('draws only the busiest, each in a distinct colour, when there are too many', () => {
    const many = Array.from({ length: MAX_CHART_SERIES + 2 }, (_, i) =>
      series(`S${String(i).padStart(2, '0')}`, [[H10, i, 1]])
    );
    const drawn = chartSeries(many);
    expect(drawn.map((d) => d.series.key)).toEqual(many.slice(2).map((s) => s.key)); // quietest two left out
    expect(new Set(drawn.map((d) => d.color)).size).toBe(MAX_CHART_SERIES);
  });
});

describe('defaultGranularity / formatSiteTime', () => {
  it('uses hours up to about a week, shift days beyond', () => {
    expect(defaultGranularity('2026-12-01T00:00:00Z', '2026-12-08T00:00:00Z')).toBe('hour');
    expect(defaultGranularity('2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z')).toBe('day');
  });

  it('formats in the site time zone', () => {
    expect(formatSiteTime(H10, 'Asia/Kolkata', 'hour')).toContain('10:00');
    expect(formatSiteTime(H10, 'UTC', 'hour')).toContain('04:30');
  });
});
