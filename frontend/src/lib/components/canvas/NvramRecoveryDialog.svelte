<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!-- #796 — list a stopped IOL/IOU or Dynamips node's NVRAM recovery point
     history: capture a new versioned point, download versioned archives, and
     delete inactive points after confirmation. Only metadata is rendered —
     names, labels, timestamps, byte counts, component counts and SHA-256
     digests; NVRAM and component bytes stay server-side. -->
<script lang="ts">
  import { createEventDispatcher, onDestroy, onMount, tick } from 'svelte';
  import {
    captureNvramRecoveryPoint,
    deleteNvramRecoveryPoint,
    listNvramRecoveryPoints,
    nvramRecoveryDownloadUrl,
    type NvramRecoveryPoint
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

  let listGeneration = 0;
  let actionGeneration = 0;

  let modalEl: HTMLDivElement | null = null;
  let returnFocusEl: HTMLElement | null = null;

  $: canCapture = nodeStopped && !capturing && !deletingName;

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

  // -- focus management (matches ConfigBackupsDialog) -------------------------

  function close() {
    closed = true;
    listGeneration += 1;
    actionGeneration += 1;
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
