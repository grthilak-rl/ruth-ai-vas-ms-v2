/**
 * Query Keys
 *
 * Standardized query keys for cache management.
 * All query keys are typed for type safety.
 */

import type { Severity, ViolationStatus } from './api/types';

/**
 * Violation query filters (F6-aligned with ViolationsQueryParams)
 */
export interface ViolationFilters {
  /** Filter by status (one, or several) */
  status?: ViolationStatus | ViolationStatus[];

  /** Filter by severity */
  severity?: Severity[];

  /** Filter by camera area (manway) */
  area?: string;

  /** Pagination offset */
  offset?: number;

  /** Filter by camera ID */
  camera_id?: string;

  /** Filter violations after this timestamp (ISO 8601) */
  since?: string;

  /** Filter violations before this timestamp (ISO 8601) */
  until?: string;

  /** Filter by family (e.g. ppe_violation) */
  type?: string;

  /** Filter by specific type; 'none' = violations with no specific type */
  type_detail?: string;

  /** Sort field - REQUIRED to avoid ordering assumptions (F6 §7.1) */
  sort_by?: 'timestamp' | 'created_at' | 'updated_at';

  /** Sort direction */
  sort_order?: 'asc' | 'desc';

  /** Page number (1-indexed) */
  page?: number;

  /** Items per page */
  limit?: number;
}

export const queryKeys = {
  // Health domain
  health: ['health'] as const,

  // Violations domain
  violations: {
    all: ['violations'] as const,
    list: (filters?: ViolationFilters) =>
      filters
        ? (['violations', 'list', filters] as const)
        : (['violations', 'list'] as const),
    detail: (id: string) => ['violations', 'detail', id] as const,
    types: ['violations', 'types'] as const,
    incidents: (filters?: ViolationFilters) =>
      filters
        ? (['violations', 'incidents', filters] as const)
        : (['violations', 'incidents'] as const),
  },

  // Devices domain
  devices: {
    all: ['devices'] as const,
    /**
     * The devices list. Keyed by includeDisabled because the two variants
     * are different lists — sharing a key would let the Cameras page's
     * toggle swap the list under every other view on the page.
     */
    list: (includeDisabled = false, includeRetired = false) =>
      includeRetired
        ? (['devices', 'list', { includeDisabled, includeRetired }] as const)
        : (['devices', 'list', { includeDisabled }] as const),
    detail: (id: string) => ['devices', 'detail', id] as const,
    manways: () => ['devices', 'manways'] as const,
    /**
     * Latest AI detections for one camera. Keyed by device so every view
     * showing that camera shares a single poll and a single cache entry.
     */
    detections: (id: string) => ['devices', 'detections', id] as const,
    /** Newest result of every model on one camera (multi-model sessions). */
    detectionsAll: (id: string) => ['devices', 'detections-all', id] as const,
    /**
     * The models running on one camera (GET /devices/{id}/models): the
     * camera picker's source of truth. Under 'devices' so every device
     * mutation's invalidation refreshes it too.
     */
    models: (id: string) => ['devices', 'models', id] as const,
  },

  // Models domain
  models: {
    status: ['models', 'status'] as const,
  },

  // Analytics domain
  analytics: {
    summary: ['analytics', 'summary'] as const,
  },

  // Chat domain (NLP Chat Service)
  chat: {
    status: ['chat', 'status'] as const,
  },

  // Hardware domain
  hardware: ['hardware'] as const,

  // Bookmark analyses domain
  bookmarkAnalyses: {
    all: ['bookmark-analyses'] as const,
    list: (limit?: number) =>
      limit !== undefined
        ? (['bookmark-analyses', 'list', limit] as const)
        : (['bookmark-analyses', 'list'] as const),
    detail: (id: string) => ['bookmark-analyses', 'detail', id] as const,
    forBookmark: (vasBookmarkId: string) =>
      ['bookmark-analyses', 'for-bookmark', vasBookmarkId] as const,
  },

  // Bookmarks domain (proxy to VAS)
  bookmarks: {
    list: ['bookmarks', 'list'] as const,
  },

  // Shifts domain (site-global shift schedule + shift-scoped counts)
  shifts: {
    all: ['shifts'] as const,
    schedule: ['shifts', 'schedule'] as const,
    current: ['shifts', 'current'] as const,
    /**
     * Counts are keyed by the cameras asked about, sorted, so the same
     * grid shares one cache entry however the tiles happen to be ordered.
     */
    violationCounts: (cameraIds: string[]) =>
      ['shifts', 'violation-counts', [...cameraIds].sort().join(',')] as const,
  },
} as const;
