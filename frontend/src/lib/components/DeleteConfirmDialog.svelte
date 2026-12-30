<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!-- Shared destructive-confirm popup for node/lab deletes (#338). -->
<script lang="ts">
  import { createEventDispatcher, onDestroy, onMount } from 'svelte';

  export let title: string;
  export let message: string;
  export let items: string[] = [];
  export let confirmLabel = 'Delete';
  export let busy = false;
  export let destructive = true;
  export let progress: string | null = null;
  export let canStop = false;
  export let testId = 'delete-confirm';

  const dispatch = createEventDispatcher<{ confirm: void; cancel: void; stop: void }>();

  let dialog: HTMLDivElement | null = null;
  let cancelButton: HTMLButtonElement | null = null;
  let confirmButton: HTMLButtonElement | null = null;
  let stopButton: HTMLButtonElement | null = null;
  let returnFocus: HTMLElement | SVGElement | null = null;

  onMount(() => {
    const active = document.activeElement;
    if (active instanceof HTMLElement || active instanceof SVGElement) returnFocus = active;
    (busy ? stopButton ?? dialog : cancelButton)?.focus();
  });

  $: if (busy && dialog) (stopButton ?? dialog).focus();

  onDestroy(() => {
    if (returnFocus?.isConnected &&
      (document.activeElement === document.body || dialog?.contains(document.activeElement))) {
      returnFocus.focus();
    }
  });

  function cancel() {
    if (busy) return;
    dispatch('cancel');
  }

  function handleKeydown(event: KeyboardEvent) {
    if (event.defaultPrevented || event.isComposing) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      cancel();
    } else if (event.key === 'Tab') {
      event.preventDefault();
      if (busy) (stopButton ?? dialog)?.focus();
      else if (document.activeElement === cancelButton) confirmButton?.focus();
      else cancelButton?.focus();
    }
  }
</script>

<div
  class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
  role="presentation"
  on:click|self={cancel}
  on:keydown={handleKeydown}
>
  <div
    bind:this={dialog}
    tabindex="-1"
    aria-busy={busy}
    class="w-full max-w-md rounded-2xl border border-gray-700 bg-gray-900 p-5 shadow-2xl"
    role="dialog"
    aria-modal="true"
    aria-labelledby="{testId}-title"
    aria-describedby="{testId}-message"
    data-testid="{testId}-dialog"
  >
    <h2 id="{testId}-title" class="text-lg font-semibold text-gray-100">{title}</h2>
    <p id="{testId}-message" class="mt-2 text-sm text-gray-300">{message}</p>
    {#if items.length > 0}
      <ul
        class="mt-3 max-h-40 space-y-1 overflow-y-auto rounded-lg border border-gray-700/80 bg-gray-950/60 px-3 py-2 text-xs text-gray-200"
        data-testid="{testId}-items"
      >
        {#each items as item}
          <li class="truncate" title={item}>{item}</li>
        {/each}
      </ul>
    {/if}
    {#if progress}
      <p role="status" class="mt-3 text-xs text-gray-300">{progress}</p>
    {/if}
    <div class="mt-5 flex justify-end gap-2">
      {#if busy && canStop}
        <button type="button" bind:this={stopButton} on:click={() => dispatch('stop')}
          class="rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 hover:border-blue-500">
          Stop remaining
        </button>
      {/if}
      <button
        type="button"
        bind:this={cancelButton}
        class="rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white disabled:opacity-40"
        disabled={busy}
        on:click={cancel}
        data-testid="{testId}-cancel">Cancel</button
      >
      <button
        type="button"
        bind:this={confirmButton}
        class={`rounded-md border px-3 py-2 text-[10px] uppercase tracking-[0.05em] transition disabled:opacity-40 ${
          destructive ? 'border-red-500/60 text-red-200 hover:bg-red-500/10'
            : 'border-blue-500/60 text-blue-100 hover:bg-blue-500/15'
        }`}
        disabled={busy}
        on:click={() => dispatch('confirm')}
        data-testid="{testId}-confirm">{confirmLabel}</button
      >
    </div>
  </div>
</div>
