<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!-- #767 — list a node's published configuration backups (#428), download
     them, and review a bounded diff between two archives or between an
     archive and the stopped disk. Only the backend-approved diff text is
     rendered; archives themselves stay server-side downloads. -->
<script lang="ts">
  import { createEventDispatcher, onDestroy, onMount } from 'svelte';
  import {
    configBackupDownloadUrl,
    diffConfigBackups,
    listConfigBackups,
    type ConfigBackupDiff,
    type ConfigBackupSummary
  } from '$lib/services/configBackups';
  import { formatDiskBytes } from '$lib/services/formatBytes';

  export let labId: string;
  export let nodeId: number;
  export let nodeName: string;
  export let nodeStopped: boolean;

  const dispatch = createEventDispatcher<{ close: void }>();

  let backups: ConfigBackupSummary[] = [];
  let listLoading = true;
  let listError = '';
  let baselineName = '';
  let candidateName = '';
  let compareTarget: 'archive' | 'disk' = 'archive';
  let diff: ConfigBackupDiff | null = null;
  let diffError = '';
  let diffing = false;
  let closed = false;

  let listGeneration = 0;
  let diffGeneration = 0;

  $: candidateOptions = backups.filter((backup) => backup.name !== baselineName);
  $: candidateDisabled = compareTarget === 'disk';
  $: canCompare =
    Boolean(baselineName) && (compareTarget === 'disk' || Boolean(candidateName)) && !diffing;

  function formatCaptured(value: string | null): string {
    if (!value) return 'unknown time';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
  }

  async function load() {
    const generation = ++listGeneration;
    listLoading = true;
    listError = '';
    try {
      const result = await listConfigBackups(labId, nodeId);
      if (closed || generation !== listGeneration) return;
      backups = result;
    } catch (error) {
      if (closed || generation !== listGeneration) return;
      backups = [];
      listError = error instanceof Error ? error.message : 'Could not load configuration backups.';
    } finally {
      if (!closed && generation === listGeneration) listLoading = false;
    }
  }

  /** Any selection change retires in-flight and displayed comparisons. */
  function noteSelectionChange() {
    diffGeneration += 1;
    diff = null;
    diffError = '';
  }

  async function compare() {
    if (!canCompare) return;
    const generation = ++diffGeneration;
    diffing = true;
    diff = null;
    diffError = '';
    try {
      const result = await diffConfigBackups(
        labId,
        nodeId,
        baselineName,
        compareTarget === 'disk' ? null : candidateName
      );
      if (closed || generation !== diffGeneration) return;
      diff = result;
    } catch (error) {
      if (closed || generation !== diffGeneration) return;
      diffError = error instanceof Error ? error.message : 'The comparison failed.';
    } finally {
      // A stale comparison still owns the busy flag: only a newer compare can
      // be in flight, and it re-asserts the flag itself.
      if (!closed) diffing = false;
    }
  }

  function sourceLabel(side: 'left' | 'right'): string {
    if (!diff) return '';
    const source = diff[side];
    if (source.kind === 'disk') return 'stopped disk (stopped-clean)';
    return source.identity.archive ?? 'archive';
  }

  function close() {
    closed = true;
    listGeneration += 1;
    diffGeneration += 1;
    dispatch('close');
  }

  function handleKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      event.preventDefault();
      close();
    }
  }

  onMount(load);
  onDestroy(() => {
    closed = true;
  });
</script>

<div
  class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
  role="presentation"
  on:click|self={close}
  on:keydown={handleKeydown}
>
  <div
    class="flex max-h-[85vh] w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-gray-700 bg-gray-900 shadow-2xl"
    role="dialog"
    aria-modal="true"
    aria-labelledby="config-backups-title"
    data-testid="config-backups-dialog"
  >
    <div class="flex items-start justify-between gap-3 border-b border-gray-800 px-5 py-4">
      <div class="min-w-0">
        <h2 id="config-backups-title" class="truncate text-lg font-semibold text-gray-100">
          Config backups for {nodeName}
        </h2>
        <p class="mt-0.5 text-xs text-gray-400">
          Published disk configuration backups, newest first.
        </p>
      </div>
      <button
        type="button"
        class="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-gray-700 text-gray-300 transition hover:border-gray-500 hover:text-white"
        aria-label="Close config backups dialog"
        on:click={close}
      >
        ×
      </button>
    </div>

    <div class="flex-1 space-y-4 overflow-y-auto px-5 py-4">
      {#if listLoading}
        <p class="text-sm text-gray-400" role="status">Loading configuration backups…</p>
      {:else if listError}
        <p class="text-sm text-amber-300" role="alert" data-testid="config-backups-error">
          {listError}
          <button type="button" class="ml-1 underline" on:click={load}>Retry</button>
        </p>
      {:else if backups.length === 0}
        <p class="text-sm text-gray-400">No configuration backups for this node yet.</p>
      {:else}
        <ul class="space-y-2">
          {#each backups as backup (backup.name)}
            <li
              class="rounded-xl border border-gray-800 bg-gray-950/60 px-3 py-2"
              data-testid="config-backup-row"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="min-w-0">
                  <div class="truncate text-xs font-medium text-gray-200" title={backup.name}>
                    {backup.name}
                  </div>
                  <div class="mt-0.5 text-[11px] text-gray-500">
                    {formatCaptured(backup.captured_at)}
                    {#if backup.method} · {backup.method}{/if}
                    {#if backup.consistency} · {backup.consistency}{/if}
                    {#if backup.files != null} · {backup.files} file{backup.files === 1 ? '' : 's'}{/if}
                    · {formatDiskBytes(backup.bytes)}
                  </div>
                </div>
                <a
                  class="rounded-full border border-gray-700 px-2.5 py-1 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
                  href={configBackupDownloadUrl(labId, nodeId, backup.name)}
                  download={backup.name}
                >
                  Download
                </a>
              </div>
            </li>
          {/each}
        </ul>
      {/if}

      {#if backups.length > 0}
        <section class="rounded-xl border border-gray-800 bg-gray-950/40 p-3" aria-label="Compare backups">
          <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Compare</div>
          <div class="mt-2 grid gap-3 sm:grid-cols-3">
            <label class="block">
              <span class="mb-1 block text-[10px] uppercase tracking-[0.05em] text-gray-500">
                Baseline (left)
              </span>
              <select
                bind:value={baselineName}
                on:change={noteSelectionChange}
                data-testid="config-backup-baseline"
                class="w-full rounded-lg border border-gray-800 bg-gray-900 px-2 py-1.5 text-xs text-gray-100"
              >
                <option value="" disabled>Select baseline</option>
                {#each backups as backup (backup.name)}
                  <option value={backup.name}>{backup.name}</option>
                {/each}
              </select>
            </label>
            <label class="block">
              <span class="mb-1 block text-[10px] uppercase tracking-[0.05em] text-gray-500">
                Compare against
              </span>
              <select
                bind:value={compareTarget}
                on:change={noteSelectionChange}
                data-testid="config-backup-target"
                class="w-full rounded-lg border border-gray-800 bg-gray-900 px-2 py-1.5 text-xs text-gray-100"
              >
                <option value="archive">Another backup archive</option>
                <option value="disk" disabled={!nodeStopped}>Stopped disk (stopped-clean)</option>
              </select>
            </label>
            <label class="block">
              <span class="mb-1 block text-[10px] uppercase tracking-[0.05em] text-gray-500">
                Candidate (right)
              </span>
              <select
                bind:value={candidateName}
                on:change={noteSelectionChange}
                disabled={candidateDisabled}
                data-testid="config-backup-candidate"
                class="w-full rounded-lg border border-gray-800 bg-gray-900 px-2 py-1.5 text-xs text-gray-100 disabled:opacity-50"
              >
                <option value="" disabled>Select candidate</option>
                {#each candidateOptions as backup (backup.name)}
                  <option value={backup.name}>{backup.name}</option>
                {/each}
              </select>
            </label>
          </div>
          {#if !nodeStopped}
            <p class="mt-2 text-[11px] text-gray-500" data-testid="config-backup-disk-help">
              Stop the node to compare against its stopped disk. Archive-to-archive comparison
              works while it runs.
            </p>
          {/if}
          <p class="mt-2 text-[11px] text-gray-500">
            The diff shows what changed from the baseline to the candidate.
          </p>
          <div class="mt-3 flex justify-end">
            <button
              type="button"
              disabled={!canCompare}
              on:click={compare}
              data-testid="config-backup-compare"
              class="rounded-full border border-blue-500/40 bg-blue-500/15 px-3 py-1.5 text-xs text-blue-100 transition hover:bg-blue-500/25 disabled:opacity-50"
            >
              {diffing ? 'Comparing…' : 'Compare'}
            </button>
          </div>
          {#if diffError}
            <p class="mt-2 text-xs text-amber-300" role="alert" data-testid="config-backup-diff-error">
              {diffError}
            </p>
          {/if}
        </section>
      {/if}

      {#if diff}
        <section class="rounded-xl border border-gray-800 bg-gray-950/40 p-3" data-testid="config-backup-diff">
          <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Comparison result</div>
          <p class="mt-1 text-xs text-gray-300">
            Baseline: <span class="font-medium text-gray-100">{sourceLabel('left')}</span>
          </p>
          <p class="text-xs text-gray-300">
            Candidate: <span class="font-medium text-gray-100">{sourceLabel('right')}</span>
          </p>
          <p class="mt-2 text-xs text-gray-300" data-testid="config-backup-counts">
            added {diff.counts.added} · removed {diff.counts.removed} · changed {diff.counts.changed}
            · unchanged {diff.counts.unchanged}
          </p>
          <ul class="mt-2 space-y-2">
            {#each diff.files as file (file.path)}
              <li class="rounded-lg border border-gray-800 bg-gray-900/70 px-3 py-2" data-testid={`config-backup-file-${file.path}`}>
                <div class="flex flex-wrap items-center gap-2">
                  <span
                    class="rounded-full border px-1.5 py-0.5 text-[9px] uppercase tracking-wider
                      {file.status === 'added' ? 'border-emerald-700/50 bg-emerald-900/30 text-emerald-300'
                        : file.status === 'removed' ? 'border-red-700/50 bg-red-900/30 text-red-300'
                        : file.status === 'changed' ? 'border-amber-700/50 bg-amber-900/30 text-amber-300'
                        : 'border-gray-700/50 bg-gray-800/60 text-gray-400'}"
                  >
                    {file.status}
                  </span>
                  <span class="truncate text-xs font-medium text-gray-200">{file.path}</span>
                </div>
                {#if file.left}
                  <p class="mt-1 break-all text-[11px] text-gray-500">
                    Baseline: {file.left.fs} · {file.left.disk_path} · {formatDiskBytes(file.left.bytes)}
                    · sha256 {file.left.sha256}
                  </p>
                {/if}
                {#if file.right}
                  <p class="mt-0.5 break-all text-[11px] text-gray-500">
                    Candidate: {file.right.fs} · {file.right.disk_path} · {formatDiskBytes(file.right.bytes)}
                    · sha256 {file.right.sha256}
                  </p>
                {/if}
                {#if file.status === 'changed'}
                  {#if file.truncated}
                    <p class="mt-1 text-[11px] text-amber-300">Diff truncated — only the beginning is shown.</p>
                  {/if}
                  {#if file.text === false}
                    <p class="mt-1 text-[11px] text-gray-400">Binary file — no text diff.</p>
                  {:else}
                    <pre
                      class="mt-1 overflow-x-auto rounded-lg bg-black/50 px-2 py-1.5 text-[11px] leading-relaxed text-gray-200"
                      data-testid="config-backup-diff-text"
                    >{file.diff ?? ''}</pre>
                  {/if}
                {/if}
              </li>
            {/each}
          </ul>
          <p class="mt-2 break-all text-[10px] text-gray-600" title={diff.diff_digest}>
            Diff digest {diff.diff_digest}
          </p>
        </section>
      {/if}
    </div>

    <div class="flex justify-end gap-2 border-t border-gray-800 px-5 py-3">
      <button
        type="button"
        on:click={close}
        data-testid="config-backups-close"
        class="rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
      >
        Close
      </button>
    </div>
  </div>
</div>
