import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  useHealthQuery,
  formatUptime,
  useIsAdmin,
  type ComponentHealth,
  type DatabaseHealthDetails,
  type RedisHealthDetails,
  type AIRuntimeHealthDetails,
  type VASHealthDetails,
  type NLPChatHealthDetails,
} from '../../state';
import { ComponentStatusItem } from './ComponentStatusItem';
import {
  buildHealthRows,
  formatCheckAge,
  isHealthStale,
  storeRuntimeDetail,
} from './systemHealthRows';
import './SystemHealthCard.css';

/** Re-render "Last check" this often, so its age keeps counting. */
const CLOCK_TICK_MS = 5_000;

/**
 * Extract detail string from component details
 */
function getComponentDetail(
  componentKey: string,
  component: ComponentHealth | undefined
): string | null {

  if (componentKey === 'model_store_runtime') return storeRuntimeDetail(component);
  if (!component?.details) return null;

  switch (componentKey) {
    case 'database': {
      const details = component.details as DatabaseHealthDetails;
      if (details.pool_checkedout != null) {
        return `${details.pool_checkedout} connections`;
      }
      return null;
    }
    case 'redis': {
      const details = component.details as RedisHealthDetails;
      if (details.used_memory_human) {
        return details.used_memory_human;
      }
      return null;
    }
    case 'ai_runtime': {
      const details = component.details as AIRuntimeHealthDetails;
      if (details.models_loaded?.length) {
        return `${details.models_loaded.length} model${details.models_loaded.length > 1 ? 's' : ''}`;
      }
      return null;
    }
    case 'vas': {
      const details = component.details as VASHealthDetails;
      if (details.version) {
        return `v${details.version}`;
      }
      return null;
    }
    case 'nlp_chat': {
      const details = component.details as NLPChatHealthDetails;
      if (details.ollama_status) {
        return details.ollama_status === 'healthy' ? 'LLM Ready' : details.ollama_status;
      }
      return null;
    }
    default:
      return null;
  }
}

/**
 * System Health Card (F4 §4.1 Extended)
 *
 * Displays system health status for all components on the Overview page.
 *
 * Per Task Requirements:
 * - Shows health status for Database, Redis, the model runtime (the store
 *   runtime; the retired AI Runtime only while in use), VAS
 * - Shows latency for each component
 * - Shows uptime and last check time
 * - Links to detailed health page (Admin only)
 *
 * Per F6:
 * - Health data polled every 60s via useHealthQuery
 * - Graceful handling of missing components
 * - No assumptions about data presence
 */
export function SystemHealthCard() {
  const isAdmin = useIsAdmin();
  const { data, isLoading, isError, isFetching, dataUpdatedAt, refetch } = useHealthQuery();

  const componentStatuses = useMemo(
    () =>
      buildHealthRows(data?.components).map((row) => ({
        ...row,
        detail: getComponentDetail(row.key, row.component),
      })),
    [data]
  );

  // A ticking clock: the age used to be computed only when new data
  // arrived, so it could never show that polling had stopped.
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), CLOCK_TICK_MS);
    return () => window.clearInterval(id);
  }, []);

  const stale = isHealthStale(dataUpdatedAt, now);
  // Polling stalled while the page is in view (a frozen or throttled tab,
  // a missed interval): ask again rather than show an old check.
  useEffect(() => {
    if (stale && !isFetching && document.visibilityState === 'visible') {
      void refetch();
    }
  }, [stale, isFetching, now, refetch]);

  const lastCheckDisplay = dataUpdatedAt
    ? formatCheckAge(dataUpdatedAt, now)
    : isLoading
      ? 'Checking...'
      : 'Unknown';
  const lastCheckFailing = isError && !!data;

  // Uptime display
  const uptimeDisplay = useMemo(() => {
    return formatUptime(data?.uptime_seconds);
  }, [data]);

  // Error state
  if (isError && !data) {
    return (
      <section className="system-health-card system-health-card--error" aria-label="System Health">
        <header className="system-health-card__header">
          <h2 className="system-health-card__title">System Health</h2>
        </header>
        <div className="system-health-card__body system-health-card__body--error">
          <span className="system-health-card__error-icon" aria-hidden="true">!</span>
          <span className="system-health-card__error-text">Unable to check system health</span>
        </div>
      </section>
    );
  }

  return (
    <section className="system-health-card" aria-label="System Health">
      <header className="system-health-card__header">
        <h2 className="system-health-card__title">System Health</h2>
        {isAdmin && (
          <Link to="/settings/health" className="system-health-card__link">
            View All &rarr;
          </Link>
        )}
      </header>

      <div className="system-health-card__body">
        <div className="system-health-card__components" role="list">
          {componentStatuses.map(({ key, name, status, latencyMs, detail }) => (
            <ComponentStatusItem
              key={key}
              name={name}
              status={status}
              latencyMs={latencyMs}
              detail={detail}
              isLoading={isLoading && !data}
            />
          ))}
        </div>

        <div className="system-health-card__footer">
          <span className="system-health-card__meta">
            Uptime: <strong>{uptimeDisplay}</strong>
          </span>
          <span
            className={`system-health-card__meta ${stale || lastCheckFailing ? 'system-health-card__meta--stale' : ''}`}
            title={
              lastCheckFailing
                ? 'The latest health check failed; showing the last one that succeeded'
                : 'When this page last received a health check (polled every minute)'
            }
          >
            Last check: <strong>{lastCheckDisplay}</strong>
            {lastCheckFailing && ' (failing)'}
          </span>
        </div>
      </div>
    </section>
  );
}
