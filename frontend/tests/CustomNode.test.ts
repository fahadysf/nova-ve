// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { consoleIconFor } from '$lib/services/consoleIcons';
import { AppWindow, Globe, Monitor, SquareTerminal, Terminal } from 'lucide-svelte';
import { tick } from 'svelte';

vi.mock('@xyflow/svelte', async () => {
  const LeafStub = (await import('./mocks/LeafStub.svelte')).default;
  return {
    Handle: LeafStub,
    Position: {
      Left: 'left',
      Right: 'right',
    },
  };
});

import CustomNode from '$lib/components/canvas/CustomNode.svelte';
import { dragLinkStore } from '$lib/stores/dragLink';
import { nodeIconSources } from '$lib/services/nodeIcons';
import { collapseCol, flushCollapse } from '$lib/stores/nodeCollapse';

afterEach(() => {
  dragLinkStore.cancel();
  vi.restoreAllMocks();
});

describe('CustomNode', () => {
  it('keeps its connection anchors mounted and reveals them during a link gesture', async () => {
    const { container } = render(CustomNode, { props: { data: {
      label: 'edge', nodeId: 1, interfaces: [{ index: 0, name: 'eth0', network_id: 0 }],
    } } });
    const card = screen.getByTestId('custom-node-card');
    const port = container.querySelector('[data-port-new-connection="true"]');
    expect(screen.getByTestId('port-new-connection-handle')).toHaveClass('port-affordance');
    expect(card).toHaveAttribute('data-link-dragging', 'false');
    dragLinkStore.start({ source: { kind: 'node-slot', nodeId: 2, port: { side: 'right', offset: 0.5 } } });
    await tick();
    expect(card).toHaveAttribute('data-link-dragging', 'true');
    expect(container.querySelector('[data-port-new-connection="true"]')).toBe(port);
    dragLinkStore.cancel();
    await tick();
    expect(card).toHaveAttribute('data-link-dragging', 'false');
  });
  it('tries the registered node icon, then the template icon, and falls back to a larger glyph', async () => {
    const assets = new Set(['custom node.png', 'template.png']);
    const iconSources = nodeIconSources('custom node.png', 'template.png', assets);
    render(CustomNode, { props: { data: { label: 'edge', iconSources } } });
    const icon = screen.getByTestId('node-icon-container');

    const overrideImage = icon.querySelector('img')!;
    expect(overrideImage).toHaveAttribute('src', '/api/list/icons/custom%20node.png');
    await fireEvent.load(overrideImage);
    // #799: the glyph is sized by the morph (--nv-glyph), not fixed utilities.
    expect(overrideImage).toHaveClass('object-contain');
    expect(overrideImage).not.toHaveClass('hidden');
    expect(icon.style.getPropertyValue('--nv-glyph')).not.toBe('');

    await fireEvent.error(overrideImage);
    const templateImage = icon.querySelector('img')!;
    expect(templateImage).toHaveAttribute('src', '/api/list/icons/template.png');

    await fireEvent.error(templateImage);
    expect(icon.querySelector('img')).toBeNull();
    expect(icon.querySelector('svg')).not.toBeNull();
  });

  it('swaps only the artwork for a theme fallback glyph, keeping card, outline and handles (#421)', async () => {
    // A port renders only when a LINK references the interface — network_id
    // alone is not wiring, so connectivity comes from connectedInterfaceIndexes.
    const node = {
      label: 'sw1', nodeId: 7, type: 'iol',
      interfaces: [{ index: 0, name: 'eth0', network_id: 9 }],
      connectedInterfaceIndexes: [0],
    };
    const before = render(CustomNode, { props: { data: { ...node } } });
    const reference = before.container.querySelector('[data-testid="custom-node-card"]')!;
    expect(reference.querySelector('[data-testid="node-icon-container"] svg')!.classList.contains('lucide-router')).toBe(true);

    const { container } = render(CustomNode, { props: { data: {
      ...node, fallbackGlyph: 'waypoints', iconSources: ['/api/list/icons/missing.png'],
    } } });
    const card = screen.getAllByTestId('custom-node-card')[1];
    const icon = card.querySelector('[data-testid="node-icon-container"]')!;
    const glyph = icon.querySelector('svg')!;
    expect(glyph.classList.contains('lucide-waypoints')).toBe(true);
    expect(glyph).toHaveClass('shrink-0');
    // The image still owns the box until it fails; the glyph is the fallback.
    const image = icon.querySelector('img')!;
    expect(image).toHaveAttribute('src', '/api/list/icons/missing.png');
    await fireEvent.error(image);
    expect(icon.querySelector('img')).toBeNull();
    expect(icon.querySelector('svg')).toBe(glyph);

    // Card classes, icon-box classes (incl. run-state ring), child structure
    // and port handles are identical to the untouched card.
    expect(card.className).toBe(reference.className);
    expect(icon.className).toBe(reference.querySelector('[data-testid="node-icon-container"]')!.className);
    expect([...card.children].map((child) => `${child.tagName}:${child.childElementCount}`)).toEqual(
      [...reference.children].map((child) => `${child.tagName}:${child.childElementCount}`)
    );
    expect(container.querySelectorAll('[data-testid="port-handle"]')).toHaveLength(1);
    expect(before.container.querySelectorAll('[data-testid="port-handle"]')).toHaveLength(1);
  });

  it('draws a library icon (#431) in the canvas node box without changing the card', () => {
    const node = { label: 'xr1', nodeId: 3, type: 'qemu', interfaces: [] };
    const classic = render(CustomNode, { props: { data: { ...node } } });
    const library = render(CustomNode, {
      props: { data: { ...node, fallbackGlyph: 'cisco-iosxr', iconStyle: 'flat', iconColors: 'theme' } }
    });
    const [before, after] = screen.getAllByTestId('node-icon-container');
    expect(before.querySelector('svg')!.classList.contains('lucide-server')).toBe(true);
    const icon = after.querySelector('[data-library-icon="cisco-iosxr"]')!;
    expect(icon).toHaveClass('inline-flex');
    expect(after.className).toBe(before.className);
    expect(library.container.querySelector('[data-testid="custom-node-card"]')!.className).toBe(
      classic.container.querySelector('[data-testid="custom-node-card"]')!.className
    );
  });

  it('ignores unknown fallback glyphs and keeps the type glyph', () => {
    render(CustomNode, { props: { data: { label: 'vm', type: 'docker', fallbackGlyph: 'not-a-glyph' } } });
    const glyph = screen.getByTestId('node-icon-container').querySelector('svg')!;
    expect(glyph.classList.contains('lucide-container')).toBe(true);
  });

  it('uses the template for inherited or unregistered node icons', () => {
    const assets = new Set(['template.png']);
    const expected = ['/api/list/icons/template.png'];
    expect(nodeIconSources('', 'template.png', assets)).toEqual(expected);
    expect(nodeIconSources('legacy.png', 'template.png', assets)).toEqual(expected);
    expect(nodeIconSources('template.png', 'template.png', assets)).toEqual(expected);
    expect(nodeIconSources('legacy.png', 'missing.png', assets)).toEqual([]);
  });

  it('shows hostname only on the node face without template metadata', () => {
    render(CustomNode, {
      props: {
        data: {
          label: 'edge-router-core-01',
          status: 2,
          type: 'qemu',
          template: 'vyos',
          console: 'telnet',
          nodeId: 1,
          interfaces: [],
        },
      },
    });

    // The name appears twice by design (#799): the in-card title and the
    // idle-state label under the folded squircle.
    expect(screen.getAllByText('edge-router-core-01')).toHaveLength(2);
    expect(screen.queryByText('vyos')).toBeNull();
    expect(screen.queryByText('QEMU')).toBeNull();
    expect(screen.queryByText('running')).toBeNull();
    expect(screen.queryByTestId('node-status-indicator')).toBeNull();
  });

  it('renders connected interfaces plus one dotted new-connection handle', () => {
    render(CustomNode, {
      props: {
        data: {
          label: 'edge-router-core-01',
          status: 2,
          nodeId: 1,
          connectedInterfaceIndexes: [1],
          interfaces: [
            { index: 0, name: 'eth0', network_id: 0 },
            { index: 1, name: 'eth1', network_id: 9 },
            { index: 2, name: 'eth2', network_id: 0 },
          ],
        },
      },
    });

    expect(screen.getAllByTestId('port-handle')).toHaveLength(1);
    expect(screen.getAllByTestId('port-new-connection-handle')).toHaveLength(1);
    expect(screen.getByText('eth1')).toBeInTheDocument();
    expect(screen.queryByText('eth0')).toBeNull();
    expect(screen.queryByText('eth2')).toBeNull();
  });

  it('places the dotted new-connection handle at the canvas-nudged position (#258)', () => {
    const { container } = render(CustomNode, {
      props: {
        data: {
          label: 'edge-router-core-01',
          status: 2,
          nodeId: 1,
          connectedInterfaceIndexes: [1],
          newConnectionPortPosition: { side: 'left', offset: 0.25 },
          interfaces: [
            { index: 0, name: 'eth0', network_id: 0 },
            { index: 1, name: 'eth1', network_id: 9 },
          ],
        },
      },
    });

    const slot = container.querySelector('[data-port-new-connection="true"]');
    expect(slot).not.toBeNull();
    expect(slot!.getAttribute('data-port-side')).toBe('left');
    expect(slot!.getAttribute('data-port-offset')).toBe('0.2500');
  });

  it('binds connected node handles to their persisted link endpoint', () => {
    render(CustomNode, {
      props: {
        data: {
          label: 'edge-router-core-01',
          status: 2,
          nodeId: 1,
          connectedInterfaceIndexes: [1],
          portRefsByInterfaceIndex: {
            '1': { linkId: 'lnk_004', endpointKey: 'from' },
          },
          interfaces: [
            { index: 1, name: 'eth1', network_id: 9 },
          ],
        },
      },
    });

    const portWrapper = screen.getByTestId('port-handle').closest('[data-port-link-id]');
    expect(portWrapper).toHaveAttribute('data-port-link-id', 'lnk_004');
    expect(portWrapper).toHaveAttribute('data-port-endpoint-key', 'from');
  });

  it('hides the dotted new-connection handle when no unused interface remains', () => {
    render(CustomNode, {
      props: {
        data: {
          label: 'edge-router-core-01',
          status: 2,
          nodeId: 1,
          connectedInterfaceIndexes: [0, 1],
          interfaces: [
            { index: 0, name: 'eth0', network_id: 9 },
            { index: 1, name: 'eth1', network_id: 10 },
          ],
        },
      },
    });

    expect(screen.getAllByTestId('port-handle')).toHaveLength(2);
    expect(screen.queryByTestId('port-new-connection-handle')).toBeNull();
  });

  it('ignores the legacy persisted port_position — auto-positioning only (#258)', async () => {
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue({
      x: 0,
      y: 0,
      left: 0,
      top: 0,
      right: 100,
      bottom: 100,
      width: 100,
      height: 100,
      toJSON: () => ({}),
    } as DOMRect);

    render(CustomNode, {
      props: {
        data: {
          label: 'pa-vm-01',
          status: 2,
          nodeId: 1,
          interfaces: [
            // Stale manual placement from the removed ctrl+drag feature must
            // not be honored; unconnected ports use the canonical default.
            { index: 0, name: 'eth0', network_id: 0, port_position: { side: 'bottom', offset: 0.9 } },
          ],
        },
      },
    });

    const portWrapper = document.querySelector(
      '[data-port-node-id="1"][data-port-interface-index="0"]'
    ) as HTMLElement | null;
    expect(portWrapper).not.toBeNull();
    // placeInterfaces(1) → t=0.5, the start of the "bottom" quadrant.
    expect(portWrapper).toHaveAttribute('data-port-side', 'bottom');
    expect(portWrapper?.getAttribute('data-port-offset')).toBe('0.0000');

    // A full ctrl+drag gesture must not persist any placement: the port may
    // follow the cursor as a link-drag preview, but settles back to the
    // canonical auto position once the gesture ends.
    portWrapper?.dispatchEvent(
      new MouseEvent('mousedown', {
        button: 0,
        ctrlKey: true,
        bubbles: true,
        cancelable: true,
        clientX: 100,
        clientY: 50,
      })
    );
    await tick();
    window.dispatchEvent(
      new MouseEvent('mousemove', {
        bubbles: true,
        cancelable: true,
        clientX: 50,
        clientY: -5,
      })
    );
    await tick();
    window.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true }));
    await tick();

    const settled = document.querySelector(
      '[data-port-node-id="1"][data-port-interface-index="0"]'
    ) as HTMLElement | null;
    expect(settled).toHaveAttribute('data-port-side', 'bottom');
    expect(settled?.getAttribute('data-port-offset')).toBe('0.0000');
  });
});

describe('CustomNode netbird-style card visuals (#254)', () => {
  it('renders the flat neutral card with status dot and quiet secondary line', () => {
    render(CustomNode, {
      props: {
        data: {
          label: 'edge-router-core-01',
          status: 2,
          type: 'qemu',
          console: 'telnet',
          nodeId: 1,
          interfaces: [
            { index: 0, name: 'eth0', network_id: 0 },
            { index: 1, name: 'eth1', network_id: 0 },
          ],
        },
      },
    });

    // Neutral card surface (not the old status-colored borders).
    const card = screen.getByTestId('custom-node-card');
    expect(card).toHaveClass('bg-[var(--card-canvas-bg)]');
    expect(card).not.toHaveClass('border-emerald-500/80');

    // #799: status is carried by the icon ring — the in-card dot is gone,
    // and the idle name rides under the squircle (never the legacy testid).
    expect(screen.queryByTestId('node-status-dot')).toBeNull();
    expect(screen.queryByTestId('node-status-indicator')).toBeNull();
    expect(screen.getByTestId('node-icon-container')).toHaveClass(
      'shadow-[0_0_0_2px_rgb(var(--emerald-400-rgb))]'
    );

    // Secondary line: NIC count + console, no template/type metadata.
    expect(screen.getByText('2 NICs · telnet')).toBeInTheDocument();
    expect(screen.queryByText('vyos')).toBeNull();
    expect(screen.queryByText('qemu')).toBeNull();
  });

  it('never renders the in-card status dot, in any lifecycle state (#799)', () => {
    const stopped = render(CustomNode, {
      props: { data: { label: 'n1', status: 0, nodeId: 1, interfaces: [] } },
    });
    expect(screen.queryByTestId('node-status-dot')).toBeNull();
    expect(screen.getByTestId('node-icon-container')).toHaveClass('shadow-[0_0_0_2px_rgb(var(--gray-500-rgb))]');
    stopped.unmount();

    render(CustomNode, {
      props: {
        data: { label: 'n1', status: 0, transientStatus: 'starting', nodeId: 1, interfaces: [] },
      },
    });
    expect(screen.queryByTestId('node-status-dot')).toBeNull();
    expect(screen.getByTestId('node-icon-container')).toHaveClass('shadow-[0_0_0_2px_rgb(var(--amber-300-rgb))]');
  });
});

describe('CustomNode icon-container run-state outline (#274)', () => {
  it('rings the icon container green while running', () => {
    render(CustomNode, {
      props: { data: { label: 'n1', status: 2, nodeId: 1, interfaces: [] } },
    });

    // #421: the ring reads the palette channel (emerald-400 = #34d399 in Dark).
    const icon = screen.getByTestId('node-icon-container');
    expect(icon).toHaveClass('shadow-[0_0_0_2px_rgb(var(--emerald-400-rgb))]');
    expect(icon).not.toHaveClass('shadow-[0_0_0_2px_rgb(var(--gray-500-rgb))]');
  });

  it('rings grey when stopped and amber while transitioning', () => {
    const stopped = render(CustomNode, {
      props: { data: { label: 'n1', status: 0, nodeId: 1, interfaces: [] } },
    });
    expect(screen.getByTestId('node-icon-container')).toHaveClass('shadow-[0_0_0_2px_rgb(var(--gray-500-rgb))]');
    stopped.unmount();

    render(CustomNode, {
      props: {
        data: { label: 'n1', status: 0, transientStatus: 'stopping', nodeId: 1, interfaces: [] },
      },
    });
    expect(screen.getByTestId('node-icon-container')).toHaveClass('shadow-[0_0_0_2px_rgb(var(--amber-300-rgb))]');
  });

  it('keeps the outline off the card border — no layout-bearing status classes on the card', () => {
    render(CustomNode, {
      props: { data: { label: 'n1', status: 2, nodeId: 1, interfaces: [] } },
    });

    const card = screen.getByTestId('custom-node-card');
    expect(card.className).not.toContain('shadow-');
    expect(card.className).toContain('border-[var(--card-canvas-border)]');
  });
});

describe('CustomNode console shortcut buttons and dblclick launch', () => {
  it('maps console protocols to the specified icon mapping', () => {
    expect(consoleIconFor('telnet')).toBe(Terminal);
    expect(consoleIconFor('serial')).toBe(Terminal);
    expect(consoleIconFor('ssh')).toBe(SquareTerminal);
    expect(consoleIconFor('vnc')).toBe(Monitor);
    expect(consoleIconFor('rdp')).toBe(AppWindow);
    expect(consoleIconFor('http')).toBe(Globe);
    expect(consoleIconFor('https')).toBe(Globe);
    expect(consoleIconFor('unknown')).toBe(Terminal);
  });

  it('renders primary and optional second console buttons and isolates dblclick', async () => {
    const onOpenConsole = vi.fn();
    const onLifecycleAction = vi.fn();
    render(CustomNode, {
      props: {
        data: {
          label: 'R1',
          nodeId: 7,
          status: 2,
          console: 'ssh',
          secondConsole: 'https',
          interfaces: [{ index: 0, name: 'eth0', network_id: 0 }],
          onOpenConsole,
          onLifecycleAction,
        },
      },
    });

    const primaryBtn = screen.getByTestId('node-console-primary-button');
    const secondBtn = screen.getByTestId('node-console-second-button');
    expect(primaryBtn).toHaveAttribute('aria-label', 'Open primary ssh console for R1');
    expect(secondBtn).toHaveAttribute('aria-label', 'Open second https console for R1');
    expect(primaryBtn).toHaveClass('nodrag', 'h-[17px]', 'w-[17px]');
    expect(secondBtn).toHaveClass('nodrag', 'h-[17px]', 'w-[17px]');

    await fireEvent.click(primaryBtn);
    expect(onOpenConsole).toHaveBeenLastCalledWith(7, 'primary');
    await fireEvent.click(secondBtn);
    expect(onOpenConsole).toHaveBeenLastCalledWith(7, 'second');

    onOpenConsole.mockClear();
    await fireEvent.dblClick(primaryBtn);
    await fireEvent.dblClick(secondBtn);
    await fireEvent.dblClick(screen.getByTestId('node-lifecycle-button'));
    await fireEvent.dblClick(screen.getByTestId('node-info-button'));
    await fireEvent.dblClick(screen.getByTestId('port-new-connection-handle'));
    expect(onOpenConsole).not.toHaveBeenCalled();

    await fireEvent.dblClick(screen.getByTestId('custom-node-card'));
    expect(onOpenConsole).toHaveBeenCalledTimes(1);
    expect(onOpenConsole).toHaveBeenCalledWith(7, 'primary');
  });

  it('renders only primary console button when secondConsole is null on a running node', () => {
    render(CustomNode, {
      props: {
        data: {
          label: 'R2',
          nodeId: 8,
          status: 2,
          console: 'telnet',
          secondConsole: null,
          interfaces: [],
        },
      },
    });

    expect(screen.getByTestId('node-console-primary-button')).toHaveAttribute(
      'aria-label',
      'Open primary telnet console for R2'
    );
    expect(screen.queryByTestId('node-console-second-button')).toBeNull();
  });

  it('omits console shortcuts and ignores blank-body dblclick on stopped nodes', async () => {
    const onOpenConsole = vi.fn();
    render(CustomNode, {
      props: {
        data: {
          label: 'R3',
          nodeId: 9,
          status: 0,
          console: 'telnet',
          secondConsole: 'vnc',
          interfaces: [],
          onOpenConsole,
        },
      },
    });

    expect(screen.queryByTestId('node-console-primary-button')).toBeNull();
    expect(screen.queryByTestId('node-console-second-button')).toBeNull();

    await fireEvent.dblClick(screen.getByTestId('custom-node-card'));
    expect(onOpenConsole).not.toHaveBeenCalled();
  });

  it('omits console shortcuts and ignores blank-body dblclick on transitioning nodes', async () => {
    const onOpenConsole = vi.fn();
    const { rerender } = render(CustomNode, {
      props: {
        data: {
          label: 'R4',
          nodeId: 10,
          status: 2,
          transientStatus: 'stopping',
          console: 'telnet',
          secondConsole: 'vnc',
          interfaces: [],
          onOpenConsole,
        },
      },
    });

    expect(screen.queryByTestId('node-console-primary-button')).toBeNull();
    expect(screen.queryByTestId('node-console-second-button')).toBeNull();
    await fireEvent.dblClick(screen.getByTestId('custom-node-card'));
    expect(onOpenConsole).not.toHaveBeenCalled();

    await rerender({
      data: {
        label: 'R4',
        nodeId: 10,
        status: 0,
        transientStatus: 'starting',
        console: 'telnet',
        secondConsole: 'vnc',
        interfaces: [],
        onOpenConsole,
      },
    });

    expect(screen.queryByTestId('node-console-primary-button')).toBeNull();
    expect(screen.queryByTestId('node-console-second-button')).toBeNull();
    await fireEvent.dblClick(screen.getByTestId('custom-node-card'));
    expect(onOpenConsole).not.toHaveBeenCalled();
  });
});

// ──────────────────────────────────────────────────────────────────────────
// #436 — opt-in host badge. The canvas passes hostLabel only when the user
// asked for badges and the node read model carries a cluster placement;
// standalone nodes never get one.
// ──────────────────────────────────────────────────────────────────────────

describe('CustomNode host badge (#436)', () => {
  it('renders the assigned compute host label with a tooltip', () => {
    render(CustomNode, {
      props: {
        data: { label: 'edge-a', nodeId: 1, status: 2, interfaces: [], hostLabel: 'Host B' },
      },
    });

    const badge = screen.getByTestId('node-host-badge');
    expect(badge).toHaveTextContent('Host B');
    expect(badge).toHaveAttribute('title', 'Compute host: Host B');
    // Badge is text + icon, never color alone.
    expect(badge.querySelector('svg')).not.toBeNull();
  });

  it('shows no badge without a host label (standalone / opt-in off)', () => {
    render(CustomNode, {
      props: {
        data: { label: 'edge-a', nodeId: 1, status: 0, interfaces: [], hostLabel: null },
      },
    });

    expect(screen.queryByTestId('node-host-badge')).toBeNull();
    expect(screen.getByText('0 NICs · telnet')).toBeInTheDocument();
  });

  it('keeps the NIC · console line readable with a long host name', () => {
    render(CustomNode, {
      props: {
        data: {
          label: 'edge-a', nodeId: 1, status: 2, interfaces: [],
          hostLabel: 'a-very-long-compute-host-name',
        },
      },
    });

    const badge = screen.getByTestId('node-host-badge');
    const label = badge.querySelector('span')!;
    expect(label).toHaveClass('truncate');
    expect(badge.closest('div')).toHaveClass('overflow-hidden');
  });
});

describe('CustomNode collapse interaction guards (#799)', () => {
  it('refolds an expanded card once a link drag ends with the pointer elsewhere', async () => {
    render(CustomNode, { props: { data: { label: 'r1', nodeId: 301, collapse: 0 } } });
    await tick();
    // The drag ended (store idle) and no mouseleave ever fired on the source
    // card — the drag-end guard must fold it anyway.
    flushCollapse();
    expect(collapseCol(301)).toBe(1);
  });

  it('keeps a hovered card unfolded when the drag ends over it', async () => {
    render(CustomNode, { props: { data: { label: 'r2', nodeId: 302, collapse: 0 } } });
    const card = screen.getByTestId('custom-node-card');
    await fireEvent.mouseEnter(card);
    dragLinkStore.start({ source: { kind: 'node-slot', nodeId: 302, port: { side: 'right', offset: 0.5 } } });
    await tick();
    dragLinkStore.cancel();
    await tick();
    flushCollapse();
    expect(collapseCol(302)).toBe(0);
  });

  it('unfolds from keyboard focus and refolds when focus leaves', async () => {
    render(CustomNode, { props: { data: { label: 'r3', nodeId: 303, collapse: 1 } } });
    const card = screen.getByTestId('custom-node-card');
    await fireEvent.focusIn(card);
    flushCollapse();
    expect(collapseCol(303)).toBe(0);
    await fireEvent.focusOut(card);
    flushCollapse();
    expect(collapseCol(303)).toBe(1);
  });
});
