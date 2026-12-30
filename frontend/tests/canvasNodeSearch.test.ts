// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { afterEach, describe, expect, it } from 'vitest';
import { canvasNodeCenter, isCanvasFindShortcut, searchCanvasNodes } from '$lib/services/canvasNodeSearch';
import type { NodeCatalogTemplate } from '$lib/types';
import { makeCanvasProjectionFixture } from './fixtures/canvasProjection';

afterEach(() => document.body.replaceChildren());

describe('canvas node search', () => {
  it('matches names, catalog titles, and saved template keys case-insensitively', () => {
    const fixture = makeCanvasProjectionFixture();
    const nodes = Object.values(fixture.nodes);
    const templates = [{
      key: 'vyos-virtual',
      key_aliases: ['vyos'],
      name: 'VyOS Router VM',
      type: 'qemu',
    } as NodeCatalogTemplate];

    expect(searchCanvasNodes(nodes, templates, '  WEST ')).toEqual([
      { id: 1, name: 'West router', template: 'VyOS Router VM', status: 'Stopped' },
    ]);
    expect(searchCanvasNodes(nodes, templates, 'router vm').map(node => node.id)).toEqual([2, 1]);
    expect(searchCanvasNodes(nodes, [], 'VYOS').map(node => node.template)).toEqual(['vyos', 'vyos']);
    expect(searchCanvasNodes(nodes, templates, 'does not exist')).toEqual([]);
  });

  it('centers on the displayed box instead of its top-left corner', () => {
    expect(canvasNodeCenter({ x: -250, y: 620, w: 152, h: 72 })).toEqual({ x: -174, y: 656 });
  });

  it('claims the shortcut only from the focused canvas or pane, with no modal open', () => {
    const canvas = document.createElement('div');
    const pane = document.createElement('div');
    const input = document.createElement('input');
    const editable = document.createElement('div');
    const consoleFrame = document.createElement('iframe');
    const modal = document.createElement('div');
    canvas.tabIndex = 0;
    pane.tabIndex = 0;
    pane.className = 'svelte-flow__pane';
    editable.tabIndex = 0;
    editable.contentEditable = 'true';
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');
    canvas.append(pane, input, editable, consoleFrame);
    document.body.append(canvas);

    function keyOn(target: Element, keys: KeyboardEventInit) {
      let claimed: boolean | undefined;
      target.addEventListener('keydown', event => {
        claimed = isCanvasFindShortcut(event as KeyboardEvent, canvas);
      }, { once: true });
      target.dispatchEvent(new KeyboardEvent('keydown', { key: 'f', ...keys }));
      return claimed;
    }

    canvas.focus();
    expect(keyOn(canvas, { ctrlKey: true })).toBe(true);
    pane.focus();
    expect(keyOn(pane, { metaKey: true })).toBe(true);
    expect(keyOn(pane, { ctrlKey: true, shiftKey: true })).toBe(false);
    expect(keyOn(pane, {})).toBe(false);
    input.focus();
    expect(keyOn(input, { ctrlKey: true })).toBe(false);
    editable.focus();
    expect(keyOn(editable, { metaKey: true })).toBe(false);
    consoleFrame.focus();
    expect(keyOn(consoleFrame, { ctrlKey: true })).toBe(false);
    expect(keyOn(document.body, { ctrlKey: true })).toBe(false);

    document.body.append(modal);
    canvas.focus();
    expect(keyOn(canvas, { ctrlKey: true })).toBe(false);
  });
});
