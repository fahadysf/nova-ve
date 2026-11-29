<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Quick appearance toggle (#430): a slider-style switch that flips between
  the Dark and Light presets in one click. It shares the appearance store
  with the profile editor (#421), so activation, persistence and cross-tab
  sync behave exactly like picking a theme there. Mounted at the bottom of
  the app navigation and in the top-right corner of the login page.
-->
<script lang="ts">
  import { Moon, Sun } from 'lucide-svelte';
  import { appearance } from '$lib/stores/appearance';

  /** True while the effective theme is the Light palette. */
  $: light = $appearance.effectiveTheme.appearance === 'light';

  /** Flip to the opposite built-in preset; persistence follows the store. */
  function toggle() {
    appearance.activate(light ? 'dark' : 'light');
  }
</script>

<button
  type="button"
  role="switch"
  aria-checked={light}
  aria-label={light ? 'Switch to dark theme' : 'Switch to light theme'}
  title={light ? 'Switch to dark theme' : 'Switch to light theme'}
  data-testid="theme-toggle"
  class="relative inline-flex h-6 w-[52px] shrink-0 cursor-pointer items-center rounded-full border border-gray-700 bg-gray-800 transition-colors hover:border-gray-500 focus:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent-ring)]"
  on:click={toggle}
>
  <!-- Track hints: the mode you would switch to stays visible; the knob
       carries the active one and slides over its side of the track. -->
  <Sun class="absolute left-[4px] h-3.5 w-3.5 text-amber-300" aria-hidden="true" />
  <Moon class="absolute right-[4px] h-3.5 w-3.5 text-blue-200" aria-hidden="true" />
  <span
    class="absolute left-[2px] top-[2px] z-10 flex h-[18px] w-[18px] items-center justify-center rounded-full bg-[var(--primary-action)] text-white shadow transition-transform duration-200"
    style="transform: translateX({light ? 0 : 30}px)"
  >
    {#if light}
      <Sun class="h-3 w-3" aria-hidden="true" />
    {:else}
      <Moon class="h-3 w-3" aria-hidden="true" />
    {/if}
  </span>
</button>
