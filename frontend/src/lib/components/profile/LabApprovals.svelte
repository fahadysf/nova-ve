<script lang="ts">
  import { RefreshCw } from 'lucide-svelte';
  import LabApprovalPanel from './LabApprovalPanel.svelte';

  const actionButton =
    'inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-[var(--border-default)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--fg-2)] transition-colors hover:border-[var(--border-focus)] hover:text-[var(--fg-1)] disabled:opacity-40';

  /** Bumped by Refresh; the rows below are keyed on it and load again when it changes. */
  let round = 0;
</script>

<!-- #438: the requests a personal access token is waiting on, one row per
     operation. Each row loads and decides on its own. -->
<section
  class="rounded-2xl border border-gray-800 bg-gray-900/95 p-5"
  aria-labelledby="lab-approvals-heading"
  data-testid="lab-approvals"
>
  <div class="flex flex-wrap items-start justify-between gap-3">
    <div class="min-w-0">
      <h2 id="lab-approvals-heading" class="text-lg font-semibold tracking-tight text-gray-100">Approvals</h2>
      <p class="mt-1 text-[12px] text-gray-500">
        Requests made with one of your tokens. Nothing applies until you approve it here.
      </p>
    </div>
    <button type="button" class={actionButton} on:click={() => (round += 1)} data-testid="lab-approvals-refresh">
      <RefreshCw class="h-3 w-3" aria-hidden="true" />
      Refresh
    </button>
  </div>

  {#key round}
    <div class="mt-2 divide-y divide-gray-800">
      <LabApprovalPanel />
      <LabApprovalPanel operation="console" />
      <LabApprovalPanel operation="delete" />
      <LabApprovalPanel operation="folder" />
      <LabApprovalPanel operation="startup" />
      <LabApprovalPanel operation="restore" />
    </div>
  {/key}
</section>
