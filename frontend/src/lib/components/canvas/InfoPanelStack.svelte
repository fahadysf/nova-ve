<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { onMount } from 'svelte';
  import InfoFields from './InfoFields.svelte';
  import InfoPanel from './InfoPanel.svelte';
  import NetworkInfoContent from './NetworkInfoContent.svelte';
  import { infoPanels, type InfoPanelEntry } from '$lib/stores/infoPanels';
  import { describePlacement, hostNameFor, primeHostNames, snapshotHostNames } from '$lib/services/cluster';
  import type { NodeData, NetworkData } from '$lib/types';

  export let nodesById: Record<string, NodeData> = {};
  export let networksById: Record<string, NetworkData> = {};
  export let labId = '';
  export let zenMode = false;

  // #436 — host display names, resolved once for the session. Passed into
  // nodeFields explicitly so the template expression tracks the map and
  // re-renders when the prime lands.
  let hostNames: ReadonlyMap<string, string> = new Map();

  onMount(() => {
    void primeHostNames().then(() => {
      hostNames = snapshotHostNames();
    });
  });

  function nodeFields(node: NodeData, names: ReadonlyMap<string, string>): Array<{ label: string; value: string }> {
    const runtime = (node as unknown as Record<string, unknown>).runtime as
      | Record<string, unknown>
      | undefined;
    const ipsRaw = runtime?.['ip_addresses'];
    const pid = runtime?.['pid'];
    const ips = Array.isArray(ipsRaw)
      ? (ipsRaw as unknown[]).map((entry) => String(entry)).join(', ')
      : '';
    const placement = describePlacement(node, names);
    const assignedHost = node.assigned_host_id
      ? names.get(node.assigned_host_id) ?? node.assigned_host_id
      : null;
    const dataHost = node.data_host_id
      ? names.get(node.data_host_id) ?? node.data_host_id
      : null;
    return [
      { label: 'ID', value: String(node.id) },
      { label: 'Type', value: String(node.type ?? '—') },
      { label: 'Template', value: String(node.template ?? '—') },
      { label: 'Console', value: String(node.console ?? '—') },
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
      { label: 'Status', value: node.status === 2 ? 'running' : 'stopped' },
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
