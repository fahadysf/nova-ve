// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { render, screen } from '@testing-library/svelte';
import { describe, expect, it } from 'vitest';
import PortLayer from './PortLayer.svelte';
import type { NodeInterface } from '$lib/types';

const interfaces = [
  { index: 0, name: 'eth0' },
  { index: 1, name: 'eth1' },
] as unknown as NodeInterface[];

describe('PortLayer', () => {
  // Ports render only for real links; an unconnected mgmt interface shows
  // nothing (no badge, no port) and never receives the new-connection slot.
  it('hides the unconnected mgmt interface and steers the slot to a free port', () => {
    render(PortLayer, { props: { nodeId: 1, interfaces, reservedMgmtInterfaceIndex: 0 } });

    expect(screen.queryByTestId('port-mgmt-badge')).toBeNull();
    // eth0 is reserved mgmt, so the slot falls to eth1.
    expect(screen.getByTestId('port-new-connection-handle')).toBeTruthy();
    expect(screen.queryByTestId('port-handle')).toBeNull();
  });

  it('draws plain ports when no management NIC sits among the interfaces', () => {
    render(PortLayer, { props: { nodeId: 1, interfaces } });

    expect(screen.queryByTestId('port-mgmt-badge')).toBeNull();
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
        portPositionsByInterfaceIndex: { 0: { side: 'right', offset: 0.5 } }
      }
    });

    const dot = screen.getByTestId('port-handle');
    expect(dot.style.background).toBe('rgb(255, 136, 0)'); // jsdom normalizes
  });

  // #799: bottom pills sit past the resting name band under the node.
  it('keeps bottom pills past the resting name band', () => {
    render(PortLayer, {
      props: {
        nodeId: 1,
        interfaces,
        connectedInterfaceIndexes: [0],
        portPositionsByInterfaceIndex: { 0: { side: 'bottom' as const, offset: 0.5 } },
      },
    });
    expect(screen.getByTestId('port-pinned-label').style.top).toBe('calc(100% + 28px)');
  });
});
