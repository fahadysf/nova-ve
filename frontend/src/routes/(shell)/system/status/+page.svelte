<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  System status (#265). Live host telemetry from /api/status: resource
  gauges, node counters by runtime type, and host facts. Per-lab rows
  come from /api/manage/labs totals.
-->
<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import PageHeader from '$lib/components/shell/PageHeader.svelte';
  import { apiRequest } from '$lib/api';
  import {
    describeAge,
    hostDisplayName,
    hostHealth,
    isClusterUnavailable,
    loadClusterSummary,
    sampleStaleness,
  } from '$lib/services/cluster';
  import type { ClusterStatusSummary } from '$lib/types';

  interface StatusData {
    cpu: string;
    vCPU: string;
    cpu_percent: number;
    mem: string;
    swap: string;
    mem_used_gb: number;
    mem_total_gb: number;
    disk_used_gb: number;
    disk_total_gb: number;
    kernel: string;
    hostname: string;
    uptime_seconds: number;
    version: string;
    qemu: number;
    docker: number;
    iol: number;
    dynamips: number;
    vpcs: number;
    labs_dir: string;
    images_dir: string;
  }

  let status: StatusData | null = null;
  let labTotals: { running: number; labs: number; cpu_allocated: number; ram_allocated_mb: number } | null = null;
  // #436 — per-host cluster view; null while single-host or unavailable.
  let clusterSummary: ClusterStatusSummary | null = null;
  let autoRefresh: ReturnType<typeof setInterval> | undefined;

  function pct(part: number, total: number): number {
    if (!total) return 0;
    return Math.min(100, Math.round((part / total) * 100));
  }

  function gaugeColor(p: number): string {
    return p > 70 ? 'bg-red-400' : p > 45 ? 'bg-amber-400' : 'bg-emerald-400';
  }

  function fmtUptime(seconds: number): string {
    const days = Math.floor(seconds / 86400);
    const hours = Math.floor((seconds % 86400) / 3600);
    const mins = Math.floor((seconds % 3600) / 60);
    return `${days}d ${hours}h ${mins}m`;
  }

  async function refresh() {
    const [statusData, labData] = await Promise.all([
      apiRequest<StatusData>('/status'),
      apiRequest<{ totals: { running: number; labs: number; cpu_allocated: number; ram_allocated_mb: number } }>('/manage/labs')
    ]);
    status = statusData.data;
    labTotals = labData.data.totals;
    await refreshCluster();
  }

  /**
   * #436 — best-effort cluster view from the authenticated
   * `GET /api/cluster/status` summary. Fails silently (no toast, no
   * section) when the backend has no cluster controller or the deployment
   * is single-host; the local gauges above stay the primary view.
   */
  async function refreshCluster() {
    try {
      const summary = await loadClusterSummary({ suppressToast: true });
      clusterSummary = (summary.hosts_total ?? summary.hosts?.length ?? 0) > 1 ? summary : null;
    } catch (error) {
      if (!isClusterUnavailable(error)) {
        // Transient failures keep the last good view rather than flashing.
        return;
      }
      clusterSummary = null;
    }
  }

  function clusterGbFromMb(value: number | null | undefined): string {
    return value == null ? '—' : `${(value / 1024).toFixed(1)} GB`;
  }

  function clusterDiskUsedMb(host: { resources?: { disk_total_mb?: number | null; disk_free_mb?: number | null } | null }): number | null {
    const resources = host.resources;
    if (!resources || resources.disk_total_mb == null || resources.disk_free_mb == null) return null;
    return Math.max(0, resources.disk_total_mb - resources.disk_free_mb);
  }

  onMount(() => {
    void refresh();
    autoRefresh = setInterval(() => void refresh().catch(() => {}), 5000);
  });

  onDestroy(() => {
    if (autoRefresh) clearInterval(autoRefresh);
  });

  $: gauges = status
    ? [
        { label: 'CPU', pct: Math.round(status.cpu_percent), detail: `${status.vCPU} logical cores` },
        {
          label: 'Memory',
          pct: Math.round(Number(status.mem)),
          detail: `${status.mem_used_gb} / ${status.mem_total_gb} GB`
        },
        { label: 'Swap', pct: Math.round(Number(status.swap)), detail: 'host swap' },
        {
          label: 'Disk',
          pct: pct(status.disk_used_gb, status.disk_total_gb),
          detail: `${status.disk_used_gb} / ${status.disk_total_gb} GB`
        }
      ]
    : [];
</script>

<div class="p-6">
  <div class="space-y-6">
    <PageHeader issue={265}>
      <span slot="kicker" class="text-[10px] uppercase tracking-[0.05em] text-gray-500">
        System
      </span>
      <span slot="title">Status</span>
    </PageHeader>

    {#if status}
      <section class="grid grid-cols-2 gap-4 lg:grid-cols-4" data-testid="status-gauges">
        {#each gauges as gauge (gauge.label)}
          <div class="rounded-xl border border-gray-800 bg-gray-900/95 px-4 py-4">
            <div class="flex items-baseline justify-between">
              <span class="text-[10px] uppercase tracking-[0.05em] text-gray-500">{gauge.label}</span>
              <span class="text-lg font-semibold text-gray-100">{gauge.pct}%</span>
            </div>
            <div class="mt-2 h-1.5 overflow-hidden rounded-full bg-gray-800">
              <div class={`h-full rounded-full ${gaugeColor(gauge.pct)}`} style={`width: ${gauge.pct}%`}></div>
            </div>
            <div class="mt-2 text-[11px] text-gray-500">{gauge.detail}</div>
          </div>
        {/each}
      </section>

      <section class="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <div class="rounded-2xl border border-gray-800 bg-gray-900/95 p-5" data-testid="status-node-counts">
          <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Nodes by type</div>
          <dl class="mt-3 space-y-2">
            {#each [['qemu', status.qemu], ['docker', status.docker], ['iol', status.iol], ['dynamips', status.dynamips]] as [type, count] (type)}
              <div class="flex items-center justify-between text-sm">
                <dt class="font-mono text-gray-300">{type}</dt>
                <dd class="text-gray-400">
                  <span class="text-emerald-300">{count}</span> running
                </dd>
              </div>
            {/each}
          </dl>
          {#if labTotals}
            <div class="mt-4 border-t border-gray-800/70 pt-3 text-[12px] text-gray-500">
              {labTotals.running} / {labTotals.labs} labs running · {labTotals.cpu_allocated} vCPU ·
              {(labTotals.ram_allocated_mb / 1024).toFixed(1)} GB allocated
            </div>
          {/if}
        </div>
        <div class="rounded-2xl border border-gray-800 bg-gray-900/95 p-5" data-testid="status-host">
          <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Host</div>
          <dl class="mt-3 space-y-2">
            {#each [['Version', status.version], ['Hostname', status.hostname], ['Kernel', status.kernel], ['Uptime', fmtUptime(status.uptime_seconds)], ['Labs dir', status.labs_dir], ['Images dir', status.images_dir]] as [key, value] (key)}
              <div class="flex items-center justify-between gap-4 text-sm">
                <dt class="shrink-0 text-gray-500">{key}</dt>
                <dd class="truncate font-mono text-[12px] text-gray-300" title={value}>{value}</dd>
              </div>
            {/each}
          </dl>
        </div>
      </section>

      {#if clusterSummary}
        {@const summaryHosts = clusterSummary.hosts ?? []}
        {@const totals = clusterSummary.totals}
        <section class="rounded-2xl border border-gray-800 bg-gray-900/95 p-5" data-testid="status-cluster">
          <div class="flex flex-wrap items-baseline justify-between gap-2">
            <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Cluster</div>
            <div class="text-[11px] text-gray-500" data-testid="status-cluster-samples">
              Samples from {clusterSummary.hosts_reporting} of {clusterSummary.hosts_total} hosts
              — totals count fresh samples only
            </div>
          </div>
          <div class="mt-3 flex flex-wrap gap-x-6 gap-y-1 text-[12px] text-gray-400" data-testid="status-cluster-totals">
            <span><span class="text-emerald-300">{totals?.running_nodes ?? '—'}</span> running devices</span>
            <span><span class="text-emerald-300">{totals?.cpu_reserved ?? '—'}</span> vCPU reserved</span>
            <span><span class="text-emerald-300">{totals?.ram_reserved_mb != null ? `${(totals.ram_reserved_mb / 1024).toFixed(1)} GB` : '—'}</span> RAM reserved</span>
          </div>
          <div class="mt-4 overflow-x-auto">
            <table class="w-full min-w-[40rem] text-left text-sm">
              <thead>
                <tr class="border-b border-gray-800 text-[10px] uppercase tracking-[0.05em] text-gray-500">
                  <th scope="col" class="py-2 pr-4">Host</th>
                  <th scope="col" class="px-3 py-2">Health</th>
                  <th scope="col" class="px-3 py-2">Last contact</th>
                  <th scope="col" class="px-3 py-2">Devices</th>
                  <th scope="col" class="px-3 py-2">CPU</th>
                  <th scope="col" class="px-3 py-2">Memory</th>
                  <th scope="col" class="px-3 py-2">Storage</th>
                </tr>
              </thead>
              <tbody>
                {#each summaryHosts as host (host.id)}
                  {@const health = hostHealth(host)}
                  {@const resources = host.resources}
                  {@const staleness = sampleStaleness(host)}
                  <tr class="border-b border-gray-800/60 last:border-0" data-testid={`status-cluster-host-${host.id}`}>
                    <td class="py-2.5 pr-4">
                      <div class="flex items-center gap-1.5 font-medium text-gray-200">
                        {hostDisplayName(host)}
                        {#if host.is_local === true}
                          <span class="rounded-full border border-gray-600 px-1.5 py-px text-[9px] uppercase tracking-[0.05em] text-gray-400">local</span>
                        {/if}
                      </div>
                    </td>
                    <td class="px-3 py-2.5">
                      <span class="inline-flex items-center gap-1.5 text-[12px]" title={health.detail}>
                        <span class={`h-1.5 w-1.5 rounded-full ${health.dot}`} aria-hidden="true"></span>
                        <span class={health.text}>{health.label}</span>
                      </span>
                    </td>
                    <td class="px-3 py-2.5 text-[12px] text-gray-400">{describeAge(host.last_seen)}</td>
                    <td class="px-3 py-2.5 text-[12px] text-gray-300">
                      <!-- F9 — a stale/missing sample is unknown, never a real
                           zero (unreachable hosts have their inventory cleared). -->
                      {#if staleness === 'fresh'}
                        {resources?.running_nodes ?? '—'}
                      {:else}
                        <span class="text-[10px] text-amber-300" title="Sample missing or stale — not counted in totals">unknown ({staleness})</span>
                      {/if}
                    </td>
                    <td class="px-3 py-2.5 text-[12px] text-gray-300">
                      {resources?.cpu_percent != null ? `${Math.round(resources.cpu_percent)}%` : '—'}
                      <span class="text-[10px] text-gray-500">{resources?.cpu_reserved != null ? `${resources.cpu_reserved} rsv` : ''}</span>
                    </td>
                    <td class="px-3 py-2.5 text-[12px] text-gray-300">
                      {resources ? `${clusterGbFromMb(resources.ram_used_mb)} / ${clusterGbFromMb(resources.ram_total_mb)}` : '—'}
                      <span class="text-[10px] text-gray-500">{resources?.ram_reserved_mb != null ? `${clusterGbFromMb(resources.ram_reserved_mb)} rsv` : ''}</span>
                    </td>
                    <td class="px-3 py-2.5 text-[12px] text-gray-300">
                      {resources ? `${clusterGbFromMb(clusterDiskUsedMb(host))} / ${clusterGbFromMb(resources.disk_total_mb)}` : '—'}
                    </td>
                  </tr>
                {/each}
              </tbody>
            </table>
          </div>
        </section>
      {/if}
    {:else}
      <div class="rounded-2xl border border-gray-800 bg-gray-900/95 px-5 py-10 text-center text-sm text-gray-500">
        Loading telemetry…
      </div>
    {/if}
  </div>
</div>
