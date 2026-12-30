// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

export const CANVAS_GRID_STEP = 20;
const FINE_NUDGE_STEP = 5;

type CanvasNudgeKey = Pick<KeyboardEvent, 'key'> & Partial<Pick<KeyboardEvent,
  'shiftKey' | 'altKey' | 'ctrlKey' | 'metaKey' | 'isComposing' | 'defaultPrevented' | 'repeat'
>>;

/** Shift nudges a quarter grid step. Held arrows keep nudging at the browser repeat rate. */
export function canvasNudgeDelta(event: CanvasNudgeKey): { x: number; y: number } | null {
  if (event.altKey || event.ctrlKey || event.metaKey || event.isComposing || event.defaultPrevented) {
    return null;
  }

  const step = event.shiftKey ? FINE_NUDGE_STEP : CANVAS_GRID_STEP;
  switch (event.key) {
    case 'ArrowLeft': return { x: -step, y: 0 };
    case 'ArrowRight': return { x: step, y: 0 };
    case 'ArrowUp': return { x: 0, y: -step };
    case 'ArrowDown': return { x: 0, y: step };
    default: return null;
  }
}

const KEYBOARD_INPUT_TARGETS = [
  'input',
  'textarea',
  'select',
  'iframe',
  '[role~="textbox"]',
  '[role~="searchbox"]',
  '[role~="combobox"]',
  '.nokey',
  '.xterm',
  '.terminal',
  '.console',
  '[data-terminal]',
  '[data-console]',
  '[role="dialog"][aria-label="Console workspace"]',
  '[role="dialog"][aria-label^="Console window for "]',
].join(', ');

export function isCanvasEditingTarget(target: EventTarget | null): boolean {
  if (typeof Element === 'undefined' || !(target instanceof Element)) return false;
  if (target.closest(KEYBOARD_INPUT_TARGETS)) return true;

  // The nearest recognized contenteditable value decides. Invalid values
  // inherit, and a false island inside an editor keeps its own interactions.
  for (let element: Element | null = target; element; element = element.parentElement) {
    const mode = element.getAttribute('contenteditable')?.toLowerCase();
    if (mode === 'false') return false;
    if (mode === '' || mode === 'true' || mode === 'plaintext-only') return true;
  }
  return false;
}
