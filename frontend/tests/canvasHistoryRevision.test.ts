// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it, vi } from 'vitest';
import { createCanvasHistoryRevision } from '../src/lib/services/canvasHistoryRevision';

function fixture() {
  const clear = vi.fn();
  const adopt = vi.fn();
  const session = createCanvasHistoryRevision(clear);
  const observe = (revision: number, labId = 'lab') => session.observe({ labId, revision });
  observe(5);
  const run = (request: (revision: number) => Promise<number>, replay = false) =>
    session.run(({ revision }) => request(revision), (number) => number, adopt,
      (error) => error === 'conflict', replay);
  return { clear, adopt, observe, run };
}

describe('canvas history revision', () => {
  it('preserves history when a snapshot for the confirmed write arrives before its response', async () => {
    const { clear, adopt, observe, run } = fixture();
    await expect(run(async (revision) => {
      observe(6);
      return revision + 1;
    })).resolves.toBe(6);
    observe(6);
    expect(adopt).toHaveBeenCalledWith(6);
    expect(clear).not.toHaveBeenCalled();
  });

  it('serializes local writes and advances the guard before the next write', async () => {
    const { clear, adopt, run } = fixture();
    const write = async (revision: number) => revision + 1;
    await expect(Promise.all([run(write), run(write)])).resolves.toEqual([6, 7]);
    expect(adopt.mock.calls).toEqual([[6], [7]]);
    expect(clear).not.toHaveBeenCalled();
  });

  it('clears on unexplained server revisions and leaves late writes unadopted', async () => {
    const { clear, adopt, observe, run } = fixture();
    await expect(run(async () => {
      observe(7);
      return 6;
    })).resolves.toBeNull();
    expect(clear).toHaveBeenCalledOnce();
    expect(adopt).not.toHaveBeenCalled();
    await expect(run(async (revision) => revision + 1)).resolves.toBe(8);
  });

  it('clears when a snapshot arrives during a refused write', async () => {
    const { clear, adopt, observe, run } = fixture();
    await expect(run(async () => {
      observe(6);
      throw 'conflict';
    })).rejects.toBe('conflict');
    expect(clear).toHaveBeenCalledOnce();
    expect(adopt).not.toHaveBeenCalled();
  });

  it('clears for an external revision even when an in-flight request made no edit', async () => {
    const { clear, adopt, observe, run } = fixture();
    await expect(run(async (revision) => {
      observe(6);
      return revision;
    })).resolves.toBeNull();
    expect(clear).toHaveBeenCalledOnce();
    expect(adopt).not.toHaveBeenCalled();
  });

  it('rejects a queued replay whose history was cleared while waiting', async () => {
    const { clear, observe, run } = fixture();
    const first = run(async () => {
      observe(7);
      return 6;
    });
    const replay = vi.fn(async () => 8);
    const second = run(replay, true);
    await expect(Promise.all([first, second])).resolves.toEqual([null, null]);
    expect(clear).toHaveBeenCalledOnce();
    expect(replay).not.toHaveBeenCalled();
  });

  it('rejects queued work when another lab replaces the current identity', async () => {
    const { clear, adopt, observe, run } = fixture();
    const queued = vi.fn(async () => 6);
    const first = run(async () => {
      observe(5, 'replacement');
      return 6;
    });
    await expect(Promise.all([first, run(queued)])).resolves.toEqual([null, null]);
    expect(clear).toHaveBeenCalledOnce();
    expect(adopt).not.toHaveBeenCalled();
    expect(queued).not.toHaveBeenCalled();
  });
});
