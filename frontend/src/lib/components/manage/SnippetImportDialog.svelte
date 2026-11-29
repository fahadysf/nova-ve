<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Import snippet definitions (#429) from one YAML file: a single document
  or several separated by `---`. The server validates every document before
  it writes any of them — one bad definition rejects the whole file — and
  reports what it imported. An existing custom definition is replaced only
  when the administrator asks for it.
-->
<script lang="ts">
  import { createEventDispatcher, onMount } from 'svelte';
  import { X } from 'lucide-svelte';
  import { snippetImportProblem } from '$lib/services/snippetLibrary';

  const dispatch = createEventDispatcher<{
    import: { file: File; overwrite: boolean };
    close: void;
  }>();

  export let busy = false;
  export let error = '';
  /** Largest upload the server accepts (the per-definition limit). */
  export let maxBytes: number | null = null;

  const control = 'mt-1 block w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 text-sm text-gray-100 focus:border-blue-500 focus:outline-none disabled:opacity-60';

  let file: File | undefined;
  let overwrite = false;
  let dialog: HTMLDivElement;
  let fileInput: HTMLInputElement;

  $: problem = snippetImportProblem(file, maxBytes);
  $: valid = file !== undefined && !problem;

  onMount(() => {
    const opener = document.activeElement;
    fileInput.focus();
    return () => {
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
  });

  function handleDialogKey(event: KeyboardEvent) {
    if (event.key === 'Escape' && !busy) {
      event.preventDefault();
      dispatch('close');
    }
    if (event.key !== 'Tab') return;

    const controls = dialog.querySelectorAll<HTMLElement>('button:enabled, input:enabled');
    const first = controls[0];
    const last = controls[controls.length - 1];
    const active = document.activeElement;
    if (!first || active === dialog || (event.shiftKey ? active === first : active === last)) {
      event.preventDefault();
      (event.shiftKey ? last : first)?.focus();
    }
  }

  function onFileChange(event: Event) {
    file = (event.currentTarget as HTMLInputElement).files?.[0];
  }

  function submit() {
    if (busy || !file || problem) return;
    dispatch('import', { file, overwrite });
  }
</script>

<div class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-3 sm:p-6" role="presentation" data-testid="snippet-import-dialog">
  <div
    class="flex max-h-full w-full max-w-lg flex-col rounded-2xl border border-gray-800 bg-gray-900 shadow-2xl"
    role="dialog"
    aria-modal="true"
    aria-busy={busy}
    aria-labelledby="snippet-import-title"
    tabindex="-1"
    bind:this={dialog}
    on:keydown={handleDialogKey}
  >
    <header class="flex shrink-0 items-center justify-between border-b border-gray-800 px-5 py-3">
      <h2 id="snippet-import-title" class="text-sm font-semibold text-gray-100">Import snippet definitions</h2>
      <button
        type="button"
        class="rounded-md p-1 text-gray-400 transition hover:bg-gray-800 hover:text-gray-200 disabled:opacity-50"
        on:click={() => dispatch('close')}
        disabled={busy}
        aria-label="Close"
        data-testid="snippet-import-close"
      >
        <X class="h-4 w-4" />
      </button>
    </header>

    <form class="flex min-h-0 flex-1 flex-col" on:submit|preventDefault={submit}>
      <div class="space-y-3 overflow-y-auto px-5 py-4 text-xs text-gray-300">
        <label class="block">
          YAML file
          <input
            class={control}
            type="file"
            accept=".yml,.yaml"
            bind:this={fileInput}
            on:change={onFileChange}
            disabled={busy}
            aria-describedby="snippet-import-help"
            aria-invalid={Boolean(problem)}
            data-testid="snippet-import-file"
          />
        </label>
        <p id="snippet-import-help" class="text-gray-400">
          One definition, or several separated by <code>---</code>. Every definition is validated first:
          one invalid document rejects the whole file, and built-in ids are never replaced.
        </p>
        {#if problem}
          <p class="text-red-300" role="alert" data-testid="snippet-import-problem">{problem}</p>
        {/if}
        <label class="flex items-start gap-2">
          <input type="checkbox" class="mt-0.5 accent-blue-500" bind:checked={overwrite} disabled={busy} data-testid="snippet-import-overwrite" />
          <span>Replace existing custom definitions that have the same id</span>
        </label>
        {#if error}
          <p class="rounded-lg border border-red-800 bg-red-950/60 px-3 py-2 text-red-200" role="alert" data-testid="snippet-import-error">{error}</p>
        {/if}
      </div>
      <div class="flex shrink-0 justify-end gap-2 border-t border-gray-800 px-5 py-3">
        <button
          type="button"
          class="rounded-lg border border-gray-700 px-4 py-2 text-xs text-gray-300 transition hover:bg-gray-800 disabled:opacity-50"
          on:click={() => dispatch('close')}
          disabled={busy}
          data-testid="snippet-import-cancel"
        >Cancel</button>
        <button
          type="submit"
          class="rounded-lg bg-[var(--primary-action)] px-4 py-2 text-xs font-medium text-white transition hover:bg-[var(--primary-action-hover)] disabled:opacity-50"
          disabled={busy || !valid}
          data-testid="snippet-import-submit"
        >{busy ? 'Importing…' : 'Import'}</button>
      </div>
    </form>
  </div>
</div>
