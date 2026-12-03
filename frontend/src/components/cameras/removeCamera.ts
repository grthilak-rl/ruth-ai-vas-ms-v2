import { AdminApiError, adminFetch } from '../../pages/admin/adminApi';

/**
 * Camera removal for admins. VAS owns cameras; Ruth's admin API writes
 * through to it (ruth-ai-backend app/api/v1/admin/devices.py).
 */
const ADMIN_DEVICES = '/api/v1/admin/devices';

export function deleteCamera(deviceId: string): Promise<void> {
  return adminFetch<void>(`${ADMIN_DEVICES}/${deviceId}`, { method: 'DELETE' });
}

export function retireCamera(deviceId: string): Promise<{ id: string; retired_at: string }> {
  return adminFetch(`${ADMIN_DEVICES}/${deviceId}/retire`, { method: 'POST' });
}

/** The 409 the server returns when a camera still has footage. */
export function isFootageConflict(err: unknown): boolean {
  return err instanceof AdminApiError && err.status === 409 && err.code === 'has_footage';
}

export type RemoveOutcome = 'deleted' | 'retired' | 'cancelled';

export const retireOfferMessage = (name: string) =>
  `"${name}" still has recordings, bookmarks or snapshots, so it can't be deleted.\n\n` +
  `Retire it instead? It stops streaming and is hidden from camera lists ` +
  `(tick "Show retired cameras" to see it). Its footage and history are kept.`;

interface Deps {
  confirm: (message: string) => boolean;
  deleteCamera: (id: string) => Promise<void>;
  retireCamera: (id: string) => Promise<unknown>;
}

/**
 * Ask, delete, and on 409 has_footage offer "Retire instead".
 * Any other error propagates to the caller.
 */
export async function removeOrRetire(
  camera: { id: string; name: string },
  deps: Deps = { confirm: window.confirm.bind(window), deleteCamera, retireCamera },
): Promise<RemoveOutcome> {
  if (!deps.confirm(`Delete camera "${camera.name}"?`)) return 'cancelled';
  try {
    await deps.deleteCamera(camera.id);
    return 'deleted';
  } catch (err) {
    if (!isFootageConflict(err)) throw err;
    if (!deps.confirm(retireOfferMessage(camera.name))) return 'cancelled';
    await deps.retireCamera(camera.id);
    return 'retired';
  }
}
