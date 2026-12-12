/**
 * Rows and "Last check" for the Overview System Health card.
 *
 * Since UNIFIED_RUNTIME_IN_USE=false (19 Nov) all inference runs in the
 * model store runtime, and the old runtime reports `disabled`. The card
 * kept showing "AI Runtime: disabled" and never the runtime doing the work.
 * Now the store runtime has the row; the old one comes back only while it
 * is in use again (or when there is no store runtime at all).
 */

import type {
  ComponentHealth,
  ComponentHealthStatus,
  HealthComponents,
  ModelStoreRuntimeHealthDetails,
} from '../../state';
import {
  deriveStoreRuntimeStatus,
  storeRuntimeIsUnreachable,
} from '../system-health/storeRuntimeStatus';

export type HealthRowKey =
  | 'database'
  | 'redis'
  | 'model_store_runtime'
  | 'ai_runtime'
  | 'vas'
  | 'nlp_chat';

export interface HealthRowSpec {
  key: HealthRowKey;
  name: string;
  status: ComponentHealthStatus;
  latencyMs: number | null | undefined;
  /** Raw component, for the detail line */
  component: ComponentHealth | undefined;
}

const NAMES: Record<HealthRowKey, string> = {
  database: 'Database',
  redis: 'Redis',
  model_store_runtime: 'Model Runtime',
  ai_runtime: 'AI Runtime',
  vas: 'VAS',
  nlp_chat: 'NLP Chat',
};

/** Store runtime configured in this deployment (present and not disabled). */
function storeConfigured(components: HealthComponents | undefined): boolean {
  const store = components?.model_store_runtime;
  return !!store && store.status !== 'disabled';
}

/** Which rows to show, in order. */
export function healthRowKeys(components: HealthComponents | undefined): HealthRowKey[] {
  const keys: HealthRowKey[] = ['database', 'redis'];
  const withStore = storeConfigured(components);
  if (withStore) keys.push('model_store_runtime');
  // The retired runtime: shown while it is in use, or as the only runtime.
  if (!withStore || (components?.ai_runtime && components.ai_runtime.status !== 'disabled')) {
    keys.push('ai_runtime');
  }
  keys.push('vas', 'nlp_chat');
  return keys;
}

/**
 * Status dot for a row. The store runtime's backend status is `degraded`
 * even when unreachable (so it cannot trip core alerting); here that is red,
 * the same rule as Settings → System Health.
 */
export function rowStatus(key: HealthRowKey, component: ComponentHealth | undefined): ComponentHealthStatus {
  if (!component) return 'unhealthy';
  if (key === 'model_store_runtime') {
    const status = deriveStoreRuntimeStatus(component);
    return status === 'offline' ? 'unhealthy' : status;
  }
  return component.status;
}

export function buildHealthRows(components: HealthComponents | undefined): HealthRowSpec[] {
  return healthRowKeys(components).map((key) => {
    const component = components?.[key];
    return {
      key,
      name: NAMES[key],
      status: rowStatus(key, component),
      latencyMs: component?.latency_ms,
      component,
    };
  });
}

/** "14/14 models ready", or "Unreachable" for the store runtime row. */
export function storeRuntimeDetail(component: ComponentHealth | undefined): string | null {
  if (!component) return null;
  if (storeRuntimeIsUnreachable(component)) return 'Unreachable';
  const d = component.details as ModelStoreRuntimeHealthDetails | undefined;
  if (d?.models_total == null) return null;
  return `${d.models_ready ?? 0}/${d.models_total} models ready`;
}

// ---------------------------------------------------------------------------
// Last check
// ---------------------------------------------------------------------------

/** Health is polled every 60 s; older than two polls means polling stalled. */
export const HEALTH_STALE_AFTER_MS = 2 * 60 * 1000;

/**
 * "12s ago" from when this page last *received* a health check.
 *
 * Measured on the browser's own clock (React Query's `dataUpdatedAt`), not
 * against the server's `timestamp`: the old way, a browser clock off by
 * 21 h showed "21h ago" forever while polling every minute. And it is
 * re-rendered on a ticking clock, so a poll that stops shows a growing age
 * instead of freezing on the last value.
 */
export function formatCheckAge(dataUpdatedAt: number, nowMs: number): string {
  if (!dataUpdatedAt) return 'Unknown';
  const seconds = Math.floor((nowMs - dataUpdatedAt) / 1000);
  if (seconds < 5) return 'just now';
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  return `${Math.floor(seconds / 3600)}h ago`;
}

export function isHealthStale(dataUpdatedAt: number, nowMs: number): boolean {
  return !!dataUpdatedAt && nowMs - dataUpdatedAt > HEALTH_STALE_AFTER_MS;
}
