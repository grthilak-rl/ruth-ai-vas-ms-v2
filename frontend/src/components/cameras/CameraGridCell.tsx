import { useMemo } from 'react';
import { LiveVideoPlayer } from '../video/LiveVideoPlayer';
import { AIModelSelector, type AIModel } from './AIModelSelector';
import type { ModelProblem } from './pickerState';
import { deviceDisplayName } from '../../state';
import { CameraNamingEditor } from './CameraNamingEditor';
import { CameraRemoveButton } from './CameraRemoveButton';
import type { Device } from '../../state';
import { cameraCoverage, formatAbsentFor } from '../../state/api/coverage';
import { describeFeedProblem, feedProblem } from '../../state/api/cameraFeeds';
import { activeModelIds } from '../../state/api/devices.api';
import type { ModelConfig, ZoneConfig } from '../../types/geofencing';
import { isFallModel } from '../../services/fallDetection';
import { zonesForModels } from '../zoneGeometry';
import './CameraGridCell.css';

/**
 * CameraGridCell Component
 *
 * Individual camera cell in the grid with video, controls, and status.
 * Per F7 §4.2.3:
 * - Video area with detection overlays
 * - Status bar with camera name, detection status and status indicator
 * - AI controls with model selector, fullscreen button and violation count
 *
 * States per F7 §8:
 * - Loading: Connecting state
 * - Live: Video playing with LIVE indicator
 * - Offline: Camera offline message
 * - Error: Video error state with retry
 * - AI Degraded: Video plays, AI has issues
 */

type CameraStatus = 'live' | 'offline' | 'connecting' | 'error';
type DetectionStatus = 'active' | 'degraded' | 'unavailable' | 'plain';

interface CameraGridCellProps {
  camera: Device;
  status: CameraStatus;
  detectionStatus: DetectionStatus;
  aiModels: AIModel[];
  violationCount?: number;
  onModelToggle: (cameraId: string, modelId: string, enabled: boolean, config?: ModelConfig) => void;
  /** chane_tank_monitor: commit an operator-clicked ROI circle for this camera. */
  onRoiConfirm?: (cameraId: string, modelId: string, roiCircle: { cx: number; cy: number; r: number }) => void;
  modelConfigs?: Record<string, ModelConfig>;
  onFullscreen: (cameraId: string) => void;
  /** When true, the underlying player connects automatically on mount. */
  shouldAutoConnect?: boolean;
  /** Stagger delay so N cells don't open WebRTC peers simultaneously. */
  autoConnectDelayMs?: number;
  /** Models running on this camera, from the server. Defaults to the
   *  devices list's streaming summary when not given. */
  runningModelIds?: readonly string[];
  /** Called when this camera's model picker opens (refresh server state). */
  onPickerOpen?: (cameraId: string) => void;
  /** The last picker change's failure for this camera. */
  pickerError?: string | null;
  /** A standing warning about this camera's model combination. */
  pickerWarning?: string | null;
  /** Auto-resume has given up on this camera for now (BL-11 A). */
  recoveryFailed?: boolean;
  /** Models on this camera that are failing or not installed: red chips. */
  modelProblems?: readonly ModelProblem[];
}

export function CameraGridCell({
  camera,
  recoveryFailed = false,
  status,
  detectionStatus,
  aiModels,
  violationCount,
  onModelToggle,
  onRoiConfirm,
  modelConfigs = {},
  onFullscreen,
  shouldAutoConnect = false,
  autoConnectDelayMs = 0,
  runningModelIds,
  onPickerOpen,
  pickerError = null,
  pickerWarning = null,
  modelProblems = [],
}: CameraGridCellProps) {
  const statusIndicator = useMemo(() => {
    switch (status) {
      case 'live':
        return { icon: '●', label: 'LIVE', className: 'camera-grid-cell__status--live' };
      case 'offline':
        return { icon: '○', label: 'OFFLINE', className: 'camera-grid-cell__status--offline' };
      case 'connecting':
        return { icon: '◐', label: 'Connecting', className: 'camera-grid-cell__status--connecting' };
      case 'error':
        return { icon: '⚠', label: 'Error', className: 'camera-grid-cell__status--error' };
    }
  }, [status]);

  const detectionStatusInfo = useMemo(() => {
    switch (detectionStatus) {
      case 'active':
        return { icon: '●', label: 'Detection Active', className: 'camera-grid-cell__detection--active' };
      case 'degraded':
        return { icon: '◐', label: 'Detection Degraded', className: 'camera-grid-cell__detection--degraded' };
      case 'unavailable':
        return { icon: '✖', label: 'Detection Unavailable', className: 'camera-grid-cell__detection--unavailable' };
      case 'plain':
        return { icon: '○', label: 'Plain Video', className: 'camera-grid-cell__detection--plain' };
    }
  }, [detectionStatus]);

  // Monitoring coverage (BL-11). Derived here from the camera itself
  // rather than threaded down as a prop: every caller already passes the
  // full Device, and the signal must not depend on a parent remembering
  // to compute it.
  //
  // Distinct from `detectionStatus`, which describes the model's health
  // when inference IS running. This is the case where inference is not
  // running at all while video streams — the state that let camera 74004
  // go unwatched for 21 hours while this cell showed a cheerful "LIVE".
  const coverage = useMemo(() => cameraCoverage(camera), [camera]);
  const isUncovered = coverage.state === 'uncovered';

  // Feed health from VAS (frames + recording segments). Takes precedence
  // over the coverage badge: with no video there is nothing to monitor, and
  // "NOT MONITORED" would send the operator to the AI instead of the camera.
  const feed = useMemo(() => feedProblem(camera), [camera]);

  const isDetectionActive = detectionStatus === 'active' || detectionStatus === 'degraded';
  const showOverlays = detectionStatus === 'active';

  // Which models run on this camera comes from the server (streaming.models),
  // not from the picker's local toggles, which can disagree with the backend.
  // The devices query is invalidated on every model add/remove, so this
  // updates immediately rather than on the 120s devices poll.
  // Keyed on the ids' content, not the array: the parent builds a new array
  // every render, and a new reference here would redraw the overlay canvas.
  const runningKey = runningModelIds?.join('\n');
  const serverModels = useMemo(
    () => (runningKey !== undefined ? (runningKey ? runningKey.split('\n') : []) : activeModelIds(camera.streaming)),
    [runningKey, camera.streaming]
  );
  const isFallDetectionActive = serverModels.some(isFallModel);
  const isPPEDetectionActive = serverModels.includes('ppe_detection');
  const isTankOverflowActive = serverModels.includes('tank_overflow_monitoring');
  const isChaneTankActive = serverModels.includes('chane_tank_monitor');

  // Get tank overflow configuration (corners)
  const tankOverflowConfig = modelConfigs['tank_overflow_monitoring'];
  const tankCorners = tankOverflowConfig?.tank_corners;

  // Get chane tank monitor configuration (optional manual circular ROI)
  const chaneTankConfig = modelConfigs['chane_tank_monitor'];
  const chaneTankRoiCircle = chaneTankConfig?.roi_circle;

  // Zones of every running model that has them (built-in geo_fencing or a
  // store model with zone rules), not just one model id.
  // Keyed on the zones' content, like serverModels above: a new array every
  // render would redraw the overlay canvas.
  const zonesKey = JSON.stringify(zonesForModels(modelConfigs, serverModels));
  const geofenceZones = useMemo(() => JSON.parse(zonesKey) as ZoneConfig[], [zonesKey]);
  const isGeofencingActive = geofenceZones.length > 0;

  const handleModelToggle = (modelId: string, enabled: boolean, config?: ModelConfig) => {
    onModelToggle(camera.id, modelId, enabled, config);
  };

  const handleFullscreen = () => {
    onFullscreen(camera.id);
  };

  // Operator-facing label. VAS derives this from manway + in/out; falls
  // back to the stable identifier for cameras not yet named.
  const label = deviceDisplayName(camera);

  return (
    <div className="camera-grid-cell">
      {/* Video Area */}
      <div className="camera-grid-cell__video">
        <LiveVideoPlayer
          deviceId={camera.id}
          deviceName={label}
          isAvailable={status === 'live' || status === 'connecting'}
          isDetectionActive={isDetectionActive}
          showOverlays={showOverlays}
          isFallDetectionEnabled={isFallDetectionActive}
          isPPEDetectionEnabled={isPPEDetectionActive}
          isTankOverflowEnabled={isTankOverflowActive}
          isChaneTankEnabled={isChaneTankActive}
          isGeofencingEnabled={isGeofencingActive}
          enabledModels={serverModels}
          tankCorners={tankCorners}
          chaneTankRoiCircle={chaneTankRoiCircle}
          onChaneRoiConfirm={
            onRoiConfirm
              ? (roi) => onRoiConfirm(camera.id, 'chane_tank_monitor', roi)
              : undefined
          }
          geofenceZones={geofenceZones}
          shouldAutoConnect={shouldAutoConnect}
          autoConnectDelayMs={autoConnectDelayMs}
        />
      </div>

      {/* Status Bar */}
      <div className="camera-grid-cell__status-bar">
        <CameraNamingEditor
          deviceId={camera.id}
          identifier={camera.name}
          manway={camera.manway}
          inOut={camera.in_out}
          displayName={label}
        />
        <CameraRemoveButton camera={camera} />
        {feed ? (
          <span
            className="camera-grid-cell__detection camera-grid-cell__detection--unmonitored"
            title={describeFeedProblem(camera)}
            data-testid="feed-badge"
          >
            ⚠ {feed === 'no_video' ? 'NO VIDEO' : 'NOT RECORDING'}
          </span>
        ) : recoveryFailed ? (
          // Ranked above NOT MONITORED because it is the *reason* this
          // camera is unmonitored, and unlike that badge it says nothing
          // will fix itself.
          <span
            className="camera-grid-cell__detection camera-grid-cell__detection--recovery-failed"
            title="Inference stopped and could not be restarted automatically. The video is live and the services are up, so this needs looking at."
          >
            ⚠ RECOVERY FAILED
          </span>
        ) : isUncovered ? (
          <span
            className="camera-grid-cell__detection camera-grid-cell__detection--unmonitored"
            title={`Video is streaming but nothing is analysing it — no detection for ${formatAbsentFor(coverage.absentForMs)}.`}
          >
            ⚠ NOT MONITORED
          </span>
        ) : (
          <span className={`camera-grid-cell__detection ${detectionStatusInfo.className}`}>
            {detectionStatusInfo.icon} {detectionStatusInfo.label}
          </span>
        )}
        <span className={`camera-grid-cell__status ${statusIndicator.className}`}>
          {statusIndicator.icon} {statusIndicator.label}
        </span>
      </div>

      {/* Models that are not working. A model failing on every frame used to
          leave the tile reading "Detection Active" (geo_fencing, 22 minutes). */}
      {modelProblems.length > 0 && (
        <div className="camera-grid-cell__model-problems" data-testid="model-problems">
          {modelProblems.map((p) => (
            <span
              key={p.modelId}
              className="camera-grid-cell__model-problem"
              title={p.message}
              role="status"
            >
              ✖ {p.name}: {p.status === 'unavailable' ? 'not installed' : 'not running'}
            </span>
          ))}
        </div>
      )}

      {/* AI Controls */}
      <div className="camera-grid-cell__controls">
        <div className="camera-grid-cell__ai-controls">
          <AIModelSelector
            cameraId={camera.id}
            cameraName={label}
            videoUrl={`/api/v1/devices/${camera.id}/snapshot`}
            models={aiModels}
            onModelToggle={handleModelToggle}
            modelConfigs={modelConfigs}
            onOpen={onPickerOpen ? () => onPickerOpen(camera.id) : undefined}
            error={pickerError}
            warning={pickerWarning}
          />
          <button
            type="button"
            className="camera-grid-cell__fullscreen-button"
            onClick={handleFullscreen}
            aria-label={`Open ${label} in fullscreen`}
            disabled={status === 'offline' || status === 'error'}
          >
            ⛶ Fullscreen
          </button>
          <span className="camera-grid-cell__violation-count">
            {violationCount !== undefined && violationCount >= 0
              ? `${violationCount} violation detection${violationCount !== 1 ? 's' : ''}`
              : '--'}
          </span>
        </div>
        {detectionStatus === 'degraded' && (
          <div className="camera-grid-cell__warning">
            ⚠ AI may be slower or less accurate
          </div>
        )}
      </div>
    </div>
  );
}