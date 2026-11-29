<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Library icon picker (#422): panel embedded in TemplateDialog that lists the
  shared icon library. Thumbnails load through the authenticated icon endpoint
  as <img> sources only — icon bytes are never inlined into the document.
-->
<script lang="ts">
  import { createEventDispatcher, onMount } from 'svelte';
  import { ImageOff, RefreshCw, X } from 'lucide-svelte';
  import { iconAssetUrl, loadLibraryIcons } from '$lib/services/libraryIcons';
  import type { LibraryIcon } from '$lib/types';

  /** Currently assigned icon filename, or null for the category default. */
  export let selected: string | null = null;

  const dispatch = createEventDispatcher<{ select: string | null; close: void }>();

  let icons: LibraryIcon[] = [];
  let loading = false;
  let error = '';
  let failedThumbnails = new Set<string>();

  // Loads lazily: the panel only mounts when the dialog opens it, so listing
  // an unused dialog never hits the icon library endpoint.
  onMount(() => {
    void load();
  });

  async function load() {
    if (loading) return;
    loading = true;
    error = '';
    try {
      const data = await loadLibraryIcons();
      icons = data?.icons ?? [];
    } catch (failure) {
      error = failure instanceof Error ? failure.message : 'Unable to load the icon library.';
    } finally {
      loading = false;
    }
  }

  function select(filename: string | null) {
    dispatch('select', filename);
  }

  function markThumbnailFailed(filename: string) {
    failedThumbnails = new Set([...failedThumbnails, filename]);
  }
</script>

<div
  class="mt-2 rounded-xl border border-gray-700 bg-gray-950/60 p-3"
  role="group"
  aria-label="Choose a library icon"
  data-testid="template-icon-picker"
>
  <div class="flex items-center justify-between gap-2">
    <span class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Library icons</span>
    <button
      type="button"
      class="rounded p-0.5 text-gray-500 transition hover:text-gray-200"
      on:click={() => dispatch('close')}
      aria-label="Close icon picker"
      data-testid="icon-picker-close"
    >
      <X class="h-3.5 w-3.5" />
    </button>
  </div>

  {#if loading}
    <div class="mt-2 text-[12px] text-gray-500" data-testid="icon-picker-loading">Loading icons…</div>
  {:else if error}
    <div class="mt-2 space-y-2">
      <p class="text-[12px] text-red-300" role="alert" data-testid="icon-picker-error">{error}</p>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-2.5 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition enabled:hover:border-blue-500 enabled:hover:text-white"
        on:click={() => void load()}
        data-testid="icon-picker-retry"
      >
        <RefreshCw class="h-3 w-3" />
        Retry
      </button>
    </div>
  {:else if icons.length === 0}
    <p class="mt-2 text-[12px] text-gray-500" data-testid="icon-picker-empty">
      No icons uploaded yet — upload one under Library → Icons.
    </p>
  {:else}
    <div class="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
      {#each icons as icon (icon.filename)}
        {@const failed = failedThumbnails.has(icon.filename)}
        {@const active = selected === icon.filename}
        <button
          type="button"
          class={`flex items-center gap-2 rounded-lg border px-2 py-1.5 text-left transition enabled:hover:border-blue-500 enabled:hover:text-white ${
            active ? 'border-blue-500 bg-blue-500/10' : 'border-gray-700'
          }`}
          on:click={() => select(icon.filename)}
          aria-pressed={active}
          title={`${icon.filename} (choose this icon)`}
          data-testid={`icon-option-${icon.filename}`}
        >
          <span
            class="flex h-9 w-9 shrink-0 items-center justify-center rounded-md border border-gray-700 bg-gray-950 text-gray-600"
            aria-hidden="true"
          >
            {#if failed}
              <ImageOff class="h-4 w-4" />
            {:else}
              <img
                src={iconAssetUrl(icon.filename)}
                alt=""
                class="h-7 w-7 object-contain"
                on:error={() => markThumbnailFailed(icon.filename)}
              />
            {/if}
          </span>
          <span class="min-w-0 flex-1 truncate text-[11px] text-gray-300">{icon.filename}</span>
        </button>
      {/each}
    </div>
  {/if}
</div>
