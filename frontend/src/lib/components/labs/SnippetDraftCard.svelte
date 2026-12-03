<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  A console snippet the assistant drafted (#564). The server checked the YAML
  with the snippet parser; nothing was saved and nothing ran. An administrator
  saves it on purpose, through the library's own administrator-only route;
  everyone else can copy the YAML. Saving replaces a custom snippet with the
  same id, so the card looks first and asks before it replaces one.
-->
<script lang="ts">
  import { Copy, FileCode2, LoaderCircle, Save, TriangleAlert } from 'lucide-svelte';
  import { createSnippetWithMessage, listSnippetLibrary } from '$lib/services/consoleSnippets';
  import type { AssistantSnippetDraft } from '$lib/services/labAssistant';

  export let draft: AssistantSnippetDraft;
  export let isAdmin = false;

  const buttonClass =
    'inline-flex items-center gap-1 rounded-md border border-gray-700 px-2 py-1 text-[11px] text-gray-300 hover:border-blue-500 hover:text-white focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400 disabled:cursor-not-allowed disabled:opacity-40';

  let saving = false;
  let saved = '';
  let error = '';
  let copied = false;
  // Set once the library shows a custom snippet with this id: the next click is the confirmation.
  let replacing = false;

  async function save() {
    if (saving) return;
    saving = true;
    error = '';
    try {
      if (!replacing) {
        const library = await listSnippetLibrary();
        if (library.snippets.some((entry) => entry.id === draft.id && entry.source === 'custom')) {
          replacing = true;
          return;
        }
      }
      const result = await createSnippetWithMessage(draft.yaml);
      replacing = false;
      saved = result.message;
    } catch (failure) {
      error = failure instanceof Error && failure.message ? failure.message : 'The snippet could not be saved.';
    } finally {
      saving = false;
    }
  }

  async function copy() {
    error = '';
    try {
      await navigator.clipboard.writeText(draft.yaml);
      copied = true;
    } catch {
      error = 'Could not copy. Select the YAML above and copy it by hand.';
    }
  }
</script>

<div class="rounded-md border border-gray-800 bg-gray-950/70 px-2 py-1.5" data-testid="snippet-draft-card">
  <p class="flex items-center gap-1.5 text-[11px] font-medium text-gray-200">
    <FileCode2 class="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
    <span class="min-w-0 break-words">Snippet draft: {draft.name} <span class="font-mono text-gray-400">({draft.id})</span></span>
  </p>
  <p class="mt-0.5 text-[10px] text-gray-400">Checked against the snippet format. Nothing is saved or run until you save it.</p>
  <!-- A scrollable region must be focusable so keyboard users can scroll the YAML. -->
  <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
  <div
    role="region"
    aria-label="Drafted snippet YAML"
    tabindex="0"
    class="mt-1 max-h-40 overflow-auto rounded-md border border-gray-800 bg-gray-950 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
  ><pre class="p-2 font-mono text-[11px] leading-relaxed text-gray-200" data-testid="snippet-draft-yaml">{draft.yaml}</pre></div>
  {#if replacing}
    <p role="alert" class="mt-1.5 flex items-start gap-1.5 rounded-md border border-amber-500/40 bg-amber-500/10 px-2 py-1 text-[11px] text-amber-100" data-testid="snippet-draft-replace">
      <TriangleAlert class="mt-0.5 h-3 w-3 shrink-0" aria-hidden="true" />
      <span>This replaces custom snippet {draft.id}.</span>
    </p>
  {/if}
  <div class="mt-1.5 flex flex-wrap items-center justify-end gap-2">
    {#if saved}
      <span role="status" class="text-[11px] text-emerald-300" data-testid="snippet-draft-saved">{saved}</span>
    {:else if isAdmin}
      <button type="button" class={buttonClass} on:click={save} disabled={saving} data-testid="snippet-draft-save">
        {#if saving}<LoaderCircle class="h-3 w-3 animate-spin" aria-hidden="true" />{:else}<Save class="h-3 w-3" aria-hidden="true" />{/if}
        {replacing ? 'Replace it' : 'Save as snippet'}
      </button>
    {:else}
      <button type="button" class={buttonClass} on:click={copy} data-testid="snippet-draft-copy">
        <Copy class="h-3 w-3" aria-hidden="true" />{copied ? 'Copied' : 'Copy YAML'}
      </button>
      <span class="text-[10px] text-gray-400">Saving snippets needs an administrator.</span>
    {/if}
  </div>
  {#if error}
    <p role="alert" class="mt-1 text-[11px] text-red-300" data-testid="snippet-draft-error">{error}</p>
  {/if}
</div>
