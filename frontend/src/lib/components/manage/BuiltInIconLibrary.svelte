<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Built-in icon library (#431): every bundled SVG icon, drawn exactly as the
  canvas draws it under the active theme (palette, accent, style and colors),
  with the templates that use it by default and the trademark notice.
-->
<script lang="ts">
  import NodeGlyphIcon from '$lib/components/NodeGlyphIcon.svelte';
  import {
    LIBRARY_ICONS,
    LIBRARY_ICON_IDS,
    LIBRARY_TRADEMARK_NOTICE,
    TEMPLATE_LIBRARY_ICONS,
    type LibraryIcon
  } from '$lib/icons/library';
  import { appearance } from '$lib/stores/appearance';

  /** Shared with the page's search box. */
  export let search = '';

  const templatesByIcon = new Map<string, string[]>();
  for (const [templateKey, id] of Object.entries(TEMPLATE_LIBRARY_ICONS)) {
    templatesByIcon.set(id, [...(templatesByIcon.get(id) ?? []), templateKey.slice(templateKey.indexOf(':') + 1)]);
  }

  const SECTIONS: { category: LibraryIcon['category']; title: string }[] = [
    { category: 'vendor', title: 'Vendor and OS icons' },
    { category: 'generic', title: 'Device icons' }
  ];

  $: theme = $appearance.effectiveTheme;
  $: needle = search.trim().toLowerCase();
  $: visible = LIBRARY_ICON_IDS.map((id) => LIBRARY_ICONS[id]).filter(
    (icon) =>
      !needle ||
      icon.label.toLowerCase().includes(needle) ||
      icon.id.includes(needle) ||
      (templatesByIcon.get(icon.id) ?? []).some((key) => key.toLowerCase().includes(needle))
  );

  function usedBy(icon: LibraryIcon): string {
    const templates = templatesByIcon.get(icon.id);
    return templates ? `Default for: ${templates.join(', ')}` : 'Fallback for templates of this category';
  }
</script>

<section
  class="rounded-2xl border border-gray-800 bg-gray-900/95 px-5 py-4"
  aria-labelledby="builtin-icons-title"
  data-testid="builtin-icons"
>
  <div class="flex flex-wrap items-baseline justify-between gap-2">
    <h2 id="builtin-icons-title" class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Built-in library</h2>
    <p class="text-[11px] text-gray-500">
      Shown in the active theme. Change the pack, style and colors under Profile → Appearance.
    </p>
  </div>

  {#if visible.length === 0}
    <p class="mt-3 text-[12px] text-gray-500" data-testid="builtin-icons-empty">No built-in icons match “{search}”.</p>
  {/if}

  {#each SECTIONS as section (section.category)}
    {@const icons = visible.filter((icon) => icon.category === section.category)}
    {#if icons.length > 0}
      <h3 class="mt-4 text-[11px] font-medium text-gray-400">{section.title}</h3>
      <ul class="mt-2 grid grid-cols-[repeat(auto-fill,minmax(7.5rem,1fr))] gap-2">
        {#each icons as icon (icon.id)}
          <li
            class="flex flex-col items-center gap-1.5 rounded-lg border border-[var(--card-canvas-border)] bg-[var(--card-canvas-bg)] px-2 py-2.5"
            title={usedBy(icon)}
            data-testid="builtin-icon-{icon.id}"
          >
            <span class="flex h-11 w-11 items-center justify-center rounded-lg bg-[var(--card-canvas-icon-bg)]">
              <NodeGlyphIcon
                glyph={icon.id}
                libraryClass="h-9 w-9"
                iconStyle={theme.iconStyle}
                iconColors={theme.iconColors}
                labelled
              />
            </span>
            <span class="w-full truncate text-center text-[11px] text-[var(--card-canvas-name-fg)]">{icon.label}</span>
          </li>
        {/each}
      </ul>
    {/if}
  {/each}

  <p class="mt-4 text-[11px] leading-relaxed text-gray-500" data-testid="builtin-icons-trademarks">
    {LIBRARY_TRADEMARK_NOTICE} Vendor marks are adapted from Simple Icons (CC0 1.0).
  </p>
</section>
