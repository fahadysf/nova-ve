<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Persistent packet-capture control (#436 F6/F14). Rendered once from the
  root layout so it survives popover close, canvas clicks, Zen mode, and
  route changes within the same lab. Shows live progress with an explicit
  Cancel while capturing, and the outcome (saved / failed / cancelled)
  until the operator dismisses it. The lab switch and logout aborts happen
  in the captureSession service.
-->
<script lang="ts">
  import { onDestroy } from 'svelte';
  import { X } from 'lucide-svelte';
  import { captureSession, cancelCapture, dismissCaptureResult } from '$lib/services/captureSession';

  function label(): string {
    if (!$captureSession) return '';
    const where = $captureSession.nodeName
      ? `${$captureSession.interfaceName} on ${$captureSession.nodeName}`
      : $captureSession.interfaceName;
    return where;
  }

  // `now` ticks once a second while a capture runs so the elapsed time moves.
  let now = Date.now();
  const ticker = setInterval(() => (now = Date.now()), 1000);
  onDestroy(() => clearInterval(ticker));

  function elapsedS(at: number, startedAtMs: number): number {
    return Math.min(Math.max(0, Math.round((at - startedAtMs) / 1000)), 9999);
  }

  function toneClass(status: string): string {
    switch (status) {
      case 'saved': return 'border-emerald-500/40 text-emerald-200';
      case 'failed': return 'border-red-500/40 text-red-200';
      case 'cancelled': return 'border-gray-600 text-gray-300';
      default: return 'border-blue-500/40 text-blue-200';
    }
  }
</script>

{#if $captureSession}
  <div
    class="fixed bottom-4 right-4 z-[70] flex max-w-md items-center gap-2 rounded-xl border bg-gray-900/95 px-3 py-2 text-[11px] shadow-xl shadow-black/40 backdrop-blur {toneClass($captureSession.status)}"
    role="status"
    aria-live="polite"
    data-testid="capture-session-bar"
  >
    {#if $captureSession.status === 'capturing'}
      <span
        class="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-blue-400"
        aria-hidden="true"
      ></span>
      <span class="min-w-0 truncate">
        Capturing {label()} · {elapsedS(now, $captureSession.startedAtMs)}s of {$captureSession.durationS}s
      </span>
      <button
        type="button"
        class="shrink-0 rounded-lg border border-gray-600 px-2 py-1 text-[10px] uppercase tracking-[0.05em] text-gray-200 transition hover:border-red-400 hover:text-red-300"
        on:click={cancelCapture}
        data-testid="capture-session-cancel"
      >Cancel</button>
    {:else}
      <span class="min-w-0 truncate" data-testid="capture-session-outcome" title={$captureSession.message}>
        {label()}: {$captureSession.message}
      </span>
      <button
        type="button"
        class="shrink-0 rounded-lg border border-gray-600 p-1 text-gray-400 transition hover:border-gray-400 hover:text-gray-200"
        on:click={dismissCaptureResult}
        aria-label="Dismiss capture result"
        data-testid="capture-session-dismiss"
      >
        <X class="h-3 w-3" aria-hidden="true" />
      </button>
    {/if}
  </div>
{/if}
