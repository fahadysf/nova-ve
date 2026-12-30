<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { createEventDispatcher, onDestroy, setContext, tick } from 'svelte';
  import { onMount } from 'svelte';
  import { writable, get } from 'svelte/store';
  import {
    SlidersHorizontal,
  } from 'lucide-svelte';
  import {
    Background,
    SvelteFlow,
    useSvelteFlow,
    useStore,
    type Edge,
    type Node
  } from '@xyflow/svelte';
  import '@xyflow/svelte/dist/style.css';
  import { apiGetBlob, apiRequest, ApiError } from '$lib/api';
  import {
    createCanvasProjection,
    projectNodeIcons,
    type CanvasGeometryInput,
    type CanvasProjectionActions,
  } from '$lib/services/canvasProjection';
  import { collapseCols, foldNodes, forgetCollapse, isMorphing } from '$lib/stores/nodeCollapse';
  import { appearance, type SavedTheme } from '$lib/stores/appearance';
  import CanvasToolbar, {
    type CanvasAddMenuStep, type CanvasToolbarActions,
  } from '$lib/components/canvas/CanvasToolbar.svelte';
  import CanvasContextMenu, {
    type CanvasMenu,
    type CanvasMenuActions,
    type CanvasNetworkPaletteItem,
    type CanvasNodeMenuAction,
  } from '$lib/components/canvas/CanvasContextMenu.svelte';
  import CanvasWorkspacePanels, {
    type ConsoleMinimizedBar, type ConsoleSelectorWindow,
  } from '$lib/components/canvas/CanvasWorkspacePanels.svelte';
  import DeleteConfirmDialog from '$lib/components/DeleteConfirmDialog.svelte';
  import CanvasSelectionActions from '$lib/components/canvas/CanvasSelectionActions.svelte';
  import { decodeCanvasNodes, encodeCanvasNodes, prepareCanvasNodePaste } from '$lib/services/canvasNodeClipboard';
  import CanvasAlignmentGuides from '$lib/components/canvas/CanvasAlignmentGuides.svelte';
  import { computeGuides, resolveSnapDelta, type AlignmentBox, type AlignmentGuides } from '$lib/services/alignmentGuides';
  import CanvasNodeSearch from '$lib/components/canvas/CanvasNodeSearch.svelte';
  import { canvasHasOpenModal, canvasNodeCenter, isCanvasFindShortcut } from '$lib/services/canvasNodeSearch';
  import { CANVAS_GRID_STEP, canvasNudgeDelta, isCanvasEditingTarget } from '$lib/services/canvasKeyboard';
  import CustomNode from '$lib/components/canvas/CustomNode.svelte';
  import NodeConfigModal from '$lib/components/canvas/NodeConfigModal.svelte';
  import CanvasMinimap from '$lib/components/canvas/CanvasMinimap.svelte';
  import CanvasNodeDialogs from '$lib/components/canvas/CanvasNodeDialogs.svelte';
  import NetworkNode from '$lib/components/canvas/NetworkNode.svelte';
  import LinkEdge from '$lib/components/canvas/LinkEdge.svelte';
  import AnnotationLayer from '$lib/components/canvas/AnnotationLayer.svelte';
  import LinkPreview from '$lib/components/canvas/LinkPreview.svelte';
  import LinkConfirmModal from '$lib/components/canvas/LinkConfirmModal.svelte';
  import NetworkConfigModal from '$lib/components/canvas/NetworkConfigModal.svelte';
  import PortInfoPopover from '$lib/components/canvas/PortInfoPopover.svelte';
  import LinkInspector from '$lib/components/canvas/LinkInspector.svelte';
  import { edgeAccessibleName, edgeEndpoints, LINK_EDGE_KEYBOARD_CONTEXT, type LinkEdgeKeyboard } from '$lib/services/linkRuntime';
  import { selectedPortInfoStore, type SelectedPortInfo } from '$lib/stores/portInfo';
  import { canvasPrefs } from '$lib/stores/canvasPrefs';
  import { infoPanels } from '$lib/stores/infoPanels';
  import type { NetworkModalType } from '$lib/services/networkSharing';
  import { createCanvasNetworkMutations } from '$lib/services/canvasNetworkMutations';
  import {
    expandedNetworkFrameBox,
    NETWORK_CARD_HEIGHT,
    networkCardWidth,
  } from '$lib/services/canvasPlacement';
  import { frameFits, networkFrameRows } from '$lib/services/networkFrame';
  import { fieldError } from '$lib/services/apiErrors';
  import { toastStore } from '$lib/stores/toasts';
  import {
    createLayoutDebouncer,
    LayoutConflictError,
    type LayoutDebouncer,
    type LayoutPayload,
    type LayoutNodePosition,
    type LayoutNetworkPosition,
  } from '$lib/services/labApi';
  import { createCanvasHistory, type CanvasHistoryDirection, type CanvasHistoryEntry } from '$lib/services/canvasHistory';
  import { createCanvasHistoryRevision } from '$lib/services/canvasHistoryRevision';
  import {
    applySavedLinkAppearance, canvasHistoryHeaders, canvasLinkStyle, type CanvasAppearanceReceipt, type CanvasHistoryPatch,
    type CanvasLinkAppearance, type CanvasLinkAppearanceChange, type CanvasMoveChange, type CanvasRevision,
  } from '$lib/services/canvasHistoryWire';
  import type { NodeBox } from '$lib/services/portLayout';
  import { mountCanvasConnections } from '$lib/services/canvasConnections';
  import { labState, type LabEditorState } from '$lib/stores/labState';
  import {
    type LabWsStores,
    type LinkChangeEvent,
    type NodeRuntimeEvent,
  } from '$lib/stores/labWs';
  import { createNodeCatalogLoader, findNodeTemplate, type NodeCatalogLoader } from '$lib/services/nodeCatalogLoader';
  import {
    cancelCanvasLinkDrag, createCanvasHoverFocus, moveCanvasLinkDrag, releaseCanvasLinkDrag,
  } from '$lib/services/canvasInteraction';
  import { createCanvasNodeMutations } from '$lib/services/canvasNodeMutations';
  import { createCanvasLinkMutations, type CanvasLinkConfirmationDetail } from '$lib/services/canvasLinkMutations';
  import {
    createCanvasLabActions, isEligibleForLabAction, type LabNodeAction,
  } from '$lib/services/canvasLabActions';
  import {
    dragLinkStore,
    getDragLinkSnapshot,
    type DragEndpoint,
    type DragLinkSnapshot,
  } from '$lib/stores/dragLink';
  import type {
    ApiResponse,
    ConfigCapabilities,
    LabDefaults,
    LabViewport,
    Link,
    LinkEndpointPositions,
    LinkStyle,
    LiveMacState,
    NetworkCreateConfig,
    NetworkData,
    NetworkType,
    NodeCatalog,
    NodeData,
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

  type PaletteItem = CanvasNetworkPaletteItem;

  // Single source of truth for the network palette. Add new entries here as
  // more network types ship; ``networkType`` is the wire value posted to
  // ``POST /api/labs/{path}/networks`` and must match ``NetworkType``, except
  // ``shared_network`` (#319), which posts the type of the network it joins.
  const NETWORK_PALETTE: CanvasNetworkPaletteItem[] = [
    { kind: 'network', title: 'Bridge Network', subtitle: 'linux_bridge', networkType: 'linux_bridge' },
    { kind: 'network', title: 'NAT-Cloud', subtitle: 'DHCP + outbound NAT', networkType: 'nat_cloud' },
    { kind: 'network', title: 'Bridge-Cloud', subtitle: 'Transparent host bridge', networkType: 'bridge_cloud' },
    { kind: 'network', title: 'Shared network', subtitle: 'Offered by another lab', networkType: 'shared_network' }
  ];
  type LinkEndpointKey = 'from' | 'to';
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
  const { fitView, screenToFlowPosition, setCenter, zoomIn, zoomOut, getViewport } = useSvelteFlow();
  const { viewport: flowViewport } = useStore();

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

  const history = createCanvasHistory<CanvasHistoryPatch>(replayHistory);
  const historyRevision = createCanvasHistoryRevision(history.clear);
  type LayoutResponse = ApiResponse<{ positions?: CanvasMoveChange[] }>;
  type NodeEditResponse = ApiResponse<NodeData> & { rename?: { before: string; after: string } };
  let historyTravelBusy = false;
  $: visibleHistory = {
    ...$history,
    pending: $history.pending || historyTravelBusy || !!activeNodeDrag || nodeSearchOpen || !!linkInspector,
  };
  let layoutRevision: number | null = null;
  let layoutGuard: CanvasRevision | null = null;
  type MoveGesture = { order: number; stoppedAt: number };
  let moveSequence = 0;
  const pendingMoves = new Map<string, MoveGesture>();
  const canvasLabPath = labId;

  function currentHistoryRevision(state: LabEditorState): CanvasRevision | null {
    const id = state.meta?.id;
    return state.labId === canvasLabPath && id && typeof state.revision === 'number'
      ? { labId: id, revision: state.revision }
      : null;
  }

  function historyConflict(error: unknown) {
    return error instanceof ApiError && (
      error.statusCode === 412 || error.responseCode === 412 ||
      error.statusCode === 409 || error.responseCode === 409
    );
  }

  onMount(() => labState.subscribe((state) => {
    const next = currentHistoryRevision(state);
    if (state.labId === canvasLabPath) {
      if (layoutGuard && next && next.labId !== layoutGuard.labId) {
        layoutDebouncer.cancel();
        pendingMoves.clear();
        closeMenu();
        linkInspector = null;
        selectedEdgeId = null;
        if (nodeModalMode === 'edit') {
          nodeModalOpen = false;
          nodeModalNode = null;
        }
      }
      layoutRevision = state.revision;
      layoutGuard = next;
    }
    historyRevision.observe(next);
  }));

  function historyWrite<T>(
    request: (guard: CanvasRevision) => Promise<T>,
    revisionOf: (result: T) => number | undefined,
    adopt: (result: T) => void,
    replay = false,
  ) {
    return historyRevision.run((guard) => {
      if (replay && canvasDestroyed) throw new Error('The canvas is closed.');
      return request(guard);
    }, revisionOf, (result) => {
      if (canvasDestroyed) return;
      adoptRevision({ revision: revisionOf(result) });
      adopt(result);
    }, historyConflict, replay);
  }

  function requestLayout(
    payload: LayoutPayload, guard?: CanvasRevision, strict = false, revision = layoutRevision,
  ) {
    return apiRequest<LayoutResponse['data']>(`/labs/${canvasLabPath}/layout${strict ? '?strict_positions=true' : ''}`, {
      method: 'PUT',
      body: { ...payload },
      headers: guard ? canvasHistoryHeaders(guard)
        : revision === null ? undefined : { 'If-Match': String(revision) },
      suppressToast: true,
    });
  }

  const layoutDebouncer: LayoutDebouncer = createLayoutDebouncer(labId, {
    delayMs: 500,
    versionProvider: () => layoutRevision,
    identityProvider: () => layoutGuard?.labId,
    request: async (_path, request) => {
      const gestures = takeMoveGestures(request.body);
      if (canvasDestroyed || !currentHistoryRevision(get(labState))) {
        // Preserve the outgoing lab's guarded flush when navigating away.
        const result = await requestLayout(request.body, layoutGuard ?? undefined);
        forgetSentMoveGestures(gestures);
        return result;
      }
      const result = await historyWrite(
        (guard) => requestLayout(request.body, guard),
        (response) => response.revision,
        (response) => recordMoves(response.data?.positions ?? [], gestures),
      );
      forgetSentMoveGestures(gestures);
      return result;
    },
    onApplied: (result) => {
      if (!canvasDestroyed && $labState.labId === labId) adoptRevision(result);
    },
    onError: (err) => {
      if (canvasDestroyed || $labState.labId !== labId) return;
      if (err instanceof ApiError && err.reason === 'lab_identity_changed') {
        layoutDebouncer.cancel();
        pendingMoves.clear();
        showHistoryConflict();
        return;
      }
      if (err instanceof LayoutConflictError || historyConflict(err)) {
        // Ordinary layout writes retain the existing reconcile-and-retry
        // path. Their rejected revision cannot contribute to history.
        toastStore.push('Lab changed in another session — reloading latest state.', 'error');
        dispatchCanvasChange('layout-conflict');
        return;
      }
      const message = err instanceof Error ? err.message : 'Layout save failed';
      toastStore.push(message, 'error');
    },
  });

  function takeMoveGestures(payload: LayoutPayload) {
    const sent = new Map<string, MoveGesture>();
    const keys = [
      ...(payload.nodes ?? []).map(({ id }) => `node:${id}`),
      ...(payload.networks ?? []).map(({ id }) => `network:${id}`),
    ];
    for (const key of keys) {
      const gesture = pendingMoves.get(key);
      if (gesture) sent.set(key, gesture);
    }
    return sent;
  }

  function forgetSentMoveGestures(sent: Map<string, MoveGesture>) {
    for (const [key, gesture] of sent) {
      if (pendingMoves.get(key) === gesture) pendingMoves.delete(key);
    }
  }

  function recordMoves(positions: CanvasMoveChange[], gestures: Map<string, MoveGesture>) {
    const grouped = new Map<number, { positions: CanvasMoveChange[]; stoppedAt: number }>();
    for (const [index, position] of positions.entries()) {
      const key = `${position.kind}:${position.id}`;
      const { order, stoppedAt } = gestures.get(key) ?? { order: moveSequence + index + 1, stoppedAt: Date.now() };
      const group = grouped.get(order) ?? { positions: [], stoppedAt };
      group.positions.push(position);
      grouped.set(order, group);
    }
    // Transport batches can include several gestures. Keep separate drags
    // independent and replay each selection gesture as one atomic move.
    for (const [, { positions: group, stoppedAt }] of [...grouped].sort(([left], [right]) => left - right)) {
      const targets = group.map(({ kind, id }) => `${kind}:${id}`).sort();
      history.record({
        label: group.length > 1 ? 'move selection' : `move ${group[0].kind}`,
        before: { kind: 'move', positions: group.map(({ kind, id, before }) => ({ kind, id, ...before })) },
        after: { kind: 'move', positions: group.map(({ kind, id, after }) => ({ kind, id, ...after })) },
        coalesceKey: targets.join(','),
      }, stoppedAt);
    }
  }

  function requireHistoryLab(guard: CanvasRevision, expectedLabId: string | undefined) {
    if (expectedLabId && expectedLabId !== guard.labId) {
      throw new ApiError('A different lab now occupies this path.', { statusCode: 412, reason: 'lab_identity_changed' });
    }
  }

  function showHistoryConflict() {
    toastStore.push('Lab changed in another session — reloading latest state.', 'error');
    dispatch('snapshot-needed');
  }

  function requestNodeEdit(nodeId: number, body: Record<string, unknown>, guard?: CanvasRevision) {
    return apiRequest<NodeData>(`/labs/${labId}/nodes/${nodeId}`, {
      method: 'PUT',
      body,
      headers: guard ? canvasHistoryHeaders(guard) : undefined,
      suppressToast: !!guard,
    }) as Promise<NodeEditResponse>;
  }

  async function saveCanvasNode(nodeId: number, body: Record<string, unknown>) {
    const previous = currentHistoryRevision(get(labState));
    const intendedLabId = nodeModalLabId ?? previous?.labId;
    if (!previous && !intendedLabId) return requestNodeEdit(nodeId, body);
    await layoutDebouncer.flush();
    try {
      return await historyWrite(
        (guard) => {
          requireHistoryLab(guard, intendedLabId);
          return requestNodeEdit(nodeId, body, guard);
        },
        (result) => result.revision,
        ({ rename }) => {
          if (!rename) return;
          history.record({
            label: 'rename node',
            before: { kind: 'rename', id: nodeId, name: rename.before },
            after: { kind: 'rename', id: nodeId, name: rename.after },
          });
        },
      );
    } catch (error) {
      if (!canvasDestroyed && $labState.labId === labId) {
        if (historyConflict(error)) showHistoryConflict();
        else toastStore.push(error instanceof Error ? error.message : 'Could not save node settings.', 'error');
      }
      return null;
    }
  }

  function requestAppearance(changes: CanvasLinkAppearanceChange[], guard: CanvasRevision) {
    return apiRequest<CanvasAppearanceReceipt>(`/labs/${labId}/edits?mode=apply`, {
      method: 'POST',
      body: {
        expected_revision: guard.revision,
        expected_lab_id: guard.labId,
        link_appearance: changes,
      },
      suppressToast: true,
    });
  }

  function adoptAppearance(result: ApiResponse<CanvasAppearanceReceipt>, record: boolean) {
    const changes = result.data.diff.link_appearance;
    const byLink = new Map<string, CanvasLinkAppearance>();
    const before: CanvasLinkAppearanceChange[] = [];
    const after: CanvasLinkAppearanceChange[] = [];
    for (const change of changes) {
      let patch = byLink.get(change.link_id);
      if (!patch) {
        patch = {};
        byLink.set(change.link_id, patch);
      }
      if (change.field === 'style_override') {
        patch.style_override = canvasLinkStyle(change.after);
        const original = canvasLinkStyle(change.before);
        if (original !== patch.style_override) {
          before.push({ link_id: change.link_id, style_override: original });
          after.push({ link_id: change.link_id, style_override: patch.style_override });
        }
      } else {
        patch[change.field] = typeof change.after === 'string' ? change.after : '';
      }
    }
    if (!byLink.size) return;
    labState.setLinks(get(labState).links.map((link) => {
      const patch = byLink.get(String(link.id));
      return patch ? applySavedLinkAppearance(link, patch) : link;
    }));
    if (record && before.length) {
      history.record({
        label: 'change link style',
        before: { kind: 'style', changes: before },
        after: { kind: 'style', changes: after },
      });
    }
  }

  async function saveLinkAppearance(changes: CanvasLinkAppearanceChange[], expected?: CanvasRevision) {
    const previous = currentHistoryRevision(get(labState));
    const intendedLabId = expected?.labId ?? previous?.labId;
    const continuous = historyRevision.continuity();
    await layoutDebouncer.flush();
    const reviewed = expected && expected.labId === previous?.labId &&
      expected.revision === previous.revision && continuous()
      ? currentHistoryRevision(get(labState)) ?? expected
      : expected;
    try {
      const result = await historyWrite(
        (guard) => {
          requireHistoryLab(guard, intendedLabId);
          if (reviewed && guard.revision !== reviewed.revision) {
            throw new ApiError('Link settings changed. Reload and review before saving.', { statusCode: 412 });
          }
          return requestAppearance(changes, guard);
        },
        (response) => response.data.revision,
        (response) => adoptAppearance(response, true),
      );
      if (!result && !canvasDestroyed) dispatch('snapshot-needed');
      return result?.data.revision ?? null;
    } catch (error) {
      if (!canvasDestroyed && historyConflict(error)) showHistoryConflict();
      throw error;
    }
  }

  async function replayHistory(entry: CanvasHistoryEntry<CanvasHistoryPatch>, direction: CanvasHistoryDirection) {
    const patch = direction === 'undo' ? entry.before : entry.after;
    try {
      if (patch.kind === 'move') {
        const nodes: LayoutNodePosition[] = [];
        const networks: LayoutNetworkPosition[] = [];
        for (const { kind, id, left, top } of patch.positions) {
          (kind === 'node' ? nodes : networks).push({ id, left, top });
        }
        return !!await historyWrite(
          (guard) => requestLayout({ nodes, networks }, guard, true),
          (result) => result.revision,
          () => {
            const { nodeIds, networkIds } = layoutDebouncer.pendingPositionIds();
            for (const { kind, id, left, top } of patch.positions) {
              if (!(kind === 'node' ? nodeIds : networkIds).has(id)) {
                labState.applyDragStop(kind, id, left, top);
              }
            }
          },
          true,
        );
      }
      if (patch.kind === 'rename') {
        return !!await historyWrite(
          (guard) => requestNodeEdit(patch.id, { name: patch.name }, guard),
          (result) => result.revision,
          (result) => labState.upsertNode(patch.id, result.data),
          true,
        );
      }
      return !!await historyWrite(
        (guard) => requestAppearance(patch.changes, guard),
        (result) => result.data.revision,
        (result) => adoptAppearance(result, false),
        true,
      );
    } catch (error) {
      if (!canvasDestroyed) {
        if (historyConflict(error)) showHistoryConflict();
        else toastStore.push(error instanceof Error ? error.message : 'Could not apply canvas history.', 'error');
      }
      return false;
    }
  }

  let dragLinkSourceAnchor: { x: number; y: number } | null = null;
  const defaultTemplateCapabilities: TemplateCapabilities = {
    hotplug: true,
    max_nics: 8,
    machine: 'q35',
  };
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
  let networkPaletteItems: CanvasNetworkPaletteItem[] = [];
  let addMenuStep: CanvasAddMenuStep = 'closed';
  let addMenuKind: 'network' | null = null;
  let canvasLocked = false;
  let nodeCatalog: NodeCatalog | null = null;
  let nodeCatalogUnavailable = false;
  let catalogLoader: NodeCatalogLoader | null = null;
  let nodeModalOpen = false;
  let nodeModalMode: 'create' | 'edit' = 'create';
  let nodeModalNode: NodeData | null = null;
  let nodeModalLabId: string | undefined;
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
  let canvasDestroyed = false;
  let iolSnapshotPending: Record<number, boolean> = {};
  let iolExportPending: Partial<Record<number, AbortController>> = {};
  let iolExportLabId = labId;

  // #436 — host display names for badges and Start All reporting; the
  // placement-name cache primes once per session (see services/cluster.ts).
  let hostNames: ReadonlyMap<string, string> = new Map();
  /** #436: trailing-edge throttle for cluster-runtime-driven re-snapshots. */
  let runtimeResnapshotTimer: ReturnType<typeof setTimeout> | null = null;
  $: if (iolExportLabId !== labId) {
    iolExportLabId = labId;
    cancelIolExports();
  }

  $: canStartLabNodes = Object.values($labState.nodes).some((node) => isEligibleForLabAction(node, 'start'));
  $: canStopLabNodes = Object.values($labState.nodes).some((node) => isEligibleForLabAction(node, 'stop'));
  let menu: CanvasMenu | null = null;
  /** Flow position of the empty-pane context menu (#733), for placing new elements. */
  let paneMenuPosition: { x: number; y: number } | null = null;
  let portMenuTarget: ConnectionPointTarget | null = null;
  /** Nodes awaiting delete confirmation (#338, #527); no DELETE is sent until confirmed. */
  let nodeDeleteConfirm: Array<{ id: number; name: string }> | null = null;
  let nodeDeleteBusy = false;
  let nodeDeleteProgress: { completed: number; total: number } | null = null;
  let nodeDeleteStopping = false;
  let keyboardLinkDeletes: Array<{ id: string; name: string }> = [];
  let linkDeleteBusy = false;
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
  /** Networks whose right-click DHCP change is in flight (#325). */
  let dhcpPending: Record<number, boolean> = {};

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

  const {
    labNodeAction, labNodeFailures, beginNodeAction, noteRuntimeEvent, dismissLabNodeFailures,
    retryFailedLabNode, runLabNodeAction, runNodeLifecycle, cancelSelectedRun,
  } = createCanvasLabActions({
    getLabId: () => labId,
    getNodes: () => $labState.nodes,
    getHostNames: () => hostNames,
    isCanvasDestroyed: () => canvasDestroyed,
    publishNodeAction,
  });

  function publishNodeAction(node: NodeData, reason: string) {
    labState.upsertNode(node.id, node);
    publishFlowState();
    dispatchCanvasChange(reason, { nodeId: node.id, node: deepClone(node) });
  }

  let focusedId: string | null = null;
  let focusLabId = labId;
  const hoverFocus = createCanvasHoverFocus(publishFlowState);
  $: if (focusLabId !== labId) {
    focusLabId = labId;
    focusedId = null;
    hoverFocus.reset();
    releaseHeldNudges();
    resetNodeSearch();
    bulkSelectionConfirm = null;
    lastCanvasPointer = null;
    keyboardLinkDeletes = [];
    publishFlowState();
  }
  onDestroy(hoverFocus.dispose);

  let lastProjectedLab: LabEditorState | undefined;
  let projectionDeferred = false;
  let projectedLabId: string | undefined;

  function preserveFlowSelection<T extends { id: string; selected?: boolean }>(current: T[], projected: T[]): void {
    const selected = new Set(current.filter(item => item.selected).map(item => item.id));
    // Selection is a Flow-owned runtime property, not authored lab data.
    for (const item of projected) {
      const keep = selected.has(item.id);
      if (Boolean(item.selected) !== keep) item.selected = keep;
    }
  }

  const projectionActions: CanvasProjectionActions = {
    lifecycle: handleCardLifecycle,
    openConsole: (id, mode) => {
      const current = $labState.nodes[String(id)];
      if (current) dispatch('console', { nodeId: id, node: current, mode });
    },
    toggleNetworkFrame,
  };
  const canvasProjection = createCanvasProjection(projectionActions);

  function projectionGeometry(): CanvasGeometryInput {
    return { state: $labState, collapseCols: $collapseCols, requestedFrameId, activeFrameBox };
  }

  function reconciliationSnapshot() {
    return labWsStores ? get(labWsStores.linkReconciliation) : undefined;
  }

  function publishFlowState() {
    if (activeNodeDrag) {
      projectionDeferred = true;
      return;
    }
    if (requestedFrameId !== null && networkFrameRows(requestedFrameId, $labState.links, $labState.nodes).length === 0) requestedFrameId = null;
    // Compute the expanded obstacle once per projection, not once per edge.
    activeFrameBox = requestedFrameId !== null && frameZoomHigh && frameHasSpace(requestedFrameId)
      ? frameCandidate(requestedFrameId)
      : null;
    const projected = canvasProjection.projectCanvas({
      ...projectionGeometry(),
      showHostBadges: $canvasPrefs.showHostBadges,
      hostNames,
      catalog: nodeCatalog,
      theme: get(appearance).effectiveTheme,
      dragTarget: getDragLinkSnapshot().target,
      focusedId,
      hoverFocusId: hoverFocus.id,
      reconciliation: reconciliationSnapshot(),
    });
    focusedId = projected.focusedId;
    const sameLab = projectedLabId === labId && lastProjectedLab?.labId === $labState.labId;
    preserveFlowSelection(sameLab ? get(nodesStore) : [], projected.nodes);
    preserveFlowSelection(sameLab ? get(edgesStore) : [], projected.edges);
    projectedLabId = labId;
    nodesStore.set(projected.nodes);
    edgesStore.set(projected.edges);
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
    noteRuntimeEvent(event);
  }

  $: networkPaletteItems = paletteItems.filter(
    (item): item is CanvasNetworkPaletteItem => item.kind === 'network'
  );

  function frameCandidate(networkId: number): NodeBox | null {
    const network = $labState.networks[String(networkId)];
    if (!network) return null;
    return expandedNetworkFrameBox(network, networkFrameRows(networkId, $labState.links, $labState.nodes).length);
  }

  function frameHasSpace(networkId: number): boolean {
    const candidate = frameCandidate(networkId);
    if (!candidate) return false;
    const others: NodeBox[] = [];
    const geometry = projectionGeometry();
    for (const node of Object.values($labState.nodes)) {
      const box = canvasProjection.nodeBox(geometry, node.id);
      if (box) others.push(box);
    }
    for (const network of Object.values($labState.networks)) {
      if (network.id === networkId || !network.visibility) continue;
      others.push({ x: network.left || 100, y: network.top || 100, w: networkCardWidth(network), h: NETWORK_CARD_HEIGHT });
    }
    return frameFits(candidate, others);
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
    nodesStore.update((nodes) => projectNodeIcons(nodes, $labState, nodeCatalog, get(appearance).effectiveTheme));
  }
  $: replayIconThemeChange(!!activeNodeDrag);
  function replayIconThemeChange(dragging: boolean) {
    if (dragging || !iconThemeChangedDuringDrag) return;
    iconThemeChangedDuringDrag = false;
    nodesStore.update((nodes) => projectNodeIcons(nodes, $labState, nodeCatalog, get(appearance).effectiveTheme));
  }

  function handleCardLifecycle(nodeId: number, action: LabNodeAction) {
    const current = $labState.nodes[String(nodeId)];
    if (!current || !isEligibleForLabAction(current, action)) return;
    void handleNodeAction(action, `node${nodeId}`);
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

  let canvasElement: HTMLDivElement;
  let nodeSearchOpen = false;
  let searchReturnFocus: HTMLElement | null = null;
  let locatedCard: HTMLElement | null = null;
  let locateSequence = 0;
  let locateFlashTimer: ReturnType<typeof setTimeout> | null = null;

  $: if (canvasLocked || zenMode || $dragLinkStore.state !== 'idle') closeNodeSearch(false);

  function canSearchCanvas() {
    return !canvasLocked && !zenMode && !activeNodeDrag && getDragLinkSnapshot().state === 'idle' &&
      !canvasHasOpenModal(canvasElement.ownerDocument);
  }

  function openNodeSearch() {
    if (nodeSearchOpen || !canSearchCanvas()) return;
    const active = canvasElement.ownerDocument.activeElement;
    searchReturnFocus = active instanceof HTMLElement && canvasElement.contains(active) ? active : canvasElement;
    closeMenu();
    closeAddMenu();
    nodeSearchOpen = true;
  }

  function closeNodeSearch(restoreFocus = true) {
    if (!nodeSearchOpen) return;
    nodeSearchOpen = false;
    if (restoreFocus && searchReturnFocus?.isConnected) searchReturnFocus.focus({ preventScroll: true });
    searchReturnFocus = null;
  }

  function clearLocateFlash() {
    if (locateFlashTimer !== null) clearTimeout(locateFlashTimer);
    locateFlashTimer = null;
    locatedCard?.removeAttribute('data-node-locate-pulse');
    locatedCard = null;
  }

  function resetNodeSearch() {
    closeNodeSearch(false);
    locateSequence++;
    clearLocateFlash();
  }

  function canTravelHistory() {
    return !canvasDestroyed && !!canvasElement && canSearchCanvas() && !nodeSearchOpen && !linkInspector;
  }

  async function travelHistory(direction: CanvasHistoryDirection) {
    if (!canTravelHistory() || historyTravelBusy) return;
    historyTravelBusy = true;
    try {
      await layoutDebouncer.flush();
      if (!canTravelHistory() || layoutDebouncer.pending()) return;
      await history[direction]();
    } finally {
      historyTravelBusy = false;
    }
  }

  function travelHistoryFromControl(direction: CanvasHistoryDirection) {
    if (!canTravelHistory() || historyTravelBusy) return;
    canvasElement.focus({ preventScroll: true });
    void travelHistory(direction);
  }

  function handleCanvasHistoryKey(event: KeyboardEvent) {
    if (
      event.key.toLowerCase() !== 'z' || (!event.ctrlKey && !event.metaKey) ||
      event.altKey || event.isComposing || event.defaultPrevented || !canTravelHistory()
    ) return false;
    const target = event.composedPath()[0];
    if (target !== canvasElement && (!(target instanceof Element) || !target.closest(
      '.svelte-flow__pane, .svelte-flow__node, .svelte-flow__edge'
    ) || target.closest('input, textarea, select, button, [contenteditable], [role="textbox"]'))) return false;
    event.preventDefault();
    event.stopPropagation();
    if (!event.repeat) void travelHistory(event.shiftKey ? 'redo' : 'undo');
    return true;
  }

  function handleCanvasKeyDown(event: KeyboardEvent) {
    if (handleCanvasNudge(event) || handleCanvasHistoryKey(event)) return;
    if (nodeSearchOpen && event.key === 'Escape' && !event.isComposing && canSearchCanvas()) {
      event.preventDefault();
      event.stopPropagation();
      closeNodeSearch();
      return;
    }
    if (handleSelectionShortcut(event)) return;
    if (!isCanvasFindShortcut(event, canvasElement) || !canSearchCanvas()) return;
    event.preventDefault();
    event.stopPropagation();
    openNodeSearch();
  }

  async function locateNode(nodeId: number) {
    if (!canSearchCanvas() || !$labState.nodes[String(nodeId)]) return;
    closeNodeSearch();
    const sequence = ++locateSequence;
    const box = canvasProjection.nodeBox(projectionGeometry(), nodeId);
    if (!box) return;
    const center = canvasNodeCenter(box);
    // setCenter defaults to the maximum zoom when no zoom is supplied.
    const moved = await setCenter(center.x, center.y, { zoom: getViewport().zoom, duration: 0 });
    if (
      !moved || sequence !== locateSequence || canvasDestroyed || !canSearchCanvas() ||
      !$labState.nodes[String(nodeId)]
    ) return;
    // Decorate the card without publishing a replacement Flow node. Svelte
    // Flow owns the selection state on the current node object.
    const card = canvasElement.querySelector<HTMLElement>(
      `.svelte-flow__node[data-id="node${nodeId}"] .nb-card`
    );
    const alternate = card?.dataset.nodeLocatePulse === 'first';
    clearLocateFlash();
    if (!card) return;
    locatedCard = card;
    card.dataset.nodeLocatePulse = alternate ? 'again' : 'first';
    locateFlashTimer = setTimeout(clearLocateFlash, 1250);
  }

  type SelectionTarget = { id: number; name: string };
  let bulkSelectionConfirm: { action: LabNodeAction; targets: SelectionTarget[] } | null = null;
  let lastCanvasPointer: { x: number; y: number } | null = null;
  let pasteBusy = false;
  $: selectedFlowNodes = $nodesStore.filter(node => node.selected);
  $: selectedDevices = selectedFlowNodes.flatMap(node => {
    const decoded = decodeId(node.id);
    const device = decoded?.type === 'node' ? $labState.nodes[String(decoded.id)] : undefined;
    return device ? [device] : [];
  });

  function requestSelectedLifecycle(action: LabNodeAction) {
    if ($labNodeAction) return;
    const targets = selectedDevices.filter(node => isEligibleForLabAction(node, action))
      .map(node => ({ id: node.id, name: node.name }));
    if (targets.length) bulkSelectionConfirm = { action, targets };
  }

  function confirmSelectedLifecycle() {
    const confirm = bulkSelectionConfirm;
    bulkSelectionConfirm = null;
    if (confirm) void runLabNodeAction(confirm.action, confirm.targets.map(target => target.id));
  }

  function requestSelectedDelete() {
    if (canvasLocked || nodeDeleteBusy || !selectedDevices.length) return;
    const ids = new Set(selectedDevices.map(node => `node${node.id}`));
    void handleBeforeDelete({ nodes: selectedFlowNodes.filter(node => ids.has(node.id)), edges: [] }, false);
  }

  function zoomToSelection() {
    if (!canvasLocked && selectedFlowNodes.length) {
      void fitView({ nodes: selectedFlowNodes, padding: 0.2, duration: 0 });
    }
  }

  function clipboardLabKey() {
    return $labState.meta?.id ?? labId;
  }

  function canvasCopyText(): string | null {
    if (!selectedDevices.length) return null;
    const templates = nodeCatalog?.templates ?? [];
    if (selectedDevices.some(node => findNodeTemplate(templates, node)?.paired_parent)) {
      toastStore.push('Paired-template nodes must be created as a pair and cannot be pasted individually.', 'error');
      return null;
    }
    return encodeCanvasNodes(selectedDevices, clipboardLabKey());
  }

  function notifyCanvasCopy(count: number) {
    toastStore.push(`Copied ${count} ${count === 1 ? 'node' : 'nodes'}.`, 'success');
  }

  async function copyCanvasSelection() {
    const text = canvasCopyText();
    if (text === null) return;
    const count = selectedDevices.length;
    if (!navigator.clipboard?.writeText) {
      const doc = canvasElement.ownerDocument;
      let wrote = false;
      const write = (event: ClipboardEvent) => {
        if (!event.clipboardData) return;
        event.clipboardData.setData('text/plain', text);
        event.preventDefault();
        wrote = true;
      };
      // On plain HTTP the browser's copy command may target the document body.
      // Scope the listener to this synchronous button action.
      doc.addEventListener('copy', write, true);
      try {
        doc.execCommand('copy');
      } finally {
        doc.removeEventListener('copy', write, true);
      }
      if (wrote) {
        notifyCanvasCopy(count);
      } else {
        canvasElement.focus({ preventScroll: true });
        toastStore.push('Press Ctrl+C or Cmd+C to copy the selected nodes.', 'info');
      }
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      notifyCanvasCopy(count);
    } catch {
      toastStore.push('Could not write to the clipboard.', 'error');
    }
  }

  function trackCanvasPointer(event: PointerEvent) {
    if (event.target instanceof Element && event.target.closest('.svelte-flow__pane') &&
      !event.target.closest('.svelte-flow__panel')) {
      lastCanvasPointer = { x: event.clientX, y: event.clientY };
    }
  }

  function canPasteCanvasSelection() {
    return !canvasLocked && !zenMode && !canvasHasOpenModal(canvasElement.ownerDocument);
  }

  async function pasteCanvasSelection(nativeText?: string) {
    if (pasteBusy || !canPasteCanvasSelection()) return;
    if (nativeText === undefined && !navigator.clipboard?.readText) {
      canvasElement.focus({ preventScroll: true });
      toastStore.push('Press Ctrl+V or Cmd+V to paste nodes.', 'info');
      return;
    }
    const pasteLab = labId;
    const sourceKey = clipboardLabKey();
    const isCurrent = () => !canvasDestroyed && pasteLab === labId && sourceKey === clipboardLabKey();
    pasteBusy = true;
    let created = 0;
    const failures: string[] = [];
    try {
      let text: string;
      try {
        text = nativeText ?? await navigator.clipboard.readText();
      } catch {
        if (isCurrent()) toastStore.push('Could not read the clipboard.', 'error');
        return;
      }
      if (!isCurrent() || !canPasteCanvasSelection()) return;
      const decoded = decodeCanvasNodes(text, sourceKey);
      if (!decoded) {
        toastStore.push('The clipboard does not contain copied nodes from this lab.', 'error');
        return;
      }

      const anchor = lastCanvasPointer
        ? screenToFlowPosition(lastCanvasPointer, { snapToGrid: true })
        : centerFlowPosition();
      const positions = prepareCanvasNodePaste(decoded, Object.values($labState.nodes).map(node => node.name), anchor);
      for (const payload of positions) {
        if (!isCurrent()) return;
        if (!canPasteCanvasSelection()) break;
        try {
          const response = await apiRequest<NodeData>(`/labs/${pasteLab}/nodes`, {
            method: 'POST', body: { ...payload }, suppressToast: true,
          });
          if (!isCurrent() || !adoptRevision(response)) break;
          labState.upsertNode(response.data.id, response.data);
          created++;
        } catch {
          failures.push(payload.name);
        }
      }

      if (!isCurrent()) return;
      if (created) {
        publishFlowState();
        dispatchCanvasChange('node-create');
      }
      if (failures.length) {
        toastStore.push(`Pasted ${created}. Could not paste ${failures.join(', ')}.`, 'error');
      } else if (created) {
        toastStore.push(`Pasted ${created} ${created === 1 ? 'node' : 'nodes'}.`, 'success');
      }
    } finally {
      pasteBusy = false;
    }
  }

  function ownsCanvasClipboardFocus(event: Event): boolean {
    const target = event.composedPath()[0] ?? event.target;
    return target === canvasElement || (
      target instanceof Element && target.matches('.svelte-flow__node') && canvasElement.contains(target)
    );
  }

  function handleCanvasCopy(event: ClipboardEvent) {
    if (!ownsCanvasClipboardFocus(event) || event.defaultPrevented || !event.clipboardData ||
      zenMode || canvasHasOpenModal(canvasElement.ownerDocument) ||
      canvasElement.ownerDocument.getSelection()?.toString() || !selectedDevices.length) return;
    event.preventDefault();
    const text = canvasCopyText();
    if (text !== null) {
      event.clipboardData.setData('text/plain', text);
      notifyCanvasCopy(selectedDevices.length);
    }
  }

  function handleCanvasPaste(event: ClipboardEvent) {
    if (!ownsCanvasClipboardFocus(event) || event.defaultPrevented || !event.clipboardData ||
      !canPasteCanvasSelection()) return;
    event.preventDefault();
    void pasteCanvasSelection(event.clipboardData.getData('text/plain'));
  }

  function handleSelectionShortcut(event: KeyboardEvent): boolean {
    if (!ownsCanvasClipboardFocus(event) || event.defaultPrevented || event.isComposing || event.altKey || event.repeat ||
      zenMode || canvasHasOpenModal(canvasElement.ownerDocument)) return false;

    if (event.shiftKey && !event.ctrlKey && !event.metaKey && event.code === 'Digit1' &&
      !canvasLocked && selectedFlowNodes.length) {
      event.preventDefault();
      event.stopPropagation();
      zoomToSelection();
      return true;
    }
    if (event.shiftKey || (!event.ctrlKey && !event.metaKey)) return false;
    const key = event.key.toLowerCase();
    if (key === 'c' && typeof navigator.clipboard?.writeText === 'function' &&
      selectedDevices.length && !canvasElement.ownerDocument.getSelection()?.toString()) {
      event.preventDefault();
      event.stopPropagation();
      void copyCanvasSelection();
      return true;
    }
    if (key === 'v' && typeof navigator.clipboard?.readText === 'function' && !canvasLocked) {
      event.preventDefault();
      event.stopPropagation();
      void pasteCanvasSelection();
      return true;
    }
    return false;
  }

  const toolbarActions: CanvasToolbarActions = {
    handleZoomIn,
    handleZoomOut,
    handleFitView,
    findNode: openNodeSearch,
    pasteNodes: () => {
      closeAddMenu();
      void pasteCanvasSelection();
    },
    toggleCanvasLock,
    backToCategories: () => {
      addMenuStep = 'kind';
      addMenuKind = null;
    },
    closeAddMenu,
    openAddKind,
    addPaletteItem,
    toggleAddMenu,
  };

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
    nodeModalLabId = get(labState).meta?.id;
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
        nodesStore.update((nodes) => projectNodeIcons(nodes, $labState, nodeCatalog, get(appearance).effectiveTheme));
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

  type CanvasNodeDrag = { targetNode?: Node | null; nodes?: Node[]; event?: Event };
  type AlignmentDrag = {
    siblings: AlignmentBox[];
    sizes: Map<string, { w: number; h: number }>;
    width: number;
    height: number;
  };

  let activeNodeDrag: Promise<void> | undefined;
  let resolveNodeDrag: (() => void) | undefined;
  let dragAlignment: AlignmentDrag | null = null;
  let alignmentGuides: AlignmentGuides | null = null;
  let dragGuideViewport: LabViewport | null = null;
  let dragPreviewPositions: ReadonlyMap<string, Node['position']> | null = null;
  let stopWatchingAlignment: (() => void) | null = null;
  let abortedNodeDrag = false;
  const draggedNodeIds = new Set<string>();

  function draggedNodes(detail: CanvasNodeDrag | undefined): Node[] {
    if (detail?.nodes?.length) return detail.nodes;
    return detail?.targetNode ? [detail.targetNode] : [];
  }

  function beginNodeDrag(event: CustomEvent<CanvasNodeDrag>) {
    releaseHeldNudges();
    closeNodeSearch(false);
    abortedNodeDrag = false;
    activeNodeDrag ??= new Promise<void>((resolve) => { resolveNodeDrag = resolve; });
    if (canvasLocked || getDragLinkSnapshot().state !== 'idle') return;

    const moved = new Set(draggedNodes(event.detail).map(node => node.id));
    for (const id of moved) draggedNodeIds.add(id);
    if (!moved.size) return;
    const geometry = projectionGeometry();
    const siblings: AlignmentBox[] = [];
    const sizes = new Map<string, { w: number; h: number }>();
    for (const node of get(nodesStore)) {
      const decoded = decodeId(node.id);
      if (!decoded) continue;
      const box = decoded.type === 'node'
        ? canvasProjection.nodeBox(geometry, decoded.id)
        : canvasProjection.networkBox(geometry, decoded.id);
      if (!box) continue;
      if (moved.has(node.id)) sizes.set(node.id, { w: box.w, h: box.h });
      else siblings.push({ id: node.id, ...box });
    }
    dragAlignment = { siblings, sizes, width: canvasElement.clientWidth, height: canvasElement.clientHeight };
    stopWatchingAlignment?.();
    stopWatchingAlignment = flowViewport.subscribe(handleAlignmentViewportMove);
  }

  function guidesForDrag(nodes: readonly Node[], viewport: LabViewport): AlignmentGuides | null {
    if (!dragAlignment || canvasLocked || getDragLinkSnapshot().state !== 'idle') return null;
    const { sizes, siblings, width, height } = dragAlignment;
    const boxes = nodes.flatMap(node => {
      const size = sizes.get(node.id);
      return size ? [{ ...node.position, id: node.id, ...size }] : [];
    });
    if (!boxes.length) return null;
    const left = Math.min(...boxes.map(box => box.x));
    const top = Math.min(...boxes.map(box => box.y));
    const right = Math.max(...boxes.map(box => box.x + box.w));
    const bottom = Math.max(...boxes.map(box => box.y + box.h));
    const { x, y, zoom } = viewport;
    const center = { x: (width / 2 - x) / zoom, y: (height / 2 - y) / zoom };
    return computeGuides({ id: boxes[0].id, x: left, y: top, w: right - left, h: bottom - top }, siblings, zoom, 6, center);
  }

  function handleNodeDrag(event: CustomEvent<CanvasNodeDrag>) {
    const moved = draggedNodes(event.detail);
    dragPreviewPositions = null;
    for (const node of moved) draggedNodeIds.add(node.id);
    const viewport = getViewport();
    const guides = guidesForDrag(moved, viewport);
    alignmentGuides = guides && (guides.xLines.length || guides.yLines.length) ? guides : null;
    dragGuideViewport = alignmentGuides ? viewport : null;
    if (!alignmentGuides) return;
    const delta = resolveSnapDelta(alignmentGuides);
    if (delta.x === 0 && delta.y === 0) return;
    // Flow has just published raw pointer positions. Offset that preview
    // by the same amount for every moved card and leave persisted state alone.
    dragPreviewPositions = new Map(moved.map(node => [node.id, node.position]));
    applyDragPreview(dragPreviewPositions, delta);
  }

  function applyDragPreview(positions: ReadonlyMap<string, Node['position']>, delta: { x: number; y: number }) {
    nodesStore.update(nodes => nodes.map(node => {
      const position = positions.get(node.id);
      return position ? { ...node, position: { x: position.x + delta.x, y: position.y + delta.y } } : node;
    }));
  }

  function sameGuideViewport(viewport: LabViewport): boolean {
    return dragGuideViewport !== null && viewport.x === dragGuideViewport.x &&
      viewport.y === dragGuideViewport.y && viewport.zoom === dragGuideViewport.zoom;
  }

  function handleAlignmentViewportMove(viewport: LabViewport) {
    // Flow auto-pan can publish new pointer positions without a drag event.
    // The next pointer event can show a fresh guide. Until then use the raw
    // position on drop instead of snapping to a guide the user cannot see.
    if (dragGuideViewport && !sameGuideViewport(viewport)) {
      dragGuideViewport = null;
      alignmentGuides = null;
      if (dragPreviewPositions) applyDragPreview(dragPreviewPositions, { x: 0, y: 0 });
      dragPreviewPositions = null;
    }
  }

  function finishNodeDrag() {
    // Flow mutates its user node objects during a drag. Rebuild moved
    // entries from authored state even when a snapped drop is a no-op.
    canvasProjection.forgetMovedNodes(draggedNodeIds);
    draggedNodeIds.clear();
    stopWatchingAlignment?.();
    stopWatchingAlignment = null;
    dragPreviewPositions = null;
    dragAlignment = null;
    alignmentGuides = null;
    dragGuideViewport = null;
    activeNodeDrag = undefined;
    resolveNodeDrag?.();
    resolveNodeDrag = undefined;
  }

  function recoverCancelledNodeDrag() {
    const gesture = activeNodeDrag;
    if (!gesture) return;
    // Flow handles a normal release first. If its touch gesture was
    // aborted, there is no drag-stop callback and no position to save.
    queueMicrotask(() => {
      if (activeNodeDrag !== gesture) return;
      abortedNodeDrag = true;
      finishNodeDrag();
      publishFlowState();
    });
  }

  function handleCanvasTouchEnd(event: TouchEvent) {
    if (event.touches.length === 0) recoverCancelledNodeDrag();
  }

  export async function waitForNodeDrag() {
    while (activeNodeDrag) await activeNodeDrag;
  }

  function handleNodeDragStop(event: CustomEvent<CanvasNodeDrag>) {
    const moved = draggedNodes(event.detail);
    for (const node of moved) draggedNodeIds.add(node.id);
    const pointerEvent = event.detail?.event;
    if (abortedNodeDrag || pointerEvent?.type === 'touchcancel' || pointerEvent?.type === 'pointercancel') {
      abortedNodeDrag = false;
      finishNodeDrag();
      publishFlowState();
      return;
    }
    const viewport = dragGuideViewport && getViewport();
    const guides = viewport && sameGuideViewport(viewport) ? guidesForDrag(moved, viewport) : null;
    const delta = guides ? resolveSnapDelta(guides) : { x: 0, y: 0 };
    finishNodeDrag();

    const gesture = { order: ++moveSequence, stoppedAt: Date.now() };
    let needsPreviewCorrection = false;
    for (const node of moved) {
      if (!decodeId(node.id)) continue;
      const x = Math.round(node.position.x + delta.x);
      const y = Math.round(node.position.y + delta.y);
      if (x !== node.position.x || y !== node.position.y) needsPreviewCorrection = true;
      adoptCanvasPosition(node.id, { x, y }, gesture);
    }
    if (needsPreviewCorrection) publishFlowState();
  }

  function adoptCanvasPosition(id: string, position: { x: number; y: number }, gesture: MoveGesture) {
    const decoded = decodeId(id);
    if (!decoded) return;

    const left = Math.round(position.x);
    const top = Math.round(position.y);
    // The layout debouncer retains the pending positions across snapshots
    // and sends one revision-guarded batch after the gesture settles.
    if (!labState.applyDragStop(decoded.type, decoded.id, left, top)) return;
    pendingMoves.set(`${decoded.type}:${decoded.id}`, gesture);
    if (decoded.type === 'node') layoutDebouncer.pushNodePosition(decoded.id, left, top);
    else layoutDebouncer.pushNetworkPosition(decoded.id, left, top);
  }

  const heldNudgeKeys = new Set<string>();
  let nudgeGestureOrder = 0;

  function releaseHeldNudges() {
    if (heldNudgeKeys.size === 0) return;
    heldNudgeKeys.clear();
    layoutDebouncer.setTimerPaused(false);
  }

  function handleWindowKeyUp(event: KeyboardEvent) {
    if (heldNudgeKeys.delete(event.key) && heldNudgeKeys.size === 0) {
      layoutDebouncer.setTimerPaused(false);
    }
  }

  function handleCanvasNudge(event: KeyboardEvent): boolean {
    const delta = canvasNudgeDelta(event);
    if (
      !delta || canvasLocked || zenMode || nodeSearchOpen || activeNodeDrag ||
      getDragLinkSnapshot().state !== 'idle' || canvasHasOpenModal(document) ||
      event.defaultPrevented || isCanvasEditingTarget(event.composedPath()[0] ?? event.target) ||
      isCanvasEditingTarget(document.activeElement)
    ) return false;

    const selected = get(nodesStore).filter(node => node.selected && node.draggable !== false);
    if (selected.length === 0) return false;
    event.preventDefault();
    event.stopPropagation();
    // The first OS repeat can take longer than the 500 ms write debounce.
    // Buffer positions during the hold and start the write timer on release.
    if (heldNudgeKeys.size === 0) {
      nudgeGestureOrder = ++moveSequence;
      layoutDebouncer.setTimerPaused(true);
    }
    heldNudgeKeys.add(event.key);
    const gesture = { order: nudgeGestureOrder, stoppedAt: Date.now() };
    for (const node of selected) {
      adoptCanvasPosition(node.id, {
        x: node.position.x + delta.x,
        y: node.position.y + delta.y,
      }, gesture);
    }
    return true;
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

    const edge = canvasProjection.buildFlowEdges(projectionGeometry(), reconciliationSnapshot()).find((entry) => entry.id === edgeId);
    const implicitLinkIds = (edge?.data as { implicit_bridge_link_ids?: unknown } | undefined)
      ?.implicit_bridge_link_ids;
    if (!Array.isArray(implicitLinkIds)) return [];

    const ids = new Set(implicitLinkIds.map((id) => String(id)));
    return $labState.links
      .map((entry, index) => (entry?.id && ids.has(String(entry.id)) ? index : -1))
      .filter((index) => index >= 0);
  }

  const { deleteLink, setLinkStyle, confirmLink } = createCanvasLinkMutations({
    readState: () => $labState,
    getLabId: () => labId,
    isCurrentLab: () => !canvasDestroyed && $labState.labId === labId,
    getLinkIndexesForEdge,
    saveLinkAppearance,
    adoptRevision,
    recalculateNetworks,
    publishFlowState,
    requestSnapshot: () => dispatch('snapshot-needed'),
    dispatchCanvasChange,
    clearDragSourceAnchor: () => { dragLinkSourceAnchor = null; },
  });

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
  async function runIolSnapshot(node: NodeData) {
    const { id: nodeId } = node;
    if (!isEligibleForIolSnapshot(node)) return;
    const active = beginNodeAction(nodeId);
    if (!active) return;
    const { labId: actionLabId, isCurrent: actionIsCurrent, finish } = active;

    iolSnapshotPending = { ...iolSnapshotPending, [nodeId]: true };
    try {
      const response = await apiRequest(nvramSnapshotPath(actionLabId, nodeId, node), { method: 'POST' });
      if (actionIsCurrent()) toastStore.push(response.message || 'Snapshot saved.', 'success');
    } catch (_error) {
      // apiRequest already surfaced a toast; nothing else to do here.
    } finally {
      if (finish()) {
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
    action: CanvasNodeMenuAction,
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
   * Both Flow delete keys feed the same confirmation. Return false so
   * Flow leaves its stores alone until Nova VE performs the confirmed write.
   */
  async function handleBeforeDelete(
    { nodes, edges = [] }: { nodes: Node[]; edges: Edge[] },
    includeFocusedEdge = true
  ): Promise<boolean> {
    if (
      canvasLocked ||
      zenMode ||
      nodeDeleteBusy ||
      linkDeleteBusy ||
      keyboardLinkDeletes.length > 0 ||
      nodeDeleteConfirm ||
      nodeWipeConfirm ||
      nodePurgeConfirm ||
      nodeModalOpen ||
      networkModalOpen ||
      (typeof document !== 'undefined' &&
        (canvasHasOpenModal(document) || isCanvasEditingTarget(document.activeElement)))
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

    // Flow includes incident edges in this callback. Deleting the node
    // already removes those links, so only confirm independent selections.
    const nodeIds = new Set(targets.map(target => `node${target.id}`));
    const focusedEdgeId = !includeFocusedEdge || typeof document === 'undefined' ? null
      : document.activeElement?.closest('[data-link-edge-focus]')?.getAttribute('data-link-edge-focus');
    const focusedEdge = focusedEdgeId === null || focusedEdgeId === undefined
      ? undefined
      : get(edgesStore).find(edge => edge.id === focusedEdgeId);
    const candidates = edges.filter(edge => edge.selected || edge.id === selectedEdgeId);
    if (focusedEdge && !candidates.some(edge => edge.id === focusedEdge.id)) candidates.push(focusedEdge);
    const selectedLinks = candidates.filter(edge => edge.deletable !== false &&
      !nodeIds.has(edge.source) && !nodeIds.has(edge.target));
    if (targets.length || selectedLinks.length) {
      targets.sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }) || a.id - b.id);
      closeMenu();
      closeAddMenu();
      nodeDeleteConfirm = targets.length ? targets : null;
      keyboardLinkDeletes = selectedLinks.map(edge => ({
        id: edge.id,
        name: edgeAccessibleName(edgeEndpoints(edge, $labState)),
      }));
    }

    return false;
  }

  function cancelCanvasDeletion() {
    nodeDeleteConfirm = null;
    keyboardLinkDeletes = [];
  }

  async function confirmCanvasDeletion() {
    if (nodeDeleteBusy || linkDeleteBusy) return;
    const actionLab = labId;
    if (nodeDeleteConfirm && !(await confirmNodeDelete())) {
      if (!nodeDeleteConfirm) keyboardLinkDeletes = [];
      return;
    }

    const links = keyboardLinkDeletes;
    if (!links.length || canvasDestroyed || actionLab !== labId) return;
    linkDeleteBusy = true;
    try {
      for (const link of links) {
        if (canvasDestroyed || actionLab !== labId) return;
        await deleteLink(link.id);
        if (selectedEdgeId === link.id) selectedEdgeId = null;
      }
      keyboardLinkDeletes = [];
    } finally {
      linkDeleteBusy = false;
    }
  }

  const {
    confirmNodeDelete, confirmNodeWipe, confirmNodePurge, handleConfigRestored,
    handleNvramRestored, handleNvramCaptured, handleNodeModalSubmit,
  } = createCanvasNodeMutations({
    readState: () => $labState,
    getLabId: () => labId,
    isCanvasDestroyed: () => canvasDestroyed,
    saveCanvasNode,
    adoptRevision,
    recalculateNetworks,
    publishFlowState,
    dispatchCanvasChange,
    runNodeLifecycle,
    deleteDialog: {
      read: () => ({ target: nodeDeleteConfirm, busy: nodeDeleteBusy }),
      setTarget: (target) => { nodeDeleteConfirm = target; },
      setBusy: (busy) => {
        nodeDeleteStopping = false;
        nodeDeleteBusy = busy;
      },
      setProgress: (progress) => { nodeDeleteProgress = progress; },
      stopRequested: () => nodeDeleteStopping,
    },
    wipeDialog: {
      read: () => ({ target: nodeWipeConfirm, busy: nodeWipeBusy }),
      setTarget: (target) => { nodeWipeConfirm = target; },
      setBusy: (busy) => { nodeWipeBusy = busy; },
    },
    purgeDialog: {
      read: () => ({ target: nodePurgeConfirm, busy: nodePurgeBusy }),
      setTarget: (target) => { nodePurgeConfirm = target; },
      setBusy: (busy) => { nodePurgeBusy = busy; },
    },
    nodeModal: {
      getAnchor: () => nodeCreateAnchor,
      setSubmitting: (submitting) => { nodeModalSubmitting = submitting; },
      close: () => {
        nodeModalOpen = false;
        nodeModalNode = null;
      },
    },
  });

  function handleEditNode(targetId: string) {
    openEditNodeModal(targetId);
  }

  // #767 — a reviewed config restore rewrote the node's stopped disk behind
  // the dialog. Re-read the node so the canvas adopts the server's current
  // runtime/disk-derived state instead of keeping pre-restore data.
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

  const { changeNetworkSharing, deleteNetwork, createNetworkAt, saveNetworkEdit, toggleNetworkDhcp } =
    createCanvasNetworkMutations({
      readState: () => $labState,
      getLabId: () => labId,
      adoptRevision,
      publishFlowState,
      dispatchCanvasChange,
    });

  async function handleNetworkSharing(targetId: string, shared: boolean) {
    closeMenu();
    const decoded = decodeId(targetId);
    if (!decoded || decoded.type !== 'network') return;
    return changeNetworkSharing(decoded.id, shared);
  }

  async function handleNetworkDelete(targetId: string) {
    closeMenu();
    const decoded = decodeId(targetId);
    if (!decoded || decoded.type !== 'network') return;
    return deleteNetwork(decoded.id);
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
      await saveNetworkEdit(editingNetwork, event.detail, {
        start: () => {
          networkSaving = true;
          networkSaveError = null;
        },
        saved: onNetworkModalCancel,
        error: showNetworkError,
        finish: () => { networkSaving = false; },
      });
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
    return toggleNetworkDhcp(id, before, enable, () => {
      const { [id]: _done, ...rest } = dhcpPending;
      dhcpPending = rest;
      if (menu?.targetType === 'network' && decodeId(menu.targetId)?.id === id) closeMenu();
    });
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

  const menuActions: CanvasMenuActions = {
    close: closeMenu,
    keyDown: handleMenuKeyDown,
    addNodeHere: () => {
      if (paneMenuPosition) openCreateNodeModalAt(paneMenuPosition);
    },
    addNetworkHere: (item) => {
      if (paneMenuPosition) addPaletteItemAt(item, paneMenuPosition);
    },
    focus: setExplicitFocus,
    nodeInfo: handleNodeInfo,
    editNode: handleEditNode,
    nodeAction: handleNodeAction,
    configBackups: (node) => {
      configBackupsNode = node;
      closeMenu();
    },
    networkInfo: handleNetworkInfo,
    configureNetwork: handleNetworkConfigure,
    dhcp: handleDhcpToggle,
    shareNetwork: handleNetworkSharing,
    deleteNetwork: handleNetworkDelete,
    inspectLink: (id, section) => openLinkInspector(id, section, menuReturnFocus ?? edgeFocusElement(id)),
    linkStyle: setLinkStyle,
    deleteLink: (id) => {
      if (id) deleteLink(id);
      selectedEdgeId = null;
      closeMenu();
    },
  };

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

  function handleWindowMouseMove(event: MouseEvent) {
    if (!zenMode) moveCanvasLinkDrag(event);
  }

  function handleWindowMouseUp(event: MouseEvent) {
    if (!zenMode) releaseCanvasLinkDrag(event);
  }

  let inspectorComponent: { handleKeyDown(event: KeyboardEvent): void } | undefined;

  function consumeEscape(event: KeyboardEvent) {
    event.preventDefault();
    event.stopImmediatePropagation();
  }

  function handleWindowKeyDown(event: KeyboardEvent) {
    if (zenMode || event.key !== 'Escape' || event.isComposing || event.defaultPrevented) return;
    const target = event.composedPath()[0] ?? event.target;
    if (isCanvasEditingTarget(target)) return;

    const active = document.activeElement;
    const inCanvas = active === document.body || (active && (
      canvasElement.contains(active) || active.closest('[data-canvas-info-panel]')
    ));
    if (!inCanvas) return;

    // An active wire gesture takes priority before its confirmation opens.
    const drag = getDragLinkSnapshot().state;
    if (drag !== 'idle' && drag !== 'confirming' && cancelCanvasLinkDrag()) {
      dragLinkSourceAnchor = null;
      consumeEscape(event);
      return;
    }
    // Search owns Escape while its field or close control has focus.
    if (nodeSearchOpen) return;

    // Dismiss one layer in order: port tooltip, info panel, link inspector,
    // confirmation, menus, then the canvas selection.
    if (selectedPortInfo) {
      closePortInfo();
    } else if ($infoPanels.length) {
      const top = $infoPanels.reduce((front, panel) => panel.zIndex > front.zIndex ? panel : front);
      infoPanels.close(top.id);
      if (active?.closest('[data-canvas-info-panel]')) canvasElement.focus({ preventScroll: true });
    } else if (linkInspector && inspectorComponent) {
      inspectorComponent.handleKeyDown(event);
    } else if (canvasHasOpenModal(document)) {
      return;
    } else if (menu) {
      handleMenuKeyDown(event);
    } else if (addMenuStep !== 'closed') {
      closeAddMenu();
    } else if (focusedId || selectedEdgeId ||
      get(nodesStore).some(node => node.selected) || get(edgesStore).some(edge => edge.selected)) {
      focusedId = null;
      selectedEdgeId = null;
      nodesStore.update(nodes => nodes.map(node => node.selected ? { ...node, selected: false } : node));
      edgesStore.update(edges => edges.map(edge => edge.selected ? { ...edge, selected: false } : edge));
      publishFlowState();
    } else {
      return;
    }

    consumeEscape(event);
  }

  function handleLinkConfirm(event: CustomEvent<CanvasLinkConfirmationDetail>) {
    return confirmLink(event.detail);
  }

  function handleLinkConfirmCancel() {
    dragLinkStore.cancel();
    dragLinkSourceAnchor = null;
  }

  let labWsStores: LabWsStores | null = null;

  onMount(() => {
    const flush = () => { void layoutDebouncer.flush(); };
    if (typeof window === 'undefined') return flush;
    return mountCanvasConnections(window, {
      labId,
      handleWindowMouseMove,
      handleWindowMouseUp,
      handleWindowKeyDown,
      handleWindowKeyUp,
      handleWindowBlur: releaseHeldNudges,
      handleBeforeUnload: handleBeforeUnloadFlush,
      flush,
      connectStores: (stores) => { labWsStores = stores; },
      requestSnapshot: () => dispatch('snapshot-needed'),
      refreshCatalog: () => catalogLoader?.refresh(),
      publishFlowState,
      handleLinkChange: (event) => dispatch('link-change', event),
      handleNodeRuntimeEvent,
      isDestroyed: () => canvasDestroyed,
      assignHostNames: (names) => { hostNames = names; },
    });
  });

  onDestroy(() => {
    canvasDestroyed = true;
    history.clear();
    resetNodeSearch();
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

</script>

<svelte:window
  on:touchend|capture={handleCanvasTouchEnd}
  on:touchcancel|capture={recoverCancelledNodeDrag}
  on:pointercancel|capture={recoverCancelledNodeDrag}
/>

<!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions (The canvas is a keyboard stop for its editor shortcuts.) -->
<div
  bind:this={canvasElement}
  role="region"
  aria-label="Topology canvas"
  tabindex="0"
  data-testid="topology-canvas"
  class="canvas-keyboard-surface relative h-full w-full flex-1 focus:outline-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-[color:var(--accent-ring)]"
  class:zen-mode={zenMode}
  class:canvas-morphing={$isMorphing}
  on:keydown={handleCanvasKeyDown}
  on:copy={handleCanvasCopy}
  on:paste={handleCanvasPaste}
  on:pointermove={trackCanvasPointer}
>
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
    deleteKey={canvasLocked || zenMode ? null : ['Backspace', 'Delete']}
    onbeforedelete={handleBeforeDelete}
    autoPanOnConnect={!canvasLocked}
    autoPanOnNodeDrag={!canvasLocked}
    {defaultEdgeOptions}
    {proOptions}
    on:nodedragstart={beginNodeDrag}
    on:nodedrag={handleNodeDrag}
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
        hoverFocus.enter(event.detail.node.id);
      }
    }}
    on:nodemouseleave={() => {
      hoverFocus.leave();
    }}
    on:paneclick={() => {
      selectedEdgeId = null;
      closeMenu();
      closeAddMenu();
      closeNodeSearch(false);
      canvasElement.focus({ preventScroll: true });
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
    <Background patternColor="var(--canvas-grid)" gap={CANVAS_GRID_STEP} />
    <AnnotationLayer notes={$labState.meta?.annotations ?? []} />
    {#if alignmentGuides && !canvasLocked}<CanvasAlignmentGuides guides={alignmentGuides} />{/if}
    <CanvasMinimap />

    <CanvasWorkspacePanels
      focused={Boolean(focusedId)}
      {labHasClusterNodes}
      showHostBadges={$canvasPrefs.showHostBadges}
      {consoleSelectorWindows}
      {consoleMinimizedWindows}
      labNodeAction={$labNodeAction}
      labNodeFailures={$labNodeFailures}
      {canStartLabNodes}
      {canStopLabNodes}
      exitFocus={() => setExplicitFocus(null)}
      toggleHostBadges={() => canvasPrefs.toggleHostBadges()}
      consoleAction={(action, tabId) => dispatch(action, { tabId })}
      {runLabNodeAction}
      {dismissLabNodeFailures}
      {cancelSelectedRun}
      {retryFailedLabNode}
    />

    <CanvasToolbar {canvasLocked} {addMenuStep} {networkPaletteItems} actions={toolbarActions}
      historyState={zenMode ? null : visibleHistory} onHistoryTravel={travelHistoryFromControl} />
    {#if selectedFlowNodes.length && !zenMode && !nodeSearchOpen && addMenuStep === 'closed'}
      <CanvasSelectionActions
        count={selectedFlowNodes.length}
        nodeCount={selectedDevices.length}
        locked={canvasLocked}
        canStart={!$labNodeAction && selectedDevices.some(node => isEligibleForLabAction(node, 'start'))}
        canStop={!$labNodeAction && selectedDevices.some(node => isEligibleForLabAction(node, 'stop'))}
        onLifecycle={requestSelectedLifecycle}
        onDelete={requestSelectedDelete}
        onZoom={zoomToSelection}
        onCopy={() => void copyCanvasSelection()}
      />
    {/if}
  </SvelteFlow>

  {#if bulkSelectionConfirm}
    <DeleteConfirmDialog
      title={bulkSelectionConfirm.action === 'start' ? 'Start selected nodes?' : 'Stop selected nodes?'}
      message="Only the listed nodes will be affected."
      items={bulkSelectionConfirm.targets.map(target => target.name)}
      confirmLabel={bulkSelectionConfirm.action === 'start' ? 'Start nodes' : 'Stop nodes'}
      destructive={false}
      testId="selection-lifecycle-confirm"
      on:confirm={confirmSelectedLifecycle}
      on:cancel={() => { bulkSelectionConfirm = null; }}
    />
  {/if}

  {#if nodeSearchOpen}
    <CanvasNodeSearch
      nodes={Object.values($labState.nodes)}
      templates={nodeCatalog?.templates ?? []}
      close={() => closeNodeSearch()}
      locate={(nodeId) => void locateNode(nodeId)}
    />
  {/if}

  {#if !zenMode && selectedEdgeId}
    <div class="absolute bottom-[4.5rem] left-[4.25rem] z-20 rounded-xl border border-gray-700 bg-gray-900/95 p-3 text-xs text-gray-200 shadow-lg shadow-black/20 backdrop-blur">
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
    <CanvasContextMenu
      {menu}
      {menuNode}
      {menuNetwork}
      {networkPaletteItems}
      {iolSnapshotPending}
      {iolExportPending}
      {dhcpPending}
      {nodePurgeBusy}
      canCaptureSnapshot={menuNode ? isEligibleForIolSnapshot(menuNode) : false}
      hasSnapshots={menuNode ? supportsIolSnapshots(menuNode) : false}
      hasConfigBackups={menuNode ? supportsConfigBackups(menuNode) : false}
      actions={menuActions}
      historyState={zenMode || canvasLocked ? null : visibleHistory}
      onHistoryTravel={travelHistoryFromControl}
    />
  {/if}

  {#if !zenMode && linkInspector && inspectorEdge}
    {#key linkInspector.key}
      <LinkInspector
        bind:this={inspectorComponent}
        labPath={labId}
        edge={inspectorEdge}
        readOnly={canvasLocked}
        readOnlyReason="The canvas is locked. Unlock it with the lock control to change link settings."
        initialSection={linkInspector.section}
        returnFocusTo={linkInspector.returnFocus}
        onClose={closeLinkInspector}
        onSaveAppearance={saveLinkAppearance}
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
  <CanvasNodeDialogs
    {labId}
    {nodeDeleteConfirm}
    linkDeleteConfirm={keyboardLinkDeletes.map(link => link.name)}
    {linkDeleteBusy}
    {nodeWipeConfirm}
    {nodePurgeConfirm}
    {nodeDeleteBusy}
    {nodeDeleteProgress}
    {nodeDeleteStopping}
    {nodeWipeBusy}
    {nodePurgeBusy}
    {configBackupsNode}
    {nvramRecoveryNode}
    actions={{
      confirmNodeDelete: confirmCanvasDeletion,
      cancelNodeDelete: cancelCanvasDeletion,
      stopNodeDelete: () => { nodeDeleteStopping = true; },
      confirmNodeWipe,
      cancelNodeWipe: () => { nodeWipeConfirm = null; },
      confirmNodePurge,
      cancelNodePurge: () => { nodePurgeConfirm = null; },
      closeConfigBackups: () => { configBackupsNode = null; },
      handleConfigRestored,
      closeNvramRecovery: () => { nvramRecoveryNode = null; },
      handleNvramCaptured,
      handleNvramRestored,
    }}
  />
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
  .canvas-keyboard-surface :global(button:focus-visible) {
    outline: 2px solid var(--accent-ring);
    outline-offset: 2px;
  }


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

  :global(.svelte-flow__node.nv-focus-dimmed:has(.nb-card[data-node-locate-pulse])) {
    opacity: 1;
  }

  :global(.svelte-flow__node .nb-card[data-node-locate-pulse]) {
    border-color: var(--accent-ring);
    animation: nv-node-locate 620ms ease-in-out 2;
  }

  :global(.svelte-flow__node .nb-card[data-node-locate-pulse='again']) {
    animation-name: nv-node-locate-again;
  }

  :global {
    @keyframes nv-node-locate {
      50% { border-color: var(--focus-pulse-soft); }
    }
    @keyframes nv-node-locate-again {
      50% { border-color: var(--focus-pulse-soft); }
    }
  }

  @media (prefers-reduced-motion: reduce) {
    :global(.svelte-flow__node .nb-card[data-node-locate-pulse]) {
      animation: none;
    }
  }
</style>
