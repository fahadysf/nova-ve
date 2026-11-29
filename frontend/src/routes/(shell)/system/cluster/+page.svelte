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
  import { onDestroy, onMount, tick } from 'svelte';
  import { Copy, Check, Plus, RefreshCw } from 'lucide-svelte';
  import PageHeader from '$lib/components/shell/PageHeader.svelte';
  import { ApiError } from '$lib/api';
  import { toastStore } from '$lib/stores/toasts';
  import {
    cancelEnrollment,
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
    hostRunningNodes,
    hostRoleLabel,
    isClusterUnavailable,
    loadCluster,
    loadClusterHost,
    parseTimestamp,
    removeHost,
    resumeHost,
    runtimesLabel,
    sampleStaleness,
    type HostCheckStep,
  } from '$lib/services/cluster';
  import type {
    ClusterEnrollment,
    ClusterHost,
    ClusterHostDetail,
    ClusterPendingEnrollment,
  } from '$lib/types';

  const REFRESH_MS = 5000;

  let hosts: ClusterHost[] = [];
  let limit = 0;
  let clusterEnabled = false;
  let loading = false;
  let unavailable = false;
  let loadError = '';
  /** P3 — once data has loaded, a failed poll keeps it on screen with a banner. */
  let loadedOnce = false;
  let autoRefresh: ReturnType<typeof setInterval> | undefined;
  // #436 F8 — unused, unexpired enrollment commands; each holds a host slot.
  let pendingEnrollments: ClusterPendingEnrollment[] = [];
  /** F8 — bumped after every poll so time-derived state re-evaluates. */
  let refreshTick = 0;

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
  let cancellingEnrollmentId: string | null = null;

  // Host maintenance state.
  let busyHostId: string | null = null;
  let drainTarget: ClusterHost | null = null;
  let drainDetail: ClusterHostDetail | null = null;
  let drainDetailLoading = false;
  let drainDetailError = '';
  let drainError = '';
  /** F5 — post-drain panel: the dependencies the drain response reported. */
  let drainResult: { host: ClusterHost; dependencies: ClusterHostDetail['dependencies'] } | null = null;
  let removeTarget: ClusterHost | null = null;
  let removeDetail: ClusterHostDetail | null = null;
  let removeDetailLoading = false;
  let removeDetailError = '';
  let removeError = '';
  let removeReason = '';
  let removeDependencies: ClusterHostDetail['dependencies'] = null;

  $: readyCount = hosts.filter((host) => host.status?.toLowerCase() === 'ready').length;
  $: totals = clusterTotals(hosts);
  // F8 — a pending command holds a slot exactly like an enrolled host.
  $: limitReached = limit > 0 && hosts.length + pendingEnrollments.length >= limit;
  $: enrollmentHost = enrollmentHostId ? hosts.find((host) => host.id === enrollmentHostId) ?? null : null;
  $: enrollmentSteps = enrollmentHost
    ? enrollmentChecklist(enrollmentHost)
    : [];
  $: enrollmentFailed = (enrollmentHost != null && hasFailedCheck(enrollmentHost))
    || enrollmentSteps.some((step) => step.state === 'failed');
  $: enrollmentComplete = enrollmentHost?.status?.toLowerCase() === 'ready';
  /** F8 — our command still sits in the server's pending list. */
  $: enrollmentPending = enrollment?.enrollment_id != null
    && pendingEnrollments.some((entry) => entry.enrollment_id === enrollment?.enrollment_id);
  /** F8 — the command left the pending list unused after its expiry.
   * `refreshTick` re-evaluates this after every poll: `Date.now()` is not
   * a reactive dependency, so a passage of time alone changes nothing. */
  $: enrollmentExpired = refreshTick >= 0 && enrollment != null && !enrollmentComplete
    && !enrollmentHostId && !enrollmentPending
    && (enrollment.expires_at == null
      || (parseTimestamp(enrollment.expires_at) ?? 0) <= Date.now());

  async function refresh() {
    loading = true;
    try {
      // The page reports failures itself; a 5 s poll must not toast.
      const data = await loadCluster({ suppressToast: true });
      loadedOnce = true;
      hosts = data.hosts ?? [];
      limit = data.limit ?? 0;
      clusterEnabled = data.cluster_enabled !== false;
      pendingEnrollments = data.pending_enrollments ?? [];
      unavailable = false;
      loadError = '';
      trackEnrollmentHost();
    } catch (error) {
      if (isClusterUnavailable(error)) {
        unavailable = true;
        loadError = '';
        hosts = [];
        pendingEnrollments = [];
      } else {
        loadError = error instanceof Error ? error.message : 'Unable to load the cluster inventory.';
      }
    } finally {
      refreshTick += 1;
      loading = false;
    }
  }

  /**
   * Attribute the enrollment progress panel to the host the command made
   * (#436 F8): correlate by the enrollment id, not by host status. Once
   * the command leaves the server's pending list it was used — the host
   * that appeared since the command was generated is the one it enrolled
   * (any status: a host whose first poll failed reads `unreachable`).
   */
  function trackEnrollmentHost() {
    if (!enrollment || enrollmentHostId) return;
    const command = enrollment;
    const consumed = command.enrollment_id == null
      || !pendingEnrollments.some((entry) => entry.enrollment_id === command.enrollment_id);
    if (!consumed) return;
    const candidate = hosts.find((host) => !knownHostIds.has(host.id));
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

  /**
   * F8 — cancel an unused command so it stops holding a host slot; works
   * for the panel's own command and for every pending row.
   */
  async function cancelPendingEnrollment(enrollmentId: string) {
    cancellingEnrollmentId = enrollmentId;
    try {
      await cancelEnrollment(enrollmentId);
      toastStore.push('Enrollment command cancelled — its host slot is free.', 'success');
      if (enrollment?.enrollment_id === enrollmentId) dismissEnrollment();
      await refresh();
    } catch (error) {
      toastStore.push(error instanceof Error ? error.message : 'Could not cancel the enrollment command.', 'error');
    } finally {
      cancellingEnrollmentId = null;
    }
  }

  /** F8 — per-row check retry for an already enrolled degraded host. */
  async function retryHostChecks(host: ClusterHost) {
    busyHostId = host.id;
    try {
      await checkHost(host.id);
      toastStore.push(`Readiness checks re-run for ${hostDisplayName(host)}.`, 'success');
      await refresh();
    } catch (error) {
      toastStore.push(error instanceof Error ? error.message : 'Could not retry the checks.', 'error');
    } finally {
      busyHostId = null;
    }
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

  // ── F14 dialog focus management ──────────────────────────────────────────
  // Both confirm dialogs take focus on open (the safe Cancel button), trap
  // Tab inside, close on Escape, and return focus to the control that
  // opened them.
  let drainOpener: HTMLElement | null = null;
  let removeOpener: HTMLElement | null = null;
  // The opener can be replaced by the action itself (Drain becomes Resume,
  // a removed host's row disappears). Fall back to the row's primary action,
  // the row, then the page's Add host button, so focus never drops to body.
  let drainOpenerHostId: string | null = null;
  let removeOpenerHostId: string | null = null;

  function restoreFocus(opener: HTMLElement | null, hostId: string | null) {
    // Another dialog took over (confirm -> result): leave focus with it.
    if (document.querySelector('[role="dialog"][aria-modal="true"]')) return;
    if (opener && document.contains(opener)) {
      opener.focus();
      return;
    }
    const selectors = [
      hostId && `[data-testid="cluster-host-resume-${hostId}"]`,
      hostId && `[data-testid="cluster-host-drain-${hostId}"]`,
      hostId && `[data-testid="cluster-host-${hostId}"]`,
      '[data-testid="cluster-add-host"]',
    ].filter((selector): selector is string => Boolean(selector));
    for (const selector of selectors) {
      const target = document.querySelector<HTMLElement>(selector);
      if (target) {
        target.focus();
        return;
      }
    }
  }

  function focusTrap(node: HTMLElement, params: { opener: HTMLElement | null; hostId: string | null }) {
    const focusables = () => Array.from(
      node.querySelectorAll<HTMLElement>('button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])')
    );
    queueMicrotask(() => {
      (focusables()[0] ?? node).focus();
    });
    return {
      destroy() {
        // After the DOM update so a swapped control (Resume) already exists.
        void tick().then(() => restoreFocus(params.opener, params.hostId));
      }
    };
  }

  function trapKeydown(event: KeyboardEvent, close: () => void) {
    if (event.key === 'Escape') {
      event.preventDefault();
      close();
      return;
    }
    if (event.key !== 'Tab') return;
    const dialog = event.currentTarget as HTMLElement;
    const focusables = Array.from(
      dialog.querySelectorAll<HTMLElement>('button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])')
    );
    if (focusables.length === 0) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement;
    if (event.shiftKey) {
      if (active === first || !dialog.contains(active)) {
        event.preventDefault();
        last.focus();
      }
    } else if (active === last || !dialog.contains(active)) {
      event.preventDefault();
      first.focus();
    }
  }

  function openDrain(host: ClusterHost) {
    drainOpener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    drainOpenerHostId = host.id;
    drainTarget = host;
    drainDetail = null;
    drainDetailError = '';
    drainResult = null;
    drainError = '';
    void loadDrainDetail(host);
  }

  /** Fetch the dependency list shown in the drain confirmation. */
  async function loadDrainDetail(host: ClusterHost) {
    const current = ++drainDetailRequestId;
    drainDetailLoading = true;
    drainDetailError = '';
    try {
      const detail = await loadClusterHost(host.id);
      // F5 — drop a slow response that no longer belongs to this dialog.
      if (current !== drainDetailRequestId || drainTarget?.id !== host.id) return;
      drainDetail = detail;
    } catch (error) {
      if (current !== drainDetailRequestId || drainTarget?.id !== host.id) return;
      drainDetailError = error instanceof Error ? error.message : 'Could not load the dependencies.';
      drainDetail = null;
    } finally {
      if (current === drainDetailRequestId) drainDetailLoading = false;
    }
  }

  let drainDetailRequestId = 0;
  let removeDetailRequestId = 0;

  async function confirmDrain() {
    const host = drainTarget;
    if (!host) return;
    busyHostId = host.id;
    drainError = '';
    try {
      // F5 — the drain response carries the dependencies the operator must
      // resolve before removal; show them instead of discarding them.
      const result = await drainHost(host.id);
      drainResult = {
        host: result.host ?? host,
        dependencies: result.dependencies ?? drainDetail?.dependencies ?? null
      };
      drainTarget = null;
      toastStore.push(`${hostDisplayName(host)} drained — new placements are paused.`, 'success');
      await refresh();
    } catch (error) {
      drainError = error instanceof Error ? error.message : 'Drain failed.';
    } finally {
      busyHostId = null;
    }
  }

  function openRemove(host: ClusterHost) {
    removeOpener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    removeOpenerHostId = host.id;
    removeTarget = host;
    removeDetail = null;
    removeDetailError = '';
    removeError = '';
    removeReason = '';
    removeDependencies = null;
    void loadRemoveDetail(host);
  }

  async function loadRemoveDetail(host: ClusterHost) {
    const current = ++removeDetailRequestId;
    removeDetailLoading = true;
    removeDetailError = '';
    try {
      const detail = await loadClusterHost(host.id);
      if (current !== removeDetailRequestId || removeTarget?.id !== host.id) return;
      removeDetail = detail;
    } catch (error) {
      if (current !== removeDetailRequestId || removeTarget?.id !== host.id) return;
      removeDetailError = error instanceof Error ? error.message : 'Could not load the dependencies.';
      removeDetail = null;
    } finally {
      if (current === removeDetailRequestId) removeDetailLoading = false;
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
    {:else if loadError && !loadedOnce}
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
      {#if loadError}
        <div
          class="rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-2 text-[12px] text-amber-200"
          role="status"
          data-testid="cluster-refresh-error"
        >
          Could not refresh: {loadError} Showing the last loaded inventory.
        </div>
      {/if}
      <section class="grid grid-cols-2 gap-4 lg:grid-cols-4" data-testid="cluster-kpis">
        <div class="rounded-xl border border-gray-800 bg-gray-900/95 px-4 py-3">
          <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Hosts</div>
          <div class="mt-1 text-xl font-semibold text-gray-100" data-testid="cluster-kpi-hosts">
            {limit > 0 ? `${hosts.length} / ${limit}` : hosts.length}
          </div>
          {#if limit > 0}
            <div class="text-[10px] text-gray-500" data-testid="cluster-kpi-hosts-label">
              {hosts.length} of {limit} hosts enrolled
            </div>
          {/if}
          {#if pendingEnrollments.length > 0}
            <div class="text-[10px] text-gray-500" data-testid="cluster-kpi-pending">
              {pendingEnrollments.length} pending command{pendingEnrollments.length === 1 ? '' : 's'}
            </div>
          {/if}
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

      <!-- F9 — say how many hosts actually contributed to the observed totals. -->
      {#if totals.hostsReporting < totals.hosts}
        <p class="text-[11px] text-gray-500" data-testid="cluster-kpi-reporting">
          Telemetry from {totals.hostsReporting} of {totals.hosts} hosts
          {#if totals.hostsStale > 0}({totals.hostsStale} stale — reservations still counted, observations not){/if}.
        </p>
      {/if}

      {#if !clusterEnabled}
        <!-- F10 — `cluster_enabled` false means "single host enrolled", not
             a disabled feature: a fresh single-host install reads normal. -->
        <div class="rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-[12px] text-amber-200" role="status" data-testid="cluster-disabled-note">
          Single host: every lab runs on the local host. Add a host to enable multi-host placement.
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
            {hosts.length + pendingEnrollments.length} of {limit} host slots in use
            {#if pendingEnrollments.length > 0} — including {pendingEnrollments.length} pending enrollment command{pendingEnrollments.length === 1 ? '' : 's'}{/if}.
            Removal or cancelling a pending command frees a slot.
          </p>
        {/if}

        {#if pendingEnrollments.length > 0}
          <!-- F8 — pending commands are visible and cancellable; an unused
               command holds a host slot until it expires (default 15 min). -->
          <div class="mt-3 space-y-1.5" data-testid="cluster-pending-enrollments">
            <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">
              Pending enrollment commands
            </div>
            {#each pendingEnrollments as entry (entry.enrollment_id)}
              <div class="flex items-center justify-between gap-3 rounded-lg border border-gray-800 bg-gray-950 px-3 py-2 text-[12px]">
                <span class="min-w-0 truncate text-gray-300">
                  <span class="font-mono text-[11px] text-gray-400">{entry.enrollment_id}</span>
                  {#if entry.name?.trim()}<span class="ml-1 text-gray-200">{entry.name}</span>{/if}
                  {#if entry.created_by}<span class="ml-1 text-gray-500">by {entry.created_by}</span>{/if}
                </span>
                <span class="flex shrink-0 items-center gap-2">
                  {#if entry.expires_at != null}
                    <span class="text-[10px] text-gray-500">expires {formatExpiry(entry.expires_at)}</span>
                  {/if}
                  <button
                    type="button"
                    class="rounded-md border border-gray-700 px-2 py-1 text-[10px] uppercase tracking-[0.05em] text-gray-400 transition hover:border-red-500/50 hover:text-red-200 disabled:opacity-40"
                    disabled={cancellingEnrollmentId === entry.enrollment_id}
                    on:click={() => void cancelPendingEnrollment(entry.enrollment_id)}
                    data-testid={`cluster-pending-cancel-${entry.enrollment_id}`}
                  >{cancellingEnrollmentId === entry.enrollment_id ? 'Cancelling…' : 'Cancel'}</button>
                </span>
              </div>
            {/each}
          </div>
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
            {:else if enrollmentExpired}
              <!-- F8 — the command was never used and its window has passed. -->
              <div class="rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-[12px] text-amber-200" data-testid="cluster-enrollment-expired">
                The enrollment command expired unused. Generate a new one to add the host.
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
                  <span class="flex shrink-0 flex-col gap-1.5">
                    <button
                      type="button"
                      class="rounded-lg border border-gray-700 px-2.5 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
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
                    {#if enrollment.enrollment_id}
                      <button
                        type="button"
                        class="rounded-lg border border-gray-700 px-2.5 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-400 transition hover:border-red-500/50 hover:text-red-200"
                        disabled={cancellingEnrollmentId === enrollment.enrollment_id}
                        on:click={() => void cancelPendingEnrollment(enrollment!.enrollment_id!)}
                        data-testid="cluster-enrollment-cancel"
                      >Cancel command</button>
                    {/if}
                  </span>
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
                <tr class="border-b border-gray-800/60 last:border-0 hover:bg-gray-800/40" tabindex="-1" data-testid={`cluster-host-${host.id}`}>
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
                    <!-- F8 — an enrolled degraded host shows its failing checks
                         and an inline retry, not only the transient panel. -->
                    {#if hasFailedCheck(host)}
                      {@const failedChecks = (host.checks ?? []).filter((check) => check.state?.toLowerCase() === 'failed')}
                      <div
                        class="mt-0.5 text-[10px] text-red-400/90"
                        title={failedChecks.map((check) => check.message ?? check.detail ?? '').filter(Boolean).join('; ')}
                        data-testid={`cluster-host-checks-${host.id}`}
                      >
                        {failedChecks.map((check) => check.message ?? check.detail ?? check.id ?? 'check').join('; ')}
                      </div>
                    {/if}
                  </td>
                  <td class="px-3 py-3 text-[12px] text-gray-400">{describeAge(host.last_seen)}</td>
                  <!-- F9 — an unreadable (stale/missing) sample is unknown, never
                       a real zero: unreachable hosts have their inventory cleared. -->
                  <td class="px-3 py-3 text-[12px] text-gray-300" data-testid={`cluster-host-devices-${host.id}`}>
                    {hostRunningNodes(host) ?? '—'}
                  </td>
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
                      {#if host.status?.toLowerCase() === 'degraded' || hasFailedCheck(host)}
                        <button
                          class="rounded-md border border-gray-700 px-2.5 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white disabled:opacity-40"
                          disabled={busyHostId === host.id}
                          on:click={() => void retryHostChecks(host)}
                          title="Re-run this host's readiness checks"
                          data-testid={`cluster-host-retry-${host.id}`}
                        >Retry checks</button>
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
      tabindex="-1"
      aria-labelledby="cluster-drain-title"
      aria-describedby="cluster-drain-message"
      use:focusTrap={{ opener: drainOpener, hostId: drainOpenerHostId }}
      on:keydown={(event) => trapKeydown(event, () => (drainTarget = null))}
    >
      <h2 id="cluster-drain-title" class="text-sm font-semibold text-gray-100">Drain {hostDisplayName(drainTarget)}?</h2>
      <p id="cluster-drain-message" class="mt-2 text-[12px] text-gray-400">
        The host stops accepting new placements. Running devices and managed services keep working;
        resolve the dependencies below before removal.
      </p>
      <!-- F5 — loading, error+retry, and empty are separate states: a failed
           lookup is never "no dependencies". -->
      {#if drainDetailLoading}
        <p class="mt-2 text-[12px] text-gray-500">Loading dependencies…</p>
      {:else if drainDetailError}
        <div class="mt-2 rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-[12px] text-red-200" role="alert" data-testid="cluster-drain-detail-error">
          {drainDetailError}
          <button
            type="button"
            class="mt-1 block rounded-md border border-red-500/50 px-3 py-1.5 text-[10px] uppercase tracking-[0.05em] text-red-100 transition hover:bg-red-500/10"
            on:click={() => { if (drainTarget) void loadDrainDetail(drainTarget); }}
            data-testid="cluster-drain-detail-retry"
          >Retry</button>
        </div>
      {:else if dependencyLines(drainDetail).length > 0}
        <ul class="mt-2 space-y-1 text-[12px] text-gray-400" data-testid="cluster-drain-dependencies">
          {#each dependencyLines(drainDetail) as line (line)}
            <li class="font-mono text-[11px]">{line}</li>
          {/each}
        </ul>
      {:else if drainDetail}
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
          class="rounded-lg bg-[var(--primary-action)] px-4 py-2 text-[12px] font-medium text-white transition hover:bg-[var(--primary-action-hover)] disabled:opacity-40"
          disabled={busyHostId === drainTarget.id}
          on:click={() => void confirmDrain()}
          data-testid="cluster-drain-confirm-button"
        >{busyHostId === drainTarget.id ? 'Draining…' : 'Drain host'}</button>
      </div>
    </div>
  </div>
{/if}

{#if drainResult}
  <!-- F5 — the drain response's dependencies, kept visible until dismissed:
       they are exactly what must be resolved before removal. -->
  <div
    class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
    role="presentation"
    on:click|self={() => (drainResult = null)}
    data-testid="cluster-drain-result"
  >
    <div
      class="w-full max-w-md rounded-2xl border border-gray-800 bg-gray-900 p-5 shadow-2xl"
      role="dialog"
      aria-modal="true"
      tabindex="-1"
      aria-labelledby="cluster-drain-result-title"
      use:focusTrap={{ opener: drainOpener, hostId: drainOpenerHostId }}
      on:keydown={(event) => trapKeydown(event, () => (drainResult = null))}
    >
      <h2 id="cluster-drain-result-title" class="text-sm font-semibold text-gray-100">
        {hostDisplayName(drainResult.host)} drained
      </h2>
      <p class="mt-2 text-[12px] text-gray-400">New placements are paused. Resolve these before removing the host:</p>
      {#if dependencyLinesFrom(drainResult.dependencies).length > 0}
        <ul class="mt-2 space-y-1 text-[12px] text-gray-400" data-testid="cluster-drain-result-dependencies">
          {#each dependencyLinesFrom(drainResult.dependencies) as line (line)}
            <li class="font-mono text-[11px]">{line}</li>
          {/each}
        </ul>
      {:else}
        <p class="mt-2 text-[12px] text-gray-500" data-testid="cluster-drain-result-clean">
          No dependencies reported — the host can be removed whenever you like.
        </p>
      {/if}
      <div class="mt-4 flex justify-end gap-2">
        <button
          class="rounded-lg bg-[var(--primary-action)] px-4 py-2 text-[12px] font-medium text-white transition hover:bg-[var(--primary-action-hover)]"
          on:click={() => (drainResult = null)}
          data-testid="cluster-drain-result-done"
        >Done</button>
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
      tabindex="-1"
      aria-labelledby="cluster-remove-title"
      aria-describedby="cluster-remove-message"
      use:focusTrap={{ opener: removeOpener, hostId: removeOpenerHostId }}
      on:keydown={(event) => trapKeydown(event, () => (removeTarget = null))}
    >
      <h2 id="cluster-remove-title" class="text-sm font-semibold text-gray-100">Remove {hostDisplayName(removeTarget)}?</h2>
      <p id="cluster-remove-message" class="mt-2 text-[12px] text-gray-400">
        The host leaves the cluster and its credential is revoked. Running devices, stored device
        state, and managed networks that depend on it must be resolved first.
      </p>
      <!-- F5 — loading / error+retry / empty as separate states here too. -->
      {#if removeDetailLoading}
        <p class="mt-2 text-[12px] text-gray-500">Loading dependencies…</p>
      {:else if removeDetailError}
        <div class="mt-2 rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-[12px] text-red-200" role="alert" data-testid="cluster-remove-detail-error">
          {removeDetailError}
          <button
            type="button"
            class="mt-1 block rounded-md border border-red-500/50 px-3 py-1.5 text-[10px] uppercase tracking-[0.05em] text-red-100 transition hover:bg-red-500/10"
            on:click={() => { if (removeTarget) void loadRemoveDetail(removeTarget); }}
            data-testid="cluster-remove-detail-retry"
          >Retry</button>
        </div>
      {:else if dependencyLines(removeDetail).length > 0}
        <ul class="mt-2 space-y-1 text-gray-400" data-testid="cluster-remove-dependencies">
          {#each dependencyLines(removeDetail) as line (line)}
            <li class="font-mono text-[11px]">{line}</li>
          {/each}
        </ul>
      {:else if removeDetail}
        <p class="mt-2 text-[12px] text-gray-500">No dependencies reported for this host.</p>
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
