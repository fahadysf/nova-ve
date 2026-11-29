<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!-- Test harness: the canvas' snippet entry points (#429) as a text log. -->
<script lang="ts">
  import TopologyCanvas from '$lib/components/canvas/TopologyCanvas.svelte';
  import type { NodeData } from '$lib/types';

  export let labId = 'lab-snippets';

  let events = '';

  function record(kind: string, detail: { node?: NodeData | null; mode?: 'primary' | 'second' }) {
    const line = `${kind} ${detail.node?.id ?? '-'} ${detail.mode ?? ''}`.trim();
    events = events ? `${events}\n${line}` : line;
  }
</script>

<TopologyCanvas
  {labId}
  on:snippets={(event) => record('snippets', event.detail)}
  on:run-snippet={(event) => record('run-snippet', event.detail)}
/>
<output data-testid="snippet-events">{events}</output>
