// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Link status indicators (#473): `deriveEdges` carries each edge's
 * controllable endpoints and its impaired / carrier-down summary;
 * `LinkEdge` renders glyphs in canvas status precedence with a text
 * equivalent, and the receiving `Port` shows a badge.
 */

import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  centerIndicatorPositions,
  createLinkIndicatorGeometry,
  endpointIndicatorOffset,
  LINK_INDICATOR_GEOMETRY_CONTEXT,
  type IndicatorPath,
} from '$lib/services/linkIndicatorGeometry';
import { defaultScheduler } from '$lib/services/router';
import { deriveEdges } from '$lib/services/canvasEdges';
import LinkEdge from '$lib/components/canvas/LinkEdge.svelte';
import Port from '$lib/components/canvas/Port.svelte';
import LinkEdgeKeyboardHarness from './mocks/LinkEdgeKeyboardHarness.svelte';
import { labState } from '$lib/stores/labState';
import { resetCaptureSession, startCapture } from '$lib/services/captureSession';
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

afterEach(() => {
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
  it('keeps every center glyph on an orthogonal bend even with a custom label', async () => {
    const d = 'M 0,0 L 0,50 L 50,50 L 50,100';
    vi.spyOn(defaultScheduler, 'route').mockResolvedValue({ d, bends: 2, lengthPx: 150 });
    const { container } = render(LinkEdge, {
      props: edgeProps({ indicators: { down: true, impaired: true } }, 'WAN'),
    });
    const path = container.querySelector<SVGPathElement>('.svelte-flow__edge-path')!;
    path.getTotalLength = () => 150;
    path.getPointAtLength = (distance) => {
      const point = distance < 50 ? { x: 0, y: distance }
        : distance < 100 ? { x: distance - 50, y: 50 }
        : { x: 50, y: distance - 50 };
      return point as DOMPoint;
    };

    await waitFor(() => {
      expect(path.getAttribute('d')).toBe(d);
      expect(container.querySelector('[data-indicator="down"]')?.getAttribute('transform'))
        .toBe('translate(18, 50)');
      expect(container.querySelector('[data-indicator="impaired"]')?.getAttribute('transform'))
        .toBe('translate(32, 50)');
      expect(container.querySelector('.svelte-flow__edge-label')?.getAttribute('y')).toBe('36');
    });
  });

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

describe('Port badge geometry', () => {
  const source = { x: 0, y: 0 };
  const target = { x: 180, y: 0 };
  const straight: IndicatorPath = { length: 180, pointAt: (distance) => ({ x: distance, y: 0 }) };

  it('positions the same distance beyond the pill at either end of a link', () => {
    expect(endpointIndicatorOffset({ path: straight, atEnd: false, port: source, limit: 90, centerPoints: [{ x: 90, y: 0 }] }, 'right', 8.5, 38, 10))
      .toEqual({ x: 56.5, y: 0 });
    expect(endpointIndicatorOffset({ path: straight, atEnd: true, port: target, limit: 90, centerPoints: [{ x: 90, y: 0 }] }, 'left', 8.5, 38, 10))
      .toEqual({ x: -56.5, y: 0 });
  });

  it('passes the relocated bottom pill while staying on a bent route', () => {
    const path: IndicatorPath = {
      length: 220,
      pointAt: (distance) => ({ x: Math.max(0, distance - 48), y: Math.min(distance, 48) }),
    };
    expect(endpointIndicatorOffset({ path, atEnd: false, port: source, limit: 110, centerPoints: [{ x: 62, y: 48 }] }, 'bottom', 30.5, 30, 10))
      .toEqual({ x: 22.5, y: 48 });
  });

  it('advances further along a diagonal if the badge still intersects the pill', () => {
    const path: IndicatorPath = {
      length: 180,
      pointAt: (distance) => ({ x: distance * 0.98, y: distance * 0.199 }),
    };
    const point = endpointIndicatorOffset({ path, atEnd: false, port: source, limit: 90, centerPoints: [{ x: 90, y: 0 }] }, 'right', 8.5, 38, 10);
    expect(point?.x).toBeCloseTo(57.33);
    expect(point?.y).toBeCloseTo(11.6415);
  });

  it('finds a tighter gap on a constrained link without touching either glyph', () => {
    const tight: IndicatorPath = { ...straight, length: 136 };
    const path = { path: tight, atEnd: false, port: source, limit: 68, centerPoints: [{ x: 68, y: 0 }] };
    expect(endpointIndicatorOffset(path, 'right', 8.5, 38, 10)).toEqual({ x: 52.5, y: 0 });
  });

  it('reports when a link has no on-path space for the endpoint badge', () => {
    expect(endpointIndicatorOffset({ path: straight, atEnd: false, port: source, limit: 34, centerPoints: [{ x: 34, y: 0 }] }, 'left', 8.5, 38, 10))
      .toBeUndefined();
  });

  it('separates center glyphs on either side of a right-angle corner', () => {
    const path: IndicatorPath = {
      length: 100,
      pointAt: (distance) => ({ x: Math.min(distance, 50), y: Math.max(distance - 50, 0) }),
    };
    const [first, second] = centerIndicatorPositions(path, 2).map(({ point }) => point);
    expect(first).toEqual({ x: 40, y: 0 });
    expect(second).toEqual({ x: 50, y: 10 });
  });

  it('delivers a replacement route without clearing a newer publisher', () => {
    const geometry = createLinkIndicatorGeometry();
    const notify = vi.fn();
    const initial = { path: straight, atEnd: false, port: source, limit: 90, centerPoints: [{ x: 90, y: 0 }] };
    const rerouted = { ...initial, atEnd: true, port: target };
    const unsubscribe = geometry.subscribe('lnk_a', notify);
    const clearInitial = geometry.publish('lnk_a', initial);
    const clearRerouted = geometry.publish('lnk_a', rerouted);
    clearInitial();
    expect(notify.mock.calls).toEqual([[undefined], [initial], [rerouted]]);
    clearRerouted();
    expect(notify).toHaveBeenLastCalledWith(undefined);
    unsubscribe();
    geometry.publish('lnk_a', initial);
    expect(notify).toHaveBeenCalledTimes(4);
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

  it.each([
    { side: 'left', inset: 'right', center: 'top' },
    { side: 'right', inset: 'left', center: 'top' },
    { side: 'bottom', inset: 'top', center: 'left' },
    { side: 'top', inset: 'bottom', center: 'left' },
  ] as const)('attaches an impairment badge to the outer edge of a $side pill', ({ side, inset, center }) => {
    labState.setLinks(PAIR);
    const { getByTestId } = render(Port, {
      props: { ...portProps, connected: true, position: { side, offset: 0.5 } },
    });
    const badge = getByTestId('port-indicator');
    expect(badge.textContent).toBe('≈');
    expect(badge.parentElement).toBe(getByTestId('port-pinned-label'));
    expect(badge.style[inset]).toBe('100%');
    expect(badge.style[center]).toBe('50%');
    expect(badge.style.writingMode).toBe('horizontal-tb');
  });

  it('aligns a carrier badge and keeps its port fallback when the route cannot fit it', async () => {
    labState.setLinks([{ ...PAIR[0], control: { ...PAIR[0].control!, up: false } }, PAIR[1]]);
    vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockReturnValue(38);
    vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(10);

    const geometry = createLinkIndicatorGeometry();
    const context = new Map([[LINK_INDICATOR_GEOMETRY_CONTEXT, geometry]]);
    const view = render(Port, { context, props: { ...portProps, connected: true } });
    const badge = () => view.container.querySelector<HTMLElement>('[data-testid="port-indicator"]')!;
    expect(badge().textContent).toBe('⊘');
    expect(badge().style.left).toBe('');

    const path: IndicatorPath = { length: 180, pointAt: (x) => ({ x, y: 0 }) };
    const port = { x: 0, y: 0 };
    geometry.publish(PAIR[0].id, { path, atEnd: false, port, limit: 90, centerPoints: [{ x: 90, y: 0 }] });
    await waitFor(() => expect(badge().style.left).toBe('calc(50% + 56.5px)'));

    const clear = geometry.publish(PAIR[0].id, {
      path, atEnd: false, port, limit: 42, centerPoints: [{ x: 42, y: 0 }],
    });
    await waitFor(() => expect(badge().style.left).toBe(''));
    expect(badge().textContent).toBe('⊘');

    clear();
    expect(badge().textContent).toBe('⊘');
  });

  it('has no badge without saved control', () => {
    labState.setLinks([{ ...PAIR[0], control: undefined }]);
    const { container } = render(Port, { props: portProps });
    expect(container.querySelector('[data-testid="port-indicator"]')).toBeNull();
    expect(container.querySelector('[role="button"]')?.getAttribute('aria-label')).toBe('Port eth1');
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
