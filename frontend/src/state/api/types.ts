/**
 * API Response Types
 *
 * F6-aligned types with explicit null handling.
 * NO any types. NO runtime casting without validation.
 *
 * Per F6 §9.1: Nullable fields MUST be typed as nullable.
 * Per F6 §9.2: Optional fields MUST be optional.
 * Per F6 §7: NO assumptions about data presence.
 */

// ============================================================================
// Common Types
// ============================================================================

/** ISO 8601 timestamp string */
export type ISOTimestamp = string;

/** UUID string */
export type UUID = string;

// ============================================================================
// Health Domain (F6 §4)
// ============================================================================

/**
 * System health status (F6 §4.1)
 *
 * | Status    | Meaning                                     |
 * |-----------|---------------------------------------------|
 * | healthy   | All components operational                  |
 * | degraded  | Some components unhealthy but core working  |
 * | unhealthy | Critical components down                    |
 */
export type HealthStatus = 'healthy' | 'degraded' | 'unhealthy';

/**
 * Component health status.
 *
 * - healthy / degraded / unhealthy: as reported by backend health checks.
 * - disabled: component is intentionally not part of this deployment and
 *   does not contribute to the overall status. Frontend renders this as
 *   a muted informational state, not an error.
 */
export type ComponentHealthStatus = 'healthy' | 'degraded' | 'unhealthy' | 'disabled';

/**
 * Database health details
 */
export interface DatabaseHealthDetails {
  /** Configured connection pool size */
  pool_size?: number;
  /** Connections currently in use */
  pool_checkedout?: number;
  /** Overflow connections in use */
  pool_overflow?: number;
  /** Connections available in pool */
  pool_checkedin?: number;
}

/**
 * Redis health details
 */
export interface RedisHealthDetails {
  /** Human-readable memory usage (e.g., "1.2MB") */
  used_memory_human?: string;
  /** Number of connected clients */
  connected_clients?: number;
  /** Server uptime in seconds */
  uptime_in_seconds?: number;
  /** Redis server version */
  redis_version?: string;
}

/**
 * AI Runtime health details
 */
export interface AIRuntimeHealthDetails {
  /** Runtime instance identifier */
  runtime_id?: string;
  /** List of loaded model IDs */
  models_loaded?: string[];
  /** Whether GPU acceleration is available */
  gpu_available?: boolean;
  /** Hardware type (cpu, gpu, jetson) */
  hardware_type?: string;
  /** Whether the backend's live /health probe reached the runtime */
  reachable?: boolean;
  /** Runtime is configured to use a GPU */
  gpu_expected?: boolean;
  /** Why the GPU is unavailable (runtime-reported) */
  gpu_reason?: string;
  /** Runtime-reported reasons for a non-healthy status */
  reasons?: string[];
  /** Models running on CPU although a GPU is expected */
  models_on_cpu?: string[];
}

/**
 * VAS (Video Analytics Service) health details
 */
export interface VASHealthDetails {
  /** VAS service version */
  version?: string;
  /** VAS service name */
  service?: string;
}

/**
 * NLP Chat Service health details
 */
export interface NLPChatHealthDetails {
  /** NLP Chat Service version */
  version?: string;
  /** NLP Chat Service name */
  service?: string;
  /** Whether the chat service is enabled */
  enabled?: boolean;
  /** Ollama LLM status */
  ollama_status?: string;
  /** Available LLM models */
  models_available?: string[];
}

/**
 * Extended component health with latency and details
 */
export interface ComponentHealth {
  /** Component health status */
  status: ComponentHealthStatus;
  /** Health check latency in milliseconds */
  latency_ms?: number | null;
  /** Error message if unhealthy or degraded */
  error?: string | null;
  /** Component-specific details */
  details?: DatabaseHealthDetails | RedisHealthDetails | AIRuntimeHealthDetails | VASHealthDetails | NLPChatHealthDetails | null;
}

/**
 * Health components breakdown (F6 §4.1)
 *
 * Note: All fields are OPTIONAL - backend may not report all components.
 */
/**
 * `components.model_store_runtime.details`.
 *
 * `reachable` is what separates the two degraded cases: the backend reports
 * `degraded` for both "unreachable" and "reachable but some models not
 * ready" so an unreachable store cannot flip overall health to unhealthy.
 * The card uses this flag to show unreachable in red.
 */
export interface ModelStoreRuntimeHealthDetails {
  configured?: boolean;
  reachable?: boolean;
  runtime_id?: string;
  url?: string;
  models_ready?: number;
  models_total?: number;
  models_loaded?: string[];
  models_not_ready?: string[];
  /** ISO timestamp. Process-local — resets when the backend restarts. */
  last_success_at?: string;
}

/** One failing or unavailable model in `components.camera_models.details`. */
export interface CameraModelProblem {
  device_id: string;
  camera: string;
  model_id: string;
  status: 'failing' | 'unavailable';
  /** False: a saved model a resume left out because it is not installed. */
  in_session: boolean;
  reason: string | null;
  message: string | null;
  replacement?: string;
  failing_since?: string;
  errors?: number;
}

/** `components.camera_models.details`. */
export interface CameraModelsHealthDetails {
  cameras?: number;
  models?: number;
  failing?: number;
  unavailable?: number;
  problems?: CameraModelProblem[];
}

export interface HealthComponents {
  database?: ComponentHealth;
  redis?: ComponentHealth;
  ai_runtime?: ComponentHealth;
  vas?: ComponentHealth;
  nlp_chat?: ComponentHealth;
  /** Absent on backends without the model store runtime check. */
  model_store_runtime?: ComponentHealth;
  /** Every model on every camera working? Absent on older backends. */
  camera_models?: ComponentHealth;
}

/**
 * System health response (F6 §4.1)
 *
 * Source: GET /api/v1/health
 */
export interface HealthResponse {
  /** Overall system status */
  status: HealthStatus;

  /** Service name (Admin display only) */
  service: string;

  /** Service version (Admin display only) */
  version: string;

  /** When health was checked */
  timestamp?: ISOTimestamp;

  /** Per-component health - MAY be absent */
  components?: HealthComponents;

  /** Service uptime in seconds */
  uptime_seconds?: number | null;

  /** Error message if unhealthy - MAY be null */
  error?: string | null;
}

// ============================================================================
// Violations Domain (F6 §3)
// ============================================================================

/**
 * Rule severity, most to least severe (from the model's manifest)
 */
export type Severity = 'critical' | 'high' | 'medium' | 'low';

/** Confidence bucket, computed by the backend from the model's confidence. */
export type ConfidenceLevel = 'high' | 'medium' | 'low';

/**
 * Why a violation was dismissed. The first four are false alarms and copy
 * the inferred frame to the labelling set; "duplicate" is not.
 */
export type DismissReason =
  | 'object'
  | 'wrong_person'
  | 'ppe_worn'
  | 'other_false_alarm'
  | 'duplicate'
  | 'exempt';

/**
 * Violation type (extensible)
 */
export type ViolationType = 'fall_detected' | string;

/**
 * Violation status (F6 §3.3)
 *
 * | Status     | Meaning                    |
 * |------------|----------------------------|
 * | open       | New, unseen                |
 * | reviewed   | Operator has seen          |
 * | dismissed  | Marked as false positive   |
 * | resolved   | Incident handled (terminal)|
 */
export type ViolationStatus = 'open' | 'reviewed' | 'dismissed' | 'resolved';

/**
 * Evidence status (F6 §3.4)
 *
 * | Status     | Frontend Behavior                           |
 * |------------|---------------------------------------------|
 * | pending    | Show "Preparing..." placeholder             |
 * | processing | Show "Preparing..." with progress hint      |
 * | ready      | Enable playback; show media                 |
 * | failed     | Show "Unavailable" message; hide play button|
 */
export type EvidenceStatus = 'pending' | 'processing' | 'ready' | 'failed';

/**
 * Evidence sub-object (F6 §3.1)
 *
 * ALL URL fields MAY be null.
 * HARD RULE: Frontend MUST NOT attempt to fetch evidence when status is not 'ready'.
 */
export interface ViolationEvidence {
  /** VAS snapshot reference - MAY be null */
  snapshot_id: string | null;

  /**
   * The exact frame the model inferred, saved by Ruth when the violation
   * fired. Prefer this wherever bounding boxes are drawn: the snapshot is a
   * later VAS capture, so the boxes do not line up with it.
   * null when no frame was saved (legacy violations, or saving failed).
   */
  frame_url?: string | null;
  frame_status?: EvidenceStatus | null;
  /** The inferred frame cropped around the detection, for cards (320x240). */
  frame_thumb_url?: string | null;
  /** Proxied URL - only valid if snapshot_status = "ready" */
  snapshot_url: string | null;

  /** Snapshot processing status */
  snapshot_status: EvidenceStatus;

  /** VAS bookmark reference - MAY be null */
  bookmark_id: string | null;

  /** Proxied URL - only valid if bookmark_status = "ready" */
  bookmark_url: string | null;

  /** Bookmark processing status */
  /** null means no clip was ever requested - distinct from "pending". */
  bookmark_status: EvidenceStatus | null;

  /** Duration of video clip - MAY be absent */
  bookmark_duration_seconds?: number;
}

/**
 * Detection bounding box persisted with a violation.
 *
 * Source: GET /api/v1/violations/{id} → bounding_boxes[]
 *
 * Coordinates are PIXELS in the space of the frame inference ran on, which is
 * not necessarily the resolution of the stored snapshot. When frame_width /
 * frame_height are present they define that space and the overlay scales
 * accordingly; when absent the overlay falls back to assuming the snapshot's
 * own natural dimensions.
 *
 * The snapshot image itself is never annotated server-side — it stays the
 * clean raw frame for the training-data pipeline. Boxes are composited at
 * display time only.
 */
export interface DetectionBoundingBox {
  /** X coordinate of the top-left corner, in inference-frame pixels */
  x: number;

  /** Y coordinate of the top-left corner, in inference-frame pixels */
  y: number;

  /** Box width in inference-frame pixels */
  width: number;

  /** Box height in inference-frame pixels */
  height: number;

  /** Human-readable detection label (e.g. "No Hard Hat") */
  label?: string | null;

  /** Per-box confidence 0.0-1.0 */
  confidence?: number | null;

  /** Width of the frame the coordinates are relative to */
  frame_width?: number | null;

  /** Height of the frame the coordinates are relative to */
  frame_height?: number | null;

  /** PPE item keys missing for this person (PPE violations only) */
  missing_ppe?: string[] | null;

  /** Index of the person within the frame (PPE violations only) */
  person_index?: number | null;

  /**
   * Legacy corner-coordinate form [x1, y1, x2, y2] written by older
   * inference-loop records. Read-only fallback.
   */
  bbox?: number[] | null;
}

/**
 * Violation entity (F6 §3.1)
 *
 * Source: GET /api/v1/violations, GET /api/v1/violations/{id}
 */
export interface Violation {
  /** Unique identifier - treat as opaque UUID */
  id: UUID;

  /** Detection type: the family (fall_detected, ppe_violation, ...) */
  type: ViolationType;

  /**
   * The specific type the model reported (e.g. missing_gloves), or null when
   * it reported nothing more specific than `type`. Absent from older backends.
   */
  type_detail?: string | null;

  /** Human label for the family ("PPE Violation"), from the backend. */
  type_label?: string;

  /** Human label for the specific type ("Missing gloves"), or null. */
  detail_label?: string | null;

  /** Firing rule's severity from its manifest (not confidence). */
  severity?: Severity;

  /** Camera display name, e.g. "REFORMER1_OUT_75081" (null when unknown) */
  camera_display_name?: string | null;
  /** Camera's area / manway, e.g. "REFORMER1" */
  camera_area?: string | null;
  /** Which side of the area the camera watches */
  camera_in_out?: string | null;

  /** Why it was dismissed; null when not dismissed or dismissed before reasons */
  dismiss_reason?: DismissReason | null;

  /** Operator's note on resolution or dismissal */
  resolution_notes?: string | null;

  /** Reference to device - camera MAY be deleted */
  camera_id: UUID;

  /** Human-readable camera name - denormalized for display */
  camera_name: string;

  /** Current violation status */
  status: ViolationStatus;

  /**
   * Confidence score 0.0-1.0, as the model reported it.
   *
   * HARD RULE: Frontend MUST NOT display as raw number. Show
   * `confidence_level` instead.
   */
  confidence: number;

  /**
   * The backend's bucket for `confidence`. The cut-offs live only in the
   * backend (app/models/confidence_levels.py); the frontend never derives
   * a bucket itself. Absent from older backends.
   */
  confidence_level?: ConfidenceLevel;

  /** When detection occurred */
  timestamp: ISOTimestamp;

  /**
   * Evidence availability - MAY be absent in list responses.
   * When absent, frontend should provide default pending evidence.
   */
  evidence?: ViolationEvidence;

  /**
   * Detection geometry for the review overlay - MAY be absent in list
   * responses, and MAY be absent on detail for violations ingested before
   * box metadata was persisted.
   */
  bounding_boxes?: DetectionBoundingBox[] | null;

  /** Email of reviewer - null if not reviewed */
  reviewed_by: string | null;

  /** When reviewed - null if not reviewed */
  reviewed_at: ISOTimestamp | null;

  /** Record creation time */
  created_at: ISOTimestamp;

  /** Last modification time */
  updated_at: ISOTimestamp;
}

/**
 * Violations list response
 *
 * Source: GET /api/v1/violations
 *
 * HARD RULE (F6 §7.1): Frontend MUST NOT assume violations are returned in
 * timestamp order. Always use sort_by parameter.
 */
export interface ViolationsListResponse {
  items: Violation[];

  /** Total count - MAY change during pagination */
  total: number;

  /** Current page - MAY be absent */
  page?: number;

  /** Items per page - MAY be absent */
  limit?: number;
}

// ============================================================================
// Devices Domain (F6 §4.4)
// ============================================================================

/**
 * Stream state
 *
 * Note: Backend may return UPPERCASE or lowercase.
 * Handle both: 'live' | 'stopped' | 'LIVE' | 'STOPPED'
 */
export type StreamState = 'live' | 'stopped' | 'LIVE' | 'STOPPED' | string;

/**
 * Device streaming status (F6 §4.4)
 *
 * Two status dimensions:
 * - video_live: Whether VAS video stream is live (for "Online/Offline" display)
 * - active: Whether AI inference session is active (for "Detection" status)
 */
export interface DeviceStreaming {
  /** Whether VAS video stream is live (use for Online/Offline display) */
  video_live: boolean;

  /** Whether AI inference session is active */
  active: boolean;

  /** VAS stream ID - null if not streaming */
  stream_id: string | null;

  /** AI session state - MAY be null */
  state: StreamState | null;

  /** Whether AI inference is enabled */
  ai_enabled: boolean;

  /** Which model is processing - MAY be null */
  model_id: string | null;

  /** Model configuration - MAY be null */
  model_config: Record<string, unknown> | null;

  /**
   * When inference last stopped, for a camera with no active session
   * (BL-11). Null while inference is active, and ALSO null when it has
   * never run — which is uncovered too, and for longer. Read it together
   * with `active`, never alone; see state/api/coverage.ts.
   *
   * Optional: absent on backends older than the coverage signal.
   */
  inference_absent_since?: ISOTimestamp | null;

  /**
   * Camera feed health measured by VAS from evidence (last decoded frame,
   * newest recording segment). video_live is derived from video_state when
   * present. Optional/null: absent on older backends, and null until VAS's
   * first health pass. See state/api/cameraFeeds.ts.
   */
  video_state?: 'live' | 'stalled' | 'offline' | 'idle' | 'disabled' | null;
  last_frame_at?: ISOTimestamp | null;
  recording_state?: 'recording' | 'stopped' | 'idle' | 'disabled' | null;
  /** Newest recording segment — "stopped since" when recording_state is stopped. */
  last_segment_at?: ISOTimestamp | null;
  /** Segments recorded since UTC midnight. */
  segments_today?: number | null;

  /**
   * Every model running on this camera (model_id is the first). Optional:
   * absent on backends older than multi-model sessions; use
   * activeModelIds(streaming), which falls back to [model_id].
   */
  models?: string[];
}

/**
 * Device/Camera entity (F6 §4.4)
 *
 * Source: GET /api/v1/devices, GET /api/v1/devices/{id}
 */
export interface Device {
  /** VAS device ID - treat as opaque UUID */
  id: UUID;

  /** Stable device identifier, e.g. "CUG3PTZ10072" */
  name: string;

  /**
   * Operator-facing name from VAS, derived there as
   * `<manway>_<IN|OUT>_<identifier>` (e.g. TANK5_IN_CUG3PTZ10072).
   *
   * MAY be null for devices not yet re-synced since structured naming
   * shipped, and equals `name` for cameras with no manway/in-out set.
   * ALWAYS render via `deviceDisplayName()` rather than reading it directly.
   *
   * VAS is the source of truth; editing these from Ruth is a later phase.
   */
  display_name?: string | null;

  /** Grouping key from VAS, e.g. "TANK5" - null until assigned */
  manway?: string | null;

  /** Which side of the manway this camera watches */
  in_out?: 'IN' | 'OUT' | null;

  /** Whether camera is registered as active */
  is_active: boolean;

  /**
   * Durable operator policy from VAS: may this camera run at all?
   *
   * Distinct from `is_active`, which VAS resets on every boot and so cannot
   * express intent. False means an operator retired the camera. Lists hide
   * these by default — only a request with `include_disabled` returns them,
   * so in most views every device here has `enabled: true`.
   *
   * Optional: a backend predating this field omits it, and absent should
   * read as enabled rather than hiding every camera.
   */
  enabled?: boolean;

  /**
   * Set when the camera was retired in VAS: out of service for good, its
   * footage and history kept. Lists leave these out unless includeRetired.
   */
  retired_at?: string | null;

  /** Streaming and inference status */
  streaming: DeviceStreaming;
}

/**
 * Resolve what to show an operator for a camera.
 *
 * Falls back to the stable identifier so an unnamed camera reads exactly as
 * it did before structured naming - no placeholders, no empty labels.
 */
export function deviceDisplayName(device: Pick<Device, 'name' | 'display_name'>): string {
  return device.display_name?.trim() || device.name;
}

/**
 * Devices list response
 *
 * Source: GET /api/v1/devices
 */
export interface DevicesListResponse {
  items: Device[];
  total: number;
}

// ============================================================================
// Models Domain (F6 §4.3)
// ============================================================================

/**
 * Model operational status
 */
export type ModelStatus = 'active' | 'idle' | 'starting' | 'stopping' | 'error';

/**
 * Model health status
 */
export type ModelHealth = 'healthy' | 'degraded' | 'unhealthy';

/**
 * Model status info (F6 §4.3)
 *
 * Source: GET /api/v1/models/status
 *
 * HARD RULE: Operators MUST NOT see model_id as raw string.
 * Display as "Detection" or "AI Detection".
 */
export interface ModelStatusInfo {
  /** Machine identifier (e.g., 'fall_detection') - Admin only */
  model_id: string;

  /** Semver version - Admin display only */
  version: string;

  /** Operational status */
  status: ModelStatus;

  /** Health status */
  health: ModelHealth;

  /** Count of cameras using this model */
  cameras_active: number;

  /** Last inference timestamp - MAY be null if never run */
  last_inference_at: ISOTimestamp | null;

  /** When model started - MAY be null if not started */
  started_at: ISOTimestamp | null;

  // Uploaded (model store) models only; absent on built-in entries.

  /** 'store' for an uploaded model */
  source?: 'store';

  /** Name to show for an uploaded model */
  display_name?: string;

  /** Rules that only fire inside a zone of their type */
  zone_required_rules?: string[];

  /** Every rule needs a zone: the model can raise nothing without one */
  all_rules_need_zone?: boolean;

  /** Zone types its rules need (requires_zone): what the zone editor offers */
  zone_types?: string[];

  /** Reports missing PPE, like the built-in ppe_detection */
  reports_ppe?: boolean;

  /** Violation types its rules raise, e.g. ['missing_hardhat'] */
  violation_types?: string[];

  /** Display label per violation type ('missing_hardhat' -> 'Missing hard hat') */
  violation_type_labels?: Record<string, string>;

  /** Violation types an admin recommends this model for */
  recommended_for?: string[];

  /** Newest note an admin has not marked internal */
  latest_note?: ModelLatestNote;
}

/** A model's newest non-internal note, as the camera picker shows it. */
export interface ModelLatestNote {
  body: string;
  /** YYYY-MM-DD */
  observed_on: string;
  project_name?: string | null;
}

/**
 * Store runtime reachability, reported alongside the model list.
 *
 * Present only when a store runtime is configured (MODEL_STORE_RUNTIME_URL).
 * Absent is "no store runtime in this deployment", which is different from
 * `reachable: false`, which is "configured but we could not reach it" —
 * the Settings model list distinguishes the two.
 */
export interface StoreRuntimeStatus {
  reachable: boolean;
  error?: string | null;
  checked_at?: ISOTimestamp | null;
  last_success_at?: ISOTimestamp | null;
  models_total?: number | null;
  models_ready?: number | null;
}

/**
 * Achieved vs requested inference rate across live sessions.
 *
 * A session stores inference_fps (10 on HPCL) but the scheduler never aims
 * for it — InferenceBudget paces sessions between TARGET_FPS (2.0) and
 * MIN_FPS (0.2), degrading as cameras are added. Only the requested figure
 * used to be visible anywhere, which made a heavily-paced deployment look
 * like it was running at 10 fps.
 *
 * `effective_per_second` is a session-lifetime average, not instantaneous.
 */
export interface InferenceRateSummary {
  cameras: number;
  model_slots: number;
  requested_per_second: number;
  effective_per_second: number;
  /** null when nothing is live. */
  percent_of_requested: number | null;
}

/**
 * Models status response
 *
 * Source: GET /api/v1/models/status
 *
 * `models` is already the union of built-in runtime models and uploaded
 * (store) models — the latter carry `source: 'store'`. The backend has
 * merged these since the store-runtime probe landed; the frontend simply
 * did not read the distinguishing fields until the Settings consolidation.
 */
export interface ModelsStatusResponse {
  models: ModelStatusInfo[];

  /** Omitted when no store runtime is configured. */
  store_runtime?: StoreRuntimeStatus;

  /** Achieved vs requested inference rate. Zeros when nothing is live. */
  inference_rate?: InferenceRateSummary;
}

// ============================================================================
// Analytics Domain (F6 §6)
// ============================================================================

/**
 * Analytics totals (F6 §6.1)
 *
 * HARD RULE (F6 §6.2): Frontend MUST NOT perform arithmetic on counts
 * from different API calls.
 */
export interface AnalyticsTotals {
  violations_total: number;
  violations_open: number;
  violations_reviewed: number;
  violations_dismissed: number;
  violations_resolved: number;
  cameras_active: number;
}

/**
 * Analytics summary response (F6 §6.1)
 *
 * Source: GET /api/v1/analytics/summary
 */
export interface AnalyticsSummaryResponse {
  totals: AnalyticsTotals;

  /**
   * When summary was computed
   *
   * IMPORTANT (F6 §6.3): Check staleness:
   * - < 60s: Display normally
   * - 60-300s: Display with "Last updated: X ago"
   * - > 300s: Display with "Data may be outdated" warning
   */
  generated_at: ISOTimestamp;
}

// ============================================================================
// Query Parameters
// ============================================================================

/**
 * Violations list query parameters
 *
 * Note (F6 §7.1): Always specify sort_by - never assume default order.
 */
export interface ViolationsQueryParams {
  /** Filter by status (one, or several) */
  status?: ViolationStatus | ViolationStatus[];

  /** Filter by severity (several allowed) */
  severity?: Severity[];

  /** Filter by confidence bucket (several allowed) */
  confidence?: ConfidenceLevel[];

  /** Filter by camera area (manway) */
  area?: string;

  /** Pagination offset, for endpoints that page by offset */
  offset?: number;

  /** Filter by camera ID */
  camera_id?: UUID;

  /** Filter violations after this timestamp (ISO 8601) */
  since?: ISOTimestamp;

  /** Filter violations before this timestamp (ISO 8601) */
  until?: ISOTimestamp;

  /** Filter by family (e.g. ppe_violation) */
  type?: ViolationType;

  /**
   * Filter by specific type (e.g. missing_gloves); 'none' selects violations
   * with no specific type.
   */
  type_detail?: string;

  /** Sort field - REQUIRED to avoid ordering assumptions */
  sort_by?: 'timestamp' | 'created_at' | 'updated_at';

  /** Sort direction */
  sort_order?: 'asc' | 'desc';

  /** Page number (1-indexed) */
  page?: number;

  /** Items per page */
  limit?: number;
}

// ============================================================================
// Chat Domain (NLP Chat Service)
// ============================================================================

/**
 * Chat request to NLP Chat Service
 *
 * Source: POST /api/v1/chat
 */
export interface ChatRequest {
  /** Natural language question about the data */
  question: string;

  /** Whether to include raw SQL results in response */
  include_raw_data?: boolean;
}

/**
 * Chat response from NLP Chat Service
 *
 * Source: POST /api/v1/chat
 */
export interface ChatResponse {
  /** Natural language answer to the question */
  answer: string;

  /** Original question that was asked */
  question: string;

  /** Generated SQL query (for debugging/transparency) */
  generated_sql?: string | null;

  /** Raw data from SQL query - only present if include_raw_data=true */
  raw_data?: Record<string, unknown>[] | null;

  /** Number of rows returned by the query */
  row_count: number;

  /** Time taken to execute the query in milliseconds */
  execution_time_ms: number;

  /** When the response was generated */
  timestamp: ISOTimestamp;
}

/**
 * Chat service status response
 *
 * Source: GET /api/v1/chat/status
 */
export interface ChatStatusResponse {
  /** Whether the NLP Chat Service is enabled */
  enabled: boolean;

  /** Status message */
  message?: string;
}

/**
 * Chat error response
 *
 * Returned when chat request fails
 */
export interface ChatErrorDetail {
  /** Error code */
  error: 'connection_error' | 'timeout' | 'validation_error' | 'service_disabled' | 'llm_error';

  /** Human-readable error message */
  message: string;

  /** Original question */
  question: string;

  /** Generated SQL if available (for debugging) */
  generated_sql?: string | null;
}

/**
 * Chat message for UI display
 *
 * Used internally by frontend to track conversation history
 */
export interface ChatMessage {
  /** Unique message ID */
  id: string;

  /** Message role - user or assistant */
  role: 'user' | 'assistant';

  /** Message content */
  content: string;

  /** When message was created */
  timestamp: ISOTimestamp;

  /** Whether message is currently loading (for assistant messages) */
  isLoading?: boolean;

  /** Error information if request failed */
  error?: ChatErrorDetail | null;

  /** Generated SQL for transparency (assistant messages only) */
  generatedSql?: string | null;

  /** Execution time in ms (assistant messages only) */
  executionTimeMs?: number | null;
}

/**
 * One specific type within a family, for the type filter.
 *
 * Source: GET /api/v1/violations/types
 */
export interface ViolationTypeDetailOption {
  /** Specific type, or null for the family's violations with none */
  type_detail: string | null;
  label: string;
  count: number;
}

/** A violation family and the specific types seen under it. */
export interface ViolationTypeOption {
  type: ViolationType;
  label: string;
  count: number;
  /** Empty when the family has no specific types */
  details: ViolationTypeDetailOption[];
}

export interface ViolationTypesResponse {
  items: ViolationTypeOption[];
}

/**
 * Repeated violations of one type on one camera, shown as one card.
 *
 * Source: GET /api/v1/violations/incidents
 */
export interface Incident {
  incident_id: string;
  camera_id: UUID;
  camera_name: string;
  camera_display_name?: string | null;
  camera_area?: string | null;
  camera_in_out?: string | null;
  type: ViolationType;
  type_detail: string | null;
  type_label: string;
  detail_label: string | null;
  /** Worst member severity */
  severity: Severity;
  /** Violations in the incident (after filters) */
  count: number;
  open_count: number;
  first_at: ISOTimestamp;
  last_at: ISOTimestamp;
  has_clip: boolean;
  /** Members, newest first */
  violation_ids: UUID[];
  /** Members still open, newest first: what group actions apply to */
  open_violation_ids: UUID[];
  /** The latest member */
  representative: Violation;
}

export type SeverityCounts = Record<Severity, number>;

/** The summary strip: totals for the current filters, across all pages. */
export interface IncidentSummary {
  open_violations: number;
  violations_by_severity: SeverityCounts;
  incidents_by_severity: SeverityCounts;
  cameras: number;
  top_area: string | null;
  top_area_violations: number;
}

export interface IncidentListResponse {
  items: Incident[];
  total: number;
  violations_total: number;
  /** Of those, still open: what "select all matching" acts on. Absent from older backends. */
  open_violations_total?: number;
  gap_minutes: number;
  max_span_minutes: number;
  /** Absent from older backends */
  summary?: IncidentSummary;
  /**
   * Violations per status under every filter except status: how many the
   * status filter hides. Absent from older backends.
   */
  status_counts?: Partial<Record<ViolationStatus, number>>;
}

/** POST /api/v1/violations/bulk */
/**
 * "Select all matching": the page's filters, applied server-side to open
 * violations only. `until` is required and frozen when the dialog opens.
 */
export interface ViolationBulkFilter {
  camera_id?: UUID | null;
  since?: ISOTimestamp | null;
  until: ISOTimestamp;
  violation_type?: string | null;
  type_detail?: string | null;
  severities?: Severity[] | null;
  confidences?: ConfidenceLevel[] | null;
  area?: string | null;
}

/**
 * Either `ids`, or `filter` with the `expected_count` the operator
 * confirmed (409 if it no longer matches, 422 over BULK_LIMIT).
 */
export type ViolationBulkRequest = (
  | { ids: UUID[]; filter?: never; expected_count?: never }
  | { filter: ViolationBulkFilter; expected_count: number; ids?: never }
) & {
  action: 'review' | 'dismiss';
  dismiss_reason?: DismissReason;
  note?: string;
};

export interface ViolationBulkResponse {
  updated: UUID[];
  skipped: Array<{ id: UUID; reason: string; status?: string | null }>;
  labelling: { exported: number; no_frame: number; failed: number; capped: number } | null;
}
