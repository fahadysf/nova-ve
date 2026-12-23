<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!-- #767 — list a node's published configuration backups (#428), download
     them, review a bounded diff between two archives or between an archive
     and the stopped disk, and review/execute the restore of one archive into
     the stopped node. Only the backend-approved diff text is rendered; the
     restore review renders metadata, counts, warnings and effects only —
     archives themselves stay server-side downloads. -->
<script lang="ts">
  import { createEventDispatcher, onDestroy, onMount, tick } from 'svelte';
  import {
    configBackupDownloadUrl,
    diffConfigBackups,
    listConfigBackups,
    restoreConfigBackup,
    reviewConfigBackupRestore,
    type ConfigBackupDiff,
    type ConfigBackupSummary,
    type ConfigRestoreResult,
    type ConfigRestoreReview
  } from '$lib/services/configBackups';
  import { ApiError } from '$lib/api';
  import { formatDiskBytes } from '$lib/services/formatBytes';

  export let labId: string;
  export let nodeId: number;
  export let nodeName: string;
  export let nodeStopped: boolean;

  const dispatch = createEventDispatcher<{
    close: void;
    restored: { nodeId: number; outcome: string };
  }>();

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

  // Restore review state (#767): one archive's review replaces the list view
  // until the user goes back. Nothing here fetches or renders config payload.
  let reviewArchive: string | null = null;
  let review: ConfigRestoreReview | null = null;
  let reviewLoading = false;
  let reviewError = '';
  let staleNotice = '';
  let restoring = false;
  let restoreOutcome: ConfigRestoreResult | null = null;

  let listGeneration = 0;
  let diffGeneration = 0;
  let reviewGeneration = 0;

  let modalEl: HTMLDivElement | null = null;
  let returnFocusEl: HTMLElement | null = null;

  $: candidateOptions = backups.filter((backup) => backup.name !== baselineName);
  $: candidateDisabled = compareTarget === 'disk';
  $: canCompare =
    Boolean(baselineName) && (compareTarget === 'disk' || Boolean(candidateName)) && !diffing;
  // The baseline excludes the candidate: a stale candidate value must not let
  // Compare fire against an option that is not visible (a self-compare).
  $: if (candidateName && candidateName === baselineName) {
    candidateName = '';
    noteSelectionChange();
  }
  // The final restore only executes an executable review whose digest is the
  // 64-hex value the backend binds, and only while the node stays stopped.
  $: digestExecutable =
    Boolean(review?.review_digest) && /^[0-9a-fA-F]{64}$/.test(review?.review_digest ?? '');
  $: canApply =
    Boolean(reviewArchive) &&
    review !== null &&
    review.executable &&
    digestExecutable &&
    nodeStopped &&
    !restoring;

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

  // -- restore review (#767) ------------------------------------------------

  async function requestReview(name: string, acknowledgeMismatch: boolean) {
    const generation = ++reviewGeneration;
    reviewLoading = true;
    reviewError = '';
    restoreOutcome = null;
    try {
      const result = await reviewConfigBackupRestore(labId, nodeId, name, acknowledgeMismatch);
      if (closed || generation !== reviewGeneration || reviewArchive !== name) return;
      review = result;
    } catch (error) {
      if (closed || generation !== reviewGeneration || reviewArchive !== name) return;
      review = null;
      reviewError =
        error instanceof Error ? error.message : 'The restore review failed.';
    } finally {
      if (!closed && generation === reviewGeneration) reviewLoading = false;
    }
  }

  function openRestore(name: string) {
    if (!nodeStopped || restoring) return;
    reviewArchive = name;
    review = null;
    reviewError = '';
    staleNotice = '';
    restoreOutcome = null;
    void requestReview(name, false);
  }

  function backToList() {
    reviewArchive = null;
    review = null;
    reviewError = '';
    staleNotice = '';
    restoreOutcome = null;
    reviewGeneration += 1;
  }

  async function applyReview() {
    if (!canApply || !review || !reviewArchive || !review.review_digest) return;
    const generation = reviewGeneration;
    const name = reviewArchive;
    restoring = true;
    reviewError = '';
    try {
      const result = await restoreConfigBackup(
        labId,
        nodeId,
        name,
        review.review_digest,
        review.acknowledged
      );
      if (closed || generation !== reviewGeneration || reviewArchive !== name) return;
      restoreOutcome = result;
      review = null;
      dispatch('restored', { nodeId, outcome: result.outcome });
    } catch (error) {
      if (closed || generation !== reviewGeneration || reviewArchive !== name) return;
      if (error instanceof ApiError && error.reason === 'stale_review') {
        // The reviewed disk moved: discard the review and load a fresh one so
        // the user executes only a digest bound to the node's current state.
        const acknowledged = review?.acknowledged ?? false;
        review = null;
        staleNotice =
          'The node’s configuration changed since the review; a fresh review was loaded. Check it, then restore again.';
        await requestReview(name, acknowledged);
      } else {
        reviewError = error instanceof Error ? error.message : 'The restore failed.';
      }
    } finally {
      if (!closed) restoring = false;
    }
  }

  // -- focus management (matches NetworkConfigModal) -------------------------

  function close() {
    closed = true;
    listGeneration += 1;
    diffGeneration += 1;
    reviewGeneration += 1;
    returnFocusEl?.focus?.();
    dispatch('close');
  }

  function trapFocus(event: KeyboardEvent) {
    const items = Array.from(
      modalEl?.querySelectorAll<HTMLElement>(
        'button:not(:disabled), input:not(:disabled), select:not(:disabled), a[href]'
      ) ?? []
    );
    if (items.length === 0) return;
    const first = items[0];
    const last = items[items.length - 1];
    const active = document.activeElement;
    const outside = !modalEl?.contains(active);
    if (event.shiftKey && (active === first || outside)) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && (active === last || outside)) {
      event.preventDefault();
      first.focus();
    }
  }

  function handleKeydown(event: KeyboardEvent) {
    if (event.defaultPrevented) return;
    if (
      event.target instanceof HTMLElement &&
      event.target !== document.body &&
      !modalEl?.contains(event.target)
    ) {
      return;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      close();
    } else if (event.key === 'Tab') {
      trapFocus(event);
    }
  }

  onMount(() => {
    returnFocusEl =
      typeof document !== 'undefined' ? (document.activeElement as HTMLElement | null) : null;
    if (typeof window !== 'undefined') window.addEventListener('keydown', handleKeydown);
    void tick().then(() => modalEl?.focus());
    void load();
  });
  onDestroy(() => {
    closed = true;
    if (typeof window !== 'undefined') window.removeEventListener('keydown', handleKeydown);
  });
</script>

<div
  class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
  role="presentation"
  on:click|self={close}
>
  <div
    bind:this={modalEl}
    class="flex max-h-[85vh] w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-gray-700 bg-gray-900 shadow-2xl"
    role="dialog"
    tabindex="-1"
    aria-modal="true"
    aria-labelledby="config-backups-title"
    data-testid="config-backups-dialog"
  >
    <div class="flex items-start justify-between gap-3 border-b border-gray-800 px-5 py-4">
      <div class="min-w-0">
        <h2 id="config-backups-title" class="truncate text-lg font-semibold text-gray-100">
          {#if reviewArchive}
            Restore configuration for {nodeName}
          {:else}
            Config backups for {nodeName}
          {/if}
        </h2>
        <p class="mt-0.5 text-xs text-gray-400">
          {#if reviewArchive}
            Reviewing restore of {reviewArchive}. Nothing is written until you confirm.
          {:else}
            Published disk configuration backups, newest first.
          {/if}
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
      {#if reviewArchive}
        <!-- Restore review step (#767): metadata, counts, warnings and
             effects only — no configuration payload is fetched or shown. -->
        {#if reviewLoading}
          <p class="text-sm text-gray-400" role="status">Reviewing restore…</p>
        {:else if reviewError}
          <p class="text-sm text-amber-300" role="alert" data-testid="config-restore-review-error">
            {reviewError}
            <button
              type="button"
              class="ml-1 underline"
              on:click={() => void requestReview(reviewArchive!, review?.acknowledged ?? false)}
            >
              Retry
            </button>
          </p>
        {:else if restoreOutcome}
          <section
            class="rounded-xl border border-emerald-800/60 bg-emerald-950/30 p-3"
            role="status"
            data-testid="config-restore-outcome"
          >
            <div class="text-[10px] uppercase tracking-[0.05em] text-emerald-300">Restore outcome</div>
            <p class="mt-1 text-sm font-medium text-emerald-100">
              {restoreOutcome.archive.name} — {restoreOutcome.outcome}
            </p>
            <p class="mt-1 text-xs text-gray-300" data-testid="config-restore-outcome-counts">
              replaced {restoreOutcome.counts.replace} · created {restoreOutcome.counts.create}
              · unchanged {restoreOutcome.counts.unchanged} · disk only
              {restoreOutcome.counts.disk_only}
            </p>
          </section>
        {:else if review}
          {#if staleNotice}
            <p class="text-xs text-amber-300" role="status" data-testid="config-restore-stale-notice">
              {staleNotice}
            </p>
          {/if}

          <section class="rounded-xl border border-gray-800 bg-gray-950/40 p-3" data-testid="config-restore-review">
            <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Restore review</div>
            <dl class="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs text-gray-300">
              <dt>Archive</dt>
              <dd data-testid="config-restore-archive">
                <span class="font-medium text-gray-100">{review.archive.name}</span>
                <span class="break-all text-gray-500"> · sha256 {review.archive.manifest_sha256}</span>
                {#if review.archive.captured_at} · {formatCaptured(review.archive.captured_at)}{/if}
                {#if review.archive.consistency} · {review.archive.consistency}{/if}
              </dd>
              <dt>Current</dt>
              <dd data-testid="config-restore-current">
                {#if review.current.kind === 'disk'}
                  stopped disk
                  {#if review.current.identity.source_disk}({review.current.identity.source_disk}){/if}
                  {#if review.current.identity.consistency} · {review.current.identity.consistency}{/if}
                {:else}
                  {review.current.identity.archive ?? 'archive'}
                {/if}
              </dd>
            </dl>

            {#each review.mismatches as mismatch (mismatch.field)}
              <p class="mt-2 text-xs text-amber-300" data-testid="config-restore-mismatch">
                The archive’s {mismatch.field} ({mismatch.archive ?? 'none'}) does not match the node’s
                ({mismatch.current ?? 'none'}).
              </p>
            {/each}
            {#each review.warnings as warning (warning)}
              <p class="mt-2 text-xs text-amber-300" data-testid="config-restore-warning">{warning}</p>
            {/each}

            <div class="mt-2 text-xs text-gray-300" data-testid="config-restore-effects">
              <p>{review.effects.downtime}</p>
              <p class="mt-1">{review.effects.summary}</p>
            </div>
            {#if !nodeStopped}
              <p class="mt-2 text-xs text-amber-300" data-testid="config-restore-running-note">
                The node is running; stop it before restoring. The backend refuses restores on
                running nodes.
              </p>
            {/if}

            <p class="mt-2 text-xs text-gray-300" data-testid="config-restore-counts">
              create {review.counts.create} · replace {review.counts.replace} · unchanged
              {review.counts.unchanged} · disk only {review.counts.disk_only}
            </p>
            <ul class="mt-2 space-y-2" data-testid="config-restore-files">
              {#each review.files as file (file.path)}
                <li
                  class="rounded-lg border border-gray-800 bg-gray-900/70 px-3 py-2"
                  data-testid={`config-restore-file-${file.path}`}
                >
                  <div class="flex flex-wrap items-center gap-2">
                    <span
                      class="rounded-full border px-1.5 py-0.5 text-[9px] uppercase tracking-wider
                        {file.action === 'create' ? 'border-emerald-700/50 bg-emerald-900/30 text-emerald-300'
                          : file.action === 'replace' ? 'border-amber-700/50 bg-amber-900/30 text-amber-300'
                          : file.action === 'disk_only' ? 'border-sky-700/50 bg-sky-900/30 text-sky-300'
                          : 'border-gray-700/50 bg-gray-800/60 text-gray-400'}"
                    >
                      {file.action}
                    </span>
                    <span class="truncate text-xs font-medium text-gray-200">{file.path}</span>
                  </div>
                  {#if file.current}
                    <p class="mt-1 break-all text-[11px] text-gray-500">
                      Current: {file.current.fs ?? '?'} · {file.current.disk_path ?? '?'} ·
                      {formatDiskBytes(file.current.bytes ?? 0)} · sha256 {file.current.sha256}
                    </p>
                  {/if}
                  {#if file.archive}
                    <p class="mt-0.5 break-all text-[11px] text-gray-500">
                      Archive: {file.archive.fs ?? '?'} · {file.archive.disk_path ?? '?'} ·
                      {formatDiskBytes(file.archive.bytes ?? 0)} · sha256 {file.archive.sha256}
                    </p>
                  {/if}
                  {#if file.action === 'disk_only'}
                    <p class="mt-1 text-[11px] text-sky-300">
                      On the disk only — left untouched; a restore never deletes files.
                    </p>
                  {/if}
                </li>
              {/each}
            </ul>

            {#if review.review_digest}
              <p class="mt-2 break-all text-[10px] text-gray-600" title={review.review_digest}>
                Review digest {review.review_digest}
              </p>
              <p class="sr-only" data-testid="config-restore-digest">{review.review_digest}</p>
            {/if}

            {#if review.acknowledgement_required}
              <label class="mt-2 flex items-start gap-2 text-xs text-gray-200">
                <input
                  type="checkbox"
                  class="mt-0.5"
                  data-testid="config-restore-acknowledge"
                  on:change={() => void requestReview(reviewArchive!, true)}
                />
                <span>
                  I accept the {review.mismatches.map((mismatch) => mismatch.field).join('/')}
                  mismatch between this archive and the node, and I want to restore anyway.
                </span>
              </label>
            {/if}
            {#if review.acknowledged}
              <p class="mt-2 text-xs text-gray-400">
                The identity mismatch is acknowledged for this review.
              </p>
            {/if}
          </section>
        {/if}
      {:else}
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
                  <div class="flex shrink-0 items-center gap-2">
                    <button
                      type="button"
                      class="rounded-full border border-gray-700 px-2.5 py-1 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-amber-500 hover:text-white disabled:opacity-40"
                      disabled={!nodeStopped}
                      title={nodeStopped ? 'Review restoring this archive' : 'Stop the node to restore a backup'}
                      on:click={() => openRestore(backup.name)}
                    >
                      Restore…
                    </button>
                    <a
                      class="rounded-full border border-gray-700 px-2.5 py-1 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
                      href={configBackupDownloadUrl(labId, nodeId, backup.name)}
                      download={backup.name}
                    >
                      Download
                    </a>
                  </div>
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
      {/if}
    </div>

    <div class="flex justify-end gap-2 border-t border-gray-800 px-5 py-3">
      {#if reviewArchive}
        <button
          type="button"
          on:click={backToList}
          disabled={restoring}
          data-testid="config-restore-back"
          class="rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white disabled:opacity-50"
        >
          Back to backups
        </button>
        {#if !restoreOutcome}
          <button
            type="button"
            on:click={() => void applyReview()}
            disabled={!canApply}
            data-testid="config-restore-apply"
            class="rounded-md border border-amber-500/50 bg-amber-500/15 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-amber-200 transition hover:bg-amber-500/25 disabled:opacity-50"
          >
            {restoring ? 'Restoring…' : 'Restore configuration'}
          </button>
        {/if}
      {:else}
        <button
          type="button"
          on:click={close}
          data-testid="config-backups-close"
          class="rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
        >
          Close
        </button>
      {/if}
    </div>
  </div>
</div>
