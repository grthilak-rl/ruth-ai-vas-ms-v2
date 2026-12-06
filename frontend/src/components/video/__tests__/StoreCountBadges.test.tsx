// @vitest-environment jsdom
/**
 * The live count badge on a camera tile: "👤 N" for count-only store models,
 * "—" once the count is older than 3 s, nothing for any other model.
 */

import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { StoreOverlay } from '../../../services/storeOverlay';
import { StoreCountBadges } from '../StoreCountBadges';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const T0 = new Date('2026-12-04T10:00:00Z').getTime();
let root: Root | null = null;
let container: HTMLDivElement;

function overlay(count: number | null, ageMs = 100): StoreOverlay {
  return {
    modelId: count === null ? 'hard_hat' : 'people_count',
    displayName: count === null ? 'Hard Hat' : 'People count',
    frameWidth: 1280,
    frameHeight: 720,
    objects: [],
    count,
    ageMs,
  };
}

function render(overlays: StoreOverlay[], receivedAt: number) {
  act(() => {
    root ??= createRoot(container);
    root.render(<StoreCountBadges overlays={overlays} receivedAt={receivedAt} />);
  });
}

const badgeText = () =>
  [...container.querySelectorAll('.live-video-player__count-badge')].map((b) => b.textContent);

beforeEach(() => {
  // Only what the badge uses: faking everything also fakes React's act() scheduling.
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'Date'] });
  vi.setSystemTime(T0);
  container = document.createElement('div');
  document.body.appendChild(container);
});

afterEach(() => {
  act(() => root?.unmount());
  root = null;
  container.remove();
  vi.useRealTimers();
});

describe('StoreCountBadges', () => {
  it('renders nothing without a counting model', () => {
    render([overlay(null)], T0);
    expect(container.innerHTML).toBe('');
  });

  it('shows the live count', () => {
    render([overlay(null), overlay(7)], T0);
    expect(badgeText()).toEqual(['👤 7']);
    expect(container.querySelector('[aria-label="People count: 7"]')).not.toBeNull();
  });

  it('updates with each new result', () => {
    render([overlay(3)], T0);
    act(() => vi.advanceTimersByTime(500));
    render([overlay(4)], T0 + 500);
    expect(badgeText()).toEqual(['👤 4']);
  });

  it('turns to "—" by itself once no new result arrives for over 3 s', () => {
    render([overlay(3, 100)], T0);
    act(() => vi.advanceTimersByTime(2_500));
    expect(badgeText()).toEqual(['👤 3']);
    act(() => vi.advanceTimersByTime(1_000)); // 100 + 3500 ms old
    expect(badgeText()).toEqual(['👤 —']);
    expect(container.querySelector('.live-video-player__count-badge--stale')).not.toBeNull();
  });

  it('a result that was already old on arrival shows "—"', () => {
    render([overlay(3, 3_500)], T0);
    expect(badgeText()).toEqual(['👤 —']);
  });
});
