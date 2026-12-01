<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  #561 — shown over a console while the assistant or a snippet holds it.
  Always rendered so the live region exists before its text changes, which
  lets screen readers announce the pause.
-->
<script context="module" lang="ts">
  import type { ConsoleLeaseOwner } from '$lib/stores/labWs';

  export function leaseMessage(owner: ConsoleLeaseOwner | null | undefined): string {
    if (owner === 'snippet') return 'A snippet is running on this console. Keys you type are ignored until it finishes.';
    if (owner === 'assistant') return 'The assistant is running a command on this console. Keys you type are ignored until it finishes.';
    return '';
  }
</script>

<script lang="ts">
  export let owner: ConsoleLeaseOwner | null | undefined = null;
  export let label = '';

  $: message = leaseMessage(owner);
</script>

<div
  role="status"
  aria-live="polite"
  aria-label={label || undefined}
  class="pointer-events-none absolute inset-x-0 top-0 z-10"
  data-testid="console-lease-banner"
  data-owner={owner ?? ''}
>
  {#if message}
    <div
      class="mx-auto w-fit max-w-full rounded-b-md border border-t-0 border-amber-500/50 bg-amber-950/90 px-3 py-1 text-[11px] font-medium text-amber-100 shadow"
    >
      {message}
    </div>
  {/if}
</div>
