// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Node context menu entry points for console snippets (#429):
 *
 * 1. "Run snippet" appears only for a running node with a text console for
 *    that role whose template allows at least one snippet, and dispatches the
 *    node with the console role of the row;
 * 2. a template that allows nothing shows no run action — the canvas never
 *    offers a macro a node cannot run — while a catalog that has not loaded
 *    yet does not hide it (the runner shows what the server decides);
 * 3. "Snippet runs" is always there and names the node.
 */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { writable } from 'svelte/store';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import type { NodeCatalog, NodeCatalogTemplate, NodeData } from '$lib/types';

const apiRequest = vi.fn();

vi.mock('@xyflow/svelte', async () => {
  const SvelteFlow = (await import('./mocks/SvelteFlowMock.svelte')).default;
  const SlotStub = (await import('./mocks/SlotStub.svelte')).default;
  const LeafStub = (await import('./mocks/LeafStub.svelte')).default;

  return {
    SvelteFlow,
    Background: LeafStub,
    MiniMap: LeafStub,
    Panel: SlotStub,
    useSvelteFlow: () => ({
      fitView: vi.fn(async () => {}),
      screenToFlowPosition: vi.fn(() => ({ x: 200, y: 200 })),
      zoomIn: vi.fn(async () => {}),
      zoomOut: vi.fn(async () => {}),
    }),
  };
});

vi.mock('$lib/api', () => ({
  ApiError: class ApiError extends Error {},
  apiRequest: (...args: unknown[]) => apiRequest(...args),
  apiGetData: vi.fn(async () => ({})),
}));

vi.mock('$lib/services/labApi', () => ({
  LayoutConflictError: class LayoutConflictError extends Error {
    serverRevision: number | null = null;
  },
  createLayoutDebouncer: () => ({
    pushNodePosition: vi.fn(),
    pushNetworkPosition: vi.fn(),
    pushViewport: vi.fn(),
    flush: vi.fn(async () => {}),
    flushKeepalive: vi.fn(),
    cancel: vi.fn(),
    pending: vi.fn(() => false),
    pendingPositionIds: vi.fn(() => ({ nodeIds: new Set(), networkIds: new Set() })),
  }),
}));

vi.mock('$lib/services/wsClient', () => ({
  createWsClient: () => ({
    on: vi.fn(),
    connect: vi.fn(),
    close: vi.fn(),
  }),
}));

vi.mock('$lib/stores/labWs', () => ({
  createLabWsStores: () => ({
    liveMacs: writable({}),
    linkStates: writable({}),
    nodeStates: writable({}),
    linkReconciliation: writable({}),
    connected: writable(false),
    onLinkChange: vi.fn(() => vi.fn()),
    nodeRuntime: writable({}),
    onNodeRuntime: vi.fn(() => vi.fn()),
  }),
}));

import TopologyCanvasSnippetHarness from './TopologyCanvasSnippetHarness.svelte';
import { labState } from '$lib/stores/labState';

const LAB = 'lab-snippets';

function catalog(console_snippets?: string[]): NodeCatalog {
  // #429: the payload always carries the allowlist; it is absent only in a
  // response from before the field existed.
  const template: NodeCatalogTemplate = {
    key: 'iosv', type: 'qemu', name: 'IOSv', description: '',
    defaults: {
      type: 'qemu', template: 'iosv', image: 'iosv-15.6', icon_type: 'router', icon: 'Router.png',
      cpu: 1, ram: 1024, ethernet: 1, console_type: 'telnet', delay: 0, cpulimit: 1
    },
    images: [], icon_options: [],
    ...(console_snippets === undefined ? {} : { console_snippets })
  };
  return {
    templates: [template],
    icon_options: ['Router.png'],
    create_fields: [],
    edit_fields: [],
    runtime_editability: { always: [], stopped_only: [], immutable: [] }
  };
}

function makeCanvasNode(overrides: Partial<NodeData> = {}): NodeData {
  return {
    id: 1, name: 'r1', type: 'qemu', template: 'iosv', image: 'iosv-15.6', console: 'telnet',
    status: 2, delay: 0, cpu: 1, ram: 1024, ethernet: 1, left: 100, top: 120, icon: 'Router.png',
    interfaces: [], ...overrides
  };
}

async function renderCanvas(node: NodeData, nodeCatalog: NodeCatalog | 'pending') {
  labState.reset();
  labState.applySnapshot({ nodes: { '1': node }, networks: {}, topology: [], links: [], defaults: { link_style: 'orthogonal' } });
  apiRequest.mockImplementation(async (path: string) => {
    if (path.endsWith('/node-catalog')) {
      return nodeCatalog === 'pending' ? new Promise(() => {}) : { data: nodeCatalog };
    }
    return { data: {} };
  });
  render(TopologyCanvasSnippetHarness, { props: { labId: LAB } });
  if (nodeCatalog !== 'pending') {
    // The gating reads the catalog: wait until it has been adopted.
    await waitFor(() => expect(apiRequest).toHaveBeenCalledWith(`/labs/${LAB}/node-catalog`, expect.anything()));
    for (let i = 0; i < 5; i += 1) await tick();
  }
}

function openNodeMenu() {
  screen.getByTestId('svelte-flow-mock').dispatchEvent(
    new CustomEvent('mock-flow-event', {
      detail: {
        type: 'nodecontextmenu',
        detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu', { clientX: 40, clientY: 40 }) }
      }
    })
  );
}

async function openMenu() {
  openNodeMenu();
  await tick();
}

async function clickRow(testId: string): Promise<string> {
  await fireEvent.click(screen.getByTestId(testId));
  await tick();
  return screen.getByTestId('snippet-events').textContent ?? '';
}

beforeEach(() => {
  apiRequest.mockReset();
});

afterEach(() => {
  labState.reset();
  cleanup();
});

describe('node context menu snippet entries', () => {
  it('offers Run snippet on a running node whose template allows snippets, for the console of that row', async () => {
    await renderCanvas(makeCanvasNode(), catalog(['ios-running-config']));
    await openMenu();

    expect(screen.getByTestId('node-menu-run-snippet')).toHaveTextContent('Run snippet');
    expect(await clickRow('node-menu-run-snippet')).toBe('run-snippet 1 primary');
    // The menu closed on the action.
    expect(screen.queryByTestId('node-menu-run-snippet')).toBeNull();
  });

  it('adds a second row when the secondary console is a text console', async () => {
    await renderCanvas(makeCanvasNode({ secondConsole: 'telnet' }), catalog(['ios-running-config']));
    await openMenu();

    expect(screen.getByTestId('node-menu-run-snippet-secondary')).toHaveTextContent('Run snippet (2nd console)');
    expect(await clickRow('node-menu-run-snippet-secondary')).toBe('run-snippet 1 second');
  });

  it('shows no run action when the template allows nothing', async () => {
    await renderCanvas(makeCanvasNode(), catalog([]));
    await openMenu();

    expect(screen.queryByTestId('node-menu-run-snippet')).toBeNull();
    expect(screen.queryByTestId('node-menu-run-snippet-secondary')).toBeNull();
    // History is independent of what the template allows now.
    expect(screen.getByTestId('node-menu-snippets')).toBeInTheDocument();
  });

  it('does not hide the action while the catalog is still loading', async () => {
    await renderCanvas(makeCanvasNode(), 'pending');
    await openMenu();

    expect(screen.getByTestId('node-menu-run-snippet')).toBeInTheDocument();
  });

  it('needs a running node and a text console for the role', async () => {
    await renderCanvas(makeCanvasNode({ status: 0 }), catalog(['ios-running-config']));
    await openMenu();
    expect(screen.queryByTestId('node-menu-run-snippet')).toBeNull();

    cleanup();
    await renderCanvas(makeCanvasNode({ transientStatus: 'starting' }), catalog(['ios-running-config']));
    await openMenu();
    expect(screen.queryByTestId('node-menu-run-snippet')).toBeNull();

    cleanup();
    // A VNC primary with a telnet secondary: only the secondary can run.
    await renderCanvas(makeCanvasNode({ console: 'vnc', secondConsole: 'telnet' }), catalog(['ios-running-config']));
    await openMenu();
    expect(screen.queryByTestId('node-menu-run-snippet')).toBeNull();
    expect(screen.getByTestId('node-menu-run-snippet-secondary')).toBeInTheDocument();

    cleanup();
    await renderCanvas(makeCanvasNode({ console: 'vnc', secondConsole: 'rdp' }), catalog(['ios-running-config']));
    await openMenu();
    expect(screen.queryByTestId('node-menu-run-snippet')).toBeNull();
    expect(screen.queryByTestId('node-menu-run-snippet-secondary')).toBeNull();
  });

  it('places the history entry after Recordings and hands over the node', async () => {
    await renderCanvas(makeCanvasNode(), catalog([]));
    await openMenu();

    const labels = [...screen.getByRole('menu').querySelectorAll('button')].map((button) => button.textContent?.trim() ?? '');
    const recordings = labels.findIndex((label) => label.startsWith('Recordings'));
    expect(labels[recordings + 1]).toBe('Snippet runs');
    expect(labels[recordings + 2]).toBe('Edit Node');
    expect(await clickRow('node-menu-snippets')).toBe('snippets 1');
  });
});
