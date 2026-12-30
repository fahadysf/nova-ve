<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { onMount, tick } from 'svelte';
  import { Search, X } from 'lucide-svelte';
  import { searchCanvasNodes } from '$lib/services/canvasNodeSearch';
  import type { NodeCatalogTemplate, NodeData } from '$lib/types';

  export let nodes: NodeData[];
  export let templates: readonly NodeCatalogTemplate[];
  export let close: () => void;
  export let locate: (nodeId: number) => void;

  const listId = 'canvas-node-search-results';
  let input: HTMLInputElement;
  let list: HTMLDivElement;
  let query = '';
  let activeIndex = 0;
  $: results = searchCanvasNodes(nodes, templates, query);
  $: if (activeIndex >= results.length) activeIndex = Math.max(0, results.length - 1);
  $: activeResult = results[activeIndex];

  onMount(() => input.focus());

  function optionId(nodeId: number) {
    return `${listId}-${nodeId}`;
  }

  async function handleInputKey(event: KeyboardEvent) {
    if (event.isComposing) {
      if (event.key === 'Escape') event.stopPropagation();
      return;
    }
    if (event.key === 'Enter' && activeResult) {
      event.preventDefault();
      event.stopPropagation();
      locate(activeResult.id);
      return;
    }
    if ((event.key !== 'ArrowDown' && event.key !== 'ArrowUp') || results.length === 0) return;
    event.preventDefault();
    event.stopPropagation();
    const delta = event.key === 'ArrowDown' ? 1 : -1;
    activeIndex = (activeIndex + delta + results.length) % results.length;
    const id = optionId(results[activeIndex].id);
    await tick();
    list.querySelector(`#${id}`)?.scrollIntoView?.({ block: 'nearest' });
  }
</script>

<div
  data-testid="canvas-node-search"
  role="search"
  aria-label="Find a node on the canvas"
  class="absolute left-1/2 top-12 z-30 w-[min(25rem,calc(100%_-_2rem))] -translate-x-1/2 rounded-xl border border-gray-700 bg-gray-900/95 p-2 text-gray-100 shadow-2xl shadow-black/30 backdrop-blur"
>
  <div class="flex items-center gap-2 rounded-lg border border-gray-700 bg-gray-950/80 px-2.5 focus-within:border-blue-500">
    <Search class="h-4 w-4 shrink-0 text-gray-400" aria-hidden="true" />
    <input
      bind:this={input}
      bind:value={query}
      on:input={() => { activeIndex = 0; }}
      on:keydown={handleInputKey}
      type="text"
      role="combobox"
      aria-label="Find a node"
      aria-autocomplete="list"
      aria-controls={listId}
      aria-expanded="true"
      aria-activedescendant={activeResult ? optionId(activeResult.id) : undefined}
      autocomplete="off"
      placeholder="Search by node or template"
      class="min-w-0 flex-1 bg-transparent py-2 text-sm outline-none placeholder:text-gray-500"
    />
    <button
      type="button"
      aria-label="Close node search"
      on:click={close}
      class="shrink-0 rounded p-0.5 text-gray-400 hover:text-gray-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-500"
    ><X class="h-4 w-4" aria-hidden="true" /></button>
  </div>
  <div bind:this={list} id={listId} role="listbox" aria-label="Matching nodes"
    class="mt-1 max-h-[min(19rem,50dvh)] overflow-y-auto">
    {#each results as result, index (result.id)}
      <button
        id={optionId(result.id)}
        type="button"
        role="option"
        tabindex="-1"
        aria-selected={index === activeIndex}
        on:click={() => locate(result.id)}
        class={`flex w-full items-center gap-3 rounded-md px-2.5 py-1.5 text-left text-sm hover:bg-blue-500/15 ${index === activeIndex ? 'bg-blue-500/15' : ''}`}
      >
        <span class="min-w-0 flex-1">
          <span class="block truncate font-medium" title={result.name}>{result.name}</span>
          <span class="block truncate text-xs text-gray-400" title={result.template}>{result.template}</span>
        </span>
        <span class="shrink-0 text-xs text-gray-300">{result.status}</span>
      </button>
    {/each}
  </div>
  {#if results.length === 0}
    <p role="status" class="px-2.5 py-2 text-sm text-gray-400">No matching nodes</p>
  {/if}
</div>
