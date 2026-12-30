// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { get, writable } from 'svelte/store';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { DragEndpoint, InterfaceEndpoint, NetworkEndpoint, NodeSlotEndpoint } from '$lib/stores/dragLink';
import { dragLinkStore } from '$lib/stores/dragLink';
import { selectedPortInfoStore } from '$lib/stores/portInfo';
import type { Link, NetworkData, NodeCatalog, NodeData, TemplateCapabilities } from '$lib/types';

const { flowPositionCalls } = vi.hoisted(() => ({
  flowPositionCalls: [] as Array<{ point: { x: number; y: number }; options: unknown }>,
}));

vi.mock('@xyflow/svelte', async () => {
  const SvelteFlow = (await import('./mocks/SvelteFlowMock.svelte')).default;
  const SlotStub = (await import('./mocks/SlotStub.svelte')).default;
  const LeafStub = (await import('./mocks/LeafStub.svelte')).default;

  return {
    Handle: LeafStub,
    Position: { Left: 'left', Right: 'right' },
    SvelteFlow,
    Background: LeafStub,
    MiniMap: LeafStub,
    Panel: SlotStub,
    useStore: () => ({ viewport: writable({ x: 0, y: 0, zoom: 1 }) }),
    useSvelteFlow: () => ({
      fitView: vi.fn(async () => {}),
      screenToFlowPosition: vi.fn((point: { x: number; y: number }, options?: unknown) => {
        flowPositionCalls.push({ point, options });
        return { x: 200, y: 200 };
      }),
      zoomIn: vi.fn(async () => {}),
      zoomOut: vi.fn(async () => {}),
    }),
  };
});

vi.mock('$lib/api', async (importOriginal) => {
  const original = await importOriginal<typeof import('$lib/api')>();
  const emptyCatalog: NodeCatalog = {
    templates: [],
    icon_options: [],
    create_fields: [],
    edit_fields: [],
    runtime_editability: { always: [], stopped_only: [], immutable: [] },
  };

  return {
    ...original,
    ApiError: class ApiError extends Error {},
    apiRequest: vi.fn(async (path: string) => {
      if (path.endsWith('/node-catalog')) {
        return { data: emptyCatalog };
      }
      return { data: {} };
    }),
  };
});

const { debouncerMocks } = vi.hoisted(() => ({
  debouncerMocks: [] as Array<{
    pushNodePosition: ReturnType<typeof vi.fn>;
    pushNetworkPosition: ReturnType<typeof vi.fn>;
    pushViewport: ReturnType<typeof vi.fn>;
    setTimerPaused: ReturnType<typeof vi.fn>;
    flush: ReturnType<typeof vi.fn>;
    flushKeepalive: ReturnType<typeof vi.fn>;
    cancel: ReturnType<typeof vi.fn>;
    pending: ReturnType<typeof vi.fn>;
    pendingPositionIds: ReturnType<typeof vi.fn>;
  }>,
}));

vi.mock('$lib/services/labApi', () => ({
  LayoutConflictError: class LayoutConflictError extends Error {
    serverRevision: number | null = null;
  },
  createLayoutDebouncer: () => {
    const mock = {
      pushNodePosition: vi.fn(),
      pushNetworkPosition: vi.fn(),
      pushViewport: vi.fn(),
      setTimerPaused: vi.fn(),
      flush: vi.fn(async () => {}),
      flushKeepalive: vi.fn(),
      cancel: vi.fn(),
      pending: vi.fn(() => false),
      pendingPositionIds: vi.fn(() => ({ nodeIds: new Set(), networkIds: new Set() })),
    };
    debouncerMocks.push(mock);
    return mock;
  },
}));

const { wsHandlers } = vi.hoisted(() => ({
  wsHandlers: new Map<string, Set<(message: { type: string }) => void>>(),
}));

vi.mock('$lib/services/wsClient', () => ({
  createWsClient: () => ({
    on: vi.fn((type: string, handler: (message: { type: string }) => void) => {
      let handlers = wsHandlers.get(type);
      if (!handlers) {
        handlers = new Set();
        wsHandlers.set(type, handlers);
      }
      handlers.add(handler);
      return () => handlers.delete(handler);
    }),
    connect: vi.fn(),
    close: vi.fn(),
  }),
}));

// #436: the cluster runtime feed mock keeps the onNodeRuntime listener so
// tests can drive node_runtime events into the canvas (Start All progress).
const { nodeRuntimeListeners } = vi.hoisted(() => ({
  nodeRuntimeListeners: new Set<(event: { node_id: number; host_id?: string | null; state: string; message?: string | null }) => void>(),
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
    onNodeRuntime: vi.fn((cb: (event: never) => void) => {
      nodeRuntimeListeners.add(cb as never);
      return () => nodeRuntimeListeners.delete(cb as never);
    }),
  }),
}));

import TopologyCanvas from '$lib/components/canvas/TopologyCanvas.svelte';
import CustomNode from '$lib/components/canvas/CustomNode.svelte';
import TopologyCanvasConsoleHarness from './TopologyCanvasConsoleHarness.svelte';
import CanvasChangedHarness from './mocks/CanvasChangedHarness.svelte';
import { apiRequest } from '$lib/api';
import { infoPanels } from '$lib/stores/infoPanels';
import { labState } from '$lib/stores/labState';
import { collapseCol, collapseCols, flushCollapse, setCollapseTarget } from '$lib/stores/nodeCollapse';
import { canvasPrefs } from '$lib/stores/canvasPrefs';
import { toastStore } from '$lib/stores/toasts';
import { appearance } from '$lib/stores/appearance';
import { tick } from 'svelte';
import type { Edge, Node } from '@xyflow/svelte';
import { makeCanvasProjectionFixture, summarizeCanvasProjection } from './fixtures/canvasProjection';
import canvasProjectionGolden from './fixtures/canvasProjection.golden.json';

function makeNode(
  id: number,
  name: string,
  status: 0 | 2,
  capabilities: TemplateCapabilities,
  interfaceCount = 1
): NodeData {
  return {
    id,
    name,
    type: 'qemu',
    template: 'vyos',
    image: 'vyos-1.4',
    console: 'telnet',
    status,
    delay: 0,
    cpu: 1,
    ram: 1024,
    ethernet: 4,
    left: 100 * id,
    top: 120,
    icon: 'Router.png',
    interfaces: Array.from({ length: interfaceCount }, (_, index) => ({
      index,
      name: `eth${index}`,
      network_id: 0,
      planned_mac: null,
      port_position: { side: 'right', offset: 0.25 + index * 0.25 },
    })),
    capabilities,
  };
}

function makeNetwork(id: number, name: string): NetworkData {
  return {
    id,
    name,
    type: 'bridge',
    left: 360,
    top: 120,
    icon: 'Cloud.png',
    visibility: true,
    count: 0,
    width: 110,
  };
}

function interfaceEndpoint(nodeId: number, interfaceName: string, interfaceIndex = 0): InterfaceEndpoint {
  return {
    kind: 'interface',
    nodeId,
    interfaceIndex,
    interfaceName,
    port: { side: 'right', offset: 0.5 },
  };
}

function networkEndpoint(networkId: number, networkName: string): NetworkEndpoint {
  return {
    kind: 'network',
    networkId,
    networkName,
    side: 'left',
    offset: 0.5,
  };
}

function nodeSlotEndpoint(nodeId: number, nodeName: string): NodeSlotEndpoint {
  return {
    kind: 'node-slot',
    nodeId,
    nodeName,
    port: { side: 'right', offset: 0.5 },
  };
}

// #245: the canvas no longer takes lab-state props — it renders the shared
// labState store. Seed the store before each mount.
function renderCanvas(
  nodes: Record<string, NodeData>,
  networks: Record<string, NetworkData> = {},
  links: Link[] = []
) {
  labState.reset();
  labState.applySnapshot({
    nodes,
    networks,
    topology: [],
    links,
    defaults: { link_style: 'orthogonal' },
  });
  return render(TopologyCanvas, {
    props: {
      labId: 'lab-hotplug',
      consoleSelectorWindows: [],
      consoleMinimizedWindows: [],
    },
  });
}

function emitWs(type: string) {
  for (const handler of wsHandlers.get(type) ?? []) handler({ type });
}

function makeSharingNetwork(overrides: Partial<NetworkData> = {}): NetworkData {
  return {
    id: 7, name: 'core', type: 'linux_bridge', left: 100, top: 100, icon: '',
    visibility: true, count: 0, config: {}, ...overrides,
  };
}

async function openNetworkMenu() {
  await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
    detail: {
      type: 'nodecontextmenu',
      detail: { node: { id: 'network7' }, event: new MouseEvent('contextmenu') },
    },
  }));
}

async function openPaneMenu(point = { x: 321, y: 213 }) {
  await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
    detail: {
      type: 'panecontextmenu',
      detail: {
        event: new MouseEvent('contextmenu', { clientX: point.x, clientY: point.y, bubbles: true }),
      },
    },
  }));
}

it('opens the add-to-canvas menu on empty-pane right-click and converts with grid snap (#733)', async () => {
  renderCanvas({});
  await openPaneMenu();

  expect(screen.getByText('Add to canvas')).toBeTruthy();
  expect(screen.getByTestId('pane-menu-add-node')).toBeTruthy();
  expect(screen.getByTestId('pane-menu-add-network-linux_bridge')).toBeTruthy();
  expect(screen.getByTestId('pane-menu-add-network-nat_cloud')).toBeTruthy();
  expect(screen.queryByTestId('edge-menu-link-settings')).toBeNull();
  expect(flowPositionCalls).toContainEqual({
    point: { x: 321, y: 213 },
    options: { snapToGrid: true },
  });
});

it('adds a node at the right-clicked point from the pane menu (#733)', async () => {
  renderCanvas({});
  await openPaneMenu();
  await fireEvent.click(screen.getByTestId('pane-menu-add-node'));

  expect(screen.getByRole('dialog', { name: 'Add node' })).toBeVisible();
  expect(screen.queryByTestId('pane-menu-add-node')).toBeNull();
});

it('adds a network at the right-clicked point from the pane menu (#733)', async () => {
  renderCanvas({});
  await openPaneMenu();
  await fireEvent.click(screen.getByTestId('pane-menu-add-network-linux_bridge'));
  expect(screen.getByTestId('network-config-modal')).toBeVisible();

  await fireEvent.input(screen.getByTestId('network-name-input'), { target: { value: 'pane-net' } });
  vi.mocked(apiRequest).mockResolvedValueOnce({
    network: makeSharingNetwork({ name: 'pane-net', left: 200, top: 200 }), revision: 7,
  } as never);
  await fireEvent.click(screen.getByTestId('network-confirm-button'));

  await waitFor(() => expect(screen.queryByTestId('network-config-modal')).toBeNull());
  const createCall = vi.mocked(apiRequest).mock.calls.find(
    ([path, options]) => String(path).includes('/networks') && options?.method === 'POST',
  );
  expect(createCall?.[1]?.body).toMatchObject({ left: 200, top: 200 });
});

it('ignores pane right-clicks that land on a node, leaving its menu intact (#733)', async () => {
  renderCanvas({});
  const nodeEl = document.createElement('div');
  nodeEl.className = 'svelte-flow__node';
  const inner = document.createElement('span');
  nodeEl.appendChild(inner);
  document.body.appendChild(nodeEl);
  try {
    const event = new MouseEvent('contextmenu', { clientX: 10, clientY: 10, bubbles: true });
    Object.defineProperty(event, 'target', { value: inner });
    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: { type: 'panecontextmenu', detail: { event } },
    }));

    expect(screen.queryByTestId('pane-menu-add-node')).toBeNull();
    expect(screen.queryByRole('menu')).toBeNull();
  } finally {
    nodeEl.remove();
  }
});

function driveConfirm(source: DragEndpoint, target: DragEndpoint) {
  dragLinkStore.start({ source, pointer: { x: 24, y: 24 } });
  dragLinkStore.move({ pointer: { x: 80, y: 80 } });
  dragLinkStore.move({ pointer: { x: 140, y: 120 }, target, nearTarget: true });
  dragLinkStore.release({ pointer: { x: 140, y: 120 }, targetReachable: true });
}

afterEach(() => {
  flowPositionCalls.length = 0;
  dragLinkStore.cancel();
  selectedPortInfoStore.set(null);
  labState.reset();
  wsHandlers.clear();
  nodeRuntimeListeners.clear();
  canvasPrefs.setHostBadges(false);
  cleanup();
});

it('keeps the flow projection when only the lab revision changes', async () => {
  const node = makeNode(1, 'fixture-router', 0, { hotplug: true, max_nics: 8, machine: 'q35' });
  renderCanvas({ '1': node }, {});
  const flow = screen.getByTestId('svelte-flow-mock');
  await tick();
  await tick();
  const initialNodes = flow.getAttribute('data-node-publications');
  const initialEdges = flow.getAttribute('data-edge-publications');

  labState.setRevision(123);
  await tick();
  expect(flow.getAttribute('data-node-publications')).toBe(initialNodes);
  expect(flow.getAttribute('data-edge-publications')).toBe(initialEdges);

  labState.applyDragStop('node', 1, node.left + 10, node.top + 10);
  await tick();
  expect(Number(flow.getAttribute('data-node-publications'))).toBeGreaterThan(Number(initialNodes));
});

it('projects the latest topology after an unchanged drag ends', async () => {
  const capabilities = { hotplug: true, max_nics: 8, machine: 'q35' };
  const node = makeNode(1, 'fixture-router', 0, capabilities);
  renderCanvas({ '1': node }, {});
  const flow = screen.getByTestId('svelte-flow-mock');
  await tick();
  await tick();
  const start = flow.getAttribute('data-node-publications');
  await fireEvent(flow, new CustomEvent('mock-flow-event', {
    detail: { type: 'nodedragstart', detail: {} },
  }));

  labState.upsertNode(2, makeNode(2, 'remote-router', 0, capabilities));
  await tick();
  expect(flow.getAttribute('data-node-publications')).toBe(start);

  await fireEvent(flow, new CustomEvent('mock-flow-event', {
    detail: {
      type: 'nodedragstop',
      detail: { targetNode: { id: 'node1', position: { x: node.left, y: node.top } } },
    },
  }));
  expect(JSON.parse(flow.getAttribute('data-flow-nodes') ?? '[]').map((entry: { id: string }) => entry.id))
    .toContain('node2');
  expect(Number(flow.getAttribute('data-node-publications'))).toBe(Number(start) + 1);
});

it.each(['node_catalog_updated', '__open'])(
  '%s refreshes only the node catalog',
  async (eventType) => {
    const snapshotNeeded = vi.fn();
    render(CanvasChangedHarness, {
      props: { labId: 'lab-hotplug', snapshotNeeded },
    });
    const apiMock = vi.mocked(apiRequest);
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(
      '/labs/lab-hotplug/node-catalog',
      expect.anything(),
    ));
    apiMock.mockClear();

    emitWs(eventType);

    await waitFor(() => expect(apiMock).toHaveBeenCalledTimes(1));
    expect(apiMock).toHaveBeenCalledWith('/labs/lab-hotplug/node-catalog', {
      suppressToast: true,
    });
    expect(snapshotNeeded).not.toHaveBeenCalled();
  },
);

describe('TopologyCanvas lab controls', () => {
  const capabilities = { hotplug: true, max_nics: 8, machine: 'q35' };
  const catalogPath = '/labs/lab-hotplug/node-catalog';
  const nodesPath = '/labs/lab-hotplug/nodes';
  const apiMock = vi.mocked(apiRequest);

  beforeEach(() => {
    apiMock.mockClear();
  });

  it('starts eligible nodes, blocks duplicate requests, and preserves success on partial failure', async () => {
    const first = makeNode(1, 'edge-a', 0, capabilities);
    const second = makeNode(2, 'edge-b', 0, capabilities);
    const transitioning: NodeData = {
      ...makeNode(4, 'edge-d', 0, capabilities),
      transientStatus: 'starting',
    };
    renderCanvas({
      '1': first,
      '2': second,
      '3': makeNode(3, 'edge-c', 2, capabilities),
      '4': transitioning,
    }, { '9': makeNetwork(9, 'bridge-a') });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    const start = screen.getByRole('button', { name: 'Start all nodes' });
    const stop = screen.getByRole('button', { name: 'Stop all nodes' });
    let finishFirst!: () => void;
    const firstStarted = new Promise<void>((resolve) => { finishFirst = resolve; });
    apiMock
      .mockImplementationOnce(async () => {
        await firstStarted;
        return { code: 200, status: 'success', message: '', data: {} };
      })
      .mockResolvedValueOnce({
        code: 200,
        status: 'success',
        message: '',
        data: { ...first, status: 2 },
      })
      .mockRejectedValueOnce(new Error('Image unavailable.'));

    try {
      expect(screen.getByRole('button', { name: 'Restart all nodes' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Open all consoles' })).toBeDisabled();
      await fireEvent.click(start);
      expect(start).toBeDisabled();
      expect(stop).toBeDisabled();
      expect(screen.getByRole('status')).toHaveTextContent('Starting nodes (0/2)');
      expect(get(labState).nodes['1'].transientStatus).toBe('starting');
      await fireEvent.click(start);
      expect(apiMock.mock.calls.map(([path]) => path)).toEqual([catalogPath, `${nodesPath}/1/start`]);

      // A status response still has the old coordinates if the layout save
      // is pending when the bulk run finishes.
      labState.upsertNode(first.id, { ...get(labState).nodes['1'], left: 432 });
      finishFirst();
      await waitFor(() => expect(toast).toHaveBeenCalledWith(
        'Started 1 node. Failed to start edge-b. Image unavailable.', 'error',
      ));
      expect(apiMock.mock.calls.map(([path]) => path)).toEqual([
        catalogPath, `${nodesPath}/1/start`, `${nodesPath}/1`, `${nodesPath}/2/start`,
      ]);
      expect(get(labState).nodes['1']).toMatchObject({ status: 2, left: 432 });
      expect(get(labState).nodes['2'].transientStatus).toBeUndefined();
      expect(get(labState).nodes['4'].transientStatus).toBe('starting');
      expect(start).toBeEnabled();
      expect(stop).toBeEnabled();
    } finally {
      finishFirst();
      toast.mockRestore();
    }
  });

  it('stops running nodes and disables stop when they have all settled', async () => {
    const node = makeNode(1, 'edge-a', 2, capabilities);
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    apiMock.mockResolvedValueOnce({ code: 200, status: 'success', message: '', data: {} });
    apiMock.mockResolvedValueOnce({ code: 200, status: 'success', message: '', data: { ...node, status: 0 } });
    try {
      const start = screen.getByRole('button', { name: 'Start all nodes' });
      const stop = screen.getByRole('button', { name: 'Stop all nodes' });
      expect(start).toBeDisabled();
      await fireEvent.click(stop);
      await waitFor(() => expect(toast).toHaveBeenCalledWith('Stopped 1 node.', 'success'));
      expect(apiMock.mock.calls.map(([path]) => path)).toEqual([
        catalogPath, `${nodesPath}/1/stop`, `${nodesPath}/1`,
      ]);
      expect(stop).toBeDisabled();
      expect(start).toBeEnabled();
    } finally {
      toast.mockRestore();
    }
  });

  it('asks before wiping a node from the context menu and sends nothing on cancel (#522)', async () => {
    const node = makeNode(1, 'edge-a', 2, capabilities);
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: {
        type: 'nodecontextmenu',
        detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') },
      },
    }));
    await fireEvent.click(within(screen.getByRole('menu')).getByRole('button', { name: 'Wipe' }));

    expect(screen.getByTestId('node-wipe-confirm-dialog')).toBeTruthy();
    expect(screen.getByText('Wipe node "edge-a"?')).toBeTruthy();
    expect(
      screen.getByText(/Its guest disks and saved configuration will be discarded\./)
    ).toBeTruthy();
    expect(
      screen.getByText(/Platform-held configuration backups \(IOL snapshots and disk configuration backups\) are kept\./)
    ).toBeTruthy();
    expect(apiMock.mock.calls.filter(([path]) => path === `${nodesPath}/1/wipe`)).toHaveLength(0);

    await fireEvent.keyDown(screen.getByTestId('node-wipe-confirm-dialog'), { key: 'Escape' });

    expect(screen.queryByTestId('node-wipe-confirm-dialog')).toBeNull();
    expect(apiMock.mock.calls.filter(([path]) => path === `${nodesPath}/1/wipe`)).toHaveLength(0);

    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: {
        type: 'nodecontextmenu',
        detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') },
      },
    }));
    await fireEvent.click(within(screen.getByRole('menu')).getByRole('button', { name: 'Wipe' }));
    await fireEvent.click(screen.getByTestId('node-wipe-confirm-cancel'));

    expect(screen.queryByTestId('node-wipe-confirm-dialog')).toBeNull();
    expect(apiMock.mock.calls.filter(([path]) => path === `${nodesPath}/1/wipe`)).toHaveLength(0);
    expect(get(labState).nodes['1']).toMatchObject({ status: 2 });
  });

  it('sends exactly one wipe request after confirmation and closes the dialog (#522)', async () => {
    const node = makeNode(1, 'edge-a', 2, capabilities);
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    apiMock.mockResolvedValueOnce({ code: 200, status: 'success', message: '', data: {} });
    apiMock.mockResolvedValueOnce({
      code: 200,
      status: 'success',
      message: '',
      data: { '1': { ...node, status: 0 } },
    });

    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: {
        type: 'nodecontextmenu',
        detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') },
      },
    }));
    await fireEvent.click(within(screen.getByRole('menu')).getByRole('button', { name: 'Wipe' }));
    expect(apiMock.mock.calls.filter(([path]) => path === `${nodesPath}/1/wipe`)).toHaveLength(0);

    await fireEvent.click(screen.getByTestId('node-wipe-confirm-confirm'));

    await waitFor(() => expect(screen.queryByTestId('node-wipe-confirm-dialog')).toBeNull());
    expect(apiMock.mock.calls.filter(([path]) => path === `${nodesPath}/1/wipe`)).toHaveLength(1);
    expect(get(labState).nodes['1']).toMatchObject({ status: 0 });
  });

  it('sends only one wipe request on a double confirm while busy (#522)', async () => {
    const node = makeNode(1, 'edge-a', 2, capabilities);
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    let finishWipe!: () => void;
    const wipePending = new Promise<void>((resolve) => {
      finishWipe = resolve;
    });
    apiMock.mockImplementationOnce(async () => {
      await wipePending;
      return { code: 200, status: 'success', message: '', data: {} };
    });
    apiMock.mockResolvedValueOnce({
      code: 200,
      status: 'success',
      message: '',
      data: { '1': { ...node, status: 0 } },
    });

    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: {
        type: 'nodecontextmenu',
        detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') },
      },
    }));
    await fireEvent.click(within(screen.getByRole('menu')).getByRole('button', { name: 'Wipe' }));
    const confirm = screen.getByTestId('node-wipe-confirm-confirm');
    await fireEvent.click(confirm);
    await fireEvent.click(confirm);
    expect(apiMock.mock.calls.filter(([path]) => path === `${nodesPath}/1/wipe`)).toHaveLength(1);

    finishWipe();
    await waitFor(() => expect(screen.queryByTestId('node-wipe-confirm-dialog')).toBeNull());
    expect(apiMock.mock.calls.filter(([path]) => path === `${nodesPath}/1/wipe`)).toHaveLength(1);
    expect(get(labState).nodes['1']).toMatchObject({ status: 0 });
  });

  it('keeps the wipe dialog open when the wipe never settles, so it can be cancelled (#522)', async () => {
    const node = makeNode(1, 'edge-a', 2, capabilities);
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    vi.useFakeTimers();
    try {
      apiMock.mockResolvedValueOnce({ code: 200, status: 'success', message: '', data: {} });
      for (let poll = 0; poll < 5; poll += 1) {
        apiMock.mockResolvedValueOnce({ code: 200, status: 'success', message: '', data: { '1': node } });
      }

      await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
        detail: {
          type: 'nodecontextmenu',
          detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') },
        },
      }));
      await fireEvent.click(within(screen.getByRole('menu')).getByRole('button', { name: 'Wipe' }));
      await fireEvent.click(screen.getByTestId('node-wipe-confirm-confirm'));
      await vi.advanceTimersByTimeAsync(4000);

      expect(apiMock.mock.calls.filter(([path]) => path === `${nodesPath}/1/wipe`)).toHaveLength(1);
      expect(screen.getByTestId('node-wipe-confirm-dialog')).toBeTruthy();

      await fireEvent.click(screen.getByTestId('node-wipe-confirm-cancel'));
      expect(screen.queryByTestId('node-wipe-confirm-dialog')).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('reports an accepted lifecycle request that never reaches its requested state', async () => {
    const node = makeNode(1, 'edge-a', 0, capabilities);
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    vi.useFakeTimers();
    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    apiMock.mockResolvedValueOnce({ code: 200, status: 'success', message: '', data: {} });
    for (let poll = 0; poll < 5; poll += 1) {
      apiMock.mockResolvedValueOnce({ code: 200, status: 'success', message: '', data: node });
    }
    try {
      const start = screen.getByRole('button', { name: 'Start all nodes' });
      await fireEvent.click(start);
      await vi.advanceTimersByTimeAsync(4000);
      expect(get(labState).nodes['1']).toMatchObject({ status: 0 });
      expect(get(labState).nodes['1'].transientStatus).toBeUndefined();
      expect(toast).toHaveBeenCalledWith(
        'Started 0 nodes. Failed to start edge-a. Node did not reach the requested state.', 'error',
      );
      expect(start).toBeEnabled();
    } finally {
      toast.mockRestore();
      vi.useRealTimers();
    }
  });

  it('does not settle a start while the controller reports unknown or reserved (#436 F12)', async () => {
    const node = makeNode(1, 'edge-a', 0, capabilities);
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    vi.useFakeTimers();
    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    apiMock.mockResolvedValueOnce({ code: 200, status: 'success', message: '', data: {} });
    // `status` stays 2 (last known) while the truth is `unknown`.
    for (let poll = 0; poll < 5; poll += 1) {
      apiMock.mockResolvedValueOnce({
        code: 200, status: 'success', message: '',
        data: { ...node, status: 2, runtime_state: 'unknown', assigned_host_id: 'host-b', assigned_host_name: 'Host B' },
      });
    }
    try {
      await fireEvent.click(screen.getByRole('button', { name: 'Start all nodes' }));
      await vi.advanceTimersByTimeAsync(4000);
      expect(toast).toHaveBeenCalledWith(
        'Started 0 nodes. Failed to start edge-a. Node did not reach the requested state.', 'error',
      );
      // The refreshed placement and runtime truth were adopted, not dropped.
      expect(get(labState).nodes['1']).toMatchObject({
        runtime_state: 'unknown', assigned_host_id: 'host-b', assigned_host_name: 'Host B',
      });
    } finally {
      toast.mockRestore();
      vi.useRealTimers();
    }
  });

  it('copies the placement and runtime state of a settled bulk start (#436 F12)', async () => {
    const node = makeNode(1, 'edge-a', 0, capabilities);
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    apiMock.mockResolvedValueOnce({ code: 200, status: 'success', message: '', data: {} });
    apiMock.mockResolvedValueOnce({
      code: 200, status: 'success', message: '',
      data: {
        ...node, status: 2, runtime_state: 'running',
        assigned_host_id: 'host-b', assigned_host_name: 'Host B', data_host_id: 'host-b',
      },
    });
    try {
      await fireEvent.click(screen.getByRole('button', { name: 'Start all nodes' }));
      await waitFor(() => expect(toast).toHaveBeenCalledWith('Started 1 node.', 'success'));
      expect(get(labState).nodes['1']).toMatchObject({
        status: 2, runtime_state: 'running', assigned_host_id: 'host-b',
        assigned_host_name: 'Host B', data_host_id: 'host-b',
      });
    } finally {
      toast.mockRestore();
    }
  });

  // ── #436: cluster runtime surfaces ────────────────────────────────────

  function emitNodeRuntime(event: {
    node_id: number;
    host_id?: string | null;
    state: string;
    message?: string | null;
  }) {
    for (const listener of nodeRuntimeListeners) listener(event);
  }

  function flowHosts(): Array<{ id: string; host: string | null }> {
    return JSON.parse(
      screen.getByTestId('svelte-flow-mock').getAttribute('data-flow-hosts') ?? '[]'
    );
  }

  it('stays free of cluster chrome on standalone labs (no toggle, no badges)', async () => {
    renderCanvas({ '1': makeNode(1, 'edge-a', 0, capabilities) });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    expect(screen.queryByTestId('host-badges-toggle')).toBeNull();
    expect(flowHosts()).toEqual([{ id: 'node1', host: null }]);
  });

  it('shows host badges only after the opt-in toggle, with resolved names', async () => {
    const node = {
      ...makeNode(1, 'edge-a', 0, capabilities),
      assigned_host_id: 'host-b',
      assigned_host_name: 'Host B',
    };
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    const toggle = screen.getByTestId('host-badges-toggle');
    expect(toggle).toHaveAttribute('aria-pressed', 'false');
    expect(flowHosts()).toEqual([{ id: 'node1', host: null }]);

    await fireEvent.click(toggle);
    expect(flowHosts()).toEqual([{ id: 'node1', host: 'Host B' }]);
    expect(toggle).toHaveAttribute('aria-pressed', 'true');

    await fireEvent.click(toggle);
    expect(flowHosts()).toEqual([{ id: 'node1', host: null }]);
  });

  it('resolves host badges through the name cache, falling back to the raw id', async () => {
    // No assigned_host_name: the placement-name cache (empty here — the
    // probe fails offline in jsdom) must yield the raw host id.
    const node = { ...makeNode(1, 'edge-a', 0, capabilities), assigned_host_id: 'host-9' };
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));
    await fireEvent.click(screen.getByTestId('host-badges-toggle'));
    expect(flowHosts()).toEqual([{ id: 'node1', host: 'host-9' }]);
  });

  it('re-snapshots (throttled) when node_runtime cluster events arrive', async () => {
    vi.useFakeTimers();
    try {
      labState.reset();
      labState.applySnapshot({
        nodes: { '1': makeNode(1, 'edge-a', 0, capabilities) },
        networks: {},
        topology: [],
        links: [],
        defaults: { link_style: 'orthogonal' },
      });
      let snapshots = 0;
      render(CanvasChangedHarness, {
        props: { labId: 'lab-hotplug', snapshotNeeded: () => { snapshots += 1; } },
      });

      // A burst of placement transitions coalesces into one re-snapshot.
      emitNodeRuntime({ node_id: 1, host_id: 'host-b', state: 'reserved', message: 'Assigned to Host B.' });
      emitNodeRuntime({ node_id: 1, host_id: 'host-b', state: 'running' });
      expect(snapshots).toBe(0);
      await vi.advanceTimersByTimeAsync(260);
      expect(snapshots).toBe(1);

      emitNodeRuntime({ node_id: 1, state: 'stopped' });
      await vi.advanceTimersByTimeAsync(260);
      expect(snapshots).toBe(2);
    } finally {
      vi.useRealTimers();
      cleanup();
    }
  });

  it('Start All reports each device host from read model and runtime events, and retries a failed device individually', async () => {
    // Node 1 carries its placement in the node read model; node 2 is placed
    // live by the controller, whose node_runtime event reports the host.
    const first = {
      ...makeNode(1, 'edge-a', 0, capabilities),
      assigned_host_id: 'host-a',
      assigned_host_name: 'Host A',
    };
    const second = makeNode(2, 'edge-b', 0, capabilities);
    renderCanvas({ '1': first, '2': second });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    let finishFirst!: () => void;
    const firstStarted = new Promise<void>((resolve) => { finishFirst = resolve; });
    apiMock
      .mockImplementationOnce(async () => {
        await firstStarted;
        return { code: 200, status: 'success', message: '', data: {} };
      })
      .mockResolvedValueOnce({ code: 200, status: 'success', message: '', data: { ...first, status: 2 } })
      .mockRejectedValueOnce(new Error('Image unavailable.'))
      // Retry of the failed device: start + non-bulk full-node-list poll.
      .mockResolvedValueOnce({ code: 200, status: 'success', message: '', data: {} })
      .mockResolvedValueOnce({
        code: 200, status: 'success', message: '',
        data: { '1': { ...first, status: 2 }, '2': { ...second, status: 2 } },
      });

    try {
      const start = screen.getByRole('button', { name: 'Start all nodes' });
      await fireEvent.click(start);
      expect(screen.getByRole('status')).toHaveTextContent('Starting nodes (0/2)');
      // Read-model host (node 1) + not-yet-placed node 2.
      expect(screen.getByRole('status')).toHaveTextContent('Host A: 0/1');
      expect(screen.getByRole('status')).toHaveTextContent('placing…: 0/1');

      // The controller assigns node 2 while the bulk run is in flight.
      emitNodeRuntime({ node_id: 2, host_id: 'host-b', state: 'reserved', message: 'Assigned to Host B.' });
      await tick();
      expect(screen.getByRole('status')).toHaveTextContent('host-b: 0/1');

      finishFirst();
      await waitFor(() => expect(toast).toHaveBeenCalledWith(
        'Started 1 node. Failed to start edge-b. Image unavailable.', 'error',
      ));

      // The failed device is listed with its host and reason; retry targets
      // only that device — node 1 stays running and untouched.
      const panel = screen.getByTestId('lab-node-action-failures');
      const failedRow = within(panel).getByTestId('lab-node-action-failure');
      expect(failedRow).toHaveTextContent('edge-b');
      expect(failedRow).toHaveTextContent('host-b');
      expect(failedRow).toHaveTextContent('Image unavailable.');
      expect(get(labState).nodes['1']).toMatchObject({ status: 2 });

      await fireEvent.click(within(panel).getByRole('button', { name: 'Retry start for edge-b' }));
      await waitFor(() => expect(apiMock.mock.calls.map(([path]) => path)).toContain(`${nodesPath}/2/start`));
      await waitFor(() => expect(screen.queryByTestId('lab-node-action-failures')).toBeNull());
      expect(get(labState).nodes['2']).toMatchObject({ status: 2 });
      // Both devices now run: a new Start All is correctly unavailable, and
      // Stop All remains usable for the whole lab.
      expect(start).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Stop all nodes' })).toBeEnabled();
    } finally {
      finishFirst();
      toast.mockRestore();
    }
  });

  it('dismisses the Start All failure panel without retrying', async () => {
    const node = makeNode(1, 'edge-a', 0, capabilities);
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    apiMock.mockRejectedValueOnce(new Error('Image unavailable.'));
    try {
      await fireEvent.click(screen.getByRole('button', { name: 'Start all nodes' }));
      await waitFor(() => expect(screen.getByTestId('lab-node-action-failures')).toBeInTheDocument());
      const startCalls = () => apiMock.mock.calls.filter(([path]) => path === `${nodesPath}/1/start`).length;
      expect(startCalls()).toBe(1);

      await fireEvent.click(screen.getByRole('button', { name: 'Dismiss failed devices' }));
      expect(screen.queryByTestId('lab-node-action-failures')).toBeNull();
      expect(startCalls()).toBe(1);
    } finally {
      toast.mockRestore();
    }
  });

  it('keeps the canvas controls and topology mounted in Zen mode', async () => {
    const view = renderCanvas({ '1': makeNode(1, 'edge-a', 0, capabilities) });
    selectedPortInfoStore.set({
      kind: 'interface', nodeId: 1, interfaceIndex: 0, anchorRect: null,
      interfaceName: 'eth0', plannedMac: null,
    });
    const topology = screen.getByTestId('svelte-flow-mock');
    const nodeSummary = topology.getAttribute('data-flow-nodes');
    const controls = screen.getByRole('group', { name: 'Lab controls' });
    const zoom = screen.getByRole('button', { name: 'zoom in' });
    expect(await screen.findByRole('dialog', { name: 'Port info for eth0' })).toBeVisible();

    await view.rerender({ zenMode: true });
    expect(screen.getByRole('group', { name: 'Lab controls' })).toBe(controls);
    expect(screen.getByRole('button', { name: 'zoom in' })).toBe(zoom);
    expect(screen.getByRole('button', { name: 'center content' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'lock canvas' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Show minimap' })).toBeEnabled();
    expect(screen.queryByTestId('port-info-popover')).toBeNull();
    expect(screen.getByTestId('svelte-flow-mock')).toBe(topology);
    expect(topology).toHaveAttribute('data-flow-nodes', nodeSummary);

    await view.rerender({ zenMode: false });
    expect(screen.getByRole('group', { name: 'Lab controls' })).toBeInTheDocument();
    expect(screen.getByRole('dialog', { name: 'Port info for eth0' })).toBeVisible();
    expect(screen.getByTestId('svelte-flow-mock')).toBe(topology);
  });

  it('opens node context menus and configuration dialogs in Zen mode', async () => {
    const view = renderCanvas({ '1': makeNode(1, 'edge-a', 0, capabilities) });
    await view.rerender({ zenMode: true });
    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: {
        type: 'nodecontextmenu',
        detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') },
      },
    }));
    const menu = screen.getByRole('menu');
    expect(within(menu).getByRole('button', { name: 'Start' })).toBeEnabled();
    await fireEvent.click(within(menu).getByRole('button', { name: 'Edit Node' }));
    expect(screen.getByRole('dialog', { name: 'Edit node' })).toBeVisible();
    await fireEvent.click(screen.getByRole('button', { name: 'Close node configuration modal' }));

    await fireEvent.click(screen.getByRole('button', { name: 'Open add element menu' }));
    await fireEvent.click(screen.getByRole('button', { name: /network container type/i }));
    await fireEvent.click(screen.getByRole('button', { name: /bridge network/i }));
    expect(screen.getByTestId('network-config-modal')).toBeVisible();
  });

  it('confirms before purging config backups and posts to the purge route (#694)', async () => {
    const node = { ...makeNode(1, 'edge-a', 0, capabilities), type: 'iol' as const };
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));
    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    const openMenu = () => fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: {
        type: 'nodecontextmenu',
        detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') },
      },
    }));

    try {
      await openMenu();
      await fireEvent.click(within(screen.getByRole('menu')).getByTestId('node-menu-purge-backups'));
      expect(screen.getByText('Purge backups for "edge-a"?')).toBeTruthy();
      expect(screen.getByText(/Its guest disks are not touched\./)).toBeTruthy();
      await fireEvent.click(screen.getByTestId('node-purge-confirm-cancel'));
      expect(apiMock.mock.calls.filter(([path]) => String(path).includes('/config-backups/purge'))).toHaveLength(0);

      await openMenu();
      await fireEvent.click(within(screen.getByRole('menu')).getByTestId('node-menu-purge-backups'));
      apiMock.mockResolvedValueOnce({
        code: 200,
        status: 'success',
        message: 'Purged 1 configuration backup.',
        data: { retained: [], purged: [{ kind: 'iol-snapshot', name: 'iol-snapshot.tar', bytes: 12 }] },
      });
      await fireEvent.click(screen.getByTestId('node-purge-confirm-confirm'));
      await waitFor(() => expect(apiMock).toHaveBeenCalledWith(
        `${nodesPath}/1/config-backups/purge`,
        expect.objectContaining({ method: 'POST' })
      ));
      await waitFor(() => expect(toast).toHaveBeenCalledWith('Purged 1 configuration backup.', 'success'));
      expect(screen.queryByText('Purge backups for "edge-a"?')).toBeNull();
    } finally {
      toast.mockRestore();
    }
  });

  it('hides purge backups for running nodes and keeps the dialog open on failure (#694)', async () => {
    const running = { ...makeNode(1, 'edge-a', 2, capabilities), type: 'iol' as const };
    const view = renderCanvas({ '1': running });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));
    const openMenu = () => fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: {
        type: 'nodecontextmenu',
        detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') },
      },
    }));
    await openMenu();
    expect(screen.queryByTestId('node-menu-purge-backups')).toBeNull();
    view.unmount();

    renderCanvas({ '1': { ...running, status: 0 } });
    await openMenu();
    await fireEvent.click(within(screen.getByRole('menu')).getByTestId('node-menu-purge-backups'));
    apiMock.mockRejectedValueOnce(new Error('host unreachable'));
    await fireEvent.click(screen.getByTestId('node-purge-confirm-confirm'));
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(
      `${nodesPath}/1/config-backups/purge`,
      expect.objectContaining({ method: 'POST' })
    ));
    expect(screen.getByText('Purge backups for "edge-a"?')).toBeTruthy();
  });

  it('reports retained configuration backups after a wipe (#694)', async () => {
    const node = { ...makeNode(1, 'edge-a', 0, capabilities), type: 'iol' as const };
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));
    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    try {
      await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
        detail: {
          type: 'nodecontextmenu',
          detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') },
        },
      }));
      await fireEvent.click(within(screen.getByRole('menu')).getByRole('button', { name: 'Wipe' }));
      apiMock.mockResolvedValueOnce({
        code: 200,
        status: 'success',
        message: 'Node cleared (80053). Platform-held configuration backups were kept.',
        data: { retained: [{ kind: 'iol-snapshot', name: 'iol-snapshot.tar', bytes: 12 }], purged: [] },
      });
      await fireEvent.click(screen.getByTestId('node-wipe-confirm-confirm'));
      await waitFor(() => expect(toast).toHaveBeenCalledWith(
        'Node wiped. Kept 1 platform configuration backup.',
        'success'
      ));
    } finally {
      toast.mockRestore();
    }
  });

  it('saves a stopped IOL snapshot once and reports the server response', async () => {
    const node = { ...makeNode(1, 'edge-a', 0, capabilities), type: 'iol' as const };
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    let finishSnapshot!: () => void;
    const snapshotFinished = new Promise<void>((resolve) => { finishSnapshot = resolve; });
    apiMock.mockImplementationOnce(async () => {
      await snapshotFinished;
      return { code: 200, status: 'success', message: 'Snapshot saved.', data: {} };
    });
    const openMenu = () => fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: {
        type: 'nodecontextmenu',
        detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') },
      },
    }));

    try {
      await openMenu();
      await fireEvent.click(within(screen.getByRole('menu')).getByRole('button', { name: 'Save snapshot' }));
      await openMenu();
      const saving = within(screen.getByRole('menu')).getByRole('button', { name: 'Saving snapshot…' });
      expect(saving).toBeDisabled();
      expect(saving).toHaveAttribute('aria-busy', 'true');
      await fireEvent.click(saving);
      expect(apiMock.mock.calls.filter(([path]) => path === `${nodesPath}/1/iol-snapshot`)).toHaveLength(1);
      expect(apiMock).toHaveBeenCalledWith(`${nodesPath}/1/iol-snapshot`, { method: 'POST' });

      finishSnapshot();
      await waitFor(() => expect(toast).toHaveBeenCalledWith('Snapshot saved.', 'success'));
      await openMenu();
      expect(within(screen.getByRole('menu')).getByRole('button', { name: 'Save snapshot' })).toBeEnabled();
    } finally {
      finishSnapshot();
      toast.mockRestore();
    }
  });

  it('hides snapshot actions when the declared snapshot axis is none (#693)', async () => {
    const node = {
      ...makeNode(1, 'edge-a', 0, capabilities),
      type: 'iol' as const,
      config_capabilities: { save: 'native-nvram' as const, snapshot: 'none' as const, checkpoint: 'none' as const },
    };
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: {
        type: 'nodecontextmenu',
        detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') },
      },
    }));
    const menu = within(screen.getByRole('menu'));
    expect(menu.queryByRole('button', { name: 'Save snapshot' })).toBeNull();
    expect(menu.queryByRole('button', { name: 'Export snapshot' })).toBeNull();
  });

  it.each([
    { snapshot: 'disk' as const, visible: true },
    { snapshot: 'nvram' as const, visible: false },
    { snapshot: 'none' as const, visible: false },
  ])('shows Config backups… for QEMU disk-snapshot nodes only (snapshot $snapshot, #767)', async ({ snapshot, visible }) => {
    const node = {
      ...makeNode(1, 'edge-a', 0, capabilities),
      type: 'qemu' as const,
      config_capabilities: { save: 'console' as const, snapshot, checkpoint: 'none' as const },
    };
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: { type: 'nodecontextmenu', detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') } },
    }));
    const menu = within(screen.getByRole('menu'));
    if (visible) {
      await fireEvent.click(menu.getByTestId('node-menu-config-backups'));
      expect(await screen.findByRole('dialog', { name: 'Config backups for edge-a' })).toBeTruthy();
      await waitFor(() => expect(apiMock).toHaveBeenCalledWith(`${nodesPath}/1/config-backups`, expect.anything()));
    } else {
      expect(menu.queryByTestId('node-menu-config-backups')).toBeNull();
    }
  });

  it('hides Config backups… for non-QEMU nodes and closes the dialog on request (#767)', async () => {
    const iol = { ...makeNode(1, 'edge-a', 0, capabilities), type: 'iol' as const };
    const first = renderCanvas({ '1': iol });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));
    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: { type: 'nodecontextmenu', detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') } },
    }));
    expect(within(screen.getByRole('menu')).queryByTestId('node-menu-config-backups')).toBeNull();
    first.unmount();

    const qemu = {
      ...makeNode(1, 'edge-a', 0, capabilities),
      config_capabilities: { save: 'console' as const, snapshot: 'disk' as const, checkpoint: 'none' as const },
    };
    const view = renderCanvas({ '1': qemu });
    await view.rerender({ labId: 'Shared/folder/nested' });
    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: { type: 'nodecontextmenu', detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') } },
    }));
    await fireEvent.click(within(screen.getByRole('menu')).getByTestId('node-menu-config-backups'));
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(
      '/labs/Shared/folder/nested/nodes/1/config-backups',
      expect.anything()
    ));
    expect(await screen.findByText('No configuration backups for this node yet.')).toBeTruthy();

    await fireEvent.click(screen.getByTestId('config-backups-close'));
    expect(screen.queryByRole('dialog', { name: 'Config backups for edge-a' })).toBeNull();
  });

  it('opens the NVRAM recovery dialog from the node menu for NVRAM-snapshot nodes (#796)', async () => {
    const node = {
      ...makeNode(1, 'edge-a', 0, capabilities),
      type: 'iol' as const,
      config_capabilities: { save: 'native-nvram' as const, snapshot: 'nvram' as const, checkpoint: 'none' as const },
    };
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: { type: 'nodecontextmenu', detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') } },
    }));
    await fireEvent.click(within(screen.getByRole('menu')).getByTestId('node-menu-nvram-recovery'));
    expect(await screen.findByRole('dialog', { name: 'NVRAM recovery points for edge-a' })).toBeTruthy();
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(
      `${nodesPath}/1/nvram-recovery-points`, expect.anything()
    ));

    await fireEvent.click(screen.getByTestId('nvram-recovery-close'));
    expect(screen.queryByRole('dialog', { name: 'NVRAM recovery points for edge-a' })).toBeNull();
  });

  it.each([
    { snapshot: 'disk' as const, visible: false },
    { snapshot: 'nvram' as const, visible: true },
    { snapshot: 'none' as const, visible: false },
  ])('shows NVRAM recovery… only when capabilities declare NVRAM snapshots (snapshot $snapshot, #796)', async ({ snapshot, visible }) => {
    const node = {
      ...makeNode(1, 'edge-a', 0, capabilities),
      config_capabilities: { save: 'console' as const, snapshot, checkpoint: 'none' as const },
    };
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: { type: 'nodecontextmenu', detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') } },
    }));
    const menu = within(screen.getByRole('menu'));
    if (visible) {
      expect(menu.getByTestId('node-menu-nvram-recovery')).toBeTruthy();
      // The existing snapshot shortcuts stay alongside it.
      expect(menu.getByRole('button', { name: 'Save snapshot' })).toBeTruthy();
      expect(menu.getByRole('button', { name: 'Export snapshot' })).toBeTruthy();
    } else {
      expect(menu.queryByTestId('node-menu-nvram-recovery')).toBeNull();
    }
  });

  it('re-reads the node and reports when the NVRAM recovery dialog restores (#796)', async () => {
    const node = {
      ...makeNode(1, 'edge-a', 0, capabilities),
      type: 'iol' as const,
      config_capabilities: { save: 'native-nvram' as const, snapshot: 'nvram' as const, checkpoint: 'none' as const },
    };
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    const pointRow = {
      name: '20261220T120000Z-pre-change.tar',
      label: 'pre-change',
      valid: true,
      active: false,
    };
    const meta = {
      name: '20261220T120000Z-pre-change.tar',
      label: 'pre-change',
      captured_at: '2026-12-20T12:00:00Z',
      bytes: 4096,
      sha256: 'aa'.repeat(32),
      manifest_sha256: 'bb'.repeat(32),
      legacy_source: false,
    };
    const review = {
      selected: meta,
      active: null,
      current_files: [],
      components: [
        { name: 'nvram', member: 'files/nvram', component: 'nvram', bytes: 2048, sha256: 'cc'.repeat(32), action: 'create', omitted: false },
      ],
      mismatches: [],
      provenance: {},
      acknowledged: false,
      next_boot: 'Saved',
      downtime: 'Keep the node stopped while the selection changes; the selected recovery point is applied on the next Saved boot.',
      acknowledge_required: false,
      review_digest: 'dd'.repeat(32),
    };
    apiMock
      .mockResolvedValueOnce({ data: { points: [pointRow] } } as never)
      .mockResolvedValueOnce({ data: review } as never)
      .mockResolvedValueOnce({ data: { outcome: 'selected', active: { ...meta, active: true }, next_boot: 'Saved' } } as never)
      .mockResolvedValueOnce({ data: { ...node, status: 0 } } as never);

    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    try {
      await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
        detail: { type: 'nodecontextmenu', detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') } },
      }));
      await fireEvent.click(within(screen.getByRole('menu')).getByTestId('node-menu-nvram-recovery'));
      const dialog = await screen.findByRole('dialog', { name: 'NVRAM recovery points for edge-a' });

      await fireEvent.click(within(dialog).getByRole('button', { name: 'Review pre-change' }));
      await screen.findByTestId('nvram-restore-review');
      await fireEvent.click(within(dialog).getByRole('button', { name: 'Select for next Saved boot' }));

      await waitFor(() => expect(apiMock).toHaveBeenCalledWith(`${nodesPath}/1`, { suppressToast: true }));
      await waitFor(() => expect(toast).toHaveBeenCalledWith('NVRAM recovery point selected on node 1.', 'success'));
      expect(get(labState).nodes['1'].status).toBe(0);
    } finally {
      toast.mockRestore();
    }
  });

  it('re-reads the node when the NVRAM recovery dialog captures a point (#796)', async () => {
    const node = {
      ...makeNode(1, 'edge-a', 0, capabilities),
      type: 'iol' as const,
      config_capabilities: { save: 'native-nvram' as const, snapshot: 'nvram' as const, checkpoint: 'none' as const },
    };
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));

    const captured = {
      name: '20261226T100000Z-before upgrade.tar',
      label: 'before upgrade',
      valid: true,
      active: false,
    };
    // Dialog mount list, capture POST, the canvas's node re-read, then the
    // dialog's own history reload falls back to the default empty response.
    apiMock
      .mockResolvedValueOnce({ data: { points: [] } } as never)
      .mockResolvedValueOnce({ data: captured } as never)
      .mockResolvedValueOnce({ data: { ...node, status: 0 } } as never);

    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: { type: 'nodecontextmenu', detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') } },
    }));
    await fireEvent.click(within(screen.getByRole('menu')).getByTestId('node-menu-nvram-recovery'));
    const dialog = await screen.findByRole('dialog', { name: 'NVRAM recovery points for edge-a' });

    await fireEvent.input(within(dialog).getByTestId('nvram-capture-label'), {
      target: { value: 'before upgrade' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Capture recovery point' }));

    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(
      `${nodesPath}/1/nvram-recovery-points`,
      expect.objectContaining({ method: 'POST', body: { label: 'before upgrade' } })
    ));
    // The canvas adopts the server's re-read node, exactly like a restore.
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(`${nodesPath}/1`, { suppressToast: true }));
    expect(get(labState).nodes['1'].status).toBe(0);
  });

  it.each([
    { type: 'iou' as const, status: 2 as const },
    { type: 'iol' as const, status: 0 as const },
  ])('downloads one snapshot for $type status $status in a nested lab', async ({ type, status }) => {
    const view = renderCanvas({ '1': { ...makeNode(1, 'edge-a', status, capabilities), type } });
    await view.rerender({ labId: 'Shared/folder/nested' });
    const fetchMock = vi.spyOn(globalThis, 'fetch');
    let finish!: (response: Response) => void;
    fetchMock.mockReturnValueOnce(new Promise<Response>((resolve) => { finish = resolve; }));
    const createUrl = vi.fn(() => 'blob:mock-snapshot');
    const revokeUrl = vi.fn();
    vi.stubGlobal('URL', Object.assign(class extends URL {}, {
      createObjectURL: createUrl,
      revokeObjectURL: revokeUrl,
    }));
    const download = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const openMenu = () => fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: { type: 'nodecontextmenu', detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') } },
    }));
    const response = new Response('archive', { headers: { 'Content-Type': 'application/x-tar' } });

    try {
      await openMenu();
      await fireEvent.click(within(screen.getByRole('menu')).getByRole('button', { name: 'Export snapshot' }));
      await openMenu();
      const exporting = within(screen.getByRole('menu')).getByRole('button', { name: 'Exporting snapshot…' });
      expect(exporting).toBeDisabled();
      await fireEvent.click(exporting);
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(fetchMock).toHaveBeenCalledWith('/api/labs/Shared/folder/nested/nodes/1/iol-snapshot', expect.objectContaining({
        credentials: 'include',
      }));

      finish(response);
      await waitFor(() => expect(download).toHaveBeenCalledTimes(1));
      expect(download.mock.contexts[0]).toMatchObject({
        href: 'blob:mock-snapshot',
        download: 'node-1-iol-snapshot.tar',
      });
      expect(createUrl).toHaveBeenCalledTimes(1);
      await waitFor(() => expect(revokeUrl).toHaveBeenCalledWith('blob:mock-snapshot'));
    } finally {
      finish(response);
      fetchMock.mockRestore();
      download.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it('captures and exports a Dynamips NVRAM snapshot via /config-snapshot (#695)', async () => {
    const node = {
      ...makeNode(1, 'r1', 0, capabilities),
      type: 'dynamips' as const,
      config_capabilities: { save: 'native-nvram' as const, snapshot: 'nvram' as const, checkpoint: 'none' as const },
    };
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));
    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    apiMock.mockResolvedValueOnce({ code: 200, status: 'success', message: 'Dynamips snapshot captured.', data: {} });
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response('archive', { headers: { 'Content-Type': 'application/x-tar' } })
    );
    const createUrl = vi.fn(() => 'blob:mock-snapshot');
    const revokeUrl = vi.fn();
    vi.stubGlobal('URL', Object.assign(class extends URL {}, {
      createObjectURL: createUrl,
      revokeObjectURL: revokeUrl,
    }));
    const download = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const openMenu = () => fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: { type: 'nodecontextmenu', detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') } },
    }));

    try {
      await openMenu();
      await fireEvent.click(within(screen.getByRole('menu')).getByRole('button', { name: 'Save snapshot' }));
      await waitFor(() => expect(apiMock).toHaveBeenCalledWith(`${nodesPath}/1/config-snapshot`, { method: 'POST' }));
      await waitFor(() => expect(toast).toHaveBeenCalledWith('Dynamips snapshot captured.', 'success'));

      await openMenu();
      await fireEvent.click(within(screen.getByRole('menu')).getByRole('button', { name: 'Export snapshot' }));
      await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(
        '/api/labs/lab-hotplug/nodes/1/config-snapshot', expect.objectContaining({ credentials: 'include' })
      ));
      await waitFor(() => expect(download).toHaveBeenCalledTimes(1));
      expect(download.mock.contexts[0]).toMatchObject({ download: 'node-1-dynamips-snapshot.tar' });
      await waitFor(() => expect(revokeUrl).toHaveBeenCalledWith('blob:mock-snapshot'));
    } finally {
      toast.mockRestore();
      fetchMock.mockRestore();
      download.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it('cancels a snapshot download when the canvas switches labs', async () => {
    const view = renderCanvas({ '1': { ...makeNode(1, 'edge-a', 0, capabilities), type: 'iol' } });
    let finish!: (response: Response) => void;
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockReturnValueOnce(new Promise<Response>((resolve) => { finish = resolve; }));
    const download = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const response = new Response('archive', { headers: { 'Content-Type': 'application/x-tar' } });
    const archiveRead = vi.spyOn(response, 'blob');

    try {
      await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
        detail: { type: 'nodecontextmenu', detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') } },
      }));
      await fireEvent.click(within(screen.getByRole('menu')).getByRole('button', { name: 'Export snapshot' }));
      const signal = fetchMock.mock.calls[0][1]?.signal;
      await view.rerender({ labId: 'another-lab' });
      expect(signal?.aborted).toBe(true);
      finish(response);
      await waitFor(() => expect(archiveRead).toHaveBeenCalledTimes(1));
      expect(download).not.toHaveBeenCalled();
    } finally {
      finish(response);
      fetchMock.mockRestore();
      download.mockRestore();
    }
  });

  it('shows the server error for an unavailable snapshot without downloading', async () => {
    renderCanvas({ '1': { ...makeNode(1, 'edge-a', 0, capabilities), type: 'iol' } });
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(Response.json({
      code: 404,
      status: 'fail',
      message: 'Capture a snapshot first.',
    }, { status: 404 }));
    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    const download = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    try {
      await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
        detail: { type: 'nodecontextmenu', detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') } },
      }));
      await fireEvent.click(within(screen.getByRole('menu')).getByRole('button', { name: 'Export snapshot' }));
      await waitFor(() => expect(toast).toHaveBeenCalledWith('Capture a snapshot first.', 'error'));
      expect(download).not.toHaveBeenCalled();
    } finally {
      fetchMock.mockRestore();
      toast.mockRestore();
      download.mockRestore();
    }
  });

  it('saves a stopped legacy IOU snapshot through the same node action', async () => {
    const node = { ...makeNode(1, 'legacy-edge', 0, capabilities), type: 'iou' as const };
    renderCanvas({ '1': node });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith(catalogPath, expect.anything()));
    apiMock.mockResolvedValueOnce({ code: 200, status: 'success', message: 'Snapshot saved.', data: {} });
    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});

    try {
      await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
        detail: {
          type: 'nodecontextmenu',
          detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') },
        },
      }));
      await fireEvent.click(within(screen.getByRole('menu')).getByRole('button', { name: 'Save snapshot' }));
      await waitFor(() => expect(apiMock).toHaveBeenCalledWith(`${nodesPath}/1/iol-snapshot`, { method: 'POST' }));
    } finally {
      toast.mockRestore();
    }
  });

  it.each([
    { type: 'iol' as const, status: 2 as const },
    { type: 'qemu' as const, status: 0 as const },
  ])('does not offer Save snapshot for a $type node with status $status', async ({ type, status }) => {
    renderCanvas({ '1': { ...makeNode(1, 'edge-a', status, capabilities), type } });
    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: {
        type: 'nodecontextmenu',
        detail: { node: { id: 'node1' }, event: new MouseEvent('contextmenu') },
      },
    }));
    expect(within(screen.getByRole('menu')).queryByRole('button', { name: 'Save snapshot' })).toBeNull();
  });

  it.each([false, true])('opens network info from the context menu (zen: %s, #318)', async (zenMode) => {
    const view = renderCanvas({}, { '7': makeSharingNetwork() });
    await view.rerender({ zenMode });
    await openNetworkMenu();
    await fireEvent.click(screen.getByTestId('network-menu-info'));
    expect(screen.queryByRole('menu')).toBeNull();
    expect(infoPanels._peek()).toMatchObject([{ kind: 'network', refId: 7 }]);
    infoPanels.reset();
  });

  it('toggles sharing from the context menu and adopts the revision (#319)', async () => {
    renderCanvas({}, { '7': makeSharingNetwork() });
    vi.mocked(apiRequest).mockClear();
    for (const shared of [true, false]) {
      vi.mocked(apiRequest).mockResolvedValueOnce({
        message: 'ok', network: { ...makeSharingNetwork(), shared }, revision: shared ? 41 : 42,
      } as never);
      await openNetworkMenu();
      const toggle = screen.getByRole('menuitemcheckbox', { name: 'Make shared' });
      expect(toggle).toHaveAttribute('aria-checked', String(!shared));
      await fireEvent.click(toggle);
      await waitFor(() => expect(get(labState).networks['7'].shared).toBe(shared));
      expect(apiRequest).toHaveBeenLastCalledWith('/labs/lab-hotplug/networks/7/sharing', {
        method: 'PUT', body: { shared },
      });
      expect(get(labState).revision).toBe(shared ? 41 : 42);
    }
  });

  it('keeps the network shared when the server refuses to stop (#319)', async () => {
    renderCanvas({}, { '7': makeSharingNetwork({ shared: true }) });
    vi.mocked(apiRequest).mockRejectedValueOnce(new Error('in use by lab-b'));
    await openNetworkMenu();
    await fireEvent.click(screen.getByTestId('network-menu-sharing'));
    await tick();
    expect(get(labState).networks['7'].shared).toBe(true);
  });

  it('does not offer the toggle on a network joined from another lab (#319)', async () => {
    renderCanvas({}, { '7': makeSharingNetwork({ config: { shared_network_id: 'shared-net:b:1' } }) });
    await openNetworkMenu();
    const toggle = screen.getByRole('menuitemcheckbox', { name: 'Shared from another lab' });
    expect(toggle).toBeDisabled();
    expect(toggle).toHaveAttribute('aria-checked', 'true');
  });

  const natConfig = {
    cidr: '10.20.0.0/24', gateway: '10.20.0.1', dhcp: true,
    dhcp_start: '10.20.0.100', dhcp_end: '10.20.0.254',
  };

  it('saves NAT-Cloud edits with PATCH and adopts the response (#320)', async () => {
    const network = makeSharingNetwork({ type: 'nat_cloud', config: natConfig });
    renderCanvas({}, { '7': network });
    await openNetworkMenu();
    await fireEvent.click(screen.getByTestId('network-menu-configure'));
    await fireEvent.click(screen.getByLabelText('Enable DHCP'));
    vi.mocked(apiRequest).mockClear();
    vi.mocked(apiRequest)
      .mockResolvedValueOnce({ data: {} } as never)
      .mockRejectedValueOnce(new Error('Could not apply the DHCP settings.'));

    await fireEvent.click(screen.getByTestId('network-confirm-button'));
    // A failed save keeps the dialog open with the reason.
    expect(await screen.findByText('Could not apply the DHCP settings.')).toBeInTheDocument();

    vi.mocked(apiRequest)
      .mockResolvedValueOnce({ data: {} } as never)
      .mockResolvedValueOnce({
        network: { ...network, config: { ...natConfig, dhcp: false } }, revision: 51,
      } as never);
    await fireEvent.click(screen.getByTestId('network-confirm-button'));

    await waitFor(() => expect(screen.queryByTestId('network-config-modal')).toBeNull());
    expect(apiRequest).toHaveBeenLastCalledWith('/labs/lab-hotplug/networks/7', {
      method: 'PATCH', body: { config: { dhcp: false } }, suppressToast: true,
    });
    expect(get(labState).networks['7'].config?.dhcp).toBe(false);
    expect(get(labState).revision).toBe(51);
    await openNetworkMenu();
    expect(screen.getByTestId('network-menu-configure')).toHaveTextContent('DHCP off');
  });

  it('keeps the create form open when the server refuses the network (#320)', async () => {
    renderCanvas({});
    await fireEvent.click(screen.getByRole('button', { name: 'Open add element menu' }));
    await fireEvent.click(await screen.findByRole('button', { name: /network container type/i }));
    await fireEvent.click(screen.getByRole('button', { name: /bridge network/i }));
    const name = screen.getByTestId('network-name-input');
    await fireEvent.input(name, { target: { value: 'taken' } });
    vi.mocked(apiRequest).mockRejectedValueOnce(new Error("A network named 'taken' already exists."));
    await fireEvent.click(screen.getByTestId('network-confirm-button'));

    expect(await screen.findByText(/already exists/)).toBeInTheDocument();
    expect(name).toHaveValue('taken');

    await fireEvent.input(name, { target: { value: 'free' } });
    vi.mocked(apiRequest).mockResolvedValueOnce({
      network: makeSharingNetwork({ name: 'free' }), revision: 52,
    } as never);
    await fireEvent.click(screen.getByTestId('network-confirm-button'));

    await waitFor(() => expect(screen.queryByTestId('network-config-modal')).toBeNull());
    expect(get(labState).networks['7'].name).toBe('free');
  });

  it('offers Configure on NAT-Clouds and bridges, read-only for shared members (#320, #325)', async () => {
    renderCanvas({}, {
      '7': makeSharingNetwork({
        type: 'bridge_cloud',
        config: { host_bridge: 'br-eth0' },
        runtime: { bridge_name: 'br-eth0', driver: 'bridge_cloud' }
      })
    });
    await openNetworkMenu();
    // #668: Bridge-Clouds are rename-only configurable, with no DHCP toggle.
    const bridgeCloudConfigure = screen.getByTestId('network-menu-configure');
    expect(bridgeCloudConfigure).toHaveTextContent('Host bridge fixed');
    expect(bridgeCloudConfigure).toHaveAttribute('title', expect.stringContaining('host bridge is fixed'));
    expect(screen.queryByTestId('network-menu-dhcp')).toBeNull();
    await fireEvent.click(bridgeCloudConfigure);
    expect(screen.getByRole('dialog', { name: 'Configure Bridge-Cloud' })).toBeVisible();
    expect(screen.getByLabelText(/Host bridge/)).toHaveValue('br-eth0');
    expect(screen.getByText(/Host bridge fixed at creation/)).toBeInTheDocument();
    cleanup();

    renderCanvas({}, { '7': makeSharingNetwork({ implicit: true, config: { cidr: '10.1.2.0/24' } }) });
    await openNetworkMenu();
    expect(screen.queryByTestId('network-menu-configure')).toBeNull();
    expect(screen.queryByTestId('network-menu-dhcp')).toBeNull();
    cleanup();

    renderCanvas({}, {
      '7': makeSharingNetwork({ type: 'nat_cloud', config: { ...natConfig, shared_cloud_id: 'nat-cloud:b:1' } }),
    });
    await openNetworkMenu();
    const configure = screen.getByTestId('network-menu-configure');
    expect(configure).toBeEnabled();
    expect(configure).toHaveTextContent('Read-only');
    expect(configure).toHaveAttribute('title', expect.stringContaining('owns this network'));
    expect(screen.queryByTestId('network-menu-dhcp')).toBeNull();
    await fireEvent.click(configure);
    expect(screen.getByTestId('network-member-settings')).toBeInTheDocument();
  });

  const servedBridge = {
    cidr: '10.1.2.0/29', dhcp: true, dhcp_server: '10.1.2.6', dhcp_start: '10.1.2.4', dhcp_end: '10.1.2.5',
  };

  it.each([
    ['a bridge without a subnet', {}, null, 'DHCP off'],
    ['a bridge with a /21', { cidr: '10.0.0.0/21' }, null, 'DHCP off'],
    ['a bridge with a /24', { cidr: '10.1.2.0/24' }, 'Enable DHCP', 'DHCP off'],
    ['a bridge serving DHCP', servedBridge, 'Disable DHCP', 'DHCP on'],
    ['a bridge with a bare dhcp: true from before #325', { cidr: '10.1.2.0/24', dhcp: true }, 'Enable DHCP', 'DHCP off'],
    ['a shared bridge member', { cidr: '10.1.2.0/24', dhcp: true, shared_network_id: 'shared-net:b:1' }, null, 'Read-only'],
  ])('labels the DHCP actions of %s (#325)', async (_label, config, toggle, state) => {
    renderCanvas({}, { '7': makeSharingNetwork({ config }) });
    await openNetworkMenu();
    if (toggle) expect(screen.getByTestId('network-menu-dhcp')).toHaveTextContent(toggle);
    else expect(screen.queryByTestId('network-menu-dhcp')).toBeNull();
    expect(screen.getByTestId('network-menu-configure')).toHaveTextContent(new RegExp(`^Configure…\\s*${state}$`));
  });

  it.each([false, true])('turns NAT-Cloud DHCP off from the menu with progress and a lease note (zen: %s, #325)', async (zenMode) => {
    const network = makeSharingNetwork({ type: 'nat_cloud', config: natConfig });
    const view = renderCanvas({}, { '7': network });
    await view.rerender({ zenMode });
    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    await openNetworkMenu();
    const toggle = screen.getByTestId('network-menu-dhcp');
    expect(toggle).toHaveTextContent('Disable DHCP');
    expect(toggle).toHaveAttribute('title', expect.stringContaining('lease expires (12 h)'));

    vi.mocked(apiRequest).mockClear();
    let finish: (value: unknown) => void = () => {};
    vi.mocked(apiRequest).mockReturnValueOnce(new Promise((resolve) => (finish = resolve)) as never);
    await fireEvent.click(toggle);
    expect(toggle).toHaveTextContent('Disabling DHCP…');
    expect(toggle).toBeDisabled();
    expect(toggle).toHaveAttribute('aria-busy', 'true');
    expect(screen.getByTestId('network-menu-configure')).toBeDisabled();
    await fireEvent.click(toggle);
    expect(apiRequest).toHaveBeenCalledTimes(1);
    expect(apiRequest).toHaveBeenCalledWith('/labs/lab-hotplug/networks/7', {
      method: 'PATCH', body: { config: { dhcp: false } }, suppressToast: true,
    });

    finish({ network: { ...network, config: { ...natConfig, dhcp: false } }, revision: 61 });
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull());
    expect(get(labState).networks['7'].config?.dhcp).toBe(false);
    expect(get(labState).revision).toBe(61);
    expect(toast).toHaveBeenCalledWith(
      'DHCP disabled. Nodes keep their addresses until the lease expires (12 h) or they renew.', 'success', 8000
    );
    await openNetworkMenu();
    expect(screen.getByTestId('network-menu-dhcp')).toHaveTextContent('Enable DHCP');
    toast.mockRestore();
  });

  it('keeps the bridge setting and reports why when enabling DHCP fails (#325)', async () => {
    renderCanvas({}, { '7': makeSharingNetwork({ config: { cidr: '10.1.2.0/24' } }) });
    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    vi.mocked(apiRequest).mockRejectedValueOnce(new Error('Node r1 already uses 10.1.2.200 inside the DHCP range.'));
    await openNetworkMenu();
    await fireEvent.click(screen.getByTestId('network-menu-dhcp'));

    await waitFor(() => expect(toast).toHaveBeenCalledWith(
      'Could not enable DHCP on core: Node r1 already uses 10.1.2.200 inside the DHCP range.', 'error', 8000
    ));
    expect(get(labState).networks['7'].config?.dhcp).toBeUndefined();
    await openNetworkMenu();
    expect(screen.getByTestId('network-menu-dhcp')).toBeEnabled();
    expect(screen.getByTestId('network-menu-dhcp')).toHaveTextContent('Enable DHCP');
    toast.mockRestore();
  });

  it('enables bridge DHCP from the menu and says whether its server runs (#325)', async () => {
    const network = makeSharingNetwork({ config: { cidr: '10.1.2.0/24' } });
    renderCanvas({}, { '7': network });
    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    vi.mocked(apiRequest).mockResolvedValueOnce({
      network: {
        ...network,
        config: { cidr: '10.1.2.0/24', dhcp: true, dhcp_server: '10.1.2.254', dhcp_start: '10.1.2.128', dhcp_end: '10.1.2.253' },
        runtime: { dhcp: true, dhcp_pid: 42 },
      },
      revision: 62,
    } as never);
    await openNetworkMenu();
    // The menu repeats the modal's warning about a second DHCP server.
    expect(screen.getByTestId('network-menu-dhcp')).toHaveAttribute(
      'title', 'Start a DHCP server on this network. Turn off DHCP on any node attached here, such as a lab router.'
    );
    await fireEvent.click(screen.getByTestId('network-menu-dhcp'));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(
      'DHCP enabled; server running. Turn off DHCP on any node attached here, such as a lab router.', 'success', 8000
    ));
    expect(get(labState).networks['7'].config?.dhcp).toBe(true);
    toast.mockRestore();
  });

  it('configures a bridge from the menu with PATCH (#325)', async () => {
    const network = makeSharingNetwork();
    renderCanvas({}, { '7': network });
    await openNetworkMenu();
    await fireEvent.click(screen.getByTestId('network-menu-configure'));
    expect(screen.getByRole('dialog', { name: 'Configure bridge' })).toBeVisible();
    await fireEvent.input(screen.getByLabelText('CIDR'), { target: { value: '10.1.2.0/24' } });
    vi.mocked(apiRequest).mockClear();
    vi.mocked(apiRequest)
      .mockResolvedValueOnce({ data: {} } as never)
      .mockResolvedValueOnce({ network: { ...network, config: { cidr: '10.1.2.0/24' } }, revision: 63 } as never);
    await fireEvent.click(screen.getByTestId('network-confirm-button'));

    await waitFor(() => expect(screen.queryByTestId('network-config-modal')).toBeNull());
    expect(apiRequest).toHaveBeenCalledWith('/labs/lab-hotplug/networks/validate-config', {
      method: 'POST', body: { type: 'linux_bridge', config: { cidr: '10.1.2.0/24' }, network_id: 7 }, suppressToast: true,
    });
    expect(apiRequest).toHaveBeenLastCalledWith('/labs/lab-hotplug/networks/7', {
      method: 'PATCH', body: { config: { cidr: '10.1.2.0/24' } }, suppressToast: true,
    });
    expect(get(labState).networks['7'].config?.cidr).toBe('10.1.2.0/24');
    await openNetworkMenu();
    expect(screen.getByTestId('network-menu-dhcp')).toHaveTextContent('Enable DHCP');
  });

  it('leaves Zen shortcuts available and preserves a pending link', async () => {
    const view = renderCanvas({
      '1': makeNode(1, 'edge-a', 0, capabilities, 2),
      '2': makeNode(2, 'edge-b', 0, capabilities, 2),
    });
    driveConfirm(nodeSlotEndpoint(1, 'edge-a'), nodeSlotEndpoint(2, 'edge-b'));
    const dialog = await screen.findByTestId('link-confirm-modal');
    const source = screen.getByTestId('link-source-interface-select');
    await fireEvent.change(source, { target: { value: '1' } });
    const style = screen.getByRole('radio', { name: 'bezier' });
    await fireEvent.click(style);

    await view.rerender({ zenMode: true });
    for (const key of ['Enter', ' ', 'Escape']) {
      const event = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true });
      await fireEvent(document.body, event);
      expect(event.defaultPrevented).toBe(false);
    }
    expect(dialog).not.toBeVisible();
    expect(get(dragLinkStore).state).toBe('confirming');
    expect(get(labState).links).toHaveLength(0);

    await view.rerender({ zenMode: false });
    expect(dialog).toBeVisible();
    expect(source).toHaveValue('1');
    expect(style).toBeChecked();
  });

  it('leaves Zen shortcuts available and preserves a network draft', async () => {
    const view = renderCanvas({});
    await fireEvent.click(screen.getByRole('button', { name: 'Open add element menu' }));
    await fireEvent.click(await screen.findByRole('button', { name: /network container type/i }));
    await fireEvent.click(screen.getByRole('button', { name: /bridge network/i }));
    const dialog = screen.getByTestId('network-config-modal');
    const name = screen.getByTestId('network-name-input');
    await fireEvent.input(name, { target: { value: 'bridge-draft' } });

    await view.rerender({ zenMode: true });
    for (const key of ['Enter', ' ', 'Escape']) {
      const event = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true });
      await fireEvent(document.body, event);
      expect(event.defaultPrevented).toBe(false);
    }
    expect(dialog).not.toBeVisible();
    expect(apiMock).not.toHaveBeenCalledWith('/labs/lab-hotplug/networks', expect.anything());

    await view.rerender({ zenMode: false });
    expect(dialog).toBeVisible();
    expect(name).toHaveValue('bridge-draft');
  });
});

describe('TopologyCanvas hotplug gate', () => {
  it('allows link confirm between boot interfaces of running non-hotplug nodes', async () => {
    renderCanvas({
      '1': makeNode(1, 'edge-a', 2, { hotplug: false, max_nics: 8, machine: 'pc' }),
      '2': makeNode(2, 'edge-b', 2, { hotplug: false, max_nics: 8, machine: 'pc' }),
    });

    driveConfirm(interfaceEndpoint(1, 'eth0'), interfaceEndpoint(2, 'eth0'));

    await waitFor(() => {
      expect(screen.getByTestId('link-confirm-modal')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('topology-hotplug-banner')).toBeNull();
    expect(get(dragLinkStore).state).toBe('confirming');
  });

  it('opens the interface picker for running non-hotplug nodes from the new-connection slot', async () => {
    // Unused interfaces are only reachable via the node slot (ports render
    // only for linked interfaces) and the picker only offers existing boot
    // NICs — a host-only attach that works live on any machine type.
    renderCanvas(
      {
        '1': makeNode(1, 'edge-a', 2, { hotplug: false, max_nics: 8, machine: 'pc' }, 2),
      },
      {
        '9': makeNetwork(9, 'bridge-a'),
      }
    );

    driveConfirm(nodeSlotEndpoint(1, 'edge-a'), networkEndpoint(9, 'bridge-a'));

    await waitFor(() => {
      expect(screen.getByTestId('link-source-interface-select')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('topology-hotplug-banner')).toBeNull();
    expect(get(dragLinkStore).state).toBe('confirming');
  });

  it('allows link confirm for a running IOL node when hotplug is true', async () => {
    const iolNode = {
      ...makeNode(4, 'iol-a', 2, { hotplug: true, max_nics: 8, machine: null }, 2),
      type: 'iol' as const,
      template: 'iol',
    };
    renderCanvas(
      { '4': iolNode },
      { '9': makeNetwork(9, 'bridge-a') }
    );

    driveConfirm(interfaceEndpoint(4, 'Ethernet0/0', 0), networkEndpoint(9, 'bridge-a'));

    await waitFor(() => {
      expect(screen.getByTestId('link-confirm-modal')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('topology-hotplug-banner')).toBeNull();
    expect(get(dragLinkStore).state).toBe('confirming');
  });

  it('allows link confirm on a new NIC for a running IOL node when hotplug is true', async () => {
    const iolNode = {
      ...makeNode(4, 'iol-a', 2, { hotplug: true, max_nics: 8, machine: null }, 2),
      type: 'iol' as const,
      template: 'iol',
    };
    renderCanvas(
      { '4': iolNode },
      { '9': makeNetwork(9, 'bridge-a') }
    );

    driveConfirm(interfaceEndpoint(4, 'Ethernet1/0', 4), networkEndpoint(9, 'bridge-a'));

    await waitFor(() => {
      expect(screen.getByTestId('link-confirm-modal')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('topology-hotplug-banner')).toBeNull();
    expect(get(dragLinkStore).state).toBe('confirming');
  });

  it('allows boot interface links and gates new NICs on a running IOL node when hotplug is false', async () => {
    const iolNode = {
      ...makeNode(4, 'iol-a', 2, { hotplug: false, max_nics: 8, machine: null }, 2),
      type: 'iol' as const,
      template: 'iol',
    };
    renderCanvas(
      { '4': iolNode },
      { '9': makeNetwork(9, 'bridge-a') }
    );

    driveConfirm(interfaceEndpoint(4, 'Ethernet0/0', 0), networkEndpoint(9, 'bridge-a'));

    await waitFor(() => {
      expect(screen.getByTestId('link-confirm-modal')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('topology-hotplug-banner')).toBeNull();

    dragLinkStore.cancel();
    driveConfirm(interfaceEndpoint(4, 'Ethernet1/0', 4), networkEndpoint(9, 'bridge-a'));

    const banner = await screen.findByTestId('topology-hotplug-banner');
    expect(banner).toHaveTextContent('Restart required to change topology');
    expect(banner).toHaveTextContent('iol-a');
    expect(screen.queryByTestId('link-confirm-modal')).toBeNull();
    expect(get(dragLinkStore).state).toBe('idle');
  });

  it('allows link confirm for a stopped non-hotplug node', async () => {
    renderCanvas(
      {
        '1': makeNode(1, 'edge-a', 0, { hotplug: false, max_nics: 8, machine: 'pc' }),
      },
      {
        '9': makeNetwork(9, 'bridge-a'),
      }
    );

    driveConfirm(interfaceEndpoint(1, 'eth0'), networkEndpoint(9, 'bridge-a'));

    await waitFor(() => {
      expect(screen.getByTestId('link-confirm-modal')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('topology-hotplug-banner')).toBeNull();
    expect(get(dragLinkStore).state).toBe('confirming');
  });

  it('allows link confirm for a running hotplug-capable node', async () => {
    renderCanvas(
      {
        '1': makeNode(1, 'edge-a', 2, { hotplug: true, max_nics: 8, machine: 'q35' }),
      },
      {
        '9': makeNetwork(9, 'bridge-a'),
      }
    );

    driveConfirm(interfaceEndpoint(1, 'eth0'), networkEndpoint(9, 'bridge-a'));

    await waitFor(() => {
      expect(screen.getByTestId('link-confirm-modal')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('topology-hotplug-banner')).toBeNull();
    expect(get(dragLinkStore).state).toBe('confirming');
  });
});

describe('TopologyCanvas node-slot link confirmation', () => {
  it('asks for source and target interfaces for node-to-node new-slot links', async () => {
    renderCanvas({
      '1': makeNode(1, 'edge-a', 0, { hotplug: true, max_nics: 8, machine: 'q35' }, 2),
      '2': makeNode(2, 'edge-b', 0, { hotplug: true, max_nics: 8, machine: 'q35' }, 2),
    });

    driveConfirm(nodeSlotEndpoint(1, 'edge-a'), nodeSlotEndpoint(2, 'edge-b'));

    expect(await screen.findByTestId('link-source-interface-select')).toBeInTheDocument();
    expect(screen.getByTestId('link-target-interface-select')).toBeInTheDocument();
  });

  it('asks only for the node-side source interface for node-to-network new-slot links', async () => {
    renderCanvas(
      {
        '1': makeNode(1, 'edge-a', 0, { hotplug: true, max_nics: 8, machine: 'q35' }, 2),
      },
      {
        '9': makeNetwork(9, 'bridge-a'),
      }
    );

    driveConfirm(nodeSlotEndpoint(1, 'edge-a'), networkEndpoint(9, 'bridge-a'));

    expect(await screen.findByTestId('link-source-interface-select')).toBeInTheDocument();
    expect(screen.queryByTestId('link-target-interface-select')).toBeNull();
  });

  it('asks only for the node-side target interface for network-to-node new-slot links', async () => {
    renderCanvas(
      {
        '1': makeNode(1, 'edge-a', 0, { hotplug: true, max_nics: 8, machine: 'q35' }, 2),
      },
      {
        '9': makeNetwork(9, 'bridge-a'),
      }
    );

    driveConfirm(networkEndpoint(9, 'bridge-a'), nodeSlotEndpoint(1, 'edge-a'));

    expect(await screen.findByTestId('link-target-interface-select')).toBeInTheDocument();
    expect(screen.queryByTestId('link-source-interface-select')).toBeNull();
  });

  it('posts the selected unconnected interfaces and omits already connected interfaces', async () => {
    const apiMock = vi.mocked(apiRequest);
    apiMock.mockClear();
    const existingLink: Link = {
      id: 'lnk_001',
      from: { node_id: 1, interface_index: 0 },
      to: { network_id: 9 },
      style_override: null,
      label: '',
      color: '',
      width: '1',
    };
    renderCanvas(
      {
        '1': makeNode(1, 'edge-a', 0, { hotplug: true, max_nics: 8, machine: 'q35' }, 2),
      },
      {
        '9': makeNetwork(9, 'bridge-a'),
      },
      [existingLink]
    );

    driveConfirm(nodeSlotEndpoint(1, 'edge-a'), networkEndpoint(9, 'bridge-a'));

    const select = (await screen.findByTestId('link-source-interface-select')) as HTMLSelectElement;
    expect([...select.options].map((option) => option.value)).toEqual(['1']);
    screen.getByTestId('link-confirm-button').click();

    await waitFor(() => {
      expect(apiMock).toHaveBeenCalledWith(
        '/labs/lab-hotplug/links',
        expect.objectContaining({
          method: 'POST',
          body: expect.objectContaining({
            from: { node_id: 1, interface_index: 1 },
            to: { network_id: 9 },
          }),
        })
      );
    });
  });
});

describe('TopologyCanvas minimap collapse (#273)', () => {
  beforeEach(() => {
    window.localStorage.removeItem('nova-ve.canvas-prefs');
  });

  it('renders collapsed by default with the floating toggle box', async () => {
    renderCanvas({
      '1': makeNode(1, 'edge-a', 0, { hotplug: false, max_nics: 8, machine: 'pc' }),
    });

    const toggle = screen.getByTestId('minimap-toggle');
    expect(toggle.getAttribute('aria-label')).toBe('Show minimap');
    expect(screen.queryByTestId('minimap-frame')).toBeNull();
  });

  it('swaps the minimap into the corner and minimizes back', async () => {
    renderCanvas({
      '1': makeNode(1, 'edge-a', 0, { hotplug: false, max_nics: 8, machine: 'pc' }),
    });

    // Expanding replaces the toggle box with the minimap itself — the
    // minimap carries its own minimize control.
    await fireEvent.click(screen.getByTestId('minimap-toggle'));
    await tick();
    expect(screen.getByTestId('minimap-frame')).toBeInTheDocument();
    expect(screen.queryByTestId('minimap-toggle')).toBeNull();
    const minimize = screen.getByTestId('minimap-minimize');
    expect(minimize.getAttribute('aria-label')).toBe('Hide minimap');
    expect(JSON.parse(window.localStorage.getItem('nova-ve.canvas-prefs') ?? '{}')).toMatchObject({
      minimapExpanded: true
    });

    await fireEvent.click(minimize);
    await tick();
    expect(screen.queryByTestId('minimap-frame')).toBeNull();
    expect(screen.getByTestId('minimap-toggle').getAttribute('aria-label')).toBe('Show minimap');
    expect(JSON.parse(window.localStorage.getItem('nova-ve.canvas-prefs') ?? '{}')).toMatchObject({
      minimapExpanded: false
    });
  });

  it('restores the persisted expanded choice on load', async () => {
    window.localStorage.setItem(
      'nova-ve.canvas-prefs',
      JSON.stringify({ minimapExpanded: true })
    );
    // Simulate a fresh module load: the store reads storage at creation.
    vi.resetModules();
    const { canvasPrefs: freshStore } = await import('$lib/stores/canvasPrefs');
    expect(get(freshStore).minimapExpanded).toBe(true);
  });
});

describe('TopologyCanvas hover focus (#275)', () => {
  const caps = { hotplug: false, max_nics: 8, machine: 'pc' } as TemplateCapabilities;

  it('pulses only the card border itself from white to half-brightness over two seconds', () => {
    const source = readFileSync(
      resolve(process.cwd(), 'src/lib/components/canvas/TopologyCanvas.svelte'),
      'utf8'
    );
    const pulseStyles = source.slice(
      source.indexOf('@keyframes nv-focus-pulse'),
      source.indexOf(':global(.svelte-flow__node.nv-focus-dimmed)', source.indexOf('@keyframes nv-focus-pulse'))
    );

    // #421: the pulse reads tokens whose Dark values are the historical literals.
    expect(pulseStyles).toContain('border-color: var(--focus-pulse-strong)');
    expect(pulseStyles).toContain('border-color: var(--focus-pulse-soft)');
    expect(pulseStyles).toContain('animation: nv-focus-pulse 2s ease-in-out infinite');
    // #670: the card's own border pulses — no outline box outside the rectangle,
    // and never a border-width change (it would shift the port anchors).
    expect(pulseStyles).not.toContain('outline');
    expect(pulseStyles).not.toContain('border-width');
    expect(pulseStyles).not.toContain("[data-testid='node-icon-container']");
  });

  function link(id: string, nodeId: number, networkId: number): Link {
    return {
      id,
      from: { node_id: nodeId, interface_index: 0 },
      to: { network_id: networkId },
      style_override: null,
      label: '',
      color: '',
      width: '1',
    };
  }

  function flowSummary(kind: 'nodes' | 'edges'): Array<{ id: string; class: string | null }> {
    const flow = screen.getByTestId('svelte-flow-mock');
    return JSON.parse(flow.getAttribute(`data-flow-${kind}`) ?? '[]');
  }

  function pulsing(kind: 'nodes' | 'edges', id: string): boolean {
    return flowSummary(kind).find((item) => item.id === id)?.class?.includes('nv-focus-pulse') ?? false;
  }

  function classOf(kind: 'nodes' | 'edges', id: string): string | null {
    return flowSummary(kind).find((item) => item.id === id)?.class ?? null;
  }

  function hoverNode(id: string) {
    screen.getByTestId('svelte-flow-mock').dispatchEvent(
      new CustomEvent('mock-flow-event', { detail: { type: 'nodemouseenter', detail: { node: { id } } } })
    );
  }

  function leaveNode() {
    screen.getByTestId('svelte-flow-mock').dispatchEvent(
      new CustomEvent('mock-flow-event', { detail: { type: 'nodemouseleave', detail: {} } })
    );
  }

  async function openFocusMenu(id: string) {
    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: { type: 'nodecontextmenu', detail: { node: { id }, event: new MouseEvent('contextmenu') } },
    }));
  }

  it('focuses the selected path explicitly and follows topology updates until dismissed', async () => {
    renderCanvas(
      { '1': makeNode(1, 'a', 0, caps), '2': makeNode(2, 'b', 0, caps), '3': makeNode(3, 'c', 0, caps) },
      { '9': makeNetwork(9, 'a'), '8': makeNetwork(8, 'b') },
      [link('l1', 1, 9), link('l2', 2, 9), link('l3', 3, 8)]
    );
    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', {
      detail: { type: 'nodeclick', detail: { node: { id: 'node1' } } },
    }));
    expect(screen.queryByTestId('exit-focus')).not.toBeInTheDocument();
    await openFocusMenu('node1');
    await fireEvent.click(screen.getByTestId('node-menu-focus'));
    expect(screen.getByTestId('exit-focus')).toBeVisible();
    expect(classOf('nodes', 'node1') ?? '').not.toContain('nv-focus-dimmed');
    expect(classOf('nodes', 'node2') ?? '').not.toContain('nv-focus-dimmed');
    expect(classOf('nodes', 'network9') ?? '').not.toContain('nv-focus-dimmed');
    expect(classOf('nodes', 'node3')).toContain('nv-focus-dimmed');
    expect(classOf('edges', 'link:l2') ?? '').not.toContain('nv-focus-dimmed');
    expect(classOf('edges', 'link:l3')).toContain('nv-focus-dimmed');

    labState.setLinks([link('l1', 1, 9), link('l3', 3, 8)]);
    await tick();
    expect(classOf('nodes', 'node2')).toContain('nv-focus-dimmed');
    await fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByTestId('exit-focus')).not.toBeInTheDocument();
    expect(classOf('nodes', 'node3') ?? '').not.toContain('nv-focus-dimmed');
  });

  it('focuses networks, supports the exit control, and opens node information', async () => {
    infoPanels.reset();
    renderCanvas({ '1': makeNode(1, 'a', 0, caps), '2': makeNode(2, 'b', 0, caps) },
      { '9': makeNetwork(9, 'a') }, [link('l1', 1, 9)]);
    await openFocusMenu('network9');
    await fireEvent.click(screen.getByTestId('network-menu-focus'));
    expect(classOf('nodes', 'node1') ?? '').not.toContain('nv-focus-dimmed');
    expect(classOf('nodes', 'node2')).toContain('nv-focus-dimmed');
    await fireEvent.click(screen.getByTestId('exit-focus'));
    expect(classOf('nodes', 'node2') ?? '').not.toContain('nv-focus-dimmed');
    await openFocusMenu('node1');
    await fireEvent.click(screen.getByTestId('node-menu-info'));
    expect(infoPanels._peek()).toEqual(expect.arrayContaining([expect.objectContaining({ kind: 'node', refId: 1 })]));
    infoPanels.reset();
  });

  it('clears focus when switching labs with the same node IDs', async () => {
    const view = renderCanvas({ '1': makeNode(1, 'a', 0, caps), '2': makeNode(2, 'b', 0, caps) });
    await openFocusMenu('node1');
    await fireEvent.click(screen.getByTestId('node-menu-focus'));
    expect(screen.getByTestId('exit-focus')).toBeVisible();
    await view.rerender({ labId: 'another-lab' });
    expect(screen.queryByTestId('exit-focus')).not.toBeInTheDocument();
    expect(classOf('nodes', 'node2') ?? '').not.toContain('nv-focus-dimmed');
  });

  it('pulses the hovered node and its connected nodes; everything else is untouched', async () => {
    renderCanvas(
      {
        '1': makeNode(1, 'edge-a', 0, caps),
        '2': makeNode(2, 'edge-b', 0, caps),
        '3': makeNode(3, 'edge-c', 0, caps),
      },
      { '9': makeNetwork(9, 'bridge-a'), '8': makeNetwork(8, 'bridge-b') },
      [link('l1', 1, 9), link('l2', 2, 9), link('l3', 3, 8)]
    );

    hoverNode('node1');
    await tick();
    await tick();

    // Hovered node + network broker + peer pulse (both endpoint nodes of
    // the node → network → node path).
    expect(pulsing('nodes', 'node1')).toBe(true);
    expect(pulsing('nodes', 'network9')).toBe(true);
    expect(pulsing('nodes', 'node2')).toBe(true);
    // The unrelated island receives no focus class at all.
    expect(classOf('nodes', 'node3')).toBeNull();
    expect(classOf('nodes', 'network8')).toBeNull();
    // Edges are never touched by the revision.
    expect(classOf('edges', 'link:l1')).toBeNull();
    expect(classOf('edges', 'link:l2')).toBeNull();
    expect(classOf('edges', 'link:l3')).toBeNull();

    leaveNode();
    await tick();
    await tick();
    // The clear is debounced by a short grace period (rapid node crossings
    // cancel it); settle past it before asserting the pulse lifted.
    await waitFor(
      () => {
        expect(flowSummary('nodes').every((item) => !item.class?.includes('nv-focus-pulse'))).toBe(true);
      },
      { timeout: 1500 }
    );
  });

  it('does not drop the pulse while the pointer sweeps from one node to another (#275 flicker)', async () => {
    renderCanvas(
      {
        '1': makeNode(1, 'edge-a', 0, caps),
        '2': makeNode(2, 'edge-b', 0, caps),
        '3': makeNode(3, 'edge-c', 0, caps),
      },
      { '9': makeNetwork(9, 'bridge-a'), '8': makeNetwork(8, 'bridge-b') },
      [link('l1', 1, 9), link('l2', 2, 9), link('l3', 3, 8)]
    );

    hoverNode('node1');
    await tick();
    await tick();
    expect(pulsing('nodes', 'node1')).toBe(true);

    // Rapid crossing: leave fires BEFORE the next mouseenter — the debounced
    // clear must not drop the highlight in between.
    leaveNode();
    hoverNode('node2');
    await tick();
    await tick();

    // node2's neighborhood applies immediately: node1/network9 pulse via
    // the shared bridge, node3's island stays untouched.
    expect(pulsing('nodes', 'node1')).toBe(true);
    expect(pulsing('nodes', 'network9')).toBe(true);
    expect(pulsing('nodes', 'node2')).toBe(true);
    expect(pulsing('nodes', 'node3')).toBe(false);

    // The pending clear was cancelled by the enter: past the grace period
    // the node2 focus is still applied (no late wipe).
    await new Promise((resolve) => setTimeout(resolve, 250));
    expect(pulsing('nodes', 'node2')).toBe(true);
    expect(pulsing('nodes', 'node3')).toBe(false);
  });

  it('pulses an isolated hovered node alone', async () => {
    renderCanvas(
      { '1': makeNode(1, 'solo', 0, caps), '2': makeNode(2, 'edge-b', 0, caps) },
      { '8': makeNetwork(8, 'bridge-b') },
      [link('l3', 2, 8)]
    );

    hoverNode('node1');
    await tick();
    await tick();

    expect(pulsing('nodes', 'node1')).toBe(true);
    expect(pulsing('nodes', 'node2')).toBe(false);
    expect(classOf('edges', 'link:l3')).toBeNull();
  });
});

// #306: the canvas read the created link from ``response.data``, but
// POST /labs/{id}/links returns it as ``link`` (and an implicit bridge as
// ``network``), so the optimistic placeholder was never replaced and the
// WebSocket's copy of the same link drew beside it.
describe('TopologyCanvas link creation adopts the create response (#306)', () => {
  const defaultApi = vi.mocked(apiRequest).getMockImplementation()!;

  function link(id: string, from: Link['from'], to: Link['to']): Link {
    return { id, from, to, style_override: null, label: '', color: '', width: '1' };
  }

  const edgeIds = () =>
    (
      JSON.parse(screen.getByTestId('svelte-flow-mock').getAttribute('data-flow-edges') ?? '[]') as Array<{
        id: string;
      }>
    ).map((edge) => edge.id);
  const linkIds = () => get(labState).links.map((entry) => entry.id).sort();

  /**
   * Serve POST /links with the endpoint's real response shape.
   * ``beforeResponding`` stands in for the WebSocket events the backend
   * publishes before the HTTP response goes out.
   */
  function onCreate(
    respond: (body: { from: Link['from']; to: Link['to'] }) => unknown,
    beforeResponding?: () => void
  ) {
    vi.mocked(apiRequest).mockImplementation(async (path: string, options) => {
      if (path === '/labs/lab-hotplug/links') {
        beforeResponding?.();
        return respond((options as { body: { from: Link['from']; to: Link['to'] } }).body) as never;
      }
      return defaultApi(path, options);
    });
  }

  const hotplug = { hotplug: true, max_nics: 8, machine: 'q35' as const };
  const bridge: NetworkData = {
    id: 21,
    name: 'Net 21',
    type: 'bridge',
    left: 0,
    top: 0,
    icon: 'Cloud.png',
    visibility: false,
    implicit: true,
    count: 2
  };

  afterEach(() => {
    vi.mocked(apiRequest).mockImplementation(defaultApi);
  });

  it('draws one link when the WebSocket and the response both announce a node-to-network link', async () => {
    onCreate((body) => {
      const created = link('lnk_101', body.from, body.to);
      labState.upsertLink(created);
      return {
        code: 201,
        status: 'success',
        message: 'Link created successfully.',
        link: created,
        revision: 5
      };
    });
    renderCanvas(
      { '1': makeNode(1, 'edge-a', 0, hotplug, 2) },
      { '9': makeNetwork(9, 'bridge-a') }
    );

    driveConfirm(nodeSlotEndpoint(1, 'edge-a'), networkEndpoint(9, 'bridge-a'));
    (await screen.findByTestId('link-confirm-button')).click();

    await waitFor(() => expect(edgeIds()).toEqual(['link:lnk_101']));
    expect(linkIds()).toEqual(['lnk_101']);
    // The dialog's default choice is the first free interface.
    expect(get(labState).nodes['1'].interfaces[0].network_id).toBe(9);
  });

  it('collapses a node-to-node link into one edge once the bridge and both halves are known', async () => {
    onCreate((body) => {
      const first = link('lnk_201', body.from, { network_id: 21 });
      const second = link('lnk_202', body.to, { network_id: 21 });
      labState.upsertLink(first);
      labState.upsertLink(second);
      return {
        code: 201,
        status: 'success',
        message: 'Link created successfully.',
        link: first,
        network: bridge,
        revision: 6
      };
    });
    renderCanvas({
      '1': makeNode(1, 'edge-a', 0, hotplug, 2),
      '2': makeNode(2, 'edge-b', 0, hotplug, 2)
    });

    driveConfirm(nodeSlotEndpoint(1, 'edge-a'), nodeSlotEndpoint(2, 'edge-b'));
    (await screen.findByTestId('link-confirm-button')).click();

    await waitFor(() => expect(edgeIds()).toEqual(['pair:net21']));
    expect(linkIds()).toEqual(['lnk_201', 'lnk_202']);
    expect(get(labState).networks['21']?.implicit).toBe(true);
  });

  it('asks for a lab reload instead of guessing when the response beats the peer half', async () => {
    onCreate((body) => ({
      code: 201,
      status: 'success',
      message: 'Link created successfully.',
      link: link('lnk_201', body.from, { network_id: 21 }),
      network: bridge,
      revision: 6
    }));
    const reasons: string[] = [];
    labState.reset();
    labState.applySnapshot({
      nodes: { '1': makeNode(1, 'edge-a', 0, hotplug, 2), '2': makeNode(2, 'edge-b', 0, hotplug, 2) },
      networks: {},
      topology: [],
      links: [],
      defaults: { link_style: 'orthogonal' }
    });
    render(CanvasChangedHarness, { props: { labId: 'lab-hotplug', reasons } });

    driveConfirm(nodeSlotEndpoint(1, 'edge-a'), nodeSlotEndpoint(2, 'edge-b'));
    (await screen.findByTestId('link-confirm-button')).click();

    await waitFor(() => expect(reasons).toContain('link-create-reload'));
    // The optimistic line stays until the snapshot lands, so the link does
    // not blink out while the lab reloads.
    expect(edgeIds()).toEqual([expect.stringMatching(/^link:tmp_/)]);
  });
});

describe('TopologyCanvas console shortcut projection and double-click isolation', () => {
  const capabilities = { hotplug: false, max_nics: 8, machine: 'pc' } as TemplateCapabilities;

  it('projects secondConsole and onOpenConsole callback without widening cards', async () => {
    const node1: NodeData = {
      ...makeNode(1, 'R1', 2, capabilities),
      console: 'telnet',
      secondConsole: null,
    };
    const node2: NodeData = {
      ...makeNode(2, 'R2', 2, capabilities),
      console: 'telnet',
      secondConsole: 'vnc',
    };

    labState.reset();
    labState.applySnapshot({
      nodes: { '1': node1, '2': node2 },
      networks: {},
      topology: [],
      links: [],
      defaults: { link_style: 'orthogonal' },
    });

    render(TopologyCanvasConsoleHarness, {
      props: {
        labId: 'lab-console-projection',
      },
    });

    await tick();
    await tick();

    const flow = screen.getByTestId('svelte-flow-mock');
    const nodes = JSON.parse(flow.getAttribute('data-flow-nodes') ?? '[]') as Array<{
      id: string;
      style?: string;
      data?: {
        secondConsole?: string | null;
        hasOnOpenConsole?: boolean;
      };
    }>;

    const flowNode1 = nodes.find((entry) => entry.id === 'node1');
    const flowNode2 = nodes.find((entry) => entry.id === 'node2');
    // #799: nodes rest folded — the projected width is the collapsed
    // squircle (72px) regardless of the expanded card width.
    expect(flowNode1?.style).toBe('width: 72px;');
    expect(flowNode2?.style).toBe('width: 72px;');
    expect(flowNode1?.data?.secondConsole).toBeNull();
    expect(flowNode2?.data?.secondConsole).toBe('vnc');
    expect(flowNode1?.data?.hasOnOpenConsole).toBe(true);
    expect(flowNode2?.data?.hasOnOpenConsole).toBe(true);

    flow.dispatchEvent(
      new CustomEvent('mock-flow-invoke-console', {
        detail: { nodeId: 'node2', mode: 'second' },
      })
    );
    await tick();
    expect(screen.getByTestId('console-events').textContent).toBe('2:second');
  });

  it('prevents node card double-clicks from bubbling to the outer canvas container', async () => {
    const onOpenConsole = vi.fn();
    const outerDblClick = vi.fn();
    const host = document.createElement('div');
    host.addEventListener('dblclick', outerDblClick);
    document.body.appendChild(host);

    try {
      render(CustomNode, {
        target: host,
        props: {
          data: {
            label: 'R1',
            nodeId: 1,
            status: 2,
            console: 'telnet',
            secondConsole: 'vnc',
            interfaces: [],
            onOpenConsole,
          },
        },
      });

      await fireEvent.dblClick(screen.getByTestId('custom-node-card'));
      expect(onOpenConsole).toHaveBeenCalledWith(1, 'primary');
      expect(outerDblClick).not.toHaveBeenCalled();
    } finally {
      host.remove();
    }
  });
});

describe('TopologyCanvas theme artwork (#421)', () => {
  const apiMock = vi.mocked(apiRequest);
  const hotplug = { hotplug: true, max_nics: 8, machine: 'q35' as const };
  const themeCatalog: NodeCatalog = {
    templates: [
      {
        key: 'vyos', type: 'qemu', name: 'VyOS', description: '',
        defaults: { type: 'qemu', template: 'vyos', image: 'vyos-1.4', icon_type: 'router', icon: 'Router.png', cpu: 1, ram: 1024, ethernet: 4, console_type: 'telnet', delay: 0, cpulimit: 1, extras: {} },
        images: [{ image: 'vyos-1.4', name: 'vyos-1.4' }],
        icon_options: ['Router.png'],
      }
    ],
    icon_options: ['Router.png'],
    icon_assets: ['Router.png', 'custom.png'],
    create_fields: [],
    edit_fields: [],
    runtime_editability: { always: [], stopped_only: [], immutable: [] },
  };

  beforeEach(() => {
    window.localStorage.clear();
    appearance.reload();
    appearance.preview(null);
    apiMock.mockImplementation(async (path: string) =>
      path.endsWith('/node-catalog') ? { data: themeCatalog } : { data: {} }
    );
  });

  afterEach(() => {
    appearance.preview(null);
  });

  type IconSummary = { id: string; glyph: string | null; sources: number };
  const icons = () =>
    JSON.parse(screen.getByTestId('svelte-flow-mock').getAttribute('data-flow-icons') ?? '[]') as IconSummary[];
  const nodeIds = () =>
    (JSON.parse(screen.getByTestId('svelte-flow-mock').getAttribute('data-flow-nodes') ?? '[]') as Array<{ id: string }>).map((node) => node.id);

  it('re-projects only the artwork when the rendered theme changes', async () => {
    // An empty node icon means "use template default": the theme choice applies.
    const inherited = makeNode(1, 'edge-a', 0, hotplug, 2);
    inherited.icon = '';
    renderCanvas({ '1': inherited });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith('/labs/lab-hotplug/node-catalog', expect.anything()));
    await waitFor(() => expect(icons()).toEqual([{ id: 'node1', glyph: 'vyos', sources: 1 }]));
    const before = nodeIds();

    appearance.preview({ id: '', name: 'Shield', appearance: 'dark', iconPack: 'network', templateIcons: { 'qemu:vyos': 'glyph:shield' } });
    await waitFor(() => expect(icons()).toEqual([{ id: 'node1', glyph: 'shield', sources: 0 }]));

    appearance.preview({ id: '', name: 'Hardware', appearance: 'light', iconPack: 'hardware', templateIcons: {} });
    await waitFor(() => expect(icons()).toEqual([{ id: 'node1', glyph: 'cpu', sources: 1 }]));

    appearance.preview(null);
    await waitFor(() => expect(icons()).toEqual([{ id: 'node1', glyph: 'vyos', sources: 1 }]));
    expect(nodeIds()).toEqual(before);
  });

  it('passes the theme library icon style and colors to every node (#431)', async () => {
    const inherited = makeNode(4, 'edge-d', 0, hotplug, 2);
    inherited.icon = '';
    renderCanvas({ '4': inherited });
    const styles = () =>
      JSON.parse(screen.getByTestId('svelte-flow-mock').getAttribute('data-flow-icon-styles') ?? '[]');
    await waitFor(() => expect(styles()).toEqual([{ id: 'node4', style: 'flat', colors: 'theme' }]));
    const before = nodeIds();

    appearance.preview({ id: '', name: 'Brand', appearance: 'dark', iconPack: 'library', templateIcons: {}, iconStyle: 'gradient', iconColors: 'brand' });
    await waitFor(() => expect(styles()).toEqual([{ id: 'node4', style: 'gradient', colors: 'brand' }]));
    expect(icons()).toEqual([{ id: 'node4', glyph: 'vyos', sources: 1 }]);
    expect(nodeIds()).toEqual(before);
  });

  it('keeps explicit per-node artwork above the theme template choice', async () => {
    const explicit = makeNode(2, 'edge-b', 0, hotplug, 2);
    explicit.icon = 'custom.png';
    renderCanvas({ '2': explicit });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith('/labs/lab-hotplug/node-catalog', expect.anything()));
    // Explicit artwork first, template default as the load-error fallback.
    await waitFor(() => expect(icons()).toEqual([{ id: 'node2', glyph: 'vyos', sources: 2 }]));

    appearance.activate('light');
    appearance.preview({ id: '', name: 'Shield', appearance: 'dark', iconPack: 'network', templateIcons: { 'qemu:vyos': 'glyph:shield' } });
    await waitFor(() => expect(icons()).toEqual([{ id: 'node2', glyph: 'shield', sources: 1 }]));
  });

  it('replays a theme change made during a node drag when the drag ends', async () => {
    const inherited = makeNode(3, 'edge-c', 0, hotplug, 2);
    inherited.icon = '';
    renderCanvas({ '3': inherited });
    await waitFor(() => expect(apiMock).toHaveBeenCalledWith('/labs/lab-hotplug/node-catalog', expect.anything()));
    await waitFor(() => expect(icons()).toEqual([{ id: 'node3', glyph: 'vyos', sources: 1 }]));
    const flow = screen.getByTestId('svelte-flow-mock');
    const publications = Number(flow.getAttribute('data-node-publications'));
    await fireEvent(flow, new CustomEvent('mock-flow-event', {
      detail: { type: 'nodedragstart', detail: {} },
    }));

    // The theme changes mid-drag: the nodes stay untouched until the drag ends.
    appearance.preview({ id: '', name: 'Shield', appearance: 'dark', iconPack: 'network', templateIcons: { 'qemu:vyos': 'glyph:shield' } });
    await tick();
    await tick();
    expect(icons()).toEqual([{ id: 'node3', glyph: 'vyos', sources: 1 }]);
    expect(Number(flow.getAttribute('data-node-publications'))).toBe(publications);

    // Drag ends without any lab-data change — the artwork must still follow.
    await fireEvent(flow, new CustomEvent('mock-flow-event', {
      detail: {
        type: 'nodedragstop',
        detail: { targetNode: { id: 'node3', position: { x: inherited.left, y: inherited.top } } },
      },
    }));
    await waitFor(() => expect(icons()).toEqual([{ id: 'node3', glyph: 'shield', sources: 0 }]));

    // A drag with no theme change does not republish the artwork layer.
    const settled = Number(flow.getAttribute('data-node-publications'));
    await fireEvent(flow, new CustomEvent('mock-flow-event', {
      detail: { type: 'nodedragstart', detail: {} },
    }));
    await fireEvent(flow, new CustomEvent('mock-flow-event', {
      detail: {
        type: 'nodedragstop',
        detail: { targetNode: { id: 'node3', position: { x: inherited.left, y: inherited.top } } },
      },
    }));
    await tick();
    expect(Number(flow.getAttribute('data-node-publications'))).toBe(settled);
  });
});

describe('TopologyCanvas link inspector entry points (#473)', () => {
  const hotplug = { hotplug: true, max_nics: 8, machine: 'q35' as const };
  const p2p: NetworkData = {
    id: 21, name: 'Net 21', type: 'bridge', left: 0, top: 0, icon: 'Cloud.png',
    visibility: false, implicit: true, count: 2,
  };
  const pairLinks: Link[] = [
    { id: 'lnk_201', from: { node_id: 1, interface_index: 0 }, to: { network_id: 21 }, style_override: null, label: '', color: '', width: '1' },
    { id: 'lnk_202', from: { node_id: 2, interface_index: 1 }, to: { network_id: 21 }, style_override: null, label: '', color: '', width: '1' },
  ];

  function renderPair() {
    return renderCanvas(
      { '1': makeNode(1, 'edge-a', 2, hotplug, 2), '2': makeNode(2, 'edge-b', 2, hotplug, 2) },
      { '21': p2p },
      pairLinks
    );
  }

  async function flowEvent(type: string, detail: unknown) {
    await fireEvent(screen.getByTestId('svelte-flow-mock'), new CustomEvent('mock-flow-event', { detail: { type, detail } }));
  }

  async function openEdgeMenu() {
    await flowEvent('edgecontextmenu', { edge: { id: 'pair:net21' }, event: new MouseEvent('contextmenu') });
  }

  it('offers Link settings and Capture packets in the edge menu and opens the inspector', async () => {
    renderPair();
    await openEdgeMenu();
    expect(screen.getByTestId('edge-menu-link-settings').textContent).toContain('Link settings');
    expect(screen.getByTestId('edge-menu-capture').textContent).toContain('Capture packets');

    await fireEvent.click(screen.getByTestId('edge-menu-link-settings'));
    const inspector = await screen.findByTestId('link-inspector');
    expect(inspector.dataset.edgeId).toBe('pair:net21');
    expect(screen.getByTestId('link-inspector-heading').textContent?.trim()).toBe('edge-a eth0 ↔ edge-b eth1');
    expect(screen.queryByTestId('edge-menu-link-settings')).toBeNull();
    // The selection is kept: the selected-link toolbar is still there.
    expect(screen.getByTestId('selected-link-settings')).toBeTruthy();
  });

  it('Capture packets opens the inspector focused on the Capture section', async () => {
    renderPair();
    await openEdgeMenu();
    await fireEvent.click(screen.getByTestId('edge-menu-capture'));
    await screen.findByTestId('link-inspector');
    await waitFor(() => expect(document.activeElement?.textContent).toBe('Capture'));
  });

  it('opens from the selected-link toolbar and returns focus there on close', async () => {
    renderPair();
    await flowEvent('edgeclick', { edge: { id: 'pair:net21' }, event: new MouseEvent('click') });
    const button = screen.getByTestId('selected-link-settings');
    button.focus();
    await fireEvent.click(button);
    await screen.findByTestId('link-inspector');
    expect(button.getAttribute('aria-pressed')).toBe('true');

    await fireEvent.click(screen.getByTestId('link-inspector-close'));
    await waitFor(() => expect(screen.queryByTestId('link-inspector')).toBeNull());
    expect(document.activeElement).toBe(button);
  });

  it('a locked canvas opens the inspector read-only', async () => {
    renderPair();
    await fireEvent.click(screen.getByLabelText('lock canvas'));
    await openEdgeMenu();
    await fireEvent.click(screen.getByTestId('edge-menu-link-settings'));
    expect((await screen.findByTestId('link-inspector-readonly')).textContent).toContain('The canvas is locked.');
    expect((screen.getByTestId('link-apply') as HTMLButtonElement).disabled).toBe(true);
  });

  it('closes the inspector when its link disappears', async () => {
    renderPair();
    await openEdgeMenu();
    await fireEvent.click(screen.getByTestId('edge-menu-link-settings'));
    await screen.findByTestId('link-inspector');
    labState.setLinks([]);
    await waitFor(() => expect(screen.queryByTestId('link-inspector')).toBeNull());
  });

  it('Escape closes the edge menu', async () => {
    renderPair();
    await openEdgeMenu();
    await fireEvent.keyDown(screen.getByTestId('edge-menu-link-settings'), { key: 'Escape' });
    expect(screen.queryByTestId('edge-menu-link-settings')).toBeNull();
  });
});

describe('Backspace multi-node deletion (#527)', () => {
  async function triggerBeforeDelete(
    nodes: Array<{ id: string }>,
    edges: Array<{ id: string }> = []
  ): Promise<unknown> {
    const mock = screen.getByTestId('svelte-flow-mock');
    return await new Promise((resolve) => {
      mock.dispatchEvent(
        new CustomEvent('mock-before-delete', {
          detail: { nodes, edges, onResult: resolve }
        })
      );
    });
  }

  const emptyCatalogResponse = {
    data: {
      templates: [],
      icon_options: [],
      create_fields: [],
      edit_fields: [],
      runtime_editability: { always: [], stopped_only: [], immutable: [] }
    }
  };

  function seedMultiNodeLab() {
    labState.setLabId('lab-527');
    labState.setRevision(10);
    labState.setNodes({
      '1': { id: 1, name: 'r1', template: 'vyos', type: 'qemu', status: 0, left: 100, top: 100, interfaces: [] },
      '2': { id: 2, name: 'r2', template: 'vyos', type: 'qemu', status: 0, left: 300, top: 100, interfaces: [] },
      '3': { id: 3, name: 'sw1', template: 'iol', type: 'iol', status: 0, left: 200, top: 260, interfaces: [] }
    });
    labState.setNetworks({
      '10': { id: 10, name: 'pnet0', type: 'bridge', left: 400, top: 200 }
    });
    labState.setTopology([
      { source: 'node1', destination: 'node2', network_id: 10, source_label: 'eth0', destination_label: 'eth0' }
    ]);
    labState.setLinks([
      { id: 'link-1', from: { node_id: 1, interface_index: 0 }, to: { network_id: 10 } },
      { id: 'link-2', from: { node_id: 2, interface_index: 0 }, to: { network_id: 10 } },
      { id: 'link-3', from: { node_id: 3, interface_index: 0 }, to: { network_id: 10 } }
    ]);
  }

  it('intercepts Backspace for multiple selected nodes, shows count + names, and deletes via API only after confirm', async () => {
    seedMultiNodeLab();
    const deleteCalls: string[] = [];
    let rev = 10;
    vi.mocked(apiRequest).mockImplementation(async (path: string, init?: { method?: string }) => {
      if (init?.method === 'DELETE') {
        deleteCalls.push(path);
        rev += 1;
        return { revision: rev, data: {} } as never;
      }
      if (path.endsWith('/node-catalog')) {
        return emptyCatalogResponse as never;
      }
      return { data: {} } as never;
    });

    render(TopologyCanvas, { props: { labId: 'lab-527' } });

    // Select 2 nodes + a network + an edge (as a selection rectangle would).
    const allowed = await triggerBeforeDelete(
      [{ id: 'node2' }, { id: 'node1' }, { id: 'network10' }],
      [{ id: 'edge-1' }]
    );

    // Must block SvelteFlow's frontend-only removal.
    expect(allowed).toBe(false);
    expect(deleteCalls).toEqual([]);

    // Confirmation dialog shows count and sorted list of node names (excluding network).
    const dialog = await screen.findByTestId('node-delete-confirm-dialog');
    expect(within(dialog).getByText('Delete 2 nodes?')).toBeTruthy();
    const list = within(dialog).getByTestId('node-delete-confirm-items');
    const items = Array.from(list.querySelectorAll('li')).map((li) => li.textContent?.trim());
    expect(items).toEqual(['r1', 'r2']);
    expect(within(dialog).getByTestId('node-delete-confirm-confirm').textContent?.trim()).toBe(
      'Delete 2 nodes'
    );

    // Pressing Backspace again while the dialog is already open is a no-op.
    expect(await triggerBeforeDelete([{ id: 'node3' }])).toBe(false);
    expect(within(dialog).getByText('Delete 2 nodes?')).toBeTruthy();

    // Confirm triggers real backend DELETE calls and removes nodes + their links.
    await fireEvent.click(within(dialog).getByTestId('node-delete-confirm-confirm'));
    await waitFor(() => expect(screen.queryByTestId('node-delete-confirm-dialog')).toBeNull());

    expect(deleteCalls).toEqual(['/labs/lab-527/nodes/1', '/labs/lab-527/nodes/2']);
    expect(get(labState).revision).toBe(12);
    expect(Object.keys(get(labState).nodes)).toEqual(['3']);
    expect(get(labState).topology).toEqual([]);
    expect(get(labState).links.map((link) => link.id)).toEqual(['link-3']);
  });

  it('canceling Backspace confirmation leaves nodes intact and sends no DELETE', async () => {
    seedMultiNodeLab();
    const deleteCalls: string[] = [];
    vi.mocked(apiRequest).mockImplementation(async (path: string, init?: { method?: string }) => {
      if (init?.method === 'DELETE') {
        deleteCalls.push(path);
      }
      if (path.endsWith('/node-catalog')) {
        return emptyCatalogResponse as never;
      }
      return { data: {} } as never;
    });

    render(TopologyCanvas, { props: { labId: 'lab-527' } });

    const allowed = await triggerBeforeDelete([{ id: 'node1' }]);
    expect(allowed).toBe(false);

    const dialog = await screen.findByTestId('node-delete-confirm-dialog');
    expect(within(dialog).getByText('Delete node "r1"?')).toBeTruthy();
    expect(within(dialog).queryByTestId('node-delete-confirm-items')).toBeNull();

    await fireEvent.click(within(dialog).getByTestId('node-delete-confirm-cancel'));
    await waitFor(() => expect(screen.queryByTestId('node-delete-confirm-dialog')).toBeNull());

    expect(deleteCalls).toEqual([]);
    expect(Object.keys(get(labState).nodes)).toEqual(['1', '2', '3']);
  });

  it('retains failed nodes in state and dialog on partial multi-node delete failure', async () => {
    seedMultiNodeLab();
    vi.mocked(apiRequest).mockImplementation(async (path: string, init?: { method?: string }) => {
      if (init?.method === 'DELETE') {
        if (path.endsWith('/nodes/2')) {
          throw new Error('node 2 busy');
        }
        return { revision: 11, data: {} } as never;
      }
      if (path.endsWith('/node-catalog')) {
        return emptyCatalogResponse as never;
      }
      return { data: {} } as never;
    });

    render(TopologyCanvas, { props: { labId: 'lab-527' } });

    await triggerBeforeDelete([{ id: 'node1' }, { id: 'node2' }]);
    const dialog = await screen.findByTestId('node-delete-confirm-dialog');
    await fireEvent.click(within(dialog).getByTestId('node-delete-confirm-confirm'));

    // Node 1 was deleted; node 2 failed and remains in labState and dialog.
    await waitFor(() => expect(Object.keys(get(labState).nodes)).toEqual(['2', '3']));
    const retryDialog = await screen.findByTestId('node-delete-confirm-dialog');
    expect(within(retryDialog).getByText('Delete node "r2"?')).toBeTruthy();
  });

  it('ignores unsupported delete targets and disables deletion when canvas is locked or in Zen mode', async () => {
    seedMultiNodeLab();
    vi.mocked(apiRequest).mockImplementation(async (path: string) => {
      if (path.endsWith('/node-catalog')) {
        return emptyCatalogResponse as never;
      }
      return { data: {} } as never;
    });
    render(TopologyCanvas, { props: { labId: 'lab-527' } });
    const flowMock = screen.getByTestId('svelte-flow-mock');
    expect(flowMock.getAttribute('deletekey')).toBe('Backspace,Delete');

    // Networks and an unselected edge do not open a confirmation.
    expect(await triggerBeforeDelete([{ id: 'network10' }], [{ id: 'edge-1' }])).toBe(false);
    expect(screen.queryByTestId('node-delete-confirm-dialog')).toBeNull();

    // Locked canvas -> deleteKey disabled and onbeforedelete returns false without dialog.
    await fireEvent.click(screen.getByLabelText('lock canvas'));
    expect(flowMock.getAttribute('deletekey')).toBeNull();
    expect(await triggerBeforeDelete([{ id: 'node1' }])).toBe(false);
    expect(screen.queryByTestId('node-delete-confirm-dialog')).toBeNull();

    // Zen mode -> deleteKey disabled and onbeforedelete returns false without dialog.
    cleanup();
    render(TopologyCanvas, { props: { labId: 'lab-527', zenMode: true } });
    const zenFlowMock = screen.getByTestId('svelte-flow-mock');
    expect(zenFlowMock.getAttribute('deletekey')).toBeNull();
    expect(await triggerBeforeDelete([{ id: 'node1' }])).toBe(false);
    expect(screen.queryByTestId('node-delete-confirm-dialog')).toBeNull();
  });

  it('dismisses the canvas info panel before a focused delete confirmation', async () => {
    seedMultiNodeLab();
    infoPanels.reset();
    render(TopologyCanvas, { props: { labId: 'lab-527' } });
    infoPanels.open('node', 1);
    await triggerBeforeDelete([{ id: 'node1' }]);
    const dialog = await screen.findByTestId('node-delete-confirm-dialog');
    within(dialog).getByTestId('node-delete-confirm-confirm').focus();

    try {
      await fireEvent.keyDown(window, { key: 'Escape' });
      expect(get(infoPanels)).toEqual([]);
      expect(screen.getByTestId('node-delete-confirm-dialog')).toBe(dialog);
    } finally {
      infoPanels.reset();
    }
  });

  it('ignores Backspace when another modal dialog is open', async () => {
    seedMultiNodeLab();
    vi.mocked(apiRequest).mockImplementation(async (path: string) => {
      if (path.endsWith('/node-catalog')) {
        return emptyCatalogResponse as never;
      }
      return { data: {} } as never;
    });
    render(TopologyCanvas, { props: { labId: 'lab-527' } });

    const externalModal = document.createElement('div');
    externalModal.setAttribute('role', 'dialog');
    externalModal.setAttribute('aria-modal', 'true');
    document.body.appendChild(externalModal);
    try {
      expect(await triggerBeforeDelete([{ id: 'node1' }])).toBe(false);
      expect(screen.queryByTestId('node-delete-confirm-dialog')).toBeNull();
    } finally {
      externalModal.remove();
    }
  });
});

describe('TopologyCanvas collapse store resync (#799)', () => {
  const capabilities = { hotplug: true, max_nics: 8, machine: 'q35' } as TemplateCapabilities;

  it('rests cards folded on lab open and forgets the store when nodes or labs change', async () => {
    labState.reset();
    labState.setLabId('lab-a');
    labState.applySnapshot({
      nodes: { '1': makeNode(1, 'R1', 2, capabilities) },
      networks: {},
      topology: [],
      links: [],
      defaults: { link_style: 'orthogonal' },
    });
    render(TopologyCanvas, {
      props: { labId: 'lab-a', consoleSelectorWindows: [], consoleMinimizedWindows: [] },
    });
    await tick();

    // A card left expanded in lab A…
    setCollapseTarget(1, 0, 0);
    flushCollapse();
    expect(collapseCol(1)).toBe(0);

    // …rests folded again when the same node id shows up in another lab.
    labState.reset();
    labState.setLabId('lab-b');
    labState.applySnapshot({
      nodes: { '1': makeNode(1, 'R1', 2, capabilities) },
      networks: {},
      topology: [],
      links: [],
      defaults: { link_style: 'orthogonal' },
    });
    await tick();
    expect(collapseCol(1)).toBe(1);

    // Deleting the node forgets it entirely — no stale entry.
    labState.reset();
    labState.setLabId('lab-b');
    labState.applySnapshot({
      nodes: {},
      networks: {},
      topology: [],
      links: [],
      defaults: { link_style: 'orthogonal' },
    });
    await tick();
    expect(get(collapseCols).has(1)).toBe(false);
  });
});


describe('TopologyCanvas projection fixture (#816)', () => {
  it('publishes the same node, port and edge geometry through the collapse morph', async () => {
    const fixture = makeCanvasProjectionFixture();
    renderCanvas(fixture.nodes, fixture.networks, fixture.links);
    await tick();
    const flow = screen.getByTestId('svelte-flow-mock');

    for (const collapse of [1, 0.5, 0] as const) {
      setCollapseTarget(1, collapse, 0);
      flushCollapse();
      await tick();
      let projected: ReturnType<typeof summarizeCanvasProjection> | undefined;
      flow.dispatchEvent(new CustomEvent('mock-flow-read-projection', {
        detail: {
          onResult: (nodes: Node[], edges: Edge[]) => {
            projected = summarizeCanvasProjection(nodes, edges);
          },
        },
      }));
      expect(projected?.nodes.find(node => node.id === 'node1')?.collapse).toBe(collapse);
      expect(JSON.parse(JSON.stringify(projected))).toEqual(canvasProjectionGolden[`${collapse}`]);
    }
  });
});

describe('TopologyCanvas Escape layers (#814)', () => {
  it('closes the port popover before dismissing info panels in front-to-back order', async () => {
    infoPanels.reset();
    const capabilities = { hotplug: true, max_nics: 8, machine: 'q35' } as TemplateCapabilities;
    renderCanvas({
      '1': makeNode(1, 'Router A', 0, capabilities),
      '2': makeNode(2, 'Router B', 0, capabilities),
    });
    infoPanels.open('node', 1);
    infoPanels.open('node', 2);
    selectedPortInfoStore.set({
      kind: 'interface',
      nodeId: 1,
      interfaceIndex: 0,
      anchorRect: new DOMRect(100, 120, 10, 10),
      interfaceName: 'eth0',
      plannedMac: null,
    });
    await tick();

    try {
      await fireEvent.keyDown(window, { key: 'Escape' });
      expect(get(selectedPortInfoStore)).toBeNull();
      expect(get(infoPanels).map(panel => panel.id)).toEqual(['node:1', 'node:2']);

      await fireEvent.keyDown(window, { key: 'Escape' });
      expect(get(infoPanels).map(panel => panel.id)).toEqual(['node:1']);

      await fireEvent.keyDown(window, { key: 'Escape' });
      expect(get(infoPanels)).toEqual([]);
    } finally {
      infoPanels.reset();
    }
  });
});
