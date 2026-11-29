<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { onMount } from 'svelte';
  import { apiGetData } from '$lib/api';
  import InfoFields from './InfoFields.svelte';
  import { dhcpStatus, leaseRemaining, type DhcpInfo } from '$lib/services/dhcpStatus';
  import { dhcpEnabled } from '$lib/services/networkDhcp';
  import { hostNameFor, primeHostNames, snapshotHostNames } from '$lib/services/cluster';
  import { networkRuntime } from '$lib/stores/labWs';
  import type { NetworkData, NetworkInfo } from '$lib/types';

  export let labId: string;
  export let network: NetworkData;
  export let active = true;

  type Field = { label: string; value: string };
  const REFRESH_MS = 10_000;

  let info: NetworkInfo | null = null;
  let error = '';
  let requestId = 0;
  let mounted = false;
  let pollTimer: ReturnType<typeof setInterval> | null = null;
  /** #436: unsubscribe handle for the network runtime event store. */
  let runtimeUnsub: (() => void) | null = null;

  async function load() {
    if (!active) return;
    const current = ++requestId;
    try {
      const next = await apiGetData<NetworkInfo>(`/labs/${labId}/networks/${network.id}/info`, {
        suppressToast: true,
        retry: 0
      });
      if (current !== requestId) return;
      info = next;
      error = '';
    } catch (err) {
      if (current !== requestId) return;
      error = err instanceof Error ? err.message : String(err);
    }
  }

  // Reload at once when something visible in the panel changes on the canvas.
  $: dhcpKey = ['cidr', 'dhcp', 'dhcp_server', 'dhcp_start', 'dhcp_end'].map((key) => String(network.config?.[key] ?? '')).join(',');
  $: changeKey = `${labId}|${network.id}|${network.name}|${network.count ?? 0}|${network.shared === true}|${dhcpKey}`;
  $: if (mounted && active && changeKey) void load();
  $: updatePolling(mounted && active);

  function updatePolling(enabled: boolean) {
    if (enabled) {
      pollTimer ??= setInterval(() => void load(), REFRESH_MS);
    } else if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
      requestId += 1;
    }
  }

  onMount(() => {
    mounted = true;
    void primeHostNames().then(() => {
      hostNames = snapshotHostNames();
    });
    // #436: cluster convergence publishes a ``network_runtime`` observation
    // per host after each converge cycle. The info endpoint is the read
    // model for the cluster section — an observation for THIS network means
    // the cross-host state may have changed, so re-read it immediately
    // instead of waiting for the 10s poll. Skip the synchronous first
    // emission (no event has arrived before mount).
    let primedRuntime = false;
    runtimeUnsub = networkRuntime.subscribe((map) => {
      if (!primedRuntime) {
        primedRuntime = true;
        return;
      }
      if (map[network.id]) void load();
    });
    return () => {
      updatePolling(false);
      runtimeUnsub?.();
      runtimeUnsub = null;
    };
  });

  function when(value: string | null): string {
    if (!value) return '';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
  }

  function compact(fields: Array<Field | null | false>): Field[] {
    return fields.filter((field): field is Field => Boolean(field) && Boolean((field as Field).value));
  }

  function range(start: string | null, end: string | null): string {
    return start && end ? `${start} – ${end}` : '';
  }

  function bridgeStatus(bridge: NetworkInfo['bridge']): string {
    if (!bridge.exists) return 'Not present on the host';
    if (bridge.admin_up === false) return 'Disabled';
    return bridge.oper_state === 'down' ? 'Ready, no active ports' : 'Up';
  }

  function generalFields(data: NetworkInfo): Field[] {
    return compact([
      { label: 'Type', value: data.type_label },
      { label: 'Network ID', value: String(data.id) },
      { label: 'Created', value: when(data.created_at) },
      !data.visible && { label: 'Visible', value: 'No' }
    ]);
  }

  function hostFields(data: NetworkInfo): Field[] {
    return compact([
      { label: data.host_bridge ? 'Host bridge' : 'Bridge', value: data.bridge.name ?? '' },
      { label: 'Status', value: bridgeStatus(data.bridge) },
      data.bridge.ports !== null && { label: 'Active ports', value: String(data.bridge.ports) },
      { label: 'MAC address', value: data.bridge.mac ?? '' },
      data.bridge.mtu !== null && { label: 'MTU', value: String(data.bridge.mtu) }
    ]);
  }

  function addressFields(ip: NonNullable<NetworkInfo['ip']>): Field[] {
    return compact([
      { label: 'Subnet', value: ip.cidr },
      { label: 'Gateway', value: ip.gateway ?? '' },
      ip.nat && { label: 'Internet via', value: ip.egress_interface ?? '' },
      { label: 'Static range', value: range(ip.static_start, ip.static_end) },
      ip.used_ips.length > 0 && { label: 'Static in use', value: ip.used_ips.join(', ') },
      // A bridge subnet without DHCP is only a label (#325).
      !ip.nat && !ip.dhcp && { label: 'DHCP', value: 'Off' }
    ]);
  }

  function dhcpFields(dhcp: DhcpInfo, nat: boolean): Field[] {
    if (!dhcp.enabled) return [];
    return compact([
      // A NAT-Cloud serves DHCP from its gateway, already shown above.
      !nat && { label: 'Server address', value: dhcp.server ?? '' },
      { label: 'Scope', value: range(dhcp.start, dhcp.end) },
      dhcp.size !== null && { label: 'Addresses', value: `${dhcp.lease_count} of ${dhcp.size} leased` },
      { label: 'Lease time', value: dhcp.lease_time ?? '' }
    ]);
  }

  // ── #436 cluster view ─────────────────────────────────────────────────────
  // Follows the network lane's observation dict (network-contract.md) as
  // surfaced on the info payload. Everything is optional: the section only
  // appears when the network actually spans hosts or owns services.

  function overlayLabel(state: string | null | undefined): string {
    switch (state) {
      case 'ready': return 'Layer 2 connected';
      case 'degraded': return 'Layer 2 degraded';
      case 'absent': return 'Not attached on this host';
      case 'sandbox': return 'Local sandbox';
      default: return state ? `Overlay ${state}` : 'Overlay state unknown';
    }
  }

  function serviceLabel(state: string | null | undefined): { text: string; level: 'ok' | 'warn' | 'error' | 'unknown' } {
    switch (state) {
      case 'healthy': return { text: 'Service healthy', level: 'ok' };
      case 'degraded': return { text: 'Service unavailable', level: 'error' };
      case 'disabled': return { text: 'Service disabled', level: 'warn' };
      case 'remote': return { text: 'Served by another host', level: 'ok' };
      case 'none': return { text: 'No managed service', level: 'unknown' };
      default: return { text: 'Service state unknown', level: 'unknown' };
    }
  }

  const SERVICE_DOT: Record<string, string> = {
    ok: 'bg-emerald-400',
    warn: 'bg-amber-400',
    error: 'bg-red-400',
    unknown: 'bg-gray-500'
  };

  function clusterHostLabel(hostId: string | null | undefined, names: ReadonlyMap<string, string>): string {
    if (!hostId) return '—';
    return names.get(hostId) ?? hostNameFor(hostId) ?? hostId;
  }

  // #436 — host display names; threaded through the template so a late
  // prime re-renders the labels.
  let hostNames: ReadonlyMap<string, string> = new Map();

  function peerProblemCount(peers: NonNullable<NonNullable<NetworkInfo['cluster']>['peers']>): number {
    return (peers ?? []).filter((peer) => peer.state && peer.state !== 'ok').length;
  }

  $: cluster = info?.cluster ?? null;
  $: clusterService = cluster?.service ?? null;
  $: clusterServiceHealth = serviceLabel(clusterService?.state);
  $: clusterPeers = cluster?.peers ?? [];
  $: clusterPeerIssues = peerProblemCount(clusterPeers);

  // Shown at once, and kept if the details cannot be loaded.
  $: savedCidr = typeof network.config?.cidr === 'string' ? network.config.cidr : '';
  $: fallback = compact([
    { label: 'Type', value: network.type ?? 'linux_bridge' },
    { label: 'Network ID', value: String(network.id) },
    { label: 'Connections', value: String(network.count ?? 0) },
    { label: 'Bridge', value: String(network.runtime?.bridge_name ?? '') },
    { label: 'Subnet', value: savedCidr },
    savedCidr !== '' && { label: 'DHCP', value: dhcpEnabled(network) ? 'On' : 'Off' }
  ]);
  $: sections = info
    ? [
        { title: '', fields: generalFields(info) },
        ...(info.ip ? [{ title: 'Addressing', fields: addressFields(info.ip) }] : [])
      ]
    : [];
  $: dhcp = info?.ip?.dhcp ?? null;
  $: status = dhcp ? dhcpStatus(dhcp) : null;
</script>

<div class="space-y-3" data-testid="network-info-content">
  {#if error}
    <div class="rounded-md border border-amber-500/30 bg-amber-500/10 px-2 py-1 text-[11px] text-amber-200" role="status">
      {info ? 'Could not refresh' : 'Could not load details'}: {error}
    </div>
  {/if}

  {#if !info}
    <InfoFields fields={fallback} />
  {:else}
    {#if info.mac_conflicts.length > 0}
      <div class="rounded-md border border-amber-500/30 bg-amber-500/10 px-2 py-1.5 text-[11px] text-amber-200" role="alert">
        <div class="font-medium">Duplicate MAC addresses</div>
        {#each info.mac_conflicts as conflict}
          <div class="mt-1 tabular-nums">{conflict.mac}: {conflict.endpoints.join(', ')}</div>
        {/each}
      </div>
    {/if}

    {#each sections as section}
      <section>
        {#if section.title}<h3 class="section-title">{section.title}</h3>{/if}
        <InfoFields fields={section.fields} />
      </section>
    {/each}

    {#if cluster && (cluster.participating_hosts?.length || cluster.service_host_id || cluster.vni != null || cluster.mtu != null)}
      <!-- #436 — cross-host view: overlay/link health, service host, and the
           effective guest MTU (must be configured on statically addressed
           guests). Reads from the network observation payload. -->
      <section data-testid="network-info-cluster" aria-labelledby="network-info-cluster-title">
        <h3 class="section-title" id="network-info-cluster-title">Cluster</h3>
        <div class="mb-1 flex items-center gap-1.5 text-gray-100" data-testid="network-info-cluster-summary">
          <span
            class={`h-2 w-2 rounded-full ${cluster.overlay?.state === 'ready' ? 'bg-emerald-400' : cluster.overlay?.state === 'degraded' ? 'bg-red-400' : 'bg-gray-500'}`}
            aria-hidden="true"
          ></span>
          <span>
            {overlayLabel(cluster.overlay?.state)}
            {#if clusterService && clusterService.state !== 'none'}
              · {clusterServiceHealth.text.toLowerCase()}
              {#if cluster.service_host_id}
                on {clusterHostLabel(cluster.service_host_id, hostNames)}
              {/if}
            {/if}
          </span>
        </div>
        {#if (clusterService?.issues ?? []).length > 0 || (cluster.overlay?.issues ?? []).length > 0 || clusterPeerIssues > 0}
          <p class="mb-1 rounded-md border border-amber-500/30 bg-amber-500/10 px-2 py-1 text-[11px] text-amber-200" role="alert" data-testid="network-info-cluster-issues">
            {(clusterService?.issues ?? []).join(' ')}
            {(cluster.overlay?.issues ?? []).join(' ')}
            {#if clusterPeerIssues > 0}
              {clusterPeerIssues} peer{clusterPeerIssues === 1 ? '' : 's'} not reachable
              ({clusterPeers.filter((peer) => peer.state && peer.state !== 'ok').map((peer) => `${clusterHostLabel(peer.host_id, hostNames)}: ${peer.state}`).join(', ')}).
            {/if}
            L2 forwarding between surviving peers continues.
          </p>
        {/if}
        <InfoFields
          fields={compact([
            cluster.service_host_id ? { label: 'Service host', value: clusterHostLabel(cluster.service_host_id, hostNames) } : null,
            cluster.vni != null ? { label: 'VNI', value: String(cluster.vni) } : null,
            cluster.mtu != null ? { label: 'Effective MTU', value: String(cluster.mtu) } : null,
            cluster.participating_hosts?.length
              ? { label: 'Participating hosts', value: (cluster.participating_hosts ?? []).map((id) => clusterHostLabel(id, hostNames)).join(', ') }
              : null
          ])}
        />
        {#if cluster.mtu != null && cluster.mtu < 1500}
          <p class="mt-1 text-[11px] text-gray-400">
            Statically addressed guests must be configured with this MTU; DHCP guests advertise it automatically.
          </p>
        {/if}
      </section>
    {/if}

    {#if dhcp && status}
      <section data-testid="network-info-dhcp">
        <div class="mb-1 flex items-center justify-between gap-3">
          <h3 class="section-title !mb-0">DHCP server</h3>
          <span class="flex items-center gap-1.5 text-gray-100" data-testid="network-info-dhcp-status">
            <span class={`h-2 w-2 rounded-full ${status.dot}`} aria-hidden="true"></span>
            <span>{status.label}</span>
          </span>
        </div>
        {#if status.problem}
          <p class="mb-1 rounded-md border border-amber-500/30 bg-amber-500/10 px-2 py-1 text-[11px] text-amber-200" role="alert">
            {status.problem} {status.fix}
          </p>
        {/if}
        <InfoFields fields={dhcpFields(dhcp, info.ip?.nat === true)} />
      </section>

      {#if dhcp.enabled || dhcp.leases.length > 0}
        <section data-testid="network-info-leases">
          <h3 class="section-title">Leases{dhcp.lease_count > 0 ? ` (${dhcp.lease_count})` : ''}</h3>
          {#if dhcp.leases.length === 0}
            <p class="text-gray-400">No addresses leased yet.</p>
          {:else}
            {#if !dhcp.enabled}
              <p class="mb-1 text-gray-400">Handed out before DHCP was disabled; valid until they expire.</p>
            {/if}
            <ul class="max-h-40 space-y-1.5 overflow-y-auto">
              {#each dhcp.leases as lease (lease.ip)}
                <li title={lease.expires_at ? `Expires ${when(lease.expires_at)}` : 'Does not expire'}>
                  <div class="flex items-baseline justify-between gap-3">
                    <span class="tabular-nums text-gray-100">{lease.ip}</span>
                    <span class="min-w-0 truncate text-right text-gray-100">
                      {lease.node_name ?? lease.hostname ?? 'Unknown device'}
                    </span>
                  </div>
                  <div class="flex items-baseline justify-between gap-3 text-[10px] tabular-nums text-gray-400">
                    <span>{lease.mac}</span>
                    <span>{leaseRemaining(lease.expires_at)}</span>
                  </div>
                </li>
              {/each}
            </ul>
            {#if dhcp.lease_count > dhcp.leases.length}
              <p class="mt-1 text-gray-400">Showing {dhcp.leases.length} of {dhcp.lease_count}.</p>
            {/if}
          {/if}
        </section>
      {/if}
    {/if}

    {#if info.sharing.role !== 'none'}
      <section>
        <h3 class="section-title">Sharing</h3>
        {#if info.sharing.owner_missing}
          <p class="text-amber-200">The lab that owns this network no longer exists.</p>
        {:else}
          <p class="mb-1 text-gray-300">
            {info.sharing.role === 'member'
              ? `Shared by ${info.sharing.owner_lab}`
              : 'Shared with other labs'}
          </p>
        {/if}
        <ul class="space-y-1">
          {#each info.sharing.labs as lab}
            <li class="flex items-baseline justify-between gap-3">
              <span class="min-w-0 text-gray-100 [overflow-wrap:anywhere]">
                {#if lab.lab_path && !lab.current_lab}
                  <!-- Full load: the canvas binds its save queue to the lab it was opened for. -->
                  <a data-sveltekit-reload class="underline decoration-gray-600 underline-offset-2 hover:decoration-gray-300" href={`/labs/${lab.lab_path}`}>{lab.lab_name}</a>
                {:else}
                  {lab.lab_name}
                {/if}
                <span class="text-gray-400">
                  / {lab.network_name}{lab.current_lab ? ' (this lab)' : lab.role === 'owner' ? ' (owner)' : ''}
                </span>
              </span>
              <span class="shrink-0 text-gray-400">
                {lab.connections} connection{lab.connections === 1 ? '' : 's'}
              </span>
            </li>
          {/each}
        </ul>
      </section>
    {/if}

    <section>
      <h3 class="section-title">Connections</h3>
      {#if info.endpoints.length === 0}
        <p class="text-gray-400">Nothing is connected.</p>
      {:else}
        <ul class="max-h-48 space-y-1 overflow-y-auto">
          {#each info.endpoints as end}
            <li class="flex items-baseline justify-between gap-3">
              <span class="min-w-0 truncate text-gray-100" title={`${end.node_name} ${end.interface}`}>
                {end.node_name} <span class="text-gray-400">{end.interface}</span>
              </span>
              <span class="shrink-0 tabular-nums text-gray-400" title={end.lab_name}>
                {end.current_lab ? (end.mac ?? '') : end.lab_name}
              </span>
            </li>
          {/each}
        </ul>
      {/if}
    </section>

    <section>
      <h3 class="section-title">Host bridge</h3>
      <InfoFields fields={hostFields(info)} />
    </section>
  {/if}
</div>

<style>
  .section-title {
    margin-bottom: 0.25rem;
    font-size: 11px;
    font-weight: 600;
    color: var(--fg-3);
  }
</style>
