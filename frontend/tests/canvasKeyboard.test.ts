// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from 'vitest';
import { CANVAS_GRID_STEP, canvasNudgeDelta, isCanvasEditingTarget } from '$lib/services/canvasKeyboard';

describe('canvas nudge delta', () => {
  it.each([
    ['ArrowLeft', -20, 0, -5, 0],
    ['ArrowRight', 20, 0, 5, 0],
    ['ArrowUp', 0, -20, 0, -5],
    ['ArrowDown', 0, 20, 0, 5],
  ])('uses the grid step for %s and a quarter step with Shift, including repeats', (key, x, y, fineX, fineY) => {
    expect(CANVAS_GRID_STEP).toBe(20);
    expect(canvasNudgeDelta({ key })).toEqual({ x, y });
    expect(canvasNudgeDelta({ key, shiftKey: true, repeat: true })).toEqual({ x: fineX, y: fineY });
  });

  it('leaves modified, composing, already-handled and non-arrow key events unclaimed', () => {
    for (const key of ['altKey', 'ctrlKey', 'metaKey', 'isComposing', 'defaultPrevented']) {
      expect(canvasNudgeDelta({ key: 'ArrowLeft', [key]: true })).toBeNull();
    }
    expect(canvasNudgeDelta({ key: 'Escape', shiftKey: true })).toBeNull();
    expect(canvasNudgeDelta({ key: 'w' })).toBeNull();
  });
});

describe('canvas editing targets', () => {
  it.each(['input', 'textarea', 'select', 'iframe'])('protects native %s controls', (tag) => {
    expect(isCanvasEditingTarget(document.createElement(tag))).toBe(true);
  });

  it.each([
    ['role', 'textbox'],
    ['class', 'xterm'],
    ['class', 'terminal'],
    ['class', 'console'],
    ['class', 'nokey'],
    ['data-terminal', ''],
    ['data-console', ''],
  ])('protects descendants of %s=%s', (attribute, value) => {
    const container = document.createElement('div');
    const child = document.createElement('span');
    container.setAttribute(attribute, value);
    container.append(child);
    expect(isCanvasEditingTarget(child)).toBe(true);
  });

  it.each(['Console workspace', 'Console window for Router 1'])('protects console dialog controls in %s', (label) => {
    const container = document.createElement('div');
    const control = document.createElement('button');
    container.setAttribute('role', 'dialog');
    container.setAttribute('aria-label', label);
    container.append(control);
    expect(isCanvasEditingTarget(control)).toBe(true);
  });

  it('inherits editability and respects nested false and true boundaries', () => {
    const editor = document.createElement('div');
    editor.setAttribute('contenteditable', 'plaintext-only');
    const inherited = document.createElement('span');
    inherited.setAttribute('contenteditable', 'inherit');
    const disabled = document.createElement('div');
    disabled.setAttribute('contenteditable', 'FALSE');
    const disabledChild = document.createElement('span');
    const reenabled = document.createElement('div');
    reenabled.setAttribute('contenteditable', '');
    editor.append(inherited, disabled);
    disabled.append(disabledChild, reenabled);

    expect(isCanvasEditingTarget(inherited)).toBe(true);
    expect(isCanvasEditingTarget(disabledChild)).toBe(false);
    expect(isCanvasEditingTarget(reenabled)).toBe(true);
    expect(isCanvasEditingTarget(document.createElement('div'))).toBe(false);
    expect(isCanvasEditingTarget(null)).toBe(false);
  });
});
