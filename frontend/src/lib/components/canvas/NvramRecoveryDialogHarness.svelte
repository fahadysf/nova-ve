<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!-- Test harness: owns the dialog's open state so a close event unmounts it,
     mirroring how TopologyCanvas mounts the dialog. Also records the typed
     `captured`/`restored` events the canvas uses to refresh node state. -->
<script lang="ts">
  import NvramRecoveryDialog from './NvramRecoveryDialog.svelte';

  export let labId: string;
  export let nodeId: number;
  export let nodeName: string;
  export let nodeStopped: boolean;

  let open = true;
  let closeCount = 0;
  let capturedCount = 0;
  let lastCapturedName = '';
  let restoredCount = 0;
  let lastRestoreOutcome = '';

  function handleClose() {
    closeCount += 1;
    open = false;
  }

  function handleCaptured(event: CustomEvent<{ nodeId: number; name: string }>) {
    capturedCount += 1;
    lastCapturedName = event.detail.name;
  }

  function handleRestored(event: CustomEvent<{ nodeId: number; outcome: string }>) {
    restoredCount += 1;
    lastRestoreOutcome = event.detail.outcome;
  }
</script>

{#if open}
  <NvramRecoveryDialog
    {labId}
    {nodeId}
    {nodeName}
    {nodeStopped}
    on:close={handleClose}
    on:captured={handleCaptured}
    on:restored={handleRestored}
  />
{/if}
<output data-testid="close-count">{closeCount}</output>
<output data-testid="captured-count">{capturedCount}</output>
<output data-testid="captured-name">{lastCapturedName}</output>
<output data-testid="restored-count">{restoredCount}</output>
<output data-testid="restored-outcome">{lastRestoreOutcome}</output>
