<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Theme preview scene (#421). A miniature of the app — top bar, toolbar,
  list row with a running status, and three node cards — rendered inside a
  container that carries the previewed theme's ``data-theme``, so it shows
  Light while the page is Dark and vice-versa. Every colour comes from the
  semantic tokens, which the ``data-theme`` scope re-maps. The real
  CustomNode needs the SvelteFlow context, so the card is reproduced here.
-->
<script lang="ts">
  import { resolveNodeIcon } from '$lib/services/nodeIcons';
  import NodeGlyphIcon from '$lib/components/NodeGlyphIcon.svelte';
  import { accentStyle, canvasBackgroundStyle } from '$lib/services/themeAccent';
  import type { SavedTheme } from '$lib/stores/appearance';
  import { PREVIEW_NODES } from './themePreview';

  /** The theme being previewed (effectiveTheme: preview ?? active). */
  export let theme: SavedTheme;

  // No uploaded artwork in the scene: glyphs only.
  const NO_ASSETS = new Set<string>();
</script>

<div>
  <div class="text-[11px] uppercase tracking-[0.05em] text-[var(--fg-4)]">Preview</div>

  <!-- Decorative: the fake controls are hidden from assistive tech and the tab order.
       data-theme re-scopes the palette tokens; accentStyle re-scopes the accent
       tokens, which <html> may carry inline for a different theme. -->
  <div
    data-testid="theme-preview"
    data-theme={theme.appearance}
    style={[accentStyle(theme.accent, theme.appearance), canvasBackgroundStyle(theme.canvasBackground)]
      .filter(Boolean)
      .join('; ') || undefined}
    aria-hidden="true"
    class="mt-2 overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-app)] text-[var(--fg-1)]"
  >
    <!-- Mini top bar -->
    <div class="flex h-9 items-center gap-2.5 border-b border-[var(--border-subtle)] bg-[var(--surface-1)] px-3">
      <span class="h-4 w-4 rounded bg-[var(--accent)]"></span>
      <span class="h-2.5 w-14 rounded-full bg-[var(--border-default)]"></span>
      <span class="h-2.5 w-9 rounded-full bg-[var(--border-default)]"></span>
      <span class="ml-auto h-2.5 w-9 rounded-full bg-[var(--border-default)]"></span>
    </div>

    <div class="space-y-3 p-3">
      <!-- Toolbar: text input + primary button -->
      <div class="flex gap-2">
        <input
          type="text"
          tabindex="-1"
          placeholder="Search"
          class="min-w-0 flex-1 rounded-lg border border-[var(--border-default)] bg-[var(--surface-2)] px-2.5 py-1.5 text-[12px] text-[var(--fg-1)] placeholder:text-[var(--fg-4)]"
        />
        <!-- Primary action pair: both shades are the ones the accent ramp
             guarantees to carry white text (600 → 700 on hover), like the
             real primary buttons. -->
        <button
          type="button"
          tabindex="-1"
          data-testid="theme-preview-primary-action"
          class="shrink-0 rounded-lg bg-[var(--primary-action)] px-3.5 py-1.5 text-[12px] font-medium text-[var(--fg-on-accent)] transition-colors hover:bg-[var(--primary-action-hover)]"
        >
          Start
        </button>
      </div>

      <!-- List row with a running status -->
      <div
        class="flex items-center justify-between gap-3 rounded-lg border border-[var(--border-subtle)] bg-[var(--surface-2)] px-3 py-2"
      >
        <span class="flex min-w-0 items-center gap-2">
          <span class="h-2 w-2 shrink-0 rounded-full bg-[var(--status-running-dot)]"></span>
          <span class="truncate text-[12px] text-[var(--fg-1)]">lab-sw-01</span>
        </span>
        <span
          class="inline-flex shrink-0 items-center gap-1.5 rounded-full bg-[var(--status-running-bg)] px-2 py-0.5 text-[10px] font-medium uppercase tracking-[0.05em] text-[var(--status-running-fg)]"
        >
          Running
        </span>
      </div>

      <!-- Node cards on a canvas -->
      <div
        class="rounded-lg border border-[var(--border-subtle)] p-3"
        style="background-color: var(--bg-canvas); background-image: radial-gradient(var(--canvas-grid) 1px, transparent 1px); background-size: 16px 16px;"
      >
        <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
          {#each PREVIEW_NODES as node (node.type)}
            <div
              data-testid="theme-preview-node-{node.type}"
              class="flex min-w-0 items-center gap-2.5 rounded-lg border border-[var(--card-canvas-border)] bg-[var(--card-canvas-bg)] px-3 py-2"
            >
              <div
                class="flex h-11 w-11 shrink-0 items-center justify-center rounded-lg bg-[var(--card-canvas-icon-bg)] text-[var(--card-canvas-sub-fg)] {node.running
                  ? 'shadow-[0_0_0_2px_var(--status-running-dot)]'
                  : 'shadow-[0_0_0_2px_var(--status-stopped-dot)]'}"
              >
                <NodeGlyphIcon
                  glyph={resolveNodeIcon({
                    type: node.type,
                    templateKey: node.templateKey,
                    theme,
                    assets: NO_ASSETS
                  }).fallbackGlyph}
                  class="h-6 w-6"
                  libraryClass="h-9 w-9"
                  iconStyle={theme.iconStyle}
                  iconColors={theme.iconColors}
                />
              </div>
              <div class="flex min-w-0 flex-col justify-center leading-tight">
                <div class="flex items-center gap-1.5">
                  <span
                    class="h-2 w-2 shrink-0 rounded-full {node.running
                      ? 'bg-[var(--status-running-dot)]'
                      : 'bg-[var(--status-stopped-dot)]'}"
                  ></span>
                  <span class="truncate text-[13px] text-[var(--card-canvas-name-fg)]">{node.name}</span>
                </div>
                <div class="mt-0.5 truncate text-[11px] text-[var(--card-canvas-sub-fg)]">{node.sub}</div>
              </div>
            </div>
          {/each}
        </div>
      </div>
    </div>
  </div>
</div>
