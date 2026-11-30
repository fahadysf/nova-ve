<script lang="ts">
  // #473: renders LinkEdge with the canvas keyboard context so tests can
  // drive Enter / Shift+F10 on the edge's tab stop.
  import { setContext } from 'svelte';
  import LinkEdge from '$lib/components/canvas/LinkEdge.svelte';
  import { LINK_EDGE_KEYBOARD_CONTEXT, type LinkEdgeKeyboard } from '$lib/services/linkRuntime';

  export let keyboard: LinkEdgeKeyboard;
  export let id = 'pair:net10';
  export let data: Record<string, unknown> = {};

  setContext(LINK_EDGE_KEYBOARD_CONTEXT, keyboard);
</script>

<svg>
  <LinkEdge {id} sourceX={0} sourceY={0} targetX={100} targetY={0} {data} />
</svg>
