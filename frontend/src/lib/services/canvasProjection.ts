// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { Edge, Node } from '@xyflow/svelte';
import type { LabEditorState } from '$lib/stores/labState';
import type { SavedTheme } from '$lib/stores/appearance';
import type { DragEndpoint } from '$lib/stores/dragLink';
import { COLLAPSE_SIZE, collapseCol, collapseLerp } from '$lib/stores/nodeCollapse';
import type { Link, LinkReconciliation, NetworkData, NodeCatalog, NodeData, PortPosition } from '$lib/types';
import { attachRouteObstacles, deriveEdges, slotPosition } from './canvasEdges';
import { nodeHostBadgeLabel } from './cluster';
import { createIdentityStabilizer } from './flowIdentity';
import { reservedMgmtInterfaceIndex } from './mgmtNic';
import { FRAME_ROW_LIMIT, FRAME_WIDTH, frameRowPosition, networkFrameHeight, networkFrameRows } from './networkFrame';
import { networkSharing } from './networkSharing';
import { resolveNodeIcon } from './nodeIcons';
import { createPortPositionMemo, nudgeAwayFromPorts, placeInterfaces, separatePortPositions, type NodeBox } from './portLayout';
import type { Obstacle } from './router';

type LinkEndpointKey = 'from' | 'to';
type ConnectionPointRef = { linkId: string; endpointKey: LinkEndpointKey; stroke?: string };
type CanvasProjectionState = Pick<LabEditorState, 'labId' | 'nodes' | 'networks' | 'links' | 'defaults'>;

export interface CanvasGeometryInput {
  state: CanvasProjectionState;
  collapseCols: ReadonlyMap<number, number>;
  requestedFrameId: number | null;
  activeFrameBox: NodeBox | null;
}

export interface CanvasProjectionActions {
  lifecycle: (id: number, action: 'start' | 'stop') => void;
  openConsole: (id: number, mode: 'primary' | 'second') => void;
  toggleNetworkFrame: (id: number) => void;
}

export interface CanvasProjectionInput extends CanvasGeometryInput {
  showHostBadges: boolean;
  hostNames: ReadonlyMap<string, string>;
  catalog: NodeCatalog | null;
  theme: SavedTheme;
  dragTarget: DragEndpoint | null;
  focusedId: string | null;
  hoverFocusId: string | null;
  reconciliation?: Readonly<Record<string, LinkReconciliation>>;
}

export const NETWORK_CARD_HEIGHT = 50;

function frameIsExpanded(geometry: CanvasGeometryInput, networkId: number): boolean {
  return geometry.requestedFrameId === networkId && geometry.activeFrameBox !== null;
}

function frameRows(state: CanvasProjectionState, networkId: number) {
  return networkFrameRows(networkId, state.links, state.nodes);
}

function nodeCardWidth(node: NodeData): number {
  const savedWidth = node.width ? Number.parseInt(node.width, 10) : 0;
  const hostnameWidth = Math.min(Math.max(node.name.length * 5.5 + 44, 152), 220);
  return Math.max(Number.isFinite(savedWidth) ? savedWidth + 48 : 0, hostnameWidth);
}

function networkCardWidth(geometry: CanvasGeometryInput, network: NetworkData): number {
  const compactWidth = network.width ? network.width + 40 : 130;
  return frameIsExpanded(geometry, network.id) ? Math.max(FRAME_WIDTH, compactWidth) : compactWidth;
}

function highlightedTargetForNode(candidateNodeId: number, target: DragEndpoint | null): number | null {
  if (target?.kind === 'interface' && target.nodeId === candidateNodeId) {
    return target.interfaceIndex;
  }
  return null;
}

function highlightedNewConnectionForNode(candidateNodeId: number, target: DragEndpoint | null): boolean {
  return target?.kind === 'node-slot' && target.nodeId === candidateNodeId;
}

function connectedInterfaceIndexesForNode(node: NodeData, links: readonly Link[]): number[] {
  const indexes = new Set<number>();
  for (const [index, iface] of node.interfaces.entries()) {
    if ((iface.network_id ?? 0) > 0) {
      indexes.add(iface.index ?? index);
    }
  }
  for (const link of links) {
    for (const endpoint of [link.from, link.to]) {
      if (endpoint?.node_id === node.id && typeof endpoint.interface_index === 'number') {
        indexes.add(endpoint.interface_index);
      }
    }
  }
  return [...indexes];
}

function computeHoverFocus(hoveredId: string, edges: Edge[]): Set<string> {
  const focusNodes = new Set<string>([hoveredId]);
  const adoptEndpoints = (edge: Edge) => {
    focusNodes.add(edge.source);
    focusNodes.add(edge.target);
  };
  // Direct links of the hovered node.
  edges
    .filter((edge) => edge.source === hoveredId || edge.target === hoveredId)
    .forEach(adoptEndpoints);
  // Network-brokered connections extend one hop THROUGH networks: a
  // node → network → node path lights both endpoint nodes, without
  // opening device nodes' other links.
  for (const id of [...focusNodes]) {
    if (!id.startsWith('network')) continue;
    edges
      .filter((edge) => edge.source === id || edge.target === id)
      .forEach(adoptEndpoints);
  }
  return focusNodes;
}

export function projectNodeIcons(
  flowNodes: Node[],
  state: CanvasProjectionState,
  nodeCatalog: NodeCatalog | null,
  theme: SavedTheme
): Node[] {
  const iconAssets = new Set(nodeCatalog?.icon_assets);
  // #421: artwork follows the theme being rendered — the active theme or
  // the draft previewed from Appearance settings.
  const templateDefaults = new Map(
    nodeCatalog?.templates.map((template) => [`${template.type}:${template.key}`, template.defaults])
  );
  return flowNodes.map((flowNode) => {
    const node = flowNode.type === 'device' ? state.nodes[String(flowNode.data.nodeId)] : undefined;
    if (!node) return flowNode;
    const templateKey = `${node.type}:${node.template}`;
    const { sources, fallbackGlyph } = resolveNodeIcon({
      nodeIcon: node.icon,
      templateKey,
      templateIcon: templateDefaults.get(templateKey)?.icon,
      iconType: templateDefaults.get(templateKey)?.icon_type,
      type: node.type,
      theme,
      assets: iconAssets
    });
    return {
      ...flowNode,
      data: {
        ...flowNode.data,
        iconSources: sources,
        fallbackGlyph,
        iconStyle: theme.iconStyle,
        iconColors: theme.iconColors
      }
    };
  });
}

/**
 * One synchronous projector per canvas. Keep the per-canvas box and flow
 * identity stabilizers alive across calls so a morph frame can reuse entries.
 */
export function createCanvasProjection(actions: CanvasProjectionActions) {
  let previousState: CanvasProjectionState | undefined;

  // #801: box identity stabilization — a box whose geometry is unchanged
  // keeps its object across per-frame projections, so downstream obstacle
  // arrays and placement math compare by reference. Frozen: callers must
  // treat boxes as read-only.
  const stableBoxes = new Map<string, { sig: string; box: NodeBox }>();
  function stableBox(key: string, box: NodeBox): NodeBox {
    const sig = `${box.x},${box.y},${box.w},${box.h}`;
    const hit = stableBoxes.get(key);
    if (hit && hit.sig === sig) return hit.box;
    const frozen = Object.freeze(box);
    stableBoxes.set(key, { sig, box: frozen });
    return frozen;
  }

  function retainStableBoxes(current: CanvasProjectionState, previous: CanvasProjectionState | undefined): void {
    if (!previous || previous.labId !== current.labId) {
      stableBoxes.clear();
      return;
    }
    if (previous.nodes !== current.nodes) {
      for (const id of Object.keys(previous.nodes)) {
        if (!current.nodes[id]) stableBoxes.delete(`node:${id}`);
      }
    }
    if (previous.networks !== current.networks) {
      for (const id of Object.keys(previous.networks)) {
        if (!current.networks[id]) stableBoxes.delete(`network:${id}`);
      }
    }
  }

  // #801: flow entry identity stabilization — see services/flowIdentity.ts.
  // Without it, each of the ~19 tween frames rebuilt every node/edge object,
  // forcing Svelte Flow to re-diff and LinkEdge to re-route the WHOLE canvas
  // per frame while only one card actually changes.
  const stableFlowNodes = createIdentityStabilizer<Node>();
  const stableFlowEdges = createIdentityStabilizer<Edge>();

  function nodeBox(geometry: CanvasGeometryInput, nodeId: number): NodeBox | null {
    const node = geometry.state.nodes[String(nodeId)];
    if (!node) return null;
    // #799: collapsed (or morphing) nodes present their interpolated
    // squircle box so port placement, spread and edge routing track the
    // animation frame by frame. Only the width interpolates — the card is
    // COLLAPSE_SIZE tall in both states (the expanded card is 72px too),
    // so the height stays constant.
    const col = collapseCol(nodeId, geometry.collapseCols);
    // #801: stable identity when unchanged — per-frame morph projections
    // reuse the same box object so obstacle arrays and port placement can
    // compare by reference instead of rediffing values.
    return stableBox(`node:${nodeId}`, {
      x: node.left,
      y: node.top,
      w: collapseLerp(nodeCardWidth(node), col),
      h: COLLAPSE_SIZE,
    });
  }

  function networkBox(geometry: CanvasGeometryInput, networkId: number): NodeBox | null {
    const network = geometry.state.networks[String(networkId)];
    if (!network) return null;
    return stableBox(`network:${networkId}`, {
      x: network.left || 100,
      y: network.top || 100,
      w: networkCardWidth(geometry, network),
      h: frameIsExpanded(geometry, networkId) ? networkFrameHeight(frameRows(geometry.state, networkId).length) : NETWORK_CARD_HEIGHT,
    });
  }

  function endpointBox(geometry: CanvasGeometryInput, endpoint: Link['from'] | Link['to'] | null | undefined): NodeBox | null {
    if (!endpoint) return null;
    if (typeof endpoint.node_id === 'number') return nodeBox(geometry, endpoint.node_id);
    if (typeof endpoint.network_id === 'number') return networkBox(geometry, endpoint.network_id);
    return null;
  }

  function implicitLinkPairsByNetwork(state: CanvasProjectionState): Map<number, Link[]> {
    const pairs = new Map<number, Link[]>();
    for (const link of state.links) {
      const networkId = link.to?.network_id;
      if (typeof networkId !== 'number') continue;
      const network = state.networks[String(networkId)];
      if (!network || network.implicit !== true || network.visibility) continue;
      if (!pairs.has(networkId)) pairs.set(networkId, []);
      pairs.get(networkId)!.push(link);
    }
    return pairs;
  }

  function autoPeerEndpointFor(
    link: Link,
    key: LinkEndpointKey,
    implicitPairs: Map<number, Link[]>
  ): Link['from'] | Link['to'] | null {
    const otherKey: LinkEndpointKey = key === 'from' ? 'to' : 'from';
    const ownEndpoint = link[key];
    const otherEndpoint = link[otherKey];

    if (key === 'from' && typeof ownEndpoint?.node_id === 'number') {
      const networkId = otherEndpoint?.network_id;
      if (typeof networkId === 'number') {
        const pair = implicitPairs.get(networkId);
        if (pair?.length === 2) {
          const peer = pair.find((candidate) => candidate.id !== link.id);
          if (peer?.from && typeof peer.from.node_id === 'number') {
            return peer.from;
          }
        }
      }
    }

    return otherEndpoint ?? null;
  }

  const memoPortPositions = createPortPositionMemo();

  function endpointFlowId(endpoint: Link['from'] | Link['to'] | null | undefined): string | null {
    if (typeof endpoint?.node_id === 'number') return `node${endpoint.node_id}`;
    if (typeof endpoint?.network_id === 'number') return `network${endpoint.network_id}`;
    return null;
  }

  let countedLinks: Link[] | undefined;
  let countsByNetwork = new Map<number, number>();

  function networkLinkCounts(links: Link[]): ReadonlyMap<number, number> {
    if (links === countedLinks) return countsByNetwork;
    countedLinks = links;
    countsByNetwork = new Map();
    for (const link of links) {
      const networkId = link?.to?.network_id;
      if (link?.id && typeof networkId === 'number') {
        countsByNetwork.set(networkId, (countsByNetwork.get(networkId) ?? 0) + 1);
      }
    }
    return countsByNetwork;
  }

  function endpointPortPosition(
    geometry: CanvasGeometryInput,
    link: Link,
    key: LinkEndpointKey,
    implicitPairs: Map<number, Link[]>,
    portPosition: ReturnType<typeof memoPortPositions>
  ): PortPosition | null {
    // Fully automatic (#258): the side faces the peer and the offset projects
    // toward the peer center — relocated to an unconstricted side when an
    // unrelated card blocks the gap-facing exit (bestRouteAwarePortPosition).
    // Persisted manual placements (endpoint_positions.mode 'manual') are no
    // longer honored — NetBird-style auto-positioning is the only truth.
    const ownEndpoint = link[key];
    const peerEndpoint = autoPeerEndpointFor(link, key, implicitPairs);
    const ownBox = endpointBox(geometry, ownEndpoint);
    const peerBox = endpointBox(geometry, peerEndpoint);
    if (!ownBox || !peerBox) return null;

    return portPosition(link, key, endpointFlowId(ownEndpoint), ownBox, endpointFlowId(peerEndpoint), peerBox);
  }

  function buildConnectionPointPositions(geometry: CanvasGeometryInput, divergentByLinkId: Record<string, LinkReconciliation>): {
    node: Map<number, Record<string, PortPosition>>;
    nodeRefs: Map<number, Record<string, ConnectionPointRef>>;
    network: Map<number, Record<string, PortPosition>>;
    networkRefs: Map<number, Record<string, ConnectionPointRef>>;
    nodeOpenSlot: Map<number, PortPosition>;
    networkOpenSlot: Map<number, PortPosition>;
  } {
    const node = new Map<number, Record<string, PortPosition>>();
    const nodeRefs = new Map<number, Record<string, ConnectionPointRef>>();
    const network = new Map<number, Record<string, PortPosition>>();
    const networkRefs = new Map<number, Record<string, ConnectionPointRef>>();
    const nodeOpenSlot = new Map<number, PortPosition>();
    const networkOpenSlot = new Map<number, PortPosition>();
    const implicitPairs = implicitLinkPairsByNetwork(geometry.state);

    // Card boxes (visible ones only) so port placement can tell when the
    // gap-facing side's exit is boxed in by an unrelated card (#258).
    const routeBoxes = new Map<string, NodeBox>();
    const linkCounts = networkLinkCounts(geometry.state.links);
    for (const nodeRecord of Object.values(geometry.state.nodes)) {
      const box = nodeBox(geometry, nodeRecord.id);
      if (box) routeBoxes.set(`node${nodeRecord.id}`, box);
    }
    for (const networkRecord of Object.values(geometry.state.networks)) {
      const box = networkBox(geometry, networkRecord.id);
      if (!box) continue;
      const networkLinkCount = linkCounts.get(networkRecord.id) ?? 0;
      const forceVisible = networkRecord.implicit === true && networkLinkCount !== 2;
      if (!networkRecord.visibility && !forceVisible) continue;
      routeBoxes.set(`network${networkRecord.id}`, box);
    }

    const portPosition = memoPortPositions(routeBoxes);
    for (const link of geometry.state.links) {
      // #799: idle port dots fuse into their link line — carry the resolved
      // edge stroke (link color, or the divergent/orphan overlay color) on
      // the connection-point ref so Port can paint the dot with it.
      const orphanImplicit =
        typeof link.to?.network_id === 'number' &&
        implicitPairs.has(link.to.network_id) &&
        (implicitPairs.get(link.to.network_id)?.length ?? 0) !== 2;
      const linkStroke = divergentByLinkId[link.id]
        ? 'var(--edge-divergent)'
        : orphanImplicit
          ? 'var(--edge-warning)'
          : link.color && link.color.length > 0
            ? link.color
            : 'var(--edge-default)';
      for (const key of ['from', 'to'] as const) {
        const endpoint = link[key];
        const port = endpointPortPosition(geometry, link, key, implicitPairs, portPosition);
        if (!endpoint || !port) continue;

        if (typeof endpoint.node_id === 'number' && typeof endpoint.interface_index === 'number') {
          const perNode = node.get(endpoint.node_id) ?? {};
          perNode[String(endpoint.interface_index)] = port;
          node.set(endpoint.node_id, perNode);

          const refs = nodeRefs.get(endpoint.node_id) ?? {};
          refs[String(endpoint.interface_index)] = { linkId: link.id, endpointKey: key, stroke: linkStroke };
          nodeRefs.set(endpoint.node_id, refs);
        } else if (typeof endpoint.network_id === 'number') {
          const perNetwork = network.get(endpoint.network_id) ?? {};
          perNetwork[link.id] = port;
          network.set(endpoint.network_id, perNetwork);

          const refs = networkRefs.get(endpoint.network_id) ?? {};
          refs[link.id] = { linkId: link.id, endpointKey: key };
          networkRefs.set(endpoint.network_id, refs);
        }
      }
    }

    for (const [nodeId, positions] of node.entries()) {
      const box = nodeBox(geometry, nodeId);
      if (box) node.set(nodeId, separatePositionRecord(positions, box));
    }

    for (const [networkId, positions] of network.entries()) {
      const box = networkBox(geometry, networkId);
      if (box) {
        const adjusted = separatePositionRecord(positions, box);
        if (frameIsExpanded(geometry, networkId)) {
          frameRows(geometry.state, networkId).slice(0, FRAME_ROW_LIMIT).forEach((row, index) => {
            adjusted[row.linkId] = frameRowPosition(index, box.h, row.peerX !== null && row.peerX > box.x + box.w / 2 ? 'right' : 'left');
          });
        }
        network.set(networkId, adjusted);
      }
    }

    // Dotted "new connection" handles (#258): the open slot obeys the same
    // aversion rules as placed ports — it keeps its canonical spot unless a
    // placed port on the same side sits within the min gap, in which case it
    // shifts to the nearest free stretch of that side (placed ports never
    // move, so no edge geometry changes).
    for (const nodeRecord of Object.values(geometry.state.nodes)) {
      const slot = firstFreeInterfaceDefaultPosition(geometry.state, nodeRecord);
      const box = nodeBox(geometry, nodeRecord.id);
      if (!slot || !box) continue;
      nodeOpenSlot.set(
        nodeRecord.id,
        nudgeAwayFromPorts(slot, Object.values(node.get(nodeRecord.id) ?? {}), box)
      );
    }

    for (const networkRecord of Object.values(geometry.state.networks)) {
      const box = networkBox(geometry, networkRecord.id);
      if (!box) continue;
      const linkCount = linkCounts.get(networkRecord.id) ?? 0;
      const openSlot = slotPosition(linkCount, linkCount + 1);
      networkOpenSlot.set(
        networkRecord.id,
        nudgeAwayFromPorts(
          openSlot,
          Object.values(network.get(networkRecord.id) ?? {}),
          box
        )
      );
    }

    return { node, nodeRefs, network, networkRefs, nodeOpenSlot, networkOpenSlot };
  }

  /**
   * Canonical perimeter position of a node's dotted "new connection" slot —
   * the first interface that is neither link-connected nor attached to a
   * network, mirroring PortLayer's firstAvailableEntry selection exactly.
   */
  function firstFreeInterfaceDefaultPosition(state: CanvasProjectionState, node: NodeData): PortPosition | null {
    const interfaces = node.interfaces ?? [];
    if (interfaces.length === 0) return null;
    const connected = new Set(connectedInterfaceIndexesForNode(node, state.links));
    const reserved = reservedMgmtInterfaceIndex(node);
    const index = interfaces.findIndex(
      (iface, i) =>
        !connected.has(iface.index ?? i) && (iface.network_id ?? 0) <= 0 && (iface.index ?? i) !== reserved
    );
    if (index < 0) return null;
    return placeInterfaces(interfaces.length)[index] ?? null;
  }

  function separatePositionRecord(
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

  function buildFlowNodes(input: CanvasProjectionInput, divergentByLinkId: Record<string, LinkReconciliation>): Node[] {
    const { state, collapseCols, hostNames, showHostBadges, dragTarget } = input;
    const flowNodes: Node[] = [];
    const connectionPointPositions = buildConnectionPointPositions(input, divergentByLinkId);

    for (const node of Object.values(state.nodes)) {
      flowNodes.push({
        id: `node${node.id}`,
        type: 'device',
        position: { x: node.left, y: node.top },
        data: {
          label: node.name,
          status: node.status,
          transientStatus: node.transientStatus,
          // #436 — opt-in host badge label; null unless the preference is
          // on and the node read model carries a cluster placement.
          hostLabel: showHostBadges ? nodeHostBadgeLabel(node, hostNames) : null,
          onLifecycleAction: actions.lifecycle,
          type: node.type,
          template: node.template,
          console: node.console,
          secondConsole: node.secondConsole?.trim() || null,
          onOpenConsole: actions.openConsole,
          nodeId: node.id,
          interfaces: node.interfaces ?? [],
          connectedInterfaceIndexes: connectedInterfaceIndexesForNode(node, state.links),
          reservedMgmtInterfaceIndex: reservedMgmtInterfaceIndex(node),
          portPositionsByInterfaceIndex: connectionPointPositions.node.get(node.id) ?? {},
          portRefsByInterfaceIndex: connectionPointPositions.nodeRefs.get(node.id) ?? {},
          newConnectionPortPosition: connectionPointPositions.nodeOpenSlot.get(node.id) ?? null,
          highlightedInterfaceIndex: highlightedTargetForNode(node.id, dragTarget),
          highlightedNewConnection: highlightedNewConnectionForNode(node.id, dragTarget),
          interface_naming_scheme: node.interface_naming_scheme ?? null,
          // #799 — collapsing presentation: morph progress (0 = expanded
          // card, 1 = idle squircle) and the expanded width the canvas
          // geometry uses (nodeCardWidth) so the card's inline size matches
          // the box the placement math sees.
          collapse: collapseCol(node.id, collapseCols),
          cardWidth: nodeCardWidth(node)
        },
        style: `width: ${collapseLerp(nodeCardWidth(node), collapseCol(node.id, collapseCols)).toFixed(0)}px;`
      });
    }

    const linkIdsByNetwork = new Map<number, string[]>();
    for (const link of state.links) {
      if (!link?.id) continue;
      const networkId = link.to?.network_id;
      if (typeof networkId !== 'number') continue;
      if (!linkIdsByNetwork.has(networkId)) linkIdsByNetwork.set(networkId, []);
      linkIdsByNetwork.get(networkId)!.push(link.id);
    }

    for (const network of Object.values(state.networks)) {
      // Implicit bridges normally render as paired collapsed edges (handled
      // in canvasEdges.ts) and the bridge node itself stays hidden. But an
      // implicit network with refcount != 2 is in a broken state — orphan
      // half left over after the peer was repointed. Force-show those so
      // the orphan edge has a target node to land on; otherwise the link
      // disappears from the canvas and the corruption is invisible.
      const networkLinkIds = linkIdsByNetwork.get(network.id) ?? [];
      const isBrokenImplicit =
        network.implicit === true && networkLinkIds.length !== 2;
      if (!network.visibility && !isBrokenImplicit) continue;
      flowNodes.push({
        id: `network${network.id}`,
        type: 'network',
        position: { x: network.left || 100, y: network.top || 100 },
        data: {
          label: network.name,
          icon: network.icon,
          type: 'network',
          count: network.count ?? 0,
          networkId: network.id,
          sharingRole: networkSharing(network).role,
          linkIds: networkLinkIds,
          portPositionsByLinkId: connectionPointPositions.network.get(network.id) ?? {},
          portRefsByLinkId: connectionPointPositions.networkRefs.get(network.id) ?? {},
          openSlotPosition: connectionPointPositions.networkOpenSlot.get(network.id) ?? null,
          frameRows: frameRows(state, network.id),
          frameExpanded: frameIsExpanded(input, network.id),
          frameRequested: input.requestedFrameId === network.id,
          toggleFrame: () => actions.toggleNetworkFrame(network.id),
          brokenImplicit: isBrokenImplicit
        },
        style: `width: ${networkCardWidth(input, network)}px;`
      });
    }

    return projectNodeIcons(flowNodes, state, input.catalog, input.theme);
  }

  const emptyReconciliation: Record<string, LinkReconciliation> = {};
  let lastReconciliation = emptyReconciliation;
  let cachedDivergence = emptyReconciliation;

  function divergentMapByLinkId(recon: Readonly<Record<string, LinkReconciliation>> = emptyReconciliation): Record<string, LinkReconciliation> {
    // Partition the unified reconciliation store into the two visual overlays.
    // When labWsStores is not yet mounted (SSR / pre-mount) both maps are empty
    // and links render with their default styling.
    if (recon === lastReconciliation) return cachedDivergence;
    const divergentByLinkId: Record<string, LinkReconciliation> = {};
    for (const entry of Object.values(recon)) {
      if (entry.kind === 'divergent' && entry.link_id) {
        divergentByLinkId[entry.link_id] = entry;
      }
    }
    lastReconciliation = recon;
    cachedDivergence = divergentByLinkId;
    return divergentByLinkId;
  }

  function buildFlowEdges(geometry: CanvasGeometryInput, reconciliation?: Readonly<Record<string, LinkReconciliation>>): Edge[] {
    const { state } = geometry;
    const divergentByLinkId = divergentMapByLinkId(reconciliation);
    // Obstacle-avoiding orthogonal routes (#254/#258): hand every edge the
    // other cards' boxes so the router adds joints and detours around them
    // instead of passing underneath. Hidden implicit bridges stay
    // non-obstacles — nothing is drawn there to avoid.
    const routeObstacles = new Map<string, Obstacle>();
    const linkCounts = networkLinkCounts(state.links);
    for (const node of Object.values(state.nodes)) {
      routeObstacles.set(`node${node.id}`, nodeBox(geometry, node.id)!);
    }
    for (const network of Object.values(state.networks)) {
      const networkLinkCount = linkCounts.get(network.id) ?? 0;
      const forceVisible = network.implicit === true && networkLinkCount !== 2;
      if (!network.visibility && !forceVisible) continue;
      routeObstacles.set(`network${network.id}`, networkBox(geometry, network.id)!);
    }

    return attachRouteObstacles(
      deriveEdges(state.links, state.defaults, divergentByLinkId, state.networks),
      routeObstacles
    );
  }

  function projectCanvas(input: CanvasProjectionInput) {
    retainStableBoxes(input.state, previousState);
    const divergentByLinkId = divergentMapByLinkId(input.reconciliation);
    const builtNodes = buildFlowNodes(input, divergentByLinkId);
    const builtEdges = buildFlowEdges(input, input.reconciliation);
    const focusedId = input.focusedId && builtNodes.some((node) => node.id === input.focusedId)
      ? input.focusedId
      : null;
    const hoverFocusId = input.hoverFocusId;
    const focusedNodes = focusedId ? computeHoverFocus(focusedId, builtEdges) : null;
    const focusedNetworks = new Set(
      focusedId
        ? builtEdges
            .filter((edge) => edge.source === focusedId || edge.target === focusedId)
            .flatMap((edge) => [edge.source, edge.target])
            .filter((id) => id.startsWith('network'))
        : []
    );
    // A stale hover target (node removed while hovered) must not light
    // ghosts — focus only applies to nodes that still render.
    const focusNodes =
      hoverFocusId && builtNodes.some((node) => node.id === hoverFocusId)
        ? computeHoverFocus(hoverFocusId, builtEdges)
        : null;
    // #801: stabilize identity — entries whose content is unchanged since
    // the last projection keep their object, so Svelte Flow, LinkEdge and
    // Port skip them entirely during morph frames instead of re-diffing and
    // re-routing the whole canvas.
    const stabilizedNodes = builtNodes.map((node) => {
      const classes = [node.class];
      if (focusNodes?.has(node.id)) classes.push('nv-focus-pulse');
      if (focusedNodes && !focusedNodes.has(node.id)) classes.push('nv-focus-dimmed');
      const resolved = classes.filter(Boolean).length
        ? { ...node, class: classes.filter(Boolean).join(' ') }
        : node;
      return stableFlowNodes.stabilize(resolved);
    });
    const stabilizedEdges = builtEdges.map((edge) => {
      const onPath = edge.source === focusedId || edge.target === focusedId ||
        focusedNetworks.has(edge.source) || focusedNetworks.has(edge.target);
      const resolved = focusedId && !onPath
        ? { ...edge, class: `${edge.class ? `${edge.class} ` : ''}nv-focus-dimmed` }
        : edge;
      return stableFlowEdges.stabilize(resolved);
    });
    const liveFlowIds = new Set<string>();
    for (const node of stabilizedNodes) liveFlowIds.add(node.id);
    for (const edge of stabilizedEdges) liveFlowIds.add(edge.id);
    stableFlowNodes.retain(liveFlowIds);
    stableFlowEdges.retain(liveFlowIds);
    previousState = input.state;
    return { nodes: stabilizedNodes, edges: stabilizedEdges, focusedId };
  }

  return { projectCanvas, buildFlowEdges, nodeBox };
}
