<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts" context="module">
  export type ConsoleSelectorWindow = {
    id: number;
    nodeName: string;
    isFront: boolean;
    isMinimized: boolean;
  };
  export type ConsoleMinimizedBar = {
    id: number;
    nodeName: string;
  };


  export type CanvasConsoleAction = 'console-select' | 'console-close' | 'console-restore' | 'console-maximize';
</script>

<script lang="ts">
  import { Panel } from '@xyflow/svelte';
  import { LoaderCircle, Monitor, Play, RotateCcw, Server, Square } from 'lucide-svelte';
  import { labActionHostGroups, type LabNodeAction, type LabNodeActionEntry, type LabNodeActionState } from '$lib/services/canvasLabActions';

  export let focused: boolean;
  export let labHasClusterNodes: boolean;
  export let showHostBadges: boolean;
  export let consoleSelectorWindows: ConsoleSelectorWindow[];
  export let consoleMinimizedWindows: ConsoleMinimizedBar[];
  export let labNodeAction: LabNodeActionState | null;
  export let labNodeFailures: { action: LabNodeAction; entries: LabNodeActionEntry[] } | null;
  export let canStartLabNodes: boolean;
  export let canStopLabNodes: boolean;
  export let exitFocus: () => void;
  export let toggleHostBadges: () => void;
  export let consoleAction: (action: CanvasConsoleAction, tabId: number) => void;
  export let runLabNodeAction: (action: LabNodeAction) => void;
  export let dismissLabNodeFailures: () => void;
  export let cancelSelectedRun: () => void;
  export let retryFailedLabNode: (id: number) => void;

  const labControlButtonClass = 'inline-flex h-8 w-8 items-center justify-center rounded-lg border border-gray-800 bg-gray-950/80 text-gray-200 transition enabled:hover:border-blue-500/40 enabled:hover:text-white disabled:cursor-not-allowed disabled:opacity-40';
</script>

<Panel position="top-left">
  <div class="flex items-center gap-2 rounded-full border border-gray-800 bg-gray-900/95 px-3 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-500 shadow-lg shadow-black/20">
    Topology editor
    {#if focused}
      <button type="button" data-testid="exit-focus" class="rounded border border-blue-500/50 px-2 py-0.5 text-blue-200 hover:text-white" on:click={exitFocus}>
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
            showHostBadges
              ? 'border-sky-400/60 bg-sky-500/15 text-sky-300'
              : 'border-gray-700 bg-gray-950/80 text-gray-300 hover:border-blue-500/40 hover:text-white'
          }`}
          aria-pressed={showHostBadges}
          aria-label="Show host badges"
          title="Show which compute host runs each device"
          data-testid="host-badges-toggle"
          on:click={toggleHostBadges}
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
              on:click={() => consoleAction('console-select', window.id)}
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
            on:click={() => consoleAction('console-close', window.id)}
          ></button>
          <button
            type="button"
            class="h-3 w-3 rounded-full bg-amber-300 transition hover:bg-amber-200"
            aria-label={`Restore ${window.nodeName} console`}
            on:click={() => consoleAction('console-restore', window.id)}
          ></button>
          <button
            type="button"
            class="h-3 w-3 rounded-full bg-emerald-400 transition hover:bg-emerald-300"
            aria-label={`Maximize ${window.nodeName} console`}
            on:click={() => consoleAction('console-maximize', window.id)}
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
        {#if labNodeAction?.action === 'start' && !labNodeAction.selectedRun}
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
        {#if labNodeAction?.action === 'stop' && !labNodeAction.selectedRun}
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
          {#if labNodeAction.selectedRun}
            <button type="button" on:click={cancelSelectedRun} disabled={labNodeAction.cancelling}
              class="pointer-events-auto ml-1 rounded border border-gray-700 px-1.5 py-0.5 text-gray-200 disabled:opacity-50">
              {labNodeAction.cancelling ? 'Finishing current node…' : 'Cancel remaining'}
            </button>
          {/if}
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
            on:click={dismissLabNodeFailures}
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
