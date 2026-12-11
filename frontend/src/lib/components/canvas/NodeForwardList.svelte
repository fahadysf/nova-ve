<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Where the port forwards of a running node listen, read from the node's
  console details.
-->
<script lang="ts">
  import { onMount } from 'svelte';
  import { apiGetData } from '$lib/api';
  import InfoFields from './InfoFields.svelte';
  import type { NodeData, PortForwardRule } from '$lib/types';
  import { forwardTarget } from '$lib/services/portForwards';

  export let labId: string;
  export let node: NodeData;

  /** A running forward as the console details report it. */
  type RunningForward = Pick<PortForwardRule, 'id' | 'protocol' | 'host_port' | 'target_port' | 'console_role'> & {
    host?: string;
    port?: number;
    target_ip?: string;
  };
  type ConsoleDetails = { host?: string; port_forwards?: RunningForward[] };

  let fields: Array<{ label: string; value: string }> | null = null;

  $: forwardedOn = node.assigned_host_name?.trim() || node.assigned_host_id || 'its host';

  onMount(async () => {
    try {
      const details = await apiGetData<ConsoleDetails>(
        `/labs/${labId}/nodes/${node.id}/console`,
        { suppressToast: true, retry: 0 }
      );
      const forwards = details.port_forwards ?? [];
      // A relayed forward listens on the controller; the others on the host
      // the node itself runs on, which for a local node is this server.
      const relayed = forwards.some((forward) => forward.port);
      fields = [
        ...(forwards.length
          ? [{ label: 'Forward host', value: relayed ? String(details.host) : window.location.hostname }]
          : []),
        ...forwards.map((forward) => ({
          label: `${forward.protocol.toUpperCase()} ${forward.host_port}`,
          value: `${forwardTarget(forward)}${forward.console_role ? `, ${forward.console_role} console` : ''}${
            relayed && !forward.port ? ` on ${forwardedOn}` : ''
          }`,
        })),
      ];
    } catch {
      fields = [{ label: 'Port forwards', value: 'unavailable' }];
    }
  });
</script>

{#if fields && fields.length > 0}
  <div class="mt-3 border-t border-gray-700 pt-3">
    <InfoFields {fields} />
  </div>
{/if}
