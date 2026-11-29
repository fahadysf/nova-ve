<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  System → Cluster (#436). Admin view of the multi-host cluster:
  host inventory with health, telemetry and capacity, single-use host
  enrollment with live progress checks, and host maintenance
  (drain / resume / removal with dependency resolution). Degrades to an
  explanatory state when the backend has no cluster controller yet.
  API contract: controller-contract.md (/api/cluster/hosts, /enrollment,
  /hosts/{id}/check, /drain, /resume, DELETE /hosts/{id}).
-->
<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { Copy, Check, Plus, RefreshCw } from 'lucide-svelte';
  import PageHeader from '$lib/components/shell/PageHeader.svelte';
  import { ApiError } from '$lib/api';
  import { toastStore } from '$lib/stores/toasts';
  import {
    checkHost,
    clusterTotals,
    createEnrollment,
    describeAge,
    drainHost,
    enrollmentChecklist,
    formatExpiry,
    hasFailedCheck,
    hostDisplayName,
    hostHealth,
    hostRoleLabel,
    isClusterUnavailable,
    loadCluster,
    loadClusterHost,
    removeHost,
    resumeHost,
    runtimesLabel,
    sampleStaleness,
    type HostCheckStep,
  } from '$lib/services/cluster';
  import type { ClusterEnrollment, ClusterHost, ClusterHostDetail } from '$lib/types';

  const REFRESH_MS = 5000;

  let hosts: ClusterHost[] = [];
  let limit = 0;
  let clusterEnabled = false;
  let loading = false;
  let unavailable = false;
  let loadError = '';
  let autoRefresh: ReturnType<typeof setInterval> | undefined;

  // Enrollment flow state (#436): optional host name, command shown to the
  // operator, the host id it is attributed to once the agent checks in, and
  // the copy affordance.
  let enrollmentName = '';
  let enrollment: ClusterEnrollment | null = null;
  let enrollmentHostId: string | null = null;
  let enrolling = false;
  let enrollmentError = '';
  let knownHostIds = new Set<string>();
  let copied = false;
  let copyFailed = false;
  let checking = false;

  // Host maintenance state.
  let busyHostId: string | null = null;
  let drainTarget: ClusterHost | null = null;
  let drainDetail: ClusterHostDetail | null = null;
  let drainDetailLoading = false;
  let drainError = '';
  let removeTarget: ClusterHost | null = null;
  let removeDetail: ClusterHostDetail | null = null;
  let removeDetailLoading = false;
  let removeError = '';
  let removeReason = '';
  let removeDependencies: ClusterHostDetail['dependencies'] = null;

  $: readyCount = hosts.filter((host) => host.status?.toLowerCase() === 'ready').length;
  $: totals = clusterTotals(hosts);
  $: limitReached = limit > 0 && hosts.length >= limit;
  $: enrollmentHost = enrollmentHostId ? hosts.find((host) => host.id === enrollmentHostId) ?? null : null;
  $: enrollmentSteps = enrollmentHost
    ? enrollmentChecklist(enrollmentHost)
    : [];
  $: enrollmentFailed = (enrollmentHost != null && hasFailedCheck(enrollmentHost))
    || enrollmentSteps.some((step) => step.state === 'failed');
  $: enrollmentComplete = enrollmentHost?.status?.toLowerCase() === 'ready';

  async function refresh() {
    loading = true;
    try {
      const data = await loadCluster();
      hosts = data.hosts ?? [];
      limit = data.limit ?? 0;
      clusterEnabled = data.cluster_enabled !== false;
      unavailable = false;
      loadError = '';
      trackEnrollmentHost();
    } catch (error) {
      if (isClusterUnavailable(error)) {
        unavailable = true;
        loadError = '';
        hosts = [];
      } else {
        loadError = error instanceof Error ? error.message : 'Unable to load the cluster inventory.';
      }
    } finally {
      loading = false;
    }
  }

  /**
   * Attribute the enrollment progress panel to the host the command
   * belongs to: prefer a host that appeared after the command was
   * generated; fall back to any host still mid-enrollment (covers a page
   * reload while an enrollment is in flight).
   */
  function trackEnrollmentHost() {
    if (!enrollment || enrollmentHostId) return;
    const pending = ['pending', 'degraded'];
    const candidate = hosts.find((host) => !knownHostIds.has(host.id)
        && pending.includes(host.status?.toLowerCase() ?? ''))
      ?? hosts.find((host) => pending.includes(host.status?.toLowerCase() ?? ''));
    if (candidate) {
      enrollmentHostId = candidate.id;
    }
  }

  async function startEnrollment() {
    enrolling = true;
    enrollmentError = '';
    enrollment = null;
    enrollmentHostId = null;
    knownHostIds = new Set(hosts.map((host) => host.id));
    try {
      enrollment = await createEnrollment(enrollmentName);
      copied = false;
      copyFailed = false;
      if (!enrollmentHostId) void refresh();
    } catch (error) {
      // 409 reason `host_limit` and friends arrive with a server message.
      enrollmentError = error instanceof Error ? error.message : 'Unable to generate an enrollment command.';
    } finally {
      enrolling = false;
    }
  }

  /**
   * Retry path for failed checks: when the panel is bound to a host, re-run
   * its readiness checks (`POST /hosts/{id}/check`); otherwise fall back to
   * generating a fresh single-use command.
   */
  async function retryEnrollment() {
    if (enrollmentHostId) {
      checking = true;
      try {
        await checkHost(enrollmentHostId);
        toastStore.push('Readiness checks re-run for the host.', 'success');
        await refresh();
      } catch (error) {
        enrollmentError = error instanceof Error ? error.message : 'Unable to retry the checks.';
      } finally {
        checking = false;
      }
      return;
    }
    await startEnrollment();
  }

  async function copyCommand() {
    if (!enrollment?.command) return;
    try {
      if (!navigator.clipboard?.writeText) throw new Error('clipboard unavailable');
      await navigator.clipboard.writeText(enrollment.command);
      copied = true;
      copyFailed = false;
    } catch {
      copied = false;
      copyFailed = true;
    }
  }

  function dismissEnrollment() {
    enrollment = null;
    enrollmentHostId = null;
    enrollmentError = '';
  }

  function openDrain(host: ClusterHost) {
    drainTarget = host;
    drainDetail = null;
    drainError = '';
    void loadDrainDetail(host);
  }

  /** Fetch the dependency list shown in the drain confirmation. */
  async function loadDrainDetail(host: ClusterHost) {
    drainDetailLoading = true;
    try {
      drainDetail = await loadClusterHost(host.id);
    } catch {
      drainDetail = null; // The confirm still works without the detail.
    } finally {
      drainDetailLoading = false;
    }
  }

  async function confirmDrain() {
    const host = drainTarget;
    drainTarget = null;
    drainError = '';
    if (!host) return;
    busyHostId = host.id;
    try {
      await drainHost(host.id);
      toastStore.push(`${hostDisplayName(host)} drained — new placements are paused.`, 'success');
      await refresh();
    } catch (error) {
      toastStore.push(error instanceof Error ? error.message : 'Drain failed.', 'error');
    } finally {
      busyHostId = null;
    }
  }

  function openRemove(host: ClusterHost) {
    removeTarget = host;
    removeDetail = null;
    removeError = '';
    removeReason = '';
    removeDependencies = null;
    void loadRemoveDetail(host);
  }

  async function loadRemoveDetail(host: ClusterHost) {
    removeDetailLoading = true;
    try {
      removeDetail = await loadClusterHost(host.id);
    } catch {
      removeDetail = null;
    } finally {
      removeDetailLoading = false;
    }
  }

  async function confirmRemove() {
    const host = removeTarget;
    if (!host) return;
    busyHostId = host.id;
    removeError = '';
    removeReason = '';
    removeDependencies = null;
    try {
      await removeHost(host.id);
      removeTarget = null;
      toastStore.push(`${hostDisplayName(host)} removed from the cluster.`, 'success');
      await refresh();
    } catch (error) {
      // 409 refusals carry a machine reason and, for
      // host_has_dependencies, the blocking dependency lists on error.data.
      if (error instanceof ApiError) {
        removeError = error.message;
        removeReason = error.reason ?? '';
        const data = error.data as { dependencies?: ClusterHostDetail['dependencies'] } | undefined;
        removeDependencies = data?.dependencies ?? null;
      } else {
        removeError = error instanceof Error ? error.message : 'Removal failed.';
      }
    } finally {
      busyHostId = null;
    }
  }

  async function resume(host: ClusterHost) {
    busyHostId = host.id;
    try {
      await resumeHost(host.id);
      toastStore.push(`${hostDisplayName(host)} resumed — eligible for placements again.`, 'success');
      await refresh();
    } catch (error) {
      toastStore.push(error instanceof Error ? error.message : 'Resume failed.', 'error');
    } finally {
      busyHostId = null;
    }
  }

  function gbFromMb(value: number | null | undefined): string {
    if (value == null) return '—';
    return `${(value / 1024).toFixed(1)} GB`;
  }

  function diskUsedMb(host: ClusterHost): number | null {
    const resources = host.resources;
    if (!resources || resources.disk_total_mb == null || resources.disk_free_mb == null) return null;
    return Math.max(0, resources.disk_total_mb - resources.disk_free_mb);
  }

  function telemetryChip(host: ClusterHost): { label: string; title: string } | null {
    const staleness = sampleStaleness(host);
    if (staleness === 'stale') {
      return { label: 'stale sample', title: 'The latest telemetry sample is out of date — capacity is unknown.' };
    }
    if (staleness === 'missing') {
      return { label: 'no sample', title: 'No telemetry sample has arrived from this host.' };
    }
    return null;
  }

  function checkDot(state: HostCheckStep['state']): string {
    switch (state) {
      case 'passed': return 'bg-emerald-400';
      case 'running': return 'bg-blue-400 animate-pulse';
      case 'failed': return 'bg-red-400';
      default: return 'bg-gray-600';
    }
  }

  /** Dependency summary lines for drain/remove dialogs. */
  function dependencyLinesFrom(dependencies: ClusterHostDetail['dependencies']): string[] {
    if (!dependencies) return [];
    const lines: string[] = [];
    const running = dependencies.running_nodes ?? [];
    if (running.length > 0) {
      lines.push(`Running devices: ${running.map((node) => `#${node.node_id} (${node.lab_id})`).join(', ')}`);
    }
    const stored = dependencies.stored_nodes ?? [];
    if (stored.length > 0) {
      lines.push(`Stored device state: ${stored.map((node) => `#${node.node_id} (${node.lab_id})`).join(', ')}`);
    }
    const networks = dependencies.networks ?? [];
    if (networks.length > 0) {
      lines.push(`Managed networks: ${networks.map((network) => network.network_uid).join(', ')}`);
    }
    return lines;
  }

  function dependencyLines(detail: ClusterHostDetail | null): string[] {
    return dependencyLinesFrom(detail?.dependencies ?? null);
  }

  onMount(() => {
    void refresh();
    autoRefresh = setInterval(() => void refresh(), REFRESH_MS);
  });

  onDestroy(() => {
    if (autoRefresh) clearInterval(autoRefresh);
  });
</script>

<div class="p-6">
  <div class="space-y-6">
    <PageHeader issue={436}>
      <span slot="kicker" class="text-[10px] uppercase tracking-[0.05em] text-gray-500">
        System
      </span>
      <span slot="title">Cluster</span>
      <span slot="actions">
        <button
          class="inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
          on:click={() => void refresh()}
          data-testid="cluster-refresh"
        >
          <RefreshCw class="h-3 w-3" />
          Refresh
        </button>
      </span>
    </PageHeader>

    {#if unavailable}
      <div
        class="rounded-2xl border border-gray-800 bg-gray-900/95 px-5 py-10 text-center text-sm text-gray-500"
        role="status"
        data-testid="cluster-unavailable"
      >
        Cluster management is not available on this server yet.
        <p class="mt-2 text-[12px] text-gray-600">
          Enroll additional hosts once the cluster controller is installed; single-host labs keep working as they are.
        </p>
      </div>
    {:else if loadError}
      <div
        class="rounded-2xl border border-red-500/40 bg-red-500/10 px-5 py-6 text-center text-sm text-red-200"
        role="alert"
        data-testid="cluster-load-error"
      >
        {loadError}
        <div class="mt-3">
          <button
            class="rounded-md border border-red-500/50 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-red-100 transition hover:bg-red-500/10"
            on:click={() => void refresh()}
            data-testid="cluster-retry"
          >
            Retry
          </button>
        </div>
      </div>
    {:else}
      <section class="grid grid-cols-2 gap-4 lg:grid-cols-4" data-testid="cluster-kpis">
        <div class="rounded-xl border border-gray-800 bg-gray-900/95 px-4 py-3">
          <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Hosts</div>
          <div class="mt-1 text-xl font-semibold text-gray-100" data-testid="cluster-kpi-hosts">
            {limit > 0 ? `${hosts.length} / ${limit}` : hosts.length}
          </div>
        </div>
        <div class="rounded-xl border border-gray-800 bg-gray-900/95 px-4 py-3">
          <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Ready</div>
          <div class="mt-1 text-xl font-semibold text-gray-100" data-testid="cluster-kpi-ready">{readyCount}</div>
        </div>
        <div class="rounded-xl border border-gray-800 bg-gray-900/95 px-4 py-3">
          <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Running devices</div>
          <div class="mt-1 text-xl font-semibold text-gray-100" data-testid="cluster-kpi-running">
            {totals.runningNodes ?? '—'}
          </div>
        </div>
        <div class="rounded-xl border border-gray-800 bg-gray-900/95 px-4 py-3">
          <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">vCPU reserved</div>
          <div class="mt-1 text-xl font-semibold text-gray-100" data-testid="cluster-kpi-reserved">
            {totals.cpuReserved ?? '—'}
          </div>
        </div>
      </section>

      {#if !clusterEnabled}
        <div class="rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-[12px] text-amber-200" role="status" data-testid="cluster-disabled-note">
          Clustering is disabled on this server — the local host runs every lab. Host enrollment stays available for when it is turned on.
        </div>
      {/if}

      <!-- Enrollment (#436): single-use command + live check progress. -->
      <section
        class="rounded-2xl border border-gray-800 bg-gray-900/95 p-5"
        aria-labelledby="cluster-enrollment-title"
        data-testid="cluster-enrollment-section"
      >
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 id="cluster-enrollment-title" class="text-sm font-semibold text-gray-100">Add host</h2>
            <p class="mt-1 text-[12px] text-gray-500">
              Generates a short-lived, single-use enrollment command. Run it on the new host as an administrator.
            </p>
          </div>
          <div class="flex items-center gap-2">
            <input
              class="w-40 rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 text-[12px] text-gray-200 placeholder-gray-600 focus:border-blue-500 focus:outline-none"
              placeholder="Host name (optional)"
              aria-label="Name for the new host (optional)"
              bind:value={enrollmentName}
              maxlength="64"
              data-testid="cluster-enrollment-name"
            />
            <button
              class="inline-flex items-center gap-1.5 rounded-lg bg-[var(--primary-action)] px-4 py-2 text-[12px] font-medium text-white transition hover:bg-[var(--primary-action-hover)] disabled:opacity-50"
              disabled={enrolling || limitReached}
              title={limitReached ? `Release limit reached — this build supports up to ${limit} hosts.` : undefined}
              on:click={() => void startEnrollment()}
              data-testid="cluster-add-host"
            >
              <Plus class="h-3.5 w-3.5" />
              {enrolling ? 'Generating…' : 'Add host'}
            </button>
          </div>
        </div>
        {#if limitReached}
          <p class="mt-2 text-[12px] text-amber-300" data-testid="cluster-limit-note">
            {hosts.length} of {limit} hosts enrolled — the release limit for this build. Removal frees a slot.
          </p>
        {/if}

        {#if enrollmentError}
          <div class="mt-3 rounded-xl border border-red-500/40 bg-red-500/10 px-4 py-3 text-[12px] text-red-200" role="alert" data-testid="cluster-enrollment-error">
            {enrollmentError}
          </div>
        {/if}

        {#if enrollment}
          <div class="mt-4 space-y-3" aria-live="polite" data-testid="cluster-enrollment-panel">
            {#if enrollmentComplete}
              <div class="rounded-xl border border-emerald-500/40 bg-emerald-500/10 px-4 py-3 text-[12px] text-emerald-200" data-testid="cluster-enrollment-success">
                {hostDisplayName(enrollmentHost ?? { id: enrollmentHostId ?? '' })} enrolled and ready.
              </div>
            {:else}
              <div>
                <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">
                  Enrollment command{formatExpiry(enrollment.expires_at) ? ` · expires ${formatExpiry(enrollment.expires_at)}` : ''}
                </div>
                <div class="mt-1 flex items-start gap-2">
                  <code
                    class="min-w-0 flex-1 overflow-x-auto rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 font-mono text-[11px] text-gray-200"
                    data-testid="cluster-enrollment-command"
                  >{enrollment.command}</code>
                  <button
                    type="button"
                    class="shrink-0 rounded-lg border border-gray-700 px-2.5 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
                    on:click={() => void copyCommand()}
                    aria-label="Copy enrollment command"
                    data-testid="cluster-enrollment-copy"
                  >
                    {#if copied}
                      <Check class="h-3 w-3" aria-hidden="true" />
                      Copied
                    {:else}
                      <Copy class="h-3 w-3" aria-hidden="true" />
                      Copy
                    {/if}
                  </button>
                </div>
                {#if copyFailed}
                  <p class="mt-1 text-[11px] text-amber-300" role="alert">Copy failed — select the command text and copy it manually.</p>
                {/if}
                {#if enrollment.ca_fingerprint}
                  <p class="mt-1 font-mono text-[10px] text-gray-500" title="Controller CA fingerprint — verify out-of-band">
                    CA fingerprint {enrollment.ca_fingerprint}
                  </p>
                {/if}
              </div>

              <div>
                <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Progress</div>
                <ol class="mt-1 space-y-1.5">
                  {#if enrollmentHost}
                    {#each enrollmentSteps as step (step.label)}
                      <li class="flex items-start gap-2 text-[12px]" data-testid={`cluster-enrollment-step-${step.label}`}>
                        <span class={`mt-1 h-1.5 w-1.5 shrink-0 rounded-full ${checkDot(step.state)}`} aria-hidden="true"></span>
                        <span class="text-gray-300">
                          {step.label}
                          {#if step.state === 'passed'}<span class="sr-only">passed</span>{/if}
                          {#if step.detail}<span class="text-gray-500"> — {step.detail}</span>{/if}
                        </span>
                      </li>
                    {/each}
                  {:else}
                    <li class="text-[12px] text-gray-500" data-testid="cluster-enrollment-waiting">
                      Waiting for the new host to check in…
                    </li>
                  {/if}
                </ol>
                {#if enrollmentFailed}
                  <div class="mt-2 rounded-xl border border-red-500/40 bg-red-500/10 px-4 py-3 text-[12px] text-red-200" role="alert" data-testid="cluster-enrollment-failed">
                    Enrollment checks failed{enrollmentHost ? ` on ${hostDisplayName(enrollmentHost)}` : ''}.
                    {#each enrollmentSteps.filter((step) => step.state === 'failed') as step (step.label)}
                      <div class="mt-1">{step.label}{step.detail ? ` — ${step.detail}` : ''}</div>
                    {/each}
                    <div class="mt-2">
                      <button
                        class="rounded-md border border-red-500/50 px-3 py-1.5 text-[10px] uppercase tracking-[0.05em] text-red-100 transition hover:bg-red-500/10"
                        disabled={checking}
                        on:click={() => void retryEnrollment()}
                        data-testid="cluster-enrollment-retry"
                      >{checking ? 'Retrying…' : 'Retry checks'}</button>
                    </div>
                  </div>
                {/if}
              </div>
            {/if}
            <div class="flex justify-end">
              <button
                type="button"
                class="rounded-md border border-gray-700 px-3 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-400 transition hover:text-gray-100"
                on:click={dismissEnrollment}
                data-testid="cluster-enrollment-dismiss"
              >{enrollmentComplete ? 'Done' : 'Dismiss'}</button>
            </div>
          </div>
        {/if}
      </section>

      {#if loading && !hosts.length}
        <div class="rounded-2xl border border-gray-800 bg-gray-900/95 px-5 py-10 text-center text-sm text-gray-500">
          Loading cluster…
        </div>
      {:else if hosts.length === 0}
        <div class="rounded-2xl border border-gray-800 bg-gray-900/95 px-5 py-10 text-center text-sm text-gray-500">
          No hosts reported yet.
        </div>
      {:else}
        <section class="overflow-x-auto rounded-2xl border border-gray-800 bg-gray-900/95" data-testid="cluster-hosts">
          <table class="w-full min-w-[52rem] text-left text-sm">
            <thead>
              <tr class="border-b border-gray-800 text-[10px] uppercase tracking-[0.05em] text-gray-500">
                <th scope="col" class="px-5 py-2.5">Host</th>
                <th scope="col" class="px-3 py-2.5">Health</th>
                <th scope="col" class="px-3 py-2.5">Last contact</th>
                <th scope="col" class="px-3 py-2.5">Devices</th>
                <th scope="col" class="px-3 py-2.5">CPU</th>
                <th scope="col" class="px-3 py-2.5">Memory</th>
                <th scope="col" class="px-3 py-2.5">Storage</th>
                <th scope="col" class="px-5 py-2.5 text-right">Maintenance</th>
              </tr>
            </thead>
            <tbody>
              {#each hosts as host (host.id)}
                {@const health = hostHealth(host)}
                {@const resources = host.resources}
                {@const chip = telemetryChip(host)}
                {@const runtimes = runtimesLabel(host.capabilities)}
                <tr class="border-b border-gray-800/60 last:border-0 hover:bg-gray-800/40" data-testid={`cluster-host-${host.id}`}>
                  <td class="px-5 py-3">
                    <div class="flex items-center gap-1.5 font-medium text-gray-100">
                      {hostDisplayName(host)}
                      {#if host.is_local === true}
                        <span class="rounded-full border border-gray-600 px-1.5 py-px text-[9px] uppercase tracking-[0.05em] text-gray-400" title="The controller's local compute host">local</span>
                      {/if}
                    </div>
                    <div class="mt-0.5 text-[10px] text-gray-500">
                      {hostRoleLabel(host)}{host.version ? ` · ${host.version}` : ''}
                    </div>
                    <div class="font-mono text-[10px] text-gray-600" title={host.id}>{host.id}</div>
                  </td>
                  <td class="px-3 py-3">
                    <span class="inline-flex items-center gap-1.5 text-[12px]" title={health.detail}>
                      <span class={`h-1.5 w-1.5 rounded-full ${health.dot}`} aria-hidden="true"></span>
                      <span class={health.text}>{health.label}</span>
                    </span>
                    {#if runtimes}
                      <div class="mt-0.5 text-[10px] text-gray-600">{runtimes}</div>
                    {/if}
                  </td>
                  <td class="px-3 py-3 text-[12px] text-gray-400">{describeAge(host.last_seen)}</td>
                  <td class="px-3 py-3 text-[12px] text-gray-300">{resources?.running_nodes ?? '—'}</td>
                  <td class="px-3 py-3 text-[12px] text-gray-300">
                    {resources?.cpu_percent != null ? `${Math.round(resources.cpu_percent)}%` : '—'}
                    <div class="text-[10px] text-gray-500">
                      {resources?.cpu_reserved != null
                        ? `${resources.cpu_reserved} of ${resources.cpu_capacity ?? resources.cpu_count ?? '—'} vCPU reserved`
                        : ''}
                    </div>
                  </td>
                  <td class="px-3 py-3 text-[12px] text-gray-300">
                    {resources ? `${gbFromMb(resources.ram_used_mb)} / ${gbFromMb(resources.ram_total_mb)}` : '—'}
                    <div class="text-[10px] text-gray-500">
                      {resources?.ram_reserved_mb != null ? `${gbFromMb(resources.ram_reserved_mb)} reserved` : ''}
                    </div>
                  </td>
                  <td class="px-3 py-3 text-[12px] text-gray-300">
                    {resources ? `${gbFromMb(diskUsedMb(host))} / ${gbFromMb(resources.disk_total_mb)}` : '—'}
                  </td>
                  <td class="px-5 py-3 text-right">
                    <span class="inline-flex flex-wrap justify-end gap-1.5">
                      {#if chip}
                        <span
                          class="rounded-full border border-amber-500/40 px-1.5 py-px text-[9px] uppercase tracking-[0.05em] text-amber-300"
                          title={chip.title}
                          data-testid={`cluster-host-stale-${host.id}`}
                        >{chip.label}</span>
                      {/if}
                      {#if host.drained === true || host.status?.toLowerCase() === 'draining'}
                        <span class="rounded-full border border-amber-500/40 px-1.5 py-px text-[9px] uppercase tracking-[0.05em] text-amber-300">drained</span>
                        <button
                          class="rounded-md border border-gray-700 px-2.5 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white disabled:opacity-40"
                          disabled={busyHostId === host.id}
                          on:click={() => void resume(host)}
                          data-testid={`cluster-host-resume-${host.id}`}
                        >Resume</button>
                      {:else}
                        <button
                          class="rounded-md border border-gray-700 px-2.5 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white disabled:opacity-40"
                          disabled={busyHostId === host.id}
                          on:click={() => openDrain(host)}
                          data-testid={`cluster-host-drain-${host.id}`}
                        >Drain</button>
                      {/if}
                      <button
                        class="rounded-md border border-red-500/40 px-2.5 py-1.5 text-[10px] uppercase tracking-[0.05em] text-red-200 transition hover:bg-red-500/10 disabled:opacity-40"
                        disabled={busyHostId === host.id || host.is_local === true}
                        title={host.is_local === true ? 'The local host cannot be removed from the cluster.' : undefined}
                        on:click={() => openRemove(host)}
                        data-testid={`cluster-host-remove-${host.id}`}
                      >Remove</button>
                    </span>
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </section>
      {/if}
    {/if}
  </div>
</div>

{#if drainTarget}
  <div
    class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
    role="presentation"
    on:click|self={() => (drainTarget = null)}
    data-testid="cluster-drain-confirm"
  >
    <div
      class="w-full max-w-md rounded-2xl border border-gray-800 bg-gray-900 p-5 shadow-2xl"
      role="dialog"
      aria-modal="true"
      aria-labelledby="cluster-drain-title"
      aria-describedby="cluster-drain-message"
    >
      <h2 id="cluster-drain-title" class="text-sm font-semibold text-gray-100">Drain {hostDisplayName(drainTarget)}?</h2>
      <p id="cluster-drain-message" class="mt-2 text-[12px] text-gray-400">
        The host stops accepting new placements. Running devices and managed services keep working;
        resolve the dependencies below before removal.
      </p>
      {#if drainDetailLoading}
        <p class="mt-2 text-[12px] text-gray-500">Loading dependencies…</p>
      {:else if dependencyLines(drainDetail).length > 0}
        <ul class="mt-2 space-y-1 text-[12px] text-gray-400" data-testid="cluster-drain-dependencies">
          {#each dependencyLines(drainDetail) as line (line)}
            <li class="font-mono text-[11px]">{line}</li>
          {/each}
        </ul>
      {:else}
        <p class="mt-2 text-[12px] text-gray-500">No dependencies reported for this host.</p>
      {/if}
      {#if drainError}
        <p class="mt-2 text-[12px] text-red-300" role="alert">{drainError}</p>
      {/if}
      <div class="mt-4 flex justify-end gap-2">
        <button
          class="rounded-lg border border-gray-700 px-4 py-2 text-[12px] text-gray-300 transition hover:bg-gray-800"
          on:click={() => (drainTarget = null)}
          data-testid="cluster-drain-cancel"
        >Cancel</button>
        <button
          class="rounded-lg bg-[var(--primary-action)] px-4 py-2 text-[12px] font-medium text-white transition hover:bg-[var(--primary-action-hover)]"
          on:click={() => void confirmDrain()}
          data-testid="cluster-drain-confirm-button"
        >Drain host</button>
      </div>
    </div>
  </div>
{/if}

{#if removeTarget}
  <div
    class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
    role="presentation"
    on:click|self={() => (removeTarget = null)}
    data-testid="cluster-remove-confirm"
  >
    <div
      class="w-full max-w-md rounded-2xl border border-gray-800 bg-gray-900 p-5 shadow-2xl"
      role="dialog"
      aria-modal="true"
      aria-labelledby="cluster-remove-title"
      aria-describedby="cluster-remove-message"
    >
      <h2 id="cluster-remove-title" class="text-sm font-semibold text-gray-100">Remove {hostDisplayName(removeTarget)}?</h2>
      <p id="cluster-remove-message" class="mt-2 text-[12px] text-gray-400">
        The host leaves the cluster and its credential is revoked. Running devices, stored device
        state, and managed networks that depend on it must be resolved first.
      </p>
      {#if removeDetailLoading}
        <p class="mt-2 text-[12px] text-gray-500">Loading dependencies…</p>
      {:else if dependencyLines(removeDetail).length > 0}
        <ul class="mt-2 space-y-1 text-gray-400" data-testid="cluster-remove-dependencies">
          {#each dependencyLines(removeDetail) as line (line)}
            <li class="font-mono text-[11px]">{line}</li>
          {/each}
        </ul>
      {/if}
      {#if removeError}
        <div class="mt-2 rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-[12px] text-red-200" role="alert" data-testid="cluster-remove-error">
          {removeError}
          {#if removeReason}<span class="block font-mono text-[10px] text-red-300/80">{removeReason}</span>{/if}
          {#each dependencyLinesFrom(removeDependencies) as line (line)}
            <div class="mt-1 font-mono text-[11px]">{line}</div>
          {/each}
        </div>
      {/if}
      <div class="mt-4 flex justify-end gap-2">
        <button
          class="rounded-lg border border-gray-700 px-4 py-2 text-[12px] text-gray-300 transition hover:bg-gray-800"
          on:click={() => (removeTarget = null)}
          data-testid="cluster-remove-cancel"
        >Cancel</button>
        <button
          class="rounded-lg bg-red-600 px-4 py-2 text-[12px] font-medium text-white transition hover:bg-red-500"
          disabled={busyHostId === removeTarget.id}
          on:click={() => void confirmRemove()}
          data-testid="cluster-remove-confirm-button"
        >Remove host</button>
      </div>
    </div>
  </div>
{/if}
