// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { writable } from 'svelte/store';

const HISTORY_LIMIT = 50;
const MOVE_COALESCE_MS = 800;

export type CanvasHistoryDirection = 'undo' | 'redo';

export interface CanvasHistoryEntry<Patch> {
  readonly label: string;
  readonly before: Patch;
  readonly after: Patch;
  /** Supply this only for consecutive moves of the same selection. */
  readonly coalesceKey?: string;
}

export interface CanvasHistoryState {
  undoLabel: string | null;
  redoLabel: string | null;
  canUndo: boolean;
  canRedo: boolean;
  pending: boolean;
}

interface TimedEntry<Patch> {
  value: CanvasHistoryEntry<Patch>;
  recordedAt: number;
}

export function createCanvasHistory<Patch>(
  apply: (entry: CanvasHistoryEntry<Patch>, direction: CanvasHistoryDirection) => Promise<boolean>
) {
  const undoStack: TimedEntry<Patch>[] = [];
  const redoStack: TimedEntry<Patch>[] = [];
  const state = writable<CanvasHistoryState>({
    undoLabel: null,
    redoLabel: null,
    canUndo: false,
    canRedo: false,
    pending: false,
  });
  let latestRecord: TimedEntry<Patch> | undefined;
  let pending: { freshEntries: number } | null = null;

  function publish(): void {
    state.set({
      undoLabel: undoStack.at(-1)?.value.label ?? null,
      redoLabel: redoStack.at(-1)?.value.label ?? null,
      canUndo: !pending && undoStack.length > 0,
      canRedo: !pending && redoStack.length > 0,
      pending: pending !== null,
    });
  }

  function boundUndoStack(): void {
    if (undoStack.length > HISTORY_LIMIT) undoStack.splice(0, undoStack.length - HISTORY_LIMIT);
  }

  function record(value: CanvasHistoryEntry<Patch>, recordedAt = Date.now()): void {
    const previous = undoStack.at(-1);
    const elapsed = previous ? recordedAt - previous.recordedAt : Infinity;
    if (
      previous && previous === latestRecord && (!pending || pending.freshEntries > 0) &&
      value.coalesceKey !== undefined && previous.value.coalesceKey === value.coalesceKey &&
      elapsed >= 0 && elapsed <= MOVE_COALESCE_MS
    ) {
      previous.value = { ...value, before: previous.value.before };
      previous.recordedAt = recordedAt;
    } else {
      latestRecord = { value, recordedAt };
      undoStack.push(latestRecord);
      if (pending) pending.freshEntries++;
      boundUndoStack();
    }
    redoStack.length = 0;
    publish();
  }

  function clear(): void {
    undoStack.length = 0;
    redoStack.length = 0;
    latestRecord = undefined;
    // A late completion from the old lab or revision cannot touch this history.
    pending = null;
    publish();
  }

  async function travel(direction: CanvasHistoryDirection): Promise<boolean> {
    const source = direction === 'undo' ? undoStack : redoStack;
    const entry = source.at(-1);
    if (pending || !entry) return false;

    const operation = { freshEntries: 0 };
    pending = operation;
    publish();
    try {
      if (pending !== operation) return false;
      const applied = await apply(entry.value, direction);
      if (!applied || pending !== operation) return false;
      if (direction === 'undo') {
        const index = undoStack.lastIndexOf(entry);
        if (index >= 0) undoStack.splice(index, 1);
        if (operation.freshEntries === 0) redoStack.push(entry);
      } else {
        if (operation.freshEntries === 0) redoStack.pop();
        // A redone edit precedes the edits recorded while its write was pending.
        if (operation.freshEntries < HISTORY_LIMIT) {
          undoStack.splice(undoStack.length - operation.freshEntries, 0, entry);
          boundUndoStack();
        }
      }

      if (operation.freshEntries === 0) latestRecord = undefined;
      return true;
    } catch {
      return false;
    } finally {
      if (pending === operation) {
        pending = null;
        publish();
      }
    }
  }

  return {
    subscribe: state.subscribe,
    record,
    undo: () => travel('undo'),
    redo: () => travel('redo'),
    clear,
  };
}
