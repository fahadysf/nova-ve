<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  What Autonomous mode changed (#563): the plans with their outcomes, the
  topology changes with a hint for undoing each, the counts, and each node a
  console change was made on: its configuration snapshot, the diff to its
  latest export (both redacted), the checkpoint file left on the device, and
  a Restore button that asks the server for a restore plan. That plan is shown
  here as an approval card and runs only after its second confirmation.
  Everything comes from the server and is shown as text only.
-->
<script lang="ts">
  import AssistantApprovalCard from './AssistantApprovalCard.svelte';
  import {
    describeAutonomyReason,
    type AssistantAnyApplyResult,
    type AssistantConsoleRestorePlan,
    type AssistantReviewPlan,
    type AutonomySummary,
    type AutonomySummaryNode
  } from '$lib/services/labAssistant';

  export let summary: AutonomySummary | null = null;
  export let loading = false;
  export let error = '';
  export let onClose: () => void = () => {};
  /** Export the changed nodes again for fresh diffs. */
  export let onRefresh: () => void = () => {};
  export let refreshing = false;
  /** Ask for a restore plan of one node; the plan then appears in `restorePlans`. */
  export let onRestore: (nodeId: number) => void = () => {};
  /** The node a restore plan is being asked for, and why the last request failed. */
  export let restoring: number | null = null;
  export let restoreError = '';
  export let restorePlans: AssistantConsoleRestorePlan[] = [];
  export let applyingIds: Record<string, boolean> = {};
  export let notes: Record<string, { error: string; rechecked: boolean }> = {};
  export let onPlanUpdate: (plan: AssistantReviewPlan) => void = () => {};
  export let onPlanApplied: (result: AssistantAnyApplyResult) => void = () => {};
  export let onPlanNote: (planId: string, note: { error?: string; rechecked?: boolean }) => void = () => {};
  export let onApplyStart: (planId: string) => void = () => {};
  export let onApplyEnd: (planId: string) => void = () => {};

  // Which nodes show their diff: collapsed by default.
  let openDiffs: Record<number, boolean> = {};

  const SNAPSHOT_TEXT: Record<AutonomySummaryNode['snapshot'], string> = {
    taken: 'snapshot taken',
    none: 'no snapshot',
    failed: 'snapshot failed'
  };

  const DIFF_REASON_TEXT: Record<string, string> = {
    no_snapshot: 'No snapshot: this console profile cannot export.',
    node_not_running: 'The node is not running, so it could not be exported.',
    console_disabled: 'Console access is off for the assistant.',
    console_in_use: 'The console was in use.',
    run_in_progress: 'Another console run was in progress.',
    timeout: 'The export took too long.',
    node_changed: 'The node was replaced or removed.',
    lab_changed: 'The lab changed.'
  };

  const RESTORE_REASON_TEXT: Record<string, string> = {
    no_snapshot: 'Nothing to restore: there is no snapshot.',
    no_checkpoint: 'No checkpoint file on the device: it cannot be restored here.'
  };

  function diffNote(node: AutonomySummaryNode): string {
    if (node.snapshot === 'none') return 'No snapshot: this console profile cannot export.';
    if (node.snapshot === 'failed') return `No snapshot: it failed${node.reason ? ` (${node.reason.replace(/_/g, ' ')})` : ''}, so nothing was typed.`;
    if (node.diff.status === 'hidden') {
      return 'Hidden: a practice fault is active on this node. Reveal or restore it to see the changes.';
    }
    if (node.diff.status === 'not_refreshed') return 'Not compared yet: refresh the diffs.';
    const reason = node.diff.reason ?? '';
    return DIFF_REASON_TEXT[reason] ?? (reason ? `Not available: ${reason.replace(/_/g, ' ')}.` : 'Not available.');
  }

  function diffLines(unified: string): { text: string; kind: 'add' | 'remove' | 'hunk' | 'same' }[] {
    return unified.split('\n').filter((line) => line.length > 0).map((text) => ({
      text,
      kind: text.startsWith('@@') || text.startsWith('+++') || text.startsWith('---')
        ? 'hunk'
        : text.startsWith('+') ? 'add' : text.startsWith('-') ? 'remove' : 'same'
    }));
  }

  const LINE_CLASS = { add: 'text-emerald-300', remove: 'text-red-300', hunk: 'text-gray-500', same: 'text-gray-300' };

  function toggleDiff(nodeId: number) {
    openDiffs = { ...openDiffs, [nodeId]: !openDiffs[nodeId] };
  }

  function when(seconds: number | null): string {
    if (!seconds) return '';
    return new Date(seconds * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }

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

    <div class="mt-2 flex flex-wrap items-center justify-between gap-1">
      <h4 class="font-medium text-gray-100">Device configuration</h4>
      {#if summary.nodes.some((node) => node.snapshot === 'taken')}
        <button type="button" class="rounded-md border border-gray-700 px-2 py-0.5 text-[11px] text-gray-300 hover:border-blue-500 hover:text-white focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400 disabled:cursor-not-allowed disabled:opacity-40"
          disabled={refreshing} on:click={onRefresh} data-testid="autonomy-summary-refresh">
          {refreshing ? 'Refreshing…' : 'Refresh diffs'}
        </button>
      {/if}
    </div>
    {#if summary.nodes.length === 0}
      <p class="text-gray-400" data-testid="autonomy-summary-nodes-empty">No console configuration was changed.</p>
    {:else}
      <p class="text-[10px] text-gray-400" data-testid="autonomy-summary-secret-note">
        Diffs compare redacted text: a change to a password or key alone does not show.
      </p>
      <ul class="mt-0.5 space-y-1" data-testid="autonomy-summary-nodes">
        {#each summary.nodes as node (node.node_id)}
          <li class="min-w-0 rounded border border-gray-800 px-1.5 py-1" data-testid="autonomy-summary-node" data-node-id={node.node_id}>
            <div class="flex flex-wrap items-center gap-x-1.5 gap-y-0.5">
              <span class="break-words font-medium">{node.name}</span>
              <span class="rounded border border-gray-700 px-1 text-[10px] text-gray-300" data-testid="autonomy-node-snapshot">{SNAPSHOT_TEXT[node.snapshot] ?? node.snapshot}</span>
              {#if node.taken_at && node.snapshot === 'taken'}<span class="text-[10px] text-gray-400">at {when(node.taken_at)}</span>{/if}
              {#if node.saved_during_run}<span class="text-[10px] text-amber-200" data-testid="autonomy-node-saved">saved to the startup configuration</span>{/if}
            </div>
            {#if node.checkpoint_file}
              <p class="break-words text-[10px] text-gray-400" data-testid="autonomy-node-checkpoint">
                Checkpoint file on the device: <span class="font-mono [overflow-wrap:anywhere]">{node.checkpoint_file}</span>
              </p>
            {/if}
            {#if node.diff.status === 'ok'}
              <button type="button" class="mt-0.5 rounded-md border border-gray-700 px-1.5 py-0.5 text-[10px] text-gray-300 hover:border-blue-500 hover:text-white focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
                aria-expanded={!!openDiffs[node.node_id]} on:click={() => toggleDiff(node.node_id)} data-testid="autonomy-diff-toggle">
                {openDiffs[node.node_id] ? 'Hide' : 'Show'} changes (+{node.diff.added} −{node.diff.removed})
              </button>
              {#if node.diff.added === 0 && node.diff.removed === 0}
                <span class="ml-1 text-[10px] text-gray-400" data-testid="autonomy-diff-same">Same as the snapshot.</span>
              {/if}
              {#if openDiffs[node.node_id]}
                <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
                <div role="group" tabindex="0" aria-label={`Configuration changes on ${node.name}`}
                  class="mt-0.5 max-h-48 overflow-auto rounded border border-gray-800 bg-gray-950 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
                  data-testid="autonomy-diff"><pre class="w-max min-w-full p-1.5 font-mono text-[10px] leading-relaxed">{#each diffLines(node.diff.unified) as line, index (index)}<span class={`block ${LINE_CLASS[line.kind]}`} data-kind={line.kind}>{line.text}</span>{/each}</pre></div>
                {#if node.diff.truncated}
                  <p class="text-[10px] text-amber-200" data-testid="autonomy-diff-truncated">The diff is too long: only its start is shown.</p>
                {/if}
              {/if}
            {:else}
              <p class="break-words text-[10px] text-gray-400" data-testid="autonomy-diff-note">{diffNote(node)}</p>
            {/if}
            <div class="mt-0.5 flex flex-wrap items-center gap-1">
              {#if node.restore.available}
                <button type="button" class="rounded-md border border-red-500/60 bg-red-500/10 px-1.5 py-0.5 text-[10px] text-red-100 hover:bg-red-500/20 focus-visible:outline focus-visible:outline-1 focus-visible:outline-red-400 disabled:cursor-not-allowed disabled:opacity-40"
                  disabled={restoring !== null} on:click={() => onRestore(node.node_id)} data-testid="autonomy-restore">
                  {restoring === node.node_id ? 'Preparing…' : `Restore ${node.name}…`}
                </button>
              {:else if node.restore.reason && node.snapshot === 'taken'}
                <span class="text-[10px] text-gray-400" data-testid="autonomy-restore-unavailable">{RESTORE_REASON_TEXT[node.restore.reason] ?? node.restore.reason}</span>
              {/if}
            </div>
          </li>
        {/each}
      </ul>
      {#if restoreError}
        <p role="alert" class="mt-1 break-words text-red-300" data-testid="autonomy-restore-error">{restoreError}</p>
      {/if}
      {#each restorePlans as restorePlan (restorePlan.id)}
        <AssistantApprovalCard
          plan={restorePlan}
          inFlight={!!applyingIds[restorePlan.id]}
          onUpdate={onPlanUpdate}
          onApplied={onPlanApplied}
          {onApplyStart}
          {onApplyEnd}
          note={notes[restorePlan.id] ?? { error: '', rechecked: false }}
          onNote={onPlanNote}
        />
      {/each}
      <p class="mt-1 text-[10px] text-gray-400">
        Restoring replaces the running configuration only: nothing is saved, and lab changes (nodes, links, settings) are not reverted.
      </p>
    {/if}
  {/if}
</section>
