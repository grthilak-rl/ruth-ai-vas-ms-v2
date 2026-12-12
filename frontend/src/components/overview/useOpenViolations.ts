import { useMemo } from 'react';
import { useIncidentsQuery } from '../../state';
import { useCurrentShiftQuery } from '../../state/hooks';
import { useProjectView } from '../../state/project/projectView';
import {
  DEFAULT_FILTERS,
  alertFiltersToParams,
  type AlertFilters,
  type SiteClock,
} from '../alerts/alertFilters';

/**
 * The filters the Violations page opens with: open, last 7 shift days (all
 * time in a past project). The Overview counts exactly what "View All"
 * lands on, so the two numbers agree.
 */
export function overviewViolationFilters(viewingPastProject: boolean): AlertFilters {
  return { ...DEFAULT_FILTERS, range: viewingPastProject ? 'all' : DEFAULT_FILTERS.range };
}

export interface OpenViolationsSummary {
  /** Open violations: detections grouped (same camera, repeats in the window) */
  violations: number | null;
  /** The open detections behind them */
  detections: number | null;
  /** "Last 7 days" / "All time", for the card */
  rangeLabel: string;
  isLoading: boolean;
  isError: boolean;
}

/**
 * Open violations with detections as the secondary number, the same terms
 * and the same query as the Violations page's summary strip. Replaces the
 * old "Open Alerts", which was every open detection ever (3,555 on 12 Dec,
 * against the page's 180 violations / 1,962 detections).
 */
export function useOpenViolations(): OpenViolationsSummary {
  const { viewedSlug } = useProjectView();
  const pastProject = viewedSlug !== null;
  const currentShift = useCurrentShiftQuery();

  const site = useMemo<SiteClock>(
    () => ({
      timeZone: currentShift.data?.timezone,
      shift: currentShift.data
        ? { start: currentShift.data.start, end: currentShift.data.end, name: currentShift.data.name }
        : null,
      dayStart: currentShift.data?.day_start_at,
      dayStartTime: currentShift.data?.day_start,
    }),
    [currentShift.data]
  );

  // limit 1: only the totals are wanted. Built once per site clock, so the
  // query key holds still (the 7-day window starts at a shift-day boundary).
  const params = useMemo(
    () => alertFiltersToParams(overviewViolationFilters(pastProject), 1, 1, new Date(), site),
    [pastProject, site]
  );

  // Like the page, wait for the site clock (it decides where "7 days" starts);
  // a failed shift lookup falls back to the browser's day.
  const { data, isLoading, isError } = useIncidentsQuery(params, {
    enabled: pastProject || !currentShift.isPending,
  });

  return {
    violations: data ? data.total : null,
    detections: data ? data.violations_total : null,
    rangeLabel: pastProject ? 'All time' : 'Last 7 days',
    isLoading: isLoading || (!pastProject && currentShift.isPending),
    isError,
  };
}
