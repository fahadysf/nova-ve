// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// Lab editor page tests for the console window chrome (#513):
// maximizing covers the whole window (top bar included), open consoles
// survive zen mode, and the titlebar shows the node's last-polled
// CPU / RAM / disk usage.

import { render, screen, fireEvent, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import LabEditorPage from '../src/routes/labs/[...id]/+page.svelte';
import { ApiError } from '$lib/api';
import { authStore } from '$lib/stores/session';
import { externalConsoleStore } from '$lib/stores/externalConsole';
import { setPagePathname, setPageParams } from './mocks/appStores';

const apiRequest = vi.fn();

vi.mock('$lib/api', () => {
  class ApiError extends Error {
    statusCode: number;
    constructor(message: string, options?: { statusCode?: number }) {
      super(message);
      this.name = 'ApiError';
      this.statusCode = options?.statusCode ?? 0;
    }
  }
  return {
    ApiError,
    apiRequest: (...args: unknown[]) => apiRequest(...args),
    apiGetData: async (...args: unknown[]) => {
      const response = await (apiRequest as (...a: unknown[]) => unknown)(...args);
      return (response as { data: unknown }).data;
    },
  };
});

vi.mock('@xyflow/svelte', async () => {
  const SlotStub = (await import('./mocks/SlotStub.svelte')).default;
  return { SvelteFlowProvider: SlotStub };
});

vi.mock('../src/lib/components/canvas/TopologyCanvas.svelte', async () => {
  const Stub = (await import('./mocks/TopologyCanvasStub.svelte')).default;
  return { default: Stub };
});

const GB = 1024 ** 3;
const META = { id: 'sample.json', name: 'Sample Lab', path: 'sample.json' };
const NODES = {
  '1': {
    id: 1,
    name: 'router-1',
    type: 'qemu',
    status: 2,
    cpu: 1,
    ram: 512,
    console: 'telnet',
    interfaces: [],
    cpu_usage: 21,
    ram_usage: 2.3 * GB,
    disk_usage: 0.6 * GB
  },
  '2': { id: 2, name: 'router-2', type: 'qemu', status: 2, cpu: 1, ram: 512, console: 'telnet', interfaces: [] }
} as const;
type NodeId = keyof typeof NODES;

type Payload = { code: number; status: string; message?: string; data?: unknown };

function labLoadPayloads(): Record<string, Payload> {
  return {
    '/labs/sample.json': { code: 200, status: 'success', data: META },
    '/labs/sample.json/nodes': { code: 200, status: 'success', data: NODES },
    '/labs/sample.json/networks?include_hidden=true': { code: 200, status: 'success', data: {} },
    '/labs/sample.json/topology': { code: 200, status: 'success', data: [] },
    '/labs/sample.json/links': { code: 200, status: 'success', data: [] }
  };
}

function plantNode(node: Record<string, unknown> | undefined) {
  (globalThis as unknown as { __externalConsoleTestNode?: unknown }).__externalConsoleTestNode = node;
}

async function openConsole(nodeId: NodeId) {
  plantNode(NODES[nodeId]);
  await fireEvent.click(screen.getByTestId('canvas-console-button'));
  await screen.findByTitle(`Guacamole console for ${NODES[nodeId].name}`);
}

async function renderPage() {
  render(LabEditorPage);
  await waitFor(() => screen.getByTestId('canvas-console-button'));
}

function workspaceDialog() {
  return screen.getByRole('dialog', { name: 'Console workspace' });
}

describe('console window chrome (#513)', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.document.cookie = 'novaVeConsoleMode=tabbed; path=/';
    authStore.setUser({ username: 'admin', role: 'admin', email: '', name: '' } as never);
    setPagePathname('/labs/sample.json');
    setPageParams({ id: 'sample.json' });
    apiRequest.mockReset();
    apiRequest.mockImplementation(async (path: string) => {
      const payload = labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} };
      if (payload.code >= 400 || payload.status === 'fail') {
        throw new ApiError(payload.message || 'Request failed.', { statusCode: payload.code });
      }
      return payload;
    });
  });

  afterEach(() => {
    plantNode(undefined);
    externalConsoleStore.setMode('off');
  });

  it('maximizing spans the full window instead of leaving top-bar room', async () => {
    await renderPage();
    await openConsole('1');

    await fireEvent.click(screen.getByRole('button', { name: 'Maximize console workspace' }));

    const dialog = workspaceDialog();
    // jsdom viewport 1024×768: full window minus the 8px margin all round.
    expect(dialog.style.left).toBe('8px');
    expect(dialog.style.top).toBe('8px');
    expect(dialog.style.width).toBe('1008px');
    expect(dialog.style.height).toBe('752px');
    expect(dialog.style.display).not.toBe('none');

    // Restoring returns the window to its opening bounds.
    await fireEvent.click(screen.getByRole('button', { name: 'Restore console workspace' }));
    const restored = workspaceDialog();
    expect(restored.style.top).not.toBe('8px');
    expect(Number.parseInt(restored.style.width, 10)).toBeLessThan(1008);
  });

  it('entering zen mode leaves an open console visible and interactive', async () => {
    await renderPage();
    await openConsole('1');

    await fireEvent.click(screen.getByRole('button', { name: 'Enter Zen mode' }));

    // The top bar is collapsed…
    expect(document.querySelector('#lab-editor-top-bar')).toHaveAttribute('hidden');
    // …but the console window stays visible and usable, no hide/inert.
    const dialog = workspaceDialog();
    expect(dialog).not.toHaveAttribute('inert');
    expect(dialog.style.visibility).not.toBe('hidden');
    expect(screen.getByTitle('Guacamole console for router-1')).toBeInTheDocument();
  });

  it('shows the node usage compactly in the titlebar with icons', async () => {
    await renderPage();
    await openConsole('1');

    const stats = await screen.findByTestId('console-usage-stats', {}, { timeout: 3000 });
    expect(stats.textContent).toContain('21%');
    expect(stats.textContent).toContain('2.3 GB');
    expect(stats.textContent).toContain('614.4 MB');
    // Icon + value pairs: three labelled readings.
    expect(stats.querySelectorAll('svg')).toHaveLength(3);
  });

  it('the floating window keeps the same chrome guarantees', async () => {
    window.document.cookie = 'novaVeConsoleMode=floating; path=/';
    await renderPage();
    await openConsole('1');

    await fireEvent.click(screen.getByRole('button', { name: 'Enter Zen mode' }));

    const dialog = screen.getByRole('dialog', { name: 'Console window for router-1' });
    expect(dialog).not.toHaveAttribute('inert');
    expect(dialog.style.visibility).not.toBe('hidden');

    // Floating maximize also covers the whole window (#513).
    await fireEvent.click(screen.getByRole('button', { name: 'Maximize router-1 console' }));
    expect(dialog.style.top).toBe('8px');
    expect(dialog.style.height).toBe('752px');
    expect(await screen.findByTestId('console-usage-stats')).toBeInTheDocument();
  });
  it('pops the console out into a separate browser tab (#514)', async () => {
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null);
    try {
      await renderPage();
      await openConsole('1');

      await fireEvent.click(screen.getByRole('button', { name: 'Open console in a new tab' }));

      expect(openSpy).toHaveBeenCalledTimes(1);
      const [url, target, features] = openSpy.mock.calls[0];
      // The launcher endpoint mints a fresh session for the new tab.
      expect(String(url)).toMatch(/^\/api\/labs\/sample\.json\/nodes\/1\/html5\?ts=\d+&/);
      expect(target).toBe('_blank');
      expect(features).toContain('noopener');
      // The embedded console is untouched.
      expect(screen.getByTitle('Guacamole console for router-1')).toBeInTheDocument();
    } finally {
      openSpy.mockRestore();
    }
  });

  it('the floating window carries the same pop-out control (#514)', async () => {
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null);
    try {
      window.document.cookie = 'novaVeConsoleMode=floating; path=/';
      await renderPage();
      await openConsole('1');

      await fireEvent.click(screen.getByRole('button', { name: 'Open router-1 console in a new tab' }));

      expect(openSpy).toHaveBeenCalledTimes(1);
      expect(String(openSpy.mock.calls[0][0])).toMatch(/^\/api\/labs\/sample\.json\/nodes\/1\/html5\?/);
      expect(screen.getByTitle('Guacamole console for router-1')).toBeInTheDocument();
    } finally {
      openSpy.mockRestore();
    }
  });

  it('reloads or closes a console tab when its iframe posts nova-ve reconnect/close messages (#525)', async () => {
    await renderPage();
    await openConsole('1');

    const iframe = screen.getByTitle('Guacamole console for router-1') as HTMLIFrameElement;
    const initialSrc = iframe.getAttribute('src');
    expect(initialSrc).toMatch(/^\/api\/labs\/sample\.json\/nodes\/1\/html5\?/);

    // Cross-origin messages are ignored.
    window.dispatchEvent(
      new MessageEvent('message', {
        origin: 'https://evil.example',
        source: iframe.contentWindow,
        data: { type: 'nova-ve:console-close' }
      })
    );
    expect(screen.getByTitle('Guacamole console for router-1')).toBeInTheDocument();

    // Same-origin reconnect message reloads the iframe with a fresh launcher URL.
    window.dispatchEvent(
      new MessageEvent('message', {
        origin: window.location.origin,
        source: iframe.contentWindow,
        data: { type: 'nova-ve:console-reconnect' }
      })
    );
    await waitFor(() => {
      const nextSrc = screen.getByTitle('Guacamole console for router-1').getAttribute('src');
      expect(nextSrc).toMatch(/^\/api\/labs\/sample\.json\/nodes\/1\/html5\?/);
      expect(nextSrc).not.toBe(initialSrc);
    });

    // Same-origin close message closes the console tab.
    const reloadedIframe = screen.getByTitle('Guacamole console for router-1') as HTMLIFrameElement;
    window.dispatchEvent(
      new MessageEvent('message', {
        origin: window.location.origin,
        source: reloadedIframe.contentWindow,
        data: { type: 'nova-ve:console-close' }
      })
    );
    await waitFor(() => {
      expect(screen.queryByTitle('Guacamole console for router-1')).not.toBeInTheDocument();
    });
  });
});
