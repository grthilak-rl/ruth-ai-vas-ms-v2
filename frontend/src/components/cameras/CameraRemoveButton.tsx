import { useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useAdminSession } from '../../pages/admin/useAdminSession';
import { queryKeys } from '../../state/queryKeys';
import { removeOrRetire } from './removeCamera';

interface CameraRemoveButtonProps {
  camera: { id: string; name: string; retired_at?: string | null };
}

/**
 * Admin-only "Delete camera" on a camera tile, with "Retire instead" when
 * the camera still has footage. Shows a RETIRED badge on retired cameras
 * (visible only with "Show retired cameras" ticked).
 */
export function CameraRemoveButton({ camera }: CameraRemoveButtonProps) {
  // Admin API calls need the admin session token, as Export does.
  const { isSignedIn: isAdmin } = useAdminSession();
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState(false);

  const handleClick = async () => {
    setBusy(true);
    try {
      const outcome = await removeOrRetire(camera);
      if (outcome !== 'cancelled') {
        await queryClient.invalidateQueries({ queryKey: queryKeys.devices.all });
      }
    } catch (err) {
      window.alert(err instanceof Error ? err.message : 'Could not delete the camera');
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      {camera.retired_at && (
        <span
          className="camera-grid-cell__detection camera-grid-cell__detection--retired"
          title={`Retired ${new Date(camera.retired_at).toLocaleString()}. Footage and history are kept.`}
        >
          RETIRED
        </span>
      )}
      {isAdmin && (
        <button
          type="button"
          className="camera-grid-cell__remove"
          onClick={handleClick}
          disabled={busy}
          title="Delete camera (offers Retire if it still has footage)"
          aria-label={`Delete camera ${camera.name}`}
        >
          🗑
        </button>
      )}
    </>
  );
}
