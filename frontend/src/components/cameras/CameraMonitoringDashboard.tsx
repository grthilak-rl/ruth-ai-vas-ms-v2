import { useState, useEffect, useMemo, useCallback, type CSSProperties } from 'react';
import { useQueries, useQueryClient } from '@tanstack/react-query';
import { CameraGridSelector } from './CameraGridSelector';
import { CameraSelectorDropdown } from './CameraSelectorDropdown';
import { ShiftConfigDropdown } from './ShiftConfigDropdown';
import { ShiftIndicator } from './ShiftIndicator';
import { CameraGridCell } from './CameraGridCell';
import { useParkedCameras } from '../../state/hooks/useParkedCameras';
import { useShiftViolationCountsQuery } from '../../state/hooks/useShiftQuery';
import type { AIModel } from './AIModelSelector';
import type { Device } from '../../state';
import type { ModelConfig } from '../../types/geofencing';
import {
  getGridCells,
  getGridLayout,
  getSelectedCameraIds,
  seedGridCells,
  setGridCells,
  setGridLayout,
  setSelectedCameraIds,
} from '../../utils/cameraGridPreferences';
import {
  PANE_GRID_SIZES,
  getPaneTileCount,
  presetSizeOf,
} from '../../utils/viewingPanePreferences';
import {
  type CellAssignments,
  type PaneLayout,
  FEED_ASPECT,
  applySelection,
  packIntoLayout,
  visibleCameraIds,
  visibleCellKeys,
} from '../../utils/viewingPaneLayout';
import { GridLayoutPicker } from '../viewing-pane/GridLayoutPicker';
import { usePaneLayout } from '../viewing-pane/usePaneLayout';
import type { ModelStatusInfo } from '../../state/api/models.api';
import { useModelsStatusQuery } from '../../state/hooks/useModelsStatusQuery';
import { type CameraModelsResponse, getCameraStatus as getSharedCameraStatus } from '../../state/api/devices.api';
import { ApiError } from '../../state/api/errors';
import { queryKeys } from '../../state/queryKeys';
import {
  cameraModelsQueryOptions,
  useAddCameraModelMutation,
  useUpdateCameraModelMutation,
  useRemoveCameraModelMutation,
} from '../../state/hooks/useDevicesQuery';
import {
  configsFor,
  enabledModelIdsFor,
  executeToggle,
  modelProblemsFor,
  pickerModels,
  planToggle,
  ppeOverlapWarning,
  savedModelIdsFor,
  type ToggleAction,
} from './pickerState';
import { useDeviceSync } from '../../state/hooks/useDeviceSync';
import './CameraMonitoringDashboard.css';

/**
 * CameraMonitoringDashboard Component
 *
 * Consolidated multi-camera monitoring dashboard that replaces the two-page architecture.
 * Per F7:
 * - Configurable grid layouts (1×1 through 5×5)
 * - Camera selector dropdown for multi-select
 * - Per-camera AI model toggles
 * - All state variations (loading, connecting, live, offline, error, degraded)
 * - Grid size and selected cameras persist in localStorage
 * - AI model toggles show the server's state: each one adds or removes one
 *   model through /devices/{id}/models (see pickerState.ts)
 *
 * States per F7 §8:
 * - Loading: Initial dashboard load
 * - Empty: No cameras configured
 * - Error: Dashboard API failure
 */

interface CameraMonitoringDashboardProps {
  cameras: Device[];
  isLoading: boolean;
  isError: boolean;
  onRetry: () => void;
  /**
   * Whether `cameras` was fetched including cameras disabled in VAS, and the
   * setter for that choice. The page owns the state because it owns the
   * query; the dashboard only renders the control.
   */
  showDisabled: boolean;
  onShowDisabledChange: (show: boolean) => void;
  /** Same for cameras retired in VAS (hidden by default). Optional. */
  showRetired?: boolean;
  onShowRetiredChange?: (show: boolean) => void;
}

/** Operator-facing text for a failed picker change. */
function pickerErrorMessage(kind: ToggleAction['kind'], modelId: string, error: unknown): string {
  const verb = kind === 'add' ? 'start' : kind === 'remove' ? 'stop' : 'update';
  const reason = error instanceof ApiError ? error.message : 'unexpected error';
  return `Could not ${verb} ${modelId}: ${reason}`;
}

export function CameraMonitoringDashboard({
  cameras,
  isLoading,
  isError,
  onRetry,
  showDisabled,
  onShowDisabledChange,
  showRetired = false,
  onShowRetiredChange,
}: CameraMonitoringDashboardProps) {
  // Cameras auto-resume has given up on, for the tile badge (BL-11 A).
  const parkedCameras = useParkedCameras();
  // Grid layout (rows x columns) and which camera sits at which position.
  // Positions are never trimmed on a layout change — shrinking hides tiles,
  // growing back shows the same cameras where they were — the same model as
  // the Viewing Pane, via the shared viewingPaneLayout maths.
  //
  // null cells = nothing saved yet; seeded below once the camera list loads.
  const [gridLayout, setGridLayoutState] = useState<PaneLayout>(getGridLayout);
  const [gridCells, setGridCellsState] = useState<CellAssignments | null>(getGridCells);

  // Layout the Viewing Pane will open with. Stored in the pane's own
  // preferences so choosing it here and opening the wall agree, and so the
  // wall keeps it across reloads. Shared live with an open wall window in
  // both directions (see usePaneLayout).
  const [paneLayout, setPaneLayout] = usePaneLayout();
  const paneGridSize = presetSizeOf(paneLayout);

  // The selection is now derived: the cameras the grid shows, reading order.
  // It is still persisted because the Viewing Pane offers exactly these
  // cameras in its tile pickers, and the selector dropdown edits it.
  const selectedCameraIds = useMemo(
    () => visibleCameraIds(gridCells ?? {}, gridLayout),
    [gridCells, gridLayout]
  );

  const commitGrid = useCallback((cells: CellAssignments, layout: PaneLayout) => {
    setGridCellsState(cells);
    setGridCells(cells);
    setSelectedCameraIds(visibleCameraIds(cells, layout));
  }, []);

  // Available AI models from backend, on the shared polling hook (30 s, and
  // refetched when the tab regains focus). This page used to read the list
  // once on mount, so a tab left open across a deploy kept offering models
  // that had been retired.
  const modelsStatusQuery = useModelsStatusQuery();
  const modelsLoading = modelsStatusQuery.isLoading;
  const availableModels = useMemo<ModelStatusInfo[]>(
    () => modelsStatusQuery.data?.models ?? [],
    [modelsStatusQuery.data]
  );

  // Pull any cameras added in VAS since Ruth's backend last synced, so the
  // grid and Camera Selector reflect the VAS devices page without a
  // ruth-ai-backend restart. Non-blocking — the dashboard renders from the
  // cached device list and updates in place when the sync lands. syncNow is
  // throttled and deduplicated, so a remount (or the selector opening right
  // after) is a no-op rather than a second VAS round-trip.
  const { syncNow } = useDeviceSync();
  useEffect(() => {
    void syncNow();
  }, [syncNow]);

  // Seed positions once, when nothing is saved: first run, or a browser from
  // before positions existed (seedGridCells reproduces what it showed then).
  // Never re-seeded after that, and never pruned on availability: a camera
  // that drops out of the list keeps its tile, which shows empty until the
  // camera comes back.
  useEffect(() => {
    if (gridCells !== null || cameras.length === 0) return;
    commitGrid(
      seedGridCells(gridLayout, cameras.map((c) => c.id), getSelectedCameraIds()),
      gridLayout
    );
  }, [cameras, gridCells, gridLayout, commitGrid]);

  const handleGridLayoutChange = (layout: PaneLayout) => {
    setGridLayoutState(layout);
    setGridLayout(layout);
    // Re-derive the persisted selection for the new layout; positions stay.
    if (gridCells) commitGrid(gridCells, layout);
  };

  // Fit promises every camera ends up on screen, so cameras parked outside
  // the new layout move into its free tiles; visible ones stay put.
  const handleGridFit = (layout: PaneLayout) => {
    setGridLayoutState(layout);
    setGridLayout(layout);
    commitGrid(packIntoLayout(gridCells ?? {}, layout), layout);
  };

  // Dropdown checkboxes -> positions: kept cameras stay where they are, new
  // ones fill the first free tiles (see applySelection).
  const handleCameraSelectionChange = (cameraIds: string[]) => {
    commitGrid(applySelection(gridCells ?? {}, gridLayout, cameraIds), gridLayout);
  };

  const camerasById = useMemo(() => {
    const map = new Map<string, Device>();
    for (const camera of cameras) map.set(camera.id, camera);
    return map;
  }, [cameras]);

  // Distinct cameras on the grid, shown or parked, that exist right now:
  // what Fit has to hold.
  const gridCameraCount = useMemo(
    () => new Set(Object.values(gridCells ?? {}).filter((id) => camerasById.has(id))).size,
    [gridCells, camerasById]
  );

  // Cameras on screen that exist right now, reading order.
  const selectedCameras = useMemo(
    () =>
      selectedCameraIds
        .map((id) => camerasById.get(id))
        .filter((camera): camera is Device => camera !== undefined),
    [selectedCameraIds, camerasById]
  );

  // What runs on each camera comes from the server. Cameras the devices list
  // reports as AI-enabled fetch their model list (configs included);
  // others read whatever the cache holds, which the picker fills when it
  // opens. Mutations write their response straight into this cache.
  const queryClient = useQueryClient();
  const cameraModelQueries = useQueries({
    queries: selectedCameras.map((camera) =>
      cameraModelsQueryOptions(camera.id, camera.streaming.ai_enabled)
    ),
  });
  const serverModels = useMemo(() => {
    const byCamera: Record<string, CameraModelsResponse | undefined> = {};
    selectedCameras.forEach((camera, i) => {
      byCamera[camera.id] = cameraModelQueries[i]?.data;
    });
    return byCamera;
  }, [selectedCameras, cameraModelQueries]);

  const runningModelIds = useCallback(
    (camera: Device): string[] => enabledModelIdsFor(camera.streaming, serverModels[camera.id]),
    [serverModels]
  );
  const cameraConfigs = useCallback(
    (camera: Device): Record<string, ModelConfig> => configsFor(camera.streaming, serverModels[camera.id]),
    [serverModels]
  );

  // One in-flight change and the last error, per camera. No optimistic
  // flip: a row shows "Applying" until the server's answer lands.
  const [pendingModel, setPendingModel] = useState<Record<string, string | undefined>>({});
  const [pickerErrors, setPickerErrors] = useState<Record<string, string | undefined>>({});

  // Each writes its response (the camera's model list) into the cache and
  // invalidates queryKeys.devices.all, so tiles, overlays and the picker
  // follow at once rather than on the 120s devices poll.
  const addModelMutation = useAddCameraModelMutation();
  const updateModelMutation = useUpdateCameraModelMutation();
  const removeModelMutation = useRemoveCameraModelMutation();

  // Handle AI model toggle: one call on /devices/{id}/models per change.
  const handleModelToggle = useCallback(async (cameraId: string, modelId: string, enabled: boolean, config?: ModelConfig) => {
    const camera = cameras.find((c) => c.id === cameraId);
    if (!camera || pendingModel[cameraId]) return;

    // Saved ids too: Remove on a saved model that was not started (not
    // installed) deletes it from the camera's saved list.
    const action = planToggle(enabled, modelId, savedModelIdsFor(camera.streaming, serverModels[cameraId]), config);
    if (action.kind === 'noop') return;

    setPendingModel((prev) => ({ ...prev, [cameraId]: modelId }));
    setPickerErrors((prev) => ({ ...prev, [cameraId]: undefined }));
    try {
      await executeToggle(action, {
        add: (entry) => addModelMutation.mutateAsync({ deviceId: cameraId, entry }),
        update: (changes) => updateModelMutation.mutateAsync({ deviceId: cameraId, modelId, changes }),
        remove: () => removeModelMutation.mutateAsync({ deviceId: cameraId, modelId }),
      });
    } catch (error) {
      console.error(`[CameraMonitoring] ${action.kind} ${modelId} failed:`, error);
      setPickerErrors((prev) => ({ ...prev, [cameraId]: pickerErrorMessage(action.kind, modelId, error) }));
      // Whatever happened, show what the server has now.
      void queryClient.invalidateQueries({ queryKey: queryKeys.devices.models(cameraId) });
    } finally {
      setPendingModel((prev) => ({ ...prev, [cameraId]: undefined }));
    }
  }, [cameras, pendingModel, serverModels, addModelMutation, updateModelMutation, removeModelMutation, queryClient]);

  // Refresh one camera's server state when its picker opens: another
  // operator may have changed it since the last fetch.
  const handlePickerOpen = useCallback((cameraId: string) => {
    void queryClient.fetchQuery(cameraModelsQueryOptions(cameraId));
  }, [queryClient]);

  // chane_tank_monitor: operator confirmed a clicked ROI circle. Merge it into
  // that model's config and persist it (so the headless inference loop picks
  // it up). The cached list is updated first so the overlay uses the new ROI
  // at once; a failure refetches the server's version.
  const handleRoiConfirm = useCallback(async (
    cameraId: string,
    modelId: string,
    roiCircle: { cx: number; cy: number; r: number },
  ) => {
    const camera = cameras.find((c) => c.id === cameraId);
    if (!camera) return;
    const merged: ModelConfig = {
      ...(cameraConfigs(camera)[modelId] || {}),
      roi_circle: roiCircle,
    };
    queryClient.setQueryData<CameraModelsResponse>(queryKeys.devices.models(cameraId), (prev) =>
      prev
        ? { ...prev, models: prev.models.map((m) => (m.model_id === modelId ? { ...m, config: merged } : m)) }
        : prev
    );
    try {
      await updateModelMutation.mutateAsync({ deviceId: cameraId, modelId, changes: { config: merged } });
    } catch (error) {
      console.error('[CameraMonitoring] Failed to persist ROI config:', error);
      setPickerErrors((prev) => ({ ...prev, [cameraId]: pickerErrorMessage('update', modelId, error) }));
      void queryClient.invalidateQueries({ queryKey: queryKeys.devices.models(cameraId) });
    }
  }, [cameras, cameraConfigs, queryClient, updateModelMutation]);

  // Handle fullscreen
  const handleFullscreen = useCallback(
    (cameraId: string) => {
      window.open(`/cameras/fullscreen/${cameraId}`, '_blank');
    },
    []
  );

  // Unreviewed violations raised during the current shift, per camera.
  // One request covers every tile on the grid; the backend owns both the
  // shift window and the counting, so the number on a card and the shift
  // named in the toolbar always describe the same window.
  const shiftCountsQuery = useShiftViolationCountsQuery(selectedCameraIds);
  const violationCounts = shiftCountsQuery.data?.counts;

  // Get AI models for a camera: every healthy or degraded runtime model,
  // ticked when the server says it runs on this camera.
  const getAIModelsForCamera = useCallback(
    (camera: Device): AIModel[] => {
      if (modelsLoading || availableModels.length === 0) {
        return [];
      }
      return pickerModels(availableModels, runningModelIds(camera), pendingModel[camera.id], serverModels[camera.id]);
    },
    [availableModels, modelsLoading, runningModelIds, pendingModel, serverModels]
  );

  // Get detection status for a camera
  const getDetectionStatusForCamera = useCallback(
    (camera: Device): 'active' | 'degraded' | 'unavailable' | 'plain' => {
      const models = getAIModelsForCamera(camera);
      const activeModels = models.filter((m) => m.state === 'active');
      const degradedModels = models.filter((m) => m.state === 'degraded');

      if (activeModels.length > 0) return 'active';
      if (degradedModels.length > 0) return 'degraded';
      if (models.some((m) => m.state === 'unavailable')) return 'unavailable';
      return 'plain';
    },
    [getAIModelsForCamera]
  );

  // Get camera status. From video_live (VAS's measured video state), via the
  // shared helper — is_active alone said LIVE for a camera that had been
  // unreachable for an hour, and the player sat on a connection error.
  const getCameraStatus = (camera: Device): 'live' | 'offline' | 'connecting' | 'error' => {
    return getSharedCameraStatus(camera) === 'live' ? 'live' : 'offline';
  };

  // One tile per visible position: the camera there, or an empty slot (no
  // camera assigned, or one that isn't in the list right now).
  const gridTiles = useMemo(
    () =>
      visibleCellKeys(gridLayout).map((key) => {
        const camera = gridCells?.[key] ? camerasById.get(gridCells[key]) : undefined;
        return camera
          ? { type: 'camera' as const, key, camera }
          : { type: 'empty' as const, key };
      }),
    [gridLayout, gridCells, camerasById]
  );

  // Square layouts keep their existing classes (and responsive rules);
  // anything else sizes from CSS variables, bucketed by column count so the
  // narrow-screen rules can still collapse wide layouts.
  const isSquareGrid = gridLayout.rows === gridLayout.cols;
  const gridClassName = isSquareGrid
    ? `camera-monitoring-dashboard__grid camera-monitoring-dashboard__grid--${gridLayout.rows}x${gridLayout.cols}`
    : `camera-monitoring-dashboard__grid camera-monitoring-dashboard__grid--custom ${
        gridLayout.cols >= 4
          ? 'camera-monitoring-dashboard__grid--custom-wide'
          : gridLayout.cols === 3
            ? 'camera-monitoring-dashboard__grid--custom-medium'
            : ''
      }`;
  const gridStyle = isSquareGrid
    ? undefined
    : ({
        '--grid-rows': gridLayout.rows,
        '--grid-cols': gridLayout.cols,
      } as CSSProperties);
  const gridCapacity = gridLayout.rows * gridLayout.cols;

  // Open the wall in its OWN window, not this tab.
  //
  // The operator runs two displays: the management view on the workstation and
  // the wall on a monitoring TV. Navigating in-tab would replace the view they
  // are working in, so this opens a separate window that can be dragged to the
  // TV and fullscreened there while this tab stays on the monitoring page.
  //
  // The window is NAMED, so clicking again focuses the existing wall rather
  // than spawning a second copy — a second copy would mean a second set of
  // WebRTC consumers decoding the same feeds. popup=yes drops the tab/address
  // bar so it behaves like a display surface; the route already renders
  // outside AppShell, so there is no app chrome either.
  const handleOpenViewingPane = useCallback(() => {
    const features = [
      'popup=yes',
      'noopener=no',
      'width=1280',
      'height=720',
      'menubar=no',
      'toolbar=no',
      'location=no',
      'status=no',
      'resizable=yes',
      'scrollbars=no',
    ].join(',');

    const paneWindow = window.open('/cameras/viewing-pane', 'ruth-ai-viewing-pane', features);

    if (paneWindow) {
      // Already-open wall: bring it forward instead of leaving the operator
      // wondering why the click did nothing.
      paneWindow.focus();
    } else {
      console.warn(
        '[CameraMonitoring] Viewing Pane window was blocked. Allow pop-ups for this site.'
      );
    }
  }, []);

  // Retired-camera visibility. Shared by all three toolbars for the same
  // reason as the Viewing Pane control below: the operator must find it in
  // the same place whether the grid is loading, empty or populated —
  // particularly in the empty state, where "no cameras" may be exactly
  // because every camera at this site is disabled.
  const disabledCamerasToggle = (
    <>
      <label className="camera-monitoring-dashboard__show-disabled">
        <input
          type="checkbox"
          checked={showDisabled}
          onChange={(event) => onShowDisabledChange(event.target.checked)}
        />
        <span>Show disabled cameras</span>
      </label>
      {onShowRetiredChange && (
        <label className="camera-monitoring-dashboard__show-disabled">
          <input
            type="checkbox"
            checked={showRetired}
            onChange={(event) => onShowRetiredChange(event.target.checked)}
          />
          <span>Show retired cameras</span>
        </label>
      )}
    </>
  );

  // Viewing Pane entry. Shared by the loading / empty / main toolbars so the
  // control is in the same place regardless of dashboard state.
  //
  // A button rather than a <Link>: this must open a separate window, not
  // navigate this tab. The route is still a real bookmarkable URL for kiosk
  // use — see handleOpenViewingPane.
  const viewingPaneControls = (
    <div className="camera-monitoring-dashboard__viewing-pane-controls">
      <span className="camera-monitoring-dashboard__viewing-pane-label">Viewing Pane:</span>
      <div
        className="camera-monitoring-dashboard__viewing-pane-tiles"
        role="group"
        aria-label="Viewing pane tile count"
      >
        {PANE_GRID_SIZES.map((size) => (
          <button
            key={size}
            type="button"
            className={`camera-monitoring-dashboard__viewing-pane-tile-button ${
              size === paneGridSize
                ? 'camera-monitoring-dashboard__viewing-pane-tile-button--active'
                : ''
            }`}
            onClick={() => setPaneLayout({ rows: size, cols: size })}
            aria-pressed={size === paneGridSize}
            title={`${size}x${size} (${getPaneTileCount(size)} tiles)`}
          >
            {getPaneTileCount(size)}
          </button>
        ))}
        {/* Custom rows x columns. Fit counts the cameras selected here — the
            same list the wall offers in its tile pickers. The wall normally
            runs on a 16:9 TV rather than in this window, so Fit assumes 16:9
            instead of measuring this one. */}
        <GridLayoutPicker
          layout={paneLayout}
          fitCount={selectedCameras.length}
          onSelect={setPaneLayout}
          viewportAspect={FEED_ASPECT}
          variant="light"
          triggerClassName="camera-monitoring-dashboard__viewing-pane-tile-button"
          triggerActiveClassName="camera-monitoring-dashboard__viewing-pane-tile-button--active"
        />
      </div>
      <button
        type="button"
        className="camera-monitoring-dashboard__viewing-pane-button"
        onClick={handleOpenViewingPane}
        title="Opens in a separate window you can move to the monitoring TV"
      >
        ⛶ Open Viewing Pane
      </button>
    </div>
  );

  // Loading state
  if (isLoading) {
    return (
      <div className="camera-monitoring-dashboard">
        <div className="camera-monitoring-dashboard__toolbar">
          <CameraGridSelector
            layout={gridLayout}
            onLayoutChange={handleGridLayoutChange}
            fitCount={gridCameraCount}
            onFit={handleGridFit}
          />
          <CameraSelectorDropdown
            cameras={cameras}
            selectedCameraIds={selectedCameraIds}
            maxCameras={gridCapacity}
            layoutLabel={`${gridLayout.rows}×${gridLayout.cols}`}
            onSelectionChange={handleCameraSelectionChange}
          />
          <ShiftConfigDropdown />
          <ShiftIndicator />
          {disabledCamerasToggle}
          {viewingPaneControls}
        </div>
        <div className={gridClassName} style={gridStyle}>
          {Array.from({ length: gridCapacity }).map((_, index) => (
            <div key={index} className="camera-monitoring-dashboard__skeleton" />
          ))}
        </div>
      </div>
    );
  }

  // Error state
  if (isError) {
    return (
      <div className="camera-monitoring-dashboard">
        <div className="camera-monitoring-dashboard__error-state">
          <div className="camera-monitoring-dashboard__error-content">
            <p className="camera-monitoring-dashboard__error-title">⚠ Unable to load cameras</p>
            <p className="camera-monitoring-dashboard__error-message">
              Could not retrieve camera list. This may be a temporary issue.
            </p>
            <button
              type="button"
              className="camera-monitoring-dashboard__retry-button"
              onClick={onRetry}
            >
              Retry
            </button>
          </div>
        </div>
      </div>
    );
  }

  // Empty state
  if (cameras.length === 0) {
    return (
      <div className="camera-monitoring-dashboard">
        <div className="camera-monitoring-dashboard__toolbar">
          <CameraGridSelector
            layout={gridLayout}
            onLayoutChange={handleGridLayoutChange}
            fitCount={gridCameraCount}
            onFit={handleGridFit}
          />
          <CameraSelectorDropdown
            cameras={cameras}
            selectedCameraIds={selectedCameraIds}
            maxCameras={gridCapacity}
            layoutLabel={`${gridLayout.rows}×${gridLayout.cols}`}
            onSelectionChange={handleCameraSelectionChange}
          />
          <ShiftConfigDropdown />
          <ShiftIndicator />
          {disabledCamerasToggle}
          {viewingPaneControls}
        </div>
        <div className="camera-monitoring-dashboard__empty-state">
          <div className="camera-monitoring-dashboard__empty-content">
            <p className="camera-monitoring-dashboard__empty-title">No cameras configured</p>
            <p className="camera-monitoring-dashboard__empty-message">
              Contact your admin to add cameras to the system.
            </p>
          </div>
        </div>
      </div>
    );
  }

  // Main state
  return (
    <div className="camera-monitoring-dashboard">
      <div className="camera-monitoring-dashboard__toolbar">
        <CameraGridSelector
            layout={gridLayout}
            onLayoutChange={handleGridLayoutChange}
            fitCount={gridCameraCount}
            onFit={handleGridFit}
          />
        <CameraSelectorDropdown
          cameras={cameras}
          selectedCameraIds={selectedCameraIds}
          maxCameras={gridCapacity}
          layoutLabel={`${gridLayout.rows}×${gridLayout.cols}`}
          onSelectionChange={handleCameraSelectionChange}
        />
        <ShiftConfigDropdown />
        <ShiftIndicator />
        {disabledCamerasToggle}
        {viewingPaneControls}
      </div>

      <div className={gridClassName} style={gridStyle}>
        {gridTiles.map((cell) => {
          if (cell.type !== 'camera') {
            return (
              <div key={`empty-${cell.key}`} className="camera-monitoring-dashboard__empty-cell">
                <div className="camera-monitoring-dashboard__empty-cell-icon">+</div>
                <p className="camera-monitoring-dashboard__empty-cell-text">Add Camera</p>
                <p className="camera-monitoring-dashboard__empty-cell-subtext">
                  Click to select from available cameras
                </p>
              </div>
            );
          }

          // Auto-connect only cameras the backend reports as live.
          // Stagger by the camera's position among selected cameras (not
          // the grid index, so empty slots don't add gaps): mirrors VAS's
          // ~500ms per-camera spacing to avoid an N-camera WebRTC burst.
          const cameraIndex = selectedCameras.findIndex(c => c.id === cell.camera.id);
          const shouldAutoConnect = cell.camera.streaming.video_live === true;
          const autoConnectDelayMs = cameraIndex >= 0 ? cameraIndex * 500 : 0;

          return (
            <CameraGridCell
              key={cell.camera.id}
              camera={cell.camera}
              status={getCameraStatus(cell.camera)}
              detectionStatus={getDetectionStatusForCamera(cell.camera)}
              aiModels={getAIModelsForCamera(cell.camera)}
              violationCount={violationCounts?.[cell.camera.id]}
              onModelToggle={handleModelToggle}
              onRoiConfirm={handleRoiConfirm}
              modelConfigs={cameraConfigs(cell.camera)}
              onFullscreen={handleFullscreen}
              shouldAutoConnect={shouldAutoConnect}
              autoConnectDelayMs={autoConnectDelayMs}
              runningModelIds={runningModelIds(cell.camera)}
              recoveryFailed={parkedCameras.has(cell.camera.id)}
              onPickerOpen={handlePickerOpen}
              pickerError={pickerErrors[cell.camera.id]}
              pickerWarning={ppeOverlapWarning(availableModels, runningModelIds(cell.camera))}
              modelProblems={modelProblemsFor(serverModels[cell.camera.id], availableModels)}
            />
          );
        })}
      </div>
    </div>
  );
}