<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { appearance } from '$lib/stores/appearance';
  import { resolveConsoleColors } from '$lib/services/consoleColors';
  import { clampToViewport, effectiveMin, type ConsoleBounds as ConsoleBoundsShape } from '$lib/services/consoleBounds';
  import { onDestroy, onMount, tick } from 'svelte';
  import { page } from '$app/stores';
  import { goto } from '$app/navigation';
  import {
    Activity,
    ChevronDown,
    ChevronRight,
    ChevronUp,
    ChevronsLeft,
    ChevronsRight,
    Cpu,
    ExternalLink,
    HardDrive,
    ListChecks,
    ListVideo,
    MemoryStick,
    Monitor,
    Network as NetworkIcon,
    RefreshCw,
    Server,
    Sparkles
  } from 'lucide-svelte';
  import { authStore } from '$lib/stores/auth';
  import { apiGetData, apiRequest, ApiError } from '$lib/api';
  import { formatDiskBytes } from '$lib/services/formatBytes';
  import { createLabRefreshQueue } from '$lib/services/labRefreshQueue';
  import { toastStore } from '$lib/stores/toasts';
  import {
    buildExternalConsoleUrl,
    externalConsoleStore,
    openExternalBrowserUrl,
    preopenExternalBrowserTab,
  } from '$lib/stores/externalConsole';
  import { newAttachmentNonce } from '$lib/services/consoleSnippets';
  import { isSnippetConsole } from '$lib/services/consoleSnippetUi';
  import { SvelteFlowProvider } from '@xyflow/svelte';
  import TopologyCanvas from '$lib/components/canvas/TopologyCanvas.svelte';
  // #438: the opt-in lab assistant and its canvas preview.
  import LabAssistant from '$lib/components/labs/LabAssistant.svelte';
  import LabAssistantOverlay from '$lib/components/labs/LabAssistantOverlay.svelte';
  import {
    ASK_OUTPUT_TEXT,
    SUMMARIZE_RECORDING_TEXT,
    askOutputBlockedReason,
    summarizeBlockedReason,
    loadLabAssistantStatus,
    type AssistantPlan,
    type AssistantRequest,
    type AssistantStatus
  } from '$lib/services/labAssistant';
  import RecordingsPanel from '$lib/components/canvas/RecordingsPanel.svelte';
  import AskAssistantButton from '$lib/components/canvas/AskAssistantButton.svelte';
  import RecordButton from '$lib/components/canvas/RecordButton.svelte';
  import SnippetRunButton from '$lib/components/canvas/SnippetRunButton.svelte';
  import SnippetRunner from '$lib/components/canvas/SnippetRunner.svelte';
  import SnippetRunsPanel from '$lib/components/canvas/SnippetRunsPanel.svelte';
  import LabSnippetsPanel from '$lib/components/canvas/LabSnippetsPanel.svelte';
  import InfoPanelStack from '$lib/components/canvas/InfoPanelStack.svelte';
  import { infoPanels } from '$lib/stores/infoPanels';
  import type {
    FolderListing,
    LabListItem,
    LabMeta,
    Link,
    NetworkData,
    NodeData,
    TopologyLink
  } from '$lib/types';
  import { consoleLeaseKey, consoleLeases, type LinkChangeEvent } from '$lib/stores/labWs';
  import ConsoleLeaseBanner from '$lib/components/labs/ConsoleLeaseBanner.svelte';
  // #245: labState is the single owner of lab editor state. The page holds
  // no independent nodes/networks/topology/links/defaults copies — it reads
  // $labState and writes through the store mutators.
  import { labState } from '$lib/stores/labState';
  import { labEditorTitle } from '$lib/components/shell/pageTitle';
  import { createConsoleSessionTracker, type ConsoleSession } from '$lib/services/consoleSessions';

  let labId = '';
  let rootLabs: LabListItem[] = [];
  let loading = true;
  let error = '';
  let legacyNodes: { node_id: number; name: string }[] = [];
  let legacyInspectionUnavailable: { node_id: number; name: string }[] = [];
  let reconcileRequest = 0;
  let zenMode = false;
  let recordingsTarget: { nodeId: number | null; nodeName?: string } | null = null;
  // #429 — the lab's snippet run history (all nodes, one node, or opened on a run)…
  let snippetRunsTarget: { nodeId: number | null; nodeName?: string; runId?: string } | null = null;
  // …and the console tab the snippet runner is open on. Keyed by tab so the
  // runner always follows that tab's current console attachment.
  let snippetRunnerTabId: number | null = null;
  let labSnippetsOpen = false;
  let initialSnippetId: string | null = null;
  let snippetRunnerSequence = 0;
  type ConsoleBounds = ConsoleBoundsShape;
  type FloatingWindowState = ConsoleBounds & {
    maximized: boolean;
    minimized: boolean;
    openingOffset: number;
  };
  type FloatingCorner = 'left' | 'right';
  type ConsoleResize = {
    pointerId: number;
    startX: number;
    startY: number;
    bounds: ConsoleBounds;
  } & ({ windowId: null } | { windowId: number; corner: FloatingCorner });
  type ConsoleTab = {
    id: number;
    nodeId: number;
    nodeName: string;
    // #268 — which declared console session this tab shows; a node with a
    // secondary console can have one tab per mode.
    mode: 'primary' | 'second';
    src: string;
    requestId: number;
    focusGuard: { previous: HTMLElement | null } | null;
    // #429 — per-launch nonce of the built-in console behind this tab. The
    // HTML5 endpoint hands it to the relay session it creates and the snippet
    // runner sends it back, so a run targets this tab's console and never
    // another window's session for the same node. New on every reload.
    attachment: string;
    floating: FloatingWindowState;
  };
  type ConsoleMode = 'tabbed' | 'floating';
  // #269: advertised external console endpoint (host:port only — the browser
  // hands the scheme URL to the OS protocol handler, credentials never ride along).
  type ExternalConsoleInfo = {
    mode: string;
    scheme: string;
    host: string;
    port: number;
    console: string;
  };
  // #245: 'changed' events are action notifications only — lab state lives
  // in the labState store, so no state payloads ride along anymore.
  type CanvasChangeDetail = {
    reason: string;
    nodeId?: number;
    node?: NodeData;
  };
  type ConsoleWorkspaceState = ConsoleBounds & {
    tabs: ConsoleTab[];
    activeTabId: number | null;
    maximized: boolean;
    minimized: boolean;
    restoreBounds: ConsoleBounds | null;
    mode: ConsoleMode;
    zStack: number[];
  };

  // Roboto Mono at 10pt in Guacamole renders cells of ~9px × 18px. Reserve
  // enough room for 80 cols × 24 rows plus the floating window header.
  const CONSOLE_MIN_WIDTH = 760;
  const CONSOLE_MIN_HEIGHT = 504;
  const FLOATING_MIN_WIDTH = 320;
  const FLOATING_MIN_HEIGHT = 240;
  const FLOATING_CORNERS = ['left', 'right'] as const;
  const CONSOLE_CANVAS_INSET = 16;
  const CONSOLE_MODE_COOKIE = 'novaVeConsoleMode';
  const preferredLabPath = '/alpine-docker-demo.json';

  function readConsoleModeCookie(): ConsoleMode {
    if (typeof document === 'undefined') return 'tabbed';
    const match = document.cookie
      .split('; ')
      .find((entry) => entry.startsWith(`${CONSOLE_MODE_COOKIE}=`));
    const value = match?.split('=')[1];
    return value === 'floating' ? 'floating' : 'tabbed';
  }

  function writeConsoleModeCookie(mode: ConsoleMode) {
    if (typeof document === 'undefined') return;
    const oneYear = 60 * 60 * 24 * 365;
    document.cookie = `${CONSOLE_MODE_COOKIE}=${mode}; path=/; max-age=${oneYear}; SameSite=Lax`;
  }

  let consoleWorkspace: ConsoleWorkspaceState | null = null;
  let consoleMode: ConsoleMode = 'tabbed';
  let activeConsoleTabState: ConsoleTab | null = null;
  let consoleTabCounter = 0;
  let canvasContainerEl: HTMLDivElement | null = null;
  // Bound to <TopologyCanvas bind:this> so reload paths can flush pending
  // layout saves before GETting lab state (otherwise the GET races the
  // 500ms debounced PUT and returns pre-edit positions).
  let canvasRef: TopologyCanvas | null = null;
  let lastLoadedRoute = '';
  let dragState:
    | { startX: number; startY: number; originX: number; originY: number; windowId: number | null }
    | null = null;
  let resizeState: ConsoleResize | null = null;
  let routeEpoch = 0;
  let labRefreshQueue: ReturnType<typeof createLabRefreshQueue> | undefined;
  let refreshFailureReported = false;
  // #438: the lab assistant stays hidden until the server reports it enabled.
  let assistantStatus: AssistantStatus | null = null;
  let assistantOpen = false;
  // "Ask about this output" and "Summarize this recording" open the assistant with an attachment (#564).
  let assistantRequest: AssistantRequest | null = null;
  let assistantRequestSeq = 0;
  let askedInLab: string | null = null;
  let assistantPlan: AssistantPlan | null = null;
  let assistantOverlay: LabAssistantOverlay | null = null;

  const compactIconButtonClass =
    'inline-flex h-7 w-7 items-center justify-center rounded-md border border-gray-800 bg-gray-950/80 text-gray-300 transition hover:border-blue-500/50 hover:text-white disabled:cursor-not-allowed disabled:opacity-40';
  const compactActionButtonClass =
    'inline-flex items-center rounded-md border border-gray-800 bg-gray-950/80 px-2.5 py-1.5 text-[10px] uppercase tracking-[0.18em] text-gray-300 transition hover:border-blue-500/50 hover:text-white disabled:cursor-not-allowed disabled:opacity-40';
  const stackedActionButtonClass =
    'inline-flex w-full items-center justify-center rounded-md border border-gray-800 bg-gray-950/80 px-2 py-1 text-[10px] uppercase tracking-[0.16em] text-gray-300 transition hover:border-blue-500/50 hover:text-white disabled:cursor-not-allowed disabled:opacity-40 md:justify-start';
  const chromePillClass =
    'inline-flex items-center rounded-full border border-gray-700/80 bg-gray-950/80 px-2.5 py-1 text-[9px] uppercase tracking-[0.18em] text-gray-300';
  $: labId = $page.params.id ?? '';
  // An ask belongs to the lab it was made in.
  $: if (labId !== askedInLab) {
    askedInLab = labId;
    assistantRequest = null;
  }
  $: isLabIndexRoute = labId === '';
  $: nodeList = Object.values($labState.nodes).sort((a, b) => a.id - b.id);
  $: networkList = Object.values($labState.networks)
    .filter((network) => network.implicit !== true && network.visibility !== false)
    .sort((a, b) => a.id - b.id);
  $: totalVCpu = nodeList.reduce((total, node) => total + (node.cpu ?? 0), 0);
  $: runningConsoleNodes = nodeList.filter((node) => node.status === 2 && !node.transientStatus);
  $: runningNodeCount = runningConsoleNodes.length;
  $: currentUserLabel = $authStore.user?.name || $authStore.user?.username || 'Operator';
  $: consoleTabCount = consoleWorkspace?.tabs.length ?? 0;
  $: consoleSelectorWindows =
    consoleMode === 'floating' && consoleWorkspace
      ? (() => {
          const stack = consoleWorkspace.zStack;
          const topId = stack.length ? stack[stack.length - 1] : null;
          return consoleWorkspace.tabs.map((tab) => ({
            id: tab.id,
            nodeName: tab.nodeName,
            isFront: tab.id === topId,
            isMinimized: tab.floating.minimized
          }));
        })()
      : [];
  // Sentinel id used by tabbed-mode minimized capsule (tab ids start at 1).
  const TABBED_WORKSPACE_BAR_ID = -1;
  $: consoleMinimizedWindows = (() => {
    if (!consoleWorkspace) return [];
    if (consoleMode === 'tabbed') {
      return consoleWorkspace.minimized
        ? [{ id: TABBED_WORKSPACE_BAR_ID, nodeName: activeConsoleTabState?.nodeName ?? 'Console' }]
        : [];
    }
    return consoleWorkspace.tabs
      .filter((tab) => tab.floating.minimized)
      .map((tab) => ({ id: tab.id, nodeName: tab.nodeName }));
  })();
  // #429 — the console tab the snippet runner is open on, or null once that
  // console has closed (the runner goes with it).
  $: snippetRunnerTab = snippetRunnerTabId === null
    ? null
    : consoleWorkspace?.tabs.find((tab) => tab.id === snippetRunnerTabId) ?? null;
  $: if (
    snippetRunnerTabId !== null &&
    (!consoleWorkspace || !consoleWorkspace.tabs.some((tab) => tab.id === snippetRunnerTabId))
  ) {
    snippetRunnerTabId = null;
  }

  function handleConsoleRestore(tabId: number) {
    if (tabId === TABBED_WORKSPACE_BAR_ID) {
      if (consoleWorkspace?.minimized) toggleConsoleMinimize();
      focusConsoleWorkspace();
      return;
    }
    updateFloatingWindow(tabId, { minimized: false });
    bringFloatingWindowToFront(tabId);
    allowConsoleFocus(tabId);
    setTimeout(() => focusGuacamoleWindow(tabId), 0);
  }
  function handleConsoleClose(tabId: number) {
    if (tabId === TABBED_WORKSPACE_BAR_ID) {
      consoleWorkspace = null;
      return;
    }
    closeFloatingWindow(tabId);
  }
  function handleConsoleMaximizeFromBar(tabId: number) {
    if (tabId === TABBED_WORKSPACE_BAR_ID) {
      if (!consoleWorkspace) return;
      if (consoleWorkspace.minimized) toggleConsoleMinimize();
      if (!consoleWorkspace.maximized) toggleConsoleMaximize();
      focusConsoleWorkspace();
      return;
    }
    updateFloatingWindow(tabId, { minimized: false });
    const tab = consoleWorkspace?.tabs.find((candidate) => candidate.id === tabId);
    if (tab && !tab.floating.maximized) toggleFloatingMaximize(tabId);
    allowConsoleFocus(tabId);
    setTimeout(() => focusGuacamoleWindow(tabId), 0);
  }
  $: summaryStats = [
    { label: 'Nodes', value: String(nodeList.length) },
    { label: 'Running', value: String(runningNodeCount) },
    { label: 'Networks', value: String(networkList.length) },
    { label: 'CPU', value: String(nodeList.reduce((total, node) => total + (node.cpu ?? 0), 0)) },
    { label: 'RAM', value: `${nodeList.reduce((total, node) => total + (node.ram ?? 0), 0)} MB` }
  ];
  $: {
    const workspace = consoleWorkspace;
    if (!workspace || workspace.activeTabId == null) {
      activeConsoleTabState = null;
    } else {
      activeConsoleTabState = workspace.tabs.find((tab) => tab.id === workspace.activeTabId) ?? null;
    }
  }

  // #300: the server sees a console open but has no other way to learn that
  // one closed — closing a tab only unloads an iframe. Track every console
  // the page holds and report each one that ends, however it ends.
  const consoleSessions = createConsoleSessionTracker(reportConsoleClosed);
  $: consoleSessions.sync(consoleWorkspace?.tabs ?? [], labId);

  function reportConsoleClosed(session: ConsoleSession) {
    // keepalive: the report must still go out while the page is unloading.
    // It is deliberately not an apiRequest — this must neither show a
    // toast nor bounce to the sign-in page if the session just expired.
    void fetch(
      `/api/labs/${session.labId}/nodes/${session.nodeId}/console/close?console=${session.mode}`,
      { method: 'POST', credentials: 'include', keepalive: true }
    ).catch(() => {
      // A report that does not arrive only costs a "closed" row in the activity log.
    });
  }

  function reportOpenConsolesClosed() {
    consoleSessions.reportAll();
  }

  function handleConsoleFrameMessage(event: MessageEvent) {
    if (event.origin !== window.location.origin) return;
    const payload = event.data;
    if (!payload || typeof payload !== 'object' || typeof payload.type !== 'string') return;
    if (!consoleWorkspace) return;
    const targetTab = consoleWorkspace.tabs.find(
      (tab) => consoleIframe(tab.id)?.contentWindow === event.source
    );
    if (!targetTab) return;
    if (payload.type === 'nova-ve:console-reconnect') {
      void reloadConsoleTab(targetTab.id);
    } else if (payload.type === 'nova-ve:console-close') {
      void closeWorkspaceTab(targetTab.id);
    }
  }

  onMount(() => {
    // Closing the tab or window, reloading, or leaving the site.
    window.addEventListener('pagehide', reportOpenConsolesClosed);
    window.addEventListener('message', handleConsoleFrameMessage);
    return () => {
      window.removeEventListener('pagehide', reportOpenConsolesClosed);
      window.removeEventListener('message', handleConsoleFrameMessage);
    };
  });
  // Moving to another page inside the app destroys this component instead
  // of unloading the page.
  onDestroy(() => {
    routeEpoch += 1;
    labRefreshQueue?.close();
    if (usagePollTimer !== undefined) clearInterval(usagePollTimer);
    reportOpenConsolesClosed();
  });

  onMount(async () => {
    consoleMode = readConsoleModeCookie();
    if (!$authStore.authenticated) {
      goto('/login');
    }
    // Best-effort: a failed status check keeps the assistant hidden.
    loadLabAssistantStatus(null)
      .then((status) => (assistantStatus = status))
      .catch(() => {});
  });

  $: {
    const routeKey = isLabIndexRoute ? 'labs-index' : `lab:${labId}`;
    if ($authStore.authenticated && routeKey !== lastLoadedRoute) {
      lastLoadedRoute = routeKey;
      routeEpoch += 1;
      labRefreshQueue?.close();
      labRefreshQueue = undefined;
      refreshFailureReported = false;
      legacyNodes = [];
      legacyInspectionUnavailable = [];
      reconcileRequest += 1;
      zenMode = false;
      recordingsTarget = null;
      snippetRunsTarget = null;
      snippetRunnerTabId = null;
      labSnippetsOpen = false;
      assistantPlan = null;
      void (isLabIndexRoute ? loadLabIndex() : loadLab());
    }
  }

  function toggleZenMode(event: MouseEvent & { currentTarget: HTMLButtonElement }) {
    // #513: open console windows stay visible in zen mode — collapsing the
    // top bar must not hide them.
    zenMode = !zenMode;
    event.currentTarget.focus();
  }

  async function loadLabIndex() {
    const epoch = routeEpoch;
    loading = true;
    error = '';

    try {
      const data = await apiGetData<FolderListing>('/folders/');
      if (epoch !== routeEpoch || !isLabIndexRoute) return;
      rootLabs = [...(data.labs || [])].sort((left, right) => {
        const leftPreferred = left.path === preferredLabPath;
        const rightPreferred = right.path === preferredLabPath;
        if (leftPreferred !== rightPreferred) {
          return leftPreferred ? -1 : 1;
        }
        return left.file.localeCompare(right.file);
      });
      labState.reset();
      consoleWorkspace = null;
    } catch (e) {
      if (epoch === routeEpoch) {
        error = e instanceof ApiError ? e.message : 'Unable to load labs.';
      }
    } finally {
      if (epoch === routeEpoch) loading = false;
    }
  }

  function loadLab({ blocking = true, reconcileRuntime = true } = {}) {
    const requestedLab = labId;
    const epoch = routeEpoch;
    labRefreshQueue ??= createLabRefreshQueue((options) =>
      loadLabSnapshot(requestedLab, epoch, !!options.blocking, !!options.reconcileRuntime)
    );
    return labRefreshQueue.request({ blocking, reconcileRuntime });
  }

  async function loadLabSnapshot(
    requestedLab: string, epoch: number, blocking: boolean, reconcileRuntime: boolean
  ) {
    const isCurrent = () => epoch === routeEpoch && requestedLab === labId;
    if (!isCurrent()) return;
    const fetchOptions = { suppressToast: !blocking && !reconcileRuntime };
    if (blocking) {
      loading = true;
      error = '';
    }

    try {
      if (reconcileRuntime) {
        // Reconcile restored labs on open. WebSocket refreshes only read state.
        const requestId = ++reconcileRequest;
        apiRequest<{
          legacy_nodes?: { node_id: number; name: string }[];
          legacy_inspection_unavailable?: { node_id: number; name: string }[];
        }>(`/labs/${requestedLab}/runtime/reconcile`, {
          method: 'POST',
          suppressToast: true
        }).then((response) => {
          if (isCurrent() && requestId === reconcileRequest) {
            legacyNodes = response.data?.legacy_nodes ?? [];
            legacyInspectionUnavailable = response.data?.legacy_inspection_unavailable ?? [];
          }
        }).catch(() => {
          /* Best-effort runtime reconciliation. */
        });
      }

      function readSnapshot() {
        const links = apiGetData<Link[]>(`/labs/${requestedLab}/links`, fetchOptions);
        return Promise.all([
          apiGetData<LabMeta>(`/labs/${requestedLab}`, fetchOptions),
          apiGetData<Record<string, NodeData>>(`/labs/${requestedLab}/nodes`, fetchOptions),
          apiGetData<Record<string, NetworkData>>(`/labs/${requestedLab}/networks?include_hidden=true`, fetchOptions),
          apiGetData<TopologyLink[]>(`/labs/${requestedLab}/topology`, fetchOptions),
          // A transient background lookup failure must not erase existing links.
          blocking ? links.catch(() => [] as Link[]) : links
        ]);
      }
      const [meta, nodeData, networkData, topologyData, linksData] = await readSnapshot().catch((failure) => {
        if (fetchOptions.suppressToast && isCurrent() &&
          (!(failure instanceof ApiError) || failure.statusCode >= 500)) return readSnapshot();
        throw failure;
      });
      await canvasRef?.waitForNodeDrag();
      if (!isCurrent()) return;
      // A local mutation may have completed while this snapshot was in flight.
      if (
        $labState.labId === requestedLab && $labState.meta?.id === meta.id &&
        typeof meta.revision === 'number' && typeof $labState.revision === 'number' &&
        meta.revision < $labState.revision
      ) return;

      // Positions with a pending layout PUT survive the snapshot.
      labState.setLabId(labId);
      refreshFailureReported = false;
      labState.applySnapshot(
        {
          meta,
          nodes: nodeData,
          networks: networkData,
          topology: topologyData ?? [],
          links: linksData ?? [],
          defaults: { link_style: meta.defaults?.link_style ?? 'orthogonal' }
        },
        canvasRef ? canvasRef.pendingLayoutIds() : undefined
      );
      if (consoleWorkspace) {
        const priorActiveTabId = consoleWorkspace.activeTabId;
        const tabs = consoleWorkspace.tabs
          .filter((tab) => nodeData[String(tab.nodeId)]?.status === 2)
          .map((tab) => ({
            ...tab,
            nodeName: nodeData[String(tab.nodeId)]?.name || tab.nodeName
          }));
        const survivingIds = new Set(tabs.map((tab) => tab.id));
        consoleWorkspace = tabs.length
          ? {
              ...consoleWorkspace,
              tabs,
              zStack: consoleWorkspace.zStack.filter((id) => survivingIds.has(id)),
              activeTabId:
                tabs.find((tab) => tab.id === priorActiveTabId)?.id ?? tabs[0].id
            }
          : null;
      }
    } catch (e) {
      if (!isCurrent()) return;
      if (blocking) {
        error = e instanceof ApiError ? e.message : 'Unable to load the lab.';
      } else if (reconcileRuntime) {
        toastStore.push(e instanceof ApiError ? e.message : 'Unable to refresh the lab state.');
      } else if (!refreshFailureReported) {
        refreshFailureReported = true;
        toastStore.push('Could not refresh live lab changes. Use Refresh to reload the lab.', 'error');
      }
    } finally {
      if (blocking && isCurrent()) {
        loading = false;
      }
    }
  }

  function removeConsoleTabForNode(nodeId: number) {
    const tabId = consoleWorkspace?.tabs.find((tab) => tab.nodeId === nodeId)?.id;
    if (tabId != null) {
      closeConsole(tabId);
    }
  }

  async function refreshLabFromCanvas(
    event?: CustomEvent<CanvasChangeDetail>
  ) {
    const detail = event?.detail;
    const reason = detail?.reason;
    const nodeId = detail?.nodeId;
    const node = detail?.node;

    if (reason === 'node-start' && nodeId != null && node) {
      labState.upsertNode(nodeId, node);
      return;
    }

    if (reason === 'node-start-pending' && nodeId != null && node) {
      labState.upsertNode(nodeId, node);
      return;
    }

    if ((reason === 'node-stop' || reason === 'node-wipe') && nodeId != null && node) {
      labState.upsertNode(nodeId, node);
      removeConsoleTabForNode(nodeId);
      return;
    }

    if ((reason === 'node-stop-pending' || reason === 'node-wipe-pending') && nodeId != null && node) {
      labState.upsertNode(nodeId, node);
      return;
    }

    if (reason === 'node-edit' && nodeId != null && node) {
      labState.upsertNode(nodeId, node);
      return;
    }

    if (reason === 'node-delete' && nodeId != null) {
      removeConsoleTabForNode(nodeId);
      return;
    }

    // #245: a guarded write got 412 — the lab changed elsewhere. Re-adopt
    // the server snapshot FIRST (applySnapshot keeps our pending positions
    // and picks up the fresh revision), then retry the requeued flush with
    // the new If-Match token.
    if (reason === 'layout-conflict' && !isLabIndexRoute) {
      await loadLab({ blocking: false });
      if (canvasRef) {
        await canvasRef.flushPendingLayout();
      }
      return;
    }

    if (
      reason === 'topology' ||
      reason === 'node-create' ||
      reason === 'network-create' ||
      reason === 'network-update' ||
      reason === 'network-delete'
    ) {
      return;
    }

    // Flush any debounced layout PUT before reloading: the GET below must
    // observe the just-edited positions, not pre-edit ones. Without this,
    // node-delete (which falls through to reload) races the 500ms layout
    // debounce and reverts the canvas to the previous state.
    if (canvasRef) {
      await canvasRef.flushPendingLayout();
    }

    // Paired-template creation adds N nodes + an implicit bridge + 2N link
    // halves in one shot; full lab reload is the simplest way to pick all of
    // that up consistently in the labState store.
    if (reason === 'paired-create' && !isLabIndexRoute) {
      await loadLab({ blocking: false });
      return;
    }

    if (!isLabIndexRoute) {
      await loadLab({ blocking: false });
    }
  }

  async function retryCurrentView() {
    await (isLabIndexRoute ? loadLabIndex() : loadLab());
  }

  async function refreshLabManually() {
    if (canvasRef) {
      await canvasRef.flushPendingLayout();
    }
    await loadLab();
  }

  // #153: react to per-link WS mutations forwarded by TopologyCanvas so the
  // canvas updates without a manual reload. The canvas already reacts to
  // ``links`` prop changes, so reassigning the array is enough to trigger
  // edge re-derivation. Cascade deletes (orphan implicit-bridge halves) fire
  // one event per link_id; both splices land in the same microtask.
  function handleLinkChange(event: CustomEvent<LinkChangeEvent>) {
    const change = event.detail;
    if (change.kind === 'deleted') {
      labState.removeLink(change.link_id);
      return;
    }
    labState.upsertLink(change.link);
  }

  function openLabFromIndex(lab: LabListItem) {
    goto(`/labs${lab.path}`);
  }

  function nextConsoleTabId(): number {
    consoleTabCounter += 1;
    return consoleTabCounter;
  }

  function defaultConsoleBounds(windowOffset = consoleWorkspace?.tabs.length ?? 0): ConsoleBounds {
    const viewportWidth = typeof window !== 'undefined' ? window.innerWidth : 1440;
    const viewportHeight = typeof window !== 'undefined' ? window.innerHeight : 900;
    const canvasRect = canvasContainerEl?.getBoundingClientRect();
    const anchorX = canvasRect ? canvasRect.left + CONSOLE_CANVAS_INSET : 24;
    const anchorY = canvasRect ? canvasRect.top + CONSOLE_CANVAS_INSET : 88;
    const width = Math.max(effectiveMin(CONSOLE_MIN_WIDTH, viewportWidth), Math.min(820, Math.round(viewportWidth * 0.5)));
    const height = Math.max(effectiveMin(CONSOLE_MIN_HEIGHT, viewportHeight), Math.min(560, Math.round(viewportHeight * 0.55)));
    const offset = Math.min(windowOffset, 6) * 28;

    return {
      width,
      height,
      x: Math.max(16, anchorX + offset),
      y: Math.max(56, anchorY + offset)
    };
  }

  function maximizedConsoleBounds(): ConsoleBounds {
    const viewportWidth = typeof window !== 'undefined' ? window.innerWidth : 1440;
    const viewportHeight = typeof window !== 'undefined' ? window.innerHeight : 900;
    // #513 — maximizing takes the whole window, top bar (or zen-mode
    // annotation area) included; only a thin uniform margin remains.
    const margin = 8;
    return {
      x: margin,
      y: margin,
      width: Math.max(effectiveMin(CONSOLE_MIN_WIDTH, viewportWidth), viewportWidth - margin * 2),
      height: Math.max(effectiveMin(CONSOLE_MIN_HEIGHT, viewportHeight), viewportHeight - margin * 2)
    };
  }

  function clampConsoleBounds(bounds: ConsoleBounds): ConsoleBounds {
    const viewportWidth = typeof window !== 'undefined' ? window.innerWidth : 1440;
    const viewportHeight = typeof window !== 'undefined' ? window.innerHeight : 900;
    // #513 — windows may be dragged/sized over the top bar, so the vertical
    // clamp is the viewport itself, not the area below it.
    // #597 — the minimum shrinks on narrow viewports so the window never
    // exceeds the screen.
    return clampToViewport(
      bounds,
      { width: viewportWidth, height: viewportHeight },
      { width: CONSOLE_MIN_WIDTH, height: CONSOLE_MIN_HEIGHT }
    );
  }

  function floatingConsoleArea(): ConsoleBounds {
    const viewportWidth = window.innerWidth;
    const viewportHeight = window.innerHeight;
    const x = Math.min(16, Math.floor(viewportWidth / 4));
    const y = Math.min(56, Math.floor(viewportHeight / 4));
    const bottomInset = Math.min(16, Math.floor(viewportHeight / 4));
    return { x, y, width: viewportWidth - 2 * x, height: viewportHeight - y - bottomInset };
  }

  function fitFloatingBounds(bounds: ConsoleBounds, area: ConsoleBounds): ConsoleBounds {
    const width = Math.min(Math.max(FLOATING_MIN_WIDTH, bounds.width), area.width);
    const height = Math.min(Math.max(FLOATING_MIN_HEIGHT, bounds.height), area.height);
    return {
      width,
      height,
      x: Math.min(Math.max(area.x, bounds.x), area.x + area.width - width),
      y: Math.min(Math.max(area.y, bounds.y), area.y + area.height - height)
    };
  }

  function replaceConsoleWindow(
    updater: (workspace: ConsoleWorkspaceState) => ConsoleWorkspaceState
  ) {
    if (!consoleWorkspace) return;
    consoleWorkspace = updater(consoleWorkspace);
  }

  function activeConsoleTab(): ConsoleTab | null {
    if (!consoleWorkspace || consoleWorkspace.activeTabId == null) return null;
    const activeTabId = consoleWorkspace.activeTabId;
    return consoleWorkspace.tabs.find((tab) => tab.id === activeTabId) ?? null;
  }

  function closeAssistant() {
    assistantOpen = false;
    assistantRequest = null;
  }

  function askAssistant(attachment: AssistantRequest['attachment'], text: string) {
    assistantRequestSeq += 1;
    assistantRequest = { id: assistantRequestSeq, text, attachment };
    assistantOpen = true;
  }

  function askAboutOutput(tab: ConsoleTab) {
    askAssistant({ kind: 'console_output', node_id: tab.nodeId, label: `Console: ${tab.nodeName}` }, ASK_OUTPUT_TEXT);
  }

  function summarizeRecording(recording: { id: string; title: string }) {
    recordingsTarget = null;
    askAssistant({ kind: 'recording', recording_id: recording.id, label: `Recording: ${recording.title}` }, SUMMARIZE_RECORDING_TEXT);
  }

  function isRecordedTab(tab: ConsoleTab): boolean {
    // #291: in-built telnet consoles can be recorded; vnc/rdp cannot. The
    // same consoles are the only ones a snippet can run on (#429).
    const node = $labState.nodes?.[tab.nodeId];
    const mode = tab.mode === 'second' ? node?.secondConsole : node?.console;
    return isSnippetConsole(mode ?? 'telnet');
  }

  function openSnippetRunner(tab: ConsoleTab, snippetId: string | null = null) {
    initialSnippetId = snippetId;
    snippetRunnerSequence += 1;
    snippetRunnerTabId = tab.id;
  }

  // #291: on-demand recording state per console tab (recording off by default).
  let recordingStates: Record<number, boolean> = {};

  async function refreshRecordingState(tab: ConsoleTab) {
    try {
      const response = await apiRequest<{ recording: boolean }>(
        `/labs/${labId}/nodes/${tab.nodeId}/recording?console=${tab.mode}`
      );
      recordingStates = { ...recordingStates, [tab.id]: response.data.recording };
    } catch {
      // Status is best-effort; the record toggle surfaces real errors.
    }
  }

  async function toggleRecording(tab: ConsoleTab) {
    const action = recordingStates[tab.id] ? 'stop' : 'start';
    try {
      const response = await apiRequest<{ recording: boolean }>(
        `/labs/${labId}/nodes/${tab.nodeId}/recording`,
        { method: 'POST', body: { action, console: tab.mode } }
      );
      recordingStates = { ...recordingStates, [tab.id]: response.data.recording };
      toastStore.push(
        action === 'start'
          ? `Recording ${tab.nodeName} console — press the red button again to stop.`
          : `Recording of ${tab.nodeName} stopped and saved.`,
        'success'
      );
    } catch {
      // apiRequest already raised an error toast.
    }
  }

  function consoleIframe(tabId?: number): HTMLIFrameElement | null {
    const targetTabId = tabId ?? activeConsoleTabState?.id;
    if (targetTabId == null) return null;
    return document.querySelector(`iframe[data-console-tab-id="${targetTabId}"]`);
  }

  const consoleFocusTargets = new WeakMap<HTMLIFrameElement, HTMLElement>();

  function allowConsoleFocus(tabId: number) {
    if (!consoleWorkspace?.tabs.some((tab) => tab.id === tabId && tab.focusGuard)) return;
    replaceConsoleWindow((workspace) => ({
      ...workspace,
      tabs: workspace.tabs.map((tab) =>
        tab.id === tabId ? { ...tab, focusGuard: null } : tab
      )
    }));
  }

  function labFocusTarget(target: EventTarget | null, excludedFrame?: HTMLIFrameElement | null): HTMLElement | null {
    if (!(target instanceof HTMLElement) || target === document.body || target === excludedFrame) return null;
    if (target instanceof HTMLIFrameElement && consoleWorkspace?.tabs.some(
      (tab) => tab.focusGuard && String(tab.id) === target.dataset.consoleTabId
    )) return null;
    return target;
  }

  function trackConsoleFocus(
    iframe: HTMLIFrameElement,
    { tab, rememberTarget = false }: { tab: ConsoleTab; rememberTarget?: boolean }
  ) {
    function listen({ id, focusGuard }: ConsoleTab) {
      if (!focusGuard && !rememberTarget) return;
      const listeners = new AbortController();
      const options = { capture: true, signal: listeners.signal };
      let frameListeners: AbortController | undefined;

      // Moving into a child document can blur the parent before its activeElement is updated.
      function restoreFocus() {
        queueMicrotask(() => {
          if (!focusGuard || listeners.signal.aborted || document.activeElement !== iframe ||
              !consoleWorkspace?.tabs.some((tab) => tab.focusGuard === focusGuard)) return;
          if (focusGuard.previous?.isConnected) focusGuard.previous.focus({ preventScroll: true });
          if (document.activeElement === iframe) iframe.blur();
        });
      }

      function onFramePointerDown() {
        allowConsoleFocus(id);
        focusGuacamoleWindow(id);
      }

      function trackFrameDocument() {
        frameListeners?.abort();
        frameListeners = new AbortController();
        const frameDocument = iframe.contentDocument;
        frameDocument?.addEventListener('focusin', (event) => {
          const target = event.target as HTMLElement | null;
          if (rememberTarget && target?.focus && target !== frameDocument.body) {
            consoleFocusTargets.set(iframe, target);
          }
          if (focusGuard) restoreFocus();
        }, { capture: true, signal: frameListeners.signal });
        if (focusGuard) {
          if (frameDocument) {
            // The first same-origin document can receive input before load. Stable
            // callbacks let us also bind a new window on navigation without duplicates.
            iframe.contentWindow?.addEventListener('pointerdown', onFramePointerDown, options);
            iframe.contentWindow?.addEventListener('focus', restoreFocus, options);
          }
          restoreFocus();
        }
      }

      if (focusGuard) {
        document.addEventListener('focusin', (event) => {
          const target = labFocusTarget(event.target);
          if (target) focusGuard.previous = target;
        }, options);
        iframe.addEventListener('focus', restoreFocus, options);
        window.addEventListener('blur', () => {
          queueMicrotask(() => {
            if (listeners.signal.aborted) return;
            const target = labFocusTarget(document.activeElement);
            if (target) focusGuard.previous = target;
          });
          restoreFocus();
        }, { signal: listeners.signal });
      }
      iframe.addEventListener('load', () => {
        consoleFocusTargets.delete(iframe);
        trackFrameDocument();
      }, options);
      trackFrameDocument();
      return () => {
        listeners.abort();
        frameListeners?.abort();
      };
    }

    let cleanup = listen(tab);
    return {
      update({ tab: nextTab }: { tab: ConsoleTab }) {
        if (nextTab.attachment === tab.attachment && nextTab.focusGuard === tab.focusGuard) return;
        cleanup?.();
        if (nextTab.attachment !== tab.attachment) consoleFocusTargets.delete(iframe);
        tab = nextTab;
        cleanup = listen(tab);
      },
      destroy() {
        cleanup?.();
      }
    };
  }

  function focusGuacamoleWindow(tabId?: number, attempts = 4) {
    const targetId = tabId ?? activeConsoleTabState?.id;
    if (consoleWorkspace?.tabs.some((tab) => tab.id === targetId && tab.focusGuard)) return;
    const iframe = consoleIframe(tabId);
    if (!iframe) {
      if (attempts > 0) {
        requestAnimationFrame(() => focusGuacamoleWindow(tabId, attempts - 1));
      }
      return;
    }

    iframe.focus();
    try {
      iframe.contentWindow?.focus();
      const contentDocument = iframe.contentDocument;
      if (contentDocument && contentDocument.activeElement === contentDocument.body) {
        consoleFocusTargets.get(iframe)?.focus();
      }
    } catch (_error) {
      if (attempts > 0) {
        requestAnimationFrame(() => focusGuacamoleWindow(tabId, attempts - 1));
      }
    }
  }

  function focusConsoleWorkspace() {
    if (consoleWorkspace?.activeTabId != null) allowConsoleFocus(consoleWorkspace.activeTabId);
    setTimeout(() => focusGuacamoleWindow(activeConsoleTabState?.id), 0);
  }

  // #513 — the console titlebar shows the displayed node's last-polled
  // cpu/ram/disk. The lab nodes listing serves the #468/#477 poller's
  // cache; a light 5s poll runs only while a console window is open and
  // the page is visible. Best-effort: no data means the stats stay hidden.
  let usageByNode: Record<number, { cpu: number; ram: number; disk: number }> = {};
  let usagePollTimer: ReturnType<typeof setInterval> | undefined;

  async function pollNodeUsage() {
    // Skip only genuinely hidden tabs; jsdom reports 'prerender', which is
    // why this checks visibilityState instead of document.hidden.
    if (!consoleWorkspace?.tabs.length || typeof document === 'undefined' || document.visibilityState === 'hidden') return;
    try {
      const nodes = await apiGetData<Record<string, NodeData>>(`/labs/${labId}/nodes`);
      const next: typeof usageByNode = {};
      for (const [key, node] of Object.entries(nodes)) {
        next[Number(key)] = {
          cpu: Number(node.cpu_usage ?? 0),
          ram: Number(node.ram_usage ?? 0),
          disk: Number(node.disk_usage ?? 0)
        };
      }
      usageByNode = next;
    } catch {
      // The next cycle retries; the titlebar simply omits stats meanwhile.
    }
  }

  $: {
    if (consoleWorkspace?.tabs.length && usagePollTimer === undefined) {
      void pollNodeUsage();
      usagePollTimer = setInterval(() => void pollNodeUsage(), 5000);
    } else if (!consoleWorkspace?.tabs.length && usagePollTimer !== undefined) {
      clearInterval(usagePollTimer);
      usagePollTimer = undefined;
    }
  }

  function fmtUsageGb(bytes: number): string {
    return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
  }

  function buildConsoleWorkspace(existingWorkspace?: ConsoleWorkspaceState): ConsoleWorkspaceState {
    const priorBounds = existingWorkspace?.maximized
      ? maximizedConsoleBounds()
      : existingWorkspace ?? defaultConsoleBounds();
    const bounds = clampConsoleBounds({
      x: priorBounds.x,
      y: priorBounds.y,
      width: priorBounds.width,
      height: priorBounds.height
    });

    return {
      ...bounds,
      tabs: existingWorkspace?.tabs ?? [],
      activeTabId: existingWorkspace?.activeTabId ?? null,
      maximized: existingWorkspace?.maximized ?? false,
      minimized: false,
      restoreBounds: existingWorkspace?.restoreBounds ?? bounds,
      mode: existingWorkspace?.mode ?? consoleMode,
      zStack: existingWorkspace?.zStack ?? []
    };
  }

  function defaultFloatingWindowBounds(offsetIndex: number): FloatingWindowState {
    const area = floatingConsoleArea();
    const opening = defaultConsoleBounds(offsetIndex);
    // Leave room around the opening size when the standard dimensions exceed the viewport.
    const bounds = {
      ...opening,
      width: opening.width >= area.width ? Math.floor(area.width * 0.9) : opening.width,
      height: opening.height >= area.height ? Math.floor(area.height * 0.9) : opening.height
    };
    return {
      ...fitFloatingBounds(bounds, area),
      maximized: false,
      minimized: false,
      openingOffset: offsetIndex
    };
  }

  function bringFloatingWindowToFront(tabId: number) {
    if (!consoleWorkspace) return;
    const zStack = [...consoleWorkspace.zStack.filter((id) => id !== tabId), tabId];
    consoleWorkspace = { ...consoleWorkspace, zStack, activeTabId: tabId };
  }

  function setConsoleMode(mode: ConsoleMode) {
    if (consoleMode === mode) return;
    consoleMode = mode;
    writeConsoleModeCookie(mode);
    if (!consoleWorkspace || consoleWorkspace.mode === mode) {
      if (consoleWorkspace) {
        consoleWorkspace = { ...consoleWorkspace, mode };
      }
      return;
    }
    let zStack = consoleWorkspace.zStack;
    let tabs = consoleWorkspace.tabs;
    if (mode === 'floating') {
      // Ensure every open tab has positioned floating bounds and a z-stack entry.
      const seen = new Set(zStack);
      tabs = tabs.map((tab, index) => ({
        ...tab,
        floating: tab.floating ?? defaultFloatingWindowBounds(index)
      }));
      const newOrder = [
        ...zStack.filter((id) => tabs.some((tab) => tab.id === id)),
        ...tabs.filter((tab) => !seen.has(tab.id)).map((tab) => tab.id)
      ];
      zStack = newOrder;
    }
    consoleWorkspace = { ...consoleWorkspace, mode, tabs, zStack };
  }

  function toggleConsoleMode() {
    setConsoleMode(consoleMode === 'tabbed' ? 'floating' : 'tabbed');
  }

  function updateFloatingWindow(tabId: number, patch: Partial<FloatingWindowState>) {
    if (!consoleWorkspace) return;
    consoleWorkspace = {
      ...consoleWorkspace,
      tabs: consoleWorkspace.tabs.map((tab) =>
        tab.id === tabId ? { ...tab, floating: { ...tab.floating, ...patch } } : tab
      )
    };
  }

  function toggleFloatingMaximize(tabId: number) {
    if (!consoleWorkspace) return;
    const tab = consoleWorkspace.tabs.find((candidate) => candidate.id === tabId);
    if (!tab) return;
    bringFloatingWindowToFront(tabId);
    updateFloatingWindow(
      tabId,
      tab.floating.maximized
        ? defaultFloatingWindowBounds(tab.floating.openingOffset)
        : // #513 — floating maximize covers the whole window as well.
          { ...maximizedConsoleBounds(), maximized: true, minimized: false }
    );
  }

  function toggleFloatingMinimize(tabId: number) {
    if (!consoleWorkspace) return;
    const tab = consoleWorkspace.tabs.find((candidate) => candidate.id === tabId);
    if (!tab) return;
    updateFloatingWindow(tabId, { minimized: !tab.floating.minimized });
  }

  function buildHtml5ConsoleUrl(nodeId: number, mode: ConsoleTab['mode'], attachment: string): string {
    // ``attachment`` (#429) names the relay session this launch creates; the
    // snippet runner presents it back so a run lands on this console only.
    const theme = $appearance.activeTheme;
    const { foreground, background } = resolveConsoleColors(theme);
    const query = new URLSearchParams({ ts: String(Date.now()), attachment, foreground, background });
    if (theme.consoleFont) query.set('font_name', theme.consoleFont);
    if (theme.consoleFontSize != null) query.set('font_size', String(theme.consoleFontSize));
    if (mode === 'second') query.set('console', mode);
    return `/api/labs/${labId}/nodes/${nodeId}/html5?${query}`;
  }

  // #514 — hand this console to a separate browser tab. The launcher
  // endpoint mints a fresh relay session per request, so the new tab lands
  // in a live console; the embedded window keeps its own session. No
  // attachment nonce: a snippet runner can only ride an embedded console.
  function popOutConsoleTab(nodeId: number, mode: 'primary' | 'second' = 'primary') {
    const theme = $appearance.activeTheme;
    const { foreground, background } = resolveConsoleColors(theme);
    const query = new URLSearchParams({ ts: String(Date.now()), foreground, background });
    if (theme.consoleFont) query.set('font_name', theme.consoleFont);
    if (theme.consoleFontSize != null) query.set('font_size', String(theme.consoleFontSize));
    if (mode === 'second') query.set('console', mode);
    window.open(`/api/labs/${labId}/nodes/${nodeId}/html5?${query}`, '_blank', 'noopener');
  }

  /** A console reload: a new relay session, so a new attachment nonce. */
  function reloadedTab(tab: ConsoleTab, focus = true): ConsoleTab {
    const attachment = newAttachmentNonce();
    return {
      ...tab, attachment, src: buildHtml5ConsoleUrl(tab.nodeId, tab.mode, attachment),
      requestId: Date.now(),
      focusGuard: focus ? null : { previous: labFocusTarget(document.activeElement, consoleIframe(tab.id)) }
    };
  }

  function reloadFloatingConsole(tabId: number) {
    if (!consoleWorkspace) return;
    bringFloatingWindowToFront(tabId);
    consoleWorkspace = {
      ...consoleWorkspace,
      tabs: consoleWorkspace.tabs.map((tab) =>
        tab.id === tabId
          ? { ...reloadedTab(tab), floating: { ...tab.floating, minimized: false } }
          : tab
      )
    };
    setTimeout(() => focusGuacamoleWindow(tabId), 0);
  }

  function closeFloatingWindow(tabId: number) {
    if (!consoleWorkspace) return;
    const tabs = consoleWorkspace.tabs.filter((tab) => tab.id !== tabId);
    if (!tabs.length) {
      consoleWorkspace = null;
      dragState = null;
      resizeState = null;
      return;
    }
    const zStack = consoleWorkspace.zStack.filter((id) => id !== tabId);
    const activeTabId =
      tabId === consoleWorkspace.activeTabId
        ? zStack[zStack.length - 1] ?? tabs[tabs.length - 1].id
        : consoleWorkspace.activeTabId;
    consoleWorkspace = { ...consoleWorkspace, tabs, zStack, activeTabId };
  }

  // #269 / #533: http/https request /external-console and open in a new browser
  // tab; telnet/vnc/rdp/ssh use OS scheme handlers when external mode is on and
  // fall back to the embedded HTML5 workspace on failure.
  function externalConsolePath(nodeId: number, mode: 'primary' | 'second'): string {
    const query = mode === 'second' ? '?mode=second' : '';
    return `/api/labs/${labId}/nodes/${nodeId}/external-console${query}`;
  }

  async function launchExternalConsole(
    node: NodeData,
    mode: 'primary' | 'second' = 'primary'
  ): Promise<boolean> {
    try {
      const response = await apiRequest<ExternalConsoleInfo>(
        externalConsolePath(node.id, mode),
        { suppressToast: true }
      );
      triggerExternalUrl(buildExternalConsoleUrl(response.data));
      return true;
    } catch (error) {
      const reason = error instanceof ApiError ? error.message : 'External console is unavailable.';
      toastStore.push(`${reason} Opening the in-browser console instead.`, 'info');
      return false;
    }
  }

  async function launchBrowserConsole(
    node: NodeData,
    mode: 'primary' | 'second' = 'primary'
  ): Promise<void> {
    const pendingTab = preopenExternalBrowserTab();
    if (!pendingTab) {
      toastStore.push('Pop-up blocked. Allow pop-ups for this site to open web consoles.', 'error');
      return;
    }
    try {
      const response = await apiRequest<ExternalConsoleInfo>(
        externalConsolePath(node.id, mode),
        { suppressToast: true }
      );
      openExternalBrowserUrl(buildExternalConsoleUrl(response.data), pendingTab);
    } catch (error) {
      if (!pendingTab.closed) {
        pendingTab.close();
      }
      const reason = error instanceof ApiError ? error.message : 'External console is unavailable.';
      toastStore.push(reason, 'error');
    }
  }

  function triggerExternalUrl(url: string) {
    // Navigating the page itself would be heavier than a synthetic anchor
    // click; the browser shows its own first-click "Open app?" prompt.
    if (typeof document === 'undefined') return;
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.style.display = 'none';
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  }

  async function openConsole(
    node: NodeData,
    mode: 'primary' | 'second' = 'primary',
    options: { builtin?: boolean; focus?: boolean; reconnect?: boolean } = {}
  ): Promise<ConsoleTab | null> {
    if (node.status !== 2 || node.transientStatus) {
      toastStore.push('Start the node before opening the HTML5 console.');
      return null;
    }

    const targetConsole = String((mode === 'second' ? node.secondConsole : node.console) ?? '').trim().toLowerCase();
    if ((targetConsole === 'http' || targetConsole === 'https') && !options.builtin) {
      await launchBrowserConsole(node, mode);
      return null;
    }

    // Snippets and the assistant use the built-in relay even when the
    // external-console preference is on.
    if ($externalConsoleStore === 'on' && !options.builtin) {
      if (await launchExternalConsole(node, mode)) {
        return null;
      }
      // External launch failed — fall through to the embedded console.
    }

    const existingTab = consoleWorkspace?.tabs.find(
      (tab) => tab.nodeId === node.id && (tab.mode ?? 'primary') === mode
    );
    const focus = options.focus ?? true;
    if (existingTab) {
      if (consoleWorkspace?.mode === 'floating') {
        updateFloatingWindow(existingTab.id, { minimized: false });
        bringFloatingWindowToFront(existingTab.id);
      } else {
        replaceConsoleWindow((workspace) => ({ ...workspace, minimized: false, activeTabId: existingTab.id }));
      }
      if (options.reconnect) return reloadConsoleTab(existingTab.id, focus);
      if (focus) allowConsoleFocus(existingTab.id);
      await tick();
      if (focus) focusGuacamoleWindow(existingTab.id);
      return existingTab;
    }

    await tick();
    const nextWorkspace = buildConsoleWorkspace(consoleWorkspace ?? undefined);
    const offsetIndex = nextWorkspace.tabs.length;
    const attachment = newAttachmentNonce();
    const nextTab: ConsoleTab = {
      id: nextConsoleTabId(),
      nodeId: node.id,
      nodeName: mode === 'second' ? `${node.name} (second)` : node.name,
      mode,
      src: buildHtml5ConsoleUrl(node.id, mode, attachment),
      requestId: Date.now(),
      focusGuard: focus ? null : { previous: labFocusTarget(document.activeElement) },
      attachment,
      floating: defaultFloatingWindowBounds(offsetIndex)
    };
    nextWorkspace.tabs = [...nextWorkspace.tabs, nextTab];
    nextWorkspace.activeTabId = nextTab.id;
    if (nextWorkspace.mode === 'floating') {
      nextWorkspace.zStack = [...nextWorkspace.zStack, nextTab.id];
    }
    consoleWorkspace = nextWorkspace;
    void refreshRecordingState(nextTab);
    await tick();
    if (focus) focusGuacamoleWindow(nextTab.id);
    return nextTab;
  }

  // #429 — "Run snippet" from outside a console: open, or bring forward, the
  // built-in console for that exact node and console role, then start the
  // runner on it. The runner shows whether that console has attached.
  async function runSnippetOnConsole(node: NodeData, mode: ConsoleTab['mode'], snippetId: string | null = null) {
    const tab = await openConsole(node, mode, { builtin: true });
    if (tab) openSnippetRunner(tab, snippetId);
  }

  async function handleConsoleNodeChange(event: Event) {
    const selectEl = event.currentTarget as HTMLSelectElement;
    const selectedId = Number(selectEl.value);
    const node = nodeList.find((candidate) => candidate.id === selectedId);
    if (node) {
      if ($externalConsoleStore !== 'on') {
        const existingTab = consoleWorkspace?.tabs.find((tab) => tab.nodeId === node.id);
        if (existingTab) {
          replaceConsoleWindow((workspace) => ({ ...workspace, minimized: false, activeTabId: existingTab.id }));
          allowConsoleFocus(existingTab.id);
          await tick();
          focusGuacamoleWindow(existingTab.id);
          return;
        }
      }

      const opened = await openConsole(node);
      if (!opened) {
        selectEl.value = activeConsoleTabState ? String(activeConsoleTabState.nodeId) : '';
      }
    }
  }

  async function selectConsoleTab(tabId: number) {
    if (!consoleWorkspace) return;
    allowConsoleFocus(tabId);
    consoleWorkspace = { ...consoleWorkspace, activeTabId: tabId };
    await tick();
    focusGuacamoleWindow(tabId);
  }

  function closeConsole(tabId: number) {
    if (!consoleWorkspace) return;
    const tabs = consoleWorkspace.tabs.filter((tab) => tab.id !== tabId);
    if (!tabs.length) {
      consoleWorkspace = null;
      dragState = null;
      resizeState = null;
      return;
    }
    const zStack = consoleWorkspace.zStack.filter((id) => id !== tabId);
    const activeTabId =
      tabId === consoleWorkspace.activeTabId ? tabs[tabs.length - 1].id : consoleWorkspace.activeTabId;
    consoleWorkspace = { ...consoleWorkspace, tabs, zStack, activeTabId };
  }

  async function closeWorkspaceTab(tabId: number) {
    closeConsole(tabId);
    const activeTabId = consoleWorkspace?.activeTabId;
    if (activeTabId == null) return;

    // The browser can move focus to the page body when the button is removed.
    await tick();
    if (consoleWorkspace?.mode === 'tabbed' && !consoleWorkspace.minimized &&
        consoleWorkspace.activeTabId === activeTabId && document.activeElement === document.body) {
      focusGuacamoleWindow(activeTabId);
    }
  }

  async function reloadConsoleTab(tabId: number, focus = true): Promise<ConsoleTab | null> {
    if (!consoleWorkspace) return null;
    const targetTab = consoleWorkspace.tabs.find((tab) => tab.id === tabId);
    if (!targetTab) return null;
    const nextTab = reloadedTab(targetTab, focus);
    // A reload opens a fresh console session, which starts unrecorded.
    recordingStates = { ...recordingStates, [targetTab.id]: false };
    consoleWorkspace = {
      ...consoleWorkspace,
      minimized: false,
      tabs: consoleWorkspace.tabs.map((tab) => (tab.id === targetTab.id ? nextTab : tab))
    };
    if (focus) setTimeout(() => focusGuacamoleWindow(targetTab.id), 0);
    return nextTab;
  }

  async function reloadConsole() {
    const activeTab = activeConsoleTab();
    if (!activeTab) return;
    await reloadConsoleTab(activeTab.id);
  }

  function toggleConsoleMaximize() {
    if (!consoleWorkspace) return;

    if (consoleWorkspace.maximized) {
      const restored = clampConsoleBounds(consoleWorkspace.restoreBounds ?? defaultConsoleBounds());
      consoleWorkspace = {
        ...consoleWorkspace,
        ...restored,
        maximized: false,
        minimized: false,
        restoreBounds: restored
      };
      return;
    }

    const currentBounds = {
      x: consoleWorkspace.x,
      y: consoleWorkspace.y,
      width: consoleWorkspace.width,
      height: consoleWorkspace.height
    };
    consoleWorkspace = {
      ...consoleWorkspace,
      ...maximizedConsoleBounds(),
      maximized: true,
      minimized: false,
      restoreBounds: currentBounds
    };
  }

  function toggleConsoleMinimize() {
    if (!consoleWorkspace) return;
    consoleWorkspace = {
      ...consoleWorkspace,
      minimized: !consoleWorkspace.minimized,
      maximized: consoleWorkspace.minimized ? consoleWorkspace.maximized : false
    };
  }

  function beginConsoleDrag(event: PointerEvent) {
    if (!consoleWorkspace || consoleWorkspace.maximized) return;
    if (event.button !== 0) return;
    const target = event.currentTarget as HTMLElement | null;
    target?.setPointerCapture?.(event.pointerId);
    event.preventDefault();
    focusConsoleWorkspace();
    dragState = {
      startX: event.clientX,
      startY: event.clientY,
      originX: consoleWorkspace.x,
      originY: consoleWorkspace.y,
      windowId: null
    };
  }

  function beginConsoleResize(event: PointerEvent) {
    if (!consoleWorkspace || consoleWorkspace.maximized || consoleWorkspace.minimized) return;
    if (event.button !== 0) return;
    event.stopPropagation();
    const target = event.currentTarget as HTMLElement | null;
    target?.setPointerCapture?.(event.pointerId);
    event.preventDefault();
    focusConsoleWorkspace();
    resizeState = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      bounds: consoleWorkspace,
      windowId: null
    };
  }

  function beginFloatingDrag(event: PointerEvent, tabId: number) {
    if (!consoleWorkspace) return;
    const tab = consoleWorkspace.tabs.find((candidate) => candidate.id === tabId);
    if (!tab || tab.floating.maximized) return;
    if (event.button !== 0) return;
    const target = event.currentTarget as HTMLElement | null;
    target?.setPointerCapture?.(event.pointerId);
    event.preventDefault();
    bringFloatingWindowToFront(tabId);
    setTimeout(() => focusGuacamoleWindow(tabId), 0);
    dragState = {
      startX: event.clientX,
      startY: event.clientY,
      originX: tab.floating.x,
      originY: tab.floating.y,
      windowId: tabId
    };
  }

  function beginFloatingResize(event: PointerEvent, tabId: number, corner: FloatingCorner) {
    if (!consoleWorkspace) return;
    const tab = consoleWorkspace.tabs.find((candidate) => candidate.id === tabId);
    if (!tab || tab.floating.minimized || resizeState || event.button !== 0) return;
    event.stopPropagation();
    const target = event.currentTarget as HTMLElement | null;
    target?.setPointerCapture?.(event.pointerId);
    event.preventDefault();
    bringFloatingWindowToFront(tabId);
    resizeState = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      bounds: tab.floating,
      windowId: tabId,
      corner
    };
  }

  function resizeFloatingWindow(
    tabId: number, start: ConsoleBounds, corner: FloatingCorner, dx: number, dy: number
  ) {
    const current = consoleWorkspace?.tabs.find((tab) => tab.id === tabId)?.floating;
    if (!current) return;
    const area = floatingConsoleArea();
    const right = start.x + start.width;
    const fromLeft = corner === 'left';
    const maxWidth = fromLeft ? right - area.x : area.x + area.width - start.x;
    const maxHeight = area.y + area.height - start.y;
    const width = Math.min(Math.max(FLOATING_MIN_WIDTH, start.width + (fromLeft ? -dx : dx)), maxWidth);
    const height = Math.min(Math.max(FLOATING_MIN_HEIGHT, start.height + dy), maxHeight);
    if (width === current.width && height === current.height) return;
    updateFloatingWindow(tabId, {
      x: fromLeft ? right - width : start.x,
      y: start.y,
      width,
      height,
      maximized: false
    });
  }

  function resizeFloatingWithArrow(event: KeyboardEvent, tab: ConsoleTab, corner: FloatingCorner) {
    const step = 24;
    const dx = event.key === 'ArrowLeft' ? -step : event.key === 'ArrowRight' ? step : 0;
    const dy = event.key === 'ArrowUp' ? -step : event.key === 'ArrowDown' ? step : 0;
    if (!dx && !dy) return;
    event.preventDefault();
    bringFloatingWindowToFront(tab.id);
    resizeFloatingWindow(tab.id, tab.floating, corner, dx, dy);
  }

  function handleWindowPointerMove(event: PointerEvent) {
    if (dragState && consoleWorkspace) {
      const drag = dragState;
      if (drag.windowId == null) {
        consoleWorkspace = {
          ...consoleWorkspace,
          ...clampConsoleBounds({
            x: drag.originX + (event.clientX - drag.startX),
            y: drag.originY + (event.clientY - drag.startY),
            width: consoleWorkspace.width,
            height: consoleWorkspace.height
          })
        };
      } else {
        const tab = consoleWorkspace.tabs.find((candidate) => candidate.id === drag.windowId);
        if (tab) {
          const next = fitFloatingBounds({
            x: drag.originX + (event.clientX - drag.startX),
            y: drag.originY + (event.clientY - drag.startY),
            width: tab.floating.width,
            height: tab.floating.height
          }, floatingConsoleArea());
          updateFloatingWindow(drag.windowId, next);
        }
      }
    }

    if (resizeState && resizeState.pointerId === event.pointerId && consoleWorkspace) {
      const resize = resizeState;
      const dx = event.clientX - resize.startX;
      const dy = event.clientY - resize.startY;
      if (resize.windowId == null) {
        consoleWorkspace = {
          ...consoleWorkspace,
          ...clampConsoleBounds({
            x: consoleWorkspace.x,
            y: consoleWorkspace.y,
            width: resize.bounds.width + dx,
            height: resize.bounds.height + dy
          })
        };
      } else {
        resizeFloatingWindow(resize.windowId, resize.bounds, resize.corner, dx, dy);
      }
    }
  }

  function stopWindowPointerTracking(event?: PointerEvent) {
    dragState = null;
    if (!event || resizeState?.pointerId === event.pointerId) resizeState = null;
  }

  function fitFloatingWindowsToViewport() {
    if (!consoleWorkspace) return;
    if (consoleWorkspace.mode === 'floating') stopWindowPointerTracking();
    const area = floatingConsoleArea();
    consoleWorkspace = {
      ...consoleWorkspace,
      // #513 — a maximized window keeps covering the full viewport as it
      // resizes; normal windows stay inside the floating area.
      // #597 — a non-maximized tabbed window is re-clamped on-screen too.
      ...(consoleWorkspace.mode === 'tabbed'
        ? consoleWorkspace.maximized
          ? maximizedConsoleBounds()
          : clampConsoleBounds(consoleWorkspace)
        : {}),
      tabs: consoleWorkspace.tabs.map((tab) => ({
        ...tab,
        floating: {
          ...tab.floating,
          ...(tab.floating.maximized ? maximizedConsoleBounds() : fitFloatingBounds(tab.floating, area))
        }
      }))
    };
  }

  // #774: the tab and the route announcer name the open lab; a previous
  // lab's name never shows while the next one loads (the path stands in).
  $: documentTitle = labEditorTitle($labState.labId === labId ? $labState.meta?.name : null, labId);

</script>

<svelte:head>
  <title>{documentTitle}</title>
</svelte:head>

<svelte:window
  on:pointermove={handleWindowPointerMove}
  on:pointerup={stopWindowPointerTracking}
  on:pointercancel={stopWindowPointerTracking}
  on:resize={fitFloatingWindowsToViewport}
/>

<div class="flex h-screen flex-1 flex-col overflow-hidden bg-gray-900">
  {#if isLabIndexRoute}
    <header class="flex h-14 shrink-0 items-center justify-between border-b border-gray-700 bg-gray-800 px-4">
      <div class="flex items-center gap-4">
        <button on:click={() => goto('/labs')} class="text-gray-400 hover:text-white">← Back</button>
        <span class="font-bold">Labs</span>
      </div>
      <div class="flex items-center gap-3">
        {#if assistantStatus?.enabled}
          <button
            type="button"
            class={compactActionButtonClass}
            aria-pressed={assistantOpen}
            aria-controls="lab-assistant-panel"
            title="Design a lab with the assistant"
            on:click={() => (assistantOpen = !assistantOpen)}
            data-testid="toggle-lab-assistant"
          >
            <Sparkles class="h-4 w-4" aria-hidden="true" />Assistant
          </button>
        {/if}
        <div class="text-sm text-gray-400">{rootLabs.length} labs</div>
      </div>
    </header>
  {:else}
    <header id="lab-editor-top-bar" hidden={zenMode} class="shrink-0 px-3 pt-2">
      <div class="flex items-start justify-between gap-3 rounded-2xl border border-gray-800 bg-gray-900/95 px-4 py-1">
        <div class="min-w-0 flex items-start gap-3">
          <button
            on:click={() => goto('/labs')}
            class="inline-flex items-center rounded-md border border-gray-800 bg-gray-950/80 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500/50 hover:text-white"
          >
            ← Labs
          </button>
          <div class="min-w-0">
            <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Lab Editor</div>
            <div class="flex flex-wrap items-center gap-[0.15rem]">
              <h1 class="truncate text-lg font-semibold tracking-tight text-gray-100">{$labState.meta?.name || labId}</h1>
              {#if consoleMode === 'tabbed'}
                <span class={chromePillClass}>{consoleTabCount} consoles</span>
              {/if}
            </div>
            <div class="mt-1 truncate font-mono text-[11px] text-gray-400">{$labState.meta?.path || labId}</div>
          </div>
        </div>

        <div class="ml-auto hidden shrink-0 grid-cols-2 gap-1.5 self-center sm:grid">
          <span class="inline-flex items-center gap-1.5 rounded-md border border-gray-800 bg-gray-950/70 px-2 py-1 text-[10px] tracking-tight text-gray-300">
            <Server class="h-3 w-3 text-gray-400" aria-hidden="true" />
            <span class="text-gray-500">Nodes:</span>
            <span class="font-mono text-gray-100">{nodeList.length}</span>
          </span>
          <span
            class={`inline-flex items-center gap-1.5 rounded-md border bg-gray-950/70 px-2 py-1 text-[10px] tracking-tight ${
              runningNodeCount ? 'border-emerald-500/40 text-emerald-100' : 'border-gray-800 text-gray-300'
            }`}
          >
            <Activity
              class={`h-3 w-3 ${runningNodeCount ? 'text-emerald-300' : 'text-gray-400'}`}
              aria-hidden="true"
            />
            <span class="text-gray-500">Running:</span>
            <span class="font-mono">{runningNodeCount}</span>
          </span>
          <span class="inline-flex items-center gap-1.5 rounded-md border border-gray-800 bg-gray-950/70 px-2 py-1 text-[10px] tracking-tight text-gray-300">
            <NetworkIcon class="h-3 w-3 text-gray-400" aria-hidden="true" />
            <span class="text-gray-500">Networks:</span>
            <span class="font-mono text-gray-100">{networkList.length}</span>
          </span>
          <span class="inline-flex items-center gap-1.5 rounded-md border border-gray-800 bg-gray-950/70 px-2 py-1 text-[10px] tracking-tight text-gray-300">
            <Cpu class="h-3 w-3 text-gray-400" aria-hidden="true" />
            <span class="text-gray-500">vCPU:</span>
            <span class="font-mono text-gray-100">{totalVCpu}</span>
          </span>
        </div>

        {#if assistantStatus?.enabled}
          <button
            type="button"
            class={`${compactActionButtonClass} shrink-0 gap-1.5 self-center`}
            aria-pressed={assistantOpen}
            aria-controls="lab-assistant-panel"
            title="Design a lab with the assistant"
            on:click={() => (assistantOpen = !assistantOpen)}
            data-testid="toggle-lab-assistant"
          >
            <Sparkles class="h-4 w-4" aria-hidden="true" />
            <span class="hidden md:inline">Assistant</span>
          </button>
        {/if}
        <div class="flex shrink-0 flex-col gap-1 self-center" data-testid="lab-header-utility-stack">
          <button
            type="button"
            data-testid="open-recordings"
            aria-label="Lab recordings"
            title="Lab recordings"
            class={`${stackedActionButtonClass} gap-1.5`}
            on:click={() => (recordingsTarget = { nodeId: null })}
          >
            <ListVideo class="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span class="hidden md:inline">Recordings</span>
          </button>
          <button
            type="button"
            data-testid="open-lab-snippets"
            aria-label="Snippets"
            title="Snippets"
            class={`${stackedActionButtonClass} gap-1.5`}
            on:click={() => (labSnippetsOpen = true)}
          >
            <ListChecks class="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span class="hidden md:inline">Snippets</span>
          </button>
        </div>
        <div class="hidden shrink-0 items-center gap-2 md:flex">
          <div class="flex flex-col gap-1 rounded-xl border border-gray-800 bg-gray-950/70 px-3 py-2">
            <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">External console</div>
            <button
              type="button"
              data-testid="external-console-toggle"
              aria-pressed={$externalConsoleStore === 'on'}
              title="Launch consoles in desktop apps via telnet://, vnc://, rdp:// or ssh:// links (http/https open in a new tab using the configured host when enabled). The OS needs a client registered for the scheme; the first click shows the browser's allow prompt."
              class={`inline-flex items-center justify-center gap-1.5 rounded-md border px-2 py-0.5 text-[10px] uppercase tracking-[0.18em] transition ${
                $externalConsoleStore === 'on'
                  ? 'border-blue-500/60 bg-blue-500/20 text-[color:var(--fg-on-accent-soft)]'
                  : 'border-gray-800 bg-gray-900/80 text-gray-400 hover:text-white'
              }`}
              on:click={() => externalConsoleStore.toggle()}
            >
              <ExternalLink class="h-3 w-3" aria-hidden="true" />
              External
            </button>
          </div>
          <div class="flex flex-col gap-1 rounded-xl border border-gray-800 bg-gray-950/70 px-3 py-2">
            <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Console layout</div>
            <div class="inline-flex items-center rounded-md border border-gray-800 bg-gray-900/80 p-0.5">
              <button
                type="button"
                class={`rounded px-2 py-0.5 text-[10px] uppercase tracking-[0.18em] transition ${consoleMode === 'tabbed' ? 'bg-blue-500/20 text-[color:var(--fg-on-accent-soft)]' : 'text-gray-400 hover:text-white'}`}
                aria-pressed={consoleMode === 'tabbed'}
                on:click={() => setConsoleMode('tabbed')}
              >
                Tabbed
              </button>
              <button
                type="button"
                class={`rounded px-2 py-0.5 text-[10px] uppercase tracking-[0.18em] transition ${consoleMode === 'floating' ? 'bg-blue-500/20 text-[color:var(--fg-on-accent-soft)]' : 'text-gray-400 hover:text-white'}`}
                aria-pressed={consoleMode === 'floating'}
                on:click={() => setConsoleMode('floating')}
              >
                Floating
              </button>
            </div>
          </div>
          <div class="rounded-xl border border-gray-800 bg-gray-950/70 px-3 py-2 text-right">
            <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Operator</div>
            <div class="mt-1 text-[11px] text-gray-200">{currentUserLabel}</div>
          </div>
        </div>
      </div>
    </header>
    <div class="flex shrink-0 justify-center">
      <button
        type="button"
        class="flex h-5 w-9 items-center justify-center rounded text-gray-400 hover:bg-gray-800 hover:text-white focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
        aria-label={zenMode ? 'Exit Zen mode' : 'Enter Zen mode'}
        aria-controls="lab-editor-top-bar"
        aria-expanded={!zenMode}
        title={zenMode ? 'Exit Zen mode' : 'Enter Zen mode'}
        on:mousedown={(event) => event.stopPropagation()}
        on:click={toggleZenMode}
      >
        {#if zenMode}
          <ChevronDown class="h-4 w-4" aria-hidden="true" />
        {:else}
          <ChevronUp class="h-4 w-4" aria-hidden="true" />
        {/if}
      </button>
    </div>
  {/if}

  {#if loading}
    <div class="flex flex-1 p-3">
      <div class="animate-pulse flex-1 rounded-2xl border border-gray-800 bg-gray-900/70 p-4">
        <div class="h-full min-h-[26rem] rounded-xl border border-dashed border-gray-800 bg-gray-950/60"></div>
      </div>
    </div>
  {:else if error}
    <div class="flex flex-1 items-center justify-center p-6">
      <div class="max-w-xl rounded-xl border border-red-500/30 bg-red-500/10 p-5 text-red-100">
        <div class="font-medium">{isLabIndexRoute ? 'Unable to load labs' : 'Unable to load lab'}</div>
        <p class="mt-2 text-sm text-red-100/80">{error}</p>
        <button
          class="mt-4 rounded-md border border-red-400/40 px-3 py-2 text-xs uppercase tracking-[0.05em] text-red-100 hover:bg-red-500/10"
          on:click={retryCurrentView}
        >
          Retry
        </button>
      </div>
    </div>
  {:else if isLabIndexRoute}
    <div class="flex min-h-0 flex-1">
      <div class="flex-1 overflow-auto p-6">
        {#if rootLabs.length === 0}
          <div class="rounded-xl border border-gray-800 bg-gray-900 p-6 text-sm text-gray-400">
            No labs were returned by the backend yet.
          </div>
        {:else}
          <div class="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
            {#each rootLabs as lab}
              <button
                on:click={() => openLabFromIndex(lab)}
                class="rounded-lg border border-gray-700 bg-gray-800 p-4 text-left transition hover:border-blue-500 hover:bg-gray-700"
              >
                <div class="font-medium">{lab.file.replace('.json', '').replace('.unl', '')}</div>
                <div class="mt-2 text-xs uppercase tracking-[0.05em] text-gray-500">{lab.path}</div>
                <div class="mt-3 text-sm text-gray-500">{lab.mtime}</div>
              </button>
            {/each}
          </div>
        {/if}
      </div>
      {#if assistantOpen && assistantStatus?.enabled}
        <aside
          id="lab-assistant-panel"
          class="m-6 ml-0 w-[24rem] shrink-0 overflow-hidden rounded-2xl border border-gray-800 bg-gray-900/95"
          aria-label="Lab assistant"
          data-testid="lab-assistant-panel"
        >
          <LabAssistant
            labId={null}
            labName=""
            onClose={() => (assistantOpen = false)}
            onPlan={(plan) => (assistantPlan = plan)}
            onApplied={(result) => {
              assistantOpen = false;
              if (result.kind === 'build') goto(`/labs${result.build.lab.path}`);
            }}
          />
        </aside>
      {/if}
    </div>
  {:else}
    {#if legacyNodes.length}
      <div role="alert" class="mx-3 mb-3 rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-sm text-amber-100">
        <div class="font-medium">Potential legacy networked nodes: {legacyNodes.map((node) => node.name || `Node ${node.node_id}`).join(', ')}</div>
        <p class="mt-1 text-amber-100/80">An administrator should verify the container belongs to this lab, then stop and remove it on the host. Start the node again before creating links.</p>
      </div>
    {/if}
    {#if legacyInspectionUnavailable.length}
      <div role="alert" class="mx-3 mb-3 rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-sm text-amber-100">
        <div class="font-medium">Could not inspect Docker networking: {legacyInspectionUnavailable.map((node) => node.name || `Node ${node.node_id}`).join(', ')}</div>
        <p class="mt-1 text-amber-100/80">Ask an administrator to check Docker connectivity, then retry before creating links.</p>
      </div>
    {/if}
    <div class="relative flex flex-1 overflow-hidden px-3 pb-3">
      <InfoPanelStack
        {labId}
        {zenMode}
        nodesById={$labState.nodes}
        networksById={$labState.networks}
      />
      <div bind:this={canvasContainerEl} class="relative min-w-0 flex-1 overflow-hidden rounded-2xl border border-gray-800 bg-gray-900/70">
        <SvelteFlowProvider>
          {#key labId}
          <TopologyCanvas
            bind:this={canvasRef}
            labId={labId}
            {zenMode}
            {consoleSelectorWindows}
            {consoleMinimizedWindows}
            on:console={(event) => openConsole(event.detail.node, event.detail.mode ?? 'primary')}
            on:recordings={({ detail: { node } }) => (recordingsTarget = { nodeId: node.id, nodeName: node.name })}
            on:snippets={({ detail: { node } }) =>
              (snippetRunsTarget = node ? { nodeId: node.id, nodeName: node.name } : { nodeId: null })}
            on:run-snippet={({ detail }) => void runSnippetOnConsole(detail.node, detail.mode)}
            on:console-select={(event) => handleConsoleRestore(event.detail.tabId)}
            on:console-restore={(event) => handleConsoleRestore(event.detail.tabId)}
            on:console-close={(event) => handleConsoleClose(event.detail.tabId)}
            on:console-maximize={(event) => handleConsoleMaximizeFromBar(event.detail.tabId)}
            on:changed={refreshLabFromCanvas}
            on:link-change={handleLinkChange}
            on:snapshot-needed={() => void loadLab({ blocking: false, reconcileRuntime: false })}
          />
          {/key}
          {#if assistantPlan}
            <LabAssistantOverlay
              bind:this={assistantOverlay}
              plan={assistantPlan}
              currentNodes={Object.values($labState.nodes)}
              currentNetworks={Object.values($labState.networks)}
            />
          {/if}
        </SvelteFlowProvider>
      </div>

      {#if assistantOpen && assistantStatus?.enabled}
        <aside
          id="lab-assistant-panel"
          class="w-[24rem] shrink-0 overflow-hidden rounded-2xl border border-gray-800 bg-gray-900/95"
          aria-label="Lab assistant"
          data-testid="lab-assistant-panel"
        >
          {#key labId}
            <LabAssistant
              labId={isLabIndexRoute ? null : labId}
              labName={$labState.meta?.name || labId}
              labNodes={nodeList.map((node) => ({ id: node.id, name: node.name ?? '' }))}
              labRecordId={$labState.labId === labId ? ($labState.meta?.id ?? null) : null}
              consoleNodeIds={runningConsoleNodes.map((node) => node.id)}
              labRevision={$labState.revision}
              onOpenConsole={(nodeId, mode) => {
                const node = $labState.nodes[nodeId];
                // The server requests an open when this console has no attached relay.
                if (node) void openConsole(node, mode, { builtin: true, focus: false, reconnect: true });
              }}
              onClose={closeAssistant}
              onPlan={(plan) => (assistantPlan = plan)}
              onApplied={(result) => {
                if (result.kind !== 'build') {
                  // The open lab changed: pick up what was saved where it is.
                  void loadLab({ blocking: false });
                  return;
                }
                assistantOpen = false;
                goto(`/labs${result.build.lab.path}`);
              }}
              onShowPlan={() => void assistantOverlay?.focus()}
              request={assistantRequest}
              onRequestTaken={() => (assistantRequest = null)}
            />
          {/key}
        </aside>
      {/if}

      {#if consoleWorkspace && consoleWorkspace.mode === 'tabbed'}
        <div
          role="dialog"
          tabindex="-1"
          aria-label="Console workspace"
          class="pointer-events-auto fixed overflow-hidden rounded-2xl border border-gray-700 bg-gray-900/95 shadow-2xl"
          style={`left: ${consoleWorkspace.x}px; top: ${consoleWorkspace.y}px; width: ${consoleWorkspace.width}px; height: ${consoleWorkspace.height}px; z-index: 50; display: ${consoleWorkspace.minimized ? 'none' : 'flex'};`}
          on:pointerdown={focusConsoleWorkspace}
        >
          <div class="flex h-full w-full flex-col">
            <div
              role="toolbar"
              aria-label="Console workspace controls"
              tabindex="-1"
              class={`flex flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b border-gray-800 bg-gray-900/95 px-3 py-1 backdrop-blur ${consoleWorkspace.maximized ? 'cursor-default' : 'cursor-move'}`}
              on:pointerdown={beginConsoleDrag}
            >
              <div class="flex items-center gap-2.5">
                <div class="flex items-center gap-2">
                  <button
                    class="h-3 w-3 rounded-full bg-red-400 transition hover:bg-red-300"
                    aria-label="Close console workspace"
                    on:pointerdown|stopPropagation
                    on:click={() => (consoleWorkspace = null)}
                  ></button>
                  <button
                    class="h-3 w-3 rounded-full bg-amber-300 transition hover:bg-amber-200"
                    aria-label={consoleWorkspace.minimized ? 'Restore console workspace' : 'Minimize console workspace'}
                    on:pointerdown|stopPropagation
                    on:click={toggleConsoleMinimize}
                  ></button>
                  <button
                    class="h-3 w-3 rounded-full bg-emerald-400 transition hover:bg-emerald-300"
                    aria-label={consoleWorkspace.maximized ? 'Restore console workspace' : 'Maximize console workspace'}
                    on:pointerdown|stopPropagation
                    on:click={toggleConsoleMaximize}
                  ></button>
                  <button
                    type="button"
                    aria-label="Open console in a new tab"
                    title="Open console in a new tab"
                    data-testid="console-popout"
                    class="ml-0.5 inline-flex items-center justify-center rounded-md border border-gray-700 bg-gray-950 px-1 py-[2px] text-gray-300 hover:border-blue-500 hover:text-white disabled:cursor-not-allowed disabled:opacity-40"
                    on:pointerdown|stopPropagation
                    on:click={() =>
                      activeConsoleTabState &&
                      popOutConsoleTab(activeConsoleTabState.nodeId, activeConsoleTabState.mode)}
                    disabled={!activeConsoleTabState}
                  ><ExternalLink class="h-3 w-3" aria-hidden="true" /></button>
                </div>
                <div class="flex items-baseline gap-2">
                  <span class="text-[9px] uppercase tracking-[0.05em] text-gray-500">Console</span>
                  <span class="whitespace-nowrap text-sm font-semibold leading-none text-gray-100">{activeConsoleTabState?.nodeName || 'No console selected'}</span>
                </div>
              </div>
              <div class="flex min-w-0 flex-wrap items-center gap-2">
                <!-- #513 — the displayed node's last-polled usage, kept
                     compact for the thin bar. usageByNode is read directly so
                     the block re-renders when a poll lands. -->
                {#if activeConsoleTabState && usageByNode[activeConsoleTabState.nodeId]}
                  {@const usage = usageByNode[activeConsoleTabState.nodeId]}
                  <span
                    class="mr-1 flex items-center gap-2 text-[10px] leading-none text-gray-400"
                    data-testid="console-usage-stats"
                  >
                    <span class="inline-flex items-center gap-1" title="CPU usage (polled every few seconds)">
                      <Cpu class="h-3 w-3 text-sky-300" aria-hidden="true" />{usage.cpu}%
                    </span>
                    <span class="inline-flex items-center gap-1" title="Memory usage (last-polled RSS)">
                      <MemoryStick class="h-3 w-3 text-violet-300" aria-hidden="true" />{fmtUsageGb(usage.ram)}
                    </span>
                    <span class="inline-flex items-center gap-1" title="Disk usage (last-polled footprint)">
                      <HardDrive class="h-3 w-3 text-amber-300" aria-hidden="true" />{formatDiskBytes(usage.disk)}
                    </span>
                  </span>
                {/if}
                {#if activeConsoleTabState && isRecordedTab(activeConsoleTabState)}
                  <RecordButton
                    recording={!!recordingStates[activeConsoleTabState.id]}
                    onToggle={() => activeConsoleTabState && toggleRecording(activeConsoleTabState)}
                  />
                  <SnippetRunButton
                    nodeName={activeConsoleTabState.nodeName}
                    onRun={() => activeConsoleTabState && openSnippetRunner(activeConsoleTabState)}
                  />
                  {#if assistantStatus?.enabled && activeConsoleTabState.mode === 'primary'}
                    <AskAssistantButton
                      nodeName={activeConsoleTabState.nodeName}
                      blockedReason={askOutputBlockedReason(assistantStatus)}
                      onAsk={() => activeConsoleTabState && askAboutOutput(activeConsoleTabState)}
                    />
                  {/if}
                {/if}
                {#if activeConsoleTabState}
                  {@const tab = activeConsoleTabState}
                  <button
                    type="button"
                    aria-label={`Recordings for ${tab.nodeName}`}
                    title="Console recordings"
                    class={compactIconButtonClass}
                    on:pointerdown|stopPropagation
                    on:click={() => (recordingsTarget = { nodeId: tab.nodeId, nodeName: tab.nodeName })}
                  ><ListVideo class="h-3.5 w-3.5" aria-hidden="true" /></button>
                {/if}
                <label class="sr-only" for="console-node-select">Console target</label>
                <select
                  id="console-node-select"
                  class="rounded-md border border-gray-700 bg-gray-950 px-2 py-[3px] text-[10px] uppercase tracking-[0.18em] text-gray-300 outline-none hover:border-blue-500"
                  value={activeConsoleTabState?.nodeId ?? ''}
                  on:pointerdown|stopPropagation
                  on:click|stopPropagation
                  on:change={handleConsoleNodeChange}
                >
                  <option value="" disabled selected={activeConsoleTabState == null}>Select</option>
                  {#each runningConsoleNodes as node}
                    <option value={node.id}>{node.name}</option>
                  {/each}
                </select>
                <button
                  type="button"
                  aria-label="Reload console"
                  title="Reload console"
                  class="inline-flex items-center justify-center rounded-md border border-gray-700 bg-gray-950 px-1.5 py-[3px] text-gray-300 hover:border-blue-500 hover:text-white disabled:cursor-not-allowed disabled:opacity-40"
                  on:pointerdown|stopPropagation
                  on:click={reloadConsole}
                  disabled={activeConsoleTabState == null}
                >
                  <RefreshCw class="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
            <div class="flex min-h-0 flex-1 flex-col bg-gray-950">
              <div class="flex items-center gap-1 overflow-x-auto border-b border-gray-800 bg-gray-950/90 px-3 py-1">
                {#each consoleWorkspace.tabs as tab (tab.id)}
                  <div class={`flex items-center gap-0.5 rounded-md border ${tab.id === consoleWorkspace.activeTabId ? 'border-blue-500 bg-blue-500/10 text-[color:var(--fg-on-accent-soft)]' : 'border-gray-700 bg-gray-900 text-gray-300 hover:border-blue-500 hover:text-white'}`}>
                    <button
                      type="button"
                      class="px-2 py-0.5 text-[10px] uppercase tracking-[0.18em]"
                      on:pointerdown|stopPropagation={() => allowConsoleFocus(tab.id)}
                      on:click={() => selectConsoleTab(tab.id)}
                    >
                      {#if recordingStates[tab.id]}
                        <span
                          class="mr-1 inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-red-500 align-middle"
                          title="Recording in progress — press the record button in the console window to stop"
                        ></span>
                      {/if}
                      {#if $consoleLeases[consoleLeaseKey(tab.nodeId, tab.mode)]}
                        <span
                          class="mr-1 inline-block h-1.5 w-1.5 rounded-full bg-amber-400 align-middle"
                          title="Keys are ignored while the AI agent or a snippet uses this console"
                          data-testid="console-lease-tab-dot"
                        ></span>
                      {/if}
                      {tab.nodeName}
                    </button>
                    <button
                      type="button"
                      class="pr-1.5 text-gray-500 hover:text-red-400"
                      aria-label={`Close ${tab.nodeName}`}
                      on:pointerdown|stopPropagation
                      on:click={() => closeWorkspaceTab(tab.id)}
                    >
                      ×
                    </button>
                  </div>
                {/each}
              </div>
              <div class="relative min-h-0 flex-1 border-t border-gray-950 bg-black">
                {#each consoleWorkspace.tabs as tab (tab.id)}
                  <div
                    role="presentation"
                    class={`absolute inset-0 h-full w-full ${tab.id === consoleWorkspace.activeTabId ? 'block' : 'hidden'}`}
                    on:mouseenter={() => {
                      if (tab.focusGuard) return;
                      if (consoleWorkspace?.activeTabId !== tab.id) {
                        selectConsoleTab(tab.id);
                      } else {
                        focusGuacamoleWindow(tab.id);
                      }
                    }}
                  >
                    <ConsoleLeaseBanner
                      lease={$consoleLeases[consoleLeaseKey(tab.nodeId, tab.mode)]}
                      label={`Console lease for ${tab.nodeName}`}
                      {labId}
                      nodeId={tab.nodeId}
                      consoleRole={tab.mode}
                    />
                    <iframe
                      title={`Guacamole console for ${tab.nodeName}`}
                      src={tab.src}
                      data-console-tab-id={tab.id}
                      tabindex="-1"
                      class="h-full w-full border-0"
                      use:trackConsoleFocus={{ tab, rememberTarget: true }}
                      on:load={() => {
                        if (!tab.focusGuard && consoleWorkspace?.activeTabId === tab.id) {
                          focusGuacamoleWindow(tab.id);
                        }
                      }}
                    ></iframe>
                  </div>
                {/each}
              </div>
            </div>
          </div>
          {#if !consoleWorkspace.maximized && !consoleWorkspace.minimized}
            <button
              class="absolute bottom-0 right-0 h-5 w-5 cursor-nwse-resize bg-transparent"
              aria-label="Resize console workspace"
              on:pointerdown={beginConsoleResize}
            ></button>
          {/if}
        </div>
      {:else if consoleWorkspace && consoleWorkspace.mode === 'floating'}
        {#each consoleWorkspace.tabs as tab (tab.id)}
          {@const stackIndex = consoleWorkspace.zStack.indexOf(tab.id)}
          {@const zIndex = 50 + (stackIndex < 0 ? 0 : stackIndex)}
          <div
            role="dialog"
            tabindex="-1"
            aria-label={`Console window for ${tab.nodeName}`}
            class="pointer-events-auto fixed overflow-hidden rounded-2xl border border-gray-700 bg-gray-900/95 shadow-2xl"
            style={`left: ${tab.floating.x}px; top: ${tab.floating.y}px; width: ${tab.floating.width}px; height: ${tab.floating.height}px; z-index: ${zIndex}; display: ${tab.floating.minimized ? 'none' : 'flex'};`}
            on:pointerdown|capture={() => allowConsoleFocus(tab.id)}
            on:pointerdown={() => {
              bringFloatingWindowToFront(tab.id);
              setTimeout(() => focusGuacamoleWindow(tab.id), 0);
            }}
          >
            <div class="flex h-full w-full flex-col">
              <div
                role="toolbar"
                aria-label={`Controls for ${tab.nodeName} console`}
                tabindex="-1"
                class={`flex flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b border-gray-800 bg-gray-900/95 px-3 py-1 backdrop-blur ${tab.floating.maximized ? 'cursor-default' : 'cursor-move'}`}
                on:pointerdown={(event) => beginFloatingDrag(event, tab.id)}
              >
                <div class="flex min-w-0 items-center gap-2.5">
                  <div class="flex shrink-0 items-center gap-2">
                    <button
                      class="h-3 w-3 rounded-full bg-red-400 transition hover:bg-red-300"
                      aria-label={`Close ${tab.nodeName} console`}
                      on:pointerdown|stopPropagation
                      on:click={() => closeFloatingWindow(tab.id)}
                    ></button>
                    <button
                      class="h-3 w-3 rounded-full bg-amber-300 transition hover:bg-amber-200"
                      aria-label={tab.floating.minimized ? `Restore ${tab.nodeName} console` : `Minimize ${tab.nodeName} console`}
                      on:pointerdown|stopPropagation
                      on:click={() => toggleFloatingMinimize(tab.id)}
                    ></button>
                    <button
                      type="button"
                      class="h-3 w-3 rounded-full bg-emerald-400 transition hover:bg-emerald-300"
                      aria-label={tab.floating.maximized ? `Restore ${tab.nodeName} console` : `Maximize ${tab.nodeName} console`}
                      title={tab.floating.maximized ? 'Restore opening size' : 'Maximize'}
                      on:pointerdown|stopPropagation
                      on:click={() => toggleFloatingMaximize(tab.id)}
                    ></button>
                    <button
                      type="button"
                      aria-label={`Open ${tab.nodeName} console in a new tab`}
                      title="Open console in a new tab"
                      data-testid={`console-popout-${tab.nodeName}`}
                      class="ml-0.5 inline-flex items-center justify-center rounded-md border border-gray-700 bg-gray-950 px-1 py-[2px] text-gray-300 hover:border-blue-500 hover:text-white"
                      on:pointerdown|stopPropagation
                      on:click={() => popOutConsoleTab(tab.nodeId, tab.mode)}
                    ><ExternalLink class="h-3 w-3" aria-hidden="true" /></button>
                  </div>
                  <div class="flex min-w-0 items-baseline gap-2">
                    <span class="shrink-0 text-[9px] uppercase tracking-[0.05em] text-gray-500">Console</span>
                    <span class="truncate text-sm font-semibold leading-none text-gray-100">{tab.nodeName}</span>
                  </div>
                </div>
                <div class="flex min-w-0 flex-wrap items-center gap-2">
                  <!-- #513 — same compact usage readout as the tabbed bar. -->
                  {#if usageByNode[tab.nodeId]}
                    {@const usage = usageByNode[tab.nodeId]}
                    <span
                      class="mr-1 flex items-center gap-2 text-[10px] leading-none text-gray-400"
                      data-testid="console-usage-stats"
                    >
                      <span class="inline-flex items-center gap-1" title="CPU usage (polled every few seconds)">
                        <Cpu class="h-3 w-3 text-sky-300" aria-hidden="true" />{usage.cpu}%
                      </span>
                      <span class="inline-flex items-center gap-1" title="Memory usage (last-polled RSS)">
                        <MemoryStick class="h-3 w-3 text-violet-300" aria-hidden="true" />{fmtUsageGb(usage.ram)}
                      </span>
                      <span class="inline-flex items-center gap-1" title="Disk usage (last-polled footprint)">
                        <HardDrive class="h-3 w-3 text-amber-300" aria-hidden="true" />{formatDiskBytes(usage.disk)}
                      </span>
                    </span>
                  {/if}
                  {#if isRecordedTab(tab)}
                    <RecordButton
                      recording={!!recordingStates[tab.id]}
                      onToggle={() => toggleRecording(tab)}
                    />
                    <SnippetRunButton nodeName={tab.nodeName} onRun={() => openSnippetRunner(tab)} />
                    {#if assistantStatus?.enabled && tab.mode === 'primary'}
                      <AskAssistantButton
                        nodeName={tab.nodeName}
                        blockedReason={askOutputBlockedReason(assistantStatus)}
                        onAsk={() => askAboutOutput(tab)}
                      />
                    {/if}
                  {/if}
                  <button
                    type="button"
                    aria-label={`Recordings for ${tab.nodeName}`}
                    title="Console recordings"
                    class={compactIconButtonClass}
                    on:pointerdown|stopPropagation
                    on:click={() => (recordingsTarget = { nodeId: tab.nodeId, nodeName: tab.nodeName })}
                  ><ListVideo class="h-3.5 w-3.5" aria-hidden="true" /></button>
                  <button
                    type="button"
                    aria-label={`Reload ${tab.nodeName} console`}
                    title="Reload console"
                    class="inline-flex items-center justify-center rounded-md border border-gray-700 bg-gray-950 px-1.5 py-[3px] text-gray-300 hover:border-blue-500 hover:text-white"
                    on:pointerdown|stopPropagation
                    on:click={() => reloadFloatingConsole(tab.id)}
                  >
                    <RefreshCw class="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
              <div
                role="presentation"
                class="relative min-h-0 flex-1 border-t border-gray-950 bg-black"
                on:mouseenter={() => { if (!tab.focusGuard) focusGuacamoleWindow(tab.id); }}
              >
                <ConsoleLeaseBanner
                  lease={$consoleLeases[consoleLeaseKey(tab.nodeId, tab.mode)]}
                  label={`Console lease for ${tab.nodeName}`}
                  {labId}
                  nodeId={tab.nodeId}
                  consoleRole={tab.mode}
                />
                <iframe
                  title={`Guacamole console for ${tab.nodeName}`}
                  src={tab.src}
                  data-console-tab-id={tab.id}
                  tabindex="-1"
                  class="h-full w-full border-0"
                  use:trackConsoleFocus={{ tab }}
                  on:load={() => { if (!tab.focusGuard) focusGuacamoleWindow(tab.id); }}
                ></iframe>
              </div>
            </div>
            {#each FLOATING_CORNERS as corner (corner)}
              <button
                type="button"
                class={`absolute bottom-0 h-7 w-7 touch-none bg-transparent after:pointer-events-none after:absolute after:bottom-1.5 after:h-2.5 after:w-2.5 after:border-b-2 after:border-gray-500 hover:after:border-gray-200 ${corner === 'left' ? 'left-0 cursor-nesw-resize after:left-1.5 after:border-l-2' : 'right-0 cursor-nwse-resize after:right-1.5 after:border-r-2'}`}
                aria-label={`Resize ${tab.nodeName} console from bottom ${corner}`}
                on:pointerdown={(event) => beginFloatingResize(event, tab.id, corner)}
                on:lostpointercapture={stopWindowPointerTracking}
                on:keydown={(event) => resizeFloatingWithArrow(event, tab, corner)}
              ></button>
            {/each}
          </div>
        {/each}
      {/if}
    </div>
  {/if}
</div>

{#if recordingsTarget}
  <RecordingsPanel {labId}
    labName={$labState.meta?.name || labId}
    {...recordingsTarget}
    onClose={() => (recordingsTarget = null)}
    onSummarize={assistantStatus?.enabled && !isLabIndexRoute ? summarizeRecording : null}
    summarizeBlockedReason={summarizeBlockedReason(assistantStatus)}
  />
{/if}

{#if labSnippetsOpen}
  <LabSnippetsPanel
    {labId}
    nodes={nodeList}
    canManage={$authStore.user?.role === 'admin'}
    onClose={() => (labSnippetsOpen = false)}
    onHistory={() => {
      labSnippetsOpen = false;
      snippetRunsTarget = { nodeId: null };
    }}
    onRun={(node, mode, snippetId) => {
      labSnippetsOpen = false;
      void runSnippetOnConsole(node, mode, snippetId);
    }}
  />
{/if}

{#if snippetRunnerTab}
  {@const tab = snippetRunnerTab}
  {#key snippetRunnerSequence}
    <SnippetRunner
      {labId}
      labName={$labState.meta?.name || labId}
      nodeId={tab.nodeId}
      nodeName={tab.nodeName}
      consoleRole={tab.mode}
      attachment={tab.attachment}
      {initialSnippetId}
      onClose={() => (snippetRunnerTabId = null)}
      onViewRun={(runId) => {
        snippetRunsTarget = { nodeId: tab.nodeId, nodeName: tab.nodeName, runId };
        snippetRunnerTabId = null;
      }}
    />
  {/key}
{/if}

{#if snippetRunsTarget}
  <SnippetRunsPanel
    {labId}
    labName={$labState.meta?.name || labId}
    nodeId={snippetRunsTarget.nodeId}
    nodeName={snippetRunsTarget.nodeName}
    initialRunId={snippetRunsTarget.runId ?? null}
    onClose={() => (snippetRunsTarget = null)}
  />
{/if}

<style>
  .console-rail-label {
    writing-mode: vertical-rl;
    transform: rotate(180deg);
  }
</style>
