<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  What the lab assistant did to answer (#560): one row per tool call, in the
  order the calls began, in plain words. A row opens to the raw arguments and
  the beginning of the result; "Show raw details" opens every row at once.

  The outcome is never colour alone: each state has its own icon and its own
  word, spoken to assistive technology and shown for the states that need
  attention.
-->
<script lang="ts">
  import { Ban, ChevronRight, CircleCheck, CircleX, LoaderCircle } from 'lucide-svelte';
  import { STEP_STATUS_TEXT, type AssistantStep } from '$lib/services/labAssistant';

  export let steps: AssistantStep[] = [];
  /** False once the turn ended: a step still "running" then was cut short. */
  export let turnRunning = false;

  let expanded: Record<string, boolean> = {};
  let showRaw = false;

  type Shown = keyof typeof STEP_STATUS_TEXT;

  function shownStatus(step: AssistantStep, running: boolean): Shown {
    if (step.status === 'cancelled') return 'interrupted';
    return step.status === 'running' && !running ? 'interrupted' : step.status;
  }

  function toggle(id: string) {
    expanded = { ...expanded, [id]: !expanded[id] };
  }

  function pretty(args: Record<string, unknown> | null | undefined): string {
    return args ? JSON.stringify(args, null, 2) : '';
  }

  $: count = steps.length;
  // Compact steps (a reloaded conversation) carry no raw details to open.
  $: anyDetail = steps.some((step) => !!step.detail);
</script>

<section
  aria-label="Assistant activity"
  class="w-full max-w-[92%] rounded-lg border border-gray-800 bg-gray-950/60 px-2 py-1.5"
  data-testid="assistant-activity"
>
  <div class="flex flex-wrap items-center justify-between gap-2">
    <h3 class="text-[11px] font-medium text-gray-300">Activity · {count} {count === 1 ? 'step' : 'steps'}</h3>
    {#if anyDetail}
      <button
        type="button"
        class="rounded-md border border-gray-700 px-1.5 py-0.5 text-[10px] text-gray-300 hover:border-blue-500 hover:text-white"
        aria-pressed={showRaw}
        on:click={() => (showRaw = !showRaw)}
        data-testid="assistant-raw-toggle"
      >
        {showRaw ? 'Hide raw details' : 'Show raw details'}
      </button>
    {/if}
  </div>

  <ol class="mt-1 space-y-0.5">
    {#each steps as step (step.id)}
      {@const shown = shownStatus(step, turnRunning)}
      {@const detail = step.detail}
      {@const open = !!detail && (showRaw || !!expanded[step.id])}
      <li data-testid="assistant-step" data-step-id={step.id} data-status={shown}>
        <!-- A real button when there is something to open; the handler is inert otherwise. -->
        <!-- svelte-ignore a11y_no_static_element_interactions -->
        <svelte:element
          this={detail ? 'button' : 'div'}
          type={detail ? 'button' : undefined}
          class={`flex w-full items-start gap-1.5 rounded-md px-1 py-1 text-left text-[11px] text-gray-200 ${detail ? 'hover:bg-gray-800/60 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400' : ''}`}
          aria-expanded={detail ? open : undefined}
          aria-controls={open ? `assistant-step-detail-${step.id}` : undefined}
          on:click={() => detail && toggle(step.id)}
        >
          {#if detail}
            <ChevronRight class={`mt-0.5 h-3 w-3 shrink-0 text-gray-400 transition-transform ${open ? 'rotate-90' : ''}`} aria-hidden="true" />
          {:else}
            <span class="h-3 w-3 shrink-0" aria-hidden="true"></span>
          {/if}
          {#if shown === 'running'}
            <LoaderCircle class="mt-0.5 h-3.5 w-3.5 shrink-0 animate-spin text-blue-300" aria-hidden="true" />
          {:else if shown === 'ok'}
            <CircleCheck class="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-300" aria-hidden="true" />
          {:else if shown === 'refused'}
            <Ban class="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-300" aria-hidden="true" />
          {:else}
            <CircleX class="mt-0.5 h-3.5 w-3.5 shrink-0 text-red-300" aria-hidden="true" />
          {/if}
          <span class="min-w-0 flex-1">
            <span class="break-words">{step.label}</span>
            <span class="sr-only">: {STEP_STATUS_TEXT[shown]}.</span>
            {#if shown !== 'ok' && shown !== 'running'}
              <span class="ml-1 rounded border border-gray-700 px-1 text-[10px] text-gray-300" aria-hidden="true">{STEP_STATUS_TEXT[shown]}</span>
            {/if}
            {#if step.summary}
              <span class="block break-words text-[10px] text-gray-400" data-testid="assistant-step-summary">{step.summary}</span>
            {/if}
          </span>
        </svelte:element>
        {#if detail && open}
          <div id={`assistant-step-detail-${step.id}`} class="ml-6 mt-0.5 space-y-1 pb-1" data-testid="assistant-step-detail">
            {#if detail.args}
              <p class="text-[10px] text-gray-400">Arguments</p>
              <!-- A scrollable region must be focusable so keyboard users can scroll it. -->
              <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
              <pre
                tabindex="0"
                aria-label={`Arguments of ${step.label}`}
                class="max-h-32 overflow-auto rounded-md border border-gray-800 bg-gray-950 p-1.5 font-mono text-[10px] leading-relaxed text-gray-200 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
                data-testid="assistant-step-args">{pretty(detail.args)}</pre>
            {/if}
            {#if detail.result_preview}
              <p class="text-[10px] text-gray-400">Result (beginning)</p>
              <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
              <pre
                tabindex="0"
                aria-label={`Result of ${step.label}`}
                class="max-h-40 overflow-auto whitespace-pre-wrap break-words rounded-md border border-gray-800 bg-gray-950 p-1.5 font-mono text-[10px] leading-relaxed text-gray-200 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
                data-testid="assistant-step-result">{detail.result_preview}</pre>
            {/if}
            {#if !detail.args && !detail.result_preview}
              <p class="text-[10px] text-gray-400">No further details.</p>
            {/if}
          </div>
        {/if}
      </li>
    {/each}
  </ol>
</section>
