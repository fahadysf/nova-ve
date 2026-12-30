<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { createEventDispatcher, onDestroy, setContext, tick } from 'svelte';
  import { onMount } from 'svelte';
  import { writable, get } from 'svelte/store';
  import {
    Archive,
    Check,
    ChevronLeft,
    Download,
    Eraser,
    History,
    Info,
    ListVideo,
    LocateFixed,
    LoaderCircle,
    Lock,
    LockOpen,
    Map as MapIcon,
    Minus,
    Monitor,
    Pencil,
    Power,
    PowerOff,
    RotateCcw,
    Save,
    Server,
    Settings2,
    Play,
    Plus,
    Share2,
    SlidersHorizontal,
    Square,
    SquareTerminal,
    Trash2,
    ZoomIn,
    ZoomOut,
  } from 'lucide-svelte';
  import {
    Background,
    MiniMap,
    Panel,
    SvelteFlow,
    useSvelteFlow,
    type Edge,
    type Node
  } from '@xyflow/svelte';
  import '@xyflow/svelte/dist/style.css';
  import { apiGetBlob, apiRequest, ApiError } from '$lib/api';
  import { anchoredMenu } from '$lib/services/menuPlacement';
  import { resolveNodeIcon } from '$lib/services/nodeIcons';
  import { COLLAPSE_SIZE, collapseCol, collapseCols, collapseLerp, foldNodes, forgetCollapse, isMorphing } from '$lib/stores/nodeCollapse';
  import { nodeHostBadgeLabel, primeHostNames, snapshotHostNames } from '$lib/services/cluster';
  import { appearance, type SavedTheme } from '$lib/stores/appearance';
  import ThemeToggle from '$lib/components/ThemeToggle.svelte';
  import CustomNode from '$lib/components/canvas/CustomNode.svelte';
  import NodeConfigModal from '$lib/components/canvas/NodeConfigModal.svelte';
  import ConfigBackupsDialog from '$lib/components/canvas/ConfigBackupsDialog.svelte';
  import NvramRecoveryDialog from '$lib/components/canvas/NvramRecoveryDialog.svelte';
  import NetworkNode from '$lib/components/canvas/NetworkNode.svelte';
  import LinkEdge from '$lib/components/canvas/LinkEdge.svelte';
  import AnnotationLayer from '$lib/components/canvas/AnnotationLayer.svelte';
  import LinkPreview from '$lib/components/canvas/LinkPreview.svelte';
  import LinkConfirmModal from '$lib/components/canvas/LinkConfirmModal.svelte';
  import DeleteConfirmDialog from '$lib/components/DeleteConfirmDialog.svelte';
  import NetworkConfigModal from '$lib/components/canvas/NetworkConfigModal.svelte';
  import PortInfoPopover from '$lib/components/canvas/PortInfoPopover.svelte';
  import LinkInspector from '$lib/components/canvas/LinkInspector.svelte';
  import { LINK_EDGE_KEYBOARD_CONTEXT, type LinkEdgeKeyboard } from '$lib/services/linkRuntime';
  import { selectedPortInfoStore, type SelectedPortInfo } from '$lib/stores/portInfo';
  import { canvasPrefs } from '$lib/stores/canvasPrefs';
  import { infoPanels } from '$lib/stores/infoPanels';
  import { networkSharing, type NetworkModalType } from '$lib/services/networkSharing';
  import { FRAME_WIDTH, FRAME_ROW_LIMIT, networkFrameHeight, networkFrameRows, frameFits, frameRowPosition } from '$lib/services/networkFrame';
  import {
    dhcpEnabled,
    dhcpToggle,
    LEASES_KEPT_NOTE,
    networkConfigurable,
    networkKind,
    ONE_DHCP_SERVER_NOTE
  } from '$lib/services/networkDhcp';
  import { fieldError } from '$lib/services/apiErrors';
  import { nodeOffersSnippetRun } from '$lib/services/consoleSnippetUi';
  import { toastStore } from '$lib/stores/toasts';
  import {
    createLayoutDebouncer,
    LayoutConflictError,
    type LayoutDebouncer,
  } from '$lib/services/labApi';
  import {
    createPortPositionMemo,
    nudgeAwayFromPorts,
    placeInterfaces,
    separatePortPositions,
    type NodeBox,
  } from '$lib/services/portLayout';
  import type { Obstacle } from '$lib/services/router';
  import { createWsClient, type WsClient, type WsMessage } from '$lib/services/wsClient';
  import { labState, type LabEditorState } from '$lib/stores/labState';
  import {
    createLabWsStores,
    type LabWsStores,
    type LinkChangeEvent,
    type NodeRuntimeEvent,
  } from '$lib/stores/labWs';
  import { createNodeCatalogLoader, findNodeTemplate, type NodeCatalogLoader } from '$lib/services/nodeCatalogLoader';
  import { deriveEdges, attachRouteObstacles, slotPosition } from '$lib/services/canvasEdges';
  import { createIdentityStabilizer } from '$lib/services/flowIdentity';
  import { createdFromLinkResponse, type LinkCreateResponse } from '$lib/services/linkCreate';
  import { reservedMgmtInterfaceIndex } from '$lib/services/mgmtNic';
  import {
    dragLinkStore,
    getDragLinkSnapshot,
    type DragEndpoint,
    type DragLinkSnapshot,
  } from '$lib/stores/dragLink';
  import type {
    ConfigCapabilities,
    LabDefaults,
    LabViewport,
    Link,
    LinkEndpointPositions,
    LinkReconciliation,
    LinkStyle,
    LiveMacState,
    NetworkCreateConfig,
    NetworkData,
    NetworkType,
    NodeBatchCreateResult,
    NodeCatalog,
    NodeData,
    PortPosition,
    TemplateCapabilities,
    TopologyLink
  } from '$lib/types';

  export let labId: string;
  export let zenMode = false;
  // Snapshot once per canvas mount; background lab refreshes must preserve local pan/zoom.
  const openingMeta = get(labState).meta;
  const initialViewport = openingMeta?.viewport_authored ? openingMeta.viewport ?? undefined : undefined;
  /** v2 links[] — the source of truth for edges (US-082). */
  /** v2 lab defaults (notably ``link_style`` for edge routing). */
  export let consoleSelectorWindows: ConsoleSelectorWindow[] = [];
  export let consoleMinimizedWindows: ConsoleMinimizedBar[] = [];

  type PaletteNetworkItem = {
    kind: 'network';
    title: string;
    subtitle: string;
    networkType: NetworkModalType;
  };
  type PaletteItem = PaletteNetworkItem;

  // Single source of truth for the network palette. Add new entries here as
  // more network types ship; ``networkType`` is the wire value posted to
  // ``POST /api/labs/{path}/networks`` and must match ``NetworkType``, except
  // ``shared_network`` (#319), which posts the type of the network it joins.
  const NETWORK_PALETTE: PaletteNetworkItem[] = [
    { kind: 'network', title: 'Bridge Network', subtitle: 'linux_bridge', networkType: 'linux_bridge' },
    { kind: 'network', title: 'NAT-Cloud', subtitle: 'DHCP + outbound NAT', networkType: 'nat_cloud' },
    { kind: 'network', title: 'Bridge-Cloud', subtitle: 'Transparent host bridge', networkType: 'bridge_cloud' },
    { kind: 'network', title: 'Shared network', subtitle: 'Offered by another lab', networkType: 'shared_network' }
  ];
  type ConsoleSelectorWindow = {
    id: number;
    nodeName: string;
    isFront: boolean;
    isMinimized: boolean;
  };
  type ConsoleMinimizedBar = {
    id: number;
    nodeName: string;
  };
  type LinkEndpointKey = 'from' | 'to';
  type ConnectionPointRef = { linkId: string; endpointKey: LinkEndpointKey; stroke?: string };
  type LabNodeAction = 'start' | 'stop';
  type NodeLifecycleAction = LabNodeAction | 'wipe';
  type ConnectionPointTarget =
    | {
        kind: 'node';
        nodeId: number;
        interfaceIndex: number;
        linkId?: string;
        endpointKey?: LinkEndpointKey;
      }
    | { kind: 'network'; networkId: number; linkId: string; endpointKey?: LinkEndpointKey };

  const dispatch = createEventDispatcher<{
    console: { nodeId: number; node: NodeData; mode: 'primary' | 'second' };
    recordings: { node: NodeData };
    // #429: the lab's snippet runs (of one node when it has one), and a run
    // started from outside the console — the page opens that exact console.
    snippets: { node: NodeData | null };
    'run-snippet': { node: NodeData; mode: 'primary' | 'second' };
    'console-select': { tabId: number };
    'console-restore': { tabId: number };
    'console-close': { tabId: number };
    'console-maximize': { tabId: number };
    changed: {
      reason: string;
      nodeId?: number;
      node?: NodeData;
      nodes?: Record<string, NodeData>;
      networks?: Record<string, NetworkData>;
      topology?: TopologyLink[];
    };
    // #153: per-link mutation arriving via WS so the page can splice
    // links[] without a full loadLab(). Cascade deletes (e.g. orphan
    // implicit-bridge halves) deliver one event per link_id.
    'link-change': LinkChangeEvent;
    'snapshot-needed': void;
  }>();

  const nodeTypes = {
    device: CustomNode,
    network: NetworkNode
  } as unknown as Record<string, never>;
  const edgeTypes = {
    link: LinkEdge
  } as unknown as Record<string, never>;
  const defaultEdgeOptions = { type: 'default' };
  const proOptions = { hideAttribution: true };
  const { fitView, screenToFlowPosition, zoomIn, zoomOut, getViewport } = useSvelteFlow();

  // #248: every mutating endpoint response carries the post-write lab
  // revision; adopting it keeps the If-Match token fresh without a reload,
  // so single-session edits no longer spuriously 412 on the next write.
  function adoptRevision(response: unknown): boolean {
    if (canvasDestroyed || ($labState.labId && $labState.labId !== labId)) return false;
    const revision = (response as { revision?: unknown } | null)?.revision;
    if (typeof revision === 'number') {
      if ($labState.revision !== null && revision < $labState.revision) {
        dispatch('snapshot-needed');
        return false;
      }
      labState.setRevision(revision);
    }
    return true;
  }

  let layoutRevision: number | null = null;
  $: if (!canvasDestroyed && $labState.labId === labId) layoutRevision = $labState.revision;

  const layoutDebouncer: LayoutDebouncer = createLayoutDebouncer(labId, {
    delayMs: 500,
    // #245: guard writes with the store's revision; the response carries the
    // post-write revision so the next write is checked against fresh state.
    versionProvider: () => layoutRevision,
    onApplied: (result) => {
      const revision = (result as { revision?: unknown } | null)?.revision;
      if (typeof revision === 'number') layoutRevision = Math.max(layoutRevision ?? revision, revision);
      if (!canvasDestroyed && $labState.labId === labId) adoptRevision(result);
    },
    onError: (err) => {
      if (canvasDestroyed || $labState.labId !== labId) return;
      if (err instanceof LayoutConflictError) {
        // The payload requeued; the page re-adopts the server snapshot
        // (keeping our pending positions) and retries the flush with the
        // fresh revision via the 'layout-conflict' handler.
        toastStore.push('Lab changed in another session — reloading latest state.', 'error');
        dispatchCanvasChange('layout-conflict');
        return;
      }
      const message = err instanceof Error ? err.message : 'Layout save failed';
      toastStore.push(message, 'error');
    },
  });
  let dragLinkSourceAnchor: { x: number; y: number } | null = null;
  const defaultTemplateCapabilities: TemplateCapabilities = {
    hotplug: true,
    max_nics: 8,
    machine: 'q35',
  };
  const NETWORK_CARD_HEIGHT = 50;
  let requestedFrameId: number | null = null;
  let activeFrameBox: NodeBox | null = null;
  let frameZoomHigh = true;
  let frameLabId = labId;
  $: if (frameLabId !== labId) {
    frameLabId = labId;
    requestedFrameId = null;
  }
  let topologyChangeBanner:
    | {
        message: string;
        nodeNames: string[];
      }
    | null = null;
  let topologyChangeBannerTimer: ReturnType<typeof setTimeout> | null = null;

  $: selectedPortInfo = $selectedPortInfoStore;

  function resolveInterfacePeerLabel(nodeId: number, interfaceIndex: number): string | null {
    for (const link of $labState.links) {
      const fromMatches =
        link.from?.node_id === nodeId && link.from?.interface_index === interfaceIndex;
      const toMatches =
        link.to?.node_id === nodeId && link.to?.interface_index === interfaceIndex;
      if (!fromMatches && !toMatches) continue;
      const other = fromMatches ? link.to : link.from;
      if (!other) continue;
      if (typeof other.network_id === 'number') {
        const network = $labState.networks[String(other.network_id)];
        return network?.name ?? `network ${other.network_id}`;
      }
      if (typeof other.node_id === 'number') {
        const peerNode = $labState.nodes[String(other.node_id)];
        if (!peerNode) return `node ${other.node_id}`;
        const peerIface =
          typeof other.interface_index === 'number'
            ? peerNode.interfaces[other.interface_index]
            : undefined;
        if (peerIface) return `${peerNode.name} · ${peerIface.name}`;
        return peerNode.name;
      }
    }
    return null;
  }

  function resolveNetworkPeerLabel(networkId: number): string | null {
    const peers: string[] = [];
    for (const link of $labState.links) {
      const fromMatches = link.from?.network_id === networkId;
      const toMatches = link.to?.network_id === networkId;
      if (!fromMatches && !toMatches) continue;
      const other = fromMatches ? link.to : link.from;
      if (!other) continue;
      if (typeof other.node_id === 'number') {
        const peerNode = $labState.nodes[String(other.node_id)];
        const nodeLabel = peerNode?.name ?? `node ${other.node_id}`;
        const peerIface =
          peerNode && typeof other.interface_index === 'number'
            ? peerNode.interfaces[other.interface_index]
            : undefined;
        peers.push(peerIface ? `${nodeLabel} · ${peerIface.name}` : nodeLabel);
      } else if (typeof other.network_id === 'number') {
        const network = $labState.networks[String(other.network_id)];
        peers.push(network?.name ?? `network ${other.network_id}`);
      }
    }
    if (peers.length === 0) return null;
    if (peers.length === 1) return peers[0];
    return `${peers.length} peers: ${peers.join(', ')}`;
  }

  function getLiveMacFor(nodeId: number, interfaceIndex: number): LiveMacState | null {
    if (!labWsStores) return null;
    const key = `${nodeId}:${interfaceIndex}`;
    return get(labWsStores.liveMacs)[key] ?? null;
  }

  function closePortInfo() {
    selectedPortInfoStore.set(null);
  }

  $: {
    const snapshot = $dragLinkStore;
    if (snapshot.state === 'idle') {
      dragLinkSourceAnchor = null;
    } else if (snapshot.state === 'port_pressed' && snapshot.pointer) {
      dragLinkSourceAnchor = { x: snapshot.pointer.x, y: snapshot.pointer.y };
    }
  }

  $: {
    const snapshot = $dragLinkStore;
    if (snapshot.state === 'confirming') {
      gateLinkConfirmIfNeeded(snapshot);
    }
  }

  const nodesStore = writable<Node[]>([]);
  const edgesStore = writable<Edge[]>([]);

  let selectedEdgeId: string | null = null;
  let paletteLoading = true;
  let paletteItems: PaletteItem[] = [];
  let networkPaletteItems: PaletteNetworkItem[] = [];
  let addMenuStep: 'closed' | 'kind' | 'item' = 'closed';
  let addMenuKind: 'network' | null = null;
  let canvasLocked = false;
  let nodeCatalog: NodeCatalog | null = null;
  let nodeCatalogUnavailable = false;
  let catalogLoader: NodeCatalogLoader | null = null;
  let nodeModalOpen = false;
  let nodeModalMode: 'create' | 'edit' = 'create';
  let nodeModalNode: NodeData | null = null;
  let nodeModalSubmitting = false;
  let nodeCreateAnchor = { x: 200, y: 200 };

  let networkModalOpen = false;
  let networkModalDefaultName = '';
  let networkModalDefaultType: NetworkModalType = 'linux_bridge';
  /** #320: set while the modal edits an existing NAT-Cloud. */
  let editingNetwork: NetworkData | null = null;
  let networkSaving = false;
  let networkSaveError: { message: string; field?: string } | null = null;
  let pendingNetworkPosition: { x: number; y: number } | null = null;
  let zenDialog: 'node' | 'network' | null = null;
  $: if (!zenMode) zenDialog = null;
  $: hideNodeModal = zenMode && zenDialog !== 'node';
  $: hideNetworkModal = zenMode && zenDialog !== 'network';
  let nodeActionSequence = 0;
  const nodeActionTokens = new Map<number, number>();
  const nodeActionPollSchedule = [0, 250, 500, 1000, 2000];
  let canvasDestroyed = false;
  let labNodeAction: LabNodeActionState | null = null;
  /**
   * #436 — devices whose last bulk lab action failed, kept after the run so
   * each can be retried individually. Cleared on retry, dismissal, lab
   * change, and a fresh bulk run.
   */
  let labNodeFailures: { action: LabNodeAction; entries: LabNodeActionEntry[] } | null = null;
  let iolSnapshotPending: Record<number, boolean> = {};
  let iolExportPending: Partial<Record<number, AbortController>> = {};
  let iolExportLabId = labId;

  /**
   * #436 — per-device report of one bulk lab action: the assigned host,
   * live state, and the failure reason once known. Host labels resolve from
   * the node read model (`assigned_host_id`/`assigned_host_name`) and from
   * `node_runtime` events (which carry `host_id`), so a Start All started
   * before placement still reports the host the controller chose.
   */
  type LabNodeActionEntry = {
    nodeId: number;
    name: string;
    /** Host display name once placement is known; null while placing. */
    host: string | null;
    state: 'pending' | 'active' | 'done' | 'failed';
    /** Live progress message or the failure reason. */
    message: string | null;
  };

  type LabNodeActionState = {
    action: LabNodeAction;
    completed: number;
    total: number;
    entries: LabNodeActionEntry[];
  };

  // #436 — host display names for badges and Start All reporting; the
  // placement-name cache primes once per session (see services/cluster.ts).
  let hostNames: ReadonlyMap<string, string> = new Map();
  /** #436: trailing-edge throttle for cluster-runtime-driven re-snapshots. */
  let runtimeResnapshotTimer: ReturnType<typeof setTimeout> | null = null;
  /** Unsubscribe handle for the cluster node_runtime event feed. */
  let nodeRuntimeUnsub: (() => void) | null = null;
  $: if (iolExportLabId !== labId) {
    iolExportLabId = labId;
    cancelIolExports();
  }
  const labControlButtonClass = 'inline-flex h-8 w-8 items-center justify-center rounded-lg border border-gray-800 bg-gray-950/80 text-gray-200 transition enabled:hover:border-blue-500/40 enabled:hover:text-white disabled:cursor-not-allowed disabled:opacity-40';

  $: canStartLabNodes = Object.values($labState.nodes).some((node) => isEligibleForLabAction(node, 'start'));
  $: canStopLabNodes = Object.values($labState.nodes).some((node) => isEligibleForLabAction(node, 'stop'));
  let menu:
    | {
        x: number;
        y: number;
        targetId: string;
        targetType: 'node' | 'network' | 'edge' | 'port' | 'pane';
      }
    | null = null;
  /** Flow position of the empty-pane context menu (#733), for placing new elements. */
  let paneMenuPosition: { x: number; y: number } | null = null;
  let portMenuTarget: ConnectionPointTarget | null = null;
  /** Nodes awaiting delete confirmation (#338, #527); no DELETE is sent until confirmed. */
  let nodeDeleteConfirm: Array<{ id: number; name: string }> | null = null;
  let nodeDeleteBusy = false;
  /** Node awaiting wipe confirmation (#522); no wipe request is sent until confirmed. */
  let nodeWipeConfirm: { id: number; name: string } | null = null;
  let nodeWipeBusy = false;
  /** Node awaiting config-backup purge confirmation (#694). */
  let nodePurgeConfirm: { id: number; name: string } | null = null;
  let nodePurgeBusy = false;
  /** Node whose configuration backups the dialog is reviewing (#767). */
  let configBackupsNode: NodeData | null = null;
  let nvramRecoveryNode: NodeData | null = null;

  // #268 — the node the context menu currently targets. The Console entry
  // renders one pill per available console mode from this node's config.
  $: menuNode = (() => {
    if (!menu || menu.targetType !== 'node') return null;
    const decoded = decodeId(menu.targetId);
    if (!decoded) return null;
    return $labState.nodes[String(decoded.id)] ?? null;
  })();

  $: menuNetwork = (() => {
    if (!menu || menu.targetType !== 'network') return null;
    const decoded = decodeId(menu.targetId);
    if (!decoded) return null;
    return $labState.networks[String(decoded.id)] ?? null;
  })();
  $: menuSharing = menuNetwork ? networkSharing(menuNetwork) : null;
  $: menuSnippetRoles = menuNode
    ? (['primary', 'second'] as const).filter((role) => nodeOffersSnippetRun(menuNode, role))
    : [];
  $: menuConfigurable = menuNetwork ? networkConfigurable(menuNetwork) : false;
  $: menuDhcp = menuNetwork ? dhcpToggle(menuNetwork) : null;
  $: menuDhcpPending = menuNetwork ? dhcpPending[menuNetwork.id] === true : false;
  /** Networks whose right-click DHCP change is in flight (#325). */
  let dhcpPending: Record<number, boolean> = {};

  // #421: minimap node colors read the palette tokens (Dark values are the
  // historical literals); MinimapNode applies them as an inline `fill`.
  const nodeColor = (node: Node) => {
    if (node.type === 'network') return 'var(--status-network-dot)';
    if (node.data?.status === 2) return 'var(--status-running-dot)';
    return 'rgb(var(--gray-600-rgb))';
  };

  function deepClone<T>(value: T): T {
    return JSON.parse(JSON.stringify(value)) as T;
  }

  function clearTopologyChangeBanner() {
    if (topologyChangeBannerTimer) {
      clearTimeout(topologyChangeBannerTimer);
      topologyChangeBannerTimer = null;
    }
    topologyChangeBanner = null;
  }

  function showTopologyChangeBanner(nodeNames: string[]) {
    const uniqueNodeNames = [...new Set(nodeNames)].filter((name) => name.length > 0);
    const suffix = uniqueNodeNames.length ? `: ${uniqueNodeNames.join(', ')}` : '';
    topologyChangeBanner = {
      message: `Restart required to change topology${suffix}`,
      nodeNames: uniqueNodeNames,
    };

    if (topologyChangeBannerTimer) {
      clearTimeout(topologyChangeBannerTimer);
    }
    topologyChangeBannerTimer = setTimeout(() => {
      topologyChangeBanner = null;
      topologyChangeBannerTimer = null;
    }, 5000);
  }

  function resolveNodeCapabilities(node: NodeData): TemplateCapabilities {
    const templateCapabilities = node.capabilities ?? findNodeTemplate(nodeCatalog?.templates ?? [], node)?.capabilities;
    return templateCapabilities ?? defaultTemplateCapabilities;
  }

  function resolveEndpointNode(endpoint: DragEndpoint | null): NodeData | null {
    if (endpoint?.kind !== 'interface' && endpoint?.kind !== 'node-slot') {
      return null;
    }
    return $labState.nodes[String(endpoint.nodeId)] ?? null;
  }

  /**
   * True when the endpoint targets a NIC that does not exist at boot time.
   * Attaching those needs QMP hot-plug; links to boot interfaces are
   * host-only (issue #174) and work on any machine type while running.
   *
   * A node-slot endpoint is NOT a new NIC: the confirm modal's interface
   * picker only offers existing unconnected interfaces, so a slot drag
   * always resolves to a boot NIC. Gating it here would block the only UI
   * path to unused interfaces (ports render only for linked interfaces).
   */
  function endpointNeedsNewNic(endpoint: DragEndpoint | null): boolean {
    if (!endpoint) return false;
    if (endpoint.kind === 'node-slot') return false;
    if (endpoint.kind === 'interface') {
      const node = $labState.nodes[String(endpoint.nodeId)];
      const bootCount = node?.interfaces?.length ?? node?.ethernet ?? 0;
      return endpoint.interfaceIndex >= bootCount;
    }
    return false;
  }

  function blockedTopologyChangeNodes(snapshot: DragLinkSnapshot): NodeData[] {
    const seenNodeIds = new Set<number>();
    const blocked: NodeData[] = [];
    for (const endpoint of [snapshot.source, snapshot.target]) {
      const node = resolveEndpointNode(endpoint);
      if (!node || node.status !== 2) continue;
      const blockedHere =
        endpointNeedsNewNic(endpoint) && resolveNodeCapabilities(node).hotplug === false;
      if (!blockedHere) continue;
      if (!seenNodeIds.has(node.id)) {
        seenNodeIds.add(node.id);
        blocked.push(node);
      }
    }
    return blocked;
  }

  function gateLinkConfirmIfNeeded(snapshot: DragLinkSnapshot): boolean {
    const blockedNodes = blockedTopologyChangeNodes(snapshot);
    if (blockedNodes.length === 0) {
      return false;
    }

    dragLinkStore.cancel();
    dragLinkSourceAnchor = null;
    showTopologyChangeBanner(blockedNodes.map((node) => node.name));
    return true;
  }

  function dispatchCanvasChange(reason: string, detail: Record<string, unknown> = {}) {
    dispatch('changed', {
      reason,
      ...detail,
    });
  }

  function pause(ms: number) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  async function settleNodeAction(
    nodeId: number,
    actionLabId: string,
    actionIsCurrent: () => boolean,
    action: NodeLifecycleAction,
    targetStatus: 0 | 2,
    transientStatus: 'starting' | 'stopping',
    bulk: boolean
  ) {
    for (const delayMs of nodeActionPollSchedule) {
      if (delayMs > 0) {
        await pause(delayMs);
      }
      if (!actionIsCurrent()) return false;

      const nodesPath = `/labs/${actionLabId}/nodes`;
      const options = { suppressToast: true };
      // Bulk actions only need to refresh the affected node. Listing every
      // node here would reconcile the entire lab once per action and poll.
      const refreshedNode = bulk
        ? (await apiRequest<NodeData>(`${nodesPath}/${nodeId}`, options)).data
        : (await apiRequest<Record<string, NodeData>>(nodesPath, options)).data?.[String(nodeId)];
      const currentNode = $labState.nodes[String(nodeId)];
      if (!actionIsCurrent() || !refreshedNode || !currentNode) return false;

      // A bulk run can outlast local canvas edits. Adopt just the refreshed
      // runtime fields and preserve the current node's geometry and config.
      const nextNode = bulk
        ? {
          ...currentNode,
          status: refreshedNode.status,
          cpu_usage: refreshedNode.cpu_usage,
          ram_usage: refreshedNode.ram_usage,
          // #436 F12: placement and the controller's runtime truth move with
          // the status; copy them or the node keeps a stale host and state.
          runtime_state: refreshedNode.runtime_state,
          runtime_error: refreshedNode.runtime_error,
          assigned_host_id: refreshedNode.assigned_host_id,
          assigned_host_name: refreshedNode.assigned_host_name,
          data_host_id: refreshedNode.data_host_id,
        }
        : { ...refreshedNode };
      // #436 F12: `status` stays 2 while the controller reports `unknown` or
      // `reserved`; only an observed `running` settles a start.
      const observedRunning = action !== 'start'
        || !refreshedNode.runtime_state
        || refreshedNode.runtime_state === 'running';
      if (refreshedNode.status === targetStatus && observedRunning) {
        delete nextNode.transientStatus;
        publishNodeAction(nextNode, `node-${action}`);
        return true;
      }
      nextNode.transientStatus = transientStatus;
      publishNodeAction(nextNode, `node-${action}-pending`);
    }

    return false;
  }

  function publishNodeAction(node: NodeData, reason: string) {
    labState.upsertNode(node.id, node);
    publishFlowState();
    dispatchCanvasChange(reason, { nodeId: node.id, node: deepClone(node) });
  }

  // #275 (revision): hover focus — while a node is hovered (and no wire
  // drag is in flight) the related set — the hovered node and its
  // connected nodes — pulses its card borders (#670) instead of dimming
  // everything else. Class changes touch only the few related nodes, never
  // the N-1 remainder, and edges are left untouched.
  const HOVER_CLEAR_GRACE_MS = 120;
  let hoverFocusId: string | null = null;
  let focusedId: string | null = null;
  let focusLabId = labId;
  $: if (focusLabId !== labId) {
    focusLabId = labId;
    focusedId = null;
    hoverFocusId = null;
    publishFlowState();
  }
  // Rapid pointer crossings fire mouseleave on the old node BEFORE
  // mouseenter on the new one; clearing focus synchronously on leave
  // would flash everything to full opacity between the two events
  // (visible flicker when sweeping across nodes). The clear is therefore
  // debounced by a short grace period that any new mouseenter cancels;
  // entering a node still applies its focus immediately.
  let hoverClearTimer: ReturnType<typeof setTimeout> | null = null;

  function cancelPendingHoverClear() {
    if (hoverClearTimer !== null) {
      clearTimeout(hoverClearTimer);
      hoverClearTimer = null;
    }
  }

  function setHoverFocus(nodeId: string | null) {
    cancelPendingHoverClear();
    if (hoverFocusId === nodeId) return;
    hoverFocusId = nodeId;
    publishFlowState();
  }

  function scheduleHoverClear() {
    if (hoverFocusId === null || hoverClearTimer !== null) return;
    hoverClearTimer = setTimeout(() => {
      hoverClearTimer = null;
      if (hoverFocusId !== null) {
        hoverFocusId = null;
        publishFlowState();
      }
    }, HOVER_CLEAR_GRACE_MS);
  }

  onDestroy(() => cancelPendingHoverClear());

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

  let lastProjectedLab: LabEditorState | undefined;
  let projectionDeferred = false;

  function publishFlowState() {
    if (activeNodeDrag) {
      projectionDeferred = true;
      return;
    }
    retainStableBoxes($labState, lastProjectedLab);
    if (requestedFrameId !== null && frameRows(requestedFrameId).length === 0) requestedFrameId = null;
    // Compute the expanded obstacle once per projection, not once per edge.
    activeFrameBox = requestedFrameId !== null && frameZoomHigh && frameHasSpace(requestedFrameId)
      ? frameCandidate(requestedFrameId)
      : null;
    const divergentByLinkId = divergentMapByLinkId();
    const builtNodes = buildFlowNodes(divergentByLinkId);
    const builtEdges = buildFlowEdges(divergentByLinkId);
    if (focusedId && !builtNodes.some((node) => node.id === focusedId)) {
      focusedId = null;
    }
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
    nodesStore.set(stabilizedNodes);
    edgesStore.set(stabilizedEdges);
    lastProjectedLab = $labState;
    projectionDeferred = false;
  }

  function setExplicitFocus(targetId: string | null) {
    focusedId = targetId;
    closeMenu();
    publishFlowState();
  }

  function projectLabChanges(state: LabEditorState, dragging: boolean) {
    if (dragging) return;
    if (
      projectionDeferred ||
      lastProjectedLab?.nodes !== state.nodes ||
      lastProjectedLab.networks !== state.networks ||
      lastProjectedLab.links !== state.links ||
      lastProjectedLab.defaults !== state.defaults
    ) {
      publishFlowState();
    }
  }

  $: projectLabChanges($labState, !!activeNodeDrag);

  // #436: host badges re-derive when the opt-in preference flips or a late
  // host-name prime lands — both change only the projected node data, never
  // the lab state itself. publishFlowState defers during a node drag and is
  // replayed by projectLabChanges when the drag ends.
  $: hostBadgesProjection($canvasPrefs.showHostBadges, hostNames);
  function hostBadgesProjection(enabled: boolean, names: ReadonlyMap<string, string>) {
    void enabled;
    void names;
    publishFlowState();
  }

  /** #436 — the lab is cluster-aware when any node carries a placement. */
  $: labHasClusterNodes = Object.values($labState.nodes).some((node) => node.assigned_host_id);

  /**
   * #436 — a ``node_runtime`` cluster event means a placement changed on the
   * controller (state, assigned host, status). Re-adopt the server snapshot
   * through the existing page path so the node read models — the display
   * source of truth — refresh; the event itself only feeds live progress.
   */
  function scheduleRuntimeResnapshot() {
    if (canvasDestroyed || runtimeResnapshotTimer !== null) return;
    // Trailing-edge coalescing: a Start All on N nodes emits several events
    // in quick succession and one refresh per burst is enough.
    runtimeResnapshotTimer = setTimeout(() => {
      runtimeResnapshotTimer = null;
      if (canvasDestroyed) return;
      dispatch('snapshot-needed');
    }, 250);
  }

  function handleNodeRuntimeEvent(event: NodeRuntimeEvent) {
    scheduleRuntimeResnapshot();
    if (!labNodeAction) return;
    const patch: Partial<LabNodeActionEntry> = {};
    if (event.host_id) patch.host = runtimeHostLabel(event.host_id);
    const message = typeof event.message === 'string' ? event.message.trim() : '';
    if (message) patch.message = message;
    if (Object.keys(patch).length > 0) markEntry(event.node_id, patch);
  }

  $: networkPaletteItems = paletteItems.filter(
    (item): item is PaletteNetworkItem => item.kind === 'network'
  );

  function nodeCardWidth(node: NodeData): number {
    const savedWidth = node.width ? Number.parseInt(node.width, 10) : 0;
    const hostnameWidth = Math.min(Math.max(node.name.length * 5.5 + 44, 152), 220);
    return Math.max(Number.isFinite(savedWidth) ? savedWidth + 48 : 0, hostnameWidth);
  }

  function networkCardWidth(network: NetworkData): number {
    const compactWidth = network.width ? network.width + 40 : 130;
    return frameIsExpanded(network.id) ? Math.max(FRAME_WIDTH, compactWidth) : compactWidth;
  }

  function frameRows(networkId: number) {
    return networkFrameRows(networkId, $labState.links, $labState.nodes);
  }

  function frameCandidate(networkId: number): NodeBox | null {
    const network = $labState.networks[String(networkId)];
    if (!network) return null;
    return { x: network.left || 100, y: network.top || 100, w: Math.max(FRAME_WIDTH, network.width ? network.width + 40 : 130), h: networkFrameHeight(frameRows(networkId).length) };
  }

  function frameHasSpace(networkId: number): boolean {
    const candidate = frameCandidate(networkId);
    if (!candidate) return false;
    const others: NodeBox[] = [];
    for (const node of Object.values($labState.nodes)) {
      const box = nodeBox(node.id);
      if (box) others.push(box);
    }
    for (const network of Object.values($labState.networks)) {
      if (network.id === networkId || !network.visibility) continue;
      others.push({ x: network.left || 100, y: network.top || 100, w: network.width ? network.width + 40 : 130, h: NETWORK_CARD_HEIGHT });
    }
    return frameFits(candidate, others);
  }

  function frameIsExpanded(networkId: number): boolean {
    return requestedFrameId === networkId && activeFrameBox !== null;
  }

  function toggleNetworkFrame(networkId: number) {
    const currentViewport = getViewport?.();
    if (currentViewport) frameZoomHigh = currentViewport.zoom >= 0.85;
    if (requestedFrameId === networkId) {
      requestedFrameId = null;
    } else if (!frameHasSpace(networkId)) {
      toastStore.push('Not enough space to show network connections. Move nearby items or open network info.', 'info');
      return;
    } else {
      requestedFrameId = networkId;
    }
    publishFlowState();
  }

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

  function retainStableBoxes(current: LabEditorState, previous: LabEditorState | undefined): void {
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

  function nodeBox(nodeId: number): NodeBox | null {
    const node = $labState.nodes[String(nodeId)];
    if (!node) return null;
    // #799: collapsed (or morphing) nodes present their interpolated
    // squircle box so port placement, spread and edge routing track the
    // animation frame by frame. Only the width interpolates — the card is
    // COLLAPSE_SIZE tall in both states (the expanded card is 72px too),
    // so the height stays constant.
    const col = collapseCol(nodeId);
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

  function networkBox(networkId: number): NodeBox | null {
    const network = $labState.networks[String(networkId)];
    if (!network) return null;
    return stableBox(`network:${networkId}`, {
      x: network.left || 100,
      y: network.top || 100,
      w: networkCardWidth(network),
      h: frameIsExpanded(networkId) ? networkFrameHeight(frameRows(networkId).length) : NETWORK_CARD_HEIGHT,
    });
  }

  function endpointBox(endpoint: Link['from'] | Link['to'] | null | undefined): NodeBox | null {
    if (!endpoint) return null;
    if (typeof endpoint.node_id === 'number') return nodeBox(endpoint.node_id);
    if (typeof endpoint.network_id === 'number') return networkBox(endpoint.network_id);
    return null;
  }

  function implicitLinkPairsByNetwork(): Map<number, Link[]> {
    const pairs = new Map<number, Link[]>();
    for (const link of $labState.links) {
      const networkId = link.to?.network_id;
      if (typeof networkId !== 'number') continue;
      const network = $labState.networks[String(networkId)];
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
    const ownBox = endpointBox(ownEndpoint);
    const peerBox = endpointBox(peerEndpoint);
    if (!ownBox || !peerBox) return null;

    return portPosition(link, key, endpointFlowId(ownEndpoint), ownBox, endpointFlowId(peerEndpoint), peerBox);
  }

  function buildConnectionPointPositions(divergentByLinkId: Record<string, LinkReconciliation> = {}): {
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
    const implicitPairs = implicitLinkPairsByNetwork();

    // Card boxes (visible ones only) so port placement can tell when the
    // gap-facing side's exit is boxed in by an unrelated card (#258).
    const routeBoxes = new Map<string, NodeBox>();
    const linkCounts = networkLinkCounts($labState.links);
    for (const nodeRecord of Object.values($labState.nodes)) {
      const box = nodeBox(nodeRecord.id);
      if (box) routeBoxes.set(`node${nodeRecord.id}`, box);
    }
    for (const networkRecord of Object.values($labState.networks)) {
      const box = networkBox(networkRecord.id);
      if (!box) continue;
      const networkLinkCount = linkCounts.get(networkRecord.id) ?? 0;
      const forceVisible = networkRecord.implicit === true && networkLinkCount !== 2;
      if (!networkRecord.visibility && !forceVisible) continue;
      routeBoxes.set(`network${networkRecord.id}`, box);
    }

    const portPosition = memoPortPositions(routeBoxes);
    for (const link of $labState.links) {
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
        const port = endpointPortPosition(link, key, implicitPairs, portPosition);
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
      const box = nodeBox(nodeId);
      if (box) node.set(nodeId, separatePositionRecord(positions, box));
    }

    for (const [networkId, positions] of network.entries()) {
      const box = networkBox(networkId);
      if (box) {
        const adjusted = separatePositionRecord(positions, box);
        if (frameIsExpanded(networkId)) {
          frameRows(networkId).slice(0, FRAME_ROW_LIMIT).forEach((row, index) => {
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
    for (const nodeRecord of Object.values($labState.nodes)) {
      const slot = firstFreeInterfaceDefaultPosition(nodeRecord);
      const box = nodeBox(nodeRecord.id);
      if (!slot || !box) continue;
      nodeOpenSlot.set(
        nodeRecord.id,
        nudgeAwayFromPorts(slot, Object.values(node.get(nodeRecord.id) ?? {}), box)
      );
    }

    for (const networkRecord of Object.values($labState.networks)) {
      const box = networkBox(networkRecord.id);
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
  function firstFreeInterfaceDefaultPosition(node: NodeData): PortPosition | null {
    const interfaces = node.interfaces ?? [];
    if (interfaces.length === 0) return null;
    const connected = new Set(connectedInterfaceIndexesForNode(node));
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

  function projectNodeIcons(flowNodes: Node[]): Node[] {
    const iconAssets = new Set(nodeCatalog?.icon_assets);
    // #421: artwork follows the theme being rendered — the active theme or
    // the draft previewed from Appearance settings.
    const theme = get(appearance).effectiveTheme;
    const templateDefaults = new Map(
      nodeCatalog?.templates.map((template) => [`${template.type}:${template.key}`, template.defaults])
    );
    return flowNodes.map((flowNode) => {
      const node = flowNode.type === 'device' ? $labState.nodes[String(flowNode.data.nodeId)] : undefined;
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

  // #421: a theme change only touches the artwork layer — card geometry,
  // selection and handles are untouched. During a node drag the nodes are
  // left alone and the change is replayed when the drag ends or is
  // cancelled, even when the lab data itself did not change.
  let iconThemeChangedDuringDrag = false;
  $: applyIconThemeChange($appearance.effectiveTheme);
  function applyIconThemeChange(_theme: SavedTheme) {
    if (activeNodeDrag) {
      iconThemeChangedDuringDrag = true;
      return;
    }
    nodesStore.update(projectNodeIcons);
  }
  $: replayIconThemeChange(!!activeNodeDrag);
  function replayIconThemeChange(dragging: boolean) {
    if (dragging || !iconThemeChangedDuringDrag) return;
    iconThemeChangedDuringDrag = false;
    nodesStore.update(projectNodeIcons);
  }

  function handleCardLifecycle(nodeId: number, action: LabNodeAction) {
    const current = $labState.nodes[String(nodeId)];
    if (!current || !isEligibleForLabAction(current, action)) return;
    void handleNodeAction(action, `node${nodeId}`);
  }

  function buildFlowNodes(divergentByLinkId: Record<string, LinkReconciliation> = {}): Node[] {
    const flowNodes: Node[] = [];
    const connectionPointPositions = buildConnectionPointPositions(divergentByLinkId);

    for (const node of Object.values($labState.nodes)) {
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
          hostLabel: $canvasPrefs.showHostBadges ? nodeHostBadgeLabel(node, hostNames) : null,
          onLifecycleAction: handleCardLifecycle,
          type: node.type,
          template: node.template,
          console: node.console,
          secondConsole: node.secondConsole?.trim() || null,
          onOpenConsole: (id: number, mode: 'primary' | 'second') => {
            const current = $labState.nodes[String(id)];
            if (current) dispatch('console', { nodeId: id, node: current, mode });
          },
          nodeId: node.id,
          interfaces: node.interfaces ?? [],
          connectedInterfaceIndexes: connectedInterfaceIndexesForNode(node),
          reservedMgmtInterfaceIndex: reservedMgmtInterfaceIndex(node),
          portPositionsByInterfaceIndex: connectionPointPositions.node.get(node.id) ?? {},
          portRefsByInterfaceIndex: connectionPointPositions.nodeRefs.get(node.id) ?? {},
          newConnectionPortPosition: connectionPointPositions.nodeOpenSlot.get(node.id) ?? null,
          highlightedInterfaceIndex: highlightedTargetForNode(node.id),
          highlightedNewConnection: highlightedNewConnectionForNode(node.id),
          interface_naming_scheme: node.interface_naming_scheme ?? null,
          // #799 — collapsing presentation: morph progress (0 = expanded
          // card, 1 = idle squircle) and the expanded width the canvas
          // geometry uses (nodeCardWidth) so the card's inline size matches
          // the box the placement math sees.
          collapse: collapseCol(node.id),
          cardWidth: nodeCardWidth(node)
        },
        style: `width: ${collapseLerp(nodeCardWidth(node), collapseCol(node.id)).toFixed(0)}px;`
      });
    }

    const linkIdsByNetwork = new Map<number, string[]>();
    for (const link of $labState.links) {
      if (!link?.id) continue;
      const networkId = link.to?.network_id;
      if (typeof networkId !== 'number') continue;
      if (!linkIdsByNetwork.has(networkId)) linkIdsByNetwork.set(networkId, []);
      linkIdsByNetwork.get(networkId)!.push(link.id);
    }

    for (const network of Object.values($labState.networks)) {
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
          frameRows: frameRows(network.id),
          frameExpanded: frameIsExpanded(network.id),
          frameRequested: requestedFrameId === network.id,
          toggleFrame: () => toggleNetworkFrame(network.id),
          brokenImplicit: isBrokenImplicit
        },
        style: `width: ${networkCardWidth(network)}px;`
      });
    }

    return projectNodeIcons(flowNodes);
  }

  const emptyReconciliation: Record<string, LinkReconciliation> = {};
  let lastReconciliation = emptyReconciliation;
  let cachedDivergence = emptyReconciliation;

  function divergentMapByLinkId(): Record<string, LinkReconciliation> {
    // Partition the unified reconciliation store into the two visual overlays.
    // When labWsStores is not yet mounted (SSR / pre-mount) both maps are empty
    // and links render with their default styling.
    const recon = labWsStores ? get(labWsStores.linkReconciliation) : emptyReconciliation;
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

  function buildFlowEdges(divergentByLinkId: Record<string, LinkReconciliation>): Edge[] {
    // Obstacle-avoiding orthogonal routes (#254/#258): hand every edge the
    // other cards' boxes so the router adds joints and detours around them
    // instead of passing underneath. Hidden implicit bridges stay
    // non-obstacles — nothing is drawn there to avoid.
    const routeObstacles = new Map<string, Obstacle>();
    const linkCounts = networkLinkCounts($labState.links);
    for (const node of Object.values($labState.nodes)) {
      routeObstacles.set(`node${node.id}`, nodeBox(node.id)!);
    }
    for (const network of Object.values($labState.networks)) {
      const networkLinkCount = linkCounts.get(network.id) ?? 0;
      const forceVisible = network.implicit === true && networkLinkCount !== 2;
      if (!network.visibility && !forceVisible) continue;
      routeObstacles.set(`network${network.id}`, networkBox(network.id)!);
    }

    return attachRouteObstacles(
      deriveEdges($labState.links, $labState.defaults, divergentByLinkId, $labState.networks),
      routeObstacles
    );
  }

  $: {
    // #799: collapse morphs emit once per frame — re-project so node boxes,
    // port placement and edge obstacles track the animation.
    void $collapseCols;
    publishFlowState();
  }

  // #799: the collapse store is module-scoped but node ids are per-lab small
  // integers — resync it whenever the lab's node set (or the lab itself)
  // changes, so a card left expanded in one lab never leaks into the next
  // and deleted nodes stop holding state.
  let collapseResyncKey = '';
  $: {
    const ids = Object.values($labState.nodes)
      .map((node) => node.id)
      .sort((a, b) => a - b);
    const labKey = String($labState.labId ?? '');
    const key = `${labKey}:${ids.join(',')}`;
    if (key !== collapseResyncKey) {
      const sep = collapseResyncKey.indexOf(':');
      const previousLab = sep >= 0 ? collapseResyncKey.slice(0, sep) : null;
      const previousIds = sep >= 0
        ? collapseResyncKey
            .slice(sep + 1)
            .split(',')
            .filter(Boolean)
            .map(Number)
        : [];
      collapseResyncKey = key;
      const next = new Set(ids);
      const added = ids.filter((id) => !previousIds.includes(id));
      const removed = previousIds.filter((id) => !next.has(id));
      // A different lab (or the initial bind) rests every card — ids repeat
      // across labs, so only the lab part changing is signal enough. Within
      // one lab, new nodes fold in and deleted ones are forgotten.
      if (previousLab === null || previousLab !== labKey) foldNodes(ids);
      else if (added.length) foldNodes(added);
      for (const id of removed) forgetCollapse(id);
    }
  }

  function closeMenu() {
    menu = null;
    menuReturnFocus = null;
    portMenuTarget = null;
    paneMenuPosition = null;
  }

  function closeAddMenu() {
    addMenuStep = 'closed';
    addMenuKind = null;
  }

  function toggleAddMenu() {
    if (addMenuStep === 'closed') {
      addMenuStep = 'kind';
      return;
    }

    closeAddMenu();
  }

  function centerFlowPosition(): { x: number; y: number } {
    return typeof window !== 'undefined'
      ? screenToFlowPosition(
          { x: Math.round(window.innerWidth * 0.5), y: Math.round(window.innerHeight * 0.5) },
          { snapToGrid: true }
        )
      : { x: 200, y: 200 };
  }

  function openCreateNodeModal() {
    openCreateNodeModalAt(centerFlowPosition());
  }

  function openCreateNodeModalAt(anchor: { x: number; y: number }) {
    nodeCreateAnchor = anchor;
    closeAddMenu();
    closeMenu();
    nodeModalMode = 'create';
    nodeModalNode = null;
    nodeModalOpen = true;
    if (zenMode) zenDialog = 'node';
  }

  function openEditNodeModal(targetId: string) {
    const decoded = decodeId(targetId);
    if (!decoded || decoded.type !== 'node') {
      return;
    }

    const node = $labState.nodes[String(decoded.id)];
    if (!node) {
      return;
    }

    closeMenu();
    nodeModalMode = 'edit';
    nodeModalNode = deepClone(node);
    nodeModalOpen = true;
    if (zenMode) zenDialog = 'node';
  }

  function openAddKind(kind: 'node' | 'network') {
    if (kind === 'node') {
      openCreateNodeModal();
      return;
    }

    addMenuKind = kind;
    addMenuStep = 'item';
  }

  function toggleCanvasLock() {
    canvasLocked = !canvasLocked;
    closeMenu();
    closeAddMenu();
  }

  async function handleZoomIn() {
    if (canvasLocked) return;
    await zoomIn({ duration: 120 });
    syncFrameZoom(getViewport?.());
  }

  async function handleZoomOut() {
    if (canvasLocked) return;
    await zoomOut({ duration: 120 });
    syncFrameZoom(getViewport?.());
  }

  async function handleFitView() {
    if (canvasLocked) return;
    await fitView({ duration: 180, padding: 0.2 });
    syncFrameZoom(getViewport?.());
  }

  function eventPoint(event: MouseEvent | TouchEvent): { x: number; y: number } {
    if ('clientX' in event) {
      return { x: event.clientX, y: event.clientY };
    }

    const touch = event.touches[0] ?? event.changedTouches[0];
    return {
      x: touch?.clientX ?? 0,
      y: touch?.clientY ?? 0
    };
  }

  onMount(() => {
    const loader = createNodeCatalogLoader({
      load: async () => {
        const response = await apiRequest<NodeCatalog>(`/labs/${labId}/node-catalog`, {
          suppressToast: true
        });
        return response.data;
      },
      onCatalog: (catalog) => {
        nodeCatalogUnavailable = false;
        nodeCatalog = catalog;
        nodesStore.update(projectNodeIcons);
        paletteItems = NETWORK_PALETTE;
        paletteLoading = false;
      },
      onError: () => {
        nodeCatalogUnavailable = true;
        paletteItems = NETWORK_PALETTE;
        paletteLoading = false;
      },
    });
    catalogLoader = loader;
    loader.refresh();
    return () => {
      loader.close();
      if (catalogLoader === loader) catalogLoader = null;
    };
  });

  function decodeId(elementId: string): { type: 'node' | 'network'; id: number } | null {
    if (elementId.startsWith('node')) {
      return { type: 'node', id: Number(elementId.slice(4)) };
    }
    if (elementId.startsWith('network')) {
      return { type: 'network', id: Number(elementId.slice(7)) };
    }
    return null;
  }

  function recalculateNetworks() {
    const usage = new Map<number, number>();
    const nextNetworks = { ...$labState.networks };

    for (const node of Object.values($labState.nodes)) {
      for (const iface of node.interfaces ?? []) {
        if (iface.network_id > 0) {
          usage.set(iface.network_id, (usage.get(iface.network_id) ?? 0) + 1);
        }
      }
    }

    for (const [networkKey, network] of Object.entries(nextNetworks)) {
      const count = usage.get(Number(networkKey)) ?? 0;
      network.count = count;
      if (!network.visibility && count === 0) {
        delete nextNetworks[networkKey];
      }
    }

    labState.setNetworks(nextNetworks);
  }

  let activeNodeDrag: Promise<void> | undefined;
  let resolveNodeDrag: (() => void) | undefined;

  function beginNodeDrag() {
    activeNodeDrag ??= new Promise<void>((resolve) => { resolveNodeDrag = resolve; });
  }

  function finishNodeDrag() {
    activeNodeDrag = undefined;
    resolveNodeDrag?.();
    resolveNodeDrag = undefined;
  }

  export async function waitForNodeDrag() {
    while (activeNodeDrag) await activeNodeDrag;
  }

  function handleNodeDragStop(event: CustomEvent<{ targetNode: Node | null }>) {
    finishNodeDrag();
    const movedNode = event.detail.targetNode;
    if (!movedNode) {
      return;
    }

    const decoded = decodeId(movedNode.id);
    if (!decoded) {
      return;
    }

    const left = Math.round(movedNode.position.x);
    const top = Math.round(movedNode.position.y);

    // #245 regression guard: never assign THROUGH $labState member paths —
    // Svelte 5 legacy compilation turns `$store.x.y = v` into
    // `store.set($store, …)`, and the labState facade has no `.set()`,
    // which threw `TypeError: e.set is not a function` on every drag stop
    // and silently killed all layout saves. Positions go through
    // labState.applyDragStop; the debouncer only fires when adopted.
    const applied =
      decoded.type === 'node'
        ? labState.applyDragStop('node', decoded.id, left, top)
        : labState.applyDragStop('network', decoded.id, left, top);
    if (!applied) {
      return;
    }
    if (decoded.type === 'node') {
      layoutDebouncer.pushNodePosition(decoded.id, left, top);
    } else {
      layoutDebouncer.pushNetworkPosition(decoded.id, left, top);
    }
  }

  function syncFrameZoom(viewport: LabViewport | undefined) {
    if (!viewport) return;
    const nextZoomHigh = frameZoomHigh ? viewport.zoom > 0.75 : viewport.zoom >= 0.85;
    if (nextZoomHigh !== frameZoomHigh) {
      frameZoomHigh = nextZoomHigh;
      if (requestedFrameId !== null) publishFlowState();
    }
  }

  function handleViewportEnd(viewport: LabViewport) {
    if (!viewport) return;
    syncFrameZoom(viewport);
    layoutDebouncer.pushViewport(viewport);
  }

  function getLinkIndexesForEdge(edgeId: string): number[] {
    const prefix = 'link:';
    if (edgeId.startsWith(prefix)) {
      const linkId = edgeId.slice(prefix.length);
      const index = $labState.links.findIndex((entry) => entry.id === linkId);
      return index >= 0 ? [index] : [];
    }

    const edge = buildFlowEdges(divergentMapByLinkId()).find((entry) => entry.id === edgeId);
    const implicitLinkIds = (edge?.data as { implicit_bridge_link_ids?: unknown } | undefined)
      ?.implicit_bridge_link_ids;
    if (!Array.isArray(implicitLinkIds)) return [];

    const ids = new Set(implicitLinkIds.map((id) => String(id)));
    return $labState.links
      .map((entry, index) => (entry?.id && ids.has(String(entry.id)) ? index : -1))
      .filter((index) => index >= 0);
  }

  async function deleteLink(edgeId: string) {
    const indexes = getLinkIndexesForEdge(edgeId);
    if (indexes.length === 0) {
      return;
    }

    const deleteIndexes = new Set(indexes);
    const linksToDelete = indexes
      .map((index) => $labState.links[index])
      .filter((link): link is Link => !!link?.id);
    for (const v2Link of linksToDelete) {
      if (
        typeof v2Link.from?.node_id === 'number' &&
        typeof v2Link.from.interface_index === 'number'
      ) {
        const node = $labState.nodes[String(v2Link.from.node_id)];
        const iface = node?.interfaces[v2Link.from.interface_index];
        if (iface) iface.network_id = 0;
      }
      if (
        typeof v2Link.to?.node_id === 'number' &&
        typeof v2Link.to.interface_index === 'number'
      ) {
        const node = $labState.nodes[String(v2Link.to.node_id)];
        const iface = node?.interfaces[v2Link.to.interface_index];
        if (iface) iface.network_id = 0;
      }
    }

    labState.setNodes({ ...$labState.nodes });
    labState.setTopology($labState.topology.filter((_, currentIndex) => !deleteIndexes.has(currentIndex)));
    labState.setLinks($labState.links.filter((_, currentIndex) => !deleteIndexes.has(currentIndex)));
    recalculateNetworks();
    publishFlowState();
    dispatchCanvasChange('topology', {
    });

    // Issue #174 follow-up: link deletion is a v2 link operation. Use
    // DELETE /links/{id} (the proper REST surface) instead of the legacy
    // PUT /topology — that endpoint regenerates links[] from topology[]
    // and used to silently wipe ALL surviving links on this lab when the
    // delete trimmed an entry from a $labState.topology that was already empty
    // (v2-only labs). tmp_ ids are placeholders for in-flight POST /links;
    // skip the DELETE because there's no server-side link yet.
    const persistedLinks = linksToDelete.filter((link) => !String(link.id).startsWith('tmp_'));
    if (persistedLinks.length === 0) return;

    try {
      const responses = await Promise.all(
        persistedLinks.map((link) =>
          apiRequest(`/labs/${labId}/links/${encodeURIComponent(link.id)}`, {
            method: 'DELETE',
            suppressToast: true,
          })
        )
      );
      responses.forEach(adoptRevision);
    } catch (error) {
      if (canvasDestroyed || $labState.labId !== labId) return;
      dispatch('snapshot-needed');
      const message =
        error instanceof ApiError
          ? error.message
          : error instanceof Error
            ? error.message
            : 'Failed to delete link';
      toastStore.push(message, 'error');
    }
  }

  async function setLinkStyle(edgeId: string, style: LinkStyle | null) {
    const indexes = getLinkIndexesForEdge(edgeId);
    if (indexes.length === 0) return;

    const updateIndexes = new Set(indexes);
    const targets = indexes
      .map((index) => $labState.links[index])
      .filter((link): link is Link => !!link?.id);
    if (targets.length === 0) return;

    labState.setLinks($labState.links.map((link, i) =>
      updateIndexes.has(i) ? { ...link, style_override: style } : link
    ));
    publishFlowState();

    // tmp_ ids are placeholders for in-flight POST /links; the eventual
    // server response will carry the override, so skip the PATCH.
    const persistedTargets = targets.filter((link) => !String(link.id).startsWith('tmp_'));
    if (persistedTargets.length === 0) return;

    try {
      const responses = await Promise.all(
        persistedTargets.map((link) =>
          apiRequest(`/labs/${labId}/links/${encodeURIComponent(link.id)}`, {
            method: 'PATCH',
            body: { style_override: style },
            suppressToast: true,
          })
        )
      );
      responses.forEach(adoptRevision);
    } catch (error) {
      if (canvasDestroyed || $labState.labId !== labId) return;
      dispatch('snapshot-needed');
      const message = error instanceof Error ? error.message : 'Failed to update link style';
      toastStore.push(message, 'error');
    }
  }

  // #268 — pill label for a console mode. A paired-template serial primary
  // is served by the runtime as a telnet server, so the HTML5 session (and
  // the pill) reports telnet.
  function consolePillLabel(mode: NodeData['console'] | null | undefined): string {
    if (!mode) return '';
    return mode === 'serial' ? 'telnet' : mode;
  }

  function isEligibleForLabAction(node: NodeData, action: LabNodeAction) {
    return node.status === (action === 'start' ? 0 : 2) && !node.transientStatus;
  }

  function supportsIolSnapshots(node: NodeData) {
    if (node.config_capabilities) return node.config_capabilities.snapshot === 'nvram';
    return node.type === 'iol' || node.type === 'iou';
  }

  /** #767 — the node's own declared config capabilities win; otherwise the resolved template's. */
  function resolveNodeConfigCapabilities(node: NodeData): ConfigCapabilities | null {
    return (
      node.config_capabilities ??
      findNodeTemplate(nodeCatalog?.templates ?? [], node)?.config ??
      null
    );
  }

  /** Disk config backups (#428) and their comparison exist only for QEMU nodes whose resolved capabilities declare a disk snapshot. */
  function supportsConfigBackups(node: NodeData) {
    if (node.type !== 'qemu') return false;
    return resolveNodeConfigCapabilities(node)?.snapshot === 'disk';
  }

  function nvramSnapshotPath(labId: string, nodeId: number, node: NodeData) {
    const legacyIol = node.type === 'iol' || node.type === 'iou';
    return legacyIol
      ? `/labs/${labId}/nodes/${nodeId}/iol-snapshot`
      : `/labs/${labId}/nodes/${nodeId}/config-snapshot`;
  }

  function isEligibleForIolSnapshot(node: NodeData) {
    return supportsIolSnapshots(node) && node.status === 0 && !node.transientStatus;
  }

  /** Patch one per-device entry of the active bulk run (no-op when absent). */
  function markEntry(nodeId: number, patch: Partial<LabNodeActionEntry>) {
    if (!labNodeAction) return;
    labNodeAction = {
      ...labNodeAction,
      entries: labNodeAction.entries.map((entry) =>
        entry.nodeId === nodeId ? { ...entry, ...patch } : entry
      ),
    };
  }

  /** Host display name for a runtime event's host id (cache, then raw id). */
  function runtimeHostLabel(hostId: string): string {
    return hostNames.get(hostId) ?? hostId;
  }

  /**
   * #436 — per-host progress lines for the bulk action chip. Only cluster
   * runs report hosts: a run with no placement yet (standalone labs) keeps
   * the plain completed/total count.
   */
  function labActionHostGroups(action: LabNodeActionState): Array<{ host: string; done: number; total: number }> {
    if (!action.entries.some((entry) => entry.host)) return [];
    const groups = new Map<string, { done: number; total: number }>();
    for (const entry of action.entries) {
      const key = entry.host ?? 'placing…';
      const group = groups.get(key) ?? { done: 0, total: 0 };
      group.total += 1;
      if (entry.state === 'done' || entry.state === 'failed') group.done += 1;
      groups.set(key, group);
    }
    return Array.from(groups.entries(), ([host, counts]) => ({ host, ...counts }));
  }

  /** #436 — retry one failed device from the last bulk run, individually. */
  function retryFailedLabNode(nodeId: number) {
    const failures = labNodeFailures;
    if (!failures) return;
    const entry = failures.entries.find((failed) => failed.nodeId === nodeId);
    if (!entry) return;
    const remaining = failures.entries.filter((failed) => failed.nodeId !== nodeId);
    labNodeFailures = remaining.length ? { ...failures, entries: remaining } : null;
    const node = $labState.nodes[String(nodeId)];
    if (!node || !isEligibleForLabAction(node, failures.action)) return;
    void runNodeLifecycle(failures.action, node);
  }

  async function runLabNodeAction(action: LabNodeAction) {
    if (labNodeAction) return;
    const candidates = Object.values($labState.nodes).filter((node) => isEligibleForLabAction(node, action));
    if (!candidates.length) return;

    const actionLabId = labId;
    const stillInLab = () => !canvasDestroyed && labId === actionLabId;
    const failures: Array<{ name: string; message: string }> = [];
    let succeeded = 0;
    labNodeFailures = null;
    labNodeAction = {
      action,
      completed: 0,
      total: candidates.length,
      // #436: one entry per device so the run can report its host, live
      // progress, and failure reason (node_runtime events fill these in).
      entries: candidates.map((candidate) => ({
        nodeId: candidate.id,
        name: candidate.name,
        host: nodeHostBadgeLabel(candidate, hostNames),
        state: 'pending',
        message: null,
      })),
    };
    try {
      // Run one lifecycle operation at a time so large labs don't flood the
      // runtime with concurrent image copies, launches, or status requests.
      for (const [index, candidate] of candidates.entries()) {
        if (!stillInLab()) return;
        const currentNode = $labState.nodes[String(candidate.id)];
        if (currentNode && isEligibleForLabAction(currentNode, action) && !nodeActionTokens.has(currentNode.id)) {
          // The read model may have refreshed since the run was queued. A
          // cluster event may already have reported this device's host —
          // only override it when the read model actually carries one.
          const readModelHost = nodeHostBadgeLabel(currentNode, hostNames);
          markEntry(candidate.id, {
            state: 'active',
            ...(readModelHost ? { host: readModelHost } : {}),
          });
          try {
            const settled = await runNodeLifecycle(action, currentNode, true);
            if (settled) {
              succeeded += 1;
              markEntry(candidate.id, { state: 'done' });
            } else {
              const message = 'Node did not reach the requested state.';
              failures.push({ name: currentNode.name, message });
              markEntry(candidate.id, { state: 'failed', message });
            }
          } catch (error) {
            const message = error instanceof Error ? error.message : 'The lifecycle request failed.';
            failures.push({ name: currentNode.name, message });
            markEntry(candidate.id, { state: 'failed', message });
          }
        } else if (currentNode) {
          // Became ineligible mid-run (another session reached the target
          // first, or a transition is in flight): report it as settled.
          markEntry(candidate.id, { state: 'done' });
        }
        labNodeAction = { ...labNodeAction!, completed: index + 1 };
      }

      if (!stillInLab()) return;
      const pastTense = action === 'start' ? 'Started' : 'Stopped';
      const success = `${pastTense} ${succeeded} ${succeeded === 1 ? 'node' : 'nodes'}.`;
      if (failures.length) {
        const [first, ...remaining] = failures;
        const more = remaining.length ? ` and ${remaining.length} more` : '';
        toastStore.push(`${success} Failed to ${action} ${first.name}${more}. ${first.message}`, 'error');
        // #436: keep the failed devices listed with their host and reason so
        // each can be retried individually; working devices stay untouched.
        labNodeFailures = {
          action,
          entries: (labNodeAction?.entries ?? []).filter((entry) => entry.state === 'failed'),
        };
      } else {
        toastStore.push(success, 'success');
      }
    } finally {
      labNodeAction = null;
    }
  }

  async function runNodeLifecycle(action: NodeLifecycleAction, node: NodeData, bulk = false) {
    const { id: nodeId } = node;
    if (nodeActionTokens.has(nodeId)) return false;
    const actionLabId = labId;
    const token = ++nodeActionSequence;
    const actionIsCurrent = () => !canvasDestroyed && labId === actionLabId && nodeActionTokens.get(nodeId) === token;
    const transientStatus = action === 'start' ? 'starting' : 'stopping';
    const targetStatus = action === 'start' ? 2 : 0;

    nodeActionTokens.set(nodeId, token);
    publishNodeAction({ ...node, transientStatus }, `node-${action}-pending`);
    try {
      const options = bulk ? { suppressToast: true, retry: 0 } : undefined;
      const response = await apiRequest<{ retained?: Array<{ name: string }> }>(
        `/labs/${actionLabId}/nodes/${nodeId}/${action}`,
        options
      );
      const retainedCount = action === 'wipe' ? (response?.data?.retained?.length ?? 0) : 0;
      if (retainedCount > 0 && actionIsCurrent()) {
        toastStore.push(
          `Node wiped. Kept ${retainedCount} platform configuration backup${retainedCount === 1 ? '' : 's'}.`,
          'success'
        );
      }
      return await settleNodeAction(nodeId, actionLabId, actionIsCurrent, action, targetStatus, transientStatus, bulk);
    } finally {
      if (actionIsCurrent()) {
        const currentNode = $labState.nodes[String(nodeId)];
        if (currentNode?.transientStatus === transientStatus) {
          const cleanedNode = { ...currentNode };
          delete cleanedNode.transientStatus;
          publishNodeAction(cleanedNode, 'node-edit');
        }
      }
      if (nodeActionTokens.get(nodeId) === token) nodeActionTokens.delete(nodeId);
    }
  }

  async function runIolSnapshot(node: NodeData) {
    const { id: nodeId } = node;
    if (!isEligibleForIolSnapshot(node) || nodeActionTokens.has(nodeId)) return;
    const actionLabId = labId;
    const token = ++nodeActionSequence;
    const actionIsCurrent = () => !canvasDestroyed && labId === actionLabId && nodeActionTokens.get(nodeId) === token;

    nodeActionTokens.set(nodeId, token);
    iolSnapshotPending = { ...iolSnapshotPending, [nodeId]: true };
    try {
      const response = await apiRequest(nvramSnapshotPath(actionLabId, nodeId, node), { method: 'POST' });
      if (actionIsCurrent()) toastStore.push(response.message || 'Snapshot saved.', 'success');
    } catch (_error) {
      // apiRequest already surfaced a toast; nothing else to do here.
    } finally {
      if (nodeActionTokens.get(nodeId) === token) {
        nodeActionTokens.delete(nodeId);
        const pending = { ...iolSnapshotPending };
        delete pending[nodeId];
        iolSnapshotPending = pending;
      }
    }
  }

  function cancelIolExports() {
    for (const controller of Object.values(iolExportPending)) controller?.abort();
    iolExportPending = {};
  }

  async function exportIolSnapshot(node: NodeData) {
    const { id: nodeId } = node;
    if (!supportsIolSnapshots(node) || iolExportPending[nodeId]) return;

    const actionLabId = labId;
    const controller = new AbortController();
    const actionIsCurrent = () => !canvasDestroyed && labId === actionLabId && !controller.signal.aborted;
    iolExportPending = { ...iolExportPending, [nodeId]: controller };

    try {
      const archive = await apiGetBlob(nvramSnapshotPath(actionLabId, nodeId, node), controller.signal);
      if (!actionIsCurrent()) return;
      if (archive.type !== 'application/x-tar') throw new Error('The server did not return a snapshot.');
      const snapshotKind = node.type === 'dynamips' ? 'dynamips' : 'iol';

      const url = URL.createObjectURL(archive);
      const link = document.createElement('a');
      link.href = url;
      link.download = `node-${nodeId}-${snapshotKind}-snapshot.tar`;
      document.body.appendChild(link);
      try {
        link.click();
      } finally {
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 0);
      }
    } catch (error) {
      if (actionIsCurrent()) {
        toastStore.push(error instanceof Error ? error.message : 'Unable to export the snapshot.', 'error');
      }
    } finally {
      if (iolExportPending[nodeId] === controller) {
        const pending = { ...iolExportPending };
        delete pending[nodeId];
        iolExportPending = pending;
      }
    }
  }

  async function handleNodeAction(
    action: NodeLifecycleAction | 'iol-snapshot' | 'iol-export' | 'nvram-recovery' | 'purge-backups' | 'delete' | 'console' | 'recordings' | 'snippets' | 'run-snippet',
    targetId: string,
    consoleMode: 'primary' | 'second' = 'primary'
  ) {
    closeMenu();
    const decoded = decodeId(targetId);
    if (!decoded || decoded.type !== 'node') {
      return;
    }

    const node = $labState.nodes[String(decoded.id)];
    if (!node) {
      return;
    }

    if (action === 'console') {
      dispatch('console', { nodeId: decoded.id, node, mode: consoleMode });
      return;
    }

    if (action === 'recordings') {
      dispatch('recordings', { node });
      return;
    }

    if (action === 'snippets') {
      dispatch('snippets', { node });
      return;
    }

    if (action === 'run-snippet') {
      dispatch('run-snippet', { node, mode: consoleMode });
      return;
    }

    if (action === 'delete') {
      // #338: confirm first — the backend deletes disks/data immediately.
      nodeDeleteConfirm = [{ id: decoded.id, name: node.name || `node ${decoded.id}` }];
      return;
    }

    if (action === 'wipe') {
      // #522: confirm first — wipe discards the node's disks and saved state.
      nodeWipeConfirm = { id: decoded.id, name: node.name || `node ${decoded.id}` };
      return;
    }

    if (action === 'purge-backups') {
      // #694: purging destroys retained config backups only; guest disks stay.
      if (node.status === 0 && !node.transientStatus) {
        nodePurgeConfirm = { id: decoded.id, name: node.name || `node ${decoded.id}` };
      }
      return;
    }

    if (action === 'iol-snapshot') {
      await runIolSnapshot(node);
      return;
    }

    if (action === 'iol-export') {
      await exportIolSnapshot(node);
      return;
    }

    if (action === 'nvram-recovery') {
      // #796 — the versioned NVRAM recovery history dialog, for nodes whose
      // declared capabilities use NVRAM snapshots (IOL/IOU, Dynamips).
      if (supportsIolSnapshots(node)) nvramRecoveryNode = node;
      return;
    }

    await runNodeLifecycle(action, node);
  }

  /**
   * Intercept SvelteFlow's Backspace deletion (#527) so selected nodes are
   * never silently removed from the canvas store without confirmation and
   * real backend deletion. Always returns false so SvelteFlow leaves
   * nodesStore/edgesStore untouched; actual removal happens in
   * confirmNodeDelete() after the user confirms.
   */
  async function handleBeforeDelete({ nodes }: { nodes: Node[]; edges: Edge[] }): Promise<boolean> {
    if (
      canvasLocked ||
      zenMode ||
      nodeDeleteBusy ||
      nodeDeleteConfirm ||
      nodeWipeConfirm ||
      nodePurgeConfirm ||
      nodeModalOpen ||
      networkModalOpen ||
      (typeof document !== 'undefined' &&
        document.querySelector('[role="dialog"][aria-modal="true"]') !== null)
    ) {
      return false;
    }

    const seen = new Set<number>();
    const targets: Array<{ id: number; name: string }> = [];
    for (const flowNode of nodes) {
      const decoded = decodeId(flowNode.id);
      if (!decoded || decoded.type !== 'node' || seen.has(decoded.id)) continue;
      const labNode = $labState.nodes[String(decoded.id)];
      if (!labNode) continue;
      seen.add(decoded.id);
      targets.push({ id: decoded.id, name: labNode.name || `node ${decoded.id}` });
    }

    if (targets.length > 0) {
      targets.sort(
        (a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }) || a.id - b.id
      );
      closeMenu();
      closeAddMenu();
      nodeDeleteConfirm = targets;
    }

    return false;
  }

  async function confirmNodeDelete() {
    if (!nodeDeleteConfirm || nodeDeleteConfirm.length === 0 || nodeDeleteBusy) return;
    const targets = [...nodeDeleteConfirm];
    nodeDeleteBusy = true;
    const deletedIds: number[] = [];
    const failedTargets: Array<{ id: number; name: string }> = [];
    let staleRevision = false;
    const isActiveLab = () => !canvasDestroyed && (!$labState.labId || $labState.labId === labId);
    try {
      for (const target of targets) {
        if (!isActiveLab()) {
          staleRevision = true;
          break;
        }
        try {
          const response = await apiRequest(`/labs/${labId}/nodes/${target.id}`, {
            method: 'DELETE'
          });
          if (!adoptRevision(response)) {
            staleRevision = true;
            break;
          }
          deletedIds.push(target.id);
        } catch {
          failedTargets.push(target);
        }
      }

      if (deletedIds.length > 0 && isActiveLab()) {
        const deletedSet = new Set(deletedIds);
        const deletedNodeRefs = new Set(deletedIds.map((id) => `node${id}`));
        const nextNodes = { ...$labState.nodes };
        for (const nodeId of deletedIds) {
          delete nextNodes[String(nodeId)];
        }
        labState.setNodes(nextNodes);
        labState.setTopology(
          $labState.topology.filter(
            (link) => !deletedNodeRefs.has(link.source) && !deletedNodeRefs.has(link.destination)
          )
        );
        labState.setLinks(
          $labState.links.filter(
            (link) =>
              (link.from?.node_id == null || !deletedSet.has(link.from.node_id)) &&
              (link.to?.node_id == null || !deletedSet.has(link.to.node_id))
          )
        );
        recalculateNetworks();
        publishFlowState();
        for (const nodeId of deletedIds) {
          dispatchCanvasChange('node-delete', { nodeId });
        }
      }

      if (staleRevision || failedTargets.length === 0) {
        nodeDeleteConfirm = null;
      } else {
        nodeDeleteConfirm = failedTargets;
      }
    } finally {
      nodeDeleteBusy = false;
    }
  }

  async function confirmNodeWipe() {
    if (!nodeWipeConfirm || nodeWipeBusy) return;
    const target = nodeWipeConfirm;
    const node = $labState.nodes[String(target.id)];
    if (!node) {
      nodeWipeConfirm = null;
      return;
    }
    nodeWipeBusy = true;
    try {
      const settled = await runNodeLifecycle('wipe', node);
      // Only close on a settled wipe; otherwise keep the dialog so the user
      // can retry or cancel (mirrors the delete dialog's failed targets).
      if (settled) nodeWipeConfirm = null;
    } catch {
      // apiRequest already surfaced the error; keep the dialog so the user
      // can retry the wipe or cancel.
    } finally {
      nodeWipeBusy = false;
    }
  }

  async function confirmNodePurge() {
    if (!nodePurgeConfirm || nodePurgeBusy) return;
    const target = nodePurgeConfirm;
    const actionLabId = labId;
    nodePurgeBusy = true;
    try {
      const response = await apiRequest(
        `/labs/${actionLabId}/nodes/${target.id}/config-backups/purge`,
        { method: 'POST' }
      );
      if (!canvasDestroyed && labId === actionLabId) {
        toastStore.push(response.message || 'Configuration backups purged.', 'success');
      }
      nodePurgeConfirm = null;
    } catch {
      // apiRequest already surfaced the error; keep the dialog so the user can retry or cancel.
    } finally {
      nodePurgeBusy = false;
    }
  }

  function handleEditNode(targetId: string) {
    openEditNodeModal(targetId);
  }

  // #767 — a reviewed config restore rewrote the node's stopped disk behind
  // the dialog. Re-read the node so the canvas adopts the server's current
  // runtime/disk-derived state instead of keeping pre-restore data.
  async function handleConfigRestored(event: CustomEvent<{ nodeId: number; outcome: string }>) {
    const { nodeId, outcome } = event.detail;
    try {
      const response = await apiRequest<NodeData>(`/labs/${labId}/nodes/${nodeId}`, {
        suppressToast: true
      });
      if (canvasDestroyed || !response.data) return;
      labState.upsertNode(response.data.id, response.data);
      publishFlowState();
      dispatchCanvasChange('config-restore', { nodeId, node: deepClone(response.data) });
      toastStore.push(`Configuration restore ${outcome} on node ${nodeId}.`, 'success');
    } catch {
      // Best-effort refresh; the next lab load reconciles the node's state.
    }
  }

  // #796 — selecting an NVRAM recovery point moved the node's active NVRAM
  // pointer behind the dialog. Re-read the node exactly like a config restore
  // so the canvas adopts the server's current runtime-derived state.
  async function handleNvramRestored(event: CustomEvent<{ nodeId: number; outcome: string }>) {
    const { nodeId, outcome } = event.detail;
    try {
      const response = await apiRequest<NodeData>(`/labs/${labId}/nodes/${nodeId}`, {
        suppressToast: true
      });
      if (canvasDestroyed || !response.data) return;
      labState.upsertNode(response.data.id, response.data);
      publishFlowState();
      dispatchCanvasChange('nvram-restore', { nodeId, node: deepClone(response.data) });
      toastStore.push(`NVRAM recovery point ${outcome} on node ${nodeId}.`, 'success');
    } catch {
      // Best-effort refresh; the next lab load reconciles the node's state.
    }
  }

  // #796 — a captured NVRAM recovery point can reconcile the node's runtime
  // record; adopt the server's re-read node exactly like a restore.
  async function handleNvramCaptured(event: CustomEvent<{ nodeId: number; name: string }>) {
    const { nodeId } = event.detail;
    try {
      const response = await apiRequest<NodeData>(`/labs/${labId}/nodes/${nodeId}`, {
        suppressToast: true
      });
      if (canvasDestroyed || !response.data) return;
      labState.upsertNode(response.data.id, response.data);
      publishFlowState();
      dispatchCanvasChange('nvram-capture', { nodeId, node: deepClone(response.data) });
    } catch {
      // Best-effort refresh; the next lab load reconciles the node's state.
    }
  }

  function handleNetworkInfo(targetId: string) {
    closeMenu();
    const decoded = decodeId(targetId);
    if (decoded?.type === 'network') {
      infoPanels.open('network', decoded.id);
    }
  }

  function handleNodeInfo(targetId: string) {
    closeMenu();
    const decoded = decodeId(targetId);
    if (decoded?.type === 'node') infoPanels.open('node', decoded.id);
  }

  async function handleNetworkSharing(targetId: string, shared: boolean) {
    closeMenu();
    const decoded = decodeId(targetId);
    if (!decoded || decoded.type !== 'network') {
      return;
    }
    try {
      const response = await apiRequest(`/labs/${labId}/networks/${decoded.id}/sharing`, {
        method: 'PUT',
        body: { shared }
      });
      if (!adoptRevision(response)) return;
      const updated = (response as unknown as { network: NetworkData }).network;
      const current = $labState.networks[String(decoded.id)];
      if (current) {
        labState.setNetworks({
          ...$labState.networks,
          [String(decoded.id)]: { ...current, shared: updated.shared === true }
        });
        publishFlowState();
      }
      toastStore.push(response.message, 'success');
    } catch (_error) {
      // apiRequest already surfaced a toast; nothing else to do here.
    }
  }

  async function handleNetworkDelete(targetId: string) {
    closeMenu();
    const decoded = decodeId(targetId);
    if (!decoded || decoded.type !== 'network') {
      return;
    }

    const response = await apiRequest(`/labs/${labId}/networks/${decoded.id}`, { method: 'DELETE' });
    if (!adoptRevision(response)) return;
    const nextNetworks = { ...$labState.networks };
    delete nextNetworks[String(decoded.id)];
    labState.setNetworks(nextNetworks);
    labState.setTopology($labState.topology.filter((link) => link.network_id !== decoded.id));
    for (const node of Object.values($labState.nodes)) {
      for (const iface of node.interfaces) {
        if (iface.network_id === decoded.id) {
          iface.network_id = 0;
        }
      }
    }
    labState.setNodes({ ...$labState.nodes });
    publishFlowState();
    dispatchCanvasChange('network-delete', {
    });
  }

  async function createNetworkAt(
    position: { x: number; y: number },
    options: { name: string; type: NetworkType; config?: NetworkCreateConfig }
  ) {
    const body: {
      name: string;
      type: NetworkType;
      left: number;
      top: number;
      config?: NetworkCreateConfig;
    } = {
      name: options.name,
      type: options.type,
      left: Math.round(position.x),
      top: Math.round(position.y)
    };
    if (options.config && Object.keys(options.config).length > 0) {
      body.config = options.config;
    }
    const response = await apiRequest<NetworkData>(`/labs/${labId}/networks`, {
      method: 'POST',
      body,
      suppressToast: true
    });
    // POST /networks (US-063/US-064) returns ``{...,"network": <record>}`` — the
    // single-record envelope chosen for write routes. List routes still use
    // ``data:``; ApiResponse<T>.data is therefore unset here.
    const created = (response as unknown as { network: NetworkData }).network;
    if (!adoptRevision(response)) return;
    labState.setNetworks({
      ...$labState.networks,
      [String(created.id)]: created
    });
    publishFlowState();
    dispatchCanvasChange('network-create', {
    });
  }

  function nextAvailableNetworkName(): string {
    // Lowest ``net-N`` not currently taken (case-insensitive, trimmed).
    // Earlier ``net-${count + 1}`` collided after deletes: removing
    // ``net-3`` from {net-1, net-2, net-3} dropped count to 2 → next
    // create suggested ``net-2`` which already exists, and the server
    // 409s. This walks the in-memory set to skip occupied slots.
    const used = new Set<string>();
    for (const id of Object.keys($labState.networks)) {
      const record = $labState.networks[id];
      if (record && typeof record.name === 'string') {
        const trimmed = record.name.trim().toLowerCase();
        if (trimmed) used.add(trimmed);
      }
    }
    let i = 1;
    while (used.has(`net-${i}`)) i += 1;
    return `net-${i}`;
  }

  function addPaletteItem(item: PaletteItem) {
    addPaletteItemAt(item, centerFlowPosition());
  }

  function addPaletteItemAt(item: PaletteItem, position: { x: number; y: number }) {
    if (item.kind === 'network') {
      pendingNetworkPosition = position;
      editingNetwork = null;
      networkSaveError = null;
      networkModalDefaultName = nextAvailableNetworkName();
      networkModalDefaultType = item.networkType;
      networkModalOpen = true;
      if (zenMode) zenDialog = 'network';
      closeAddMenu();
      closeMenu();
      return;
    }

    closeAddMenu();
  }

  async function onNetworkModalConfirm(
    event: CustomEvent<{ name: string; type: NetworkType; config?: NetworkCreateConfig }>
  ) {
    if (networkSaving) return;
    if (editingNetwork) {
      await saveNetworkEdit(editingNetwork, event.detail);
      return;
    }
    // The modal stays open until the server accepts it, so a name conflict or
    // a provisioning failure does not lose what was typed.
    networkSaving = true;
    networkSaveError = null;
    try {
      await createNetworkAt(pendingNetworkPosition ?? { x: 200, y: 200 }, event.detail);
      onNetworkModalCancel();
    } catch (error) {
      showNetworkError(error);
    } finally {
      networkSaving = false;
    }
  }

  function showNetworkError(error: unknown) {
    networkSaveError = fieldError(error);
    // Zen mode started during the request and hides the dialog.
    if (hideNetworkModal) toastStore.push(networkSaveError.message, 'error');
  }

  function handleNetworkConfigure(targetId: string) {
    closeMenu();
    const decoded = decodeId(targetId);
    if (!decoded || decoded.type !== 'network') return;
    const network = $labState.networks[String(decoded.id)];
    if (!network) return;
    editingNetwork = deepClone(network);
    networkSaveError = null;
    networkModalOpen = true;
    if (zenMode) zenDialog = 'network';
  }

  /**
   * Right-click DHCP on/off (#325), through the same PATCH as Configure. The
   * menu stays open showing progress, so the result is tied to the network.
   */
  async function handleDhcpToggle(targetId: string, enable: boolean) {
    const decoded = decodeId(targetId);
    if (!decoded || decoded.type !== 'network' || dhcpPending[decoded.id]) return;
    const id = decoded.id;
    const before = $labState.networks[String(id)];
    if (!before) return;
    dhcpPending = { ...dhcpPending, [id]: true };
    try {
      const response = await apiRequest<NetworkData>(`/labs/${labId}/networks/${id}`, {
        method: 'PATCH',
        body: { config: { dhcp: enable } },
        suppressToast: true
      });
      const updated = (response as unknown as { network: NetworkData }).network;
      if (!adoptRevision(response)) return;
      labState.setNetworks({ ...$labState.networks, [String(updated.id)]: updated });
      publishFlowState();
      // The lease and second-server notes are longer, so they stay up longer.
      const short = enable && networkKind(updated) !== 'linux_bridge';
      toastStore.push(networkSavedMessage(before, updated, { dhcp: enable }), 'success', short ? 4000 : 8000);
      dispatchCanvasChange('network-update', {});
    } catch (error) {
      const reason = error instanceof Error ? error.message : String(error);
      toastStore.push(`Could not ${enable ? 'enable' : 'disable'} DHCP on ${before.name}: ${reason}`, 'error', 8000);
    } finally {
      const { [id]: _done, ...rest } = dhcpPending;
      dhcpPending = rest;
      if (menu?.targetType === 'network' && decodeId(menu.targetId)?.id === id) closeMenu();
    }
  }

  function networkSavedMessage(before: NetworkData, after: NetworkData, sent?: NetworkCreateConfig): string {
    const wasOn = dhcpEnabled(before);
    const isOn = dhcpEnabled(after);
    if (wasOn && !isOn) return `DHCP disabled. ${LEASES_KEPT_NOTE}`;
    const rangeChanged = ['dhcp_server', 'dhcp_start', 'dhcp_end'].some(
      (key) => before.config?.[key] !== after.config?.[key]
    );
    // ``dhcp`` sent without changing it asks for a drifted server to be fixed.
    if (sent?.dhcp === isOn && wasOn === isOn && !rangeChanged) {
      if (!isOn) return 'DHCP server stopped.';
      return Number(after.runtime?.dhcp_pid ?? 0) > 0 ? 'DHCP server started.' : 'Network settings saved.';
    }
    if (!isOn || (wasOn && !rangeChanged)) return 'Network settings saved.';
    // The host reports a pid only for a server it verified as running.
    const started = Number(after.runtime?.dhcp_pid ?? 0) > 0;
    if (!wasOn) {
      const enabled = started ? 'DHCP enabled; server running.' : 'DHCP enabled.';
      return networkKind(after) === 'linux_bridge' ? `${enabled} ${ONE_DHCP_SERVER_NOTE}` : enabled;
    }
    return started ? 'DHCP range updated; server restarted.' : 'DHCP range updated.';
  }

  /** The modal stays open until the server accepts the change (#320). */
  async function saveNetworkEdit(
    network: NetworkData,
    detail: { name: string; config?: NetworkCreateConfig }
  ) {
    const body: Record<string, unknown> = {};
    if (detail.name !== network.name) body.name = detail.name;
    if (detail.config && Object.keys(detail.config).length > 0) body.config = detail.config;
    networkSaving = true;
    networkSaveError = null;
    try {
      const response = await apiRequest<NetworkData>(`/labs/${labId}/networks/${network.id}`, {
        method: 'PATCH',
        body,
        suppressToast: true
      });
      const updated = (response as unknown as { network: NetworkData }).network;
      if (!adoptRevision(response)) return;
      labState.setNetworks({ ...$labState.networks, [String(updated.id)]: updated });
      publishFlowState();
      toastStore.push(networkSavedMessage(network, updated, detail.config), 'success');
      onNetworkModalCancel();
      dispatchCanvasChange('network-update', {
      });
    } catch (error) {
      showNetworkError(error);
    } finally {
      networkSaving = false;
    }
  }

  function onNetworkModalCancel() {
    networkModalOpen = false;
    pendingNetworkPosition = null;
    editingNetwork = null;
    networkSaveError = null;
  }

  setContext('nova-ve:connection-point-context-menu', (
    target: ConnectionPointTarget,
    event: MouseEvent
  ) => {
    if (zenMode) return;
    const point = eventPoint(event);
    closeAddMenu();
    portMenuTarget = target;
    menu = {
      x: point.x,
      y: point.y,
        targetId:
          target.kind === 'node'
          ? `node-port:${target.nodeId}:${target.interfaceIndex}:${target.linkId ?? ''}:${target.endpointKey ?? ''}`
          : `network-port:${target.networkId}:${target.linkId}:${target.endpointKey ?? ''}`,
      targetType: 'port',
    };
  });

  // ── #473 link inspector ───────────────────────────────────────────────────
  // Opens beside the canvas from the edge menu, the selected-link toolbar or
  // the keyboard (Enter on a focused edge). It never changes zoom or
  // selection; closing returns focus to the control that opened it.
  type LinkInspectorSection = 'appearance' | 'behavior' | 'capture';
  let linkInspector: {
    edgeId: string;
    section: LinkInspectorSection;
    returnFocus: HTMLElement | SVGElement | null;
    key: number;
  } | null = null;
  let linkInspectorSeq = 0;
  let linkSettingsButton: HTMLButtonElement | null = null;
  /** Edge to refocus when a keyboard-opened edge menu closes. */
  let menuReturnFocus: HTMLElement | SVGElement | null = null;

  $: inspectorEdge = linkInspector
    ? $edgesStore.find((entry) => entry.id === linkInspector?.edgeId) ?? null
    : null;
  $: closeInspectorWithoutEdge(inspectorEdge);
  /** The link was deleted (here or in another session): nothing to inspect. */
  function closeInspectorWithoutEdge(edge: Edge | null) {
    if (linkInspector && !edge) linkInspector = null;
  }

  function edgeFocusElement(edgeId: string): HTMLElement | SVGElement | null {
    if (typeof document === 'undefined') return null;
    for (const element of document.querySelectorAll<HTMLElement | SVGElement>('[data-link-edge-focus]')) {
      if (element.getAttribute('data-link-edge-focus') === edgeId) return element;
    }
    return null;
  }

  function openLinkInspector(
    edgeId: string,
    section: LinkInspectorSection,
    returnFocus: HTMLElement | SVGElement | null
  ) {
    if (zenMode) return;
    selectedEdgeId = edgeId;
    closeMenu();
    closeAddMenu();
    linkInspectorSeq += 1;
    linkInspector = { edgeId, section, returnFocus, key: linkInspectorSeq };
  }

  async function closeLinkInspector() {
    const closing = linkInspector;
    linkInspector = null;
    if (!closing) return;
    await tick();
    // The inspector returns focus to its invoker. An edge re-rendered while
    // it was open (a saved label) replaced that element: use the edge's
    // current focus target so keyboard users do not land on the page body.
    const active = typeof document === 'undefined' ? null : document.activeElement;
    if ((!active || active === document.body) && !closing.returnFocus?.isConnected) {
      edgeFocusElement(closing.edgeId)?.focus();
    }
  }

  setContext<LinkEdgeKeyboard>(LINK_EDGE_KEYBOARD_CONTEXT, {
    activate: (edgeId, element) => {
      openLinkInspector(edgeId, 'appearance', element as HTMLElement | SVGElement);
    },
    openMenu: (edgeId, element) => {
      if (zenMode) return;
      const rect = element.getBoundingClientRect();
      selectedEdgeId = edgeId;
      closeAddMenu();
      menuReturnFocus = element as HTMLElement | SVGElement;
      menu = {
        x: rect.left + rect.width / 2,
        y: rect.top + rect.height / 2,
        targetId: edgeId,
        targetType: 'edge',
      };
      void tick().then(() => {
        (document.querySelector('[data-testid="edge-menu-link-settings"]') as HTMLElement | null)?.focus();
      });
    },
  });

  function handleMenuKeyDown(event: KeyboardEvent) {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    const returnTo = menuReturnFocus;
    closeMenu();
    if (returnTo?.isConnected) returnTo.focus();
  }

  // #258: findLinkEndpointForConnectionPoint removed with the manual
  // placement persistence it served.

  // #258: persistConnectionPointPosition / withEndpointPosition removed —
  // manual endpoint placements are no longer written or honored.

  function highlightedTargetForNode(candidateNodeId: number): number | null {
    const snap = getDragLinkSnapshot();
    const target = snap.target;
    if (target?.kind === 'interface' && target.nodeId === candidateNodeId) {
      return target.interfaceIndex;
    }
    return null;
  }

  function highlightedNewConnectionForNode(candidateNodeId: number): boolean {
    const snap = getDragLinkSnapshot();
    const target = snap.target;
    return target?.kind === 'node-slot' && target.nodeId === candidateNodeId;
  }

  function connectedInterfaceIndexesForNode(node: NodeData): number[] {
    const indexes = new Set<number>();
    for (const [index, iface] of node.interfaces.entries()) {
      if ((iface.network_id ?? 0) > 0) {
        indexes.add(iface.index ?? index);
      }
    }
    for (const link of $labState.links) {
      for (const endpoint of [link.from, link.to]) {
        if (endpoint?.node_id === node.id && typeof endpoint.interface_index === 'number') {
          indexes.add(endpoint.interface_index);
        }
      }
    }
    return [...indexes];
  }

  function handleWindowMouseMove(event: MouseEvent) {
    if (zenMode) return;
    const snap = getDragLinkSnapshot();
    if (snap.state === 'idle' || snap.state === 'confirming') return;
    dragLinkStore.move({ pointer: { x: event.clientX, y: event.clientY } });
  }

  function handleWindowMouseUp(event: MouseEvent) {
    if (zenMode) return;
    const snap = getDragLinkSnapshot();
    if (snap.state === 'idle' || snap.state === 'confirming') return;
    if (snap.state === 'near_target') {
      // Mouse-up over target is handled by the port's mouseup; if we got here
      // without a target, treat as a far-from-target cancel.
      if (!snap.target) {
        dragLinkStore.cancel();
      }
      return;
    }
    // dragging / port_pressed without entering a target hot zone → cancel.
    dragLinkStore.release({
      pointer: { x: event.clientX, y: event.clientY },
      targetReachable: false,
    });
  }

  function handleWindowKeyDown(event: KeyboardEvent) {
    if (zenMode || event.key !== 'Escape') return;
    const snap = getDragLinkSnapshot();
    if (snap.state !== 'idle') {
      dragLinkStore.cancel();
      dragLinkSourceAnchor = null;
    } else if (focusedId) {
      setExplicitFocus(null);
    }
  }

  /** Whether the other half of an implicit bridge's pair is already in local state. */
  function hasPeerHalf(networkId: number, linkId: string): boolean {
    return $labState.links.some(
      (entry) =>
        entry.id !== linkId &&
        !String(entry.id).startsWith('tmp_') &&
        entry.to?.network_id === networkId
    );
  }

  async function handleLinkConfirm(
    event: CustomEvent<{
      styleOverride: LinkStyle;
      sourceInterfaceIndex?: number;
      targetInterfaceIndex?: number;
    }>
  ) {
    const snap = getDragLinkSnapshot();
    if (!snap.source || !snap.target || !snap.idempotencyKey) {
      dragLinkStore.cancel();
      return;
    }

    const idempotencyKey = snap.idempotencyKey;
    const styleOverride = event.detail.styleOverride;
    const tempId = `tmp_${idempotencyKey}`;

    function endpointForPost(
      endpoint: NonNullable<DragLinkSnapshot['source']>,
      selectedInterfaceIndex: number | undefined
    ) {
      if (endpoint.kind === 'network') {
        return { network_id: endpoint.networkId };
      }
      if (endpoint.kind === 'interface') {
        return { node_id: endpoint.nodeId, interface_index: endpoint.interfaceIndex };
      }
      if (typeof selectedInterfaceIndex !== 'number') {
        return null;
      }
      return { node_id: endpoint.nodeId, interface_index: selectedInterfaceIndex };
    }

    const fromEndpoint = endpointForPost(snap.source, event.detail.sourceInterfaceIndex);
    const toEndpoint = endpointForPost(snap.target, event.detail.targetInterfaceIndex);
    if (!fromEndpoint || !toEndpoint) {
      toastStore.push('Choose an unused interface for the new link.', 'error');
      return;
    }

    // The wire contract requires the node-side endpoint as ``from`` whenever
    // exactly one side is a node; flip the orientation if the user dragged
    // from a network onto an interface.
    let postFrom = fromEndpoint;
    let postTo = toEndpoint;
    if (
      snap.source.kind === 'network' &&
      (snap.target.kind === 'interface' || snap.target.kind === 'node-slot')
    ) {
      postFrom = toEndpoint;
      postTo = { network_id: snap.source.networkId };
    }

    // Optimistic insertion: append to $labState.links with a temporary id so the
    // edge renders immediately. The server response replaces the temp id.
    const optimisticLink: Link = {
      id: tempId,
      from: postFrom,
      to: postTo,
      style_override: styleOverride,
      label: '',
      color: '',
      width: '1',
    };

    labState.setLinks([...$labState.links, optimisticLink]);
    publishFlowState();
    dragLinkStore.cancel();
    dragLinkSourceAnchor = null;

    try {
      const response = await apiRequest<LinkCreateResponse>(`/labs/${labId}/links`, {
        method: 'POST',
        headers: { 'Idempotency-Key': idempotencyKey },
        body: {
          from: postFrom,
          to: postTo,
          style_override: styleOverride,
        },
        suppressToast: true,
      });
      const created = createdFromLinkResponse(response);
      if (!adoptRevision(response)) return;

      // The lab can only be patched in place from a complete result. A
      // node-to-node link is stored as an implicit bridge with two halves, but
      // the response carries just the half that was requested — the other
      // arrives over the WebSocket, usually before this response. Adopting
      // the bridge without both halves would paint it as a broken (orphaned)
      // bridge until the peer lands. So when the result is incomplete, let the
      // lab reload pick it up; the optimistic line stays on screen until the
      // snapshot replaces it, so the link never blinks out.
      const bridge = created.network;
      const incomplete =
        !created.link || (bridge?.implicit === true && !hasPeerHalf(bridge.id, created.link.id));
      if (incomplete || !created.link) {
        dispatchCanvasChange('link-create-reload', {
        });
        return;
      }

      labState.applyCreatedLink(created.link, created.network, tempId);
      publishFlowState();
      dispatchCanvasChange('topology', {
      });
    } catch (error) {
      labState.setLinks($labState.links.filter((entry) => entry.id !== tempId));
      publishFlowState();
      const message =
        error instanceof ApiError
          ? error.message
          : error instanceof Error
            ? error.message
            : 'Failed to create link';
      toastStore.push(message, 'error');
    }
  }

  function handleLinkConfirmCancel() {
    dragLinkStore.cancel();
    dragLinkSourceAnchor = null;
  }

  // ── lifecycle: WS hub flush hook & cleanup ───────────────────────────────
  let wsClient: WsClient | null = null;
  let labWsStores: LabWsStores | null = null;
  /** Unsubscribe handle for the unified linkReconciliation store (US-403/404). */
  let reconUnsub: (() => void) | null = null;
  /** #153: unsubscribe handle for the per-link mutation forwarder. */
  let linkChangeUnsub: (() => void) | null = null;

  onMount(() => {
    if (typeof window !== 'undefined') {
      window.addEventListener('mousemove', handleWindowMouseMove);
      window.addEventListener('mouseup', handleWindowMouseUp);
      window.addEventListener('keydown', handleWindowKeyDown);
      // Closing the tab inside the 500ms debounce window used to silently
      // lose the last drag. keepalive fetch survives page teardown.
      window.addEventListener('beforeunload', handleBeforeUnloadFlush);
    }

    if (typeof window !== 'undefined') {
      const client = createWsClient({ labId });
      wsClient = client;
      labWsStores = createLabWsStores(client);
      for (const event of [
        'hello', 'force_resnapshot', 'lab_topology', 'layout_updated', 'node_created',
        'nodes_created', 'node_updated', 'node_deleted', 'network_created',
        'network_updated', 'network_deleted', 'network_promoted', 'interface_updated',
        'link_created', 'link_updated', 'link_deleted', 'link_patched', 'topology_updated'
      ]) {
        client.on(event, () => dispatch('snapshot-needed'));
      }
      client.on('node_catalog_updated', () => catalogLoader?.refresh());
      client.on('__open', () => catalogLoader?.refresh());
      client.on('lab_topology', (_msg: WsMessage) => {
        // lab_topology resets the reconciliation store (done inside labWs);
        // republish edges so overlays clear from the canvas immediately.
        publishFlowState();
      });
      // Subscribe to the unified reconciliation store so the canvas repaints
      // whenever a link_divergent or link_divergence_cleared WS event lands.
      // Skip the synchronous first emission (store fires on subscribe before
      // any WS events have arrived; publishFlowState already ran via $:).
      let primed = false;
      reconUnsub = labWsStores.linkReconciliation.subscribe(() => {
        if (!primed) {
          primed = true;
          return;
        }
        publishFlowState();
      });
      // #153: forward per-link mutation events up to the page so it can
      // splice links[] reactively. The page is the source of truth for
      // links[]; the canvas just relays.
      linkChangeUnsub = labWsStores.onLinkChange((event) => {
        dispatch('link-change', event);
      });
      // #436: cluster runtime feed — placement transitions re-adopt the
      // server snapshot (node read models), and progress events update the
      // Start All per-device report.
      nodeRuntimeUnsub = labWsStores.onNodeRuntime(handleNodeRuntimeEvent);
      void primeHostNames().then(() => {
        if (canvasDestroyed) return;
        hostNames = snapshotHostNames();
      });
      if (import.meta.env.DEV) {
        (window as unknown as { __novaWsClient?: WsClient }).__novaWsClient = client;
      }
      client.connect();
    }

    return () => {
      if (typeof window !== 'undefined') {
        window.removeEventListener('mousemove', handleWindowMouseMove);
        window.removeEventListener('mouseup', handleWindowMouseUp);
        window.removeEventListener('keydown', handleWindowKeyDown);
        window.removeEventListener('beforeunload', handleBeforeUnloadFlush);
      }
      void layoutDebouncer.flush();
      if (reconUnsub) {
        reconUnsub();
        reconUnsub = null;
      }
      if (linkChangeUnsub) {
        linkChangeUnsub();
        linkChangeUnsub = null;
      }
      if (nodeRuntimeUnsub) {
        nodeRuntimeUnsub();
        nodeRuntimeUnsub = null;
      }
      if (wsClient) {
        wsClient.close();
        if (typeof window !== 'undefined' && import.meta.env.DEV) {
          delete (window as unknown as { __novaWsClient?: WsClient }).__novaWsClient;
        }
        wsClient = null;
        labWsStores = null;
      }
    };
  });

  onDestroy(() => {
    canvasDestroyed = true;
    cancelIolExports();
    finishNodeDrag();
    clearTopologyChangeBanner();
    if (runtimeResnapshotTimer !== null) {
      clearTimeout(runtimeResnapshotTimer);
      runtimeResnapshotTimer = null;
    }
  });

  export async function flushPendingLayout(): Promise<void> {
    await layoutDebouncer.flush();
  }

  /**
   * Positions still queued/in-flight to PUT /layout. The page passes these
   * to labState.applySnapshot so a server snapshot racing a (possibly
   * failed-and-requeued) layout save cannot adopt pre-drag coordinates.
   */
  export function pendingLayoutIds(): { nodeIds: Set<number>; networkIds: Set<number> } {
    return layoutDebouncer.pendingPositionIds();
  }

  function handleBeforeUnloadFlush() {
    layoutDebouncer.flushKeepalive();
  }

  async function handleNodeModalSubmit(
    event: CustomEvent<
      | {
          mode: 'create';
          payload: {
            type: NodeData['type'];
            template: string;
            image: string;
            name_prefix: string;
            count: number;
            placement: 'grid' | 'row';
            icon: string;
            cpu: number;
            ram: number;
            ethernet: number;
            console: NodeData['console'];
            second_console: NonNullable<NodeData['secondConsole']> | null;
            delay: number;
            extras: Record<string, unknown>;
            /** #436 — null = Automatic; undefined = omit (legacy local). */
            placement_host_id?: string | null;
          };
        }
      | {
          mode: 'create-paired';
          payload: {
            template_key: string;
            name_overrides: Record<string, string>;
          };
        }
      | {
          mode: 'edit';
          nodeId: number;
          payload: {
            name: string;
            icon: string;
            interface_naming_scheme: string | null;
            image?: string;
            cpu?: number;
            ram?: number;
            ethernet?: number;
            console?: NodeData['console'];
            second_console?: NonNullable<NodeData['secondConsole']> | null;
            delay?: number;
            extras?: Record<string, unknown>;
            /** #436 — null = Automatic; undefined = omit (legacy local). */
            placement_host_id?: string | null;
          };
        }
    >
  ) {
    nodeModalSubmitting = true;
    try {
      if (event.detail.mode === 'create') {
        const response = await apiRequest<NodeBatchCreateResult>(`/labs/${labId}/nodes/batch`, {
          method: 'POST',
          body: {
            ...event.detail.payload,
            left: Math.round(nodeCreateAnchor.x),
            top: Math.round(nodeCreateAnchor.y),
          }
        });
        if (!adoptRevision(response)) {
          nodeModalOpen = false;
          nodeModalNode = null;
          return;
        }
        const nextNodes = { ...$labState.nodes };
        for (const node of response.data.nodes) {
          nextNodes[String(node.id)] = node;
        }
        labState.setNodes(nextNodes);
        publishFlowState();
        dispatchCanvasChange('node-create', {
        });
      } else if (event.detail.mode === 'create-paired') {
        await apiRequest<{ nodes: NodeData[]; links: unknown[] }>(
          `/labs/${labId}/nodes/from-paired-template`,
          {
            method: 'POST',
            body: {
              template_key: event.detail.payload.template_key,
              name_overrides: event.detail.payload.name_overrides,
              base_left: Math.round(nodeCreateAnchor.x),
              base_top: Math.round(nodeCreateAnchor.y),
            }
          }
        );
        // Paired creation adds 2+ nodes plus an implicit bridge network and
        // the auto-link halves; route through the parent's full lab refresh
        // path so $labState.networks/$labState.topology stay consistent.
        dispatchCanvasChange('paired-create', {});
      } else {
        const response = await apiRequest<NodeData>(`/labs/${labId}/nodes/${event.detail.nodeId}`, {
          method: 'PUT',
          body: event.detail.payload,
        });
        if (!adoptRevision(response)) {
          nodeModalOpen = false;
          nodeModalNode = null;
          return;
        }
        labState.setNodes({
          ...$labState.nodes,
          [String(response.data.id)]: response.data,
        });
        publishFlowState();
        dispatchCanvasChange('node-edit', {
          nodeId: response.data.id,
          node: deepClone(response.data),
        });
      }

      nodeModalOpen = false;
      nodeModalNode = null;
    } finally {
      nodeModalSubmitting = false;
    }
  }
</script>

<div class="relative h-full w-full flex-1" class:zen-mode={zenMode} class:canvas-morphing={$isMorphing}>
  <SvelteFlow
    nodes={nodesStore}
    edges={edgesStore}
    {nodeTypes}
    {edgeTypes}
    {initialViewport}
    fitView={!initialViewport}
    nodesConnectable={!canvasLocked && !zenMode}
    nodesDraggable={!canvasLocked}
    elementsSelectable={!canvasLocked}
    colorMode="dark"
    minZoom={0.1}
    maxZoom={2}
    panOnDrag={!canvasLocked}
    panOnScroll={!canvasLocked}
    panActivationKey={canvasLocked ? null : undefined}
    zoomOnScroll={!canvasLocked}
    zoomOnPinch={!canvasLocked}
    zoomOnDoubleClick={!canvasLocked}
    zoomActivationKey={canvasLocked ? null : undefined}
    selectionOnDrag={!canvasLocked}
    deleteKey={canvasLocked || zenMode ? null : 'Backspace'}
    onbeforedelete={handleBeforeDelete}
    autoPanOnConnect={!canvasLocked}
    autoPanOnNodeDrag={!canvasLocked}
    {defaultEdgeOptions}
    {proOptions}
    on:nodedragstart={beginNodeDrag}
    on:nodedragstop={handleNodeDragStop}
    onMoveEnd={(_event, viewport) => handleViewportEnd(viewport)}
    on:moveend={(event: CustomEvent<LabViewport>) => handleViewportEnd(event.detail)}
    on:edgeclick={(event: CustomEvent<{ edge: Edge }>) => {
      selectedEdgeId = event.detail.edge.id;
      closeMenu();
      closeAddMenu();
    }}
    on:edgecontextmenu={(event: CustomEvent<{ edge: Edge; event: MouseEvent | TouchEvent }>) => {
      event.detail.event.preventDefault();
      // Keep the pane's own context menu (#733) out of edge right-clicks.
      event.detail.event.stopPropagation();
      if (zenMode) return;
      const point = eventPoint(event.detail.event);
      selectedEdgeId = event.detail.edge.id;
      closeAddMenu();
      // Opened by pointer: an earlier keyboard-opened menu's focus target is stale.
      menuReturnFocus = null;
      menu = {
        x: point.x,
        y: point.y,
        targetId: event.detail.edge.id,
        targetType: 'edge'
      };
    }}
    on:nodecontextmenu={(event: CustomEvent<{ node: Node; event: MouseEvent | TouchEvent }>) => {
      event.detail.event.preventDefault();
      // Keep the pane's own context menu (#733) out of node right-clicks.
      event.detail.event.stopPropagation();
      const point = eventPoint(event.detail.event);
      closeAddMenu();
      menu = {
        x: point.x,
        y: point.y,
        targetId: event.detail.node.id,
        targetType: event.detail.node.id.startsWith('network') ? 'network' : 'node'
      };
    }}
    on:nodemouseenter={(event: CustomEvent<{ node: Node }>) => {
      // #275: no hover focus while a wire drag is choosing a target —
      // the drag's own highlight owns the visual then.
      if (!dragLinkSourceAnchor) {
        setHoverFocus(event.detail.node.id);
      }
    }}
    on:nodemouseleave={() => {
      scheduleHoverClear();
    }}
    on:paneclick={() => {
      selectedEdgeId = null;
      closeMenu();
      closeAddMenu();
    }}
    on:panecontextmenu={(event: CustomEvent<{ event: MouseEvent | TouchEvent }>) => {
      const domEvent = event.detail.event;
      const point = eventPoint(domEvent);
      // Right-clicks on nodes/edges keep their own context menus (#733).
      // Native hit-testing can report the pane itself over a node card, so
      // also check the point against node wrapper geometry.
      const target = domEvent.target;
      if (target instanceof Element && target.closest('.svelte-flow__node, .svelte-flow__edge')) {
        return;
      }
      for (const el of document.querySelectorAll('.svelte-flow__node')) {
        const rect = el.getBoundingClientRect();
        if (point.x >= rect.left && point.x <= rect.right && point.y >= rect.top && point.y <= rect.bottom) {
          return;
        }
      }
      domEvent.preventDefault();
      closeAddMenu();
      menuReturnFocus = null;
      paneMenuPosition = screenToFlowPosition(point, { snapToGrid: true });
      menu = {
        x: point.x,
        y: point.y,
        targetId: '',
        targetType: 'pane'
      };
    }}
  >
    <Background patternColor="var(--canvas-grid)" gap={20} />
    <AnnotationLayer notes={$labState.meta?.annotations ?? []} />
    <!-- #273: the minimap starts collapsed to a small floating box (same
         style as the top-right legend). Expanding swaps the minimap INTO
         that corner spot — the box is replaced by the minimap itself,
         which carries its own minimize control. The choice persists per
         user. Both states sit close to the corner to cover less canvas. -->
    {#if $canvasPrefs.minimapExpanded}
      <div class="canvas-minimap-anchor" data-testid="minimap-frame">
        <MiniMap
          nodeColor={nodeColor}
          maskColor="var(--overlay)"
          class="canvas-minimap"
        />
        <button
          type="button"
          class="canvas-minimap-minimize"
          data-testid="minimap-minimize"
          aria-label="Hide minimap"
          title="Hide minimap"
          on:click={() => canvasPrefs.setMinimapExpanded(false)}
        >
          <Minus class="h-3 w-3" />
        </button>
      </div>
    {:else}
      <Panel position="bottom-right" class="minimap-chip-panel">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-xl border border-gray-700 bg-gray-900/95 px-2.5 py-2 text-xs font-normal text-gray-300 shadow-lg shadow-black/20 backdrop-blur transition-colors hover:border-blue-500 hover:text-white"
          data-testid="minimap-toggle"
          aria-label="Show minimap"
          title="Show minimap"
          on:click={() => canvasPrefs.setMinimapExpanded(true)}
        >
          <MapIcon class="h-3.5 w-3.5 text-gray-400" />
          <span>Minimap</span>
          <span class="text-[9px] text-gray-500">▴</span>
        </button>
      </Panel>
    {/if}

    <Panel position="top-left">
      <div class="flex items-center gap-2 rounded-full border border-gray-800 bg-gray-900/95 px-3 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-500 shadow-lg shadow-black/20">
        Topology editor
        {#if focusedId}
          <button type="button" data-testid="exit-focus" class="rounded border border-blue-500/50 px-2 py-0.5 text-blue-200 hover:text-white" on:click={() => setExplicitFocus(null)}>
            Exit focus
          </button>
        {/if}
      </div>
    </Panel>

    <Panel position="top-right">
      <div class="flex flex-col items-end gap-2">
        <div class="space-y-1 rounded-xl border border-gray-700 bg-gray-900/95 px-2.5 py-2 text-xs shadow-lg shadow-black/20 backdrop-blur">
          <div class="flex items-center gap-1.5">
            <span class="h-2.5 w-2.5 rounded-full bg-emerald-500"></span>
            <span class="text-gray-200">Running</span>
          </div>
          <div class="flex items-center gap-1.5">
            <span class="h-2.5 w-2.5 rounded-full bg-gray-500"></span>
            <span class="text-gray-200">Stopped</span>
          </div>
          <div class="flex items-center gap-1.5">
            <span class="h-2.5 w-2.5 rounded-full bg-blue-500"></span>
            <span class="text-gray-200">Network</span>
          </div>
          {#if labHasClusterNodes}
            <!-- #436 — opt-in host badges: only cluster-aware labs offer the
                 toggle, so single-host canvases stay free of cluster chrome. -->
            <button
              type="button"
              class={`mt-1 inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[10px] font-normal transition ${
                $canvasPrefs.showHostBadges
                  ? 'border-sky-400/60 bg-sky-500/15 text-sky-300'
                  : 'border-gray-700 bg-gray-950/80 text-gray-300 hover:border-blue-500/40 hover:text-white'
              }`}
              aria-pressed={$canvasPrefs.showHostBadges}
              aria-label="Show host badges"
              title="Show which compute host runs each device"
              data-testid="host-badges-toggle"
              on:click={() => canvasPrefs.toggleHostBadges()}
            >
              <Server class="h-3 w-3" aria-hidden="true" />
              <span>Host badges</span>
            </button>
          {/if}
        </div>
        {#if consoleSelectorWindows.length}
          <div class="rounded-xl border border-gray-700 bg-gray-900/95 px-2.5 py-2 text-xs shadow-lg shadow-black/20 backdrop-blur">
            <div class="text-[9px] uppercase tracking-[0.18em] text-gray-500">Console selector</div>
            <div class="mt-1.5 flex max-w-[14rem] flex-col items-stretch gap-1">
              {#each consoleSelectorWindows as window (window.id)}
                <button
                  type="button"
                  class={`inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-left text-[10px] transition ${window.isFront && !window.isMinimized ? 'border-emerald-400/60 bg-emerald-500/15 text-emerald-100' : 'border-gray-700 bg-gray-950/80 text-gray-300 hover:border-blue-500 hover:text-white'}`}
                  aria-label={`Bring ${window.nodeName} console to front`}
                  title={window.isMinimized ? `Restore ${window.nodeName}` : `Bring ${window.nodeName} to front`}
                  on:click={() => dispatch('console-select', { tabId: window.id })}
                >
                  <span class={`inline-block h-1.5 w-1.5 rounded-full ${window.isMinimized ? 'bg-amber-300' : 'bg-emerald-400'}`}></span>
                  <span class="truncate">{window.nodeName}</span>
                </button>
              {/each}
            </div>
          </div>
        {/if}
        {#each consoleMinimizedWindows as window (window.id)}
          <div class="flex items-center gap-2.5 rounded-2xl border border-gray-700 bg-gray-900/95 px-3 py-1 shadow-lg shadow-black/20 backdrop-blur">
            <div class="flex items-center gap-2">
              <button
                type="button"
                class="h-3 w-3 rounded-full bg-red-400 transition hover:bg-red-300"
                aria-label={`Close ${window.nodeName} console`}
                on:click={() => dispatch('console-close', { tabId: window.id })}
              ></button>
              <button
                type="button"
                class="h-3 w-3 rounded-full bg-amber-300 transition hover:bg-amber-200"
                aria-label={`Restore ${window.nodeName} console`}
                on:click={() => dispatch('console-restore', { tabId: window.id })}
              ></button>
              <button
                type="button"
                class="h-3 w-3 rounded-full bg-emerald-400 transition hover:bg-emerald-300"
                aria-label={`Maximize ${window.nodeName} console`}
                on:click={() => dispatch('console-maximize', { tabId: window.id })}
              ></button>
            </div>
            <div class="flex items-baseline gap-2">
              <span class="text-[9px] uppercase tracking-[0.05em] text-gray-500">Console</span>
              <span class="whitespace-nowrap text-sm font-semibold leading-none text-gray-100">{window.nodeName}</span>
            </div>
          </div>
        {/each}
      </div>
    </Panel>

    <Panel position="center-left" class="lab-controls-panel">
      <div class="relative flex items-center">
        <div
          role="group"
          aria-label="Lab controls"
          aria-busy={labNodeAction !== null}
          class="flex flex-col gap-1 rounded-2xl border border-gray-700 bg-gray-900/95 p-1 shadow-2xl shadow-black/30 backdrop-blur"
        >
          <button
            type="button"
            class={labControlButtonClass}
            disabled={labNodeAction !== null || !canStartLabNodes}
            aria-label="Start all nodes"
            title="Start all nodes"
            on:click={() => runLabNodeAction('start')}
          >
            {#if labNodeAction?.action === 'start'}
              <LoaderCircle class="h-5 w-5 animate-spin" aria-hidden="true" />
            {:else}
              <Play class="h-5 w-5" aria-hidden="true" />
            {/if}
          </button>
          <button
            type="button"
            class={labControlButtonClass}
            disabled={labNodeAction !== null || !canStopLabNodes}
            aria-label="Stop all nodes"
            title="Stop all nodes"
            on:click={() => runLabNodeAction('stop')}
          >
            {#if labNodeAction?.action === 'stop'}
              <LoaderCircle class="h-5 w-5 animate-spin" aria-hidden="true" />
            {:else}
              <Square class="h-5 w-5" aria-hidden="true" />
            {/if}
          </button>
          <button
            type="button"
            class={labControlButtonClass}
            disabled
            aria-label="Restart all nodes"
            title="Restart all nodes (unavailable)"
          >
            <RotateCcw class="h-5 w-5" aria-hidden="true" />
          </button>
          <button
            type="button"
            class={labControlButtonClass}
            disabled
            aria-label="Open all consoles"
            title="Open all consoles (unavailable)"
          >
            <Monitor class="h-5 w-5" aria-hidden="true" />
          </button>
        </div>
        <div
          role="status"
          class="pointer-events-none absolute left-full ml-2 whitespace-nowrap"
        >
          {#if labNodeAction}
            <span
              class="rounded-xl border border-gray-700 bg-gray-900/95 px-2.5 py-2 text-xs text-gray-200 shadow-lg"
              data-testid="lab-node-action-progress"
            >
              {labNodeAction.action === 'start' ? 'Starting' : 'Stopping'} nodes
              ({labNodeAction.completed}/{labNodeAction.total})
              {#each labActionHostGroups(labNodeAction) as group}
                <span class="text-gray-400">· {group.host}: {group.done}/{group.total}</span>
              {/each}
            </span>
          {/if}
        </div>
        {#if labNodeFailures}
          <!-- #436 — partial Start All failure: list the failed devices with
               their host and reason; retry each individually. Working devices
               and their consoles are untouched by this panel. -->
          <div
            role="alert"
            aria-label="Failed lab action devices"
            class="absolute left-full top-0 ml-2 w-64 rounded-xl border border-red-500/40 bg-gray-900/95 p-2.5 text-xs text-gray-200 shadow-lg shadow-black/30 backdrop-blur"
            data-testid="lab-node-action-failures"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="font-medium text-red-200">
                Failed to {labNodeFailures.action} {labNodeFailures.entries.length}
                {labNodeFailures.entries.length === 1 ? 'device' : 'devices'}
              </span>
              <button
                type="button"
                class="inline-flex h-5 w-5 items-center justify-center rounded-md border border-gray-700 text-xs text-gray-400 transition hover:border-red-400/50 hover:text-white"
                aria-label="Dismiss failed devices"
                title="Dismiss"
                on:click={() => (labNodeFailures = null)}
              >
                ×
              </button>
            </div>
            <ul class="mt-1.5 space-y-1.5">
              {#each labNodeFailures.entries as entry (entry.nodeId)}
                <li class="flex items-start justify-between gap-2" data-testid="lab-node-action-failure" data-node-id={entry.nodeId}>
                  <div class="min-w-0">
                    <span class="text-gray-100">{entry.name}</span>
                    {#if entry.host}
                      <span class="text-gray-400"> · {entry.host}</span>
                    {/if}
                    {#if entry.message}
                      <div class="truncate text-[10px] text-gray-400" title={entry.message}>{entry.message}</div>
                    {/if}
                  </div>
                  <button
                    type="button"
                    class="shrink-0 rounded-md border border-gray-700 px-2 py-0.5 text-[10px] text-gray-200 transition hover:border-blue-500/40 hover:text-white"
                    aria-label={`Retry ${labNodeFailures.action} for ${entry.name}`}
                    title={`Retry ${labNodeFailures.action} for ${entry.name}`}
                    on:click={() => retryFailedLabNode(entry.nodeId)}
                  >
                    Retry
                  </button>
                </li>
              {/each}
            </ul>
          </div>
        {/if}
      </div>
    </Panel>

    <Panel position="bottom-left">
      <div class="flex items-end gap-3">
        <div class="flex flex-col items-center gap-2">
          <!-- #515 — vertical theme switcher right above zoom controls in matching pill format. -->
          <div
            class="flex flex-col rounded-2xl border border-gray-700 bg-gray-900/95 p-1 shadow-2xl shadow-black/30 backdrop-blur"
            data-testid="canvas-theme-toggle"
          >
            <ThemeToggle orientation="vertical" variant="canvas" />
          </div>
          <div class="flex flex-col gap-1 rounded-2xl border border-gray-700 bg-gray-900/95 p-1 shadow-2xl shadow-black/30 backdrop-blur">
            <button
              type="button"
              class="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-gray-800 bg-gray-950/80 text-gray-200 transition hover:border-blue-500/40 hover:text-white disabled:cursor-not-allowed disabled:opacity-40"
              on:click={handleZoomIn}
              title="zoom in"
              aria-label="zoom in"
              disabled={canvasLocked}
            >
              <ZoomIn class="h-5 w-5" />
            </button>
            <button
              type="button"
              class="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-gray-800 bg-gray-950/80 text-gray-200 transition hover:border-blue-500/40 hover:text-white disabled:cursor-not-allowed disabled:opacity-40"
              on:click={handleZoomOut}
              title="zoom out"
              aria-label="zoom out"
              disabled={canvasLocked}
            >
              <ZoomOut class="h-5 w-5" />
            </button>
            <button
              type="button"
              class="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-gray-800 bg-gray-950/80 text-gray-200 transition hover:border-blue-500/40 hover:text-white disabled:cursor-not-allowed disabled:opacity-40"
              on:click={handleFitView}
              title="center content"
              aria-label="center content"
              disabled={canvasLocked}
            >
              <LocateFixed class="h-5 w-5" />
            </button>
            <button
              type="button"
              class="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-gray-800 bg-gray-950/80 text-gray-200 transition hover:border-blue-500/40 hover:text-white"
              on:click={toggleCanvasLock}
              title={canvasLocked ? 'unlock canvas' : 'lock canvas'}
              aria-label={canvasLocked ? 'unlock canvas' : 'lock canvas'}
            >
              {#if canvasLocked}
                <Lock class="h-5 w-5" />
              {:else}
                <LockOpen class="h-5 w-5" />
              {/if}
            </button>
          </div>
        </div>

        {#if addMenuStep !== 'closed'}
          <div class="w-72 overflow-hidden rounded-2xl border border-gray-700 bg-gray-900/95 shadow-2xl shadow-black/30 backdrop-blur">
            <div class="flex items-center justify-between border-b border-gray-800 px-3 py-2">
              <div class="flex items-center gap-2">
                {#if addMenuStep === 'item'}
                  <button
                    type="button"
                    class="inline-flex h-7 w-7 items-center justify-center rounded-md border border-gray-800 bg-gray-950/80 text-gray-300 transition hover:border-blue-500/40 hover:text-white"
                    aria-label="Back to add categories"
                    on:click={() => {
                      addMenuStep = 'kind';
                      addMenuKind = null;
                    }}
                  >
                    <ChevronLeft class="h-4 w-4" />
                  </button>
                {/if}
                <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">
                  {#if addMenuStep === 'kind'}
                    Add element
                  {:else}
                    Choose network
                  {/if}
                </div>
              </div>
              <button
                type="button"
                class="inline-flex h-7 w-7 items-center justify-center rounded-md border border-gray-800 bg-gray-950/80 text-gray-300 transition hover:border-blue-500/40 hover:text-white"
                aria-label="Close add menu"
                on:click={closeAddMenu}
              >
                ×
              </button>
            </div>

            <div class="max-h-80 space-y-2 overflow-y-auto p-2">
              {#if addMenuStep === 'kind'}
                <button
                  type="button"
                  class="block w-full rounded-xl border border-gray-800 bg-gray-950/80 px-3 py-2.5 text-left transition hover:border-blue-500/40 hover:bg-gray-900"
                  on:click={() => openAddKind('node')}
                >
                  <div class="text-[11px] font-medium text-gray-100">Node</div>
                  <div class="mt-1 text-[10px] uppercase tracking-[0.05em] text-gray-500">
                    Choose a template and image
                  </div>
                </button>
                <button
                  type="button"
                  class="block w-full rounded-xl border border-gray-800 bg-gray-950/80 px-3 py-2.5 text-left transition hover:border-blue-500/40 hover:bg-gray-900"
                  on:click={() => openAddKind('network')}
                >
                  <div class="text-[11px] font-medium text-gray-100">Network</div>
                  <div class="mt-1 text-[10px] uppercase tracking-[0.05em] text-gray-500">
                    Choose a network container type
                  </div>
                </button>
              {:else}
                {#if networkPaletteItems.length === 0}
                  <div class="rounded-xl border border-gray-800 bg-gray-950/80 px-3 py-2 text-[11px] text-gray-500">
                    No network types are available.
                  </div>
                {:else}
                  {#each networkPaletteItems as item}
                    <button
                      type="button"
                      class="block w-full rounded-xl border border-gray-800 bg-gray-950/80 px-3 py-2.5 text-left transition hover:border-blue-500/40 hover:bg-gray-900"
                      on:click={() => addPaletteItem(item)}
                    >
                      <div class="text-[11px] font-medium text-gray-100">{item.title}</div>
                      <div class="mt-1 text-[10px] uppercase tracking-[0.05em] text-gray-500">{item.subtitle}</div>
                    </button>
                  {/each}
                {/if}
              {/if}
            </div>
          </div>
        {:else}
          <button
            type="button"
            class="inline-flex h-12 w-12 items-center justify-center rounded-full border border-blue-500/40 bg-blue-500/15 text-blue-100 shadow-2xl shadow-black/30 transition hover:bg-blue-500/25"
            aria-label="Open add element menu"
            aria-expanded="false"
            on:click={toggleAddMenu}
          >
            <Plus class="h-5 w-5" />
          </button>
        {/if}
      </div>
    </Panel>
  </SvelteFlow>

  {#if !zenMode && selectedEdgeId}
    <div class="absolute bottom-4 left-4 z-20 rounded-xl border border-gray-700 bg-gray-900/95 p-3 text-xs text-gray-200 shadow-lg shadow-black/20 backdrop-blur">
      <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Selected Link</div>
      <button
        type="button"
        bind:this={linkSettingsButton}
        class="mt-3 mr-2 inline-flex items-center gap-1.5 rounded-md border border-gray-600 px-3 py-2 uppercase tracking-[0.05em] text-gray-100 hover:bg-gray-800 focus:outline-none focus-visible:ring-2 focus-visible:ring-[color:var(--accent-ring)]"
        data-testid="selected-link-settings"
        aria-pressed={linkInspector?.edgeId === selectedEdgeId}
        on:click={() => {
          if (selectedEdgeId) openLinkInspector(selectedEdgeId, 'appearance', linkSettingsButton);
        }}
      >
        <SlidersHorizontal class="h-3.5 w-3.5" aria-hidden="true" />
        Link settings
      </button>
      <button
        type="button"
        class="mt-3 rounded-md border border-red-400/40 px-3 py-2 uppercase tracking-[0.05em] text-red-100 hover:bg-red-500/10"
        on:click={() => {
          if (selectedEdgeId) {
            deleteLink(selectedEdgeId);
          }
          selectedEdgeId = null;
        }}
      >
        Delete Link
      </button>
    </div>
  {/if}

  {#if menu && (!zenMode || menu.targetType === 'node' || menu.targetType === 'network' || menu.targetType === 'pane')}
    <div
      role="menu"
      tabindex="-1"
      class="fixed z-30 min-w-44 rounded-lg border border-gray-700 bg-gray-900/95 p-1 shadow-xl shadow-black/30 backdrop-blur"
      use:anchoredMenu={{ x: menu.x, y: menu.y }}
      on:keydown|stopPropagation={handleMenuKeyDown}
      on:mousedown|stopPropagation
      on:mouseup|stopPropagation
      on:click|stopPropagation
    >
      <div class="px-1.5 py-0.5 text-[9px] uppercase tracking-[0.22em] text-gray-500">
        {menu.targetType === 'node' ? 'Node actions' : menu.targetType === 'network' ? 'Network actions' : menu.targetType === 'port' ? 'Connection point' : menu.targetType === 'pane' ? 'Add to canvas' : 'Link actions'}
      </div>
      {#if menu?.targetType === 'pane'}
        <button
          type="button"
          class="menu-item"
          data-testid="pane-menu-add-node"
          on:click|preventDefault|stopPropagation={() => {
            if (paneMenuPosition) openCreateNodeModalAt(paneMenuPosition);
          }}
        >
          <span>Add node here</span>
          <Plus class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
        </button>
        <div class="px-1.5 pt-1.5 text-[10px] uppercase tracking-[0.22em] text-gray-500">
          Add network here
        </div>
        {#each networkPaletteItems as item}
          <button
            type="button"
            class="menu-item"
            data-testid={`pane-menu-add-network-${item.networkType}`}
            on:click|preventDefault|stopPropagation={() => {
              if (paneMenuPosition) addPaletteItemAt(item, paneMenuPosition);
            }}
          >
            <span>{item.title}</span>
          </button>
        {/each}
      {/if}
      {#if menu?.targetType === 'node'}
        <button type="button" class="menu-item" data-testid="node-menu-focus" on:click|preventDefault|stopPropagation={() => setExplicitFocus(menu?.targetId ?? null)}>
          <span>Focus</span><LocateFixed class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
        </button>
        <button type="button" class="menu-item" data-testid="node-menu-info" on:click|preventDefault|stopPropagation={() => handleNodeInfo(menu?.targetId ?? '')}>
          <span>Node Info</span><Info class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
        </button>
        <button type="button" class="menu-item" on:click|preventDefault|stopPropagation={() => handleNodeAction('start', menu?.targetId ?? '')}>
          <span>Start</span><Play class="h-3.5 w-3.5 text-gray-400" />
        </button>
        <button type="button" class="menu-item" on:click|preventDefault|stopPropagation={() => handleNodeAction('stop', menu?.targetId ?? '')}>
          <span>Stop</span><Square class="h-3.5 w-3.5 text-gray-400" />
        </button>
        {#if menuNode && isEligibleForIolSnapshot(menuNode)}
          <button
            type="button"
            class="menu-item disabled:cursor-not-allowed disabled:opacity-50"
            data-testid="node-menu-iol-snapshot"
            disabled={iolSnapshotPending[menuNode.id] === true}
            aria-busy={iolSnapshotPending[menuNode.id] === true}
            on:click|preventDefault|stopPropagation={() => handleNodeAction('iol-snapshot', menu?.targetId ?? '')}
          >
            <span>{iolSnapshotPending[menuNode.id] === true ? 'Saving snapshot…' : 'Save snapshot'}</span>
            {#if iolSnapshotPending[menuNode.id] === true}
              <LoaderCircle class="h-3.5 w-3.5 animate-spin text-gray-400" aria-hidden="true" />
            {:else}
              <Save class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
            {/if}
          </button>
        {/if}
        {#if menuNode && supportsIolSnapshots(menuNode)}
          <button
            type="button"
            class="menu-item disabled:cursor-not-allowed disabled:opacity-50"
            data-testid="node-menu-iol-export"
            disabled={Boolean(iolExportPending[menuNode.id])}
            aria-busy={Boolean(iolExportPending[menuNode.id])}
            on:click|preventDefault|stopPropagation={() => handleNodeAction('iol-export', menu?.targetId ?? '')}
          >
            <span>{iolExportPending[menuNode.id] ? 'Exporting snapshot…' : 'Export snapshot'}</span>
            {#if iolExportPending[menuNode.id]}
              <LoaderCircle class="h-3.5 w-3.5 animate-spin text-gray-400" aria-hidden="true" />
            {:else}
              <Download class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
            {/if}
          </button>
        {/if}
        {#if menuNode && supportsIolSnapshots(menuNode)}
          <button
            type="button"
            class="menu-item"
            data-testid="node-menu-nvram-recovery"
            on:click|preventDefault|stopPropagation={() => handleNodeAction('nvram-recovery', menu?.targetId ?? '')}
          >
            <span>NVRAM recovery…</span><Archive class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
          </button>
        {/if}
        <button type="button" class="menu-item" on:click|preventDefault|stopPropagation={() => handleNodeAction('wipe', menu?.targetId ?? '')}>
          <span>Wipe</span><Eraser class="h-3.5 w-3.5 text-gray-400" />
        </button>
        {#if menuNode && menuNode.status === 0 && !menuNode.transientStatus}
          <button
            type="button"
            class="menu-item disabled:cursor-not-allowed disabled:opacity-50"
            data-testid="node-menu-purge-backups"
            disabled={nodePurgeBusy}
            on:click|preventDefault|stopPropagation={() => handleNodeAction('purge-backups', menu?.targetId ?? '')}
          >
            <span>Purge backups…</span><Trash2 class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
          </button>
        {/if}
        {#if menuNode && supportsConfigBackups(menuNode)}
          <button
            type="button"
            class="menu-item"
            data-testid="node-menu-config-backups"
            on:click|preventDefault|stopPropagation={() => {
              configBackupsNode = menuNode;
              closeMenu();
            }}
          >
            <span>Config backups…</span><Archive class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
          </button>
        {/if}
        <!-- #268: one clickable row per console session — the primary, plus
             a "2nd" row when the node declares a secondary console. The
             console type rides as small right-aligned text next to the
             icon (fits the menu width; the old pill buttons were too wide
             and left the row itself unclickable). -->
        <button
          type="button"
          class="menu-item"
          data-testid="node-menu-console-primary"
          on:click|preventDefault|stopPropagation={() => handleNodeAction('console', menu?.targetId ?? '', 'primary')}
        >
          <span>Console</span>
          <span class="flex items-center gap-1.5">
            {#if menuNode}
              <span class="text-[9px] uppercase tracking-wide text-gray-500">{consolePillLabel(menuNode.console)}</span>
            {/if}
            <Monitor class="h-3.5 w-3.5 text-gray-400" />
          </span>
        </button>
        {#if menuNode?.secondConsole}
          <button
            type="button"
            class="menu-item"
            data-testid="node-menu-console-secondary"
            on:click|preventDefault|stopPropagation={() => handleNodeAction('console', menu?.targetId ?? '', 'second')}
          >
            <span>2nd Console</span>
            <span class="flex items-center gap-1.5">
              <span class="text-[9px] uppercase tracking-wide text-gray-500">{consolePillLabel(menuNode.secondConsole)}</span>
              <Monitor class="h-3.5 w-3.5 text-gray-400" />
            </span>
          </button>
        {/if}
        {#each menuSnippetRoles as role (role)}
          <button
            type="button"
            class="menu-item"
            data-testid={role === 'second' ? 'node-menu-run-snippet-secondary' : 'node-menu-run-snippet'}
            title="Open this console and run a snippet on it"
            on:click|preventDefault|stopPropagation={() => handleNodeAction('run-snippet', menu?.targetId ?? '', role)}
          >
            <span>{role === 'second' ? 'Run snippet (2nd console)' : 'Run snippet'}</span>
            <SquareTerminal class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
          </button>
        {/each}
        <button
          type="button"
          class="menu-item"
          data-testid="node-menu-recordings"
          on:click|preventDefault|stopPropagation={() => handleNodeAction('recordings', menu?.targetId ?? '')}
        >
          <span>Recordings</span><ListVideo class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
        </button>
        <button
          type="button"
          class="menu-item"
          data-testid="node-menu-snippets"
          on:click|preventDefault|stopPropagation={() => handleNodeAction('snippets', menu?.targetId ?? '')}
        >
          <span>Snippet runs</span><History class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
        </button>
        <button type="button" class="menu-item" on:click|preventDefault|stopPropagation={() => handleEditNode(menu?.targetId ?? '')}>
          <span>Edit Node</span><Pencil class="h-3.5 w-3.5 text-gray-400" />
        </button>
        <button type="button" class="menu-item text-red-200" on:click|preventDefault|stopPropagation={() => handleNodeAction('delete', menu?.targetId ?? '')}>
          <span>Delete Node</span><Trash2 class="h-3.5 w-3.5 text-red-200/80" />
        </button>
      {:else if menu?.targetType === 'network'}
        <button type="button" class="menu-item" data-testid="network-menu-focus" on:click|preventDefault|stopPropagation={() => setExplicitFocus(menu?.targetId ?? null)}>
          <span>Focus</span><LocateFixed class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
        </button>
        <button
          type="button"
          class="menu-item"
          data-testid="network-menu-info"
          on:click|preventDefault|stopPropagation={() => handleNetworkInfo(menu?.targetId ?? '')}
        >
          <span>Network Info</span><Info class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
        </button>
        {#if menuDhcp && menuNetwork}
          <button
            type="button"
            class="menu-item disabled:cursor-not-allowed disabled:opacity-50"
            data-testid="network-menu-dhcp"
            disabled={menuDhcpPending}
            aria-busy={menuDhcpPending}
            title={menuDhcp.enabled
              ? `Stop the DHCP server. ${LEASES_KEPT_NOTE}`
              : networkKind(menuNetwork) === 'linux_bridge'
                ? `Start a DHCP server on this network. ${ONE_DHCP_SERVER_NOTE}`
                : 'Start a DHCP server on this network.'}
            on:click|preventDefault|stopPropagation={() =>
              handleDhcpToggle(menu?.targetId ?? '', !menuDhcp?.enabled)}
          >
            <span>
              {#if menuDhcpPending}
                {menuDhcp.enabled ? 'Disabling DHCP…' : 'Enabling DHCP…'}
              {:else}
                {menuDhcp.enabled ? 'Disable DHCP' : 'Enable DHCP'}
              {/if}
            </span>
            {#if menuDhcpPending}
              <LoaderCircle class="h-3.5 w-3.5 animate-spin text-gray-400" aria-hidden="true" />
            {:else if menuDhcp.enabled}
              <PowerOff class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
            {:else}
              <Power class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
            {/if}
          </button>
        {/if}
        {#if menuConfigurable && menuNetwork}
          <button
            type="button"
            class="menu-item disabled:cursor-not-allowed disabled:opacity-50"
            data-testid="network-menu-configure"
            disabled={menuDhcpPending}
            title={menuSharing?.role === 'member'
              ? 'Settings are managed by the lab that owns this network.'
              : menuNetwork.type === 'bridge_cloud'
                ? 'Name only; the host bridge is fixed at creation'
                : menuNetwork.type === 'nat_cloud'
                  ? 'DHCP and name settings'
                  : 'Name, subnet and DHCP settings'}
            on:click|preventDefault|stopPropagation={() => handleNetworkConfigure(menu?.targetId ?? '')}
          >
            <span>Configure…</span>
            <span class="flex items-center gap-1.5">
              <span class="text-[9px] uppercase tracking-wide text-gray-500">
                {menuSharing?.role === 'member'
                  ? 'Read-only'
                  : menuNetwork.type === 'bridge_cloud'
                    ? 'Host bridge fixed'
                    : dhcpEnabled(menuNetwork) ? 'DHCP on' : 'DHCP off'}
              </span>
              <Settings2 class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
            </span>
          </button>
        {/if}
        {#if menuSharing}
          <button
            type="button"
            class="menu-item disabled:cursor-not-allowed disabled:opacity-50"
            role="menuitemcheckbox"
            aria-checked={menuSharing.role !== null}
            data-testid="network-menu-sharing"
            disabled={!menuSharing.canToggle}
            title={menuSharing.hint}
            on:click|preventDefault|stopPropagation={() =>
              handleNetworkSharing(menu?.targetId ?? '', menuSharing?.role !== 'owner')}
          >
            <span>{menuSharing.role === 'member' ? 'Shared from another lab' : 'Make shared'}</span>
            {#if menuSharing.role}
              <Check class="h-3.5 w-3.5 text-sky-300" aria-hidden="true" />
            {:else}
              <Share2 class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
            {/if}
          </button>
        {/if}
        <button type="button" class="menu-item text-red-200" on:click|preventDefault|stopPropagation={() => handleNetworkDelete(menu?.targetId ?? '')}>
          <span>Delete Network</span><Trash2 class="h-3.5 w-3.5 text-red-200/80" />
        </button>
      {:else if menu?.targetType === 'port'}
        <!-- #258: connection points are auto-positioned; no port menu actions.
             This branch stays so right-clicking a port shows an empty menu
             instead of falling through to the edge line-style menu. -->
        <div class="px-2 pt-1 pb-0.5 text-[10px] uppercase tracking-widest text-gray-500">
          Auto-positioned
        </div>
      {:else if menu?.targetType === 'edge'}
        <button
          type="button"
          class="menu-item"
          role="menuitem"
          data-testid="edge-menu-link-settings"
          on:click|preventDefault|stopPropagation={() => {
            const edgeId = menu?.targetId;
            if (edgeId) openLinkInspector(edgeId, 'appearance', menuReturnFocus ?? edgeFocusElement(edgeId));
          }}
        >
          <span>Link settings</span><SlidersHorizontal class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
        </button>
        <button
          type="button"
          class="menu-item"
          role="menuitem"
          data-testid="edge-menu-capture"
          on:click|preventDefault|stopPropagation={() => {
            const edgeId = menu?.targetId;
            if (edgeId) openLinkInspector(edgeId, 'capture', menuReturnFocus ?? edgeFocusElement(edgeId));
          }}
        >
          <span>Capture packets</span><Download class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
        </button>
        <div class="mx-2 my-1 border-t border-gray-700"></div>
        <div class="px-2 pt-1 pb-0.5 text-[10px] uppercase tracking-widest text-gray-500">Line style</div>
        {#each ([['straight', 'Straight'], ['bezier', 'Curved'], ['orthogonal', 'Orthogonal']] as const) as [styleVal, styleLabel]}
          <button
            type="button"
            class="menu-item"
            on:click|preventDefault|stopPropagation={() => {
              if (menu?.targetId) setLinkStyle(menu.targetId, styleVal);
              closeMenu();
            }}
          >
            <span>{styleLabel}</span>
          </button>
        {/each}
        <div class="mx-2 my-1 border-t border-gray-700"></div>
        <button
          type="button"
          class="menu-item text-red-200"
          on:click|preventDefault|stopPropagation={() => {
            if (menu?.targetId) {
              deleteLink(menu.targetId);
            }
            selectedEdgeId = null;
            closeMenu();
          }}
        >
          <span>Delete Link</span><Trash2 class="h-3.5 w-3.5 text-red-200/80" />
        </button>
      {/if}
    </div>
  {/if}

  {#if !zenMode && linkInspector && inspectorEdge}
    {#key linkInspector.key}
      <LinkInspector
        labPath={labId}
        edge={inspectorEdge}
        readOnly={canvasLocked}
        readOnlyReason="The canvas is locked. Unlock it with the lock control to change link settings."
        initialSection={linkInspector.section}
        returnFocusTo={linkInspector.returnFocus}
        onClose={closeLinkInspector}
        onSnapshotNeeded={() => dispatch('snapshot-needed')}
        onRevision={(revision) => adoptRevision({ revision })}
      />
    {/key}
  {/if}

  {#if !zenMode && topologyChangeBanner}
    <div class="pointer-events-none absolute inset-x-4 top-4 z-40 flex justify-center" data-testid="topology-hotplug-banner">
      <div class="pointer-events-auto flex w-full max-w-xl items-start gap-3 rounded-2xl border border-amber-700/60 bg-amber-950/90 px-4 py-3 text-sm text-amber-100 shadow-2xl shadow-black/30 backdrop-blur">
        <div class="min-w-0 flex-1">
          <div class="text-[10px] uppercase tracking-[0.05em] text-amber-300/80">Topology change blocked</div>
          <div class="mt-1 font-medium">{topologyChangeBanner.message}</div>
        </div>
        <button
          type="button"
          class="inline-flex h-8 w-8 items-center justify-center rounded-full border border-amber-600/40 bg-amber-950/80 text-amber-100 transition hover:border-amber-400/70 hover:text-white"
          aria-label="Dismiss topology change banner"
          data-testid="topology-hotplug-banner-close"
          on:click={clearTopologyChangeBanner}
        >
          ×
        </button>
      </div>
    </div>
  {/if}

  <div hidden={zenMode} inert={zenMode}>
    <LinkPreview sourceAnchor={dragLinkSourceAnchor} />
    <LinkConfirmModal
      suspended={zenMode}
      nodes={$labState.nodes}
      links={$labState.links}
      on:confirm={handleLinkConfirm}
      on:cancel={handleLinkConfirmCancel}
    />
  </div>
  {#if nodeDeleteConfirm && nodeDeleteConfirm.length > 0}
    <DeleteConfirmDialog
      title={nodeDeleteConfirm.length === 1
        ? `Delete node "${nodeDeleteConfirm[0].name}"?`
        : `Delete ${nodeDeleteConfirm.length} nodes?`}
      message={nodeDeleteConfirm.length === 1
        ? 'Its disks and data will be deleted immediately and may not be recoverable.'
        : 'Their disks and data will be deleted immediately and may not be recoverable.'}
      items={nodeDeleteConfirm.length > 1 ? nodeDeleteConfirm.map((target) => target.name) : []}
      confirmLabel={nodeDeleteConfirm.length === 1
        ? 'Delete node'
        : `Delete ${nodeDeleteConfirm.length} nodes`}
      busy={nodeDeleteBusy}
      testId="node-delete-confirm"
      on:confirm={confirmNodeDelete}
      on:cancel={() => (nodeDeleteConfirm = null)}
    />
  {/if}
  {#if nodeWipeConfirm}
    <DeleteConfirmDialog
      title={`Wipe node "${nodeWipeConfirm.name}"?`}
      message="Its guest disks and saved configuration will be discarded. Platform-held configuration backups (IOL snapshots and disk configuration backups) are kept. This cannot be undone."
      confirmLabel="Wipe node"
      busy={nodeWipeBusy}
      testId="node-wipe-confirm"
      on:confirm={confirmNodeWipe}
      on:cancel={() => (nodeWipeConfirm = null)}
    />
  {/if}
  {#if nodePurgeConfirm}
    <DeleteConfirmDialog
      title={`Purge backups for "${nodePurgeConfirm.name}"?`}
      message="Permanently deletes the node's retained IOL snapshot and disk configuration backups. Its guest disks are not touched. This cannot be undone."
      confirmLabel="Purge backups"
      busy={nodePurgeBusy}
      testId="node-purge-confirm"
      on:confirm={confirmNodePurge}
      on:cancel={() => (nodePurgeConfirm = null)}
    />
  {/if}
  {#if configBackupsNode}
    <ConfigBackupsDialog
      labId={labId}
      nodeId={configBackupsNode.id}
      nodeName={configBackupsNode.name || `node ${configBackupsNode.id}`}
      nodeStopped={configBackupsNode.status === 0 && !configBackupsNode.transientStatus}
      on:close={() => (configBackupsNode = null)}
      on:restored={handleConfigRestored}
    />
  {/if}
  {#if nvramRecoveryNode}
    <NvramRecoveryDialog
      labId={labId}
      nodeId={nvramRecoveryNode.id}
      nodeName={nvramRecoveryNode.name || `node ${nvramRecoveryNode.id}`}
      nodeStopped={nvramRecoveryNode.status === 0 && !nvramRecoveryNode.transientStatus}
      on:close={() => (nvramRecoveryNode = null)}
      on:captured={handleNvramCaptured}
      on:restored={handleNvramRestored}
    />
  {/if}
  <div hidden={hideNetworkModal} inert={hideNetworkModal}>
    <NetworkConfigModal
      {labId}
      suspended={hideNetworkModal}
      open={networkModalOpen}
      defaultName={networkModalDefaultName}
      defaultType={networkModalDefaultType}
      mode={editingNetwork ? 'edit' : 'create'}
      network={editingNetwork}
      saving={networkSaving}
      saveError={networkSaveError}
      on:confirm={onNetworkModalConfirm}
      on:cancel={onNetworkModalCancel}
    />
  </div>

  {#if !zenMode && selectedPortInfo}
    {#if selectedPortInfo.kind === 'interface'}
      <PortInfoPopover
        kind="interface"
        interfaceName={selectedPortInfo.interfaceName}
        plannedMac={selectedPortInfo.plannedMac}
        liveMac={getLiveMacFor(selectedPortInfo.nodeId, selectedPortInfo.interfaceIndex)}
        peerLabel={resolveInterfacePeerLabel(
          selectedPortInfo.nodeId,
          selectedPortInfo.interfaceIndex,
        )}
        status="unknown"
        speed={null}
        mtu={null}
        duplex={null}
        anchorRect={selectedPortInfo.anchorRect}
        placement={($labState.nodes[String(selectedPortInfo.nodeId)]?.interfaces?.[selectedPortInfo.interfaceIndex]
          ?.port_position?.side ?? 'right') as 'top' | 'right' | 'bottom' | 'left'}
        onClose={closePortInfo}
      />
    {:else}
      <PortInfoPopover
        kind="network"
        interfaceName={selectedPortInfo.networkName ?? `network ${selectedPortInfo.networkId}`}
        plannedMac={null}
        liveMac={null}
        peerLabel={resolveNetworkPeerLabel(selectedPortInfo.networkId)}
        status="unknown"
        speed={null}
        mtu={null}
        duplex={null}
        anchorRect={selectedPortInfo.anchorRect}
        placement={selectedPortInfo.side}
        onClose={closePortInfo}
      />
    {/if}
  {/if}

  <div hidden={hideNodeModal} inert={hideNodeModal}>
    <NodeConfigModal
      open={nodeModalOpen}
      mode={nodeModalMode}
      catalog={nodeCatalog}
      catalogUnavailable={nodeCatalogUnavailable}
      node={nodeModalNode}
      submitting={nodeModalSubmitting}
      labPath={labId}
      on:cancel={() => {
        nodeModalOpen = false;
        nodeModalNode = null;
      }}
      on:submit={handleNodeModalSubmit}
    />
  </div>
</div>

<style>
  .canvas-morphing :global(.port-pinned-label) {
    backdrop-filter: none;
  }

  .zen-mode :global([data-port-node-id]),
  .zen-mode :global([data-network-port-id]) {
    pointer-events: none;
  }

  @media (max-height: 640px) {
    :global(.svelte-flow__panel.lab-controls-panel) {
      margin-left: 4.1rem;
    }
  }

  :global(.canvas-minimap) {
    overflow: hidden;
    border-radius: 0.75rem;
    border: 1px solid var(--border-default);
    background: rgb(var(--gray-900-rgb) / 0.92);
    box-shadow: 0 20px 40px -20px rgb(0 0 0 / 0.65);
  }

  /* #273: expanded, the minimap takes the corner spot itself (the toggle
     box is swapped out) with its own minimize control; both states hug
     the corner closer than the library default 15px so less canvas is
     covered. The anchor is the positioned ancestor the minimap's own
     absolute panel attaches to. */
  :global(.minimap-chip-panel) {
    margin: 8px;
  }

  :global(.canvas-minimap-anchor) {
    position: absolute;
    right: 8px;
    bottom: 8px;
    z-index: 5;
  }

  :global(.canvas-minimap-anchor .svelte-flow__panel) {
    position: static;
    margin: 0;
  }

  :global(.canvas-minimap-minimize) {
    position: absolute;
    top: 4px;
    right: 4px;
    z-index: 6;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    height: 1.15rem;
    width: 1.15rem;
    border-radius: 0.375rem;
    border: 1px solid var(--border-default);
    background: rgb(var(--gray-900-rgb) / 0.92);
    color: rgb(var(--gray-300-rgb));
    transition:
      color 120ms,
      border-color 120ms;
  }

  :global(.canvas-minimap-minimize:hover) {
    color: var(--fg-on-accent);
    border-color: var(--accent-hover);
  }

  /* #275 (revision), #670: hover focus pulses only the related set's own card
     border (#c0c0c0 <-> #606060). The card's border is the pulsating element —
     nothing is drawn outside the node rectangle. Border colour only, never
     width: the card's layout/hit area and the port anchors stay untouched. */
  :global {
    @keyframes nv-focus-pulse {
      0%,
      100% {
        border-color: var(--focus-pulse-strong);
      }
      50% {
        border-color: var(--focus-pulse-soft);
      }
    }
  }

  :global(.svelte-flow__node.nv-focus-pulse) :global(.nb-card) {
    animation: nv-focus-pulse 2s ease-in-out infinite;
  }

  :global(.svelte-flow__node.nv-focus-dimmed),
  :global(.svelte-flow__edge.nv-focus-dimmed) {
    opacity: 0.2;
    transition: opacity 150ms;
  }

  :global(.canvas-minimap svg) {
    background: transparent;
  }

  .menu-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    width: 100%;
    border-radius: 0.375rem;
    padding: 0.35rem 0.55rem;
    text-align: left;
    font-size: 0.7rem;
    letter-spacing: 0.05em;
    text-transform: uppercase;
    color: rgb(var(--gray-200-rgb));
  }

  .menu-item:hover {
    background: rgb(var(--blue-500-rgb) / 0.12);
  }
</style>
