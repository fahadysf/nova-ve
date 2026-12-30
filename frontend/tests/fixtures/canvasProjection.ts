// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { Edge, Node } from '@xyflow/svelte';
import type { LabSnapshot } from '$lib/stores/labState';
import type { NetworkData, NodeData } from '$lib/types';

function device(id: number, name: string, left: number, top: number): NodeData {
  return {
    id, name, left, top, type: 'qemu', template: 'vyos', image: 'vyos',
    status: 0, console: 'telnet', ethernet: 3, ram: 512, cpu: 1, delay: 0, icon: '',
    interfaces: Array.from({ length: 3 }, (_, index) => ({
      index, name: `eth${index}`, network_id: 0,
    })),
  };
}

function bridge(id: number, name: string, left: number, top: number, implicit = false): NetworkData {
  return {
    id, name, left, top, implicit, type: 'bridge', width: 100, icon: '',
    visibility: !implicit, count: 0,
  };
}

export function makeCanvasProjectionFixture(): LabSnapshot {
  return {
    nodes: {
      '1': device(1, 'West router', 100, 110),
      '2': device(2, 'East router', 500, 290),
    },
    networks: {
      '7': bridge(7, 'Shared network', 265, 135),
      '8': bridge(8, 'Implicit peer', 340, 230, true),
      '9': bridge(9, 'Orphan peer', 625, 135, true),
    },
    links: [
      { id: 'shared', from: { node_id: 1, interface_index: 1 }, to: { network_id: 7 } },
      { id: 'west', from: { node_id: 1, interface_index: 0 }, to: { network_id: 8 }, color: '#9966aa' },
      { id: 'east', from: { node_id: 2, interface_index: 0 }, to: { network_id: 8 } },
      { id: 'orphan', from: { node_id: 2, interface_index: 1 }, to: { network_id: 9 }, style_override: 'bezier' },
    ],
    defaults: { link_style: 'orthogonal' },
    topology: [],
  };
}

export function summarizeCanvasProjection(nodes: Node[], edges: Edge[]) {
  return {
    nodes: nodes.map(({ id, type, position, style, data, class: className }) => ({
      id, type, position, style, className,
      collapse: data.collapse,
      connections: data.portPositionsByInterfaceIndex ?? data.portPositionsByLinkId,
      portRefs: data.portRefsByInterfaceIndex ?? data.portRefsByLinkId,
      nextPort: data.newConnectionPortPosition ?? data.openSlotPosition,
      brokenImplicit: data.brokenImplicit,
    })),
    edges: edges.map(({ id, source, target, sourceHandle, targetHandle, style, data, class: className }) => ({
      id, source, target, sourceHandle, targetHandle, style, className,
      obstacles: data?.obstacles,
      endpoints: data?.endpoints,
      implicitPair: data?.implicit_bridge_link_ids,
      orphanImplicit: data?.orphan_implicit,
    })),
  };
}
