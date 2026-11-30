<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->
<script lang="ts">
  import { SvelteFlowProvider } from '@xyflow/svelte';
  import LabAssistantOverlay from '$lib/components/labs/LabAssistantOverlay.svelte';
  import type { AssistantPlan, OverlayBox } from '$lib/services/labAssistant';

  export let plan: AssistantPlan;
  export let currentNodes: OverlayBox[] = [];
  export let currentNetworks: OverlayBox[] = [];
  export let overlay: LabAssistantOverlay;
</script>

<div class="relative" style="width: 800px; height: 600px;">
  <SvelteFlowProvider>
    <LabAssistantOverlay bind:this={overlay} {plan} {currentNodes} {currentNetworks} />
  </SvelteFlowProvider>
</div>
