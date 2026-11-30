<!--
  Copyright (c) 2026 Fahad Yousuf <fahadysuf@gmail.com>
  SPDX-License-Identifier: Apache-2.0

  Test double for TopologyCanvas in lab-editor page tests: renders a button
  that fires the canvas' `console` event with a node the test planted on
  globalThis, plus the instance surface the page touches.

  #429: two more buttons fire the snippet entry points the canvas dispatches
  (`run-snippet` with a node and console role, `snippets` with a node).
-->
<script lang="ts">
  import { createEventDispatcher } from 'svelte';

  export let labId: string = '';
  export let zenMode = false;
  export let consoleSelectorWindows: unknown = undefined;
  export let consoleMinimizedWindows: unknown = undefined;

  const dispatch = createEventDispatcher();

  type Holder = { __externalConsoleTestNode?: unknown; __snippetTestMode?: 'primary' | 'second' };
  const holder = () => globalThis as unknown as Holder;

  function fireConsole() {
    const h = holder() as Holder & { __externalConsoleTestMode?: 'primary' | 'second' };
    dispatch('console', {
      node: h.__externalConsoleTestNode,
      ...(h.__externalConsoleTestMode ? { mode: h.__externalConsoleTestMode } : {}),
    });
  }

  function fireRunSnippet() {
    dispatch('run-snippet', { node: holder().__externalConsoleTestNode, mode: holder().__snippetTestMode ?? 'primary' });
  }

  function fireSnippets() {
    dispatch('snippets', { node: holder().__externalConsoleTestNode ?? null });
  }

  export function pendingLayoutIds(): { nodeIds: Set<number>; networkIds: Set<number> } {
    return { nodeIds: new Set(), networkIds: new Set() };
  }
</script>

<div data-testid="topology-canvas-stub" data-zen-mode={zenMode}>
  <button type="button" data-testid="canvas-console-button" on:click={fireConsole}>
    Fire console
  </button>
  <button type="button" data-testid="canvas-run-snippet-button" on:click={fireRunSnippet}>
    Fire run snippet
  </button>
  <button type="button" data-testid="canvas-snippets-button" on:click={fireSnippets}>
    Fire snippets
  </button>
</div>
