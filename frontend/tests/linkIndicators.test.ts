// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Link status indicators (#473): `deriveEdges` carries each edge's
 * controllable endpoints and its impaired / carrier-down summary;
 * `LinkEdge` renders glyphs in canvas status precedence with a text
 * equivalent; the receiving `Port` shows a badge; a WS `link_updated`
 * keeps `control`; the capture session keeps its last PCAP for download.
 */

import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
import { deriveEdges } from '$lib/services/canvasEdges';
import LinkEdge from '$lib/components/canvas/LinkEdge.svelte';
import Port from '$lib/components/canvas/Port.svelte';
import LinkEdgeKeyboardHarness from './mocks/LinkEdgeKeyboardHarness.svelte';
import { labState } from '$lib/stores/labState';
import { createLabWsStores, type LinkChangeEvent } from '$lib/stores/labWs';
import {
  captureSession,
  downloadLastCapture,
  dismissCaptureResult,
  resetCaptureSession,
  startCapture,
} from '$lib/services/captureSession';
import { PCAP_MEDIA_TYPE } from '$lib/services/interfaceCapture';
import type { WsClient, WsHandler, WsMessage } from '$lib/services/wsClient';
import type { Link, NetworkData } from '$lib/types';

const NETWORKS: Record<string, NetworkData> = {
  '10': { id: 10, name: 'p2p', type: 'linux_bridge', left: 0, top: 0, icon: '', visibility: false, implicit: true } as NetworkData,
  '20': { id: 20, name: 'LAN', type: 'linux_bridge', left: 0, top: 0, icon: '', visibility: true } as NetworkData,
};

const PAIR: Link[] = [
  {
    id: 'lnk_b',
    from: { node_id: 2, interface_index: 1 },
    to: { network_id: 10 },
    control: { up: true, delay_ms: 50, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 },
  },
  {
    id: 'lnk_a',
    from: { node_id: 1, interface_index: 0 },
    to: { network_id: 10 },
    control: { up: false, delay_ms: 0, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 },
  },
];
const SPOKE: Link = { id: 'lnk_s', from: { node_id: 3, interface_index: 2 }, to: { network_id: 20 } };

function pcapResponse(packets: string): Response {
  return new Response('pcap-bytes', {
    status: 200,
    headers: {
      'Content-Type': PCAP_MEDIA_TYPE,
      'Content-Disposition': 'attachment; filename="node3-if2-x.pcap"',
      'X-Capture-Stop-Reason': 'duration',
      'X-Capture-Packets': packets,
    },
  });
}

function stubDownload() {
  const createUrl = vi.fn(() => 'blob:pcap');
  vi.stubGlobal('URL', Object.assign(class extends URL {}, {
    createObjectURL: createUrl,
    revokeObjectURL: vi.fn(),
  }));
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  return { click, createUrl };
}

function pendingCapture() {
  vi.stubGlobal('fetch', vi.fn(
    (_url: string, init: RequestInit) =>
      new Promise<Response>((_resolve, reject) => {
        init.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
      })
  ));
}

beforeEach(() => {
  resetCaptureSession();
  labState.reset();
  labState.setLabId('demo.json');
});

afterEach(async () => {
  await new Promise((resolve) => setTimeout(resolve, 5));
  cleanup();
  resetCaptureSession();
  labState.reset();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('deriveEdges endpoints and indicators', () => {
  it('a merged pair edge carries both endpoints in edge orientation and the combined state', () => {
    const [edge] = deriveEdges(PAIR, null, null, NETWORKS);
    const data = edge.data as { endpoints: unknown[]; indicators: Record<string, unknown> };
    expect(edge.id).toBe('pair:net10');
    expect(data.endpoints).toEqual([
      { link_id: 'lnk_a', node_id: 1, interface_index: 0, network_id: 10 },
      { link_id: 'lnk_b', node_id: 2, interface_index: 1, network_id: 10 },
    ]);
    expect(data.indicators).toEqual({ down: true, impaired: true, impaired_summary: '50 ms delay' });
  });

  it('a spoke without a control record is neither down nor impaired', () => {
    const [edge] = deriveEdges([SPOKE], null, null, NETWORKS);
    const data = edge.data as { endpoints: unknown[]; indicators: Record<string, unknown> };
    expect(data.endpoints).toEqual([{ link_id: 'lnk_s', node_id: 3, interface_index: 2, network_id: 20 }]);
    expect(data.indicators).toEqual({ down: false, impaired: false, impaired_summary: '' });
  });
});

function edgeProps(data: Record<string, unknown>, label?: string) {
  return { id: 'link:lnk_s', sourceX: 0, sourceY: 0, targetX: 100, targetY: 0, label, data };
}

function indicatorKinds(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll('[data-indicator]')).map((el) => el.getAttribute('data-indicator') ?? '');
}

describe('LinkEdge glyphs', () => {
  it('renders down, impaired and capturing glyphs in precedence order with text equivalents', async () => {
    pendingCapture();
    startCapture({ labPath: 'demo.json', nodeId: 3, interfaceIndex: 2 }, { interfaceName: 'eth2' });
    const { container } = render(LinkEdge, {
      props: edgeProps({
        endpoints: [{ link_id: 'lnk_s', node_id: 3, interface_index: 2, network_id: 20 }],
        indicators: { down: true, impaired: true, impaired_summary: '1% loss' },
      }),
    });
    expect(indicatorKinds(container)).toEqual(['down', 'capturing', 'impaired']);
    const impaired = container.querySelector('[data-indicator="impaired"]')!;
    expect(impaired.getAttribute('aria-label')).toBe('Impaired: 1% loss');
    expect(impaired.querySelector('title')?.textContent).toBe('Impaired: 1% loss');
    const glyphs = Array.from(container.querySelectorAll('.nv-link-edge-indicator-glyph')).map((el) => el.textContent);
    expect(new Set(glyphs).size).toBe(3);
  });

  it('the capturing glyph only shows for a capture on one of its endpoints in this lab', () => {
    pendingCapture();
    startCapture({ labPath: 'demo.json', nodeId: 9, interfaceIndex: 0 }, { interfaceName: 'eth0' });
    const { container } = render(LinkEdge, {
      props: edgeProps({ endpoints: [{ link_id: 'lnk_s', node_id: 3, interface_index: 2, network_id: 20 }] }),
    });
    expect(indicatorKinds(container)).toEqual([]);
  });

  it('a divergent (missing attachment) edge shows only its own glyph', () => {
    const { container } = render(LinkEdge, {
      props: edgeProps({ divergent: true, last_checked: 'now', indicators: { down: true, impaired: true } }),
    });
    expect(indicatorKinds(container)).toEqual(['divergent']);
    expect(container.querySelector('[data-testid="divergent-glyph"] title')?.textContent)
      .toBe('Declared in lab.json but not present in kernel. Last checked now.');
  });

  it('an orphan implicit half shows the missing-attachment glyph instead of runtime state', () => {
    const { container } = render(LinkEdge, {
      props: edgeProps({ orphan_implicit: true, indicators: { down: true } }),
    });
    expect(indicatorKinds(container)).toEqual(['orphan']);
  });

  it('without the canvas keyboard context the hit area stays out of the tab order', () => {
    const { container } = render(LinkEdge, { props: edgeProps({}) });
    const hitbox = container.querySelector('.nv-link-edge-hitbox')!;
    expect(hitbox.getAttribute('tabindex')).toBeNull();
    expect(hitbox.getAttribute('aria-hidden')).toBe('true');
  });
});

describe('Port badge', () => {
  const portProps = {
    interfaceData: { index: 1, name: 'eth1', network_id: 10, planned_mac: null },
    position: { side: 'right' as const, offset: 0.5 },
    nodeId: 2,
    interfaceIndex: 1,
  };

  it('shows the highest-precedence glyph on the receiving port with every state in its label', () => {
    labState.setLinks([{ ...PAIR[0], control: { up: false, delay_ms: 50, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 } }]);
    const { container } = render(Port, { props: portProps });
    const badge = container.querySelector('[data-testid="port-indicator"]')!;
    expect(badge.getAttribute('data-indicators')).toBe('down impaired');
    expect(badge.textContent).toBe('⊘');
    expect(badge.getAttribute('title')).toBe('Carrier down. Impaired: 50 ms delay');
    expect(container.querySelector('[role="button"]')?.getAttribute('aria-label'))
      .toBe('Port eth1. Carrier down. Impaired: 50 ms delay');
  });

  it('has no badge without saved control', () => {
    labState.setLinks([{ ...PAIR[0], control: undefined }]);
    const { container } = render(Port, { props: portProps });
    expect(container.querySelector('[data-testid="port-indicator"]')).toBeNull();
    expect(container.querySelector('[role="button"]')?.getAttribute('aria-label')).toBe('Port eth1');
  });
});

describe('labWs link_updated', () => {
  it('forwards the whole link, control included, as a patched change', () => {
    const handlers = new Map<string, Set<WsHandler>>();
    const client = {
      connect() {},
      close() {},
      on(type: string, handler: WsHandler) {
        if (!handlers.has(type)) handlers.set(type, new Set());
        handlers.get(type)!.add(handler);
        return () => handlers.get(type)?.delete(handler);
      },
      lastSeq: 0,
      abortController: new AbortController(),
      isOpen: false,
    } as unknown as WsClient;
    const stores = createLabWsStores(client);
    const events: LinkChangeEvent[] = [];
    stores.onLinkChange((event) => events.push(event));
    const link = { ...PAIR[0], state: 'configured' };
    for (const handler of handlers.get('link_updated') ?? []) {
      handler({ type: 'link_updated', payload: { link, revision: 4 } } as WsMessage);
    }
    for (const handler of handlers.get('link_updated') ?? []) {
      handler({ type: 'link_updated', payload: { link: { control: {} } } } as WsMessage);
    }
    expect(events).toEqual([{ kind: 'patched', link }]);
    expect((events[0] as { link: Link }).link.control?.delay_ms).toBe(50);
  });
});

describe('captureSession last result', () => {
  it('keeps the saved PCAP so it can be downloaded again, until dismissed', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => pcapResponse('0')));
    const { click, createUrl } = stubDownload();
    startCapture(
      { labPath: 'demo.json', nodeId: 3, interfaceIndex: 2 },
      { interfaceName: 'eth2', nodeName: 'R3', capturePoint: 'host TAP of R3 eth2' }
    );
    await waitFor(() => expect(get(captureSession)?.status).toBe('saved'));
    // The automatic download still happens once.
    expect(click).toHaveBeenCalledTimes(1);
    const session = get(captureSession)!;
    expect(session.capturePoint).toBe('host TAP of R3 eth2');
    expect(session.result).toMatchObject({ filename: 'node3-if2-x.pcap', packets: 0, stopReason: 'duration' });
    // Node and jsdom each have a Blob class, so check the shape, not the realm.
    expect(session.result?.blob).toMatchObject({ size: 10, type: "application/vnd.tcpdump.pcap" });

    expect(downloadLastCapture()).toBe(true);
    expect(click).toHaveBeenCalledTimes(2);
    expect(createUrl).toHaveBeenLastCalledWith(session.result?.blob);

    dismissCaptureResult();
    expect(downloadLastCapture()).toBe(false);
    expect(click).toHaveBeenCalledTimes(2);
  });

  it('has nothing to download while capturing or after a failure', async () => {
    pendingCapture();
    startCapture({ labPath: 'demo.json', nodeId: 3, interfaceIndex: 2 });
    expect(get(captureSession)?.result).toBeNull();
    expect(downloadLastCapture()).toBe(false);
  });
});

describe('LinkEdge keyboard entry (#473)', () => {
  async function renderHarness() {
    labState.setLinks(PAIR);
    labState.applySnapshot({
      nodes: {
        '1': { id: 1, name: 'R1', interfaces: [{ index: 0, name: 'eth0', network_id: 10 }] },
        '2': { id: 2, name: 'R2', interfaces: [{ index: 0, name: 'eth0', network_id: 0 }, { index: 1, name: 'eth1', network_id: 10 }] },
      } as never,
      networks: NETWORKS,
      topology: [],
      links: PAIR,
      defaults: { link_style: 'orthogonal' },
    });
    const keyboard = { activate: vi.fn(), openMenu: vi.fn() };
    const [edge] = deriveEdges(PAIR, null, null, NETWORKS);
    const view = render(LinkEdgeKeyboardHarness, { props: { keyboard, id: edge.id, data: edge.data as Record<string, unknown> } });
    const hitbox = view.container.querySelector('[data-link-edge-focus]') as SVGElement;
    return { keyboard, hitbox, view };
  }

  it('is a named tab stop: Enter opens Link settings, Shift+F10 opens the edge menu', async () => {
    const { keyboard, hitbox, view } = await renderHarness();
    expect(hitbox.getAttribute('tabindex')).toBe('0');
    expect(hitbox.getAttribute('role')).toBe('button');
    expect(hitbox.getAttribute('aria-label')).toBe('Link R1 eth0 to R2 eth1. Carrier down. Impaired: 50 ms delay');

    await fireEvent.focus(hitbox);
    expect(view.container.querySelector('[data-testid="link-edge-focus-ring"]')).not.toBeNull();

    await fireEvent.keyDown(hitbox, { key: 'Enter' });
    // Compare the element by identity: deep DOM equality walks into window.
    expect(keyboard.activate).toHaveBeenCalledTimes(1);
    expect(keyboard.activate.mock.calls[0][0]).toBe('pair:net10');
    expect(keyboard.activate.mock.calls[0][1] === hitbox).toBe(true);
    await fireEvent.keyDown(hitbox, { key: ' ' });
    expect(keyboard.activate).toHaveBeenCalledTimes(2);
    await fireEvent.keyDown(hitbox, { key: 'F10', shiftKey: true });
    expect(keyboard.openMenu).toHaveBeenCalledTimes(1);
    expect(keyboard.openMenu.mock.calls[0][0]).toBe('pair:net10');
    expect(keyboard.openMenu.mock.calls[0][1] === hitbox).toBe(true);
    await fireEvent.keyDown(hitbox, { key: 'ContextMenu' });
    expect(keyboard.openMenu).toHaveBeenCalledTimes(2);
    await fireEvent.keyDown(hitbox, { key: 'a' });
    expect(keyboard.activate).toHaveBeenCalledTimes(2);

    await fireEvent.blur(hitbox);
    expect(view.container.querySelector('[data-testid="link-edge-focus-ring"]')).toBeNull();
  });
});
