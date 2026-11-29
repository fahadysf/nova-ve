<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Snippet library (#429), administrators only. A console snippet is a
  versioned YAML definition: the console role it runs on, the images it
  applies to, typed variables, the prompt it expects and the steps it sends.
  Shipped built-ins are read-only; custom definitions are created, edited,
  imported, exported and deleted here. Templates allow snippets one by one
  (Images & Templates → Edit), so a definition alone changes nothing. A file
  that fails validation stays unavailable without affecting the rest.
-->
<script lang="ts">
  import { onMount } from 'svelte';
  import { Download, Pencil, Plus, RefreshCw, Trash2, TriangleAlert, Upload, Eye } from 'lucide-svelte';
  import DeleteConfirmDialog from '$lib/components/DeleteConfirmDialog.svelte';
  import SnippetDialog from '$lib/components/manage/SnippetDialog.svelte';
  import SnippetImportDialog from '$lib/components/manage/SnippetImportDialog.svelte';
  import PageHeader from '$lib/components/shell/PageHeader.svelte';
  import {
    deleteInvalidSnippet,
    deleteSnippet,
    importSnippets,
    invalidSnippetExportUrl,
    listSnippetLibrary,
    loadSnippet,
    saveSnippet,
    snippetExportUrl
  } from '$lib/services/consoleSnippets';
  import { describeSnippetConsole, snippetLimitsLine } from '$lib/services/snippetLibrary';
  import { authStore } from '$lib/stores/session';
  import { toastStore } from '$lib/stores/toasts';
  import type { SnippetLibrary, SnippetLibraryDetail, SnippetLibraryEntry, SnippetLibraryInvalid } from '$lib/types';

  type EditorState = { kind: 'create' } | { kind: 'open'; snippet: SnippetLibraryDetail };
  type SourceFilter = '' | 'builtin' | 'custom';

  const ROW_ACTION = 'rounded-md border border-gray-700 px-2.5 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white disabled:opacity-40';
  const DANGER_ACTION = 'rounded-md border border-red-500/40 px-2.5 py-1.5 text-[10px] uppercase tracking-[0.05em] text-red-200 transition hover:bg-red-500/10 disabled:opacity-40';

  let library: SnippetLibrary | null = null;
  let loading = false;
  let loadError = '';
  let search = '';
  let sourceFilter: SourceFilter = '';
  let editor: EditorState | null = null;
  let openingId: string | null = null;
  let saving = false;
  let saveError = '';
  let importOpen = false;
  let importBusy = false;
  let importError = '';
  let deleteTarget: SnippetLibraryEntry | null = null;
  let invalidTarget: SnippetLibraryInvalid | null = null;
  let actionError = '';
  let refreshGeneration = 0;

  // The library API is administrator-only, so the page is too.
  $: canManage = $authStore.user?.role === 'admin';
  $: snippets = library?.snippets ?? [];
  $: invalid = library?.invalid ?? [];
  $: visible = filtered(snippets, search, sourceFilter);
  $: maxBytes = library?.limits.max_file_bytes ?? null;

  async function refresh() {
    const generation = ++refreshGeneration;
    loading = true;
    loadError = '';
    try {
      const data = await listSnippetLibrary();
      if (generation !== refreshGeneration) return;
      library = data;
    } catch (error) {
      if (generation !== refreshGeneration) return;
      loadError = error instanceof Error ? error.message : 'Unable to load the snippet library.';
    } finally {
      if (generation === refreshGeneration) loading = false;
    }
  }

  function filtered(list: SnippetLibraryEntry[], query: string, source: SourceFilter): SnippetLibraryEntry[] {
    const needle = query.trim().toLowerCase();
    return list.filter((entry) => {
      if (source && entry.source !== source) return false;
      if (!needle) return true;
      return (
        entry.name.toLowerCase().includes(needle) ||
        entry.id.toLowerCase().includes(needle) ||
        (entry.description ?? '').toLowerCase().includes(needle)
      );
    });
  }

  function formatUpdated(iso: string | null): string {
    if (!iso) return '—';
    const date = new Date(iso);
    return Number.isNaN(date.getTime()) ? iso : date.toLocaleString();
  }

  function openCreate() {
    saveError = '';
    editor = { kind: 'create' };
  }

  function openImport() {
    importError = '';
    importOpen = true;
  }

  /** Fetch the definition's YAML, then open it for viewing or editing. */
  async function openSnippet(entry: SnippetLibraryEntry) {
    if (openingId || saving) return;
    openingId = entry.id;
    actionError = '';
    try {
      const snippet = await loadSnippet(entry.id);
      saveError = '';
      editor = { kind: 'open', snippet };
    } catch (error) {
      actionError = error instanceof Error ? error.message : `Could not open snippet ${entry.id}.`;
    } finally {
      openingId = null;
    }
  }

  async function save(event: CustomEvent<string>) {
    const current = editor;
    if (!current || saving) return;
    saving = true;
    saveError = '';
    try {
      const saved = await saveSnippet(current.kind === 'open' ? current.snippet.id : null, event.detail);
      toastStore.push(current.kind === 'create' ? `Snippet ${saved.id} created.` : `Snippet ${saved.id} updated.`, 'success');
      editor = null;
    } catch (error) {
      saveError = error instanceof Error ? error.message : 'Unable to save the snippet.';
      return;
    } finally {
      saving = false;
    }
    await refresh();
  }

  /** Run one library change, report it, and reload unless it was refused. */
  async function mutate(action: () => Promise<unknown>, successMessage: string): Promise<boolean> {
    actionError = '';
    try {
      await action();
    } catch (error) {
      actionError = error instanceof Error ? error.message : 'Unable to complete the snippet action.';
      return false;
    }
    toastStore.push(successMessage, 'success');
    await refresh();
    return true;
  }

  async function removeSnippet() {
    const target = deleteTarget;
    deleteTarget = null;
    if (!target) return;
    await mutate(() => deleteSnippet(target.id), `Snippet ${target.id} deleted.`);
  }

  async function removeInvalidFile() {
    const target = invalidTarget;
    invalidTarget = null;
    if (!target) return;
    await mutate(() => deleteInvalidSnippet(target.filename), `Removed ${target.filename}.`);
  }

  async function handleImport(event: CustomEvent<{ file: File; overwrite: boolean }>) {
    if (importBusy) return;
    const { file, overwrite } = event.detail;
    importBusy = true;
    importError = '';
    try {
      const result = await importSnippets(file, overwrite);
      toastStore.push(
        `Imported ${result.imported.length} snippet${result.imported.length === 1 ? '' : 's'}: ${result.imported.join(', ')}${overwrite ? ' (replaced existing)' : ''}.`,
        'success'
      );
      importOpen = false;
    } catch (error) {
      importError = error instanceof Error ? error.message : 'Unable to import the snippet definitions.';
      return;
    } finally {
      importBusy = false;
    }
    await refresh();
  }

  onMount(() => {
    if ($authStore.user?.role === 'admin') void refresh();
  });
</script>

<div class="p-6">
  <div class="space-y-6">
    <PageHeader issue={429}>
      <span slot="kicker" class="text-[10px] uppercase tracking-[0.05em] text-gray-500">
        Library
      </span>
      <span slot="title">Snippets</span>
      <span slot="actions" class="flex flex-wrap gap-2">
        {#if canManage}
          <button
            class="inline-flex items-center gap-1.5 rounded-md bg-[var(--primary-action)] px-3 py-2 text-[10px] font-medium uppercase tracking-[0.05em] text-white transition hover:bg-[var(--primary-action-hover)]"
            on:click={openCreate}
            data-testid="snippets-new"
          >
            <Plus class="h-3 w-3" />
            New snippet
          </button>
          <button
            class="inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
            on:click={openImport}
            data-testid="snippets-import"
          >
            <Upload class="h-3 w-3" />
            Import YAML
          </button>
          <a
            href={snippetExportUrl()}
            class="inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
            title="Download every definition as one YAML file"
            data-testid="snippets-export-all"
          >
            <Download class="h-3 w-3" />
            Export all
          </a>
          <button
            class="inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
            on:click={() => void refresh()}
            data-testid="snippets-refresh"
          >
            <RefreshCw class="h-3 w-3" />
            Refresh
          </button>
        {/if}
      </span>
    </PageHeader>

    {#if !canManage}
      <div class="rounded-2xl border border-gray-800 bg-gray-900/95 px-5 py-10 text-center text-sm text-gray-500" data-testid="snippets-forbidden">
        Snippet definitions are managed by administrators.
      </div>
    {:else}
      {#if actionError}
        <p
          class="rounded-lg border border-red-800 bg-red-950/60 px-3 py-2 text-sm text-red-200"
          role="alert"
          data-testid="snippets-action-error"
        >{actionError}</p>
      {/if}

      <div class="flex flex-wrap items-center justify-between gap-3">
        <input
          class="w-56 max-w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-1.5 text-[12px] text-gray-200 placeholder-gray-600 focus:border-blue-500 focus:outline-none"
          placeholder="Search snippets…"
          bind:value={search}
          data-testid="snippets-search"
        />
        <select
          class="rounded-lg border border-gray-700 bg-gray-950 px-2 py-1.5 text-[12px] text-gray-300 focus:border-blue-500 focus:outline-none"
          bind:value={sourceFilter}
          aria-label="Filter snippets by source"
          data-testid="snippets-source-filter"
        >
          <option value="">All sources</option>
          <option value="builtin">Built-in</option>
          <option value="custom">Custom</option>
        </select>
        <p class="text-[11px] text-gray-500" data-testid="snippets-limits">{library ? snippetLimitsLine(library.limits) : ''}</p>
      </div>
      <p class="text-xs leading-relaxed text-gray-400" data-testid="snippets-help">
        A snippet runs a fixed sequence of commands on a node's built-in Telnet console and saves the output of
        its capture steps. Templates allow snippets individually under Images &amp; Templates → Edit; a template
        without an allowlist runs none. Snippets never sign in or enter privileged mode: the console must already
        be there.
      </p>

      {#if loadError}
        <div class="rounded-2xl border border-gray-800 bg-gray-900/95 px-5 py-6 text-center text-sm">
          <p class="text-red-300" role="alert" data-testid="snippets-error">{loadError}</p>
          <button
            class="mt-3 inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-3 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
            on:click={() => void refresh()}
            data-testid="snippets-retry"
          >
            <RefreshCw class="h-3 w-3" />
            Retry
          </button>
        </div>
      {:else if loading && !library}
        <div class="rounded-2xl border border-gray-800 bg-gray-900/95 px-5 py-10 text-center text-sm text-gray-500" data-testid="snippets-loading">
          Loading snippets…
        </div>
      {:else if visible.length === 0}
        <div class="rounded-2xl border border-dashed border-gray-700 bg-gray-900/95 px-5 py-10 text-center text-sm text-gray-500" data-testid="snippets-empty">
          {#if search || sourceFilter}
            No snippets match these filters.
          {:else}
            No snippet definitions yet. Choose <strong>New snippet</strong> or <strong>Import YAML</strong> to add one.
          {/if}
        </div>
      {:else}
        <section class="overflow-x-auto rounded-2xl border border-gray-800 bg-gray-900/95" data-testid="snippets-table">
          <table class="w-full text-left text-sm">
            <thead>
              <tr class="border-b border-gray-800 text-[10px] uppercase tracking-[0.05em] text-gray-500">
                <th class="px-5 py-2.5">Snippet</th>
                <th class="px-3 py-2.5">Console</th>
                <th class="px-3 py-2.5">Images</th>
                <th class="px-3 py-2.5">Variables</th>
                <th class="px-3 py-2.5">Steps</th>
                <th class="px-3 py-2.5">Source</th>
                <th class="px-3 py-2.5">Allowed by</th>
                <th class="px-3 py-2.5">Updated</th>
                <th class="px-5 py-2.5 text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {#each visible as entry (entry.id)}
                <tr class="border-b border-gray-800/60 align-top last:border-0 hover:bg-gray-800/40" data-testid={`snippet-row-${entry.id}`}>
                  <td class="px-5 py-3">
                    <div class="font-medium text-gray-100">{entry.name}</div>
                    <div class="mt-0.5 font-mono text-[10px] text-gray-500" title={`Revision ${entry.revision}`}>{entry.id}</div>
                    {#if entry.description}
                      <div class="mt-0.5 max-w-md text-[11px] text-gray-400">{entry.description}</div>
                    {/if}
                  </td>
                  <td class="px-3 py-3 text-[12px] text-gray-300">{describeSnippetConsole(entry.console)}</td>
                  <td class="px-3 py-3 font-mono text-[11px] text-gray-300">
                    {#if entry.images}{entry.images.join(', ')}{:else}<span class="font-sans text-gray-500">any image</span>{/if}
                  </td>
                  <td class="px-3 py-3 font-mono text-[11px] text-gray-300">
                    {#if entry.variables.length}
                      {#each entry.variables as variable, index (variable.name)}
                        {#if index > 0}{', '}{/if}<span title={variable.description ?? variable.type}>{variable.name}{#if variable.default !== null}={variable.default}{/if}</span>
                      {/each}
                    {:else}
                      <span class="text-gray-600">—</span>
                    {/if}
                  </td>
                  <td class="px-3 py-3 text-[12px] text-gray-300" title={entry.captures.length ? `Captures: ${entry.captures.join(', ')}` : 'No capture steps'}>
                    {entry.step_count}{#if entry.captures.length}<span class="text-gray-500">{' · '}{entry.captures.length} capture{entry.captures.length === 1 ? '' : 's'}</span>{/if}
                  </td>
                  <td class="px-3 py-3">
                    <span class={`rounded-full border px-1.5 py-px text-[9px] uppercase tracking-[0.05em] ${entry.source === 'builtin' ? 'border-gray-600 text-gray-400' : 'border-emerald-500/40 text-emerald-300'}`}>
                      {entry.source === 'builtin' ? 'Built-in' : 'Custom'}
                    </span>
                  </td>
                  <td class="px-3 py-3">
                    {#if entry.used_by.length === 0}
                      <span class="text-[11px] text-gray-600">no template</span>
                    {:else}
                      <div class="flex max-w-xs flex-wrap gap-1">
                        {#each entry.used_by as ref (`${ref.type}/${ref.key}`)}
                          <span
                            class="rounded-full border border-gray-700 px-1.5 py-px text-[10px] text-gray-400"
                            title={`template ${ref.key} (${ref.type})`}
                          >{ref.name}</span>
                        {/each}
                      </div>
                    {/if}
                  </td>
                  <td class="whitespace-nowrap px-3 py-3 text-[12px] text-gray-400">{formatUpdated(entry.updated_iso)}</td>
                  <td class="px-5 py-3">
                    <span class="inline-flex flex-wrap justify-end gap-1.5">
                      <a
                        href={snippetExportUrl(entry.id)}
                        class={ROW_ACTION}
                        title="Download this definition as YAML"
                        data-testid={`snippet-export-${entry.id}`}
                      >
                        <Download class="mr-1 inline h-3 w-3" />
                        Export
                      </a>
                      <button
                        type="button"
                        class={ROW_ACTION}
                        on:click={() => openSnippet(entry)}
                        aria-label={`${entry.read_only ? 'View' : 'Edit'} ${entry.name}`}
                        data-testid={`snippet-${entry.read_only ? 'view' : 'edit'}-${entry.id}`}
                      >
                        {#if entry.read_only}
                          <Eye class="mr-1 inline h-3 w-3" />
                          View
                        {:else}
                          <Pencil class="mr-1 inline h-3 w-3" />
                          Edit
                        {/if}
                      </button>
                      {#if !entry.read_only}
                        <button
                          type="button"
                          class={DANGER_ACTION}
                          on:click={() => (deleteTarget = entry)}
                          aria-label={`Delete ${entry.name}`}
                          data-testid={`snippet-delete-${entry.id}`}
                        >
                          <Trash2 class="mr-1 inline h-3 w-3" />
                          Delete
                        </button>
                      {/if}
                    </span>
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </section>
      {/if}

      {#if invalid.length}
        <section class="overflow-hidden rounded-2xl border border-amber-500/30 bg-gray-900/95" aria-labelledby="snippet-invalid-title" data-testid="snippets-invalid">
          <div class="flex items-start gap-2 border-b border-gray-800 px-5 py-3">
            <TriangleAlert class="mt-0.5 h-4 w-4 shrink-0 text-amber-300" aria-hidden="true" />
            <div class="min-w-0">
              <h2 id="snippet-invalid-title" class="text-sm font-semibold text-gray-100">
                Unavailable definition files ({invalid.length})
              </h2>
              <p class="mt-0.5 text-xs leading-relaxed text-gray-400">
                These files failed validation and stay unavailable until they are fixed or removed. They never
                affect the definitions that loaded.
              </p>
            </div>
          </div>
          <ul class="divide-y divide-gray-800/60">
            {#each invalid as file (file.filename)}
              <li class="flex flex-wrap items-start justify-between gap-2 px-5 py-2.5" data-testid={`snippet-invalid-row-${file.filename}`}>
                <div class="min-w-0 flex-1">
                  <div class="flex flex-wrap items-center gap-2">
                    <span class="break-all font-mono text-[12px] text-gray-100">{file.filename}</span>
                    <span class="rounded-full border border-gray-700 px-1.5 py-px text-[9px] uppercase tracking-[0.05em] text-gray-400">{file.source}</span>
                  </div>
                  <div class="mt-0.5 break-words text-[11px] text-amber-300" data-testid={`snippet-invalid-reason-${file.filename}`}>{file.reason}</div>
                </div>
                <span class="inline-flex shrink-0 flex-wrap justify-end gap-1.5">
                  <a
                    href={invalidSnippetExportUrl(file.filename)}
                    class={ROW_ACTION}
                    title="Download the file as stored, to inspect or fix it"
                    data-testid={`snippet-invalid-export-${file.filename}`}
                  >
                    <Download class="mr-1 inline h-3 w-3" />
                    Export
                  </a>
                  {#if file.source === 'custom'}
                    <button
                      type="button"
                      class={DANGER_ACTION}
                      on:click={() => (invalidTarget = file)}
                      aria-label={`Delete ${file.filename}`}
                      data-testid={`snippet-invalid-delete-${file.filename}`}
                    >
                      <Trash2 class="mr-1 inline h-3 w-3" />
                      Delete
                    </button>
                  {/if}
                </span>
              </li>
            {/each}
          </ul>
        </section>
      {/if}
    {/if}
  </div>
</div>

{#if editor}
  <SnippetDialog
    snippet={editor.kind === 'open' ? editor.snippet : null}
    {maxBytes}
    saving={saving}
    saveError={saveError}
    on:save={save}
    on:close={() => (editor = null)}
  />
{/if}

{#if importOpen}
  <SnippetImportDialog busy={importBusy} error={importError} {maxBytes} on:import={handleImport} on:close={() => (importOpen = false)} />
{/if}

{#if deleteTarget}
  <DeleteConfirmDialog
    title={`Delete snippet ${deleteTarget.id}?`}
    message={`Removes the custom definition “${deleteTarget.name}”. Past runs keep their saved output; templates that allow this snippet can no longer run it.`}
    confirmLabel="Delete snippet"
    testId="snippet-delete-confirm"
    on:confirm={removeSnippet}
    on:cancel={() => (deleteTarget = null)}
  />
{/if}

{#if invalidTarget}
  <DeleteConfirmDialog
    title={`Delete ${invalidTarget.filename}?`}
    message="Removes this custom file that failed validation. Fix it and import it again to make the snippet available."
    confirmLabel="Delete file"
    testId="snippet-invalid-delete-confirm"
    on:confirm={removeInvalidFile}
    on:cancel={() => (invalidTarget = null)}
  />
{/if}
