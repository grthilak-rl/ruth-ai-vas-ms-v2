/**
 * Overview page cards after the unified runtime was retired
 * (UNIFIED_RUNTIME_IN_USE=false, 19 Nov).
 *
 * - System Health showed "AI Runtime: disabled" and never the model store
 *   runtime that does all inference.
 * - "Last check" was server time against the browser clock, recomputed only
 *   when data changed: it read "21h ago" and did not move.
 * - Hardware Capacity showed a hardcoded 0 models and "2 / 25" cameras.
 * - "Open Alerts" counted every open detection ever, not the grouped open
 *   violations the Violations page shows.
 */

import { describe, it, expect } from 'vitest';
import type { CapacityMetrics, ComponentHealth, HealthComponents } from '../../../state';
import {
  buildHealthRows,
  formatCheckAge,
  healthRowKeys,
  isHealthStale,
  storeRuntimeDetail,
} from '../systemHealthRows';
import { capacityBasis, formatModelsLoaded } from '../hardwareCapacityFormat';
import { overviewViolationFilters } from '../useOpenViolations';
import { alertFiltersToParams } from '../../alerts/alertFilters';

const healthy = (latency = 5): ComponentHealth => ({ status: 'healthy', latency_ms: latency });
const disabled: ComponentHealth = { status: 'disabled' };

const store = (details: Record<string, unknown>, status: ComponentHealth['status'] = 'healthy'): ComponentHealth =>
  ({
    status,
    latency_ms: 18,
    details: { configured: true, reachable: true, models_ready: 14, models_total: 14, ...details },
  }) as ComponentHealth;

const live: HealthComponents = {
  database: healthy(),
  redis: healthy(),
  ai_runtime: disabled,
  vas: healthy(),
  nlp_chat: { status: 'disabled' },
  model_store_runtime: store({}),
};

describe('System Health rows', () => {
  it('shows the store runtime and hides the retired runtime while it is disabled', () => {
    expect(healthRowKeys(live)).toEqual(['database', 'redis', 'model_store_runtime', 'vas', 'nlp_chat']);
  });

  it('brings the old runtime back while it is in use again', () => {
    expect(healthRowKeys({ ...live, ai_runtime: healthy() })).toContain('ai_runtime');
  });

  it('keeps the old runtime as the only runtime when no store runtime is configured', () => {
    const keys = healthRowKeys({ ...live, model_store_runtime: disabled });
    expect(keys).toContain('ai_runtime');
    expect(keys).not.toContain('model_store_runtime');
  });

  it('gives the store runtime row its status, latency and models ready', () => {
    const row = buildHealthRows(live).find((r) => r.key === 'model_store_runtime')!;
    expect(row).toMatchObject({ name: 'Model Runtime', status: 'healthy', latencyMs: 18 });
    expect(storeRuntimeDetail(row.component)).toBe('14/14 models ready');
  });

  it('shows an unreachable store runtime red, although the backend says degraded', () => {
    const down = store({ reachable: false }, 'degraded');
    const row = buildHealthRows({ ...live, model_store_runtime: down }).find((r) => r.key === 'model_store_runtime')!;
    expect(row.status).toBe('unhealthy');
    expect(storeRuntimeDetail(down)).toBe('Unreachable');
  });

  it('shows a partly loaded store runtime amber', () => {
    const partial = store({ models_ready: 12 }, 'degraded');
    const row = buildHealthRows({ ...live, model_store_runtime: partial }).find((r) => r.key === 'model_store_runtime')!;
    expect(row.status).toBe('degraded');
    expect(storeRuntimeDetail(partial)).toBe('12/14 models ready');
  });
});

describe('Last check', () => {
  const received = Date.parse('2026-12-12T04:50:00Z');

  it('is measured from when the page received the check, on the browser clock', () => {
    expect(formatCheckAge(received, received + 2_000)).toBe('just now');
    expect(formatCheckAge(received, received + 42_000)).toBe('42s ago');
    expect(formatCheckAge(received, received + 3 * 60_000)).toBe('3m ago');
    expect(formatCheckAge(0, received)).toBe('Unknown');
  });

  it('turns stale after two missed polls', () => {
    expect(isHealthStale(received, received + 60_000)).toBe(false);
    expect(isHealthStale(received, received + 121_000)).toBe(true);
    expect(isHealthStale(0, received)).toBe(false);
  });
});

describe('Hardware Capacity', () => {
  it('shows store models ready out of installed', () => {
    expect(formatModelsLoaded({ loaded_count: 14, installed_count: 14, services: [] })).toBe('14 / 14');
    expect(formatModelsLoaded({ loaded_count: 0, installed_count: null, services: [] })).toBe('0');
    expect(formatModelsLoaded(undefined)).toBe('0');
  });

  it('says what the camera capacity was worked out from', () => {
    const cap: CapacityMetrics = {
      current_cameras: 6,
      estimated_max_cameras: 18,
      headroom_percent: 67,
      models_per_camera: 3.8,
      limited_by: 'gpu',
      target_percent: 80,
    };
    expect(capacityBasis(cap)).toBe('3.8 models/camera · GPU-limited at 80%');
  });

  it('gives the reason when there is no estimate', () => {
    expect(
      capacityBasis({
        current_cameras: 0,
        estimated_max_cameras: null,
        headroom_percent: null,
        note: 'No live cameras to measure the load from',
      })
    ).toBe('No live cameras to measure the load from');
  });
});

describe('Open violations', () => {
  it('asks for what the Violations page opens with: open, last 7 days, grouped', () => {
    const filters = overviewViolationFilters(false);
    expect(filters.statuses).toEqual(['open']);
    expect(filters.range).toBe('7d');
    const params = alertFiltersToParams(filters, 1, 1, new Date('2026-12-12T05:00:00Z'), {
      dayStart: '2026-12-12T01:30:00Z',
    });
    expect(params.status).toEqual(['open']);
    expect(params.limit).toBe(1);
    expect(params.since).toBe('2026-12-06T01:30:00.000Z');
  });

  it('covers all time in a past project, like the page', () => {
    expect(overviewViolationFilters(true).range).toBe('all');
  });
});
