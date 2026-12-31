// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { Edge, Node } from '@xyflow/svelte';
import type { LabEditorState } from '$lib/stores/labState';
import type { SavedTheme } from '$lib/stores/appearance';
import type { DragEndpoint } from '$lib/stores/dragLink';
import { COLLAPSE_SIZE, collapseCol, collapseLerp } from '$lib/stores/nodeCollapse';
import type { Link, LinkReconciliation, NodeCatalog, NodeData, PortPosition } from '$lib/types';
import { attachRouteObstacles, deriveEdges, isHiddenBridge, isHiddenBridgePair, linksByNetwork, slotPosition } from './canvasEdges';
import { nodeHostBadgeLabel } from './cluster';
import { createIdentityStabilizer } from './flowIdentity';
import {
  firstFreeInterfaceDefaultPosition,
  networkCardWidth,
  NETWORK_CARD_HEIGHT,
  nodeCardWidth,
  separatePositionRecord,
} from './canvasPlacement';
import { reservedMgmtInterfaceIndex } from './mgmtNic';
import { FRAME_ROW_LIMIT, frameRowPosition, networkFrameHeight, networkFrameRows } from './networkFrame';
import { networkSharing } from './networkSharing';
import { resolveNodeIcon } from './nodeIcons';
import { closestPortPositionToBox, createPortPositionMemo, nudgeAwayFromPorts, type NodeBox } from './portLayout';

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

function frameIsExpanded(geometry: CanvasGeometryInput, networkId: number): boolean {
  return geometry.requestedFrameId === networkId && geometry.activeFrameBox !== null;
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
    const expanded = frameIsExpanded(geometry, networkId);
    const links = networkGroups(geometry.state.links).get(networkId) ?? [];
    return stableBox(`network:${networkId}`, {
      x: network.left || 100,
      y: network.top || 100,
      w: networkCardWidth(network, expanded),
      h: expanded ? networkFrameHeight(networkFrameRows(networkId, links, geometry.state.nodes).length) : NETWORK_CARD_HEIGHT,
    });
  }

  const memoPortPositions = createPortPositionMemo();

  function endpointFlowId(endpoint: Link['from'] | Link['to'] | null | undefined): string | null {
    if (typeof endpoint?.node_id === 'number') return `node${endpoint.node_id}`;
    if (typeof endpoint?.network_id === 'number') return `network${endpoint.network_id}`;
    return null;
  }

  // Reuse link groups across morph frames. Visibility is evaluated against
  // the current network record even when the links array stays unchanged.
  let indexedLinks: Link[] | undefined;
  let groups = new Map<number, Link[]>();

  function networkGroups(links: Link[]) {
    if (links !== indexedLinks) {
      groups = linksByNetwork(links);
      indexedLinks = links;
    }
    return groups;
  }

  function visibleBoxes(geometry: CanvasGeometryInput) {
    const boxes = new Map<string, NodeBox>();
    const byNetwork = networkGroups(geometry.state.links);
    for (const node of Object.values(geometry.state.nodes)) {
      boxes.set(`node${node.id}`, nodeBox(geometry, node.id)!);
    }
    for (const network of Object.values(geometry.state.networks)) {
      const forceVisible = network.implicit === true && byNetwork.get(network.id)?.length !== 2;
      if (isHiddenBridge(network) && !forceVisible) continue;
      boxes.set(`network${network.id}`, networkBox(geometry, network.id)!);
    }
    return boxes;
  }

  function buildConnectionPointPositions(
    geometry: CanvasGeometryInput,
    divergentByLinkId: Record<string, LinkReconciliation>,
    routeBoxes: ReadonlyMap<string, NodeBox>
  ): {
    connected: Map<number, Set<number>>;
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
    const connected = new Map<number, Set<number>>();
    const byNetwork = networkGroups(geometry.state.links);
    const portPosition = memoPortPositions(routeBoxes);
    for (const link of geometry.state.links) {
      // #799: idle port dots fuse into their link line — carry the resolved
      // edge stroke (link color, or the divergent/orphan overlay color) on
      // the connection-point ref so Port can paint the dot with it.
      const networkId = link.to?.network_id;
      const bridge = typeof networkId === 'number' ? geometry.state.networks[networkId] : undefined;
      const group = typeof networkId === 'number' ? byNetwork.get(networkId) : undefined;
      const target = isHiddenBridgePair(bridge, group)
        ? (group[0] === link ? group[1] : group[0]).from
        : link.to;
      const orphanImplicit = bridge?.implicit === true && isHiddenBridge(bridge) && group?.length !== 2;
      const linkStroke = divergentByLinkId[link.id]
        ? 'var(--edge-divergent)'
        : orphanImplicit
          ? 'var(--edge-warning)'
          : link.color && link.color.length > 0
            ? link.color
            : 'var(--edge-default)';
      for (const key of ['from', 'to'] as const) {
        const endpoint = link[key];
        // Link membership is independent of geometry. Keep a connected port
        // even if the peer has not loaded yet, but never infer one from an
        // interface's network_id alone.
        if (typeof endpoint?.node_id === 'number' && typeof endpoint.interface_index === 'number') {
          const indexes = connected.get(endpoint.node_id) ?? new Set<number>();
          indexes.add(endpoint.interface_index);
          connected.set(endpoint.node_id, indexes);
        }

        const ownId = endpointFlowId(endpoint);
        const ownBox = ownId && routeBoxes.get(ownId);
        if (!endpoint || !ownBox) continue;
        const peer = key === 'to' ? link.from : target;
        const peerId = endpointFlowId(peer);
        if (!peerId) continue;
        // A hidden non-pair has no peer device. Its saved network box can
        // still guide the device port without becoming a routing obstacle.
        const peerBox = routeBoxes.get(peerId) ??
          (typeof peer?.network_id === 'number' ? networkBox(geometry, peer.network_id) : null);
        if (!peerBox) continue;

        // Only a missing peer box should leave PortLayer to use an index slot.
        const port = portPosition(link, key, ownId, ownBox, peerId, peerBox)
          ?? closestPortPositionToBox(ownBox, peerBox);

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
      const box = routeBoxes.get(`node${nodeId}`);
      if (box) node.set(nodeId, separatePositionRecord(positions, box));
    }

    for (const [networkId, positions] of network.entries()) {
      const box = routeBoxes.get(`network${networkId}`);
      if (box) {
        const adjusted = separatePositionRecord(positions, box);
        if (frameIsExpanded(geometry, networkId)) {
          networkFrameRows(networkId, byNetwork.get(networkId) ?? [], geometry.state.nodes).slice(0, FRAME_ROW_LIMIT).forEach((row, index) => {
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
      const slot = firstFreeInterfaceDefaultPosition(nodeRecord, connected.get(nodeRecord.id));
      const box = routeBoxes.get(`node${nodeRecord.id}`);
      if (!slot || !box) continue;
      nodeOpenSlot.set(
        nodeRecord.id,
        nudgeAwayFromPorts(slot, Object.values(node.get(nodeRecord.id) ?? {}), box)
      );
    }

    for (const networkRecord of Object.values(geometry.state.networks)) {
      const box = routeBoxes.get(`network${networkRecord.id}`);
      if (!box) continue;
      const linkCount = byNetwork.get(networkRecord.id)?.length ?? 0;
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

    return { connected, node, nodeRefs, network, networkRefs, nodeOpenSlot, networkOpenSlot };
  }

  function buildFlowNodes(
    input: CanvasProjectionInput,
    divergentByLinkId: Record<string, LinkReconciliation>,
    boxes: ReadonlyMap<string, NodeBox>
  ): Node[] {
    const { state, collapseCols, hostNames, showHostBadges, dragTarget } = input;
    const flowNodes: Node[] = [];
    const connectionPointPositions = buildConnectionPointPositions(input, divergentByLinkId, boxes);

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
          connectedInterfaceIndexes: Array.from(connectionPointPositions.connected.get(node.id) ?? []),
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

    const byNetwork = networkGroups(state.links);
    for (const network of Object.values(state.networks)) {
      if (!boxes.has(`network${network.id}`)) continue;
      const networkLinks = byNetwork.get(network.id) ?? [];
      const isBrokenImplicit = network.implicit === true && networkLinks.length !== 2;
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
          linkIds: networkLinks.map(link => link.id),
          portPositionsByLinkId: connectionPointPositions.network.get(network.id) ?? {},
          portRefsByLinkId: connectionPointPositions.networkRefs.get(network.id) ?? {},
          openSlotPosition: connectionPointPositions.networkOpenSlot.get(network.id) ?? null,
          frameRows: networkFrameRows(network.id, networkLinks, state.nodes),
          frameExpanded: frameIsExpanded(input, network.id),
          frameRequested: input.requestedFrameId === network.id,
          toggleFrame: () => actions.toggleNetworkFrame(network.id),
          brokenImplicit: isBrokenImplicit
        },
        style: `width: ${networkCardWidth(network, frameIsExpanded(input, network.id))}px;`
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

  function buildFlowEdges(
    geometry: CanvasGeometryInput,
    reconciliation?: Readonly<Record<string, LinkReconciliation>>,
    routeObstacles = visibleBoxes(geometry)
  ): Edge[] {
    const { state } = geometry;
    const divergentByLinkId = divergentMapByLinkId(reconciliation);
    return attachRouteObstacles(
      deriveEdges(state.links, state.defaults, divergentByLinkId, state.networks, networkGroups(state.links)),
      routeObstacles
    );
  }

  function projectCanvas(input: CanvasProjectionInput) {
    retainStableBoxes(input.state, previousState);
    const divergentByLinkId = divergentMapByLinkId(input.reconciliation);
    const boxes = visibleBoxes(input);
    const builtNodes = buildFlowNodes(input, divergentByLinkId, boxes);
    const builtEdges = buildFlowEdges(input, input.reconciliation, boxes);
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

  function forgetMovedNodes(ids: Iterable<string>): void {
    for (const id of ids) stableFlowNodes.forget(id);
  }

  return { projectCanvas, buildFlowEdges, nodeBox, networkBox, forgetMovedNodes };
}
