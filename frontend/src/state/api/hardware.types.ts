/**
 * Hardware API Types
 *
 * Types for the hardware monitoring endpoint.
 * Source: GET /api/v1/system/hardware
 *
 * Per F6 §9.1: Nullable fields MUST be typed as nullable.
 * Per F6 §7: NO assumptions about data presence.
 */

import type { ISOTimestamp } from './types';

/**
 * GPU hardware metrics
 */
export interface GPUMetrics {
  /** Whether a GPU is available */
  available: boolean;

  /** GPU model name (e.g., "NVIDIA RTX 3090") - null if no GPU */
  name: string | null;

  /** Total VRAM in GB - null if no GPU */
  vram_total_gb: number | null;

  /** Used VRAM in GB - null if no GPU */
  vram_used_gb: number | null;

  /** VRAM usage percentage (0-100) - null if no GPU */
  vram_percent: number | null;

  /** GPU compute utilization percentage (0-100) - null if no GPU */
  utilization_percent: number | null;

  /** GPU temperature in Celsius - null if unavailable */
  temperature_c: number | null;

  /** Where the figures came from (absent from older backends) */
  source?: 'model_store_runtime' | 'unified_runtime' | 'local_nvml' | null;

  /**
   * 'device': whole-GPU memory in use. 'runtime_allocated': memory the
   * runtime's models allocated, which leaves out the CUDA context, the
   * allocator cache and other processes, so it reads lower than nvidia-smi.
   */
  vram_scope?: 'device' | 'runtime_allocated' | null;
}

/**
 * CPU hardware metrics
 */
export interface CPUMetrics {
  /** CPU model name (e.g., "Intel i7-12700K") - may be null */
  model: string | null;

  /** Number of CPU cores - may be null */
  cores: number | null;

  /** Current CPU usage percentage (0-100) */
  usage_percent: number;
}

/**
 * RAM memory metrics
 */
export interface RAMMetrics {
  /** Total RAM in GB */
  total_gb: number;

  /** Used RAM in GB */
  used_gb: number;

  /** RAM usage percentage (0-100) */
  percent: number;
}

/**
 * Individual AI model service status
 */
export interface ModelServiceStatus {
  /** Service name (e.g., "fall-detection", "ppe-detection") */
  name: string;

  /** Number of models loaded by this service */
  models: number;

  /** Service health status */
  status: 'healthy' | 'unhealthy' | 'unknown';
}

/**
 * Aggregated AI models metrics
 */
export interface ModelsMetrics {
  /** Total number of loaded models across all services */
  loaded_count: number;

  /** Individual service statuses */
  services: ModelServiceStatus[];

  /** Models installed in the model store; null/absent when the store is not configured */
  installed_count?: number | null;
}

/**
 * Camera capacity, estimated from the measured load of the live cameras
 */
export interface CapacityMetrics {
  /** Cameras with models running now */
  current_cameras: number;

  /** Cameras the limiting resource could carry at the target utilisation; null when there is no load to measure */
  estimated_max_cameras: number | null;

  /** Spare capacity, percent of estimated_max_cameras; null with no estimate */
  headroom_percent: number | null;

  /** Model sessions running across the live cameras */
  running_models?: number | null;

  /** Average models per live camera */
  models_per_camera?: number | null;

  /** The resource that runs out first */
  limited_by?: 'gpu' | 'cpu' | null;

  /** Utilisation of the limiting resource per live camera */
  load_per_camera_percent?: number | null;

  /** Utilisation the estimate stops at */
  target_percent?: number | null;

  /** Why there is no estimate, if there is none */
  note?: string | null;
}

/**
 * Hardware monitoring response
 *
 * Source: GET /api/v1/system/hardware
 *
 * This endpoint never fails - it always returns partial data if full metrics
 * are unavailable. For example:
 * - No GPU: gpu.available=false with null metrics
 * - Model service unreachable: status="unknown" with models=0
 */
export interface HardwareResponse {
  /** Timestamp of metrics collection */
  timestamp: ISOTimestamp;

  /** GPU metrics */
  gpu: GPUMetrics;

  /** CPU metrics */
  cpu: CPUMetrics;

  /** RAM metrics */
  ram: RAMMetrics;

  /** Loaded AI models metrics */
  models: ModelsMetrics;

  /** System capacity estimates */
  capacity: CapacityMetrics;
}
