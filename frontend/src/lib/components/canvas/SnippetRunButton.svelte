<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!-- "Run snippet" action of a built-in Telnet console toolbar (#429), next to
     the record button. Opens the runner on this console. -->
<script lang="ts">
  import { SquareTerminal } from 'lucide-svelte';

  export let nodeName: string;
  export let onRun: () => void;
</script>

<button
  type="button"
  class="inline-flex items-center justify-center rounded-md border border-gray-700 bg-gray-950 px-1.5 py-[3px] text-gray-300 transition hover:border-blue-500 hover:text-white"
  aria-label={`Run snippet on ${nodeName}`}
  title="Run a console snippet on this console"
  data-testid="console-run-snippet"
  on:click={onRun}
  on:pointerdown={(event) => event.stopPropagation()}
>
  <SquareTerminal class="h-3.5 w-3.5" aria-hidden="true" />
</button>
