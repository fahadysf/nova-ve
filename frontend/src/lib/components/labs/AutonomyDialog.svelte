<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Opt-in to Autonomous mode (#563). Nothing is requested until the user ticks
  "I understand" and presses the button; Cancel, Escape or a refusal returns
  to Review. Focus stays inside the dialog while it is open.
-->
<script lang="ts">
  import { onMount, tick } from 'svelte';
  import type { AssistantAutonomyStatus } from '$lib/services/labAssistant';

  export let labName = '';
  export let labPath = '';
  export let caps: AssistantAutonomyStatus;
  export let busy = false;
  export let error = '';
  export let onCancel: () => void = () => {};
  export let onConfirm: (values: { minutes: number; max_plans: number; max_config_lines?: number }) => void = () => {};

  let minutes: number | string = caps.max_minutes;
  let maxPlans: number | string = caps.max_plans;
  let maxLines: number | string = caps.max_config_lines;
  let understood = false;
  let dialogElement: HTMLElement;
  let checkboxElement: HTMLInputElement;

  function whole(value: number | string, min: number, max: number): boolean {
    const text = String(value).trim();
    const n = Number(text);
    return text !== '' && Number.isInteger(n) && n >= min && n <= max;
  }

  $: minutesOk = whole(minutes, 1, caps.max_minutes);
  $: plansOk = whole(maxPlans, 1, caps.max_plans);
  $: linesOk = !caps.console_config || whole(maxLines, 0, caps.max_config_lines);
  $: canSubmit = understood && minutesOk && plansOk && linesOk && !busy;

  function submit() {
    if (!canSubmit) return;
    onConfirm({
      minutes: Number(minutes),
      max_plans: Number(maxPlans),
      ...(caps.console_config ? { max_config_lines: Number(maxLines) } : {})
    });
  }

  function focusables(): HTMLElement[] {
    return Array.from(
      dialogElement.querySelectorAll<HTMLElement>('button, input, select, textarea, [href], [tabindex]:not([tabindex="-1"])')
    ).filter((el) => !(el as HTMLButtonElement).disabled);
  }

  function keydown(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      onCancel();
      return;
    }
    if (event.key !== 'Tab') return;
    const items = focusables();
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    const active = document.activeElement;
    if (event.shiftKey && (active === first || !dialogElement.contains(active))) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && (active === last || !dialogElement.contains(active))) {
      event.preventDefault();
      first.focus();
    }
  }

  onMount(async () => {
    await tick();
    checkboxElement?.focus();
  });

  const inputClass =
    'mt-1 w-full rounded-md border bg-gray-950 px-2 py-1 text-xs text-gray-100 focus:border-blue-500 focus:outline-none';
</script>

<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<div
  class="fixed inset-0 z-50 flex items-end justify-center bg-black/60 sm:items-center"
  role="presentation"
  data-testid="autonomy-backdrop"
>
  <div
    bind:this={dialogElement}
    role="dialog"
    aria-modal="true"
    aria-labelledby="autonomy-dialog-title"
    aria-describedby="autonomy-dialog-body"
    tabindex="-1"
    on:keydown={keydown}
    class="max-h-full w-full overflow-y-auto rounded-t-lg border border-amber-500/50 bg-gray-900 p-4 text-xs text-gray-200 sm:max-w-md sm:rounded-lg"
    data-testid="autonomy-dialog"
  >
    <h2 id="autonomy-dialog-title" class="text-sm font-semibold text-gray-100">Turn on Autonomous mode</h2>
    <div id="autonomy-dialog-body" class="mt-2 space-y-2 leading-relaxed">
      <p class="break-all" data-testid="autonomy-dialog-lab">
        Lab: <span class="font-semibold text-gray-100">{labName || labPath}</span>
        <span class="block font-mono text-[11px] text-gray-300">{labPath}</span>
      </p>
      <p class="font-medium text-amber-200" data-testid="autonomy-dialog-applies">Changes are applied without asking.</p>
      <div data-testid="autonomy-dialog-asks">
        <p>Still asks you first:</p>
        <ul class="list-disc pl-4">
          <li>removing nodes</li>
          <li>wiping nodes</li>
          <li>connecting to an external network</li>
          <li>creating new labs</li>
          {#if !caps.console_config}<li>console configuration (console access for the assistant is off)</li>{/if}
        </ul>
      </div>
      {#if caps.console_config}
        <p data-testid="autonomy-dialog-console">
          Console configuration is typed without asking, within the maximum lines (a save counts as one). Before the first change to a
          node, its configuration is exported (secrets redacted, kept in server memory only, until at most an hour
          after the session ends) and copied to a checkpoint file on the device, which stays there. If that snapshot fails,
          the change waits for you. Each node can later be restored to its snapshot, with your confirmation.
        </p>
      {/if}
      <p data-testid="autonomy-dialog-provider">
        Device output the assistant reads is sent to the model provider.
      </p>
      <div class="grid grid-cols-1 gap-2 sm:grid-cols-3">
        <label class="block text-[11px] text-gray-300" for="autonomy-minutes">
          <span class="block">Duration</span>
          <span class="block whitespace-nowrap text-gray-400" data-testid="autonomy-minutes-limits">1–{caps.max_minutes} minutes</span>
          <input id="autonomy-minutes" type="number" min="1" max={caps.max_minutes} step="1" bind:value={minutes}
            aria-invalid={!minutesOk} class={`${inputClass} ${minutesOk ? 'border-gray-700' : 'border-red-500/60'}`} data-testid="autonomy-minutes" />
        </label>
        <label class="block text-[11px] text-gray-300" for="autonomy-plans">
          <span class="block">Maximum changes</span>
          <span class="block whitespace-nowrap text-gray-400" data-testid="autonomy-plans-limits">1–{caps.max_plans}</span>
          <input id="autonomy-plans" type="number" min="1" max={caps.max_plans} step="1" bind:value={maxPlans}
            aria-invalid={!plansOk} class={`${inputClass} ${plansOk ? 'border-gray-700' : 'border-red-500/60'}`} data-testid="autonomy-plans" />
        </label>
        {#if caps.console_config}
          <label class="block text-[11px] text-gray-300" for="autonomy-lines">
            <span class="block">Maximum lines</span>
            <span class="block whitespace-nowrap text-gray-400" data-testid="autonomy-lines-limits">0–{caps.max_config_lines}</span>
            <input id="autonomy-lines" type="number" min="0" max={caps.max_config_lines} step="1" bind:value={maxLines}
              aria-invalid={!linesOk} class={`${inputClass} ${linesOk ? 'border-gray-700' : 'border-red-500/60'}`} data-testid="autonomy-lines" />
          </label>
        {/if}
      </div>
      {#if !minutesOk || !plansOk || !linesOk}
        <p role="alert" class="text-[11px] text-red-300" data-testid="autonomy-caps-error">
          Use whole numbers within the limits set by your administrator.
        </p>
      {/if}
      <label class="flex items-start gap-2 text-gray-100">
        <input type="checkbox" bind:this={checkboxElement} bind:checked={understood} class="mt-0.5" data-testid="autonomy-understand" />
        <span>I understand</span>
      </label>
      {#if error}
        <p role="alert" class="break-words text-red-300" data-testid="autonomy-dialog-error">{error}</p>
      {/if}
    </div>
    <div class="mt-3 flex flex-wrap justify-end gap-2">
      <button type="button" class="rounded-md border border-gray-700 px-3 py-1.5 text-xs text-gray-300 hover:border-blue-500 hover:text-white focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
        on:click={onCancel} data-testid="autonomy-cancel">Cancel</button>
      <button type="button" disabled={!canSubmit} on:click={submit}
        class="rounded-md border border-amber-500/60 bg-amber-500/20 px-3 py-1.5 text-xs font-medium text-amber-100 hover:bg-amber-500/30 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400 disabled:cursor-not-allowed disabled:opacity-40"
        data-testid="autonomy-confirm">{busy ? 'Turning on…' : 'Turn on Autonomous mode'}</button>
    </div>
  </div>
</div>
