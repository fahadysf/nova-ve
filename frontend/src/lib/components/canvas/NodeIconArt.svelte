<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!-- Node artwork: the first icon source that loads, the theme glyph until then.
     Shared by the resting squircle and its copy in the details card. -->
<script lang="ts">
  import NodeGlyphIcon from '$lib/components/NodeGlyphIcon.svelte';
  import type { NodeIconColors, NodeIconStyle } from '$lib/icons/library';

  export let sources: string[] | undefined = undefined;
  export let glyph: string;
  export let iconStyle: NodeIconStyle | undefined = undefined;
  export let iconColors: NodeIconColors | undefined = undefined;

  let failedSources = new Set<string>();
  let loadedSource: string | undefined;
  $: source = sources?.find((candidate) => !failedSources.has(candidate));

  function onError(event: Event) {
    const failed = (event.currentTarget as HTMLImageElement).getAttribute('src');
    if (failed) failedSources = new Set([...failedSources, failed]);
  }
</script>

{#if source}
  {#key source}
    <img
      src={source}
      alt=""
      draggable="false"
      class="select-none object-contain"
      class:hidden={loadedSource !== source}
      on:load={() => (loadedSource = source)}
      on:error={onError}
    />
  {/key}
{/if}
{#if !source || loadedSource !== source}
  <NodeGlyphIcon {glyph} class="shrink-0" libraryClass="shrink-0" {iconStyle} {iconColors} />
{/if}
