/**
 * Analytics -> Occupancy: people count over time and the peak per shift.
 *
 * Data comes from count-only models (people_count), stored per minute by the
 * backend. Per camera or per manway: a solid line for the bucket's highest
 * count and a dashed line for its average. Per manway, its cameras stay
 * apart, labelled Inside (IN) and At entrance (OUT); they are never combined
 * into one number. Cameras that counted at some point in the project but
 * not in the period are listed as "no count data", never drawn as zero;
 * cameras that never ran a count model are not listed.
 */

import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
  type TooltipProps,
} from 'recharts';
import { getPeopleCount } from '../../services/analyticsApi';
import {
  avgKey,
  camerasThatCounted,
  chartRows,
  chartSeries,
  countHistoryRange,
  defaultGranularity,
  formatSiteTime,
  maxKey,
  missingCountData,
} from '../../services/peopleCount';
import type {
  PeopleCountCamera,
  PeopleCountGranularity,
  PeopleCountGroup,
  PeopleCountResponse,
} from '../../types/analytics';
import { EmptyState, ErrorState } from '../ui';
import './PeopleCountPanel.css';

interface PeopleCountPanelProps {
  from: string;
  to: string;
}

const GRANULARITY_LABELS: Record<PeopleCountGranularity, string> = {
  minute: 'Minute',
  hour: 'Hour',
  day: 'Shift day',
};

export function PeopleCountPanel({ from, to }: PeopleCountPanelProps) {
  const [group, setGroup] = useState<PeopleCountGroup>('camera');
  const [granularity, setGranularity] = useState<PeopleCountGranularity | null>(null);
  const [area, setArea] = useState<string>('');
  const asked = granularity ?? defaultGranularity(from, to);

  const query = useQuery({
    queryKey: ['analytics', 'people-count', from, to, asked, group, area],
    queryFn: () => getPeopleCount({ from, to, granularity: asked, group, area: area || null }),
    refetchInterval: 60_000,
  });
  const data = query.data;

  // Cameras that have counted at some point in the viewed project (the
  // request carries the project header; switching project resets queries).
  const history = useQuery({
    queryKey: ['analytics', 'people-count', 'cameras-that-counted'],
    queryFn: () => getPeopleCount({ ...countHistoryRange(), granularity: 'day', group: 'camera' }),
    staleTime: 10 * 60_000,
  });
  const noData = useMemo(
    () => (history.data ? missingCountData(data?.no_data ?? [], camerasThatCounted(history.data)) : []),
    [data, history.data]
  );

  // Manways known in the period: with count data, or missing it.
  const areas = useMemo(() => {
    const names = new Set<string>();
    data?.series.forEach((s) => s.area && names.add(s.area));
    noData.forEach((c) => c.area && names.add(c.area));
    if (area) names.add(area);
    return [...names].sort();
  }, [data, noData, area]);

  return (
    <div className="people-count">
      <div className="people-count__controls" role="group" aria-label="People count options">
        <div className="people-count__segmented" role="radiogroup" aria-label="Lines per">
          {(['camera', 'area'] as const).map((g) => (
            <button
              key={g}
              type="button"
              role="radio"
              aria-checked={group === g}
              className={`people-count__segment ${group === g ? 'people-count__segment--on' : ''}`}
              onClick={() => setGroup(g)}
            >
              {g === 'camera' ? 'Per camera' : 'Per manway'}
            </button>
          ))}
        </div>
        <label className="people-count__field">
          Interval
          <select
            value={asked}
            onChange={(e) => setGranularity(e.target.value as PeopleCountGranularity)}
          >
            {(Object.keys(GRANULARITY_LABELS) as PeopleCountGranularity[]).map((g) => (
              <option key={g} value={g}>
                {GRANULARITY_LABELS[g]}
              </option>
            ))}
          </select>
        </label>
        <label className="people-count__field">
          Manway
          <select value={area} onChange={(e) => setArea(e.target.value)}>
            <option value="">All manways</option>
            {areas.map((a) => (
              <option key={a} value={a}>
                {a}
              </option>
            ))}
          </select>
        </label>
      </div>

      {query.isError ? (
        <ErrorState
          message="Unable to load people count"
          hint="This may be a temporary issue."
          onRetry={() => query.refetch()}
        />
      ) : !data ? (
        <div className="people-count__loading" aria-busy="true">
          Loading people count…
        </div>
      ) : (
        <PeopleCountContent data={data} asked={asked} noData={noData} />
      )}
    </div>
  );
}

function PeopleCountContent({
  data,
  asked,
  noData,
}: {
  data: PeopleCountResponse;
  asked: PeopleCountGranularity;
  noData: PeopleCountCamera[];
}) {
  const drawn = useMemo(() => chartSeries(data.series), [data.series]);
  const rows = useMemo(() => chartRows(drawn.map((d) => d.series)), [drawn]);
  const tz = data.timezone;
  const who = data.group === 'camera' ? 'Camera' : 'Manway · camera';

  return (
    <>
      {data.series.length === 0 ? (
        <EmptyState
          title="No count data for this period"
          message="Add the People count model to a camera from its model picker to record how many people it sees."
        />
      ) : (
        <div className="analytics-page__chart-card people-count__card">
          <h2 className="analytics-page__chart-title">
            People count over time · {data.group === 'camera' ? 'per camera' : 'per manway'}
          </h2>
          <p className="people-count__caption">
            Solid line: highest count in each {GRANULARITY_LABELS[data.granularity].toLowerCase()}; dashed:
            average. Times are local ({tz}).
            {data.group === 'area' &&
              " Each manway's cameras are shown separately: Inside (IN camera) and At entrance (OUT camera)."}
            {data.granularity !== asked && ` Shown per ${GRANULARITY_LABELS[data.granularity].toLowerCase()}: the range is too long for ${GRANULARITY_LABELS[asked].toLowerCase()} detail.`}
            {drawn.length < data.series.length && ` The ${drawn.length} busiest of ${data.series.length} are drawn; the table lists all.`}
          </p>
          <ul className="people-count__legend" aria-label="Series">
            {drawn.map(({ series, color }) => (
              <li key={series.key}>
                <span className="people-count__swatch" style={{ backgroundColor: color }} aria-hidden="true" />
                {series.label}
              </li>
            ))}
          </ul>
          <div className="people-count__chart">
            <ResponsiveContainer width="100%" height={300}>
              <LineChart data={rows} margin={{ top: 8, right: 16, bottom: 4, left: 0 }}>
                <CartesianGrid stroke="#eeeeee" vertical={false} />
                <XAxis
                  dataKey="t"
                  type="number"
                  scale="time"
                  domain={['dataMin', 'dataMax']}
                  tickFormatter={(t: number) => formatSiteTime(t, tz, data.granularity)}
                  tick={{ fontSize: 11, fill: '#666666' }}
                  stroke="#cccccc"
                />
                <YAxis
                  allowDecimals={false}
                  width={36}
                  tick={{ fontSize: 11, fill: '#666666' }}
                  stroke="#cccccc"
                />
                <Tooltip
                  content={<CountTooltip data={data} drawn={drawn} />}
                  cursor={{ stroke: '#999999', strokeWidth: 1 }}
                />
                {drawn.flatMap(({ series, color }) => [
                  <Line
                    key={maxKey(series.key)}
                    dataKey={maxKey(series.key)}
                    name={`${series.label} max`}
                    stroke={color}
                    strokeWidth={2}
                    dot={rows.length < 3 ? { r: 4 } : false}
                    connectNulls={false}
                    isAnimationActive={false}
                  />,
                  <Line
                    key={avgKey(series.key)}
                    dataKey={avgKey(series.key)}
                    name={`${series.label} average`}
                    stroke={color}
                    strokeWidth={2}
                    strokeDasharray="5 4"
                    dot={false}
                    connectNulls={false}
                    isAnimationActive={false}
                  />,
                ])}
              </LineChart>
            </ResponsiveContainer>
          </div>
        </div>
      )}

      {data.shift_peaks.length > 0 && (
        <div className="analytics-page__chart-card people-count__card">
          <h2 className="analytics-page__chart-title">Peak per shift</h2>
          <div className="people-count__table-wrap">
            <table className="people-count__table">
              <thead>
                <tr>
                  <th scope="col">Shift day</th>
                  <th scope="col">Shift</th>
                  <th scope="col">{who}</th>
                  <th scope="col" className="people-count__num">Peak</th>
                  <th scope="col">Peak at</th>
                  <th scope="col" className="people-count__num">Average</th>
                </tr>
              </thead>
              <tbody>
                {data.shift_peaks.map((p) => (
                  <tr key={`${p.shift_day}|${p.shift}|${p.key}`}>
                    <td>{formatSiteTime(p.shift_start, tz, 'day')}</td>
                    <td>{p.shift}</td>
                    <td>{p.label}</td>
                    <td className="people-count__num">{p.max_count}</td>
                    <td>{formatSiteTime(p.peak_at, tz, 'peak')}</td>
                    <td className="people-count__num">{p.avg_count.toFixed(1)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {noData.length > 0 && (
        <p className="people-count__no-data">
          <strong>No count data</strong> in this period ({noData.length} camera{noData.length === 1 ? '' : 's'} that
          counted earlier in this project):{' '}
          {noData.map((c) => c.camera_name).join(', ')}
        </p>
      )}
    </>
  );
}

function CountTooltip({
  active,
  payload,
  data,
  drawn,
}: TooltipProps<number, string> & {
  data: PeopleCountResponse;
  drawn: ReturnType<typeof chartSeries>;
}) {
  if (!active || !payload || payload.length === 0) return null;
  const row = payload[0]?.payload as Record<string, number | null> | undefined;
  if (!row) return null;
  const lines = drawn.filter(({ series }) => row[maxKey(series.key)] != null);
  if (lines.length === 0) return null;
  return (
    <div className="people-count__tooltip">
      <div className="people-count__tooltip-time">
        {formatSiteTime(Number(row.t), data.timezone, data.granularity)}
      </div>
      {lines.map(({ series, color }) => (
        <div key={series.key} className="people-count__tooltip-row">
          <span className="people-count__swatch" style={{ backgroundColor: color }} aria-hidden="true" />
          <span className="people-count__tooltip-label">{series.label}</span>
          <span>
            max <strong>{row[maxKey(series.key)]}</strong> · avg {Number(row[avgKey(series.key)]).toFixed(1)}
          </span>
        </div>
      ))}
    </div>
  );
}
