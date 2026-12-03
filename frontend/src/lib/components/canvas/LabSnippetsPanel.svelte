<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { onMount, tick } from 'svelte';
  import { Eye, History, Pencil, Plus, X } from 'lucide-svelte';
  import SnippetDialog from '$lib/components/manage/SnippetDialog.svelte';
  import { isSnippetConsole } from '$lib/services/consoleSnippetUi';
  import {
    describeSnippetReason,
    listSnippetLibrary,
    loadLabSnippets,
    loadSnippet,
    saveSnippet
  } from '$lib/services/consoleSnippets';
  import { describeSnippetConsole } from '$lib/services/snippetLibrary';
  import { toastStore } from '$lib/stores/toasts';
  import type {
    LabSnippetSummary,
    LabSnippets,
    NodeData,
    SnippetConsoleRole,
    SnippetLibrary,
    SnippetLibraryDetail
  } from '$lib/types';

  export let labId: string;
  export let nodes: NodeData[];
  export let canManage: boolean;
  export let onClose: () => void;
  export let onHistory: () => void;
  export let onRun: (node: NodeData, mode: SnippetConsoleRole, snippetId: string) => void;

  const buttonClass = 'inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-2.5 py-1.5 text-xs text-gray-300 hover:border-blue-500 hover:text-white disabled:opacity-50';
  const primaryClass = 'rounded-md bg-[var(--primary-action)] px-3 py-1.5 text-xs font-medium text-white hover:bg-[var(--primary-action-hover)] disabled:opacity-50';

  let dialog: HTMLDialogElement;
  let closeButton: HTMLButtonElement;
  let result: LabSnippets | null = null;
  let library: SnippetLibrary | null = null;
  let request: AbortController | undefined;
  let active = false;
  let loading = true;
  let loadError = '';
  let libraryError = '';
  let libraryGeneration = 0;
  let openingId: string | null = null;
  let selectedId: string | null = null;
  let targetId: number | undefined;
  let editor: { definition: SnippetLibraryDetail | null; opener: HTMLElement } | null = null;
  let saving = false;
  let saveError = '';

  $: matching = result?.snippets.filter((snippet) => snippet.matching_node_ids.length > 0) ?? [];
  $: other = result?.snippets.filter((snippet) => snippet.matching_node_ids.length === 0) ?? [];
  $: selected = result?.snippets.find((snippet) => snippet.id === selectedId);
  $: targets = selected ? nodes.filter((node) => isTarget(node, selected.console)) : [];
  $: target = targets.find((node) => node.id === targetId);
  $: definitions = new Map(library?.snippets.map((snippet) => [snippet.id, snippet]));
  $: discoverableIds = new Set(result?.snippets.map((snippet) => snippet.id));
  $: managementOnly = library?.snippets.filter((entry) => !discoverableIds.has(entry.id)) ?? [];
  // Node status only affects target availability. Refresh classification when an image or node changes.
  $: imageKey = JSON.stringify(nodes.map((node) => [node.id, node.image]));
  let previousImages: string;
  $: if (active && imageKey !== previousImages) {
    previousImages = imageKey;
    void refreshDiscovery();
  }

  function isTarget(node: NodeData, role: SnippetConsoleRole): boolean {
    return node.status === 2 && !node.transientStatus &&
      isSnippetConsole(role === 'second' ? node.secondConsole : node.console);
  }

  async function refreshDiscovery() {
    request?.abort();
    const current = request = new AbortController();
    loading = true;
    loadError = '';
    try {
      const data = await loadLabSnippets(labId, current.signal);
      if (!current.signal.aborted) result = data;
    } catch (error) {
      if (current.signal.aborted) return;
      result = null;
      loadError = error instanceof Error ? error.message : 'Unable to load snippets for this lab.';
    } finally {
      if (!current.signal.aborted) loading = false;
    }
  }

  async function refreshLibrary() {
    if (!canManage) return;
    const generation = ++libraryGeneration;
    libraryError = '';
    try {
      const data = await listSnippetLibrary();
      if (active && generation === libraryGeneration) library = data;
    } catch (error) {
      if (active && generation === libraryGeneration) {
        libraryError = error instanceof Error ? error.message : 'Unable to load editable snippets.';
      }
    }
  }

  function select(snippet: LabSnippetSummary) {
    selectedId = snippet.id;
    const candidates = nodes.filter((node) => isTarget(node, snippet.console));
    targetId = (candidates.find((node) => snippet.matching_node_ids.includes(node.id)) ?? candidates[0])?.id;
  }

  async function openEditor(id: string | null, opener: HTMLElement) {
    if (openingId || editor || !canManage) return;
    libraryError = '';
    saveError = '';
    if (!id) {
      editor = { definition: null, opener };
      return;
    }
    openingId = id;
    try {
      const definition = await loadSnippet(id);
      if (active) editor = { definition, opener };
    } catch (error) {
      if (active) libraryError = error instanceof Error ? error.message : 'Unable to open this snippet.';
    } finally {
      openingId = null;
    }
  }

  async function closeEditor() {
    const opener = editor?.opener;
    editor = null;
    await tick();
    if (opener?.isConnected) opener.focus();
    else closeButton?.focus();
  }

  async function save(yaml: string) {
    if (!editor || saving || !canManage) return;
    saving = true;
    saveError = '';
    try {
      const entry = await saveSnippet(editor.definition?.id ?? null, yaml);
      if (!active) return;
      toastStore.push(`Snippet ${entry.id} saved.`, 'success');
      await Promise.all([refreshDiscovery(), refreshLibrary()]);
      if (active) await closeEditor();
    } catch (error) {
      saveError = error instanceof Error ? error.message : 'Unable to save the snippet.';
    } finally {
      saving = false;
    }
  }

  function close() {
    if (!editor) onClose();
  }

  onMount(() => {
    dialog.showModal();
    closeButton.focus();
    active = true;
    void refreshLibrary();
    return () => {
      active = false;
      request?.abort();
      dialog.close();
    };
  });
</script>

<dialog
  bind:this={dialog}
  class="m-auto w-[calc(100%-1rem)] max-w-2xl overflow-visible rounded-2xl border border-gray-700 bg-gray-900 text-gray-200 shadow-2xl backdrop:bg-black/70 sm:w-[calc(100%-2rem)]"
  aria-labelledby="lab-snippets-heading"
  on:cancel|preventDefault={close}
  data-testid="lab-snippets-panel"
>
  <div class="flex max-h-[85dvh] flex-col overflow-hidden rounded-2xl" inert={editor !== null}>
    <header class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-gray-800 px-4 py-3">
      <h2 id="lab-snippets-heading" class="text-sm font-semibold text-gray-100">Snippets</h2>
      <div class="flex flex-wrap items-center gap-2">
        {#if canManage}
          <button type="button" class={buttonClass} on:click={(event) => openEditor(null, event.currentTarget)}>
            <Plus class="h-3.5 w-3.5" aria-hidden="true" /> New snippet
          </button>
        {/if}
        <button type="button" class={buttonClass} on:click={onHistory} data-testid="open-snippet-runs">
          <History class="h-3.5 w-3.5" aria-hidden="true" /> Run history
        </button>
        <button type="button" class={buttonClass} bind:this={closeButton} on:click={close} aria-label="Close snippets">
          <X class="h-4 w-4" aria-hidden="true" />
        </button>
      </div>
    </header>

    <div class="min-h-0 flex-1 space-y-4 overflow-y-auto px-4 py-3">
      {#if loadError}
        <div class="flex flex-wrap items-center gap-2">
          <p role="alert" class="text-sm text-red-300">{loadError}</p>
          <button type="button" class={buttonClass} on:click={refreshDiscovery}>Retry</button>
        </div>
      {:else if loading && !result}
        <p role="status" class="text-sm text-gray-400">Loading snippets…</p>
      {:else if result?.reason}
        <p class="text-sm text-gray-400">{describeSnippetReason(result.reason)}</p>
      {:else if !result?.snippets.length}
        <p class="text-sm text-gray-400">No snippet definitions yet.</p>
      {/if}
      {#if libraryError}
        <div class="flex flex-wrap items-center gap-2">
          <p role="alert" class="text-sm text-red-300">{libraryError}</p>
          <button type="button" class={buttonClass} on:click={refreshLibrary}>Reload definitions</button>
        </div>
      {/if}

      {#each [{ label: 'Matches images in this lab', entries: matching }, { label: 'Other snippets', entries: other }] as group (group.label)}
        {#if group.entries.length}
          <section aria-label={group.label}>
            <h3 class="mb-1.5 text-xs font-semibold text-gray-300">{group.label}</h3>
            <ul class="divide-y divide-gray-800 rounded-lg border border-gray-800">
              {#each group.entries as entry (entry.id)}
                {@const definition = definitions.get(entry.id)}
                <li class="flex items-center gap-2 px-2">
                  <button
                    type="button"
                    class="min-w-0 flex-1 rounded-md px-2 py-2 text-left text-sm text-gray-200 hover:bg-gray-800 aria-pressed:bg-blue-500/15"
                    aria-pressed={selectedId === entry.id}
                    on:click={() => select(entry)}
                  >
                    <span class="block truncate font-medium">{entry.name}</span>
                    <span class="block truncate text-xs text-gray-400">{entry.id} · {describeSnippetConsole(entry.console)}</span>
                  </button>
                  {#if canManage && definition}
                    <button
                      type="button"
                      class={buttonClass}
                      aria-label={`${definition.read_only ? 'View' : 'Edit'} ${entry.name}`}
                      disabled={openingId !== null}
                      on:click={(event) => openEditor(entry.id, event.currentTarget)}
                    >
                      {#if definition.read_only}<Eye class="h-3.5 w-3.5" aria-hidden="true" /> View
                      {:else}<Pencil class="h-3.5 w-3.5" aria-hidden="true" /> Edit{/if}
                    </button>
                  {/if}
                </li>
              {/each}
            </ul>
          </section>
        {/if}
      {/each}

      {#if canManage && !loading && managementOnly.length}
        <section aria-label="Definitions">
          <h3 class="mb-1.5 text-xs font-semibold text-gray-300">Definitions</h3>
          <ul class="divide-y divide-gray-800 rounded-lg border border-gray-800">
            {#each managementOnly as entry (entry.id)}
              <li class="flex items-center justify-between gap-2 px-3 py-2">
                <span class="min-w-0 truncate text-sm text-gray-200">{entry.name}</span>
                <button
                  type="button"
                  class={buttonClass}
                  aria-label={`${entry.read_only ? 'View' : 'Edit'} ${entry.name}`}
                  disabled={openingId !== null}
                  on:click={(event) => openEditor(entry.id, event.currentTarget)}
                >{entry.read_only ? 'View' : 'Edit'}</button>
              </li>
            {/each}
          </ul>
        </section>
      {/if}
    </div>

    {#if selected}
      <footer class="shrink-0 border-t border-gray-800 px-4 py-3">
        <div class="flex flex-wrap items-end gap-2">
          <label class="min-w-40 flex-1 text-xs text-gray-300">
            Target node
            <select class="mt-1 block w-full rounded-md border border-gray-700 bg-gray-950 px-2 py-1.5 text-sm text-gray-200" bind:value={targetId} disabled={!targets.length}>
              <option value={undefined}>Choose a node</option>
              {#each targets as node (node.id)}
                <option value={node.id}>{node.name} · {node.image}</option>
              {/each}
            </select>
          </label>
          <button
            type="button"
            class={primaryClass}
            disabled={!target || loading}
            on:click={() => { if (target && selected) onRun(target, selected.console, selected.id); }}
          >Open console and preview</button>
        </div>
        {#if !targets.length}
          <p class="mt-2 text-xs text-gray-400">Start a node with a built-in text console in this role to preview and run.</p>
        {/if}
      </footer>
    {/if}
  </div>

  {#if editor}
    <SnippetDialog
      snippet={editor.definition}
      maxBytes={library?.limits.max_file_bytes ?? null}
      {saving}
      {saveError}
      on:save={(event) => save(event.detail)}
      on:close={closeEditor}
    />
  {/if}
</dialog>
