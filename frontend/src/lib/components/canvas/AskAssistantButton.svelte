<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!-- "Ask the assistant about this output" on a console tab's toolbar (#564).
     Opens the assistant with this console attached. The assistant reads the
     screen on the server, so the button only names the node. When the
     assistant's console tools are off it stays visible but disabled, with the
     reason as its tooltip and as text. -->
<script lang="ts">
  import { MessageCircleQuestion } from 'lucide-svelte';

  export let nodeName: string;
  export let onAsk: () => void;
  /** Why the action cannot be used now; empty when it can. */
  export let blockedReason = '';

  $: blocked = blockedReason !== '';
</script>

<span class="inline-flex items-center gap-1">
  <button
    type="button"
    class="inline-flex items-center justify-center rounded-md border border-gray-700 bg-gray-950 px-1.5 py-[3px] text-gray-300 transition hover:border-blue-500 hover:text-white disabled:cursor-not-allowed disabled:opacity-40"
    aria-label={`Ask the assistant about this output on ${nodeName}`}
    title={blocked ? blockedReason : 'Ask the assistant about this output'}
    disabled={blocked}
    data-testid="console-ask-assistant"
    on:click={() => !blocked && onAsk()}
    on:pointerdown={(event) => event.stopPropagation()}
  >
    <MessageCircleQuestion class="h-3.5 w-3.5" aria-hidden="true" />
  </button>
  {#if blocked}
    <span class="max-w-[10rem] truncate text-[10px] text-gray-400" title={blockedReason} data-testid="console-ask-assistant-reason">{blockedReason}</span>
  {/if}
</span>
