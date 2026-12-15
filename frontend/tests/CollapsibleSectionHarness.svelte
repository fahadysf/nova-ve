<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import CollapsibleSection from '$lib/components/canvas/CollapsibleSection.svelte';

  export let open = false;
  export let hint = '';
  export let description = '';
  export let attention = false;
</script>

<CollapsibleSection title="Advanced" bind:open {hint} {description} {attention} testId="section">
  <input aria-label="Delay" />
</CollapsibleSection>
<output data-testid="parent-open">{String(open)}</output>
