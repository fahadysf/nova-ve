<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { onMount } from 'svelte';
  import { apiGetData } from '$lib/api';
  import type { NodeData } from '$lib/types';

  export let labId: string;
  export let nodeId: number;
  export let active = true;

  const REFRESH_MS = 10_000;
  let responding = false;

  onMount(() => {
    let closed = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    async function refresh() {
      if (active) {
        try {
          const node = await apiGetData<Pick<NodeData, 'qemu_guest_agent_running'>>(
            `/labs/${labId}/nodes/${nodeId}`,
            { suppressToast: true, retry: 0 }
          );
          if (!closed) responding = node.qemu_guest_agent_running === true;
        } catch {
          if (!closed) responding = false;
        }
      } else {
        responding = false;
      }
      if (!closed) timer = setTimeout(refresh, REFRESH_MS);
    }

    void refresh();
    return () => {
      closed = true;
      clearTimeout(timer);
    };
  });
</script>

{#if responding}
  <div class="mb-2">
    <span class="inline-flex rounded-full bg-emerald-500/20 px-2 py-0.5 text-[10px] font-medium text-[color:var(--fg-on-success-soft)]">
      QEMU guest agent responding
    </span>
  </div>
{/if}
