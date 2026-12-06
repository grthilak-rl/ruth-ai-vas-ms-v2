// @vitest-environment jsdom
/**
 * The Violations list keeps its state across a visit to a violation:
 * filters, page and page size come from the URL (Back, refresh, shared
 * links), and the scroll position is restored.
 */

import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AlertsPage } from '../AlertsPage';
import { saveScrollPosition } from '../../utils/alertsListMemory';

const api = vi.hoisted(() => ({
  fetchIncidents: vi.fn(),
  fetchDevices: vi.fn(async () => ({
    items: [
      { id: 'cam-1', name: '75081', display_name: 'REFORMER1_OUT_75081', manway: 'REFORMER1', in_out: 'OUT' },
    ],
    total: 1,
  })),
  fetchViolationTypes: vi.fn(async () => ({ items: [] })),
  // Shift 2 (19:00-07:00 IST), the site in IST: the browser may be anywhere.
  fetchCurrentShift: vi.fn(async () => ({
    name: 'Shift 2',
    start: '2026-12-06T13:30:00Z',
    end: '2099-01-01T01:30:00Z',
    mode: 'shifts',
    timezone: 'Asia/Kolkata',
    server_time: '2026-12-06T15:50:00Z',
    day_start: '07:00',
    day_start_at: '2026-12-06T01:30:00Z',
  })),
}));
vi.mock('../../state/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../state/api')>()),
  ...api,
}));
// The shift hook imports its fetcher from the module itself.
vi.mock('../../state/api/shifts.api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../state/api/shifts.api')>()),
  fetchCurrentShift: api.fetchCurrentShift,
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement;
let root: Root;
let router: ReturnType<typeof createMemoryRouter>;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  sessionStorage.clear();
  localStorage.clear();
  vi.clearAllMocks();
  api.fetchIncidents.mockResolvedValue({
    items: [], total: 0, violations_total: 0, gap_minutes: 5, max_span_minutes: 60,
  });
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

async function waitFor(check: () => boolean, timeoutMs = 2000) {
  const start = Date.now();
  while (!check()) {
    if (Date.now() - start > timeoutMs) throw new Error('waitFor timed out');
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 10));
    });
  }
}

async function renderAt(url: string) {
  router = createMemoryRouter([{ path: '/alerts', element: <AlertsPage /> }], { initialEntries: [url] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () => {
    root.render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    );
  });
}

const lastQuery = () => api.fetchIncidents.mock.calls.at(-1)![0];

describe('Alerts page URL state', () => {
  it('reads filters, page and page size from the URL', async () => {
    await renderAt('/alerts?status=any&range=all&severity=critical&area=REFORMER1&page=3&per_page=25');
    await waitFor(() => api.fetchIncidents.mock.calls.length > 0);
    expect(lastQuery()).toMatchObject({ severity: ['critical'], area: 'REFORMER1', offset: 50, limit: 25 });
    expect(lastQuery().status).toBeUndefined();
    expect(lastQuery().since).toBeUndefined(); // all time
  });

  it('defaults to open violations from the last 7 shift days', async () => {
    await renderAt('/alerts');
    await waitFor(() => api.fetchIncidents.mock.calls.length > 0);
    expect(lastQuery().status).toEqual(['open']);
    // Today's shift day (6 Dec 07:00 IST) and the 6 before it.
    expect(lastQuery().since).toBe('2026-11-30T01:30:00.000Z');
    expect(api.fetchIncidents.mock.calls.every(([q]) => q.since === '2026-11-30T01:30:00.000Z')).toBe(true);
  });

  it('a filter change goes into the URL and back to page 1', async () => {
    await renderAt('/alerts?page=4');
    await waitFor(() => !!container.querySelector('input[type="checkbox"]'));
    const critical = Array.from(container.querySelectorAll('label')).find((l) => l.textContent === 'Critical')!;
    await act(async () => (critical.querySelector('input') as HTMLInputElement).click());
    expect(router.state.location.search).toBe('?severity=critical');
    await waitFor(() => lastQuery().offset === 0);
    expect(sessionStorage.getItem('ruth-ai-alerts-list-search')).toBe('severity=critical');
  });

  it('"Current shift" queries from the server-resolved shift start', async () => {
    await renderAt('/alerts?range=shift');
    await waitFor(() => api.fetchIncidents.mock.calls.length > 0);
    expect(lastQuery().since).toBe('2026-12-06T13:30:00.000Z');
    // Never fetched with a fallback range first.
    expect(api.fetchIncidents.mock.calls.every(([q]) => q.since === '2026-12-06T13:30:00.000Z')).toBe(true);
    await waitFor(() => !!container.querySelector('.summary-strip__caption'));
    expect(container.querySelector('.summary-strip__caption')!.textContent).toContain(
      'Current shift (Shift 2, from 7:00 PM)'
    );
  });

  it('offers "Current shift" next to "Today" when the site runs shifts', async () => {
    await renderAt('/alerts');
    await waitFor(() => api.fetchCurrentShift.mock.calls.length > 0);
    await waitFor(() => Array.from(container.querySelectorAll('button')).some((b) => b.textContent === 'Current shift'));
    const labels = Array.from(container.querySelectorAll('.alerts-filter-sidebar__preset')).map((b) => b.textContent);
    expect(labels.slice(0, 2)).toEqual(['Today', 'Current shift']);
  });

  it('hides "Current shift" for a continuous schedule', async () => {
    api.fetchCurrentShift.mockResolvedValueOnce({
      name: 'Continuous', start: '2026-12-06T00:00:00Z', end: '2099-01-01T00:00:00Z',
      mode: 'continuous', timezone: 'Asia/Kolkata', server_time: '2026-12-06T15:50:00Z',
      day_start: '00:00', day_start_at: '2026-12-05T18:30:00Z',
    });
    await renderAt('/alerts');
    await waitFor(() => api.fetchIncidents.mock.calls.length > 0);
    const labels = Array.from(container.querySelectorAll('.alerts-filter-sidebar__preset')).map((b) => b.textContent);
    expect(labels).not.toContain('Current shift');
  });

  it('"Today" is the shift day, labelled as such', async () => {
    await renderAt('/alerts?range=today');
    await waitFor(() => api.fetchIncidents.mock.calls.length > 0);
    expect(lastQuery().since).toBe('2026-12-06T01:30:00.000Z');
    await waitFor(() => !!container.querySelector('.summary-strip__caption'));
    expect(container.querySelector('.summary-strip__caption')!.textContent).toContain('Today (shift day, from 07:00)');
  });

  it('"Today" from site-zone midnight with an older backend (no shift day)', async () => {
    api.fetchCurrentShift.mockResolvedValueOnce({
      name: 'Shift 2', start: '2026-12-06T13:30:00Z', end: '2099-01-01T01:30:00Z',
      mode: 'shifts', timezone: 'Asia/Kolkata', server_time: '2026-12-06T15:50:00Z',
    } as never);
    await renderAt('/alerts?range=today');
    await waitFor(() => api.fetchIncidents.mock.calls.length > 0);
    const since = new Date(lastQuery().since);
    expect([since.getUTCHours(), since.getUTCMinutes()]).toEqual([18, 30]); // 00:00 IST
  });

  it('says how many the Open filter hides, with status counts, and shows all on request', async () => {
    api.fetchIncidents.mockResolvedValue({
      items: [], total: 0, violations_total: 0, gap_minutes: 5, max_span_minutes: 60,
      summary: {
        open_violations: 0, violations_by_severity: { critical: 0, high: 0, medium: 0, low: 0 },
        incidents_by_severity: { critical: 0, high: 0, medium: 0, low: 0 }, cameras: 0,
        top_area: null, top_area_violations: 0,
      },
      status_counts: { open: 0, reviewed: 82, dismissed: 1186, resolved: 0 },
    });
    await renderAt('/alerts?range=today');
    await waitFor(() => !!container.querySelector('.alerts-list__hidden'));
    const note = container.querySelector('.alerts-list__hidden')!;
    expect(note.textContent).toBe('1,268 more detections in this period were reviewed or dismissed. Show all');
    expect(container.querySelector('.summary-strip__statuses')!.textContent).toBe(
      '0 open · 82 reviewed · 1,186 dismissed'
    );
    await act(async () => (note.querySelector('button') as HTMLButtonElement).click());
    expect(router.state.location.search).toBe('?status=any&range=today');
  });

  it('does not wait more than a few seconds for a slow shift endpoint', async () => {
    api.fetchCurrentShift.mockImplementationOnce(() => new Promise(() => {}));
    await renderAt('/alerts?range=today');
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 500));
    });
    expect(api.fetchIncidents).not.toHaveBeenCalled();
    await waitFor(() => api.fetchIncidents.mock.calls.length > 0, 5000);
    expect(lastQuery().since).toBeDefined(); // the browser's day
  });

  it('restores the scroll position saved for this list URL', async () => {
    saveScrollPosition('range=30d', 640);
    await renderAt('/alerts?range=30d');
    const main = container.querySelector('.alerts-page__main') as HTMLElement;
    await waitFor(() => main.scrollTop === 640);
  });
});
