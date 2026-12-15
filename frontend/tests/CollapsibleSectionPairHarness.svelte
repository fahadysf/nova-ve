<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import CollapsibleSection from '$lib/components/canvas/CollapsibleSection.svelte';

  // One object for every section, the way NodeConfigModal keeps them (#725).
  let sectionOpen = { advanced: false, details: false };
</script>

<CollapsibleSection title="Advanced" bind:open={sectionOpen.advanced} testId="advanced">
  <input aria-label="Delay" />
</CollapsibleSection>
<CollapsibleSection title="Details" bind:open={sectionOpen.details} testId="details">
  <input aria-label="Computed command" />
</CollapsibleSection>
<!-- Stands in for an async auto-open that expands one section by itself. -->
<button on:click={() => (sectionOpen.advanced = true)}>Expand Advanced</button>
<output data-testid="parent-open">{sectionOpen.advanced ? 'advanced ' : ''}{sectionOpen.details ? 'details' : ''}</output>
