<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Built-in node artwork (#421, #431): a lucide line glyph, or an icon from the
  bundled SVG library rendered inline so the theme tokens recolor it. Library
  markup comes only from src/lib/icons/library.ts constants.
-->
<script module lang="ts">
  let instances = 0;
</script>

<script lang="ts">
  import { Server } from 'lucide-svelte';
  import { LIBRARY_ICONS, libraryIconSvg, type NodeIconColors, type NodeIconStyle } from '$lib/icons/library';
  import { NODE_GLYPHS, isLibraryGlyph, isLucideGlyph, type NodeGlyph } from '$lib/services/nodeIcons';

  export let glyph: NodeGlyph | null | undefined;
  /** Classes for a lucide glyph (and for a library icon unless ``libraryClass`` is set). */
  let className = '';
  export { className as class };
  /** Library icons are filled artwork with a badge; they usually want a larger box. */
  export let libraryClass: string | null = null;
  export let iconStyle: NodeIconStyle | null | undefined = 'flat';
  export let iconColors: NodeIconColors | null | undefined = 'theme';
  /** Name the artwork for assistive tech; node cards label the node instead. */
  export let labelled = false;

  const uid = `nvi-${++instances}`;

  $: library = isLibraryGlyph(glyph) ? LIBRARY_ICONS[glyph] : null;
  $: lucide = isLucideGlyph(glyph) ? NODE_GLYPHS[glyph] : Server;
  $: markup = library
    ? libraryIconSvg(library, { style: iconStyle ?? 'flat', colors: iconColors ?? 'theme', uid })
    : '';
</script>

{#if library}
  <span
    class="inline-flex shrink-0 {libraryClass ?? className}"
    data-testid="library-icon"
    data-library-icon={library.id}
    role={labelled ? 'img' : undefined}
    aria-label={labelled ? library.label : undefined}
    aria-hidden={labelled ? undefined : 'true'}
  >
    <!-- eslint-disable-next-line svelte/no-at-html-tags -- bundled constant markup only -->
    {@html markup}
  </span>
{:else}
  <svelte:component this={lucide} class={className} />
{/if}
