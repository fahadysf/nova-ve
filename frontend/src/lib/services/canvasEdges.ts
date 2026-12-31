// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { Edge } from '@xyflow/svelte';
import type { Obstacle } from './router';
import type { Link, LinkReconciliation, LinkStyle } from '$lib/types';
import { describeProfile, isCarrierDown, isImpaired, type EdgeEndpointRef } from './linkRuntime';

export interface DeriveEdgesDefaults {
  link_style?: LinkStyle;
}

/**
 * Structural shape ``deriveEdges`` needs to tell an implicit bridge from a
 * promoted/explicit one. Stays compatible with both the v2 ``Network`` and
 * the v1 ``NetworkData`` types used by the canvas — we only need
 * ``implicit`` (truthy when the bridge is paired-create scaffolding) and
 * ``visibility`` (falsy when the bridge is hidden on the canvas).
 */
export interface NetworkShape {
  implicit?: boolean;
  visibility: boolean | number;
}

/**
 * HIDDEN networks (``visibility`` falsy — the paired-create scaffolding
 * flags them ``implicit: true``, and users can hide explicit bridges too)
 * keep their wiring visible by collapsing: when exactly two declared links
 * meet on a hidden bridge, they render as a single visual edge between the
 * two endpoints. When the data is broken — an orphan half left over after a
 * peer was repointed, or a single-ended wiring — the collapse does not
 * apply: implicit orphans still render with an amber warning stroke toward
 * their force-shown network node, while orphan halves of user-hidden
 * explicit bridges stay hidden with the bridge itself.
 */
function _buildImplicitNetMeta(
  links: readonly Link[],
  networks: Readonly<Record<string, NetworkShape>> | null | undefined
): {
  pairsByNet: Map<number, Link[]>;
  isImplicit: (networkId: number) => boolean;
} {
  const pairsByNet = new Map<number, Link[]>();
  // Any hidden network counts — explicit bridges hidden for decluttering
  // must collapse their wiring exactly like implicit scaffolding bridges,
  // or the endpoints render ports with no lines (#ports-show-only-when-linked).
  const isImplicit = (networkId: number): boolean => {
    if (!networks) return false;
    const network = networks[String(networkId)];
    return !!network && !network.visibility;
  };
  for (const link of links) {
    if (!link?.id) continue;
    const networkId = link.to?.network_id;
    if (typeof networkId !== 'number') continue;
    if (!isImplicit(networkId)) continue;
    if (!pairsByNet.has(networkId)) pairsByNet.set(networkId, []);
    pairsByNet.get(networkId)!.push(link);
  }
  return { pairsByNet, isImplicit };
}

export type NetworkSide = 'top' | 'right' | 'bottom' | 'left';

export interface NetworkSlotPlacement {
  side: NetworkSide;
  offset: number;
}

const SLOT_SIDE_ORDER: readonly NetworkSide[] = ['right', 'bottom', 'left', 'top'];

/**
 * Place slot ``slotIdx`` (0-indexed) for a network rendering ``totalSlots``
 * connection points. Slots round-robin across the four sides starting at
 * ``right``; offsets along each side are evenly spaced for the slots that
 * share it.
 *
 * Examples:
 *   slotPosition(0, 1) → { side: 'right',  offset: 0.5 }
 *   slotPosition(1, 4) → { side: 'bottom', offset: 0.5 }
 *   slotPosition(0, 5) → { side: 'right',  offset: 0.333 }
 *   slotPosition(4, 5) → { side: 'right',  offset: 0.667 }
 */
export function slotPosition(slotIdx: number, totalSlots: number): NetworkSlotPlacement {
  if (totalSlots <= 0 || slotIdx < 0 || slotIdx >= totalSlots) {
    return { side: 'right', offset: 0.5 };
  }
  const sideIdx = slotIdx % 4;
  const slotOnSide = Math.floor(slotIdx / 4);
  const base = Math.floor(totalSlots / 4);
  const extra = totalSlots % 4;
  const slotsOnThisSide = sideIdx < extra ? base + 1 : base;
  const offset = (slotOnSide + 1) / (slotsOnThisSide + 1);
  return { side: SLOT_SIDE_ORDER[sideIdx], offset };
}

/**
 * Stable handle id for a per-link slot on a network node.
 */
export function slotHandleId(networkId: number, slotIdx: number): string {
  return `network:${networkId}:slot:${slotIdx}`;
}

/**
 * Sort link ids deterministically, preferring real ids over the optimistic
 * ``tmp_*`` placeholders so a freshly-created link does not yank existing
 * slots around while the POST is in flight.
 */
function sortLinkIdsForSlots(linkIds: readonly string[]): string[] {
  const real: string[] = [];
  const optimistic: string[] = [];
  for (const id of linkIds) {
    (id.startsWith('tmp_') ? optimistic : real).push(id);
  }
  real.sort();
  optimistic.sort();
  return [...real, ...optimistic];
}

/**
 * Assign each link id a stable slot index for a single network. Slot
 * ``links.length`` is the always-open slot used for new connections.
 */
export function assignNetworkSlots(linkIds: readonly string[]): Map<string, number> {
  const sorted = sortLinkIdsForSlots(linkIds);
  const out = new Map<string, number>();
  sorted.forEach((id, idx) => out.set(id, idx));
  return out;
}

/**
 * Group declared links by ``link.to.network_id`` and build per-network slot
 * assignments. Networks not present in the map have zero declared links and
 * render only the open slot at index ``0``.
 */
export function buildNetworkSlotMap(
  links: Link[] | null | undefined
): Map<number, Map<string, number>> {
  const out = new Map<number, Map<string, number>>();
  if (!links) return out;
  const grouped = new Map<number, string[]>();
  for (const link of links) {
    if (!link?.id) continue;
    const networkId = link.to?.network_id;
    if (typeof networkId !== 'number') continue;
    if (!grouped.has(networkId)) grouped.set(networkId, []);
    grouped.get(networkId)!.push(link.id);
  }
  for (const [networkId, ids] of grouped) {
    out.set(networkId, assignNetworkSlots(ids));
  }
  return out;
}

/**
 * #473: the controllable endpoint of a link record — the node interface it
 * attaches — for the link inspector and the capture indicator.
 */
function endpointRef(link: Link): EdgeEndpointRef | null {
  const nodeId = link.from?.node_id;
  const interfaceIndex = link.from?.interface_index;
  if (typeof nodeId !== 'number' || typeof interfaceIndex !== 'number') return null;
  return {
    link_id: String(link.id),
    node_id: nodeId,
    interface_index: interfaceIndex,
    network_id: typeof link.to?.network_id === 'number' ? link.to.network_id : null,
  };
}

/**
 * #473: impaired / carrier-down summary from the saved ``control`` of the
 * edge's link records. A pair edge is down when either end's carrier is
 * down and impaired when either receiving TAP is shaped.
 */
export function controlIndicatorsFor(links: readonly Link[]): {
  down: boolean;
  impaired: boolean;
  impaired_summary: string;
} {
  const shaped = links.filter((link) => isImpaired(link.control));
  return {
    down: links.some((link) => isCarrierDown(link.control)),
    impaired: shaped.length > 0,
    impaired_summary: [...new Set(shaped.map((link) => describeProfile(link.control)))].join('; '),
  };
}

const PARALLEL_LANE_GAP = 12;

interface PeerLaneMember {
  edge: Edge;
  firstInterface: number;
  secondInterface: number;
}

function collectPeerLane(
  groups: Map<string, PeerLaneMember[]>,
  edge: Edge,
  fromNode: number,
  toNode: number,
  fromInterface: number | undefined,
  toInterface: number | undefined
): void {
  if (fromNode === toNode) return;
  const forward = fromNode < toNode;
  const key = forward ? `${fromNode}:${toNode}` : `${toNode}:${fromNode}`;
  const group = groups.get(key) ?? [];
  group.push({
    edge,
    firstInterface: laneInterfaceIndex(forward ? fromInterface : toInterface),
    secondInterface: laneInterfaceIndex(forward ? toInterface : fromInterface),
  });
  groups.set(key, group);
}

function laneInterfaceIndex(index: number | undefined): number {
  return typeof index === 'number' && Number.isFinite(index) ? index : Number.POSITIVE_INFINITY;
}

/** Sort at the lower node ID first, regardless of the edge's traversal direction. */
function assignPeerLanes(groups: Map<string, PeerLaneMember[]>): void {
  for (const group of groups.values()) {
    if (group.length < 2) continue;
    group.sort((a, b) =>
      a.firstInterface - b.firstInterface ||
      a.secondInterface - b.secondInterface ||
      (a.edge.id < b.edge.id ? -1 : a.edge.id > b.edge.id ? 1 : 0)
    );
    const middle = (group.length - 1) / 2;
    group.forEach(({ edge }, index) => {
      const offset = (index - middle) * PARALLEL_LANE_GAP;
      // The router uses a screen-consistent normal, so ranks stay fixed
      // when a link is traversed in the opposite direction.
      edge.data = { ...edge.data, parallel_peer: true };
      if (offset !== 0) edge.data.lane_offset = offset;
    });
  }
}

/**
 * Derive SvelteFlow edges from:
 *  1. ``links``           — declared links from ``lab.json`` (source of truth).
 *  2. ``divergentByLinkId`` — map of link_id → {@link LinkReconciliation} for
 *                           links declared in ``links[]`` but absent in the
 *                           kernel (US-404); rendered as red dashed overlay.
 *
 * Overlay state is observation-only runtime data — it is never attached to the
 * ``Link`` type itself (see ``LinkReconciliation`` in types/index.ts).
 */
export function deriveEdges(
  links: Link[] | null | undefined,
  defaults: DeriveEdgesDefaults | null | undefined = null,
  divergentByLinkId: Record<string, LinkReconciliation> | null | undefined = null,
  networks: Readonly<Record<string, NetworkShape>> | null | undefined = null
): Edge[] {
  const hasLinks = !!(links && links.length > 0);
  if (!hasLinks) {
    return [];
  }

  const defaultStyle: LinkStyle = defaults?.link_style ?? 'orthogonal';
  const edges: Edge[] = [];
  const peerLanes = new Map<string, PeerLaneMember[]>();
  const slotMapByNetwork = buildNetworkSlotMap(links);

  // Identify implicit-bridge networks so paired halves can collapse into a
  // single node-to-node edge. ``handledImplicitLinkIds`` tracks halves that
  // we've already emitted (as a collapsed edge or skipped as the peer of
  // one); the regular loop below skips them. Broken implicit networks
  // (refcount != 2) fall through to the regular branch with an amber
  // overlay style — TopologyCanvas force-shows their network node so the
  // orphan edge has a target.
  const implicitMeta = hasLinks
    ? _buildImplicitNetMeta(links!, networks)
    : { pairsByNet: new Map<number, Link[]>(), isImplicit: () => false };
  const handledImplicitLinkIds = new Set<string>();
  if (hasLinks) for (const [networkId, pair] of implicitMeta.pairsByNet) {
    if (pair.length !== 2) continue;
    const [a, b] = pair;
    const aNode = a.from?.node_id;
    const bNode = b.from?.node_id;
    if (typeof aNode !== 'number' || typeof bNode !== 'number') continue;
    const aIface = a.from?.interface_index;
    const bIface = b.from?.interface_index;
    handledImplicitLinkIds.add(a.id);
    handledImplicitLinkIds.add(b.id);
    // Deterministic edge id and orientation: sort by (node_id, iface_idx)
    // so the same pair produces the same edge id regardless of which half
    // was iterated first.
    const sortedHalves = [a, b].sort((l, r) => {
      const ln = l.from?.node_id ?? 0;
      const rn = r.from?.node_id ?? 0;
      if (ln !== rn) return ln - rn;
      return (l.from?.interface_index ?? 0) - (r.from?.interface_index ?? 0);
    });
    const [srcLink, dstLink] = sortedHalves;
    const srcNode = srcLink.from?.node_id ?? 0;
    const dstNode = dstLink.from?.node_id ?? 0;
    const srcIface = srcLink.from?.interface_index;
    const dstIface = dstLink.from?.interface_index;
    const widthValue = parseInt(a.width ?? '1', 10);
    const strokeWidth = Number.isFinite(widthValue) && widthValue > 0 ? widthValue : 1;
    const strokeColor = a.color && a.color.length > 0 ? a.color : 'var(--edge-default)';
    const edge: Edge = {
      id: `pair:net${networkId}`,
      source: `node${srcNode}`,
      target: `node${dstNode}`,
      sourceHandle: typeof srcIface === 'number' ? `iface-${srcIface}` : 'default',
      targetHandle: typeof dstIface === 'number' ? `iface-${dstIface}` : 'default',
      type: 'link',
      animated: false,
      label: a.label && a.label.length > 0 ? a.label : undefined,
      style: `stroke: ${strokeColor}; stroke-width: ${strokeWidth}px;`,
      labelStyle: 'fill: var(--edge-label-fg); font-size: 10px; font-family: var(--font-mono);',
      data: {
        style_override: a.style_override ?? null,
        default_style: defaultStyle,
        label: a.label ?? '',
        color: a.color ?? '',
        width: a.width ?? '1',
        implicit_bridge_network_id: networkId,
        implicit_bridge_link_ids: [a.id, b.id],
        endpoints: [srcLink, dstLink]
          .map(endpointRef)
          .filter((entry): entry is EdgeEndpointRef => entry !== null),
        indicators: controlIndicatorsFor([a, b]),
      },
    };
    edges.push(edge);
    collectPeerLane(peerLanes, edge, srcNode, dstNode, srcIface, dstIface);
  }

  if (hasLinks) for (const link of links!) {
    if (!link || !link.id) continue;
    if (handledImplicitLinkIds.has(link.id)) continue;

    const fromNodeId = link.from?.node_id;
    if (typeof fromNodeId !== 'number') continue;

    const fromInterfaceIndex = link.from?.interface_index;

    let target: string | null = null;
    let targetHandle: string | null = null;
    let peerNodeId: number | undefined;

    if (typeof link.to?.network_id === 'number') {
      target = `network${link.to.network_id}`;
      const networkSlots = slotMapByNetwork.get(link.to.network_id);
      const slotIdx = networkSlots?.get(link.id);
      const resolvedSlot = typeof slotIdx === 'number' ? slotIdx : (networkSlots?.size ?? 0);
      targetHandle = slotHandleId(link.to.network_id, resolvedSlot);
    } else if (typeof link.to?.node_id === 'number') {
      peerNodeId = link.to.node_id;
      target = `node${peerNodeId}`;
      const toIfaceIndex = link.to.interface_index;
      targetHandle =
        typeof toIfaceIndex === 'number' ? `iface-${toIfaceIndex}` : 'default';
    }
    if (!target) continue;

    const sourceHandle =
      typeof fromInterfaceIndex === 'number' ? `iface-${fromInterfaceIndex}` : 'default';

    if (!sourceHandle || !targetHandle) {
      throw new Error(
        `[canvasEdges] link "${link.id}" produced a missing handle: ` +
          `sourceHandle=${JSON.stringify(sourceHandle)} targetHandle=${JSON.stringify(targetHandle)}`
      );
    }

    const widthValue = parseInt(link.width ?? '1', 10);
    const strokeWidth = Number.isFinite(widthValue) && widthValue > 0 ? widthValue : 1;
    const strokeColor = link.color && link.color.length > 0 ? link.color : 'var(--edge-default)';

    // US-404: divergent overlay — declared but kernel has no matching veth/TAP.
    // Decoration comes from the divergentByLinkId param (never from Link itself).
    const divEntry = divergentByLinkId?.[link.id] ?? null;
    const isDivergent = divEntry !== null;

    // Orphan implicit-bridge half — declared link to an implicit network
    // whose paired peer is missing (refcount != 2). The bridge is hidden by
    // default; the canvas force-shows it so the orphan has a target node
    // to point at. Style it amber so the broken state is visible at a
    // glance.
    const isOrphanImplicit =
      typeof link.to?.network_id === 'number'
        && implicitMeta.isImplicit(link.to.network_id)
        && (implicitMeta.pairsByNet.get(link.to.network_id)?.length ?? 0) !== 2;

    let edgeStyle: string;
    if (isDivergent) {
      edgeStyle = 'stroke: var(--edge-divergent); stroke-dasharray: 2 2; opacity: 0.7;';
    } else if (isOrphanImplicit) {
      edgeStyle = 'stroke: var(--edge-warning); stroke-dasharray: 4 3; opacity: 0.85;';
    } else {
      edgeStyle = `stroke: ${strokeColor}; stroke-width: ${strokeWidth}px;`;
    }

    const edge: Edge = {
      id: `link:${link.id}`,
      source: `node${fromNodeId}`,
      target,
      sourceHandle,
      targetHandle,
      type: 'link',
      animated: false,
      label: link.label && link.label.length > 0 ? link.label : undefined,
      style: edgeStyle,
      labelStyle: 'fill: var(--edge-label-fg); font-size: 10px; font-family: var(--font-mono);',
      data: {
        style_override: link.style_override ?? null,
        default_style: defaultStyle,
        label: link.label ?? '',
        color: link.color ?? '',
        width: link.width ?? '1',
        divergent: isDivergent,
        orphan_implicit: isOrphanImplicit,
        last_checked: divEntry?.last_checked ?? null,
        endpoints: [endpointRef(link)].filter((entry): entry is EdgeEndpointRef => entry !== null),
        indicators: controlIndicatorsFor([link]),
      },
    };
    edges.push(edge);
    if (peerNodeId !== undefined) {
      collectPeerLane(peerLanes, edge, fromNodeId, peerNodeId, fromInterfaceIndex, link.to.interface_index);
    }
  }

  assignPeerLanes(peerLanes);
  return edges;
}

/**
 * Give every edge the other cards' boxes as router obstacles (#254/#258).
 *
 * Without this the orthogonal router sees an empty world: facing ports take
 * the fast-path Z straight through whatever node happens to sit between
 * them (e.g. a link passing underneath a router in the middle of the
 * canvas). Keys are Svelte Flow node ids (``node{id}`` / ``network{id}``);
 * each edge's own endpoint boxes are excluded so the path may touch its
 * own ports (JointJS calls this excludeEnds).
 */
export function attachRouteObstacles(
  edges: Edge[],
  boxesByFlowId: ReadonlyMap<string, Obstacle>
): Edge[] {
  return edges.map((edge) => {
    const obstacles: Obstacle[] = [];
    for (const [flowId, box] of boxesByFlowId.entries()) {
      if (flowId === edge.source || flowId === edge.target) continue;
      obstacles.push(box);
    }
    const data: Record<string, unknown> = { ...edge.data, obstacles };
    if (data.parallel_peer) {
      const sourceBox = boxesByFlowId.get(edge.source);
      const targetBox = boxesByFlowId.get(edge.target);
      if (sourceBox && targetBox) {
        // Origins stay fixed during a card morph. All links between these
        // cards therefore use the same lane orientation even near 45°.
        const dx = targetBox.x - sourceBox.x;
        const dy = targetBox.y - sourceBox.y;
        data.lane_axis = Math.abs(dx) >= Math.abs(dy) ? 'y' : 'x';
      }
    }
    return { ...edge, data };
  });
}

