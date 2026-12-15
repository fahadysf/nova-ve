<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  #721 — one titled disclosure for a group of form fields. Native <details>
  keeps the header keyboard-operable and leaves the content in the DOM while
  collapsed, so form submission never depends on the open state. The parent
  owns `open` through bind:open, which lets a modal restore its defaults when
  it reopens or expand a section that needs attention.
-->
<script lang="ts">
  import { ChevronRight } from 'lucide-svelte';

  export let title: string;
  export let open = false;
  /** Short live status shown after the title: a count, a licence state. */
  export let hint = '';
  /** What the section holds. Shown only while collapsed. */
  export let description = '';
  /** The section holds an error or warning the user has to see. */
  export let attention = false;
  export let testId = '';

  let element: HTMLDetailsElement;

  /**
   * #725 — a click sets `open` here instead of leaving the toggle to the
   * browser. `toggle` is delivered as a queued task, and until it arrives the
   * element is ahead of `open`; a flush in that window, say an auto-open of
   * another section, writes the stale `open` back and undoes the click.
   *
   * preventDefault carries as much weight: left to the browser, the toggle
   * would run as the click's default action after the flush has written the
   * new state, and the two would cancel out, so every click would do nothing.
   * No jsdom test notices its removal; jsdom runs the default action inside
   * the dispatch, before the flush.
   */
  function toggleOpen(event: MouseEvent) {
    event.preventDefault();
    open = !element.open;
  }
</script>

<details
  class="group rounded-2xl border border-slate-800 bg-slate-900/40"
  bind:this={element}
  bind:open
  data-testid={testId || undefined}
>
  <!-- list-none plus a flex display drops the native marker in Gecko and Blink. -->
  <summary
    class="flex cursor-pointer list-none items-center gap-2 px-4 py-3 text-[11px] font-medium uppercase tracking-[0.06em] text-slate-300 transition-colors hover:text-slate-100 focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-[color:var(--accent-ring)]"
    on:click={toggleOpen}
  >
    <ChevronRight
      class="h-3.5 w-3.5 shrink-0 text-slate-500 transition-transform duration-150 motion-reduce:transition-none group-open:rotate-90"
      aria-hidden="true"
    />
    <span class="shrink-0">{title}</span>
    {#if hint}
      <span class="min-w-0 truncate text-[11px] font-normal normal-case tracking-normal text-slate-500">{hint}</span>
    {/if}
    {#if attention}
      <span class="h-1.5 w-1.5 shrink-0 rounded-full bg-amber-400" role="img" aria-label="Needs attention"></span>
    {/if}
    {#if description}
      <span class="ml-auto hidden min-w-0 truncate text-[11px] font-normal normal-case tracking-normal text-slate-500 group-open:hidden sm:inline">{description}</span>
    {/if}
  </summary>
  <div class="px-4 pb-4">
    <slot />
  </div>
</details>

<style>
  /* WebKit keeps drawing its triangle unless it is removed explicitly. */
  summary::-webkit-details-marker {
    display: none;
  }
</style>
