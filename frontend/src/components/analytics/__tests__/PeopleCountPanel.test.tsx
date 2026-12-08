// @vitest-environment jsdom
/**
 * Analytics -> Occupancy: the peak-per-shift table, "no count data" for
 * cameras without people_count (never a zero), and the empty state.
 */

import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { PeopleCountResponse } from '../../../types/analytics';
import { PeopleCountPanel } from '../PeopleCountPanel';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const FROM = '2026-12-06T01:30:00Z';
const TO = '2026-12-07T01:30:00Z';

function response(overrides: Partial<PeopleCountResponse> = {}): PeopleCountResponse {
  return {
    time_range: { from: FROM, to: TO },
    granularity: 'hour',
    group: 'camera',
    source: 'minutes',
    model_id: 'people_count',
    timezone: 'Asia/Kolkata',
    series: [
      {
        key: 'cam-1',
        label: 'MW01_OUT cam',
        area: 'MW01',
        camera_id: 'cam-1',
        camera_name: 'MW01_OUT cam',
        in_out: 'OUT',
        role: 'At entrance',
        points: [
          { bucket: '2026-12-06T12:30:00Z', max_count: 5, avg_count: 4, peak_at: '2026-12-06T13:28:00Z', samples: 120 },
        ],
      },
    ],
    shift_peaks: [
      {
        key: 'cam-1',
        label: 'MW01_OUT cam',
        shift_day: '2026-12-06',
        shift: 'Shift 1',
        shift_start: '2026-12-06T01:30:00Z',
        shift_end: '2026-12-06T13:30:00Z',
        max_count: 5,
        peak_at: '2026-12-06T13:28:00Z', // 18:58 IST
        avg_count: 4,
      },
    ],
    no_data: [{ camera_id: 'cam-9', camera_name: 'GATE cam', area: 'MW03' }],
    generated_at: TO,
    ...overrides,
  };
}

let root: Root | null = null;
let container: HTMLDivElement;
const fetchMock = vi.fn();

async function render() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () => {
    root ??= createRoot(container);
    root.render(
      <QueryClientProvider client={client}>
        <PeopleCountPanel from={FROM} to={TO} />
      </QueryClientProvider>
    );
  });
  // Let the query resolve and re-render.
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0));
  });
}

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  vi.stubGlobal('fetch', fetchMock);
  // recharts' ResponsiveContainer needs it; jsdom has none.
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
});

afterEach(() => {
  act(() => root?.unmount());
  root = null;
  container.remove();
  fetchMock.mockReset();
  vi.unstubAllGlobals();
});

/** Count history of the project (per camera, 2 years): which cameras ever counted. */
function counted(...cameraIds: string[]): PeopleCountResponse {
  const base = response().series[0];
  return response({
    granularity: 'day',
    series: cameraIds.map((id) => ({ ...base, key: id, camera_id: id })),
    no_data: [],
  });
}

const isHistory = (url: string) => {
  const q = new URL(url, 'http://x').searchParams;
  return Date.parse(q.get('to') ?? '') - Date.parse(q.get('from') ?? '') > 365 * 86_400_000;
};

/** The period's answer, and the project's count history (default: GATE counted earlier). */
function respondWith(body: PeopleCountResponse, history: PeopleCountResponse = counted('cam-1', 'cam-9')) {
  fetchMock.mockImplementation(async (url: string) => ({
    ok: true,
    json: async () => (isHistory(String(url)) ? history : body),
  }));
}

const periodCalls = () => fetchMock.mock.calls.map((c) => String(c[0])).filter((u) => !isHistory(u));

describe('PeopleCountPanel', () => {
  it('asks for the range by hour, per camera', async () => {
    respondWith(response());
    await render();
    const url = new URL(periodCalls()[0], 'http://x');
    expect(url.pathname).toBe('/api/v1/analytics/people-count');
    expect(Object.fromEntries(url.searchParams)).toEqual({
      from: FROM,
      to: TO,
      granularity: 'hour',
      group: 'camera',
    });
  });

  it('shows the peak per shift in site time and lists cameras without count data', async () => {
    respondWith(response());
    await render();
    const cells = [...container.querySelectorAll('.people-count__table tbody td')].map((td) => td.textContent);
    expect(cells).toContain('Shift 1');
    expect(cells).toContain('MW01_OUT cam');
    expect(cells).toContain('5');
    expect(cells.some((c) => c?.includes('18:58'))).toBe(true);
    const noData = container.querySelector('.people-count__no-data')?.textContent ?? '';
    expect(noData).toContain('No count data');
    expect(noData).toContain('GATE cam');
    // The camera without people_count is not a series (no zero line, no table row).
    expect(container.querySelector('.people-count__legend')?.textContent).not.toContain('GATE');
    expect(cells).not.toContain('GATE cam');
  });

  it('lists only cameras that counted earlier in the project, not those that never ran People count', async () => {
    respondWith(response(), counted('cam-1')); // GATE never counted
    await render();
    expect(container.querySelector('.people-count__no-data')).toBeNull();
    expect(container.textContent).not.toContain('GATE cam');
    // The project history is asked per camera over the hourly rollup's 2 years.
    const history = fetchMock.mock.calls.map((c) => String(c[0])).find(isHistory);
    const q = new URL(String(history), 'http://x').searchParams;
    expect([q.get('granularity'), q.get('group')]).toEqual(['day', 'camera']);
  });

  it('shows "no count data" for a period without any', async () => {
    respondWith(response({ series: [], shift_peaks: [] }));
    await render();
    expect(container.textContent).toContain('No count data for this period');
    expect(container.querySelector('.people-count__table')).toBeNull();
  });

  it('switches to one line per manway', async () => {
    respondWith(response());
    await render();
    const manway = [...container.querySelectorAll('button[role="radio"]')].find((b) =>
      b.textContent?.includes('Per manway')
    ) as HTMLButtonElement;
    await act(async () => manway.click());
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });
    const last = new URL(String(periodCalls().at(-1)), 'http://x');
    expect(last.searchParams.get('group')).toBe('area');
  });

  it("per manway, shows each camera apart as Inside and At entrance", async () => {
    const base = response().series[0];
    const point = base.points[0];
    respondWith(
      response({
        group: 'area',
        series: [
          { ...base, key: 'MW01|cam-1', label: 'MW01 · At entrance' },
          {
            ...base,
            key: 'MW01|cam-2',
            label: 'MW01 · Inside',
            camera_id: 'cam-2',
            camera_name: 'MW01_IN cam',
            in_out: 'IN',
            role: 'Inside',
            points: [{ ...point, max_count: 3 }],
          },
        ],
        shift_peaks: [
          { ...response().shift_peaks[0], key: 'MW01|cam-1', label: 'MW01 · At entrance' },
          { ...response().shift_peaks[0], key: 'MW01|cam-2', label: 'MW01 · Inside', max_count: 3 },
        ],
      })
    );
    await render();
    const legend = [...container.querySelectorAll('.people-count__legend li')].map((li) => li.textContent);
    expect(legend).toEqual(['MW01 · At entrance', 'MW01 · Inside']);
    expect(container.textContent).toContain('Inside (IN camera) and At entrance (OUT camera)');
    expect(container.textContent).not.toContain('busiest camera');
    const rows = [...container.querySelectorAll('.people-count__table tbody tr')].map((tr) =>
      [...tr.querySelectorAll('td')].map((td) => td.textContent)
    );
    expect(rows.map((r) => [r[2], r[3]])).toEqual([
      ['MW01 · At entrance', '5'],
      ['MW01 · Inside', '3'],
    ]);
    expect(container.querySelector('.people-count__table th:nth-child(3)')?.textContent).toBe('Manway · camera');
  });
});
