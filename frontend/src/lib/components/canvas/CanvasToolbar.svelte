<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts" context="module">
  import type { CanvasNetworkPaletteItem } from './CanvasContextMenu.svelte';

  export interface CanvasToolbarActions {
    handleZoomIn: () => void;
    handleZoomOut: () => void;
    handleFitView: () => void;
    findNode: () => void;
    pasteNodes: () => void;
    toggleCanvasLock: () => void;
    backToCategories: () => void;
    closeAddMenu: () => void;
    openAddKind: (kind: 'node' | 'network') => void;
    addPaletteItem: (item: CanvasNetworkPaletteItem) => void;
    toggleAddMenu: () => void;
  }
  export type CanvasAddMenuStep = 'closed' | 'kind' | 'item';
</script>

<script lang="ts">
  import { Panel } from '@xyflow/svelte';
  import {
    ChevronLeft, LocateFixed, Lock, LockOpen, Plus, Redo2, Search, Undo2, ZoomIn, ZoomOut,
  } from 'lucide-svelte';
  import ThemeToggle from '$lib/components/ThemeToggle.svelte';
  import type { CanvasHistoryDirection, CanvasHistoryState } from '$lib/services/canvasHistory';

  export let canvasLocked: boolean;
  export let addMenuStep: CanvasAddMenuStep;
  export let networkPaletteItems: CanvasNetworkPaletteItem[];
  export let actions: CanvasToolbarActions;
  export let historyState: CanvasHistoryState | null = null;
  export let onHistoryTravel: (direction: CanvasHistoryDirection) => void = () => {};

  const historyButtonClass = 'inline-flex h-8 w-8 items-center justify-center rounded-lg border border-gray-800 bg-gray-950/80 text-gray-200 transition enabled:hover:border-blue-500/40 enabled:hover:text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-500 disabled:cursor-not-allowed disabled:opacity-40';

  $: undoLabel = historyState?.undoLabel ? `Undo ${historyState.undoLabel}` : 'Undo';
  $: redoLabel = historyState?.redoLabel ? `Redo ${historyState.redoLabel}` : 'Redo';
</script>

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
          on:click={actions.handleZoomIn}
          title="zoom in"
          aria-label="zoom in"
          disabled={canvasLocked}
        >
          <ZoomIn class="h-5 w-5" />
        </button>
        <button
          type="button"
          class="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-gray-800 bg-gray-950/80 text-gray-200 transition hover:border-blue-500/40 hover:text-white disabled:cursor-not-allowed disabled:opacity-40"
          on:click={actions.handleZoomOut}
          title="zoom out"
          aria-label="zoom out"
          disabled={canvasLocked}
        >
          <ZoomOut class="h-5 w-5" />
        </button>
        <button
          type="button"
          class="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-gray-800 bg-gray-950/80 text-gray-200 transition hover:border-blue-500/40 hover:text-white disabled:cursor-not-allowed disabled:opacity-40"
          on:click={actions.handleFitView}
          title="center content"
          aria-label="center content"
          disabled={canvasLocked}
        >
          <LocateFixed class="h-5 w-5" />
        </button>
        <button
          type="button"
          class="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-gray-800 bg-gray-950/80 text-gray-200 transition hover:border-blue-500/40 hover:text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-500 disabled:cursor-not-allowed disabled:opacity-40"
          on:click={actions.findNode}
          title="Find a node"
          aria-label="Find a node"
          aria-keyshortcuts="Control+F Meta+F"
          disabled={canvasLocked}
        >
          <Search class="h-5 w-5" aria-hidden="true" />
        </button>
        <button
          type="button"
          class="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-gray-800 bg-gray-950/80 text-gray-200 transition hover:border-blue-500/40 hover:text-white"
          on:click={actions.toggleCanvasLock}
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
                on:click={actions.backToCategories}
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
            on:click={actions.closeAddMenu}
          >
            ×
          </button>
        </div>

        <div class="max-h-80 space-y-2 overflow-y-auto p-2">
          {#if addMenuStep === 'kind'}
            <button
              type="button"
              class="block w-full rounded-xl border border-gray-800 bg-gray-950/80 px-3 py-2.5 text-left transition hover:border-blue-500/40 hover:bg-gray-900"
              on:click={() => actions.openAddKind('node')}
            >
              <div class="text-[11px] font-medium text-gray-100">Node</div>
              <div class="mt-1 text-[10px] uppercase tracking-[0.05em] text-gray-500">
                Choose a template and image
              </div>
            </button>
            <button
              type="button"
              class="block w-full rounded-xl border border-gray-800 bg-gray-950/80 px-3 py-2.5 text-left transition hover:border-blue-500/40 hover:bg-gray-900"
              on:click={() => actions.openAddKind('network')}
            >
              <div class="text-[11px] font-medium text-gray-100">Network</div>
              <div class="mt-1 text-[10px] uppercase tracking-[0.05em] text-gray-500">
                Choose a network container type
              </div>
            </button>
            <button
              type="button"
              class="block w-full rounded-xl border border-gray-800 bg-gray-950/80 px-3 py-2.5 text-left text-[11px] font-medium text-gray-100 transition hover:border-blue-500/40 hover:bg-gray-900 disabled:opacity-40"
              on:click={actions.pasteNodes}
              disabled={canvasLocked}
              aria-keyshortcuts="Control+V Meta+V"
            >Paste nodes</button>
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
                  on:click={() => actions.addPaletteItem(item)}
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
        on:click={actions.toggleAddMenu}
      >
        <Plus class="h-5 w-5" />
      </button>
      {#if historyState}
        <div class="flex gap-1 rounded-2xl border border-gray-700 bg-gray-900/95 p-1 shadow-2xl shadow-black/30 backdrop-blur">
          <button
            type="button"
            class={historyButtonClass}
            data-testid="canvas-undo"
            title={`${undoLabel} (Ctrl/Cmd+Z)`}
            aria-label={undoLabel}
            aria-keyshortcuts="Control+Z Meta+Z"
            disabled={canvasLocked || historyState.pending || !historyState.canUndo}
            on:click={() => onHistoryTravel('undo')}
          >
            <Undo2 class="h-4 w-4" aria-hidden="true" />
          </button>
          <button
            type="button"
            class={historyButtonClass}
            data-testid="canvas-redo"
            title={`${redoLabel} (Ctrl/Cmd+Shift+Z)`}
            aria-label={redoLabel}
            aria-keyshortcuts="Control+Shift+Z Meta+Shift+Z"
            disabled={canvasLocked || historyState.pending || !historyState.canRedo}
            on:click={() => onHistoryTravel('redo')}
          >
            <Redo2 class="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      {/if}
    {/if}
  </div>
</Panel>
