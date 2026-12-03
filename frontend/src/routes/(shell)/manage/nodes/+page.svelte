<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Node management (#263). Live cross-lab node inventory from
  /api/manage/nodes with usage from the runtime registry, filters
  (lab/template/state), aggregate header, and per-row stop action.
  #468: CPU/RAM render the backend's last-polled process sample, which
  the server refreshes on its own cadence; this page keeps its
  existing 5s re-fetch.
-->
<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { ExternalLink, ListVideo, RefreshCw, Square, SquareTerminal } from 'lucide-svelte';
  import RecordingsPanel from '$lib/components/canvas/RecordingsPanel.svelte';
  import SnippetRunsPanel from '$lib/components/canvas/SnippetRunsPanel.svelte';
  import PageHeader from '$lib/components/shell/PageHeader.svelte';
  import { ApiError, apiRequest } from '$lib/api';
  import {
    buildExternalConsoleUrl,
    externalConsoleStore,
    openExternalBrowserUrl,
    preopenExternalBrowserTab,
  } from '$lib/stores/externalConsole';
  import { toastStore } from '$lib/stores/toasts';
  import { formatDiskBytes } from '$lib/services/formatBytes';
  import { clusterEnabledStore, hostNameFor, hostNamesStore, primeHostNames } from '$lib/services/cluster';

  interface ManagedNode {
    lab_path: string;
    lab_name: string;
    node_id: number;
    name: string;
    type: string;
    template: string;
    image: string;
    status: number;
    state: 'running' | 'stopped';
    /** #436 — host the controller placed the node on; absent on local nodes. */
    assigned_host_id?: string | null;
    /** #436 F13 — controller-resolved display name of the assigned host. */
    assigned_host_name?: string | null;
    /** #436 — controller-owned observed state (`unknown`, `reserved`, …). */
    runtime_state?: string | null;
    console: string;
    url: string | null;
    cpu_allocated: number | null;
    ram_allocated_mb: number | null;
    cpu_usage: number;
    ram_usage: number;
    disk_usage: number;
  }

  let nodes: ManagedNode[] = [];
  let totals: { nodes: number; running: number; cpu_allocated: number; ram_allocated_mb: number } | null = null;
  let loading = false;
  let stateFilter: 'running' | 'stopped' | 'all' = 'running';
  let labFilter = '';
  let templateFilter = '';
  let typeFilter = '';
  // #436 — host column filter, applied client-side to the host label.
  let hostFilter = '';
  let stopTarget: ManagedNode | null = null;
  let recordingsTarget: ManagedNode | null = null;
  // #429: the node whose snippet run history is open (node-scoped list).
  let snippetsTarget: ManagedNode | null = null;
  let busyNode: string | null = null;
  let autoRefresh: ReturnType<typeof setInterval> | undefined;

  const REFRESH_MS = 5000;
  const TYPE_OPTIONS = ['qemu', 'docker', 'iol', 'dynamips'];

  const typeChip: Record<string, string> = {
    qemu: 'border-sky-500/40 text-sky-300',
    docker: 'border-blue-500/40 text-blue-300',
    iol: 'border-violet-500/40 text-violet-300',
    dynamips: 'border-amber-500/40 text-amber-300'
  };

  async function refresh() {
    loading = true;
    try {
      const params = new URLSearchParams();
      params.set('state', stateFilter);
      if (labFilter.trim()) params.set('lab', labFilter.trim());
      if (templateFilter.trim()) params.set('template', templateFilter.trim());
      if (typeFilter) params.set('node_type', typeFilter);
      const data = await apiRequest<{ nodes: ManagedNode[]; totals: { nodes: number; running: number; cpu_allocated: number; ram_allocated_mb: number } }>(
        `/manage/nodes?${params.toString()}`
      );
      nodes = data.data.nodes;
      totals = data.data.totals;
    } finally {
      loading = false;
    }
  }

  function ramGb(mb: number | null): string {
    if (mb === null || mb === undefined) return '\u2014';
    return `${(mb / 1024).toFixed(1)} GB`;
  }

  function fmtCpu(value: number): string {
    return `${Number(value ?? 0).toFixed(0)}%`;
  }

  /**
   * #436 F13 — host label for the column: the controller-resolved name
   * wins, then the live host-name map (a re-prime re-renders it), then the
   * raw id.
   */
  function hostLabel(node: ManagedNode, names: ReadonlyMap<string, string>): string {
    if (!node.assigned_host_id) return '\u2014';
    return node.assigned_host_name?.trim()
      || names.get(node.assigned_host_id)
      || (hostNameFor(node.assigned_host_id) ?? node.assigned_host_id);
  }

  // #436 — live host display names (F13: re-primes re-render).
  $: hostNames = $hostNamesStore;
  // Host column and filter exist only once a second host is enrolled; on a
  // single host they would be an empty column and a filter with no effect.
  $: showHosts = $clusterEnabledStore === true;

  // #436 — the host filter matches the displayed label (name or raw id), so
  // it stays consistent with what the operator sees in the column.
  $: visibleNodes = showHosts && hostFilter.trim()
    ? nodes.filter((node) => {
        const needle = hostFilter.trim().toLowerCase();
        return hostLabel(node, hostNames).toLowerCase().includes(needle)
          || (node.assigned_host_id ?? '').toLowerCase().includes(needle);
      })
    : nodes;

  function isWebConsole(node: ManagedNode): boolean {
    const proto = String(node.console ?? '').trim().toLowerCase();
    return proto === 'http' || proto === 'https';
  }

  function encodeLabPath(labPath: string): string {
    return labPath
      .replace(/^\/+/, '')
      .split('/')
      .map((segment) => encodeURIComponent(segment))
      .join('/');
  }

  async function openWebConsole(node: ManagedNode) {
    const pendingTab = preopenExternalBrowserTab();
    if (!pendingTab) {
      toastStore.push('Pop-up blocked. Allow pop-ups for this site to open web consoles.', 'error');
      return;
    }
    const query = $externalConsoleStore === 'off' ? '?prefer_request_host=true' : '';
    const path = `/api/labs/${encodeLabPath(node.lab_path)}/nodes/${node.node_id}/external-console${query}`;
    try {
      const response = await apiRequest<{ scheme: string; host: string; port: number }>(path, {
        suppressToast: true,
      });
      openExternalBrowserUrl(buildExternalConsoleUrl(response.data), pendingTab);
    } catch (error) {
      if (!pendingTab.closed) {
        pendingTab.close();
      }
      const reason = error instanceof ApiError ? error.message : 'External console is unavailable.';
      toastStore.push(reason, 'error');
    }
  }

  async function stopNode() {
    const node = stopTarget;
    stopTarget = null;
    if (!node) return;
    busyNode = `${node.lab_path}:${node.node_id}`;
    try {
      await apiRequest(
        `/labs${node.lab_path}/nodes/${node.node_id}/stop`,
        { method: 'GET', body: null }
      );
      toastStore.push(`Node ${node.name} stopped.`, 'success');
      await refresh();
    } catch {
      /* toasted */
    } finally {
      busyNode = null;
    }
  }

  onMount(() => {
    void refresh();
    autoRefresh = setInterval(() => void refresh(), REFRESH_MS);
    // #436 — best-effort host-name prime; results flow through the store.
    void primeHostNames();
  });

  onDestroy(() => {
    if (autoRefresh) clearInterval(autoRefresh);
  });
</script>

<div class="p-6">
  <div class="space-y-6">
    <PageHeader issue={263}>
      <span slot="kicker" class="text-[10px] uppercase tracking-[0.05em] text-gray-500">
        Management
      </span>
      <span slot="title">Running Nodes</span>
      <span slot="actions">
        <button
          class="inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
          on:click={() => void refresh()}
          data-testid="nodes-refresh"
        >
          <RefreshCw class="h-3 w-3" />
          Refresh
        </button>
      </span>
    </PageHeader>

    <section class="grid grid-cols-2 gap-4 lg:grid-cols-4" data-testid="nodes-kpis">
      <div class="rounded-xl border border-gray-800 bg-gray-900/95 px-4 py-3">
        <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Nodes listed</div>
        <div class="mt-1 text-xl font-semibold text-gray-100">{totals ? totals.nodes : '\u2014'}</div>
      </div>
      <div class="rounded-xl border border-gray-800 bg-gray-900/95 px-4 py-3">
        <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Running</div>
        <div class="mt-1 text-xl font-semibold text-gray-100">{totals ? totals.running : '\u2014'}</div>
      </div>
      <div class="rounded-xl border border-gray-800 bg-gray-900/95 px-4 py-3">
        <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">vCPU allocated</div>
        <div class="mt-1 text-xl font-semibold text-gray-100">{totals ? totals.cpu_allocated : '\u2014'}</div>
      </div>
      <div class="rounded-xl border border-gray-800 bg-gray-900/95 px-4 py-3">
        <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">RAM allocated</div>
        <div class="mt-1 text-xl font-semibold text-gray-100">{totals ? ramGb(totals.ram_allocated_mb) : '\u2014'}</div>
      </div>
    </section>

    <div class="flex flex-wrap items-center gap-2">
      <select
        class="rounded-lg border border-gray-700 bg-gray-950 px-2 py-1.5 text-[12px] text-gray-300 focus:border-blue-500 focus:outline-none"
        bind:value={stateFilter}
        on:change={() => void refresh()}
        data-testid="nodes-state-filter"
        aria-label="Filter by node state"
      >
        <option value="running">Running</option>
        <option value="stopped">Stopped</option>
        <option value="all">All states</option>
      </select>
      <input
        class="w-44 rounded-lg border border-gray-700 bg-gray-950 px-3 py-1.5 text-[12px] text-gray-200 placeholder-gray-600 focus:border-blue-500 focus:outline-none"
        placeholder="Filter by lab…"
        bind:value={labFilter}
        on:change={() => void refresh()}
        data-testid="nodes-lab-filter"
      />
      <input
        class="w-44 rounded-lg border border-gray-700 bg-gray-950 px-3 py-1.5 text-[12px] text-gray-200 placeholder-gray-600 focus:border-blue-500 focus:outline-none"
        placeholder="Filter by template…"
        bind:value={templateFilter}
        on:change={() => void refresh()}
        data-testid="nodes-template-filter"
      />
      <select
        class="rounded-lg border border-gray-700 bg-gray-950 px-2 py-1.5 text-[12px] text-gray-300 focus:border-blue-500 focus:outline-none"
        bind:value={typeFilter}
        on:change={() => void refresh()}
        data-testid="nodes-type-filter"
      >
        <option value="">All types</option>
        {#each TYPE_OPTIONS as option (option)}
          <option value={option}>{option}</option>
        {/each}
      </select>
      {#if showHosts}
        <input
          class="w-44 rounded-lg border border-gray-700 bg-gray-950 px-3 py-1.5 text-[12px] text-gray-200 placeholder-gray-600 focus:border-blue-500 focus:outline-none"
          placeholder="Filter by host…"
          bind:value={hostFilter}
          aria-label="Filter by host"
          title="Filters the Host column locally (name or host id)"
          data-testid="nodes-host-filter"
        />
      {/if}
    </div>

    {#if loading && !nodes.length}
      <div class="rounded-2xl border border-gray-800 bg-gray-900/95 px-5 py-10 text-center text-sm text-gray-500">
        Loading nodes…
      </div>
    {:else}
      <section class="overflow-x-auto rounded-2xl border border-gray-800 bg-gray-900/95" data-testid="nodes-table">
        {#if showHosts && hostFilter.trim()}
          <p class="border-b border-gray-800 px-5 py-2 text-[11px] text-gray-500" data-testid="nodes-host-filter-note">
            Showing {visibleNodes.length} of {nodes.length} listed nodes — the host filter applies locally.
          </p>
        {/if}
        <table class="w-full text-left text-sm">
          <thead>
            <tr class="border-b border-gray-800 text-[10px] uppercase tracking-[0.05em] text-gray-500">
              <th class="px-5 py-2.5">Node</th>
              <th class="px-3 py-2.5">Lab</th>
              <th class="px-3 py-2.5">Type</th>
              <th class="px-3 py-2.5">State</th>
              {#if showHosts}<th class="px-3 py-2.5">Host</th>{/if}
              <th class="px-3 py-2.5">CPU</th>
              <th class="px-3 py-2.5">RAM</th>
              <th class="px-3 py-2.5">Disk</th>
              <th class="px-5 py-2.5 text-right">Actions</th>
            </tr>
          </thead>
          <tbody>
            {#each visibleNodes as node (`${node.lab_path}:${node.node_id}`)}
              <tr class="border-b border-gray-800/60 last:border-0 hover:bg-gray-800/40" data-testid={`node-row-${node.name}`}>
                <td class="px-5 py-3">
                  <div class="font-medium text-gray-100">{node.name}</div>
                  <div class="font-mono text-[10px] text-gray-500">{node.template || node.type}{node.image ? ` · ${node.image}` : ''}</div>
                </td>
                <td class="px-3 py-3 text-[12px] text-gray-400" title={node.lab_path}>{node.lab_name}</td>
                <td class="px-3 py-3">
                  <span class={`rounded-full border px-1.5 py-px text-[9px] uppercase tracking-[0.05em] ${typeChip[node.type] || 'border-gray-600 text-gray-400'}`}>{node.type}</span>
                </td>
                <td class="px-3 py-3">
                  <span class="inline-flex items-center gap-1.5 text-[12px]">
                    <span class={`h-1.5 w-1.5 rounded-full ${node.state === 'running' ? 'bg-emerald-400' : 'bg-gray-600'}`}></span>
                    <span class={node.state === 'running' ? 'text-gray-300' : 'text-gray-500'}>{node.state}</span>
                  </span>
                  {#if node.runtime_state && node.runtime_state !== node.state}
                    <span
                      class="ml-1 rounded-full border border-amber-500/40 px-1.5 py-px text-[9px] uppercase tracking-[0.05em] text-amber-300"
                      title={`Controller reports runtime state ${node.runtime_state}`}
                      data-testid={`node-runtime-state-${node.name}`}
                    >{node.runtime_state}</span>
                  {/if}
                </td>
                {#if showHosts}
                  <td class="px-3 py-3 text-[12px] text-gray-300" title={node.assigned_host_id ?? undefined} data-testid={`node-host-${node.name}`}>
                    {hostLabel(node, hostNames)}
                  </td>
                {/if}
                <td class="px-3 py-3 text-[12px] text-gray-300" title="Last-polled CPU usage (sampled server-side every few seconds)">{fmtCpu(node.cpu_usage)}</td>
                <td class="px-3 py-3 text-[12px] text-gray-300">
                  {#if node.state === 'running' && node.ram_usage}
                    <!-- #468 — measured RSS of the node process; allocated stays visible as the baseline. -->
                    <div title="Last-polled memory usage (RSS) of the node process">{ramGb(node.ram_usage / 1024 ** 2)}</div>
                    <div class="text-[10px] text-gray-500">{ramGb(node.ram_allocated_mb)} alloc.</div>
                  {:else}
                    {ramGb(node.ram_allocated_mb)}
                  {/if}
                </td>
                <td class="px-3 py-3 text-[12px] text-gray-300">
                  {node.disk_usage ? formatDiskBytes(node.disk_usage) : '\u2014'}
                </td>
                <td class="px-5 py-3 text-right">
                  <span class="inline-flex justify-end gap-1.5">
                    {#if node.url}
                      <a
                        href={node.url}
                        target="_blank"
                        rel="noreferrer"
                        class="rounded-md border border-gray-700 px-2.5 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
                        title="Open console"
                      >
                        <ExternalLink class="mr-1 inline h-3 w-3" />
                        Console
                      </a>
                    {:else if node.state === 'running' && isWebConsole(node)}
                      <button
                        type="button"
                        class="rounded-md border border-gray-700 px-2.5 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
                        aria-label={`Open console for ${node.name}`}
                        title="Open console"
                        on:click={() => void openWebConsole(node)}
                      >
                        <ExternalLink class="mr-1 inline h-3 w-3" aria-hidden="true" />
                        Console
                      </button>
                    {/if}
                    <button
                      type="button"
                      class="whitespace-nowrap rounded-md border border-gray-700 px-2.5 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
                      aria-label={`Recordings for ${node.name}`}
                      on:click={() => (recordingsTarget = node)}
                    >
                      <ListVideo class="mr-1 inline h-3 w-3" aria-hidden="true" />
                      Recordings
                    </button>
                    <button
                      type="button"
                      class="whitespace-nowrap rounded-md border border-gray-700 px-2.5 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
                      aria-label={`Snippet runs for ${node.name}`}
                      title="Snippet runs for this node"
                      on:click={() => (snippetsTarget = node)}
                      data-testid={`node-snippets-${node.name}`}
                    >
                      <SquareTerminal class="mr-1 inline h-3 w-3" aria-hidden="true" />
                      Snippet runs
                    </button>
                    {#if node.state === 'running'}
                      <button
                        class="rounded-md border border-red-500/40 px-2.5 py-1.5 text-[10px] uppercase tracking-[0.05em] text-red-200 transition hover:bg-red-500/10 disabled:opacity-40"
                        disabled={busyNode !== null}
                        on:click={() => (stopTarget = node)}
                        data-testid={`node-stop-${node.name}`}
                      >
                        <Square class="mr-1 inline h-3 w-3" />
                        Stop
                      </button>
                    {/if}
                  </span>
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </section>
    {/if}
  </div>
</div>

{#if recordingsTarget}
  <RecordingsPanel
    labId={recordingsTarget.lab_path}
    labName={recordingsTarget.lab_name}
    nodeId={recordingsTarget.node_id}
    nodeName={recordingsTarget.name}
    onClose={() => (recordingsTarget = null)}
  />
{/if}

{#if snippetsTarget}
  <SnippetRunsPanel
    labId={snippetsTarget.lab_path}
    labName={snippetsTarget.lab_name}
    nodeId={snippetsTarget.node_id}
    nodeName={snippetsTarget.name}
    onClose={() => (snippetsTarget = null)}
  />
{/if}

{#if stopTarget}
  <div class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4" role="presentation" data-testid="node-stop-confirm">
    <div class="w-full max-w-sm rounded-2xl border border-gray-800 bg-gray-900 p-5 shadow-2xl">
      <h2 class="text-sm font-semibold text-gray-100">Stop {stopTarget.name}?</h2>
      <p class="mt-2 text-[12px] text-gray-400">
        Stops this node in {stopTarget.lab_name}. Topology and disk overlays are kept.
      </p>
      <div class="mt-4 flex justify-end gap-2">
        <button
          class="rounded-lg border border-gray-700 px-4 py-2 text-[12px] text-gray-300 transition hover:bg-gray-800"
          on:click={() => (stopTarget = null)}
          data-testid="node-stop-cancel"
        >Cancel</button>
        <button
          class="rounded-lg bg-red-600 px-4 py-2 text-[12px] font-medium text-white transition hover:bg-red-500"
          on:click={stopNode}
          data-testid="node-stop-confirm-button"
        >Stop node</button>
      </div>
    </div>
  </div>
{/if}
