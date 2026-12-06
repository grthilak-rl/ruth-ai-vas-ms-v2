import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest';
import { buildQueryString } from '../../../state/api/violations.api';
import {
  DEFAULT_FILTERS,
  alertFiltersToParams,
  cameraAreas,
  frozenOpenSelection,
  dateRangeLabel,
  hiddenByStatus,
  listStateFromSearch,
  listStateToSearch,
  resolveDateRange,
  shiftDaysBefore,
  startOfDayInZone,
  type AlertsListState,
} from '../alertFilters';

// The bug this guards against only shows east of UTC: in IST, local midnight
// is 18:30 UTC the day before.
beforeAll(() => {
  vi.stubEnv('TZ', 'Asia/Kolkata');
});
afterAll(() => {
  vi.unstubAllEnvs();
});

const NOW = new Date('2026-10-19T04:30:45.123Z'); // 10:00:45 IST

describe('date ranges, in local time', () => {
  it('defaults to the last 7 days, counted back from now (to the minute)', () => {
    expect(DEFAULT_FILTERS.range).toBe('7d');
    expect(resolveDateRange(DEFAULT_FILTERS, NOW)).toEqual({ since: '2026-10-12T04:30:00.000Z' });
    expect(resolveDateRange({ ...DEFAULT_FILTERS, range: '30d' }, NOW).since).toBe('2026-09-19T04:30:00.000Z');
  });

  it('"today" starts at local midnight (18:30 UTC the day before, in IST)', () => {
    expect(resolveDateRange({ ...DEFAULT_FILTERS, range: 'today' }, NOW)).toEqual({
      since: '2026-10-18T18:30:00.000Z',
    });
  });

  it('custom dates are whole local days, end inclusive', () => {
    expect(
      resolveDateRange({ range: 'custom', dateFrom: '2026-10-01', dateTo: '2026-10-02' }, NOW)
    ).toEqual({ since: '2026-09-30T18:30:00.000Z', until: '2026-10-02T18:29:59.999Z' });
    expect(resolveDateRange({ range: 'custom', dateFrom: 'junk', dateTo: null }, NOW)).toEqual({
      since: undefined,
      until: undefined,
    });
  });

  it('all time sends no bounds', () => {
    expect(resolveDateRange({ ...DEFAULT_FILTERS, range: 'all' }, NOW)).toEqual({});
  });
});

describe('filters -> query', () => {
  it('sends every filter to the backend, repeatable ones repeated', () => {
    const params = alertFiltersToParams(
      {
        ...DEFAULT_FILTERS,
        statuses: ['open', 'reviewed'],
        severities: ['critical', 'high'],
        area: 'REFORMER1',
        violationType: 'ppe_violation:missing_gloves',
        range: '30d',
      },
      3,
      10,
      NOW
    );
    expect(params).toMatchObject({
      status: ['open', 'reviewed'],
      severity: ['critical', 'high'],
      area: 'REFORMER1',
      type: 'ppe_violation',
      type_detail: 'missing_gloves',
      since: '2026-09-19T04:30:00.000Z',
      offset: 20,
      limit: 10,
    });
    const qs = new URLSearchParams(buildQueryString(params).slice(1));
    expect(qs.getAll('status')).toEqual(['open', 'reviewed']);
    expect(qs.getAll('severity')).toEqual(['critical', 'high']);
    expect(qs.get('offset')).toBe('20');
  });
});

describe('URL state', () => {
  const state = (over: Partial<AlertsListState> = {}): AlertsListState => ({
    filters: DEFAULT_FILTERS,
    page: 1,
    pageSize: 10,
    expanded: null,
    ...over,
  });

  it('defaults make an empty query string, and parse back to defaults', () => {
    expect(listStateToSearch(state()).toString()).toBe('');
    expect(listStateFromSearch(new URLSearchParams(''))).toEqual(state());
  });

  it('round-trips every filter, the page, page size and expanded incident', () => {
    const full = state({
      filters: {
        statuses: ['open', 'reviewed'],
        range: 'custom',
        dateFrom: '2026-10-01',
        dateTo: '2026-10-05',
        cameraId: 'cam-1',
        violationType: 'ppe_violation:missing_gloves',
        severities: ['critical'],
        confidences: ['medium', 'low'],
        area: 'MW02 PF COLUMN',
      },
      page: 3,
      pageSize: 25,
      expanded: 'cam-1:missing_gloves:v1',
    });
    const search = listStateToSearch(full);
    expect(search.toString()).toBe(
      'status=open&status=reviewed&range=custom&from=2026-10-01&to=2026-10-05&camera=cam-1' +
        '&type=ppe_violation%3Amissing_gloves&severity=critical&confidence=medium&confidence=low' +
        '&area=MW02+PF+COLUMN&page=3&per_page=25' +
        '&open=cam-1%3Amissing_gloves%3Av1'
    );
    expect(listStateFromSearch(new URLSearchParams(search.toString()))).toEqual(full);
  });

  it('an empty status selection is "any", distinct from the default', () => {
    const none = state({ filters: { ...DEFAULT_FILTERS, statuses: [] } });
    expect(listStateToSearch(none).toString()).toBe('status=any');
    expect(listStateFromSearch(new URLSearchParams('status=any')).filters.statuses).toEqual([]);
  });

  it('ignores junk and uses the remembered page size when the URL has none', () => {
    const parsed = listStateFromSearch(
      new URLSearchParams('status=bogus&range=year&severity=urgent&confidence=sure&page=-2&per_page=7'),
      25
    );
    expect(parsed.filters.statuses).toEqual([]); // a status param was given; none valid
    expect(parsed.filters.range).toBe('7d');
    expect(parsed.filters.severities).toEqual([]);
    expect(parsed.filters.confidences).toEqual([]);
    expect(parsed.page).toBe(1);
    expect(parsed.pageSize).toBe(25);
    // ...and a URL that matches the remembered size doesn't repeat it
    expect(listStateToSearch(state({ pageSize: 25 }), 25).toString()).toBe('');
  });
});

describe('area options', () => {
  it('distinct manways, sorted naturally, blanks skipped', () => {
    expect(
      cameraAreas([
        { manway: 'REFORMER2' }, { manway: 'MW10 PF COLUMN' }, { manway: 'MW02 PF COLUMN' },
        { manway: 'REFORMER2' }, { manway: null }, { manway: '  ' },
      ])
    ).toEqual(['MW02 PF COLUMN', 'MW10 PF COLUMN', 'REFORMER2']);
  });
});

describe('confidence filter', () => {
  it('is sent as repeatable confidence params, and only when set', () => {
    expect(alertFiltersToParams(DEFAULT_FILTERS, 1, 10, NOW).confidence).toBeUndefined();
    const params = alertFiltersToParams({ ...DEFAULT_FILTERS, confidences: ['high', 'low'] }, 1, 10, NOW);
    expect(buildQueryString(params)).toContain('confidence=high&confidence=low');
  });
});

describe('select all matching: a frozen, open-only selection', () => {
  it('closes a relative range at now and forces status open', () => {
    const filters = { ...DEFAULT_FILTERS, statuses: ['reviewed' as const], severities: ['high' as const], confidences: ['low' as const] };
    const { filter, countParams } = frozenOpenSelection(filters, NOW);
    expect(filter.until).toBe(NOW.toISOString());
    expect(filter.since).toBe('2026-10-12T04:30:00.000Z');
    expect(filter).toMatchObject({ severities: ['high'], confidences: ['low'] });
    expect(filter).not.toHaveProperty('statuses');
    expect(countParams).toMatchObject({ status: ['open'], until: NOW.toISOString(), since: filter.since, limit: 1, offset: 0 });
  });

  it('keeps a custom end that is already past, and caps a future one at now', () => {
    const past = frozenOpenSelection({ ...DEFAULT_FILTERS, range: 'custom', dateFrom: '2026-10-01', dateTo: '2026-10-05' }, NOW);
    expect(past.filter.until).toBe('2026-10-05T18:29:59.999Z'); // end of 5 Oct, IST
    const future = frozenOpenSelection({ ...DEFAULT_FILTERS, range: 'custom', dateFrom: '2026-10-18', dateTo: '2026-10-25' }, NOW);
    expect(future.filter.until).toBe(NOW.toISOString());
  });

  it('"all time" still gets an end', () => {
    const { filter } = frozenOpenSelection({ ...DEFAULT_FILTERS, range: 'all' }, NOW);
    expect(filter.since).toBeNull();
    expect(filter.until).toBe(NOW.toISOString());
  });
});

describe('past-project default range', () => {
  it('shows the whole project when a past project is open and the URL names no range', () => {
    expect(listStateFromSearch(new URLSearchParams(''), 10, 'all').filters.range).toBe('all');
    expect(listStateFromSearch(new URLSearchParams('range=7d'), 10, 'all').filters.range).toBe('7d');
    expect(listStateFromSearch(new URLSearchParams('')).filters.range).toBe('7d');
  });

  it('round-trips an explicit 7 days while the default is all', () => {
    const state = listStateFromSearch(new URLSearchParams('range=7d'), 10, 'all');
    expect(listStateToSearch(state, 10, 'all').get('range')).toBe('7d');
    const all = listStateFromSearch(new URLSearchParams(''), 10, 'all');
    expect(listStateToSearch(all, 10, 'all').get('range')).toBeNull();
  });
});

describe('shift days: "Today" and "Last 7 / 30 days" from the server-resolved shift day', () => {
  // Shift day from 07:00 IST (2 x 12 h): the current one began 6 Dec 07:00 IST.
  const IST_SITE = { timeZone: 'Asia/Kolkata', dayStart: '2026-12-06T01:30:00Z', dayStartTime: '07:00' };
  const AT_2AM = new Date('2026-12-06T20:30:00.000Z'); // 02:00 IST on 7 Dec: still the 6 Dec shift day

  it('"today" is the current shift day, even after midnight', () => {
    expect(resolveDateRange({ ...DEFAULT_FILTERS, range: 'today' }, AT_2AM, IST_SITE)).toEqual({
      since: '2026-12-06T01:30:00.000Z',
    });
  });

  it('"last 7 / 30 days" are that many shift days, today included', () => {
    expect(resolveDateRange(DEFAULT_FILTERS, AT_2AM, IST_SITE)).toEqual({ since: '2026-11-30T01:30:00.000Z' });
    expect(resolveDateRange({ ...DEFAULT_FILTERS, range: '30d' }, AT_2AM, IST_SITE)).toEqual({
      since: '2026-11-07T01:30:00.000Z',
    });
  });

  it('3 x 8 h shifts: days from the first shift (06:00)', () => {
    const site = { timeZone: 'Asia/Kolkata', dayStart: '2026-12-06T00:30:00Z', dayStartTime: '06:00' };
    expect(resolveDateRange({ ...DEFAULT_FILTERS, range: 'today' }, AT_2AM, site).since).toBe('2026-12-06T00:30:00.000Z');
    expect(resolveDateRange(DEFAULT_FILTERS, AT_2AM, site).since).toBe('2026-11-30T00:30:00.000Z');
  });

  it('counts shift days back on the wall clock across DST', () => {
    // 07:00 EDT on 10 Mar is 11:00Z; 6 days earlier, 07:00 EST on 4 Mar, is 12:00Z.
    expect(shiftDaysBefore('2026-03-10T11:00:00Z', 6, 'America/New_York').toISOString()).toBe('2026-03-04T12:00:00.000Z');
  });

  it('the select-all filter freezes the same shift-day start', () => {
    const { filter } = frozenOpenSelection({ ...DEFAULT_FILTERS, range: 'today' }, AT_2AM, IST_SITE);
    expect(filter).toMatchObject({ since: '2026-12-06T01:30:00.000Z', until: AT_2AM.toISOString() });
  });

  it('labels say they are shift days', () => {
    expect(dateRangeLabel('today', IST_SITE)).toBe('Today (shift day, from 07:00)');
    expect(dateRangeLabel('7d', IST_SITE)).toBe('Last 7 shift days (from 07:00)');
    expect(dateRangeLabel('30d', IST_SITE)).toBe('Last 30 shift days (from 07:00)');
    expect(dateRangeLabel('today', { dayStartTime: '00:00' })).toBe('Today (since midnight)');
    expect(dateRangeLabel('today')).toBe('Today');
    expect(dateRangeLabel('shift', { timeZone: 'Asia/Kolkata', shift: { start: '2026-12-06T13:30:00Z', end: '2026-12-07T01:30:00Z', name: 'Shift 2' } }))
      .toBe('Current shift (Shift 2, from 7:00 PM)');
  });
});

describe('without the shift day (older backend): site-zone midnight, "Current shift"', () => {
  // The browser is in IST here (beforeAll); the site may not be.
  const LATE = new Date('2026-12-06T15:50:00.000Z'); // 21:20 IST, 10:50 New York

  it('"today" is midnight in the site zone, whatever the browser zone', () => {
    expect(resolveDateRange({ ...DEFAULT_FILTERS, range: 'today' }, LATE, { timeZone: 'Asia/Kolkata' })).toEqual({
      since: '2026-12-05T18:30:00.000Z',
    });
    expect(resolveDateRange({ ...DEFAULT_FILTERS, range: 'today' }, LATE, { timeZone: 'UTC' })).toEqual({
      since: '2026-12-06T00:00:00.000Z',
    });
    expect(
      resolveDateRange({ ...DEFAULT_FILTERS, range: 'today' }, LATE, { timeZone: 'America/New_York' }).since
    ).toBe('2026-12-06T05:00:00.000Z');
  });

  it('site day can differ from the browser day', () => {
    // 01:00 IST on 7 Dec is still 6 Dec in UTC.
    const at = new Date('2026-12-06T19:30:00.000Z');
    expect(startOfDayInZone(at, 'UTC').toISOString()).toBe('2026-12-06T00:00:00.000Z');
    expect(startOfDayInZone(at).toISOString()).toBe('2026-12-06T18:30:00.000Z'); // browser (IST)
  });

  it('handles a DST change between midnight and now', () => {
    // 2026-03-08: New York springs forward at 02:00 (EST -5 -> EDT -4).
    const afternoon = new Date('2026-03-08T18:00:00.000Z'); // 14:00 EDT
    expect(startOfDayInZone(afternoon, 'America/New_York').toISOString()).toBe('2026-03-08T05:00:00.000Z');
  });

  it('falls back to the browser day without a zone or with an unknown one', () => {
    const local = '2026-12-05T18:30:00.000Z';
    expect(resolveDateRange({ ...DEFAULT_FILTERS, range: 'today' }, LATE).since).toBe(local);
    expect(resolveDateRange({ ...DEFAULT_FILTERS, range: 'today' }, LATE, { timeZone: 'Not/AZone' }).since).toBe(local);
  });

  it('"current shift" starts at the server-resolved shift start, also across midnight', () => {
    // Shift 2: 19:00 IST on 6 Dec to 07:00 IST on 7 Dec; now 01:00 IST on 7 Dec.
    const shift = { start: '2026-12-06T13:30:00Z', end: '2026-12-07T01:30:00Z', name: 'Shift 2' };
    const at = new Date('2026-12-06T19:30:00.000Z');
    expect(resolveDateRange({ ...DEFAULT_FILTERS, range: 'shift' }, at, { timeZone: 'Asia/Kolkata', shift })).toEqual({
      since: '2026-12-06T13:30:00.000Z',
    });
    // Until the shift is known: today, in the site zone.
    expect(resolveDateRange({ ...DEFAULT_FILTERS, range: 'shift' }, at, { timeZone: 'Asia/Kolkata' })).toEqual({
      since: '2026-12-06T18:30:00.000Z',
    });
  });

  it('"shift" round-trips through the URL', () => {
    const state = listStateFromSearch(new URLSearchParams('range=shift'));
    expect(state.filters.range).toBe('shift');
    expect(listStateToSearch(state).toString()).toBe('range=shift');
  });

  it('select-all freezes the shift range too', () => {
    const shift = { start: '2026-12-06T13:30:00Z', end: '2026-12-07T01:30:00Z' };
    const { filter } = frozenOpenSelection({ ...DEFAULT_FILTERS, range: 'shift' }, LATE, { shift });
    expect(filter).toMatchObject({ since: '2026-12-06T13:30:00.000Z', until: LATE.toISOString() });
  });
});

describe('what the status filter hides', () => {
  const counts = { open: 219, reviewed: 82, dismissed: 1186, resolved: 0 };

  it('open only: the reviewed and dismissed ones', () => {
    expect(hiddenByStatus(['open'], counts)).toEqual({
      count: 1268,
      statuses: ['reviewed', 'dismissed'],
      text: 'more detections in this period were reviewed or dismissed',
    });
  });

  it('nothing when every status is shown, or counts are missing', () => {
    expect(hiddenByStatus([], counts).count).toBe(0);
    expect(hiddenByStatus(['open', 'reviewed', 'dismissed', 'resolved'], counts).count).toBe(0);
    expect(hiddenByStatus(['open'], undefined).count).toBe(0);
    expect(hiddenByStatus(['open'], { open: 3, reviewed: 0 }).text).toBe('');
  });

  it('says "still open" when open ones are hidden', () => {
    expect(hiddenByStatus(['dismissed'], counts).text).toBe('more detections in this period are still open or reviewed');
    expect(hiddenByStatus(['open', 'reviewed'], counts).text).toBe('more detections in this period were dismissed');
  });
});
