// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { dragLinkStore, getDragLinkSnapshot } from '$lib/stores/dragLink';

const HOVER_CLEAR_GRACE_MS = 120;

export function createCanvasHoverFocus(onChange: () => void) {
  let id: string | null = null;
  let clearTimer: ReturnType<typeof setTimeout> | null = null;

  function dispose(): void {
    if (clearTimer === null) return;
    clearTimeout(clearTimer);
    clearTimer = null;
  }

  function enter(nodeId: string): void {
    dispose();
    if (id === nodeId) return;
    id = nodeId;
    onChange();
  }

  // A node's mouseleave fires before the next mouseenter during a pointer
  // crossing. Delay the clear so crossing between cards cannot flash the
  // whole canvas in between those two events.
  function leave(): void {
    if (id === null || clearTimer !== null) return;
    clearTimer = setTimeout(() => {
      clearTimer = null;
      if (id !== null) {
        id = null;
        onChange();
      }
    }, HOVER_CLEAR_GRACE_MS);
  }

  return {
    get id() { return id; },
    enter,
    leave,
    reset: () => { id = null; },
    dispose,
  };
}

type WindowPointer = Pick<MouseEvent, 'clientX' | 'clientY'>;

export function moveCanvasLinkDrag(event: WindowPointer): void {
  const snap = getDragLinkSnapshot();
  if (snap.state === 'idle' || snap.state === 'confirming') return;
  dragLinkStore.move({ pointer: { x: event.clientX, y: event.clientY } });
}

export function releaseCanvasLinkDrag(event: WindowPointer): void {
  const snap = getDragLinkSnapshot();
  if (snap.state === 'idle' || snap.state === 'confirming') return;
  if (snap.state === 'near_target') {
    // The target port handles its own release. A missing target means the
    // pointer was released outside the active hot zone.
    if (!snap.target) dragLinkStore.cancel();
    return;
  }
  dragLinkStore.release({
    pointer: { x: event.clientX, y: event.clientY },
    targetReachable: false,
  });
}

export function cancelCanvasLinkDrag(): boolean {
  if (getDragLinkSnapshot().state === 'idle') return false;
  dragLinkStore.cancel();
  return true;
}
