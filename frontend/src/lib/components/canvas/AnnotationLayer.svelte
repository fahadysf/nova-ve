<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { ViewportPortal } from '@xyflow/svelte';
  import type { LabAnnotation } from '$lib/types';

  // #438: read-only notes in canvas coordinates. The text is always rendered
  // as text, never as markup, and the layer takes no pointer events.
  export let notes: LabAnnotation[] = [];
</script>

{#if notes.length}
  <ViewportPortal>
    {#each notes as note (note.id)}
      <div
        class="canvas-annotation"
        data-testid="canvas-annotation"
        style="left: {note.left}px; top: {note.top}px;"
      >{note.text}</div>
    {/each}
  </ViewportPortal>
{/if}

<style>
  .canvas-annotation {
    position: absolute;
    width: max-content;
    max-width: 24rem;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    font-size: 12px;
    line-height: 1.4;
    color: var(--card-canvas-sub-fg);
    pointer-events: none;
  }
</style>
