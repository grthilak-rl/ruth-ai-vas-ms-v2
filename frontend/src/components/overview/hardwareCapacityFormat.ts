import type { CapacityMetrics, ModelsMetrics } from '../../state';

/** "14 / 14": store models ready / installed, or just the loaded count. */
export function formatModelsLoaded(models?: ModelsMetrics): string {
  if (!models) return '0';
  if (models.installed_count == null) return String(models.loaded_count);
  return `${models.loaded_count} / ${models.installed_count}`;
}

/** One line under the capacity figure: what it was worked out from. */
export function capacityBasis(capacity?: CapacityMetrics): string {
  if (!capacity) return '';
  if (capacity.estimated_max_cameras == null) return capacity.note ?? 'No estimate';
  const parts: string[] = [];
  if (capacity.models_per_camera != null) parts.push(`${capacity.models_per_camera} models/camera`);
  if (capacity.limited_by) {
    parts.push(`${capacity.limited_by.toUpperCase()}-limited at ${capacity.target_percent ?? 80}%`);
  }
  return parts.join(' · ');
}
