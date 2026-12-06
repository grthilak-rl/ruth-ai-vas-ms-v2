import type { IncidentSummary, ViolationStatus } from '../../state/api';
import './SummaryStrip.css';

interface SummaryStripProps {
  summary: IncidentSummary | undefined;
  incidents: number;
  violations: number;
  gapMinutes: number;
  /** "Last 7 shift days (from 07:00)", "Today (shift day, from 07:00)", … */
  rangeLabel: string;
  /** Violations per status under every filter but status (absent from older backends) */
  statusCounts?: Partial<Record<ViolationStatus, number>>;
}

const STATUS_ORDER: ViolationStatus[] = ['open', 'reviewed', 'dismissed', 'resolved'];

const n = (value: number) => value.toLocaleString('en-US');

/**
 * Totals for the current filters, across every page: what needs attention
 * before scrolling. Severity counts are violations (what an operator works
 * through); the tooltip gives the detections behind them.
 */
export function SummaryStrip({
  summary,
  incidents,
  violations,
  gapMinutes,
  rangeLabel,
  statusCounts,
}: SummaryStripProps) {
  // Open always; the others once there are any. Whatever the status filter.
  const byStatus = statusCounts
    ? STATUS_ORDER.filter((s) => s === 'open' || (statusCounts[s] ?? 0) > 0)
    : [];
  return (
    <section className="summary-strip" aria-label="Summary for the current filters">
      <dl className="summary-strip__stats">
        <div className="summary-strip__stat">
          <dt>Violations</dt>
          <dd>{n(incidents)}</dd>
        </div>
        <div className="summary-strip__stat">
          <dt>Detections</dt>
          <dd>{n(violations)}</dd>
        </div>
        {summary && (
          <>
            <div className="summary-strip__stat">
              <dt>Open detections</dt>
              <dd>{n(summary.open_violations)}</dd>
            </div>
            <div
              className="summary-strip__stat summary-strip__stat--critical"
              title={`${n(summary.violations_by_severity.critical)} critical detections`}
            >
              <dt>Critical</dt>
              <dd>{n(summary.incidents_by_severity.critical)}</dd>
            </div>
            <div
              className="summary-strip__stat summary-strip__stat--high"
              title={`${n(summary.violations_by_severity.high)} high detections`}
            >
              <dt>High</dt>
              <dd>{n(summary.incidents_by_severity.high)}</dd>
            </div>
            <div className="summary-strip__stat">
              <dt>Cameras</dt>
              <dd>{n(summary.cameras)}</dd>
            </div>
            {byStatus.length > 0 && (
              <div
                className="summary-strip__stat summary-strip__stat--wide"
                title="Every status in this period, under the other filters"
              >
                <dt>Detections by status</dt>
                <dd className="summary-strip__statuses">
                  {byStatus.map((s, i) => (
                    <span key={s}>
                      {i > 0 && <span className="summary-strip__sep"> · </span>}
                      {n(statusCounts?.[s] ?? 0)} <span className="summary-strip__sub">{s}</span>
                    </span>
                  ))}
                </dd>
              </div>
            )}
            {summary.top_area && (
              <div className="summary-strip__stat summary-strip__stat--wide">
                <dt>Busiest area</dt>
                <dd>
                  {summary.top_area}{' '}
                  <span className="summary-strip__sub">{n(summary.top_area_violations)} detections</span>
                </dd>
              </div>
            )}
          </>
        )}
      </dl>
      <p className="summary-strip__caption">
        {rangeLabel} · detections within {gapMinutes} min on the same camera form one violation
      </p>
    </section>
  );
}
