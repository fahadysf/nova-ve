// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { Link, NetworkData, NodeData, PortPosition } from '$lib/types';
import { reservedMgmtInterfaceIndex } from './mgmtNic';
import { FRAME_WIDTH, networkFrameHeight } from './networkFrame';
import { placeInterfaces, separatePortPositions, type NodeBox } from './portLayout';

export const NETWORK_CARD_HEIGHT = 50;

export function nodeCardWidth(node: NodeData): number {
  const savedWidth = node.width ? Number.parseInt(node.width, 10) : 0;
  const hostnameWidth = Math.min(Math.max(node.name.length * 5.5 + 44, 152), 220);
  return Math.max(Number.isFinite(savedWidth) ? savedWidth + 48 : 0, hostnameWidth);
}

export function networkCardWidth(network: NetworkData, expanded = false): number {
  const compactWidth = network.width ? network.width + 40 : 130;
  return expanded ? Math.max(FRAME_WIDTH, compactWidth) : compactWidth;
}

export function expandedNetworkFrameBox(network: NetworkData, rowCount: number): NodeBox {
  return {
    x: network.left || 100,
    y: network.top || 100,
    w: networkCardWidth(network, true),
    h: networkFrameHeight(rowCount),
  };
}

export function connectedInterfaceIndexesForNode(node: NodeData, links: readonly Link[]): number[] {
  // A port is connected only when a real LINK endpoint references it — a
  // bare `network_id` on the interface is not wiring (legacy data and
  // template presets can carry stale assignments); showing such a port with
  // its label would present an unused port as connected.
  const indexes = new Set<number>();
  for (const link of links) {
    for (const endpoint of [link.from, link.to]) {
      if (endpoint?.node_id === node.id && typeof endpoint.interface_index === 'number') {
        indexes.add(endpoint.interface_index);
      }
    }
  }
  return [...indexes];
}

/**
 * Canonical perimeter position of a node's dotted "new connection" slot —
 * the first interface that is neither link-connected nor attached to a
 * network, mirroring PortLayer's firstAvailableEntry selection exactly.
 */
export function firstFreeInterfaceDefaultPosition(node: NodeData, links: readonly Link[]): PortPosition | null {
  const interfaces = node.interfaces ?? [];
  if (interfaces.length === 0) return null;
  const connected = new Set(connectedInterfaceIndexesForNode(node, links));
  const reserved = reservedMgmtInterfaceIndex(node);
  const index = interfaces.findIndex(
    (iface, i) =>
      !connected.has(iface.index ?? i) && (iface.network_id ?? 0) <= 0 && (iface.index ?? i) !== reserved
  );
  if (index < 0) return null;
  return placeInterfaces(interfaces.length)[index] ?? null;
}

export function separatePositionRecord(
  positionsByKey: Record<string, PortPosition>,
  box: NodeBox
): Record<string, PortPosition> {
  const keys = Object.keys(positionsByKey);
  const separated = separatePortPositions(
    keys.map((key) => positionsByKey[key]),
    box
  );
  return Object.fromEntries(keys.map((key, index) => [key, separated[index]]));
}
