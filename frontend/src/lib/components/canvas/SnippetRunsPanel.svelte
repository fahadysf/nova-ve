<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Shared snippet run history (#429). The one history behind the lab toolbar,
  the node menu, Manage Labs and Manage Nodes: every run of a lab, or of a
  single node when opened from one. Runs are listed with node, snippet and
  status filters; a selected run shows its rendered input, the plan against
  the steps that actually reached the console, and each captured output as
  plain text with a download. Deleting follows the recordings pattern: only
  a run that is no longer running, behind a confirmation.
-->
<script lang="ts">
  import { onDestroy, onMount, tick } from 'svelte';
  import { CircleStop, Download, RefreshCw, Trash2, X } from 'lucide-svelte';
  import {
    cancelSnippetRun,
    deleteSnippetRun,
    describeSnippetReason,
    listSnippetRuns,
    loadSnippetFileContent,
    loadSnippetRun,
    snippetFileUrl,
    snippetRunIsFinished,
    snippetStatusLabel,
    snippetStepText
  } from '$lib/services/consoleSnippets';
  import { formatDuration, formatSize } from '$lib/services/recordingSearch';
  import {
    filterSnippetRuns,
    planStepLabel,
    planStepStates,
    snippetNodeOptions,
    snippetOptions,
    snippetRunSeconds,
    snippetRunTime,
    SNIPPET_RUN_STATUSES,
    type PlanStepState,
    type SnippetRunStatusFilter
  } from '$lib/services/snippetRunHistory';
  import type { SnippetRun, SnippetRunStatus } from '$lib/types';

  export let labId: string;
  export let labName: string;
  /** Node whose runs are listed. null lists the whole lab. */
  export let nodeId: number | null = null;
  export let nodeName: string | undefined = undefined;
  export let onClose: () => void;
  /** Run to open once the history has loaded, e.g. the run a console just started. */
  export let initialRunId: string | null = null;

  /** How often a history that still holds a running run refreshes itself. */
  const POLL_MS = 2000;

  const buttonClass = 'inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-2 py-1 text-xs text-gray-300 hover:border-blue-500 hover:text-white aria-pressed:border-blue-500 aria-pressed:bg-blue-500/15 aria-pressed:text-[color:var(--fg-on-accent-soft)] disabled:opacity-40';
  const iconButtonClass = 'inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-2 py-1 text-xs text-gray-300 hover:border-blue-500 hover:text-white disabled:opacity-40';
  const selectClass = 'w-full min-w-0 rounded-md border border-gray-700 bg-gray-950 px-2 py-1 text-xs text-gray-200';
  const statusChip: Record<SnippetRunStatus, string> = {
    running: 'border-blue-500/40 text-blue-300',
    succeeded: 'border-emerald-500/40 text-emerald-300',
    failed: 'border-red-500/40 text-red-300',
    cancelled: 'border-gray-600 text-gray-400',
    interrupted: 'border-amber-500/40 text-amber-300'
  };
  const stepStateClass: Record<PlanStepState, string> = {
    sent: 'text-gray-400',
    failed: 'text-red-300',
    skipped: 'text-gray-500',
    not_sent: 'text-gray-500',
    unconfirmed: 'text-amber-300'
  };

  let dialog: HTMLDialogElement;
  let closeButton: HTMLButtonElement;
  let deleteDialog: HTMLDialogElement;
  let cancelDeleteButton: HTMLButtonElement;

  let runs: SnippetRun[] = [];
  let loading = true;
  let error = '';
  let nodeFilter = '';
  let snippetFilter = '';
  let statusFilter: SnippetRunStatusFilter = '';
  let selected: SnippetRun | null = null;
  /** The selected run was loaded on its own and is not part of the listed scope. */
  let selectedDetached = false;
  let selectedArtifact: string | null = null;
  let artifactText = '';
  let artifactError = '';
  let artifactLoading = false;
  let artifactTruncated = false;
  let artifactRequest: AbortController | undefined;
  let cancelling = false;
  let cancelError = '';
  let deleteTarget: SnippetRun | null = null;
  let deleting = false;
  let deleteError = '';
  let notice = '';
  const listRequest = new AbortController();
  let pollTimer: ReturnType<typeof setTimeout> | undefined;
  let initialHandled = false;

  $: fixedNode = nodeId !== null && nodeId !== undefined;
  $: nodeLabel = fixedNode ? nodeName || `Node ${nodeId}` : '';
  $: nodeOptions = fixedNode ? [] : snippetNodeOptions(runs);
  $: snippetChoices = snippetOptions(runs);
  $: filters = { node: fixedNode ? String(nodeId) : nodeFilter, snippet: snippetFilter, status: statusFilter };
  /** Whether the user narrowed the list (a node-scoped history is not a filter). */
  $: userFiltered = (!fixedNode && nodeFilter !== '') || snippetFilter !== '' || statusFilter !== '';
  $: visible = filterSnippetRuns(runs, filters);
  $: stepStates = selected ? planStepStates(selected) : [];
  $: seconds = selected ? snippetRunSeconds(selected) : null;
  $: reasonText = selected ? describeSnippetReason(selected.reason, selected.message) : '';
  $: reasonClass = selected?.status === 'failed'
    ? 'text-red-300'
    : selected?.status === 'interrupted' ? 'text-amber-300' : 'text-gray-300';

  function messageOf(err: unknown, fallback: string): string {
    return err instanceof Error ? err.message : fallback;
  }

  /** Re-read the history. ``quiet`` leaves the refresh control alone (used by polling). */
  async function load(quiet = false) {
    if (!quiet) loading = true;
    error = '';
    try {
      const entries = await listSnippetRuns(
        labId,
        fixedNode ? { node_id: nodeId } : {},
        listRequest.signal
      );
      if (listRequest.signal.aborted) return;
      runs = entries;
      if (selected) {
        const current = selected as SnippetRun;
        const updated = entries.find((run) => run.id === current.id);
        if (updated) {
          selected = updated;
          selectedDetached = false;
        } else if (selectedDetached || current.status === 'running') {
          // Opened on its own (initialRunId) or still going outside the listed scope.
          try {
            selected = await loadSnippetRun(labId, current.id, listRequest.signal);
          } catch {
            clearSelection();
          }
        } else {
          clearSelection();
        }
      }
      if (!initialHandled) {
        initialHandled = true;
        await revealInitialRun(entries);
      }
      schedulePoll();
    } catch (err) {
      if (!listRequest.signal.aborted) {
        error = messageOf(err, 'Failed to load snippet runs.');
        stopPoll();
      }
    } finally {
      if (!listRequest.signal.aborted) loading = false;
    }
  }

  async function revealInitialRun(entries: SnippetRun[]) {
    if (!initialRunId) return;
    const listed = entries.find((run) => run.id === initialRunId);
    if (listed) {
      select(listed);
      return;
    }
    try {
      const run = await loadSnippetRun(labId, initialRunId, listRequest.signal);
      if (listRequest.signal.aborted) return;
      select(run);
    } catch {
      // Not accessible (or gone): the history itself is still what was asked for.
    }
  }

  function stopPoll() {
    if (pollTimer !== undefined) clearTimeout(pollTimer);
    pollTimer = undefined;
  }

  /** Keep a history with a running run current until nothing is running. */
  function schedulePoll() {
    stopPoll();
    const active = runs.some((run) => run.status === 'running') || selected?.status === 'running';
    if (!active) return;
    pollTimer = setTimeout(() => {
      pollTimer = undefined;
      void load(true);
    }, POLL_MS);
  }

  function close() {
    dialog.close();
    onClose();
  }

  function clearSelection() {
    artifactRequest?.abort();
    selected = null;
    selectedDetached = false;
    selectedArtifact = null;
  }

  function select(run: SnippetRun) {
    if (selected?.id === run.id) return;
    artifactRequest?.abort();
    selected = run;
    selectedDetached = !runs.some((listed) => listed.id === run.id);
    if (run.artifacts.length) {
      void showArtifact(run, run.artifacts[0].name);
    } else {
      selectedArtifact = null;
      artifactText = '';
    }
  }

  async function showArtifact(run: SnippetRun, name: string) {
    artifactRequest?.abort();
    const request = new AbortController();
    artifactRequest = request;
    selectedArtifact = name;
    artifactLoading = true;
    artifactText = '';
    artifactError = '';
    artifactTruncated = false;
    try {
      const data = await loadSnippetFileContent(labId, run.id, name, request.signal);
      if (request.signal.aborted) return;
      artifactText = data.text;
      artifactTruncated = data.truncated;
    } catch (err) {
      if (!request.signal.aborted) artifactError = messageOf(err, 'Could not load the captured output.');
    } finally {
      if (!request.signal.aborted) artifactLoading = false;
    }
  }

  function askToDelete(run: SnippetRun) {
    deleteTarget = run;
    deleteError = '';
    deleteDialog.showModal();
    cancelDeleteButton.focus();
  }

  function cancelDelete() {
    if (deleting) return;
    deleteDialog.close();
    deleteTarget = null;
  }

  async function deleteRun() {
    if (!deleteTarget || deleting) return;
    const { id } = deleteTarget;
    deleting = true;
    deleteError = '';
    try {
      await deleteSnippetRun(labId, id);
      deleteDialog.close();
      deleteTarget = null;
      runs = runs.filter((run) => run.id !== id);
      if (selected?.id === id) clearSelection();
      notice = 'Snippet run deleted from the host.';
      schedulePoll();
      await tick();
      closeButton?.focus();
    } catch (err) {
      deleteError = messageOf(err, 'Could not delete the snippet run.');
    } finally {
      deleting = false;
    }
  }

  async function cancelRun() {
    if (!selected || selected.status !== 'running' || cancelling) return;
    const id = selected.id;
    cancelling = true;
    cancelError = '';
    try {
      const updated = await cancelSnippetRun(labId, id);
      if (!selected || selected.id !== id) return;
      selected = updated;
      runs = runs.map((run) => (run.id === id ? updated : run));
      schedulePoll();
    } catch (err) {
      cancelError = messageOf(err, 'Could not cancel the run.');
    } finally {
      cancelling = false;
    }
  }

  function clearFilters() {
    nodeFilter = '';
    snippetFilter = '';
    statusFilter = '';
  }

  onMount(() => {
    dialog.showModal();
    closeButton.focus();
    void load();
  });

  onDestroy(() => {
    stopPoll();
    listRequest.abort();
    artifactRequest?.abort();
    if (deleteDialog?.open) deleteDialog.close();
    if (dialog?.open) dialog.close();
  });
</script>

<dialog
  bind:this={dialog}
  class="m-auto h-[85dvh] max-h-none w-[calc(100%-1rem)] max-w-6xl overflow-visible rounded-2xl border border-gray-700 bg-gray-900 text-gray-200 shadow-2xl backdrop:bg-black/70 sm:w-[calc(100%-2rem)]"
  aria-labelledby="snippet-runs-heading"
  on:cancel|preventDefault={close}
  on:pointerdown={(event) => { if (event.target === dialog && event.button === 0) close(); }}
  data-testid="snippet-runs-panel"
>
  <div class="flex h-full min-h-0 flex-col overflow-hidden rounded-2xl">
    <div class="flex shrink-0 items-start justify-between gap-2 border-b border-gray-800 px-4 py-3">
      <div class="min-w-0">
        <h2 id="snippet-runs-heading" class="text-sm font-semibold text-gray-100">Snippet runs</h2>
        <p class="mt-0.5 truncate text-xs text-gray-300" data-testid="snippet-runs-scope">{labName}{nodeLabel ? ` · ${nodeLabel}` : ''}</p>
        <p class="mt-1 text-[11px] text-gray-400">Captured output may include passwords and other sensitive configuration.</p>
      </div>
      <div class="flex items-center gap-2">
        <button type="button" class={iconButtonClass} title="Refresh snippet runs" aria-label="Refresh snippet runs" disabled={loading} on:click={() => load()} data-testid="snippet-runs-refresh">
          <RefreshCw class="h-4 w-4" aria-hidden="true" />
        </button>
        <button type="button" class={iconButtonClass} aria-label="Close snippet runs" bind:this={closeButton} on:click={close} data-testid="snippet-runs-close">
          <X class="h-4 w-4" aria-hidden="true" />
        </button>
      </div>
    </div>

    {#if notice}
      <p role="status" class="shrink-0 border-b border-gray-800 px-4 py-2 text-xs text-emerald-300" data-testid="snippet-runs-notice">{notice}</p>
    {/if}

    <div class="flex min-h-0 flex-1 flex-col md:flex-row">
      <div class="flex max-h-[33%] shrink-0 flex-col border-b border-gray-800 md:w-72 md:max-h-none md:border-b-0 md:border-r">
        {#if runs.length}
          <div class="shrink-0 space-y-1.5 border-b border-gray-800 px-3 py-2">
            {#if !fixedNode && nodeOptions.length > 1}
              <label class="block">
                <span class="sr-only">Filter by node</span>
                <select class={selectClass} bind:value={nodeFilter} data-testid="snippet-runs-node-filter">
                  <option value="">All nodes</option>
                  {#each nodeOptions as [id, name] (id)}
                    <option value={id}>{name} (#{id})</option>
                  {/each}
                </select>
              </label>
            {/if}
            {#if snippetChoices.length > 1}
              <label class="block">
                <span class="sr-only">Filter by snippet</span>
                <select class={selectClass} bind:value={snippetFilter} data-testid="snippet-runs-snippet-filter">
                  <option value="">All snippets</option>
                  {#each snippetChoices as [id, name] (id)}
                    <option value={id}>{name}</option>
                  {/each}
                </select>
              </label>
            {/if}
            <div class="flex gap-1.5">
              <label class="min-w-0 flex-1">
                <span class="sr-only">Filter by status</span>
                <select class={selectClass} bind:value={statusFilter} data-testid="snippet-runs-status-filter">
                  <option value="">All statuses</option>
                  {#each SNIPPET_RUN_STATUSES as status (status)}
                    <option value={status}>{snippetStatusLabel(status)}</option>
                  {/each}
                </select>
              </label>
              {#if userFiltered}
                <button type="button" class={iconButtonClass} on:click={clearFilters} data-testid="snippet-runs-clear-filters">Clear</button>
              {/if}
            </div>
          </div>
        {/if}
        <div class="min-h-0 flex-1 overflow-y-auto">
          {#if error}
            <p role="alert" class="border-b border-gray-800 px-4 py-2 text-xs text-red-300" data-testid="snippet-runs-error">{error}</p>
          {/if}
          {#if loading && !runs.length}
            <p role="status" class="p-4 text-xs text-gray-400">Loading snippet runs…</p>
          {:else if !error && visible.length === 0}
            <p class="p-4 text-xs leading-relaxed text-gray-400" data-testid="snippet-runs-empty">
              {#if userFiltered}
                No snippet runs match these filters.
              {:else}
                No snippet runs yet. Use <strong>Run snippet</strong> in a built-in telnet console to capture command output.
              {/if}
            </p>
          {:else}
            {#each visible as run (run.id)}
              <button type="button"
                class={`block w-full border-b border-gray-800 px-3 py-2.5 text-left transition ${selected?.id === run.id ? 'bg-blue-500/15' : 'hover:bg-gray-800'}`}
                aria-pressed={selected?.id === run.id}
                on:click={() => select(run)}
                data-testid="snippet-run-entry"
                data-run-id={run.id}
              >
                <div class="flex items-center justify-between gap-2">
                  <span class="truncate text-xs font-medium text-gray-100" title={run.snippet_name}>{run.snippet_name}</span>
                  <span class={`shrink-0 rounded-full border px-1.5 py-px text-[10px] font-medium ${statusChip[run.status]}`}>{snippetStatusLabel(run.status)}</span>
                </div>
                <div class="mt-0.5 truncate text-[11px] text-gray-300">
                  {[!fixedNode ? run.node_name : '', run.console === 'second' ? '2nd console' : '', run.actor].filter(Boolean).join(' · ')}
                </div>
                <div class="mt-0.5 text-[11px] text-gray-400">
                  {snippetRunTime(run.started_at)}{#if run.status === 'running'}{' · '}step {run.current_step ?? 0} of {run.step_count}{/if}
                </div>
              </button>
            {/each}
          {/if}
        </div>
        {#if visible.length !== runs.length}
          <p class="shrink-0 border-t border-gray-800 px-3 py-1.5 text-[11px] text-gray-500" data-testid="snippet-runs-count">{visible.length} of {runs.length} runs</p>
        {/if}
      </div>

      <div class="flex min-h-0 min-w-0 flex-1 flex-col">
        {#if !selected}
          {#if visible.length && !error}
            <p class="m-auto p-4 text-center text-xs text-gray-400">Select a run to see its input, the steps it sent and the output it captured.</p>
          {/if}
        {:else}
          <div class="flex shrink-0 flex-wrap items-start justify-between gap-2 border-b border-gray-800 px-3 py-2">
            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-2">
                <span class="truncate text-xs font-medium text-gray-100">{selected.snippet_name}</span>
                <span class="font-mono text-[10px] text-gray-500" title={`Revision ${selected.snippet_revision}`}>{selected.snippet_id}</span>
                <span class={`rounded-full border px-1.5 py-px text-[10px] font-medium ${statusChip[selected.status]}`} data-testid="snippet-run-status">{snippetStatusLabel(selected.status)}</span>
                {#if selected.out_of_scope?.length}
                  {@const imageMismatch = selected.out_of_scope.includes('image')}
                  {@const formerTemplateMismatch = selected.out_of_scope.includes('template')}
                  <span class="rounded-full border border-gray-700 px-1.5 py-px text-[10px] font-medium text-gray-400"
                    title={imageMismatch && formerTemplateMismatch ? 'This run was also outside the template allowlist in effect at the time.' : undefined}
                    data-testid="snippet-run-out-of-scope">{imageMismatch ? 'Image mismatch' : 'Former template allowlist mismatch'}</span>
                {/if}
              </div>
              <div class="mt-0.5 text-[11px] text-gray-400" data-testid="snippet-run-meta">
                Node {selected.node_name} · {selected.console === 'second' ? 'second console' : 'primary console'} · by {selected.actor}
              </div>
              <div class="text-[11px] text-gray-400" data-testid="snippet-run-times">
                Started {snippetRunTime(selected.started_at)}
                {#if selected.finished_at}{' · '}Finished {snippetRunTime(selected.finished_at)}{/if}
                {#if seconds !== null}{' · '}Took {formatDuration(seconds)}{/if}
              </div>
              {#if selected.status === 'running'}
                <p class="text-[11px] text-gray-300" data-testid="snippet-run-progress">Step {selected.current_step ?? 0} of {selected.step_count}. The history refreshes while the run is in progress.</p>
              {/if}
              {#if reasonText}
                <p class={`text-[11px] leading-relaxed ${reasonClass}`} data-testid="snippet-run-reason">{reasonText}</p>
              {/if}
              {#if selected.pending_capture}
                <p class="text-[11px] text-amber-300" data-testid="snippet-run-pending-capture">Capture “{selected.pending_capture}” was in progress and was not saved.</p>
              {/if}
              {#if selected.unresolved_settings.length}
                <p class="text-[11px] text-amber-300" data-testid="snippet-run-unresolved">Not restored: {selected.unresolved_settings.join(', ')}</p>
              {/if}
            </div>
            <div class="flex shrink-0 items-center gap-2">
              {#if selected.status === 'running'}
                <button type="button" class={buttonClass} disabled={cancelling} on:click={cancelRun} data-testid="snippet-run-cancel">
                  <CircleStop class="h-3 w-3" aria-hidden="true" /> {cancelling ? 'Cancelling…' : 'Cancel run'}
                </button>
              {/if}
              <button type="button"
                class="inline-flex items-center gap-1.5 rounded-md border border-red-500/40 px-2 py-1 text-xs text-red-200 hover:bg-red-500/15 disabled:opacity-40"
                disabled={!snippetRunIsFinished(selected) || loading}
                title={snippetRunIsFinished(selected) ? undefined : 'Wait for the run to finish before deleting it'}
                on:click={() => selected && askToDelete(selected)}
                data-testid="snippet-run-delete"
              >
                <Trash2 class="h-3 w-3" aria-hidden="true" /> Delete run
              </button>
            </div>
          </div>

          {#if cancelError}
            <p role="alert" class="shrink-0 border-b border-gray-800 px-3 py-2 text-xs text-red-300" data-testid="snippet-run-cancel-error">{cancelError}</p>
          {/if}

          <div class="min-h-0 flex-1 space-y-4 overflow-y-auto p-3">
            <section aria-labelledby="snippet-run-input-heading">
              <h3 id="snippet-run-input-heading" class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Input</h3>
              {#if Object.keys(selected.variables).length === 0}
                <p class="mt-1 text-[11px] text-gray-400">No input values.</p>
              {:else}
                <dl class="mt-1 divide-y divide-gray-800/60" data-testid="snippet-run-variables">
                  {#each Object.entries(selected.variables) as [name, value] (name)}
                    <div class="flex gap-3 py-1">
                      <dt class="w-40 shrink-0 truncate text-[11px] text-gray-400" title={name}>{name}</dt>
                      <dd class="min-w-0 break-all font-mono text-[11px] text-gray-200">{value}</dd>
                    </div>
                  {/each}
                </dl>
              {/if}
            </section>

            <section aria-labelledby="snippet-run-steps-heading">
              <h3 id="snippet-run-steps-heading" class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Steps</h3>
              <ol class="mt-1 divide-y divide-gray-800/60" data-testid="snippet-run-steps">
                {#each stepStates as state, position (position)}
                  {@const step = selected.plan[position]}
                  <li class="flex items-start gap-2 py-1" data-testid="snippet-run-step" data-state={state}>
                    <span class="w-4 shrink-0 pt-px text-right font-mono text-[10px] text-gray-500">{position + 1}</span>
                    <span class="min-w-0 flex-1 break-all font-mono text-[11px] leading-relaxed text-gray-200">{snippetStepText(step)}</span>
                    {#if step.capture}
                      <span class="shrink-0 rounded-full border border-gray-700 px-1.5 py-px text-[10px] text-gray-300" title="Captured output">{step.capture}</span>
                    {/if}
                    <span class={`w-12 shrink-0 pt-px text-right text-[10px] ${stepStateClass[state]}`}>{planStepLabel(state)}</span>
                  </li>
                {/each}
              </ol>
            </section>

            <section aria-labelledby="snippet-run-output-heading" class="flex min-h-0 flex-col">
              <h3 id="snippet-run-output-heading" class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Output</h3>
              {#if selected.artifacts.length === 0}
                <p class="mt-1 text-[11px] text-gray-400" data-testid="snippet-run-no-output">No output was captured.</p>
              {:else}
                <div role="group" aria-label="Captured output" class="mt-1 flex flex-wrap items-center gap-1.5">
                  {#each selected.artifacts as artifact (artifact.name)}
                    <button type="button" class={buttonClass} aria-pressed={selectedArtifact === artifact.name}
                      title={artifact.filename} on:click={() => selected && showArtifact(selected, artifact.name)}
                      data-testid="snippet-artifact-tab" data-artifact={artifact.name}>
                      {artifact.name} <span class="text-gray-500">{formatSize(artifact.size)}</span>
                    </button>
                  {/each}
                </div>
                {#if selectedArtifact}
                  {@const artifact = selected.artifacts.find((candidate) => candidate.name === selectedArtifact)}
                  <div class="mt-2 flex items-center justify-between gap-2">
                    <span class="truncate font-mono text-[11px] text-gray-400">{artifact?.filename}</span>
                    <a href={snippetFileUrl(labId, selected.id, selectedArtifact)} class={buttonClass}
                      title="Download the captured output" data-testid="snippet-artifact-download">
                      <Download class="h-3 w-3" aria-hidden="true" /> Download
                    </a>
                  </div>
                  {#if artifactTruncated}
                    <p class="mt-1 text-[11px] text-amber-300" data-testid="snippet-artifact-truncated">Showing the first 256 KiB. Download the file for the full output.</p>
                  {/if}
                  <div class="mt-1 max-h-72 min-h-24 overflow-auto rounded-md border border-gray-800 bg-gray-950 p-3">
                    {#if artifactLoading}
                      <p role="status" class="text-xs text-gray-400">Loading output…</p>
                    {:else if artifactError}
                      <p role="alert" class="text-xs text-red-300" data-testid="snippet-artifact-error">{artifactError}</p>
                    {:else}
                      <pre class="whitespace-pre-wrap break-words font-mono text-[11px] leading-relaxed text-gray-300" data-testid="snippet-artifact-text">{artifactText}</pre>
                    {/if}
                  </div>
                {/if}
              {/if}
            </section>
          </div>
        {/if}
      </div>
    </div>
  </div>
</dialog>

<dialog
  bind:this={deleteDialog}
  class="m-auto w-[calc(100%-2rem)] max-w-sm rounded-xl border border-gray-700 bg-gray-900 p-5 text-gray-200 shadow-2xl backdrop:bg-black/65"
  aria-labelledby="delete-snippet-run-heading"
  aria-describedby="delete-snippet-run-warning"
  on:cancel|preventDefault={cancelDelete}
  data-testid="snippet-run-delete-dialog"
>
  <h2 id="delete-snippet-run-heading" class="text-sm font-semibold text-gray-100">Delete snippet run?</h2>
  {#if deleteTarget}
    <p class="mt-1 text-xs text-gray-300">
      {deleteTarget.snippet_name} · {deleteTarget.node_name} · {snippetRunTime(deleteTarget.started_at)}
    </p>
  {/if}
  <p id="delete-snippet-run-warning" class="mt-3 text-xs leading-relaxed text-gray-300">
    Are you sure? This permanently deletes the run record and every captured output file from the host.
  </p>
  {#if deleteError}
    <p role="alert" class="mt-2 text-xs text-red-300" data-testid="snippet-run-delete-error">{deleteError}</p>
  {/if}
  <div class="mt-4 flex justify-end gap-2">
    <button type="button" class={iconButtonClass} bind:this={cancelDeleteButton} disabled={deleting} on:click={cancelDelete} data-testid="snippet-run-delete-cancel">
      Cancel
    </button>
    <button type="button" class="rounded-md bg-red-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-red-500 disabled:opacity-60"
      disabled={deleting} on:click={deleteRun} data-testid="snippet-run-delete-confirm">
      {deleting ? 'Deleting…' : 'Delete run'}
    </button>
  </div>
</dialog>
