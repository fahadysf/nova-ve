<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  What Autonomous mode changed (#563, first release): the plans with their
  outcomes, the topology changes with a hint for undoing each, and the counts.
  Everything comes from the server and is shown as text only.
-->
<script lang="ts">
  import { describeAutonomyReason, type AutonomySummary } from '$lib/services/labAssistant';

  export let summary: AutonomySummary | null = null;
  export let loading = false;
  export let error = '';
  export let onClose: () => void = () => {};

  const OUTCOME_TEXT: Record<string, string> = {
    applied: 'Applied',
    applying: 'Being applied',
    failed: 'Failed',
    stale: 'Stale',
    awaiting_approval: 'Awaiting your approval',
    discarded: 'Discarded',
    expired: 'Expired',
    unknown: 'Outcome unknown'
  };

  function show(value: unknown): string {
    if (value === null || value === undefined) return '–';
    return typeof value === 'string' ? value : JSON.stringify(value);
  }
</script>

<section
  aria-labelledby="autonomy-summary-heading"
  class="max-h-[60%] shrink-0 overflow-y-auto border-t border-gray-800 bg-gray-950/60 px-3 py-2 text-[11px] text-gray-200"
  data-testid="autonomy-summary"
>
  <div class="flex items-start justify-between gap-2">
    <h3 id="autonomy-summary-heading" class="text-xs font-semibold text-gray-100">Changes so far</h3>
    <button type="button" class="rounded-md border border-gray-700 px-2 py-0.5 text-[11px] text-gray-300 hover:border-blue-500 hover:text-white focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
      on:click={onClose} data-testid="autonomy-summary-close">Close</button>
  </div>
  {#if loading}
    <p role="status" class="mt-1 text-gray-400">Loading the summary…</p>
  {:else if error}
    <p role="alert" class="mt-1 text-red-300" data-testid="autonomy-summary-error">{error}</p>
  {:else if summary}
    <p class="mt-1 text-gray-300" data-testid="autonomy-summary-counts">
      {summary.counts.plans_applied} applied · {summary.counts.lines_used} console lines · {summary.counts.fallbacks} asked for your confirmation
    </p>

    <h4 class="mt-2 font-medium text-gray-100">Plans</h4>
    {#if summary.plans.length}
      <ul class="mt-0.5 space-y-1" data-testid="autonomy-summary-plans">
        {#each summary.plans as entry (entry.plan_id)}
          <li class="rounded border border-gray-800 px-1.5 py-1" data-outcome={entry.outcome}>
            <span class="break-words">{entry.summary}</span>
            <span class="ml-1 rounded border border-gray-700 px-1 text-[10px] text-gray-300">{OUTCOME_TEXT[entry.outcome] ?? entry.outcome}</span>
            {#if entry.applied_by === 'autonomy' && (entry.outcome === 'applied' || entry.outcome === 'applying')}
              <span class="ml-1 text-[10px] text-amber-200">applied automatically</span>
            {/if}
            {#if entry.reason}
              <span class="block break-words text-[10px] text-gray-400" data-testid="autonomy-summary-reason">
                {entry.outcome === 'failed' ? `Failed: ${entry.reason.replace(/_/g, ' ')}` : describeAutonomyReason(entry.reason)}
              </span>
            {/if}
          </li>
        {/each}
      </ul>
    {:else}
      <p class="text-gray-400">No plans yet.</p>
    {/if}

    <h4 class="mt-2 font-medium text-gray-100">Topology changes</h4>
    {#if summary.topology.length}
      <ul class="mt-0.5 space-y-1" data-testid="autonomy-summary-topology">
        {#each summary.topology as change, index (index)}
          <li class="rounded border border-gray-800 px-1.5 py-1">
            <span class="font-medium">{change.change.replace(/_/g, ' ')}:</span>
            <span class="break-words">{change.subject}</span>
            {#if change.before !== null && change.before !== undefined || change.after !== null && change.after !== undefined}
              <span class="block break-words font-mono text-[10px] text-gray-300">{show(change.before)} → {show(change.after)}</span>
            {/if}
            {#if change.revert_hint}
              <span class="block break-words text-[10px] text-gray-400" data-testid="autonomy-revert-hint">To undo: {change.revert_hint}</span>
            {/if}
          </li>
        {/each}
      </ul>
    {:else}
      <p class="text-gray-400">No topology changes.</p>
    {/if}

    {#if summary.nodes.length === 0}
      <p class="mt-2 text-gray-400" data-testid="autonomy-summary-nodes-empty">
        No device configuration changes are tracked in this release.
      </p>
    {:else}
      <h4 class="mt-2 font-medium text-gray-100">Nodes</h4>
      <ul class="mt-0.5 space-y-1" data-testid="autonomy-summary-nodes">
        {#each summary.nodes as node (node.node_id)}
          <li class="break-words rounded border border-gray-800 px-1.5 py-1">{node.name} · snapshot {node.snapshot}</li>
        {/each}
      </ul>
    {/if}
  {/if}
</section>
