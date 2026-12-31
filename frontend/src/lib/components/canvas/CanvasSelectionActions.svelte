<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { Panel } from '@xyflow/svelte';
  import { Copy, LocateFixed, Play, Square, Trash2 } from 'lucide-svelte';
  import type { LabNodeAction } from '$lib/services/canvasLabActions';

  export let count: number;
  export let nodeCount: number;
  export let locked: boolean;
  export let canStart: boolean;
  export let canStop: boolean;
  export let onLifecycle: (action: LabNodeAction) => void;
  export let onDelete: () => void;
  export let onZoom: () => void;
  export let onCopy: () => void;

  const button = 'inline-flex h-8 w-8 cursor-pointer items-center justify-center rounded-md text-gray-200 hover:bg-blue-500/15 focus-visible:outline focus-visible:outline-2 focus-visible:outline-[color:var(--accent-ring)] disabled:cursor-not-allowed disabled:opacity-40';
</script>

<Panel position="bottom-center" class="canvas-selection-panel z-[60] pointer-events-auto">
  <div role="group" aria-label="Selection actions" data-testid="canvas-selection-actions"
    class="pointer-events-auto relative z-[60] flex items-center gap-1 rounded-xl border border-gray-700 bg-gray-900/95 px-1.5 py-1 text-xs shadow-lg shadow-black/30 backdrop-blur"
    on:pointerdown|stopPropagation>
    <span class="px-1.5 text-gray-300">{count} selected</span>
    {#if nodeCount}
      <button type="button" class={button} on:click={() => onLifecycle('start')} disabled={!canStart}
        aria-label="Start selected nodes" title="Start selected nodes"><Play class="h-4 w-4" aria-hidden="true" /></button>
      <button type="button" class={button} on:click={() => onLifecycle('stop')} disabled={!canStop}
        aria-label="Stop selected nodes" title="Stop selected nodes"><Square class="h-4 w-4" aria-hidden="true" /></button>
      <button type="button" class={button} on:click={onCopy} aria-label="Copy selected nodes" title="Copy selected nodes">
        <Copy class="h-4 w-4" aria-hidden="true" />
      </button>
    {/if}
    <button type="button" class={button} on:click={onZoom} disabled={locked}
      aria-label="Zoom to selection" title="Zoom to selection" aria-keyshortcuts="Shift+1"><LocateFixed class="h-4 w-4" aria-hidden="true" /></button>
    {#if nodeCount}
      <button type="button" class={button} on:click={onDelete} disabled={locked}
        aria-label="Delete selected nodes" title="Delete selected nodes"><Trash2 class="h-4 w-4 text-red-200" aria-hidden="true" /></button>
    {/if}
  </div>
</Panel>


<style>
  :global(.svelte-flow__panel.canvas-selection-panel) {
    z-index: 60;
    pointer-events: auto;
  }

  @media (max-width: 640px) {
    :global(.svelte-flow__panel.canvas-selection-panel) {
      bottom: 3.5rem;
    }

    :global(.svelte-flow:has(.canvas-minimap-anchor) .svelte-flow__panel.canvas-selection-panel) {
      bottom: 10.5rem;
    }
  }
</style>
