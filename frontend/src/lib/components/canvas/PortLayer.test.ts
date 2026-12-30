// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { cleanup, render, screen } from '@testing-library/svelte';
import { describe, expect, it } from 'vitest';
import PortLayer from './PortLayer.svelte';
import type { NodeInterface } from '$lib/types';

const interfaces = [
  { index: 0, name: 'eth0' },
  { index: 1, name: 'eth1' },
] as unknown as NodeInterface[];

describe('PortLayer', () => {
  it('marks the interface the management NIC occupies', () => {
    render(PortLayer, { props: { nodeId: 1, interfaces, reservedMgmtInterfaceIndex: 0 } });

    expect(screen.getByTestId('port-mgmt-badge').getAttribute('title')).toBe('eth0 is the management NIC');
  });

  it('draws plain ports when no management NIC sits among the interfaces', () => {
    render(PortLayer, { props: { nodeId: 1, interfaces } });

    expect(screen.queryByTestId('port-mgmt-badge')).toBeNull();
  });

  // #799: the mgmt pill takes no link — it folds away with the rectangle.
  it('fades the mgmt pill while the node is folded', () => {
    render(PortLayer, {
      props: { nodeId: 1, interfaces, reservedMgmtInterfaceIndex: 0, collapse: 1 }
    });

    expect(screen.getByTestId('port-mgmt-badge').style.opacity).toBe('0');
  });

  it('keeps the mgmt pill visible on the expanded card', () => {
    render(PortLayer, {
      props: { nodeId: 1, interfaces, reservedMgmtInterfaceIndex: 0, collapse: 0 }
    });

    expect(screen.getByTestId('port-mgmt-badge').style.opacity).toBe('1');
  });

  // #799: connected ports hand their resolved edge stroke to the port dot.
  it('threads the connection-point stroke ref to connected ports', () => {
    render(PortLayer, {
      props: {
        nodeId: 1,
        interfaces,
        connectedInterfaceIndexes: [0],
        portRefsByInterfaceIndex: {
          0: { linkId: 'l1', endpointKey: 'from', stroke: '#ff8800' }
        },
        portPositionsByInterfaceIndex: { 0: { side: 'right', offset: 0.5 } },
        collapse: 1
      }
    });

    const dot = screen.getByTestId('port-handle');
    expect(dot.style.background).toBe('rgb(255, 136, 0)'); // jsdom normalizes
  });

  // #799: bottom pills slide past the idle-name band while folded, with
  // their status markers riding beside them.
  it('relocates bottom pills past the idle-name band while folded', () => {
    const props = {
      nodeId: 1,
      interfaces,
      connectedInterfaceIndexes: [0],
      portPositionsByInterfaceIndex: { 0: { side: 'bottom' as const, offset: 0.5 } },
    };

    render(PortLayer, { props: { ...props, collapse: 1 } });
    expect(screen.getByTestId('port-pinned-label').style.top).toBe('calc(100% + 28px)');
    cleanup();

    render(PortLayer, { props: { ...props, collapse: 0 } });
    expect(screen.getByTestId('port-pinned-label').style.top).toBe('calc(100% + 6px)');
  });
});
