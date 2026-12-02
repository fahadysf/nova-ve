<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  The persistent Autonomous-mode banner (#563). While a grant is live it is
  sticky, amber and cannot be dismissed; Stop is always visible. The countdown
  runs from the server's `expires_in` at the moment the grant was last read,
  and at zero the parent reloads the grant instead of assuming its state.
  Once the grant ended it turns into a notice that links to the summary.
-->
<script lang="ts">
  import { onDestroy } from 'svelte';
  import { Zap } from 'lucide-svelte';
  import { describeAutonomyEnd, formatMmSs, type AutonomyGrant } from '$lib/services/labAssistant';

  /** The grant view, or null when it could not be found any more (server restart). */
  export let grant: AutonomyGrant | null = null;
  export let ended = false;
  export let stopping = false;
  export let summaryAvailable = true;
  /** The session is not this conversation's: where it is on ("lab x", "another conversation of lab x"). */
  export let elsewhere: string | null = null;
  export let onStop: () => void = () => {};
  export let onSummary: () => void = () => {};
  /** The local countdown reached zero: read the grant again. */
  export let onExpired: () => void = () => {};
  export let onDismissEnded: () => void = () => {};

  let now = Date.now();
  let syncedAt = Date.now();
  let syncedFor: AutonomyGrant | null = null;
  let firedFor: AutonomyGrant | null = null;

  $: if (grant !== syncedFor) {
    syncedFor = grant;
    syncedAt = Date.now();
    now = syncedAt;
  }
  $: left = grant && !ended ? Math.max(0, grant.expires_in - (now - syncedAt) / 1000) : 0;
  $: if (grant && !ended && left <= 0 && firedFor !== grant) {
    firedFor = grant;
    onExpired();
  }

  const timer = setInterval(() => (now = Date.now()), 1000);
  onDestroy(() => clearInterval(timer));

  const linkClass =
    'rounded-md border border-amber-500/60 px-2 py-0.5 text-[11px] text-amber-100 hover:bg-amber-500/20 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400';
</script>

{#if ended}
  <div
    role="status"
    aria-live="polite"
    class="sticky top-0 z-10 flex flex-wrap items-center justify-between gap-x-2 gap-y-1 border-b border-amber-500/40 bg-amber-500/10 px-3 py-1.5 text-[11px] text-amber-100"
    data-testid="autonomy-ended"
    data-state={grant?.state ?? 'lost'}
  >
    <span class="min-w-0 break-words">
      <span class="font-semibold">Autonomous mode ended.</span>
      <span data-testid="autonomy-ended-reason">{describeAutonomyEnd(grant)}</span>
    </span>
    <span class="flex shrink-0 gap-1.5">
      {#if summaryAvailable}
        <button type="button" class={linkClass} on:click={onSummary} data-testid="autonomy-summary-link">Changes so far</button>
      {/if}
      <button type="button" class={linkClass} on:click={onDismissEnded} data-testid="autonomy-ended-dismiss">Close</button>
    </span>
  </div>
{:else if grant}
  <div
    role="status"
    aria-live="polite"
    class="sticky top-0 z-10 flex flex-wrap items-center justify-between gap-x-2 gap-y-1 border-b border-amber-500/60 bg-amber-500/15 px-3 py-1.5 text-[11px] text-amber-100"
    data-testid="autonomy-banner"
  >
    <span class="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5">
      <Zap class="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      {#if elsewhere}
        <span class="font-semibold break-words" data-testid="autonomy-elsewhere">Autonomous mode is on in {elsewhere}</span>
      {:else}
        <span class="font-semibold">Autonomous: changes apply without asking</span>
      {/if}
      <span class="font-mono" data-testid="autonomy-countdown">{formatMmSs(left)}</span>
      <span data-testid="autonomy-budget">
        {grant.budgets.plans_applied}/{grant.budgets.max_plans} changes{#if grant.console_config}{' · '}{grant.budgets.lines_used}/{grant.budgets.max_config_lines} lines{/if}
      </span>
    </span>
    <span class="flex shrink-0 gap-1.5">
      <button type="button" class={linkClass} on:click={onSummary} data-testid="autonomy-summary-open">Changes so far</button>
      <button
        type="button"
        class="inline-flex min-h-8 items-center rounded-md border border-red-500/70 bg-red-500/20 px-4 py-1.5 text-xs font-medium text-red-100 hover:bg-red-500/30 disabled:opacity-50 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
        aria-label="Stop Autonomous mode"
        disabled={stopping}
        on:click={onStop}
        data-testid="autonomy-stop"
      >{stopping ? 'Stopping…' : 'Stop'}</button>
    </span>
  </div>
{/if}
