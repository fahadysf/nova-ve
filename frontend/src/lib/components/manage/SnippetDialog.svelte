<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Create, edit or view one snippet definition (#429). A definition is plain
  YAML. The server validates the whole schema before it replaces anything,
  so the editor only checks that there is something to save and that it fits
  the size limit; everything else comes back as an inline message. Built-in
  definitions open read-only.
-->
<script lang="ts">
  import { createEventDispatcher, onMount } from 'svelte';
  import { X } from 'lucide-svelte';
  import { describeSnippetConsole, NEW_SNIPPET_YAML, snippetYamlProblem } from '$lib/services/snippetLibrary';
  import type { SnippetLibraryDetail } from '$lib/types';

  const dispatch = createEventDispatcher<{
    /** The YAML to create or replace the definition with. */
    save: string;
    close: void;
  }>();

  /** Definition to edit or view; null starts a new custom definition. */
  export let snippet: SnippetLibraryDetail | null;
  /** Largest definition the server accepts, for a local size check before saving. */
  export let maxBytes: number | null = null;
  export let saving = false;
  export let saveError = '';

  const control = 'mt-1 block w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 text-sm text-gray-100 focus:border-blue-500 focus:outline-none disabled:opacity-60';

  let yaml = snippet ? snippet.yaml : NEW_SNIPPET_YAML;
  let problem = '';
  let dialog: HTMLDivElement;
  let editor: HTMLTextAreaElement;

  $: readOnly = snippet !== null && snippet.read_only;
  $: title = snippet === null ? 'New snippet' : readOnly ? 'View snippet' : 'Edit snippet';
  $: images = snippet && snippet.images ? snippet.images.join(', ') : 'Any image';

  onMount(() => {
    const opener = document.activeElement;
    // The YAML is the content: focus it in the viewer too, where it stays
    // selectable and scrolls with the keyboard.
    editor.focus();
    return () => {
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
  });

  function handleDialogKey(event: KeyboardEvent) {
    if (event.key === 'Escape' && !saving) {
      event.preventDefault();
      dispatch('close');
    }
    if (event.key !== 'Tab') return;

    const controls = dialog.querySelectorAll<HTMLElement>(
      'button:enabled, input:enabled, select:enabled, textarea:enabled'
    );
    const first = controls[0];
    const last = controls[controls.length - 1];
    const active = document.activeElement;
    if (!first || active === dialog || (event.shiftKey ? active === first : active === last)) {
      event.preventDefault();
      (event.shiftKey ? last : first)?.focus();
    }
  }

  function submit() {
    if (saving || readOnly) return;
    problem = snippetYamlProblem(yaml, maxBytes);
    if (problem) return;
    dispatch('save', yaml);
  }
</script>

<div class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-3 sm:p-6" role="presentation" data-testid="snippet-dialog">
  <div
    class="flex max-h-full w-full max-w-3xl flex-col rounded-2xl border border-gray-800 bg-gray-900 shadow-2xl"
    role="dialog"
    aria-modal="true"
    aria-labelledby="snippet-dialog-title"
    tabindex="-1"
    bind:this={dialog}
    on:keydown={handleDialogKey}
  >
    <header class="flex shrink-0 items-center justify-between border-b border-gray-800 px-5 py-3">
      <h2 id="snippet-dialog-title" class="text-sm font-semibold text-gray-100">
        {title}{#if snippet}{' '}<span class="font-mono text-blue-300">{snippet.id}</span>{/if}
      </h2>
      <button
        type="button"
        class="rounded-md p-1 text-gray-400 transition hover:bg-gray-800 hover:text-gray-200 disabled:opacity-50"
        on:click={() => dispatch('close')}
        disabled={saving}
        aria-label="Close"
        data-testid="snippet-dialog-close"
      >
        <X class="h-4 w-4" />
      </button>
    </header>

    <form class="flex min-h-0 flex-1 flex-col" on:submit|preventDefault={submit}>
      <div class="min-h-0 flex-1 space-y-4 overflow-y-auto px-5 py-4">
        {#if snippet}
          <dl class="grid gap-x-6 gap-y-2 text-xs sm:grid-cols-2" data-testid="snippet-dialog-summary">
            <div class="flex gap-2"><dt class="shrink-0 text-gray-500">Name</dt><dd class="min-w-0 truncate text-gray-200">{snippet.name}</dd></div>
            <div class="flex gap-2"><dt class="shrink-0 text-gray-500">Console</dt><dd class="text-gray-200">{describeSnippetConsole(snippet.console)}</dd></div>
            <div class="flex gap-2"><dt class="shrink-0 text-gray-500">Images</dt><dd class="min-w-0 break-words text-gray-200">{images}</dd></div>
            <div class="flex gap-2"><dt class="shrink-0 text-gray-500">Revision</dt><dd class="font-mono text-gray-200" data-testid="snippet-dialog-revision">{snippet.revision}</dd></div>
            <div class="flex gap-2"><dt class="shrink-0 text-gray-500">Variables</dt><dd class="min-w-0 break-words font-mono text-gray-200">{snippet.variables.length ? snippet.variables.map((variable) => variable.name).join(', ') : '—'}</dd></div>
            <div class="flex gap-2"><dt class="shrink-0 text-gray-500">Captures</dt><dd class="min-w-0 break-words font-mono text-gray-200">{snippet.captures.length ? snippet.captures.join(', ') : '—'}</dd></div>
            <div class="flex gap-2 sm:col-span-2">
              <dt class="shrink-0 text-gray-500">Steps</dt>
              <dd class="min-w-0 text-gray-200">{snippet.step_count}{#if snippet.used_by.length}{' · '}allowed by {snippet.used_by.map((ref) => ref.name).join(', ')}{/if}</dd>
            </div>
          </dl>
        {/if}

        <div>
          <label for="snippet-dialog-yaml" class="text-xs text-gray-300">Definition (YAML)</label>
          <textarea
            id="snippet-dialog-yaml"
            class={control + ' resize-y font-mono'}
            bind:this={editor}
            bind:value={yaml}
            rows="16"
            spellcheck={false}
            readonly={readOnly}
            disabled={saving}
            aria-invalid={Boolean(problem)}
            aria-describedby="snippet-yaml-help"
            data-testid="snippet-dialog-yaml"
          ></textarea>
        </div>
        {#if problem}
          <p class="text-xs text-red-300" role="alert" data-testid="snippet-dialog-problem">{problem}</p>
        {/if}
        <p id="snippet-yaml-help" class="text-xs leading-relaxed text-gray-400" data-testid="snippet-dialog-help">
          {#if readOnly}
            Built-in snippets are read-only. Export this definition to base a custom snippet on it.
          {:else}
            The <code>id</code> sets the file name and what templates allow. Commands may use
            <code>{'{{name}}'}</code> placeholders for declared variables only. Never include login or enable
            secrets: definitions, inputs and captured output are stored as configuration data.
          {/if}
        </p>
        {#if saveError}
          <p class="text-sm text-red-300" role="alert" data-testid="snippet-dialog-error">{saveError}</p>
        {/if}
      </div>

      <footer class="flex shrink-0 justify-end gap-2 border-t border-gray-800 px-5 py-3">
        <button
          type="button"
          class="rounded-lg border border-gray-700 px-4 py-2 text-xs text-gray-300 transition hover:bg-gray-800 disabled:opacity-50"
          disabled={saving}
          on:click={() => dispatch('close')}
          data-testid="snippet-dialog-cancel"
        >Cancel</button>
        {#if !readOnly}
          <button
            type="submit"
            class="rounded-lg bg-[var(--primary-action)] px-4 py-2 text-xs font-medium text-white transition hover:bg-[var(--primary-action-hover)] disabled:opacity-50"
            disabled={saving}
            data-testid="snippet-dialog-save"
          >
            {saving ? 'Saving…' : snippet === null ? 'Create snippet' : 'Save snippet'}
          </button>
        {/if}
      </footer>
    </form>
  </div>
</div>
