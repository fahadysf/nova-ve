<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Console type + mapped external port per configured console (#788), one
  compact row each: icon, type, then the port an external client dials.
  Ports are runtime state and are fetched only while the node runs; the
  types come from the node data, so a stopped node still shows its rows.
-->
<script lang="ts">
  import { onMount } from 'svelte';
  import { apiGetData } from '$lib/api';
  import { consoleIconFor, consoleLabelFor } from '$lib/services/consoleIcons';
  import type { NodeData } from '$lib/types';

  export let labId: string;
  export let node: NodeData;

  type ConsoleRow = { role: 'primary' | 'second'; label: string; mode: string };

  $: rows = [
    { role: 'primary', label: 'Console', mode: node.console },
    ...(node.secondConsole
      ? [{ role: 'second' as const, label: 'Console 2', mode: node.secondConsole }]
      : [])
  ] as ConsoleRow[];

  let ports: Partial<Record<ConsoleRow['role'], number>> = {};

  async function fetchPort(role: ConsoleRow['role']): Promise<number | undefined> {
    const suffix = role === 'second' ? '?mode=second' : '';
    const details = await apiGetData<{ port?: number }>(
      `/labs/${labId}/nodes/${node.id}/console${suffix}`,
      { suppressToast: true, retry: 0 }
    );
    return details.port && details.port > 0 ? details.port : undefined;
  }

  onMount(async () => {
    if (node.status !== 2) return;
    const roles = rows.map((row) => row.role);
    const results = await Promise.allSettled(roles.map((role) => fetchPort(role)));
    const next: Partial<Record<ConsoleRow['role'], number>> = {};
    results.forEach((result, index) => {
      if (result.status === 'fulfilled' && result.value) next[roles[index]] = result.value;
    });
    ports = next;
  });
</script>

<dl class="grid grid-cols-[6.5rem_1fr] gap-x-3 gap-y-1" data-testid="node-console-list">
  {#each rows as row (row.role)}
    {@const Icon = consoleIconFor(row.mode)}
    <dt class="text-gray-400">{row.label}</dt>
    <dd
      class="inline-flex min-w-0 items-center gap-1.5 tabular-nums text-gray-100"
      data-testid={`node-console-row-${row.role}`}
    >
      <Icon class="h-3.5 w-3.5 shrink-0 text-gray-400" aria-hidden="true" />
      <span>{consoleLabelFor(row.mode)}</span>
      {#if ports[row.role]}
        <span class="text-gray-400">:{ports[row.role]}</span>
      {/if}
    </dd>
  {/each}
</dl>
