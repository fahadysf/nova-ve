<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts" context="module">
  import type { NetworkModalType } from '$lib/services/networkSharing';
  import type { LinkStyle, NodeData } from '$lib/types';

  export type CanvasMenu = {
    x: number;
    y: number;
    targetId: string;
    targetType: 'node' | 'network' | 'edge' | 'port' | 'pane';
  };

  export type CanvasNetworkPaletteItem = {
    kind: 'network';
    title: string;
    subtitle: string;
    networkType: NetworkModalType;
  };

  export type CanvasNodeMenuAction =
    | 'start' | 'stop' | 'wipe' | 'iol-snapshot' | 'iol-export' | 'nvram-recovery'
    | 'purge-backups' | 'delete' | 'console' | 'recordings' | 'snippets' | 'run-snippet';

  export interface CanvasMenuActions {
    close: () => void;
    keyDown: (event: KeyboardEvent) => void;
    addNodeHere: () => void;
    addNetworkHere: (item: CanvasNetworkPaletteItem) => void;
    focus: (id: string | null) => void;
    nodeInfo: (id: string) => void;
    editNode: (id: string) => void;
    nodeAction: (action: CanvasNodeMenuAction, id: string, mode?: 'primary' | 'second') => void;
    configBackups: (node: NodeData) => void;
    networkInfo: (id: string) => void;
    configureNetwork: (id: string) => void;
    dhcp: (id: string, enable: boolean) => void;
    shareNetwork: (id: string, shared: boolean) => void;
    deleteNetwork: (id: string) => void;
    inspectLink: (id: string, section: 'appearance' | 'capture') => void;
    linkStyle: (id: string, style: LinkStyle) => void;
    deleteLink: (id: string) => void;
  }
</script>

<script lang="ts">
  import {
    Archive, Check, Download, Eraser, History, Info, ListVideo, LoaderCircle, LocateFixed,
    Monitor, Pencil, Play, Plus, Power, PowerOff, Save, Settings2, Share2, SlidersHorizontal,
    Square, SquareTerminal, Trash2,
  } from 'lucide-svelte';
  import type { CanvasHistoryDirection, CanvasHistoryState } from '$lib/services/canvasHistory';
  import { nodeOffersSnippetRun } from '$lib/services/consoleSnippetUi';
  import { anchoredMenu } from '$lib/services/menuPlacement';
  import {
    dhcpEnabled, dhcpToggle, LEASES_KEPT_NOTE, networkConfigurable, networkKind, ONE_DHCP_SERVER_NOTE,
  } from '$lib/services/networkDhcp';
  import { networkSharing } from '$lib/services/networkSharing';
  import type { NetworkData } from '$lib/types';

  export let menu: CanvasMenu;
  export let menuNode: NodeData | null;
  export let menuNetwork: NetworkData | null;
  export let networkPaletteItems: CanvasNetworkPaletteItem[];
  export let iolSnapshotPending: Readonly<Record<number, boolean>>;
  export let iolExportPending: Readonly<Partial<Record<number, AbortController>>>;
  export let dhcpPending: Readonly<Record<number, boolean>>;
  export let nodePurgeBusy: boolean;
  export let canCaptureSnapshot: boolean;
  export let hasSnapshots: boolean;
  export let hasConfigBackups: boolean;
  export let actions: CanvasMenuActions;
  export let historyState: CanvasHistoryState | null = null;
  export let onHistoryTravel: (direction: CanvasHistoryDirection) => void = () => {};

  $: menuSharing = menuNetwork ? networkSharing(menuNetwork) : null;
  $: menuSnippetRoles = menuNode
    ? (['primary', 'second'] as const).filter((role) => nodeOffersSnippetRun(menuNode, role))
    : [];
  $: menuConfigurable = menuNetwork ? networkConfigurable(menuNetwork) : false;
  $: menuDhcp = menuNetwork ? dhcpToggle(menuNetwork) : null;
  $: menuDhcpPending = menuNetwork ? dhcpPending[menuNetwork.id] === true : false;
  $: undoLabel = historyState?.undoLabel ? `Undo ${historyState.undoLabel}` : 'Undo';
  $: redoLabel = historyState?.redoLabel ? `Redo ${historyState.redoLabel}` : 'Redo';

  function travelHistory(direction: CanvasHistoryDirection) {
    actions.close();
    onHistoryTravel(direction);
  }

  function consolePillLabel(mode: NodeData['console'] | null | undefined): string {
    if (!mode) return '';
    return mode === 'serial' ? 'telnet' : mode;
  }
</script>

<div
  role="menu"
  tabindex="-1"
  class="fixed z-30 min-w-44 rounded-lg border border-gray-700 bg-gray-900/95 p-1 shadow-xl shadow-black/30 backdrop-blur"
  use:anchoredMenu={{ x: menu.x, y: menu.y }}
  on:keydown|stopPropagation={actions.keyDown}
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
      on:click|preventDefault|stopPropagation={actions.addNodeHere}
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
        on:click|preventDefault|stopPropagation={() => actions.addNetworkHere(item)}
      >
        <span>{item.title}</span>
      </button>
    {/each}
    {#if historyState}
      <div class="mx-2 my-1 border-t border-gray-700"></div>
      <button
        type="button"
        role="menuitem"
        class="menu-item disabled:cursor-not-allowed disabled:opacity-50"
        data-testid="pane-menu-undo"
        title={undoLabel}
        aria-keyshortcuts="Control+Z Meta+Z"
        disabled={historyState.pending || !historyState.canUndo}
        on:click|preventDefault|stopPropagation={() => travelHistory('undo')}
      >
        <span class="max-w-40 truncate">{undoLabel}</span>
        <kbd class="shrink-0 text-[9px] text-gray-400" aria-hidden="true">Ctrl/Cmd+Z</kbd>
      </button>
      <button
        type="button"
        role="menuitem"
        class="menu-item disabled:cursor-not-allowed disabled:opacity-50"
        data-testid="pane-menu-redo"
        title={redoLabel}
        aria-keyshortcuts="Control+Shift+Z Meta+Shift+Z"
        disabled={historyState.pending || !historyState.canRedo}
        on:click|preventDefault|stopPropagation={() => travelHistory('redo')}
      >
        <span class="max-w-40 truncate">{redoLabel}</span>
        <kbd class="shrink-0 text-[9px] text-gray-400" aria-hidden="true">Ctrl/Cmd+Shift+Z</kbd>
      </button>
      <div class="max-w-56 px-2 pb-1 pt-0.5 text-[10px] text-gray-400">
        Undo covers moves, node names, and link styles.
      </div>
    {/if}
  {/if}
  {#if menu?.targetType === 'node'}
    <button type="button" class="menu-item" data-testid="node-menu-focus" on:click|preventDefault|stopPropagation={() => actions.focus(menu?.targetId ?? null)}>
      <span>Focus</span><LocateFixed class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
    </button>
    <button type="button" class="menu-item" data-testid="node-menu-info" on:click|preventDefault|stopPropagation={() => actions.nodeInfo(menu?.targetId ?? '')}>
      <span>Node Info</span><Info class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
    </button>
    <button type="button" class="menu-item" on:click|preventDefault|stopPropagation={() => actions.nodeAction('start', menu?.targetId ?? '')}>
      <span>Start</span><Play class="h-3.5 w-3.5 text-gray-400" />
    </button>
    <button type="button" class="menu-item" on:click|preventDefault|stopPropagation={() => actions.nodeAction('stop', menu?.targetId ?? '')}>
      <span>Stop</span><Square class="h-3.5 w-3.5 text-gray-400" />
    </button>
    {#if menuNode && canCaptureSnapshot}
      <button
        type="button"
        class="menu-item disabled:cursor-not-allowed disabled:opacity-50"
        data-testid="node-menu-iol-snapshot"
        disabled={iolSnapshotPending[menuNode.id] === true}
        aria-busy={iolSnapshotPending[menuNode.id] === true}
        on:click|preventDefault|stopPropagation={() => actions.nodeAction('iol-snapshot', menu?.targetId ?? '')}
      >
        <span>{iolSnapshotPending[menuNode.id] === true ? 'Saving snapshot…' : 'Save snapshot'}</span>
        {#if iolSnapshotPending[menuNode.id] === true}
          <LoaderCircle class="h-3.5 w-3.5 animate-spin text-gray-400" aria-hidden="true" />
        {:else}
          <Save class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
        {/if}
      </button>
    {/if}
    {#if menuNode && hasSnapshots}
      <button
        type="button"
        class="menu-item disabled:cursor-not-allowed disabled:opacity-50"
        data-testid="node-menu-iol-export"
        disabled={Boolean(iolExportPending[menuNode.id])}
        aria-busy={Boolean(iolExportPending[menuNode.id])}
        on:click|preventDefault|stopPropagation={() => actions.nodeAction('iol-export', menu?.targetId ?? '')}
      >
        <span>{iolExportPending[menuNode.id] ? 'Exporting snapshot…' : 'Export snapshot'}</span>
        {#if iolExportPending[menuNode.id]}
          <LoaderCircle class="h-3.5 w-3.5 animate-spin text-gray-400" aria-hidden="true" />
        {:else}
          <Download class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
        {/if}
      </button>
    {/if}
    {#if menuNode && hasSnapshots}
      <button
        type="button"
        class="menu-item"
        data-testid="node-menu-nvram-recovery"
        on:click|preventDefault|stopPropagation={() => actions.nodeAction('nvram-recovery', menu?.targetId ?? '')}
      >
        <span>NVRAM recovery…</span><Archive class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
      </button>
    {/if}
    <button type="button" class="menu-item" on:click|preventDefault|stopPropagation={() => actions.nodeAction('wipe', menu?.targetId ?? '')}>
      <span>Wipe</span><Eraser class="h-3.5 w-3.5 text-gray-400" />
    </button>
    {#if menuNode && menuNode.status === 0 && !menuNode.transientStatus}
      <button
        type="button"
        class="menu-item disabled:cursor-not-allowed disabled:opacity-50"
        data-testid="node-menu-purge-backups"
        disabled={nodePurgeBusy}
        on:click|preventDefault|stopPropagation={() => actions.nodeAction('purge-backups', menu?.targetId ?? '')}
      >
        <span>Purge backups…</span><Trash2 class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
      </button>
    {/if}
    {#if menuNode && hasConfigBackups}
      <button
        type="button"
        class="menu-item"
        data-testid="node-menu-config-backups"
        on:click|preventDefault|stopPropagation={() => {
          if (menuNode) actions.configBackups(menuNode);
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
      on:click|preventDefault|stopPropagation={() => actions.nodeAction('console', menu?.targetId ?? '', 'primary')}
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
        on:click|preventDefault|stopPropagation={() => actions.nodeAction('console', menu?.targetId ?? '', 'second')}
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
        on:click|preventDefault|stopPropagation={() => actions.nodeAction('run-snippet', menu?.targetId ?? '', role)}
      >
        <span>{role === 'second' ? 'Run snippet (2nd console)' : 'Run snippet'}</span>
        <SquareTerminal class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
      </button>
    {/each}
    <button
      type="button"
      class="menu-item"
      data-testid="node-menu-recordings"
      on:click|preventDefault|stopPropagation={() => actions.nodeAction('recordings', menu?.targetId ?? '')}
    >
      <span>Recordings</span><ListVideo class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
    </button>
    <button
      type="button"
      class="menu-item"
      data-testid="node-menu-snippets"
      on:click|preventDefault|stopPropagation={() => actions.nodeAction('snippets', menu?.targetId ?? '')}
    >
      <span>Snippet runs</span><History class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
    </button>
    <button type="button" class="menu-item" on:click|preventDefault|stopPropagation={() => actions.editNode(menu?.targetId ?? '')}>
      <span>Edit Node</span><Pencil class="h-3.5 w-3.5 text-gray-400" />
    </button>
    <button type="button" class="menu-item text-red-200" on:click|preventDefault|stopPropagation={() => actions.nodeAction('delete', menu?.targetId ?? '')}>
      <span>Delete Node</span><Trash2 class="h-3.5 w-3.5 text-red-200/80" />
    </button>
  {:else if menu?.targetType === 'network'}
    <button type="button" class="menu-item" data-testid="network-menu-focus" on:click|preventDefault|stopPropagation={() => actions.focus(menu?.targetId ?? null)}>
      <span>Focus</span><LocateFixed class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
    </button>
    <button
      type="button"
      class="menu-item"
      data-testid="network-menu-info"
      on:click|preventDefault|stopPropagation={() => actions.networkInfo(menu?.targetId ?? '')}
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
          actions.dhcp(menu?.targetId ?? '', !menuDhcp?.enabled)}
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
        on:click|preventDefault|stopPropagation={() => actions.configureNetwork(menu?.targetId ?? '')}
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
          actions.shareNetwork(menu?.targetId ?? '', menuSharing?.role !== 'owner')}
      >
        <span>{menuSharing.role === 'member' ? 'Shared from another lab' : 'Make shared'}</span>
        {#if menuSharing.role}
          <Check class="h-3.5 w-3.5 text-sky-300" aria-hidden="true" />
        {:else}
          <Share2 class="h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
        {/if}
      </button>
    {/if}
    <button type="button" class="menu-item text-red-200" on:click|preventDefault|stopPropagation={() => actions.deleteNetwork(menu?.targetId ?? '')}>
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
        if (edgeId) actions.inspectLink(edgeId, 'appearance');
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
        if (edgeId) actions.inspectLink(edgeId, 'capture');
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
          if (menu?.targetId) actions.linkStyle(menu.targetId, styleVal);
          actions.close();
        }}
      >
        <span>{styleLabel}</span>
      </button>
    {/each}
    <div class="mx-2 my-1 border-t border-gray-700"></div>
    <button
      type="button"
      class="menu-item text-red-200"
      on:click|preventDefault|stopPropagation={() => actions.deleteLink(menu.targetId)}
    >
      <span>Delete Link</span><Trash2 class="h-3.5 w-3.5 text-red-200/80" />
    </button>
  {/if}
</div>

<style>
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
