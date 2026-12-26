<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!-- #796 — list a stopped IOL/IOU or Dynamips node's NVRAM recovery point
     history: capture a new versioned point, download versioned archives,
     delete inactive points after confirmation. Compare any two points by
     verified metadata, review what selecting a point changes (digest-bound),
     and select it for the next Saved boot. Only metadata is rendered —
     names, labels, timestamps, byte counts, component counts and SHA-256
     digests; NVRAM and component bytes stay server-side. -->
<script lang="ts">
  import { createEventDispatcher, onDestroy, onMount, tick } from 'svelte';
  import {
    captureNvramRecoveryPoint,
    compareNvramRecoveryPoints,
    deleteNvramRecoveryPoint,
    listNvramRecoveryPoints,
    nvramRecoveryDownloadUrl,
    restoreNvramRecoveryPoint,
    reviewNvramRecoveryRestore,
    type NvramComparison,
    type NvramRecoveryPoint,
    type NvramRestoreApproval,
    type NvramRestoreReview
  } from '$lib/services/nvramRecoveryPoints';
  import { formatDiskBytes } from '$lib/services/formatBytes';

  export let labId: string;
  export let nodeId: number;
  export let nodeName: string;
  export let nodeStopped: boolean;

  const dispatch = createEventDispatcher<{
    close: void;
    captured: { nodeId: number; name: string };
    restored: { nodeId: number; outcome: string };
  }>();

  let points: NvramRecoveryPoint[] = [];
  let listLoading = true;
  let listError = '';
  let labelInput = '';
  let capturing = false;
  let captureError = '';
  let confirmDeleteName = '';
  let deletingName = '';
  let deleteError = '';
  let closed = false;

  // -- compare (#796 task 16): exactly two points, baseline then candidate --
  let compareSelection: string[] = [];
  let comparing = false;
  let comparison: NvramComparison | null = null;
  let compareError = '';
  let compareGeneration = 0;

  // -- restore review/selection (#796 task 16), digest-bound ---------------
  let reviewName: string | null = null;
  let review: NvramRestoreReview | null = null;
  let reviewLoading = false;
  let reviewError = '';
  let reviewGeneration = 0;
  let ackChecked = false;
  let restoring = false;
  /** The in-flight submit, if any; identity-guards the busy cleanup so a stale
      outcome can never strand `restoring=true` on the current dialog. */
  let restoreSubmit: object | null = null;
  let restoreError = '';
  let restoreOutcome: string | null = null;
  let approvalPending: NvramRestoreApproval | null = null;

  let listGeneration = 0;
  let actionGeneration = 0;

  let modalEl: HTMLDivElement | null = null;
  let returnFocusEl: HTMLElement | null = null;

  $: canCapture = nodeStopped && !capturing && !deletingName;
  $: canCompare = compareSelection.length === 2 && !comparing;
  // The restore submits only the 64-hex digest of the latest review, only
  // while the node stays stopped, and only with the acknowledgement the
  // loaded review actually binds (ticking the box re-fetches the review, so
  // a digest computed for a different acknowledgement can never be sent).
  $: digestExecutable =
    Boolean(review?.review_digest) && /^[0-9a-fA-F]{64}$/.test(review?.review_digest ?? '');
  $: canRestore =
    nodeStopped &&
    reviewName !== null &&
    review !== null &&
    !reviewLoading &&
    digestExecutable &&
    review.acknowledged === ackChecked &&
    (!review.acknowledge_required || ackChecked) &&
    !restoring;

  function formatCaptured(value: string | null | undefined): string {
    if (!value) return 'unknown time';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
  }

  async function load() {
    const generation = ++listGeneration;
    listLoading = true;
    listError = '';
    try {
      const result = await listNvramRecoveryPoints(labId, nodeId);
      if (closed || generation !== listGeneration) return;
      points = result;
      // A reload (capture, delete, restore) must not leave selections pointing
      // at vanished or invalid archives: prune to names still present+valid.
      const pruned = compareSelection.filter((name) =>
        result.some((item) => item.name === name && item.valid)
      );
      if (pruned.length !== compareSelection.length) {
        compareSelection = pruned;
        compareGeneration += 1;
        comparison = null;
        compareError = '';
      }
    } catch (error) {
      if (closed || generation !== listGeneration) return;
      points = [];
      listError =
        error instanceof Error ? error.message : 'Could not load NVRAM recovery points.';
    } finally {
      if (!closed && generation === listGeneration) listLoading = false;
    }
  }

  async function capture() {
    if (!canCapture) return;
    const trimmed = labelInput.trim();
    const generation = ++actionGeneration;
    capturing = true;
    captureError = '';
    try {
      const result = await captureNvramRecoveryPoint(labId, nodeId, trimmed || null);
      if (closed || generation !== actionGeneration) return;
      labelInput = '';
      dispatch('captured', { nodeId, name: result.name });
      await load();
    } catch (error) {
      if (closed || generation !== actionGeneration) return;
      captureError =
        error instanceof Error ? error.message : 'Could not capture the recovery point.';
    } finally {
      if (!closed && generation === actionGeneration) capturing = false;
    }
  }

  /** Inline confirmation for one inactive-valid row; the row names the point. */
  function askDelete(name: string) {
    if (deletingName || capturing) return;
    const target = points.find((item) => item.name === name);
    if (!target || !target.valid || target.active) return;
    confirmDeleteName = name;
    deleteError = '';
  }

  function cancelDelete() {
    confirmDeleteName = '';
  }

  async function confirmDelete() {
    const name = confirmDeleteName;
    if (!name || deletingName || capturing) return;
    const generation = ++actionGeneration;
    deletingName = name;
    deleteError = '';
    try {
      await deleteNvramRecoveryPoint(labId, nodeId, name);
      if (closed || generation !== actionGeneration) return;
      confirmDeleteName = '';
      await load();
    } catch (error) {
      if (closed || generation !== actionGeneration) return;
      confirmDeleteName = '';
      deleteError =
        error instanceof Error ? error.message : 'Could not delete the recovery point.';
    } finally {
      if (!closed && generation === actionGeneration) deletingName = '';
    }
  }

  // -- compare (#796 task 16) -------------------------------------------------

  /**
   * Exactly two points compare; a third check deterministically replaces the
   * oldest selection, and any change retires the displayed comparison.
   */
  function toggleCompare(name: string) {
    if (comparing) return;
    compareSelection = compareSelection.includes(name)
      ? compareSelection.filter((item) => item !== name)
      : [...compareSelection.slice(-1), name];
    compareGeneration += 1;
    comparison = null;
    compareError = '';
  }

  async function runCompare() {
    if (!canCompare || compareSelection.length !== 2) return;
    const [left, right] = compareSelection;
    const generation = ++compareGeneration;
    comparing = true;
    comparison = null;
    compareError = '';
    try {
      const result = await compareNvramRecoveryPoints(labId, nodeId, left, right);
      if (closed || generation !== compareGeneration) return;
      comparison = result;
    } catch (error) {
      if (closed || generation !== compareGeneration) return;
      compareError = error instanceof Error ? error.message : 'The comparison failed.';
    } finally {
      if (!closed && generation === compareGeneration) comparing = false;
    }
  }

  // -- restore review/selection (#796 task 16) --------------------------------

  async function requestReview(name: string, acknowledgeMismatch: boolean) {
    const generation = ++reviewGeneration;
    // An acknowledgement re-fetch failure keeps the previously loaded review;
    // only a failed initial load leaves the review empty.
    const hadReview = review !== null;
    reviewLoading = true;
    reviewError = '';
    try {
      const result = await reviewNvramRecoveryRestore(labId, nodeId, name, acknowledgeMismatch);
      if (closed || generation !== reviewGeneration || reviewName !== name) return;
      review = result;
    } catch (error) {
      if (closed || generation !== reviewGeneration || reviewName !== name) return;
      if (!hadReview) review = null;
      reviewError =
        error instanceof Error ? error.message : 'The restore review failed.';
    } finally {
      if (!closed && generation === reviewGeneration && reviewName === name) {
        reviewLoading = false;
      }
    }
  }

  function openReview(name: string) {
    if (!nodeStopped || capturing || deletingName !== '' || restoring) return;
    reviewName = name;
    review = null;
    reviewError = '';
    restoreError = '';
    restoreOutcome = null;
    approvalPending = null;
    ackChecked = false;
    void requestReview(name, false);
  }

  function backToHistory() {
    if (restoring) return;
    reviewName = null;
    review = null;
    reviewError = '';
    restoreError = '';
    restoreOutcome = null;
    approvalPending = null;
    ackChecked = false;
    reviewGeneration += 1;
  }

  /** Ticking the acknowledgement re-fetches the review with it, so the digest the restore binds always matches the acknowledgement actually given. */
  async function toggleAcknowledge(event: Event) {
    if (restoring) return;
    const checked =
      event.currentTarget instanceof HTMLInputElement ? event.currentTarget.checked : false;
    ackChecked = checked;
    if (reviewName) await requestReview(reviewName, checked);
  }

  async function submitRestore() {
    if (!canRestore || !review || !reviewName || !review.review_digest) return;
    const generation = reviewGeneration;
    const name = reviewName;
    const submit = {};
    restoreSubmit = submit;
    restoring = true;
    restoreError = '';
    try {
      const result = await restoreNvramRecoveryPoint(
        labId,
        nodeId,
        name,
        review.review_digest,
        ackChecked
      );
      if (closed || generation !== reviewGeneration || reviewName !== name) return;
      if (result.kind === 'approval_pending') {
        // A token's selection waits on the account's approval: not a restore.
        approvalPending = result.approval;
        review = null;
      } else {
        restoreOutcome = result.outcome;
        dispatch('restored', { nodeId, outcome: result.outcome });
        await load();
      }
    } catch (error) {
      if (closed || generation !== reviewGeneration || reviewName !== name) return;
      restoreError = error instanceof Error ? error.message : 'The restore failed.';
    } finally {
      // The busy state is the submit's own: it always clears when the current
      // submit finishes, even if the review moved on (ack/back) mid-flight —
      // the outcome writes above stay generation-guarded, so a stale result
      // still cannot overwrite a newer review.
      if (!closed && restoreSubmit === submit) {
        restoreSubmit = null;
        restoring = false;
      }
    }
  }

  // -- focus management (matches ConfigBackupsDialog) -------------------------

  function close() {
    closed = true;
    listGeneration += 1;
    actionGeneration += 1;
    compareGeneration += 1;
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
    aria-labelledby="nvram-recovery-title"
    data-testid="nvram-recovery-dialog"
  >
    <div class="flex items-start justify-between gap-3 border-b border-gray-800 px-5 py-4">
      <div class="min-w-0">
        <h2 id="nvram-recovery-title" class="truncate text-lg font-semibold text-gray-100">
          NVRAM recovery points for {nodeName}
        </h2>
        <p class="mt-0.5 text-xs text-gray-400">
          Versioned NVRAM history, newest first. The active point boots on the next Saved start.
        </p>
      </div>
      <button
        type="button"
        class="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-gray-700 text-gray-300 transition hover:border-gray-500 hover:text-white"
        aria-label="Close NVRAM recovery dialog"
        on:click={close}
      >
        ×
      </button>
    </div>

    <div class="flex-1 space-y-4 overflow-y-auto px-5 py-4">
      {#if reviewName}
        <!-- Restore review view (#796 task 16): identity, digests, effects. -->
        <div class="flex items-center justify-between gap-2">
          <button
            type="button"
            data-testid="nvram-review-back"
            class="rounded-full border border-gray-700 px-2.5 py-1 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-gray-500 hover:text-white disabled:opacity-40"
            disabled={restoring}
            on:click={backToHistory}
          >
            Back to history
          </button>
          <span class="break-all text-[11px] text-gray-500">{reviewName}</span>
        </div>

        {#if reviewError}
          <p class="text-sm text-amber-300" role="alert" data-testid="nvram-restore-review-error">
            {reviewError}
            <button
              type="button"
              class="ml-1 underline disabled:opacity-50"
              disabled={restoring}
              on:click={() => reviewName && void requestReview(reviewName, ackChecked)}
            >
              Retry
            </button>
          </p>
        {:else if reviewLoading}
          <p class="text-sm text-gray-400" role="status">Loading restore review…</p>
        {/if}

        {#if review}
          <section
            class="rounded-xl border border-gray-800 bg-gray-950/40 p-3"
            data-testid="nvram-restore-review"
          >
            <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Restore review</div>
            <dl class="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-[12px] text-gray-300">
              <dt>Selected</dt>
              <dd class="break-all" data-testid="nvram-review-selected">
                {review.selected.label ? `${review.selected.label} · ` : ''}{review.selected.name} ·
                {formatDiskBytes(review.selected.bytes)} · sha256 {review.selected.sha256}
              </dd>
              <dt>Active</dt>
              <dd class="break-all" data-testid="nvram-review-active">
                {#if review.active}
                  {review.active.label ? `${review.active.label} · ` : ''}{review.active.name} · sha256
                  {review.active.sha256}
                {:else}
                  No active recovery point
                {/if}
              </dd>
              <dt>Current</dt>
              <dd class="break-all" data-testid="nvram-review-current">
                {#if review.current_files.length}
                  {review.current_files.map((item) => item.component).join(', ')} · digests
                  {review.current_files.map((item) => item.sha256).join(', ')}
                {:else}
                  The node has no saved NVRAM state.
                {/if}
              </dd>
            </dl>

            {#if review.mismatches.length}
              <ul class="mt-2 space-y-1" data-testid="nvram-review-mismatches">
                {#each review.mismatches as mismatch (mismatch.kind)}
                  <li class="text-[11px] text-amber-300">
                    {mismatch.kind}: archive {mismatch.archive ?? 'unknown'} ≠ current
                    {mismatch.current ?? 'unknown'}
                  </li>
                {/each}
              </ul>
            {/if}

            <ul class="mt-2 space-y-1" data-testid="nvram-review-components">
              {#each review.components as entry (entry.component)}
                <li class="break-all text-[11px] text-gray-300">
                  {entry.component} · {entry.action}{entry.omitted
                    ? ' (deleted — exists only on the node now)'
                    : ''} · {formatDiskBytes(entry.bytes)} · sha256 {entry.sha256}
                </li>
              {/each}
            </ul>

            <p class="mt-2 text-[11px] text-gray-400" data-testid="nvram-review-downtime">
              {review.downtime}
            </p>
            <p class="mt-1 text-[11px] text-gray-400" data-testid="nvram-review-next-boot">
              The selected point applies on the next {review.next_boot} boot.
            </p>
            <p class="sr-only" data-testid="nvram-review-digest">{review.review_digest}</p>

            {#if review.acknowledge_required}
              <label class="mt-2 flex items-start gap-2 text-[11px] text-amber-200">
                <input
                  type="checkbox"
                  class="mt-0.5 h-3.5 w-3.5 accent-amber-500"
                  data-testid="nvram-restore-acknowledge"
                  checked={ackChecked}
                  disabled={restoring}
                  on:change={(event) => void toggleAcknowledge(event)}
                />
                <span>
                  The recovery point and the node do not match; I acknowledge the mismatch and
                  accept the next-Saved consequences.
                </span>
              </label>
            {/if}

            <button
              type="button"
              data-testid="nvram-restore-submit"
              disabled={!canRestore}
              on:click={() => void submitRestore()}
              class="mt-3 rounded-full border border-blue-500/40 bg-blue-500/15 px-3 py-1.5 text-xs text-blue-100 transition hover:bg-blue-500/25 disabled:opacity-50"
            >
              {restoring ? 'Selecting…' : 'Select for next Saved boot'}
            </button>
          </section>
        {/if}

        {#if restoreError}
          <p class="text-xs text-amber-300" role="alert" data-testid="nvram-restore-error">
            {restoreError}
          </p>
        {/if}
        {#if approvalPending}
          <p
            class="rounded-lg border border-sky-800/60 bg-sky-950/30 px-3 py-2 text-[11px] text-sky-200"
            role="status"
            data-testid="nvram-restore-pending"
          >
            Approval requested — pending approval {approvalPending.id}. A signed-in user of this
            account must decide it before the selection applies on a Saved boot.
          </p>
        {/if}
        {#if restoreOutcome}
          <p
            class="rounded-lg border border-emerald-800/60 bg-emerald-950/30 px-3 py-2 text-[11px] text-emerald-200"
            role="status"
            data-testid="nvram-restore-outcome"
          >
            {restoreOutcome === 'already_selected'
              ? 'already_selected — this point is already the active recovery point.'
              : 'selected — the point now boots on the next Saved start.'}
          </p>
        {/if}
      {:else}
      {#if listLoading}
        <p class="text-sm text-gray-400" role="status">Loading NVRAM recovery points…</p>
      {:else if listError}
        <p class="text-sm text-amber-300" role="alert" data-testid="nvram-recovery-error">
          {listError}
          <button type="button" class="ml-1 underline" on:click={load}>Retry</button>
        </p>
      {:else if points.length === 0}
        <p class="text-sm text-gray-400">No NVRAM recovery points for this node yet.</p>
      {:else}
        {#if !nodeStopped}
          <p class="text-[11px] text-amber-300" data-testid="nvram-restore-running-note">
            Stop the node before reviewing or selecting a recovery point; the review binds to the
            stopped node's state, and the selected point applies on the next Saved boot.
          </p>
        {/if}
        <ul class="space-y-2">
          {#each points as point (point.name)}
            <li
              class="rounded-xl border border-gray-800 bg-gray-950/60 px-3 py-2"
              data-testid="nvram-recovery-row"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="min-w-0">
                  <div class="flex flex-wrap items-center gap-1.5">
                    {#if point.label}
                      <span class="truncate text-xs font-medium text-gray-200" title={point.label}>
                        {point.label}
                      </span>
                    {/if}
                    {#if point.active}
                      <span
                        class="rounded-full border border-emerald-700/50 bg-emerald-900/30 px-1.5 py-0.5 text-[9px] uppercase tracking-wider text-emerald-300"
                        data-testid="nvram-recovery-active-badge"
                      >
                        Active
                      </span>
                    {/if}
                    {#if point.legacy}
                      <span
                        class="rounded-full border border-sky-700/50 bg-sky-900/30 px-1.5 py-0.5 text-[9px] uppercase tracking-wider text-sky-300"
                        data-testid="nvram-recovery-legacy-badge"
                      >
                        Legacy
                      </span>
                    {/if}
                  </div>
                  <div class="mt-0.5 break-all text-[11px] text-gray-500" title={point.name}>
                    {point.name}
                  </div>
                  {#if !point.valid}
                    <p class="mt-1 text-[11px] text-amber-300" data-testid="nvram-recovery-invalid">
                      Invalid archive{#if point.error} — {point.error}{/if}
                    </p>
                  {:else}
                    <div class="mt-0.5 text-[11px] text-gray-500">
                      {formatCaptured(point.captured_at)}
                      {#if point.bytes != null} · {formatDiskBytes(point.bytes)}{/if}
                      {#if point.files != null}
                        · {point.files.length} component{point.files.length === 1 ? '' : 's'}
                      {/if}
                    </div>
                  {/if}
                </div>
                <div class="flex shrink-0 items-center gap-2">
                  {#if point.valid}
                    <label
                      class="inline-flex cursor-pointer items-center gap-1 rounded-full border border-gray-700 px-2 py-1 text-[10px] uppercase tracking-[0.05em] text-gray-300"
                    >
                      <input
                        type="checkbox"
                        class="h-3 w-3 accent-blue-500"
                        data-testid="nvram-compare-select"
                        aria-label="Compare {point.label || point.name}"
                        checked={compareSelection.includes(point.name)}
                        disabled={comparing}
                        on:change={() => toggleCompare(point.name)}
                      />
                      Compare
                    </label>
                    <button
                      type="button"
                      class="rounded-full border border-gray-700 px-2.5 py-1 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white disabled:opacity-40"
                      disabled={!nodeStopped || capturing || deletingName !== '' || restoring}
                      aria-label="Review {point.label || point.name}"
                      title={nodeStopped
                        ? 'Review what selecting this point changes'
                        : 'Stop the node before reviewing a recovery point'}
                      on:click={() => openReview(point.name)}
                    >
                      Review
                    </button>
                  {/if}
                  <button
                    type="button"
                    class="rounded-full border border-gray-700 px-2.5 py-1 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-red-500 hover:text-white disabled:opacity-40"
                    disabled={!point.valid || point.active || deletingName !== '' || capturing}
                    title={point.active
                      ? 'The active recovery point cannot be deleted'
                      : 'Delete this recovery point'}
                    on:click={() => askDelete(point.name)}
                  >
                    Delete
                  </button>
                  {#if point.valid}
                    <a
                      class="rounded-full border border-gray-700 px-2.5 py-1 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
                      href={nvramRecoveryDownloadUrl(labId, nodeId, point.name)}
                      download={point.name}
                    >
                      Download
                    </a>
                  {/if}
                </div>
              </div>
              {#if deletingName === point.name}
                <p class="mt-1 text-[11px] text-gray-400" role="status">Deleting…</p>
              {/if}
              {#if confirmDeleteName === point.name}
                <div
                  class="mt-2 rounded-lg border border-red-800/60 bg-red-950/30 px-3 py-2"
                  role="alert"
                  data-testid="nvram-delete-confirm"
                >
                  <p class="text-[11px] text-red-200">
                    Delete {point.name}? The archive is removed permanently and cannot be undone.
                  </p>
                  <div class="mt-2 flex items-center gap-2">
                    <button
                      type="button"
                      class="rounded-full border border-red-500/50 bg-red-500/15 px-2.5 py-1 text-[10px] uppercase tracking-[0.05em] text-red-200 transition hover:bg-red-500/25 disabled:opacity-50"
                      disabled={deletingName !== '' || capturing}
                      on:click={() => void confirmDelete()}
                    >
                      Delete permanently
                    </button>
                    <button
                      type="button"
                      class="rounded-full border border-gray-700 px-2.5 py-1 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-gray-500 hover:text-white"
                      disabled={deletingName !== '' || capturing}
                      on:click={cancelDelete}
                    >
                      Cancel
                    </button>
                  </div>
                </div>
              {/if}
            </li>
          {/each}
        </ul>

        {#if points.some((item) => item.valid)}
          <section class="rounded-xl border border-gray-800 bg-gray-950/40 p-3" aria-label="Compare">
            <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Compare</div>
            <p class="mt-1 text-[11px] text-gray-500">
              Tick exactly two points — baseline first, then candidate. Ticking a third replaces
              the oldest selection.
            </p>
            <div class="mt-2 flex flex-wrap items-center gap-2">
              <button
                type="button"
                data-testid="nvram-compare-submit"
                disabled={!canCompare}
                on:click={() => void runCompare()}
                class="rounded-full border border-blue-500/40 bg-blue-500/15 px-3 py-1.5 text-xs text-blue-100 transition hover:bg-blue-500/25 disabled:opacity-50"
              >
                {comparing ? 'Comparing…' : 'Compare'}
              </button>
              {#if compareSelection.length > 0}
                <span class="text-[11px] text-gray-500">
                  {compareSelection.length} of 2 selected
                </span>
              {/if}
            </div>
            {#if comparison}
              <section
                class="mt-2 rounded-lg border border-gray-800 bg-gray-950/60 px-3 py-2"
                aria-label="Comparison result"
                data-testid="nvram-compare-result"
              >
                <p class="break-all text-[11px] text-gray-400">
                  {comparison.left.name} (baseline) → {comparison.right.name} (candidate)
                </p>
                <ul class="mt-1 space-y-1">
                  {#each comparison.components as entry (entry.component)}
                    <li class="break-all text-[11px] text-gray-300" data-testid="nvram-compare-row">
                      {entry.component} · <span class="text-gray-100">{entry.status}</span> ·
                      {#if entry.left}
                        {formatDiskBytes(entry.left.bytes)} sha256 {entry.left.sha256}
                      {:else}
                        absent
                      {/if}
                      →
                      {#if entry.right}
                        {formatDiskBytes(entry.right.bytes)} sha256 {entry.right.sha256}
                      {:else}
                        absent
                      {/if}
                    </li>
                  {/each}
                </ul>
              </section>
            {/if}
            {#if compareError}
              <p class="mt-2 text-xs text-amber-300" role="alert" data-testid="nvram-compare-error">
                {compareError}
              </p>
            {/if}
          </section>
        {/if}
      {/if}

      {#if captureError}
        <p class="text-xs text-amber-300" role="alert" data-testid="nvram-capture-error">
          {captureError}
        </p>
      {/if}
      {#if deleteError}
        <p class="text-xs text-amber-300" role="alert" data-testid="nvram-delete-error">
          {deleteError}
          <button
            type="button"
            class="ml-1 underline"
            on:click={() => {
              deleteError = '';
            }}
          >
            Dismiss
          </button>
        </p>
      {/if}

      <section class="rounded-xl border border-gray-800 bg-gray-950/40 p-3" aria-label="Capture">
        <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Capture</div>
        {#if !nodeStopped}
          <p class="mt-2 text-[11px] text-amber-300" data-testid="nvram-capture-running-note">
            Stop the node before capturing; the backend captures a stopped node's NVRAM only.
          </p>
        {/if}
        <div class="mt-2 flex flex-wrap items-center gap-2">
          <label class="min-w-0 flex-1">
            <span class="sr-only">Recovery point label</span>
            <input
              type="text"
              bind:value={labelInput}
              data-testid="nvram-capture-label"
              maxlength="64"
              placeholder="Label (optional)"
              disabled={!nodeStopped}
              class="w-full rounded-lg border border-gray-800 bg-gray-900 px-2 py-1.5 text-xs text-gray-100 disabled:opacity-50"
            />
          </label>
          <button
            type="button"
            disabled={!canCapture}
            data-testid="nvram-capture-submit"
            on:click={() => void capture()}
            class="rounded-full border border-blue-500/40 bg-blue-500/15 px-3 py-1.5 text-xs text-blue-100 transition hover:bg-blue-500/25 disabled:opacity-50"
          >
            {capturing ? 'Capturing…' : 'Capture recovery point'}
          </button>
        </div>
      </section>
      {/if}
    </div>

    <div class="flex justify-end gap-2 border-t border-gray-800 px-5 py-3">
      <button
        type="button"
        on:click={close}
        data-testid="nvram-recovery-close"
        class="rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
      >
        Close
      </button>
    </div>
  </div>
</div>
