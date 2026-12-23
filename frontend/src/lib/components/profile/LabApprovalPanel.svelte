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
    effects: string[];
    purge?: boolean;
    nodes?: Array<{ node_id: number; name: string; observed: string }>;
    node?: { id: number; name: string };
    snippet?: { name: string };
    expires_at: string;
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
        ? `${info.action} approved. The requesting token can now apply it.`
        : `${info.action} denied.`;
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
                {/if}
              </span>
            </summary>
            <dl class="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-[12px] text-gray-300">
              <dt>Requested by</dt><dd>{approval.credential_name || approval.credential_id}</dd>
              {#if approval.revision !== undefined}
                <dt>Revision</dt><dd>{approval.revision}</dd>
              {/if}
              <dt>Expires</dt><dd>{new Date(approval.expires_at).toLocaleString()}</dd>
              {#if approval.snippet}
                <dt>Snippet</dt><dd>{approval.snippet.name}</dd>
              {/if}
            </dl>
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
            {#each approval.effects as effect}
              <p class="mt-2 whitespace-pre-wrap break-words text-[12px] text-gray-300">{effect}</p>
            {/each}
            <div class="mt-3 flex flex-wrap gap-2">
              <button type="button" class={actionButton}
                on:click={() => decide(approval, false)} disabled={active !== null}>Deny request</button>
              <button type="button" class={dangerButton}
                on:click={() => decide(approval, true)} disabled={active !== null}>{operation === 'wipe' && approval.purge ? 'Approve purge' : info.button}</button>
            </div>
          </details>
        </li>
      {/each}
    </ul>
  {/if}
</section>
