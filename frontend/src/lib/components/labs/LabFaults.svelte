<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Practice faults of the open lab (#564), under its tasks.

  A fault is a change the assistant typed on a node for a troubleshooting
  exercise, after the server saved the node's configuration to a checkpoint
  file. The server keeps a record of it, so this list works after the
  conversation is gone. It never shows what a fault changed until the user
  asks: "Reveal" asks first, because it gives the exercise away. "Restore"
  asks the server for a restore plan, which is then approved on its own card
  like any other change (with a second confirmation).

  Each state is shown in words with an icon, never colour alone.
-->
<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { CircleCheck, CircleMinus, Eye, LoaderCircle, RotateCcw, TriangleAlert, Wrench } from 'lucide-svelte';
  import AssistantApprovalCard from './AssistantApprovalCard.svelte';
  import {
    FAULT_STATE_TEXT,
    describeFaultError,
    loadFaults,
    restoreFault,
    revealFault,
    type Fault,
    type FaultState
  } from '$lib/services/labTasks';
  import type { AssistantConsoleRestorePlan, AssistantReviewPlan } from '$lib/services/labAssistant';

  /** Lab the faults belong to. */
  export let labId: string;
  /** Changes when the lab's revision changes: the list is read again. */
  export let labRevision: number | null = null;
  /** Changes when a practice fault was just typed: the list is read again. */
  export let reloadKey = 0;
  /** Tells the parent how many faults are listed, so the Tasks tab shows while there are any. */
  export let onCount: (count: number) => void = () => {};
  /** A fault was restored: the parent reads its tasks again (the fault's task leaves them). */
  export let onChanged: () => void = () => {};

  const buttonClass =
    'inline-flex items-center gap-1 rounded-md border border-gray-700 px-2 py-1 text-[11px] text-gray-300 hover:border-blue-500 hover:text-white focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400 disabled:cursor-not-allowed disabled:opacity-40';

  let faults: Fault[] = [];
  let loaded = false;
  let loadError = '';
  let destroyed = false;
  let loadedRevision: number | null | undefined;
  // Per fault: asking to reveal, the revealed lines, a request running, its error, and its restore plan.
  let confirming: Record<string, boolean> = {};
  let revealed: Record<string, string[]> = {};
  // A partial fault: which lines reached the device (null: unknown).
  let sentLines: Record<string, number[] | null> = {};
  let working: Record<string, boolean> = {};
  let errors: Record<string, string> = {};
  let plans: Record<string, AssistantConsoleRestorePlan> = {};
  let applying: Record<string, boolean> = {};
  let notes: Record<string, { error: string; rechecked: boolean }> = {};

  $: onCount(faults.length);
  let loadedKey = reloadKey;
  $: if (loaded && (labRevision !== loadedRevision || reloadKey !== loadedKey)) {
    loadedKey = reloadKey;
    void load();
  }

  async function load() {
    loadedRevision = labRevision;
    try {
      const listed = await loadFaults(labId);
      if (destroyed) return;
      faults = listed;
      loadError = '';
    } catch (failure) {
      if (!destroyed) loadError = describeFaultError(failure, 'Could not load the practice faults.');
    } finally {
      if (!destroyed) loaded = true;
    }
  }

  function stateIcon(state: FaultState) {
    return state === 'restored' ? CircleCheck : state === 'gone' ? CircleMinus : state === 'revealed' ? Eye : Wrench;
  }

  function stateClass(state: FaultState): string {
    const tone = {
      active: 'border-amber-500/50 text-amber-200',
      revealed: 'border-blue-500/50 text-blue-200',
      restored: 'border-emerald-500/50 text-emerald-200',
      gone: 'border-gray-700 text-gray-300'
    }[state];
    return `inline-flex shrink-0 items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-medium ${tone}`;
  }

  async function reveal(fault: Fault) {
    const id = fault.fault_id;
    confirming = { ...confirming, [id]: false };
    working = { ...working, [id]: true };
    errors = { ...errors, [id]: '' };
    try {
      const shown = await revealFault(labId, id);
      if (destroyed) return;
      revealed = { ...revealed, [id]: shown.lines };
      if (fault.partial) sentLines = { ...sentLines, [id]: shown.sent_lines ?? null };
      faults = faults.map((entry) => (entry.fault_id === id ? { ...entry, state: shown.state, revealed_at: shown.revealed_at } : entry));
    } catch (failure) {
      if (!destroyed) errors = { ...errors, [id]: describeFaultError(failure, 'Could not reveal the fault.') };
    } finally {
      if (!destroyed) working = { ...working, [id]: false };
    }
  }

  async function restore(fault: Fault) {
    const id = fault.fault_id;
    working = { ...working, [id]: true };
    errors = { ...errors, [id]: '' };
    try {
      const plan = await restoreFault(labId, id);
      if (destroyed) return;
      plans = { ...plans, [id]: plan };
    } catch (failure) {
      if (!destroyed) {
        errors = { ...errors, [id]: describeFaultError(failure, 'Could not prepare the restore.') };
        // A fault found gone is marked so by the server: show it.
        if ((failure as { reason?: string }).reason === 'fault_gone') void load();
      }
    } finally {
      if (!destroyed) working = { ...working, [id]: false };
    }
  }

  function faultOf(planId: string): string | null {
    return Object.entries(plans).find(([, plan]) => plan.id === planId)?.[0] ?? null;
  }

  const ENDED_TEXT: Record<string, string> = {
    failed: 'The restore failed',
    expired: 'The restore request expired',
    discarded: 'The restore request was discarded',
    superseded: 'The restore request was replaced',
    stale: 'The node changed since the restore was prepared'
  };

  function planUpdated(plan: AssistantReviewPlan) {
    const id = faultOf(plan.id);
    if (!id || plan.kind !== 'console_restore') return;
    const ended = plan.status === 'proposed' && plan.stale ? 'stale' : plan.status;
    if (ENDED_TEXT[ended]) {
      // Ended without restoring: the card goes, so Restore can be asked for again; why it ended stays.
      const message = plan.status === 'failed' && typeof plan.result?.message === 'string' ? `: ${plan.result.message}` : '';
      endedText[plan.id] = `${ENDED_TEXT[ended]}${message}. You can ask for the restore again.`;
      // A card still finishing its own approval is removed once that ends.
      if (!applying[plan.id]) dropPlan(plan.id);
      return;
    }
    plans = { ...plans, [id]: plan };
  }

  const endedText: Record<string, string> = {};

  function dropPlan(planId: string) {
    const id = faultOf(planId);
    const text = endedText[planId];
    if (!id || !text) return;
    delete endedText[planId];
    const { [id]: _ended, ...rest } = plans;
    plans = rest;
    errors = { ...errors, [id]: text };
  }

  function applyEnded(planId: string) {
    applying = { ...applying, [planId]: false };
    dropPlan(planId);
  }

  async function planApplied() {
    await load();
    onChanged();
  }

  onMount(() => {
    void load();
  });

  onDestroy(() => {
    destroyed = true;
  });
</script>

{#if loadError}
  <p role="alert" class="text-red-300" data-testid="faults-error">{loadError}</p>
{:else if faults.length}
  <section aria-labelledby="lab-faults-heading" class="space-y-2" data-testid="lab-faults">
    <h3 id="lab-faults-heading" class="text-xs font-semibold text-gray-100">Practice faults</h3>
    <p class="text-[10px] text-gray-400">
      Changes the assistant put on a node for you to find and fix. Revealing one shows the answer; restoring one puts the
      node back to how it was right before the fault.
    </p>
    <ul class="space-y-2">
      {#each faults as fault (fault.fault_id)}
        {@const id = fault.fault_id}
        {@const open = fault.state === 'active' || fault.state === 'revealed'}
        <li class="space-y-1.5 rounded-md border border-gray-800 bg-gray-950/50 px-2.5 py-2" data-testid="fault" data-state={fault.state}>
          <div class="flex items-start justify-between gap-2">
            <div class="min-w-0">
              <p class="break-words font-semibold text-gray-100" data-testid="fault-title">{fault.title}</p>
              <p class="text-[10px] text-gray-400">On {fault.node_name} · by {fault.created_by}</p>
              {#if fault.partial}
                <p class="text-[10px] text-amber-200" data-testid="fault-partial">Only partly typed: the run stopped with an error.</p>
              {/if}
            </div>
            <span class={stateClass(fault.state)} data-testid="fault-state">
              <svelte:component this={stateIcon(fault.state)} class="h-3 w-3" aria-hidden="true" />{FAULT_STATE_TEXT[fault.state]}
            </span>
          </div>
          <div class="flex flex-wrap gap-1.5">
            {#if !revealed[id]}
              <button
                type="button"
                class={buttonClass}
                disabled={working[id]}
                aria-expanded={!!confirming[id]}
                on:click={() => (confirming = { ...confirming, [id]: true })}
                data-testid="fault-reveal"
              ><Eye class="h-3 w-3" aria-hidden="true" />Reveal…</button>
            {/if}
            {#if open}
              <button
                type="button"
                class={buttonClass}
                disabled={working[id] || !!plans[id]}
                on:click={() => restore(fault)}
                data-testid="fault-restore"
              >
                {#if working[id]}<LoaderCircle class="h-3 w-3 animate-spin" aria-hidden="true" />Preparing…{:else}<RotateCcw class="h-3 w-3" aria-hidden="true" />Restore…{/if}
              </button>
            {/if}
          </div>
          {#if confirming[id]}
            <div role="group" aria-label="Confirm revealing the fault" class="rounded-md border border-amber-500/40 bg-amber-500/10 p-2" data-testid="fault-reveal-confirm">
              <p class="text-amber-100">Show what this fault changed? It gives the exercise away.</p>
              <div class="mt-1.5 flex gap-2">
                <button type="button" class={buttonClass} on:click={() => (confirming = { ...confirming, [id]: false })}>No</button>
                <button type="button" class={buttonClass} on:click={() => reveal(fault)} data-testid="fault-reveal-yes">Show the change</button>
              </div>
            </div>
          {/if}
          {#if revealed[id]}
            <div class="space-y-1" data-testid="fault-revealed">
              <p class="text-[10px] text-gray-400">What the fault typed on {fault.node_name}, in configuration mode:</p>
              {#if fault.partial && sentLines[id]}
                {@const sent = sentLines[id] ?? []}
                <ol class="space-y-0.5 rounded border border-gray-800 bg-gray-950 p-1.5" aria-label="Lines the fault typed, and whether each reached the device" data-testid="fault-sent">
                  {#each revealed[id] as line, index (index)}
                    <li class="flex min-w-0 items-start gap-1.5 font-mono text-[10px] leading-relaxed text-gray-100" data-testid="fault-sent-line" data-sent={sent.includes(index)}>
                      <span class="w-[2ch] shrink-0 text-right tabular-nums text-gray-400">{index + 1}</span>
                      <span class="min-w-0 flex-1 whitespace-pre-wrap [overflow-wrap:anywhere]">{line}</span>
                      <span class="shrink-0 whitespace-nowrap rounded border border-gray-700 px-1 font-sans text-gray-300">{sent.includes(index) ? 'Sent' : 'Not sent'}</span>
                    </li>
                  {/each}
                </ol>
              {:else}
                <!-- A scrollable region must be focusable so keyboard users can scroll it. -->
                <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
                <pre tabindex="0" class="max-h-40 overflow-auto whitespace-pre-wrap break-words rounded border border-gray-800 bg-gray-950 p-1.5 font-mono text-[10px] leading-relaxed text-gray-100 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400" data-testid="fault-lines">{revealed[id].join('\n')}</pre>
                {#if fault.partial}
                  <p class="text-[10px] text-gray-400" data-testid="fault-sent-unknown">Which of these lines reached the device is not known.</p>
                {/if}
              {/if}
            </div>
          {/if}
          {#if errors[id]}
            <p role="alert" class="flex items-start gap-1.5 text-red-300" data-testid="fault-error">
              <TriangleAlert class="mt-0.5 h-3 w-3 shrink-0" aria-hidden="true" /><span class="min-w-0 break-words">{errors[id]}</span>
            </p>
          {/if}
          {#if plans[id]}
            <AssistantApprovalCard
              plan={plans[id]}
              inFlight={!!applying[plans[id].id]}
              onUpdate={planUpdated}
              onApplied={planApplied}
              onApplyStart={(planId) => (applying = { ...applying, [planId]: true })}
              onApplyEnd={applyEnded}
              note={notes[plans[id].id] ?? { error: '', rechecked: false }}
              onNote={(planId, note) => (notes = { ...notes, [planId]: { ...(notes[planId] ?? { error: '', rechecked: false }), ...note } })}
            />
          {/if}
        </li>
      {/each}
    </ul>
  </section>
{/if}
