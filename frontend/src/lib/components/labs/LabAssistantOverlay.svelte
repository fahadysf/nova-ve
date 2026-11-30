<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Canvas preview of a lab assistant plan (#438), drawn in the canvas' own
  coordinates and riding the viewport store of the surrounding
  ``SvelteFlowProvider``, so panning and zooming the lab moves the preview
  with it.

  * a plan for a *new* lab is drawn as dashed ghosts beside the lab on screen,
    never on top of it;
  * a plan that moves existing objects draws each one where it would go, with
    a trail from where it is now;
  * a plan that edits the open lab draws additions, renames and removals in
    place. Removals are red and crossed out, and each ghost also says in words
    what happens to it.

  Purely visual: it ignores the pointer and is hidden from assistive
  technology, because the panel's text diff is the accessible form of the same
  review.
-->
<script lang="ts">
  import { tick } from 'svelte';
  import { useSvelteFlow } from '@xyflow/svelte';
  import {
    ASSISTANT_NETWORK_SIZE,
    ASSISTANT_NODE_HEIGHT,
    ASSISTANT_NODE_WIDTH,
    planOverlayGeometry,
    planOverlayOrigin,
    type AssistantPlan,
    type OverlayBox
  } from '$lib/services/labAssistant';

  export let plan: AssistantPlan;
  /** What the canvas shows now, so a new lab is drawn beside it. */
  export let currentNodes: OverlayBox[] = [];
  export let currentNetworks: OverlayBox[] = [];

  const { viewport, fitBounds } = useSvelteFlow();

  $: origin = planOverlayOrigin(plan, currentNodes, currentNetworks);
  $: geometry = planOverlayGeometry(plan, origin);
  // Line weights and text stay the same size on screen at every zoom level.
  $: zoom = $viewport.zoom || 1;
  $: stroke = 1.5 / zoom;

  const nodeTone = {
    add: 'fill-gray-900/90 stroke-blue-400',
    rename: 'fill-gray-900/90 stroke-amber-300',
    remove: 'fill-red-950/80 stroke-red-400'
  };
  const networkTone = {
    add: 'fill-blue-500/15 stroke-blue-400',
    rename: 'fill-amber-500/15 stroke-amber-300',
    remove: 'fill-red-500/15 stroke-red-400'
  };

  /** Bring the proposed changes into view. */
  export async function focus(): Promise<boolean> {
    await tick();
    const { bounds } = geometry;
    return fitBounds(
      { x: bounds.x - 40, y: bounds.y - 64, width: bounds.width + 80, height: bounds.height + 104 },
      { padding: 0.2, duration: 250 }
    );
  }
</script>

<div class="pointer-events-none absolute inset-0 z-[7]" aria-hidden="true" data-testid="lab-assistant-overlay">
  <svg class="h-full w-full" xmlns="http://www.w3.org/2000/svg" data-testid="lab-assistant-overlay-svg">
    <g transform={`translate(${$viewport.x}, ${$viewport.y}) scale(${$viewport.zoom})`}>
      <rect
        x={geometry.bounds.x - 16}
        y={geometry.bounds.y - 44}
        width={geometry.bounds.width + 32}
        height={geometry.bounds.height + 60}
        rx={8 / zoom}
        class="fill-blue-500/5 stroke-blue-400/80"
        stroke-dasharray={`6 ${4 / zoom}`}
        stroke-width={stroke}
      />
      <text
        x={geometry.bounds.x}
        y={geometry.bounds.y - 24}
        font-size={13 / zoom}
        font-weight="600"
        class="fill-blue-200"
        data-testid="lab-assistant-overlay-title"
      >{geometry.title}</text>

      {#each geometry.trails as trail (trail.id)}
        <line
          x1={trail.x1}
          y1={trail.y1}
          x2={trail.x2}
          y2={trail.y2}
          class="stroke-amber-300/80"
          stroke-dasharray={`3 ${3 / zoom}`}
          stroke-width={stroke}
          data-testid="lab-assistant-overlay-trail"
        ><title>{trail.label}</title></line>
      {/each}

      {#each geometry.links as link (link.id)}
        <line
          x1={link.x1}
          y1={link.y1}
          x2={link.x2}
          y2={link.y2}
          class={link.tone === 'remove' ? 'stroke-red-400' : 'stroke-blue-300/80'}
          stroke-dasharray={`5 ${4 / zoom}`}
          stroke-width={link.tone === 'remove' ? stroke * 2 : stroke}
          data-testid="lab-assistant-overlay-link"
          data-tone={link.tone ?? 'add'}
        ><title>{link.label}</title></line>
      {/each}

      {#each geometry.items as item (item.key)}
        {#if item.kind === 'network'}
          <g transform={`translate(${item.x}, ${item.y})`} data-testid="lab-assistant-overlay-network" data-tone={item.tone ?? 'add'}>
            <rect
              width={ASSISTANT_NETWORK_SIZE}
              height={ASSISTANT_NETWORK_SIZE}
              rx={12 / zoom}
              class={networkTone[item.tone ?? 'add']}
              stroke-dasharray={`5 ${4 / zoom}`}
              stroke-width={stroke}
            />
            {#if item.tone === 'remove'}
              <line x1="0" y1="0" x2={ASSISTANT_NETWORK_SIZE} y2={ASSISTANT_NETWORK_SIZE} class="stroke-red-400" stroke-width={stroke} />
            {/if}
            <text
              x={ASSISTANT_NETWORK_SIZE / 2}
              y={ASSISTANT_NETWORK_SIZE + 12 / zoom}
              text-anchor="middle"
              font-size={10 / zoom}
              class="fill-blue-100"
            >{item.title}</text>
          </g>
        {:else}
          <g transform={`translate(${item.x}, ${item.y})`} data-testid="lab-assistant-overlay-node" data-tone={item.tone ?? 'add'}>
            <rect
              width={ASSISTANT_NODE_WIDTH}
              height={ASSISTANT_NODE_HEIGHT}
              rx={8 / zoom}
              class={nodeTone[item.tone ?? 'add']}
              stroke-dasharray={`5 ${4 / zoom}`}
              stroke-width={stroke}
            />
            {#if item.tone === 'remove'}
              <line x1="0" y1="0" x2={ASSISTANT_NODE_WIDTH} y2={ASSISTANT_NODE_HEIGHT} class="stroke-red-400" stroke-width={stroke} />
            {/if}
            <text x={12} y={24} font-size={12 / zoom} font-weight="600" class="fill-gray-100">{item.title}</text>
            {#if item.detail}
              <text x={12} y={42} font-size={10 / zoom} class="fill-gray-400">{item.detail}</text>
            {/if}
          </g>
        {/if}
      {/each}
    </g>
  </svg>
</div>
