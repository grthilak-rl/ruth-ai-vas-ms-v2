/**
 * Live count badge(s) for count-only store models (e.g. people_count):
 * "👤 12" in the tile's top-right corner, updating with each inference.
 *
 * Shows "—" once the newest count is older than COUNT_STALE_MS, whether the
 * model stopped producing results or polling stopped reaching the server,
 * so a frozen number is never mistaken for a live one. Renders nothing for
 * cameras without a counting model.
 */

import { useEffect, useState } from 'react';
import { countBadges, type StoreOverlay } from '../../services/storeOverlay';

/** Re-check staleness this often, even when no new data arrives. */
const TICK_MS = 500;

interface StoreCountBadgesProps {
  overlays: readonly StoreOverlay[];
  /** When the detections response arrived (ms since epoch). */
  receivedAt: number;
}

export function StoreCountBadges({ overlays, receivedAt }: StoreCountBadgesProps) {
  const counting = overlays.some((o) => o.count !== null);
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    if (!counting) return undefined;
    const id = setInterval(() => setNow(Date.now()), TICK_MS);
    return () => clearInterval(id);
  }, [counting]);

  if (!counting) return null;
  // New data re-renders with a fresher receivedAt; never let it look older
  // than it is because `now` was set before it arrived.
  const badges = countBadges(overlays, receivedAt, Math.max(now, receivedAt));
  return (
    <div className="live-video-player__count-badges">
      {badges.map((b) => (
        <div
          key={b.modelId}
          className={`live-video-player__count-badge${b.text === '—' ? ' live-video-player__count-badge--stale' : ''}`}
          title={b.text === '—' ? `${b.displayName}: no recent count` : `${b.displayName} (live)`}
          aria-label={b.text === '—' ? `${b.displayName}: no recent count` : `${b.displayName}: ${b.text}`}
        >
          <span aria-hidden="true">👤</span> {b.text}
        </div>
      ))}
    </div>
  );
}
