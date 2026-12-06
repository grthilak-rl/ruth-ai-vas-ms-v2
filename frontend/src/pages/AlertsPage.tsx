import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { AlertsList, AlertsFilterSidebar, DEFAULT_FILTERS, type AlertFilters, type DateRange } from '../components/alerts';
import {
  DEFAULT_PAGE_SIZE,
  PAGE_SIZE_OPTIONS,
  listStateFromSearch,
  listStateToSearch,
  type AlertsListState,
} from '../components/alerts/alertFilters';
import { useDevicesQuery, useViolationTypesQuery } from '../state';
import { useCurrentShiftQuery } from '../state/hooks';
import type { SiteClock } from '../components/alerts/alertFilters';
import {
  getStoredPageSize,
  readScrollPosition,
  rememberListSearch,
  saveScrollPosition,
  storePageSize,
} from '../utils/alertsListMemory';
import { useProjectView } from '../state/project/projectView';
import { fetchProjectCameras, projectQueryKeys } from '../state/project/projectsApi';
import { PROJECT_PARAM } from '../state/project/viewProject';
import './AlertsPage.css';

/**
 * Alerts List Page (F2/E5)
 *
 * Path: /alerts
 *
 * The most critical operator workflow: viewing, triaging, and acting on
 * live violations.
 *
 * Layout:
 * - Left sidebar: Filter controls (Status, Date Range, Camera, Severity, Area, Type)
 * - Main area: summary strip and incidents list
 *
 * The list's state — filters, page, page size, expanded incident — lives in
 * the URL, so opening a violation and coming Back, a refresh, or a shared
 * link all show the same list. Changes replace the history entry rather
 * than push one, so Back leaves the page instead of stepping through
 * filter clicks. The page size is also remembered per browser as the
 * default, and the scroll position per list URL.
 */
const SITE_WAIT_MS = 3000;

export function AlertsPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const search = searchParams.toString();
  const defaultPageSize = getStoredPageSize(DEFAULT_PAGE_SIZE, PAGE_SIZE_OPTIONS);
  // A past project's data is all older than a week: show all of it by default.
  const { viewedSlug } = useProjectView();
  const defaultRange: DateRange = viewedSlug ? 'all' : DEFAULT_FILTERS.range;

  // Parsed from the string, so the objects only change when the URL does.
  const state = useMemo(
    () => listStateFromSearch(new URLSearchParams(search), defaultPageSize, defaultRange),
    [search, defaultPageSize, defaultRange]
  );

  const update = useCallback(
    (patch: Partial<AlertsListState>) => {
      const next = listStateToSearch({ ...state, ...patch }, defaultPageSize, defaultRange);
      // The viewed project is not list state, but must survive a filter change.
      const project = searchParams.get(PROJECT_PARAM);
      if (project) next.set(PROJECT_PARAM, project);
      setSearchParams(next, { replace: true });
    },
    [state, defaultPageSize, defaultRange, setSearchParams, searchParams]
  );

  // "Back to Alerts" on a violation returns to this exact list.
  useEffect(() => {
    rememberListSearch(search);
  }, [search]);

  // The site clock: the current shift day for "Today" and "Last 7 / 30 days",
  // the shift for "Current shift", all resolved by the server. Settled
  // (loaded or failed) before those ranges fetch.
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
  // Wait for it at most SITE_WAIT_MS: a slow shift endpoint must not hold
  // the list back; "Today" then uses the browser's day until it arrives.
  const [siteWaitOver, setSiteWaitOver] = useState(false);
  useEffect(() => {
    const timer = window.setTimeout(() => setSiteWaitOver(true), SITE_WAIT_MS);
    return () => window.clearTimeout(timer);
  }, []);
  const siteReady = !currentShift.isPending || siteWaitOver;
  // A past project has no current shift.
  const showShiftPreset = currentShift.data?.mode === 'shifts' && viewedSlug === null;

  // Fetch devices for camera filter dropdown. In a past project: that
  // project's cameras, including the ones disabled or retired since it
  // ended (the project-cameras list below decides which; the server keeps
  // retired cameras only for ended/archived projects).
  const { data: devicesData, isLoading: devicesLoading } = useDevicesQuery({
    includeDisabled: viewedSlug !== null,
    includeRetired: viewedSlug !== null,
  });
  const projectCameras = useQuery({
    queryKey: projectQueryKeys.cameras(viewedSlug ?? ''),
    queryFn: () => fetchProjectCameras(viewedSlug ?? ''),
    enabled: viewedSlug !== null,
    staleTime: 5 * 60_000,
  });
  const cameras = useMemo(() => {
    const all = devicesData?.items ?? [];
    if (!viewedSlug || !projectCameras.data) return all;
    const ids = new Set(projectCameras.data.map((c) => c.id));
    return all.filter((d) => ids.has(d.id));
  }, [devicesData?.items, viewedSlug, projectCameras.data]);

  // Violation families and specific types that occur, for the type dropdown
  const { data: typesData, isLoading: typesLoading } = useViolationTypesQuery();
  const typeOptions = useMemo(() => typesData?.items ?? [], [typesData?.items]);

  const handleFiltersChange = useCallback(
    (filters: AlertFilters) => update({ filters, page: 1, expanded: null }),
    [update]
  );
  const handlePageChange = useCallback((page: number) => update({ page, expanded: null }), [update]);
  const handlePageSizeChange = useCallback(
    (pageSize: number) => {
      storePageSize(pageSize);
      update({ pageSize, page: 1, expanded: null });
    },
    [update]
  );
  const handleToggleExpand = useCallback((expanded: string | null) => update({ expanded }), [update]);
  const handleShowAllStatuses = useCallback(
    () => update({ filters: { ...state.filters, statuses: [] }, page: 1, expanded: null }),
    [update, state.filters]
  );

  // Scroll: the list scrolls inside .alerts-page__main, not the window, so
  // it is saved per list URL and restored once that list has rendered.
  // A different URL (new filters, next page) has no saved position, so it
  // starts at the top.
  const mainRef = useRef<HTMLElement>(null);
  const restoredFor = useRef<string | null>(null);
  const frame = useRef<number | null>(null);

  const handleScroll = useCallback(() => {
    if (restoredFor.current !== search) return; // don't record the jump before restoring
    if (frame.current !== null) cancelAnimationFrame(frame.current);
    frame.current = requestAnimationFrame(() => {
      frame.current = null;
      if (mainRef.current) saveScrollPosition(search, mainRef.current.scrollTop);
    });
  }, [search]);

  const handleListReady = useCallback(() => {
    if (restoredFor.current === search || !mainRef.current) return;
    restoredFor.current = search;
    mainRef.current.scrollTop = readScrollPosition(search);
  }, [search]);

  useEffect(
    () => () => {
      if (frame.current !== null) cancelAnimationFrame(frame.current);
    },
    []
  );

  return (
    <div className="alerts-page">
      <AlertsFilterSidebar
        filters={state.filters}
        onFiltersChange={handleFiltersChange}
        cameras={cameras}
        camerasLoading={devicesLoading}
        typeOptions={typeOptions}
        typeOptionsLoading={typesLoading}
        showShiftPreset={showShiftPreset}
      />
      <main className="alerts-page__main" ref={mainRef} onScroll={handleScroll}>
        <section className="alerts-page__content">
          <AlertsList
            filters={state.filters}
            page={state.page}
            pageSize={state.pageSize}
            expanded={state.expanded}
            onPageChange={handlePageChange}
            onPageSizeChange={handlePageSizeChange}
            onToggleExpand={handleToggleExpand}
            onReady={handleListReady}
            site={site}
            siteReady={siteReady}
            onShowAllStatuses={handleShowAllStatuses}
          />
        </section>
      </main>
    </div>
  );
}
