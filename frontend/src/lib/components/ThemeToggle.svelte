<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Quick appearance toggle (#430): a slider-style switch that flips between
  the Dark and Light presets in one click. It shares the appearance store
  with the profile editor (#421), so activation, persistence and cross-tab
  sync behave exactly like picking a theme there. Mounted at the bottom of
  the app navigation, on the login page, and as a vertical pill docked to
  the lab canvas (#515).
-->
<script lang="ts">
  import { Moon, Sun } from 'lucide-svelte';
  import { appearance } from '$lib/stores/appearance';

  /** horizontal = side-by-side track; vertical = stacked track (#515). */
  export let orientation: 'horizontal' | 'vertical' = 'horizontal';

  /** pill = compact rounded-full slider (nav/login); canvas = matches canvas control rail. */
  export let variant: 'pill' | 'canvas' = 'pill';

  /** True while the effective theme is the Light palette. */
  $: light = $appearance.effectiveTheme.appearance === 'light';

  /** Flip to the opposite built-in preset; persistence follows the store. */
  function toggle() {
    appearance.activate(light ? 'dark' : 'light');
  }
</script>

{#if variant === 'canvas'}
  <button
    type="button"
    role="switch"
    aria-checked={light}
    aria-label={light ? 'Switch to dark theme' : 'Switch to light theme'}
    title={light ? 'Switch to dark theme' : 'Switch to light theme'}
    data-testid="theme-toggle"
    data-orientation={orientation}
    data-variant="canvas"
    class="inline-grid w-8 shrink-0 cursor-pointer grid-cols-1 grid-rows-[repeat(2,1.5rem)] place-items-center rounded-xl border border-gray-800 bg-gray-950/80 p-0.5 transition-colors hover:border-blue-500/40 focus:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent-ring)]"
    on:click={toggle}
  >
    <Sun class="col-start-1 row-start-1 h-3.5 w-3.5 text-amber-400" aria-hidden="true" />
    <Moon class="col-start-1 row-start-2 h-3.5 w-3.5 text-gray-400" aria-hidden="true" />
    <span
      class="z-10 col-start-1 row-start-1 flex h-6 w-full items-center justify-center rounded-lg bg-[var(--primary-action)] text-white shadow transition-transform duration-200"
      class:translate-y-full={!light}
    >
      {#if light}
        <Sun class="h-3.5 w-3.5" aria-hidden="true" />
      {:else}
        <Moon class="h-3.5 w-3.5" aria-hidden="true" />
      {/if}
    </span>
  </button>
{:else}
  <button
    type="button"
    role="switch"
    aria-checked={light}
    aria-label={light ? 'Switch to dark theme' : 'Switch to light theme'}
    title={light ? 'Switch to dark theme' : 'Switch to light theme'}
    data-testid="theme-toggle"
    data-orientation={orientation}
    class={`inline-grid shrink-0 cursor-pointer place-items-center rounded-full border border-gray-700 bg-gray-800 p-px transition-colors hover:border-gray-500 focus:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent-ring)] ${orientation === 'vertical' ? 'grid-cols-1 grid-rows-[repeat(2,1rem)]' : 'grid-cols-[repeat(2,1rem)]'}`}
    on:click={toggle}
  >
    <!-- Track hints: the mode you would switch to stays visible; the knob
         carries the active one and slides over its side of the track. -->
    <Sun class="col-start-1 row-start-1 h-3 w-3 text-amber-300" aria-hidden="true" />
    <Moon class={`h-3 w-3 text-blue-200 ${orientation === 'vertical' ? 'col-start-1 row-start-2' : 'col-start-2 row-start-1'}`} aria-hidden="true" />
    <span
      class="z-10 col-start-1 row-start-1 flex h-4 w-4 items-center justify-center rounded-full bg-[var(--primary-action)] text-white shadow transition-transform duration-200"
      class:translate-x-full={!light && orientation === 'horizontal'}
      class:translate-y-full={!light && orientation === 'vertical'}
    >
      {#if light}
        <Sun class="h-2.5 w-2.5" aria-hidden="true" />
      {:else}
        <Moon class="h-2.5 w-2.5" aria-hidden="true" />
      {/if}
    </span>
  </button>
{/if}
