<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { MiniMap, Panel, type Node } from '@xyflow/svelte';
  import { Map as MapIcon, Minus } from 'lucide-svelte';
  import { canvasPrefs } from '$lib/stores/canvasPrefs';

  // #421: minimap node colors read the palette tokens (Dark values are the
  // historical literals); MinimapNode applies them as an inline `fill`.
  const nodeColor = (node: Node) => {
    if (node.type === 'network') return 'var(--status-network-dot)';
    if (node.data?.status === 2) return 'var(--status-running-dot)';
    return 'rgb(var(--gray-600-rgb))';
  };
</script>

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

<style>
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

  :global(.canvas-minimap svg) {
    background: transparent;
  }
</style>
