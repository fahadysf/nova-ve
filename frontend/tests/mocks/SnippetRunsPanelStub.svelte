<!--
  Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
  SPDX-License-Identifier: Apache-2.0

  Test double for SnippetRunsPanel in lab-editor page tests: shows the props
  the page wired through, and can be closed like the real dialog.
-->
<script lang="ts">
  export let labId: string;
  export let labName: string;
  export let nodeId: number | null = null;
  export let nodeName: string | undefined = undefined;
  export let onClose: () => void;
  export let initialRunId: string | null = null;
</script>

<div
  data-testid="snippet-runs-panel-stub"
  data-lab-id={labId}
  data-lab-name={labName}
  data-node-id={nodeId ?? ''}
  data-node-name={nodeName ?? ''}
  data-run-id={initialRunId ?? ''}
>
  <button type="button" data-testid="snippet-runs-panel-stub-close" on:click={onClose}>Close history</button>
</div>
