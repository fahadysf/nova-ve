// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';

const PATCH_PATH = resolve(process.cwd(), '../deploy/guacamole/nova-ve-guac-patch.js');
const PATCH_SOURCE = readFileSync(PATCH_PATH, 'utf8');

function resetPatchGlobals() {
  const win = window as unknown as Record<string, unknown>;
  if (typeof win.__novaVeFontWatch === 'number') {
    window.clearInterval(win.__novaVeFontWatch);
  }
  const obs = win.__novaVeDisconnectObserver as MutationObserver | undefined;
  obs?.disconnect();
  delete win.__novaVeConsolePatched;
  delete win.__novaVeFontWatch;
  delete win.__novaVeDisconnectObserver;
  document.body.innerHTML = '';
}

function mountDisconnectNotification() {
  const wrapper = document.createElement('div');
  wrapper.className = 'notification';
  wrapper.innerHTML = `
    <div class="buttons">
      <button class="home button">Home</button>
      <button class="reconnect button">Reconnect</button>
      <button class="logout button">Logout</button>
    </div>
  `;
  document.body.appendChild(wrapper);
  return wrapper;
}

describe('nova-ve-guac-patch disconnect override (#525)', () => {
  afterEach(() => {
    resetPatchGlobals();
    vi.restoreAllMocks();
  });

  it('replaces Guacamole Home/Reconnect/Logout buttons with nova-ve Reconnect and Close', async () => {
    window.eval(PATCH_SOURCE);
    const notification = mountDisconnectNotification();

    // MutationObserver fires in a microtask.
    await Promise.resolve();

    expect((notification.querySelector('.home.button') as HTMLElement).style.display).toBe('none');
    expect((notification.querySelector('.reconnect.button') as HTMLElement).style.display).toBe('none');
    expect((notification.querySelector('.logout.button') as HTMLElement).style.display).toBe('none');

    const reconnect = notification.querySelector('[data-testid="nova-ve-guac-reconnect"]') as HTMLButtonElement;
    const close = notification.querySelector('[data-testid="nova-ve-guac-close"]') as HTMLButtonElement;
    expect(reconnect?.textContent).toBe('Reconnect');
    expect(close?.textContent).toBe('Close');
  });

  it('posts reconnect and close messages to parent when embedded in an iframe', async () => {
    const postMessage = vi.fn();
    const originalParent = Object.getOwnPropertyDescriptor(window, 'parent');
    Object.defineProperty(window, 'parent', {
      configurable: true,
      value: { postMessage }
    });

    try {
      window.eval(PATCH_SOURCE);
      const notification = mountDisconnectNotification();
      await Promise.resolve();

      (notification.querySelector('[data-testid="nova-ve-guac-reconnect"]') as HTMLButtonElement).click();
      (notification.querySelector('[data-testid="nova-ve-guac-close"]') as HTMLButtonElement).click();

      expect(postMessage).toHaveBeenNthCalledWith(
        1,
        { type: 'nova-ve:console-reconnect' },
        window.location.origin
      );
      expect(postMessage).toHaveBeenNthCalledWith(
        2,
        { type: 'nova-ve:console-close' },
        window.location.origin
      );
    } finally {
      if (originalParent) {
        Object.defineProperty(window, 'parent', originalParent);
      }
    }
  });
});
