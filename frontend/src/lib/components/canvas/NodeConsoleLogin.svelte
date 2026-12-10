<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

  Console sign-in of a node (#561). The assistant types it at the console's
  prompts and an HTML5 telnet console opens signed in with it. Write-only:
  the API reports which fields are saved, and the inputs never show a stored value.
-->
<script lang="ts">
  import { onMount } from 'svelte';
  import { toastStore } from '$lib/stores/toasts';
  import {
    clearConsoleLogin,
    getConsoleLogin,
    saveConsoleLogin,
    type ConsoleLoginFlags
  } from '$lib/services/consoleLogin';

  export let labId: string;
  export let nodeId: number;

  const FIELDS = [
    { key: 'username', label: 'Username', autocomplete: 'off' },
    { key: 'password', label: 'Password', autocomplete: 'new-password' },
    { key: 'enable_secret', label: 'Enable secret', autocomplete: 'new-password' }
  ] as const;

  let flags: ConsoleLoginFlags = { username: false, password: false, enable_secret: false };
  let loading = true;
  let loadFailed = false;
  let busy = false;
  let values: Record<(typeof FIELDS)[number]['key'], string> = {
    username: '',
    password: '',
    enable_secret: ''
  };

  $: anySaved = flags.username || flags.password || flags.enable_secret;
  $: anyTyped = Object.values(values).some((value) => value !== '');

  async function load() {
    loading = true;
    loadFailed = false;
    try {
      flags = await getConsoleLogin(labId, nodeId);
    } catch {
      loadFailed = true;
    } finally {
      loading = false;
    }
  }

  async function save() {
    busy = true;
    try {
      const saved = await saveConsoleLogin(labId, nodeId, values);
      values = { username: '', password: '', enable_secret: '' };
      if (saved) flags = saved;
      else await load();
      toastStore.push('Console sign-in saved.', 'success');
    } catch {
      /* toasted */
    } finally {
      busy = false;
    }
  }

  async function clear() {
    busy = true;
    try {
      await clearConsoleLogin(labId, nodeId);
      values = { username: '', password: '', enable_secret: '' };
      flags = { username: false, password: false, enable_secret: false };
      toastStore.push('Saved console sign-in cleared.', 'success');
    } catch {
      /* toasted */
    } finally {
      busy = false;
    }
  }

  onMount(load);
</script>

<fieldset
  class="rounded-2xl border border-slate-800 bg-slate-900/40 p-4"
  data-testid="node-console-login"
  aria-describedby="node-console-login-help"
>
  <legend class="px-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">
    Console sign-in
  </legend>
  <p id="node-console-login-help" class="text-xs text-slate-400">
    The assistant signs in to this node's console with it, and an HTML5 telnet console opens
    signed in. Values are stored encrypted and never shown again.
  </p>

  {#if loadFailed}
    <p class="mt-2 text-xs text-amber-300" role="status" data-testid="node-console-login-error">
      Saved sign-in status is unavailable.
      <button type="button" class="underline" on:click={load}>Retry</button>
    </p>
  {/if}

  <div class="mt-3 grid gap-3 md:grid-cols-3">
    {#each FIELDS as field (field.key)}
      <div class="block">
        <div class="mb-1 flex items-center gap-2">
          <label
            for={`node-console-login-${field.key}`}
            class="text-[10px] uppercase tracking-[0.05em] text-slate-500"
          >
            {field.label}
          </label>
          {#if flags[field.key]}
            <span
              class="rounded-full border border-emerald-700/50 bg-emerald-900/30 px-1.5 py-0.5 text-[9px] uppercase tracking-wider text-emerald-300"
              data-testid={`node-console-login-saved-${field.key}`}
            >
              Saved
            </span>
          {/if}
        </div>
        <input
          id={`node-console-login-${field.key}`}
          type="password"
          autocomplete={field.autocomplete}
          spellcheck="false"
          placeholder={flags[field.key] ? 'Leave blank to keep' : ''}
          disabled={loading || busy}
          bind:value={values[field.key]}
          class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
          data-testid={`node-console-login-${field.key}`}
        />
      </div>
    {/each}
  </div>

  <div class="mt-3 flex flex-wrap items-center justify-end gap-2">
    <button
      type="button"
      disabled={busy || loading || !anySaved}
      on:click={clear}
      class="rounded-full border border-red-500/40 px-3 py-1.5 text-xs text-red-300 transition hover:bg-red-500/10 disabled:opacity-50"
      data-testid="node-console-login-clear"
    >
      Clear saved sign-in
    </button>
    <button
      type="button"
      disabled={busy || loading || !anyTyped}
      on:click={save}
      class="rounded-full border border-blue-500/40 bg-blue-500/15 px-3 py-1.5 text-xs text-blue-100 transition hover:bg-blue-500/25 disabled:opacity-50"
      data-testid="node-console-login-save"
    >
      {busy ? 'Saving…' : 'Save sign-in'}
    </button>
  </div>
</fieldset>
