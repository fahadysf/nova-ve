<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  #561 — shown over a console while the assistant or a snippet holds it.
  The status region is always rendered so the live region exists before its
  text changes, which lets screen readers announce the pause.

  #611 — while the AI agent holds it, the banner is prominent (pulsing dot,
  amber ring round the terminal) and offers Stop assistant, which ends the
  run as Stop in the assistant panel does. Keys stay dropped, never held.
  The overlay ignores the pointer; only the button takes clicks.
-->
<script context="module" lang="ts">
  import type { ConsoleLeaseOwner } from '$lib/stores/labWs';

  export function leaseMessage(owner: ConsoleLeaseOwner | undefined, canStop = false): string {
    if (owner === 'snippet') return 'A snippet is running on this console. Keys you type are ignored until it finishes.';
    if (owner === 'assistant') {
      return canStop
        ? 'AI agent is controlling this console. Your keys are ignored until it finishes or you stop it.'
        : 'AI agent is controlling this console. Your keys are ignored until it finishes.';
    }
    return '';
  }
</script>

<script lang="ts">
  import { stopConsoleRun, type ConsoleRole } from '$lib/services/consoleStop';
  import type { ConsoleLease } from '$lib/stores/labWs';

  export let lease: ConsoleLease | undefined = undefined;
  export let label = '';
  export let labId: string;
  export let nodeId: number;
  export let consoleRole: ConsoleRole = 'primary';

  let stopRequest: { leaseId: string; error?: string } | undefined;

  $: owner = lease?.owner;
  $: leaseId = lease?.leaseId;
  $: assistant = owner === 'assistant';
  $: canStop = assistant && Boolean(leaseId);
  $: message = leaseMessage(owner, canStop);
  $: requestForLease = stopRequest?.leaseId === leaseId ? stopRequest : undefined;
  $: error = requestForLease?.error;
  $: stopping = Boolean(requestForLease && !error);

  async function stop() {
    if (!canStop || !leaseId || (stopRequest?.leaseId === leaseId && !stopRequest.error)) return;
    const request = { leaseId };
    stopRequest = request;
    try {
      await stopConsoleRun(labId, nodeId, consoleRole, leaseId);
    } catch (err) {
      if (stopRequest !== request) return;
      const message = err instanceof Error && err.message ? err.message : 'The assistant could not be stopped.';
      stopRequest = { leaseId: request.leaseId, error: message };
    }
  }
</script>

<div
  class={`pointer-events-none absolute inset-0 z-10 ${assistant ? 'ring-2 ring-inset ring-amber-500' : ''}`}
  data-testid="console-lease-banner"
  data-owner={owner ?? ''}
  data-state={assistant ? (stopping ? 'stopping' : error ? 'error' : 'assistant') : owner ?? ''}
>
  <div
    class={message
      ? `mx-auto flex w-fit max-w-full flex-wrap items-center justify-center rounded-b-md border border-t-0 shadow ${
          assistant
            ? 'gap-x-3 gap-y-1 border-amber-500 bg-amber-950 px-3 py-1.5 text-xs font-semibold text-amber-100'
            : 'border-amber-500/50 bg-amber-950/90 px-3 py-1 text-[11px] font-medium text-amber-100'
        }`
      : ''}
  >
    <div role="status" aria-live="polite" aria-label={label || undefined} class="flex min-w-0 items-center gap-2">
      {#if assistant}
        <span class="relative flex h-2.5 w-2.5 shrink-0" aria-hidden="true" data-testid="console-lease-pulse">
          <span class="absolute inline-flex h-full w-full rounded-full bg-amber-500 opacity-75 motion-safe:animate-ping"></span>
          <span class="relative inline-flex h-2.5 w-2.5 rounded-full bg-amber-500"></span>
        </span>
      {/if}
      {#if message}<span>{message}</span>{/if}
    </div>
    {#if canStop}
      <button
        type="button"
        class="pointer-events-auto shrink-0 rounded border border-amber-600 bg-amber-500 px-2 py-0.5 text-xs font-semibold text-black hover:bg-amber-600 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-500 aria-disabled:cursor-wait aria-disabled:opacity-70"
        aria-disabled={stopping}
        on:pointerdown|stopPropagation
        on:click={stop}
      >
        {stopping ? 'Stopping…' : 'Stop assistant'}
      </button>
      {#if error}
        <p class="w-full text-center font-medium text-red-300" role="alert" data-testid="console-lease-error">{error}</p>
      {/if}
    {/if}
  </div>
</div>
