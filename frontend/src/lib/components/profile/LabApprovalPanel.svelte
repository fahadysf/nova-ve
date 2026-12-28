<script lang="ts">
  import { onMount } from 'svelte';
  import { ChevronRight } from 'lucide-svelte';
  import { apiRequest } from '$lib/api';

  const operationInfo = {
    wipe: { path: '/labs/_/wipe-approvals', title: 'Node wipe approvals', action: 'Wipe', button: 'Approve wipe' },
    console: {
      path: '/labs/_/console-approvals', title: 'Console configuration approvals',
      action: 'Configuration change', button: 'Approve configuration'
    },
    delete: {
      path: '/labs/_/delete-approvals', title: 'Lab deletion approvals',
      action: 'Lab deletion', button: 'Approve lab deletion'
    },
    folder: {
      path: '/folders/_/delete-approvals', title: 'Folder deletion approvals',
      action: 'Folder deletion', button: 'Approve folder deletion'
    },
    startup: {
      path: '/labs/_/startup-config-approvals', title: 'Startup configuration approvals',
      action: 'Startup configuration save', button: 'Approve startup configuration save'
    },
    restore: {
      path: '/labs/_/config-restore-approvals', title: 'Configuration restore approvals',
      action: 'Configuration restore', button: 'Approve restore'
    }
  };
  export let operation: keyof typeof operationInfo = 'wipe';

  const actionButton =
    'inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-[var(--border-default)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--fg-2)] transition-colors hover:border-[var(--border-focus)] hover:text-[var(--fg-1)] disabled:opacity-40';
  const dangerButton =
    'inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-red-500/50 px-2.5 py-1.5 text-[11px] font-medium text-red-400 transition-colors hover:bg-red-500/10 hover:text-red-300 disabled:opacity-40';
  const badgeClass = 'rounded-full border px-2 py-0.5 text-[10px] font-medium uppercase tracking-[0.05em]';

  interface Approval {
    id: string;
    state: string;
    credential_name: string;
    credential_id: string;
    /** A lab operation names its lab; a folder deletion names the folder and lists its labs. */
    lab?: string;
    folder?: string;
    labs?: Array<{
      path: string;
      name: string;
      owner: string | null;
      nodes: Array<{ node_id: number; name: string; observed: string }>;
    }>;
    revision?: number;
    effects?: string[] | { requires_stopped?: boolean; downtime?: string; summary?: string };
    purge?: boolean;
    nodes?: Array<{ node_id: number; name: string; observed: string }>;
    node?: { id: number; name: string };
    snippet?: { name: string };
    // #767 — config-restore requests: identities, counts and effects only,
    // never configuration payload.
    // #796 task 12/16 — the same queue decides versioned NVRAM recovery
    // restore requests (operation `nvram_restore`); labels, counts and the
    // next-Saved instruction branch on it, the rendering stays generic.
    operation?: 'config_restore' | 'nvram_restore';
    node_id?: number | null;
    node_name?: string;
    stopped?: boolean;
    archive?: {
      name: string;
      manifest_sha256: string;
      template?: string | null;
      image?: string | null;
      consistency?: string | null;
    };
    review_digest?: string;
    counts?: Record<string, number>;
    acknowledged?: boolean;
    files?: Array<{ path: string; action: string; deletes?: boolean }>;
    apply?: {
      status: number;
      outcome: string;
      reason?: string | null;
      counts?: Record<string, number> | null;
    };
    stale_reason?: string | null;
    decision?: { approve: boolean; by: string; at: string; note?: string } | null;
    expires_at: string;
  }

  /** The shared config-restore queue decides QEMU archives and NVRAM points. */
  function isNvramApproval(approval: Approval): boolean {
    return approval.operation === 'nvram_restore';
  }

  function approvalAction(approval: Approval): string {
    return isNvramApproval(approval) ? 'NVRAM restore' : info.action;
  }

  function approvalButton(approval: Approval): string {
    return isNvramApproval(approval) ? 'Approve NVRAM restore' : info.button;
  }

  $: info = operationInfo[operation];
  $: path = info.path;
  let approvals: Approval[] = [];
  let loading = false;
  let active: string | null = null;
  let error = '';
  let message = '';

  async function refresh() {
    if (loading) return;
    loading = true;
    error = '';
    try {
      const response = await apiRequest<{ approvals: Approval[] }>(path, { suppressToast: true });
      approvals = response.data.approvals ?? [];
    } catch {
      error = 'Could not load approvals.';
    } finally {
      loading = false;
    }
  }

  async function decide(approval: Approval, approve: boolean) {
    if (active || (approve && Date.parse(approval.expires_at) <= Date.now())) return;
    active = approval.id;
    error = '';
    message = '';
    try {
      await apiRequest(path + '/' + encodeURIComponent(approval.id) + '/decision', {
        method: 'POST', body: { approve }, suppressToast: true
      });
      message = approve
        ? `${approvalAction(approval)} approved. The requesting token can now apply it.`
        : `${approvalAction(approval)} denied.`;
    } catch {
      message = 'The request could not be decided. Check its latest status.';
    } finally {
      active = null;
      await refresh();
    }
  }

  $: pending = approvals.filter((approval) => approval.state === 'pending');

  onMount(() => {
    void refresh();
  });
</script>

<!-- One compact row inside the approvals group (LabApprovals): the operation,
     how many requests wait, and the requests themselves under the row. -->
<section aria-labelledby={operation + "-approvals-heading"} class="py-2.5" data-testid="lab-approvals-{operation}">
  <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
    <h3 id={operation + "-approvals-heading"} class="text-[13px] font-medium text-gray-100">{info.title}</h3>
    {#if pending.length > 0}
      <span class="{badgeClass} border-amber-500/40 bg-amber-500/10 text-amber-300" data-testid="lab-approvals-{operation}-pending">
        {pending.length} {pending.length === 1 ? 'request' : 'requests'}
      </span>
    {/if}
    <span class="min-w-0 flex-1 text-[12px] text-gray-500">
      {#if error}
        <span role="alert" class="text-red-300">{error}</span>
      {:else if !loading && pending.length === 0}
        No pending requests.
      {/if}
    </span>
  </div>
  {#if message}<p role="status" class="mt-1 text-[12px] text-gray-200">{message}</p>{/if}

  {#if pending.length > 0}
    <ul class="mt-2 space-y-2">
      {#each pending as approval (approval.id)}
        <li class="rounded-lg border border-gray-800 bg-gray-950 px-3 py-2">
          <details class="group">
            <summary class="flex cursor-pointer list-none items-center gap-2 text-[12px] font-medium text-gray-100">
              <ChevronRight class="h-3.5 w-3.5 shrink-0 text-gray-500 transition-transform group-open:rotate-90" aria-hidden="true" />
              <span class="min-w-0 flex-1 truncate">
                {approval.lab ?? approval.folder}
                {#if approval.labs}
                  · {approval.labs.length} {approval.labs.length === 1 ? 'lab' : 'labs'}
                {:else if approval.nodes}
                  · {approval.nodes.length} {approval.nodes.length === 1 ? 'node' : 'nodes'}
                {:else if approval.node}
                  · {approval.node.name} · node {approval.node.id}
                {:else if approval.node_id != null}
                  · {approval.node_name} · node {approval.node_id}
                  {#if approval.stopped != null}· {approval.stopped ? 'stopped' : 'running'}{/if}
                {/if}
              </span>
            </summary>
            <dl class="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-[12px] text-gray-300">
              <dt>Requested by</dt><dd>{approval.credential_name || approval.credential_id}</dd>
              {#if isNvramApproval(approval)}
                <dt>Operation</dt><dd>NVRAM restore</dd>
              {/if}
              {#if approval.revision !== undefined}
                <dt>Revision</dt><dd>{approval.revision}</dd>
              {/if}
              <dt>Expires</dt><dd>{new Date(approval.expires_at).toLocaleString()}</dd>
              {#if approval.snippet}
                <dt>Snippet</dt><dd>{approval.snippet.name}</dd>
              {/if}
              {#if approval.archive}
                <dt>Archive</dt><dd class="break-all">{approval.archive.name}</dd>
                <dt>Archive sha256</dt><dd class="break-all">{approval.archive.manifest_sha256}</dd>
                {#if approval.archive.consistency}
                  <dt>Consistency</dt><dd>{approval.archive.consistency}</dd>
                {/if}
              {/if}
              {#if approval.review_digest}
                <dt>Review digest</dt><dd class="break-all">{approval.review_digest}</dd>
              {/if}
              {#if approval.counts}
                <dt>Actions</dt>
                <dd>
                  create {approval.counts.create ?? 0} · replace {approval.counts.replace ?? 0} ·
                  unchanged {approval.counts.unchanged ?? 0}
                  {#if isNvramApproval(approval)}
                    · delete {approval.counts.delete ?? 0}
                  {:else}
                    · disk only {approval.counts.disk_only ?? 0}
                  {/if}
                </dd>
              {/if}
              {#if approval.acknowledged}
                <dt>Identity mismatch</dt><dd>Acknowledged</dd>
              {/if}
            </dl>
            {#if approval.files}
              <ul class="mt-2 list-inside list-disc text-[12px] text-gray-200" data-testid="lab-approvals-{operation}-files">
                {#each approval.files as file (file.path)}
                  <li data-testid="lab-approvals-{operation}-file-{file.path}">
                    {file.path} · {file.action}{#if file.action === 'disk_only'}{' '}(left untouched){:else if file.deletes}{' '}(deleted — exists only on the node now){/if}
                  </li>
                {/each}
              </ul>
            {/if}
            {#if approval.apply}
              <p class="mt-2 text-[12px] text-gray-300" data-testid="lab-approvals-{operation}-apply">
                Apply outcome: {approval.apply.outcome} (HTTP {approval.apply.status})
                {#if approval.apply.reason} — {approval.apply.reason}{/if}
                {#if approval.apply.counts}
                  · replaced {approval.apply.counts.replace ?? 0} · created {approval.apply.counts.create ?? 0}
                {/if}
              </p>
            {/if}
            <ul class="mt-2 list-inside list-disc text-[12px] text-gray-200">
              {#each approval.nodes ?? [] as node (node.node_id)}
                <li>{node.name} · node {node.node_id} · {node.observed}</li>
              {/each}
            </ul>
            {#each approval.labs ?? [] as lab (lab.path)}
              <div class="mt-2 break-words text-[12px] text-gray-200">
                <p class="font-medium">{lab.name} · {lab.path}{lab.owner ? ` · owner ${lab.owner}` : ''}</p>
                <ul class="list-inside list-disc">
                  {#each lab.nodes as node (lab.path + ':' + node.node_id)}
                    <li>{node.name} · node {node.node_id} · {node.observed}</li>
                  {/each}
                </ul>
              </div>
            {/each}
            {#if Array.isArray(approval.effects)}
              {#each approval.effects as effect}
                <p class="mt-2 whitespace-pre-wrap break-words text-[12px] text-gray-300">{effect}</p>
              {/each}
            {:else if approval.effects}
              <p class="mt-2 whitespace-pre-wrap break-words text-[12px] text-gray-300">
                {approval.effects.downtime}
              </p>
              <p class="mt-1 whitespace-pre-wrap break-words text-[12px] text-gray-300">
                {approval.effects.summary}
              </p>
            {/if}
            {#if isNvramApproval(approval)}
              <p class="mt-1 whitespace-pre-wrap break-words text-[12px] text-gray-300">
                The selection applies on the node's next Saved boot; until then the running
                state is untouched.
              </p>
            {/if}
            <div class="mt-3 flex flex-wrap gap-2">
              <button type="button" class={actionButton}
                on:click={() => decide(approval, false)} disabled={active !== null}>Deny request</button>
              <button type="button" class={dangerButton}
                on:click={() => decide(approval, true)} disabled={active !== null}>{operation === 'wipe' && approval.purge ? 'Approve purge' : approvalButton(approval)}</button>
            </div>
          </details>
        </li>
      {/each}
    </ul>
  {/if}
</section>
