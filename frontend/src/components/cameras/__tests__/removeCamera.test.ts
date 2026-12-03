import { describe, expect, it, vi } from 'vitest';
import { AdminApiError } from '../../../pages/admin/adminApi';
import { isFootageConflict, removeOrRetire, retireOfferMessage } from '../removeCamera';
import { fetchDevices } from '../../../state/api/devices.api';
import { queryKeys } from '../../../state/queryKeys';

const camera = { id: 'c1', name: 'HPCL-1' };
const footage409 = () => new AdminApiError(409, 'still has footage', undefined, 'has_footage');

describe('isFootageConflict', () => {
  it('matches only 409 has_footage', () => {
    expect(isFootageConflict(footage409())).toBe(true);
    expect(isFootageConflict(new AdminApiError(409, 'x', undefined, 'stream_active'))).toBe(false);
    expect(isFootageConflict(new AdminApiError(400, 'x', undefined, 'has_footage'))).toBe(false);
    expect(isFootageConflict(new Error('has_footage'))).toBe(false);
  });
});

describe('removeOrRetire', () => {
  it('stops at the first confirm', async () => {
    const deps = { confirm: vi.fn().mockReturnValue(false), deleteCamera: vi.fn(), retireCamera: vi.fn() };
    expect(await removeOrRetire(camera, deps)).toBe('cancelled');
    expect(deps.deleteCamera).not.toHaveBeenCalled();
  });

  it('deletes when allowed', async () => {
    const deps = {
      confirm: vi.fn().mockReturnValue(true),
      deleteCamera: vi.fn().mockResolvedValue(undefined),
      retireCamera: vi.fn(),
    };
    expect(await removeOrRetire(camera, deps)).toBe('deleted');
    expect(deps.retireCamera).not.toHaveBeenCalled();
  });

  it('offers Retire instead on 409 has_footage', async () => {
    const deps = {
      confirm: vi.fn().mockReturnValue(true),
      deleteCamera: vi.fn().mockRejectedValue(footage409()),
      retireCamera: vi.fn().mockResolvedValue({}),
    };
    expect(await removeOrRetire(camera, deps)).toBe('retired');
    expect(deps.confirm).toHaveBeenLastCalledWith(retireOfferMessage('HPCL-1'));
    expect(deps.retireCamera).toHaveBeenCalledWith('c1');
  });

  it('keeps the camera when Retire is declined', async () => {
    const confirm = vi.fn().mockReturnValueOnce(true).mockReturnValueOnce(false);
    const deps = { confirm, deleteCamera: vi.fn().mockRejectedValue(footage409()), retireCamera: vi.fn() };
    expect(await removeOrRetire(camera, deps)).toBe('cancelled');
    expect(deps.retireCamera).not.toHaveBeenCalled();
  });

  it('rethrows other errors', async () => {
    const deps = {
      confirm: vi.fn().mockReturnValue(true),
      deleteCamera: vi.fn().mockRejectedValue(new AdminApiError(409, 'streaming', undefined, 'stream_active')),
      retireCamera: vi.fn(),
    };
    await expect(removeOrRetire(camera, deps)).rejects.toThrow('streaming');
  });
});

describe('retired filter plumbing', () => {
  it('keeps the existing list keys and gives the retired view its own', () => {
    expect(queryKeys.devices.list()).toEqual(['devices', 'list', { includeDisabled: false }]);
    expect(queryKeys.devices.list(true)).toEqual(['devices', 'list', { includeDisabled: true }]);
    expect(queryKeys.devices.list(true, true)).toEqual([
      'devices', 'list', { includeDisabled: true, includeRetired: true },
    ]);
  });

  it('asks the server for retired (and disabled) cameras only when told', async () => {
    // A fresh Response per call: a body can only be read once.
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async () =>
      new Response(JSON.stringify({ items: [], total: 0 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    );
    await fetchDevices();
    expect(String(fetchSpy.mock.calls[0][0])).not.toContain('include_retired');
    await fetchDevices({ includeRetired: true });
    const url = String(fetchSpy.mock.calls[1][0]);
    expect(url).toContain('include_retired=true');
    expect(url).toContain('include_disabled=true');
    fetchSpy.mockRestore();
  });
});
