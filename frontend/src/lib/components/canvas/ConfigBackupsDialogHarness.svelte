<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!-- Test harness: owns the dialog's open state so a close event unmounts it,
     mirroring how TopologyCanvas mounts the dialog. -->
<script lang="ts">
  import ConfigBackupsDialog from './ConfigBackupsDialog.svelte';

  export let labId: string;
  export let nodeId: number;
  export let nodeName: string;
  export let nodeStopped: boolean;

  let open = true;
  let closeCount = 0;

  function handleClose() {
    closeCount += 1;
    open = false;
  }
</script>

{#if open}
  <ConfigBackupsDialog {labId} {nodeId} {nodeName} {nodeStopped} on:close={handleClose} />
{/if}
<output data-testid="close-count">{closeCount}</output>
