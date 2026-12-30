<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { ViewportPortal } from '@xyflow/svelte';
  import type { AlignmentGuides } from '$lib/services/alignmentGuides';

  export let guides: AlignmentGuides;
</script>

<ViewportPortal>
  <svg
    aria-hidden="true"
    data-testid="canvas-alignment-guides"
    class="pointer-events-none absolute left-0 top-0 overflow-visible"
    width="1"
    height="1"
    stroke="var(--accent-ring)"
    stroke-width="1"
  >
    {#each guides.xLines as line}
      <line x1={line.coordinate} x2={line.coordinate} y1={line.start} y2={line.end}
        vector-effect="non-scaling-stroke" data-guide-axis="x" />
    {/each}
    {#each guides.yLines as line}
      <line x1={line.start} x2={line.end} y1={line.coordinate} y2={line.coordinate}
        vector-effect="non-scaling-stroke" data-guide-axis="y" />
    {/each}
  </svg>
</ViewportPortal>
