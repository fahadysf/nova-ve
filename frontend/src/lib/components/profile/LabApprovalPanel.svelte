<script lang="ts">
  import { onMount } from 'svelte';
  import { apiRequest } from '$lib/api';

  const operationInfo = {
    wipe: { path: 'wipe-approvals', title: 'Node wipe approvals', action: 'Wipe', button: 'Approve wipe' },
    console: {
      path: 'console-approvals', title: 'Console configuration approvals',
      action: 'Configuration change', button: 'Approve configuration'
    },
    delete: {
      path: 'delete-approvals', title: 'Lab deletion approvals',
      action: 'Lab deletion', button: 'Approve lab deletion'
    },
    startup: {
      path: 'startup-config-approvals', title: 'Startup configuration approvals',
      action: 'Startup configuration save', button: 'Approve startup configuration save'
    }
  };
  export let operation: keyof typeof operationInfo = 'wipe';

  interface Approval {
    id: string;
    state: string;
    credential_name: string;
    credential_id: string;
    lab: string;
    revision: number;
    effects: string[];
    nodes?: Array<{ node_id: number; name: string; observed: string }>;
    node?: { id: number; name: string };
    snippet?: { name: string };
    expires_at: string;
  }

  $: info = operationInfo[operation];
  $: path = '/labs/_/' + info.path;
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

<section aria-labelledby={operation + "-approvals-heading"} class="rounded-2xl border border-gray-800 bg-gray-900/95 p-5">
  <div class="flex items-start justify-between gap-3">
    <h2 id={operation + "-approvals-heading"} class="text-base font-medium text-gray-100">{info.title}</h2>
    <button type="button" class="rounded-md border border-gray-700 px-3 py-1 text-sm text-gray-200"
      on:click={refresh} disabled={loading || active !== null}>Refresh</button>
  </div>

  {#if error}
    <p class="mt-2 text-sm text-gray-200" role="alert">{error}</p>
  {:else if !loading && pending.length === 0}
    <p class="mt-2 text-sm text-gray-400">No pending requests.</p>
  {/if}
  {#if message}<p class="mt-2 text-sm text-gray-200" role="status">{message}</p>{/if}

  <ul class="mt-3 space-y-3">
    {#each pending as approval (approval.id)}
      <li class="rounded-xl border border-gray-700 p-4">
        <details>
          <summary class="cursor-pointer text-sm font-medium text-gray-100">
            {approval.lab}
            {#if approval.nodes}
              · {approval.nodes.length} {approval.nodes.length === 1 ? 'node' : 'nodes'}
            {:else if approval.node}
              · {approval.node.name} · node {approval.node.id}
            {/if}
          </summary>
          <dl class="mt-3 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm text-gray-300">
            <dt>Requested by</dt><dd>{approval.credential_name || approval.credential_id}</dd>
            <dt>Revision</dt><dd>{approval.revision}</dd>
            <dt>Expires</dt><dd>{new Date(approval.expires_at).toLocaleString()}</dd>
            {#if approval.snippet}
              <dt>Snippet</dt><dd>{approval.snippet.name}</dd>
            {/if}
          </dl>
          <ul class="mt-3 list-inside list-disc text-sm text-gray-200">
            {#each approval.nodes ?? [] as node (node.node_id)}
              <li>{node.name} · node {node.node_id} · {node.observed}</li>
            {/each}
          </ul>
          {#each approval.effects as effect}
            <p class="mt-2 whitespace-pre-wrap break-words text-sm text-gray-300">{effect}</p>
          {/each}
          <div class="mt-4 flex flex-wrap gap-2">
            <button type="button" class="rounded-md border border-gray-700 px-3 py-1.5 text-sm text-gray-200"
              on:click={() => decide(approval, false)} disabled={active !== null}>Deny request</button>
            <button type="button" class="rounded-md border border-red-400 px-3 py-1.5 text-sm text-gray-100"
              on:click={() => decide(approval, true)} disabled={active !== null}>{info.button}</button>
          </div>
        </details>
      </li>
    {/each}
  </ul>
</section>
