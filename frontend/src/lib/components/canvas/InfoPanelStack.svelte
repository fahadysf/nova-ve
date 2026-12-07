<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { onMount } from 'svelte';
  import InfoFields from './InfoFields.svelte';
  import InfoPanel from './InfoPanel.svelte';
  import NetworkInfoContent from './NetworkInfoContent.svelte';
  import { infoPanels, type InfoPanelEntry } from '$lib/stores/infoPanels';
  import { describePlacement, hostNamesStore, primeHostNames } from '$lib/services/cluster';
  import { isTruthyMgmt, normalizeMgmtMode } from '$lib/services/oobMgmt';
  import type { NodeData, NetworkData } from '$lib/types';

  export let nodesById: Record<string, NodeData> = {};
  export let networksById: Record<string, NetworkData> = {};
  export let labId = '';
  export let zenMode = false;

  // #436 — live host display-name map: a re-prime (a newly enrolled host)
  // re-renders the labels without a remount (F13).
  $: hostNames = $hostNamesStore;

  onMount(() => {
    // Best-effort prime; results flow through the store (F13).
    void primeHostNames();
  });

  function statusValue(node: NodeData): string {
    // F12 — `status` keeps the last known value while the controller's
    // `runtime_state` tells the truth; unknown/reserved must not read as
    // a green "running".
    if (node.runtime_state) {
      const state = String(node.runtime_state);
      if (node.status === 2 && state !== 'running') {
        return `${state} (last known: running)`;
      }
      return state;
    }
    return node.status === 2 ? 'running' : 'stopped';
  }

  function nodeFields(node: NodeData, names: ReadonlyMap<string, string>): Array<{ label: string; value: string }> {
    const runtime = (node as unknown as Record<string, unknown>).runtime as
      | Record<string, unknown>
      | undefined;
    const extras = (node.extras ?? {}) as Record<string, unknown>;
    const ipsRaw = runtime?.['ip_addresses'];
    const pid = runtime?.['pid'];
    const ips = Array.isArray(ipsRaw)
      ? (ipsRaw as unknown[]).map((entry) => String(entry)).join(', ')
      : '';
    const mgmtEnabled = isTruthyMgmt(extras['mgmt_access']);
    const mgmtPos = String(extras['mgmt_nic_position'] ?? 'last');
    const mgmtIdx = extras['mgmt_nic_index'];
    const runtimeMgmt = runtime?.['mgmt'] as Record<string, unknown> | undefined;
    const mgmtIp = String(
      runtimeMgmt?.['ip'] ??
      (typeof runtimeMgmt?.['container_ip'] === 'string'
        ? String(runtimeMgmt['container_ip']).split('/')[0]
        : '')
    ).trim();
    const mgmtMode = normalizeMgmtMode(String(node.type ?? ''), runtimeMgmt?.['mode'] ?? extras['mgmt_mode']);
    const posLabel = mgmtPos === 'manual' && mgmtIdx !== undefined && mgmtIdx !== '' ? `manual #${mgmtIdx}` : mgmtPos;
    let mgmtLabel = '';
    if (mgmtEnabled || mgmtIp) {
      if (mgmtMode === 'static') {
        const runtimeHostIp = typeof runtimeMgmt?.['host_ip'] === 'string' ? runtimeMgmt['host_ip'].trim() : '';
        const runtimeHostCidrIp = typeof runtimeMgmt?.['host_cidr'] === 'string'
          ? String(runtimeMgmt['host_cidr']).split('/')[0].trim()
          : '';
        const extraHostIp = typeof extras['mgmt_host_ip'] === 'string' ? extras['mgmt_host_ip'].trim() : '';
        const hostIp = runtimeHostIp || runtimeHostCidrIp || extraHostIp;
        const staticTarget = mgmtIp || String(extras['mgmt_static_cidr'] ?? '').trim();
        const details = [staticTarget, hostIp ? `host ${hostIp}` : ''].filter(Boolean).join(', ');
        mgmtLabel = `${posLabel} · static${details ? ` (${details})` : ''}`;
      } else if (mgmtMode === 'dhcp_server') {
        const leaseStatus = String(runtimeMgmt?.['lease_status'] ?? '').trim();
        const hostIp = String(runtimeMgmt?.['host_ip'] ?? '').trim();
        const leaseError = String(runtimeMgmt?.['lease_error'] ?? '').trim();
        if (runtimeMgmt) {
          if (leaseStatus === 'bound' && mgmtIp) {
            mgmtLabel = `${posLabel} · dhcp_server (${mgmtIp}${hostIp ? `, host ${hostIp}` : ''})`;
          } else if (leaseStatus === 'missing_target') {
            mgmtLabel = `${posLabel} · dhcp_server (missing target${hostIp ? `, host ${hostIp}` : ''})`;
          } else if (leaseStatus === 'expired') {
            mgmtLabel = `${posLabel} · dhcp_server (lease expired${leaseError ? `: ${leaseError}` : ''})`;
          } else {
            mgmtLabel = `${posLabel} · dhcp_server (discovering lease…)`;
          }
        } else {
          const targetOverride = String(extras['mgmt_dhcp_target'] ?? '').trim();
          const suffix = targetOverride && targetOverride.toLowerCase() !== 'gateway' ? ` (${targetOverride})` : '';
          mgmtLabel = `${posLabel} · dhcp_server${suffix}`;
        }
      } else {
        mgmtLabel = `${posLabel}${mgmtIp ? ` (${mgmtIp})` : ''}`;
      }
    }
    const forwardsRaw = Array.isArray(runtime?.['port_forwards'])
      ? (runtime?.['port_forwards'] as Array<Record<string, unknown>>)
      : Array.isArray(extras['port_forwards'])
        ? (extras['port_forwards'] as Array<Record<string, unknown>>)
        : [];
    const forwardsLabel = forwardsRaw
      .map((rule) => {
        const proto = String(rule['protocol'] ?? 'tcp');
        const hostPort = Number(rule['host_port'] ?? 0);
        const hostText = hostPort > 0 ? String(hostPort) : 'auto';
        const targetIp = String(rule['target_ip'] ?? '').trim();
        const targetPort = Number(rule['target_port'] ?? 0);
        const targetText = targetIp ? `${targetIp}:${targetPort}` : String(targetPort);
        return `${proto} ${hostText} → ${targetText}`;
      })
      .join(', ');
    const placement = describePlacement(node, names);
    // F13 — the controller-resolved name wins; the cache and raw id follow.
    const assignedHost = node.assigned_host_id
      ? node.assigned_host_name?.trim() || names.get(node.assigned_host_id) || node.assigned_host_id
      : null;
    const dataHost = node.data_host_id
      ? names.get(node.data_host_id) ?? node.data_host_id
      : null;
    return [
      { label: 'ID', value: String(node.id) },
      { label: 'Type', value: String(node.type ?? '—') },
      { label: 'Template', value: String(node.template ?? '—') },
      { label: 'Console', value: String(node.console ?? '—') },
      ...(node.secondConsole ? [{ label: 'Second console', value: String(node.secondConsole) }] : []),
      { label: 'Image', value: String(node.image ?? '—') },
      { label: 'CPU', value: `${node.cpu ?? 0} vCPU` },
      { label: 'RAM', value: `${node.ram ?? 0} MB` },
      { label: 'NICs', value: String(node.interfaces?.length ?? node.ethernet ?? 0) },
      // #436 — controller-owned observed state; `status` may show the last
      // known value while this says unknown or reserved.
      ...(node.runtime_state ? [{ label: 'Runtime', value: String(node.runtime_state) }] : []),
      ...(placement ? [{ label: 'Placement', value: placement }] : []),
      ...(assignedHost ? [{ label: 'Host', value: assignedHost }] : []),
      ...(dataHost && (!assignedHost || dataHost !== assignedHost)
        ? [{ label: 'Data host', value: dataHost }]
        : []),
      { label: 'Status', value: statusValue(node) },
      ...(mgmtLabel ? [{ label: 'Management', value: mgmtLabel }] : []),
      ...(forwardsLabel ? [{ label: 'Port forwards', value: forwardsLabel }] : []),
      ...(pid != null ? [{ label: 'PID', value: String(pid) }] : []),
      ...(ips ? [{ label: 'IPs', value: ips }] : []),
    ];
  }

  // #318: entering Zen hides the panels that were already open. Opening one
  // from a menu while in Zen raises it above this mark, which shows it.
  let zenBaseline = Infinity;
  let wasZen = false;
  $: {
    if (zenMode && !wasZen) {
      zenBaseline = Math.max(0, ...$infoPanels.map((entry) => entry.zIndex));
    }
    wasZen = zenMode;
  }

  function titleFor(entry: InfoPanelEntry): { title: string; subtitle: string } {
    if (entry.kind === 'node') {
      const node = nodesById[String(entry.refId)];
      return { title: node?.name ?? `node #${entry.refId}`, subtitle: 'Node' };
    }
    const network = networksById[String(entry.refId)];
    return { title: network?.name ?? `network #${entry.refId}`, subtitle: 'Network' };
  }
</script>

<div class="pointer-events-none fixed inset-0 z-30">
  {#each $infoPanels as entry (entry.id)}
    {@const meta = titleFor(entry)}
    {@const concealed = zenMode && entry.zIndex <= zenBaseline}
    <div hidden={concealed} class:contents={!concealed}>
      <InfoPanel
        id={entry.id}
        title={meta.title}
        subtitle={meta.subtitle}
        position={entry.position}
        zIndex={entry.zIndex}
        onClose={(id) => infoPanels.close(id)}
        onMove={(id, x, y) => infoPanels.move(id, x, y)}
        onFocus={(id) => infoPanels.bringToFront(id)}
      >
        {#if entry.kind === 'node'}
          {@const node = nodesById[String(entry.refId)]}
          {#if node}
            <InfoFields fields={nodeFields(node, hostNames)} />
          {:else}
            <div class="text-gray-500">Node no longer exists.</div>
          {/if}
        {:else}
          {@const network = networksById[String(entry.refId)]}
          {#if network}
            <NetworkInfoContent {labId} {network} active={!concealed} />
          {:else}
            <div class="text-gray-500">Network no longer exists.</div>
          {/if}
        {/if}
      </InfoPanel>
    </div>
  {/each}
</div>
