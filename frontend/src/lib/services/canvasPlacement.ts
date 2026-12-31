// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { NetworkData, NodeData, PortPosition } from '$lib/types';
import { reservedMgmtInterfaceIndex } from './mgmtNic';
import { FRAME_WIDTH, networkFrameHeight } from './networkFrame';
import { placeInterfaces, separatePortPositions, type NodeBox } from './portLayout';

export const NETWORK_CARD_HEIGHT = 50;

/**
 * Side of a device node's resting squircle: its whole canvas footprint. Hover
 * details are layered on top and never enter geometry (#831).
 */
export const NODE_SQUIRCLE_SIZE = 72;
export const NODE_SQUIRCLE_RADIUS = 16;
export const NODE_STATUS_RING_WIDTH = 2;

/** Signed inset from the square box to the outer edge of its rounded status ring. */
export function nodePortRingInset(offset: number): number {
  const sideDistance = Math.min(offset, 1 - offset) * NODE_SQUIRCLE_SIZE;
  const cornerDistance = Math.max(0, NODE_SQUIRCLE_RADIUS - sideDistance);
  const outerRadius = NODE_SQUIRCLE_RADIUS + NODE_STATUS_RING_WIDTH;
  return NODE_SQUIRCLE_RADIUS - Math.sqrt(outerRadius ** 2 - cornerDistance ** 2);
}

/** Width of a device node's hover details card. */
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

/**
 * Canonical perimeter position of a node's dotted "new connection" slot —
 * the first interface that is neither link-connected nor attached to a
 * network, mirroring PortLayer's firstAvailableEntry selection exactly.
 */
export function firstFreeInterfaceDefaultPosition(node: NodeData, connected: ReadonlySet<number> | undefined): PortPosition | null {
  const interfaces = node.interfaces ?? [];
  if (interfaces.length === 0) return null;
  const reserved = reservedMgmtInterfaceIndex(node);
  const index = interfaces.findIndex(
    (iface, i) =>
      !connected?.has(iface.index ?? i) && (iface.network_id ?? 0) <= 0 && (iface.index ?? i) !== reserved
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
