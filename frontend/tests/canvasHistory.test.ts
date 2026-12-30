// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { get } from 'svelte/store';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createCanvasHistory, type CanvasHistoryDirection, type CanvasHistoryEntry } from '$lib/services/canvasHistory';

function change(label: string, before: number, after: number, coalesceKey?: string): CanvasHistoryEntry<number> {
  return { label, before, after, coalesceKey };
}

function pendingWrite() {
  let finish!: (result: boolean) => void;
  const promise = new Promise<boolean>(resolve => { finish = resolve; });
  return { promise, finish };
}

describe('canvas history', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(0);
  });

  afterEach(() => vi.useRealTimers());

  it.each([
    ['same move just inside the window', 'node1', 'node1', 799, true],
    ['same move at the boundary', 'node1', 'node1', 800, true],
    ['same move beyond the window', 'node1', 'node1', 801, false],
    ['move with another selection', 'node1', 'node2', 100, false],
    ['unkeyed edits', undefined, undefined, 100, false],
  ])('coalesces only matching move keys within the time window (%s)', async (_case, firstKey, secondKey, elapsed, joins) => {
    const apply = vi.fn(async () => true);
    const history = createCanvasHistory<number>(apply);
    const first = change('First edit', 0, 10, firstKey);
    const second = change('Second edit', 10, 15, secondKey);
    history.record(first);
    vi.setSystemTime(elapsed);
    history.record(second);

    expect(get(history).undoLabel).toBe(second.label);
    expect(await history.undo()).toBe(true);
    expect(apply).toHaveBeenLastCalledWith(joins ? { ...second, before: 0 } : second, 'undo');
    expect(get(history).undoLabel).toBe(joins ? null : first.label);
  });

  it('uses gesture timestamps when separate saves finish close together', async () => {
    const apply = vi.fn(async () => true);
    const history = createCanvasHistory<number>(apply);
    const first = change('First move', 0, 10, 'node1');
    const second = change('Second move', 10, 15, 'node1');
    vi.setSystemTime(3000);
    history.record(first, 0);
    vi.setSystemTime(3050);
    history.record(second, 1290);
    expect(await history.undo()).toBe(true);
    expect(apply).toHaveBeenLastCalledWith(second, 'undo');
    expect(get(history).undoLabel).toBe(first.label);
  });

  it('rolls the coalescing window forward while retaining the original position', async () => {
    const apply = vi.fn(async () => true);
    const history = createCanvasHistory<number>(apply);
    history.record(change('Move node', 0, 10, 'node1'));
    vi.setSystemTime(750);
    history.record(change('Move node', 10, 20, 'node1'));
    vi.setSystemTime(1500);
    history.record(change('Move node', 20, 30, 'node1'));

    expect(await history.undo()).toBe(true);
    expect(apply).toHaveBeenLastCalledWith(change('Move node', 0, 30, 'node1'), 'undo');
    expect(await history.redo()).toBe(true);
    expect(apply).toHaveBeenLastCalledWith(change('Move node', 0, 30, 'node1'), 'redo');
    history.record(change('Next move', 30, 40, 'node1'));
    expect(await history.undo()).toBe(true);
    expect(get(history).undoLabel).toBe('Move node');
  });

  it('clears redo on a fresh edit and preserves labels for both directions', async () => {
    const apply = vi.fn(async () => true);
    const history = createCanvasHistory<number>(apply);
    history.record(change('Rename node', 1, 2));
    history.record(change('Change link style', 2, 3));
    expect(await history.undo()).toBe(true);
    expect(get(history)).toEqual({
      undoLabel: 'Rename node', redoLabel: 'Change link style', canUndo: true, canRedo: true, pending: false,
    });

    history.record(change('Move node', 2, 4, 'node1'));
    expect(get(history)).toMatchObject({ undoLabel: 'Move node', redoLabel: null, canRedo: false });
    expect(await history.redo()).toBe(false);
  });

  it('retains only the newest 50 entries', async () => {
    const apply = vi.fn(async () => true);
    const history = createCanvasHistory<number>(apply);
    for (let i = 0; i < 53; i++) history.record(change(`Edit ${i}`, i, i + 1));
    for (let i = 0; i < 50; i++) expect(await history.undo()).toBe(true);

    expect(apply).toHaveBeenCalledTimes(50);
    expect(apply).toHaveBeenNthCalledWith(1, change('Edit 52', 52, 53), 'undo');
    expect(apply).toHaveBeenLastCalledWith(change('Edit 3', 3, 4), 'undo');
    expect(await history.undo()).toBe(false);
    expect(get(history).redoLabel).toBe('Edit 3');
  });

  it.each([
    ['undo', 'rejection'],
    ['undo', 'false'],
    ['redo', 'rejection'],
    ['redo', 'false'],
  ] as const)('keeps a failed %s entry available for retry (%s)', async (direction, failure) => {
    const apply = vi.fn(async () => true);
    const history = createCanvasHistory<number>(apply);
    history.record(change('Rename node', 1, 2));
    if (direction === 'redo') await history.undo();
    const previous = get(history);
    if (failure === 'rejection') apply.mockRejectedValueOnce(new Error('write failed'));
    else apply.mockResolvedValueOnce(false);

    expect(await history[direction]()).toBe(false);
    expect(get(history)).toEqual(previous);
    expect(await history[direction]()).toBe(true);
  });

  it.each(['undo', 'redo'] as const)('invalidates pending %s on clear without interfering with a new operation', async direction => {
    const oldWrite = pendingWrite();
    const newWrite = pendingWrite();
    const apply = vi.fn((entry: CanvasHistoryEntry<number>, operation: CanvasHistoryDirection) => {
      if (entry.label === 'New lab edit') return newWrite.promise;
      if (operation === direction) return oldWrite.promise;
      return Promise.resolve(true);
    });
    const history = createCanvasHistory(apply);
    history.record(change('Previous lab edit', 1, 2));
    if (direction === 'redo') await history.undo();
    const oldRun = history[direction]();
    expect(get(history)).toMatchObject({ pending: true, canUndo: false, canRedo: false });
    expect(await history.undo()).toBe(false);
    expect(await history.redo()).toBe(false);

    history.clear();
    expect(get(history)).toMatchObject({ pending: false, undoLabel: null, redoLabel: null });
    history.record(change('New lab edit', 5, 7));
    const newRun = history.undo();
    oldWrite.finish(true);
    expect(await oldRun).toBe(false);
    expect(get(history)).toMatchObject({ pending: true, undoLabel: 'New lab edit', redoLabel: null });
    newWrite.finish(true);
    expect(await newRun).toBe(true);
    expect(get(history)).toMatchObject({ pending: false, undoLabel: null, redoLabel: 'New lab edit' });
  });

  it.each(['undo', 'redo'] as const)('keeps fresh edits recorded while %s is pending', async direction => {
    const write = pendingWrite();
    const previous = change('Existing move', 0, 10, 'node1');
    const fresh = change('Fresh move', 10, 20, 'node1');
    const apply = vi.fn((entry: CanvasHistoryEntry<number>, operation: CanvasHistoryDirection) =>
      entry === previous && operation === direction ? write.promise : Promise.resolve(true)
    );
    const history = createCanvasHistory(apply);
    history.record(previous);
    if (direction === 'redo') await history.undo();
    const run = history[direction]();
    history.record(fresh);
    history.record(change('Fresh move', 20, 30, 'node1'));

    write.finish(true);
    expect(await run).toBe(true);
    expect(get(history)).toMatchObject({ pending: false, undoLabel: 'Fresh move', redoLabel: null });
    expect(await history.undo()).toBe(true);
    expect(apply).toHaveBeenLastCalledWith({ ...fresh, after: 30 }, 'undo');
    expect(get(history).undoLabel).toBe(direction === 'redo' ? 'Existing move' : null);
  });
});
