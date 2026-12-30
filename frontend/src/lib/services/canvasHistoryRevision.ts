// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { CanvasRevision } from './canvasHistoryWire';

/** Distinguish confirmed local writes from the snapshots they can trigger. */
export function createCanvasHistoryRevision(clearHistory: () => void) {
  let current: CanvasRevision | null = null;
  let writing: CanvasRevision | null = null;
  let epoch = 0;
  let tail: Promise<unknown> = Promise.resolve();

  function invalidate() {
    epoch++;
    clearHistory();
  }

  function observe(next: CanvasRevision | null) {
    if (current?.labId === next?.labId && current?.revision === next?.revision) return;
    const previous = current;
    current = next;
    if (!previous) return;
    const couldBeOwnWrite = writing && next?.labId === writing.labId &&
      next.revision === writing.revision + 1;
    if (!couldBeOwnWrite) invalidate();
  }

  function run<T>(
    write: (guard: CanvasRevision) => Promise<T>,
    committedRevision: (result: T) => number | undefined,
    adopt: (result: T) => void,
    conflict: (error: unknown) => boolean,
    requireUnchangedHistory = false,
  ): Promise<T | null> {
    const queuedLab = current?.labId;
    const queuedEpoch = epoch;
    const task = tail.then(async () => {
      const guard = current;
      if (!guard || guard.labId !== queuedLab || (requireUnchangedHistory && queuedEpoch !== epoch)) return null;
      const started = epoch;
      writing = guard;
      try {
        const result = await write(guard);
        const committed = committedRevision(result);
        if (
          started !== epoch || current?.labId !== guard.labId ||
          committed === undefined || committed < current.revision ||
          (committed !== guard.revision && committed !== guard.revision + 1)
        ) {
          if (started === epoch) invalidate();
          return null;
        }
        // Advance the session before adoption can synchronously emit the new
        // revision. The following writer must use this revision even if the
        // component has yet to render.
        current = { labId: guard.labId, revision: committed };
        adopt(result);
        return result;
      } catch (error) {
        if (
          started === epoch &&
          (conflict(error) || (current?.labId === guard.labId && current.revision !== guard.revision))
        ) invalidate();
        throw error;
      } finally {
        writing = null;
      }
    });
    tail = task.catch(() => {});
    return task;
  }

  function continuity() {
    const checkpoint = epoch;
    return () => epoch === checkpoint;
  }

  return { observe, continuity, run };
}
