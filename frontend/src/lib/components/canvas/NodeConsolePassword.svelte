<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Credentials of a node's VNC or RDP console. A password is write-only: the
  node reports whether one is saved, and a typed value leaves with the node's
  next save.
-->
<script lang="ts">
  import { createEventDispatcher } from 'svelte';

  export let protocol: 'vnc' | 'rdp';
  export let extras: Record<string, unknown>;
  export let disabled = false;

  const dispatch = createEventDispatcher<{ change: Record<string, unknown> }>();
  const RDP_SECURITY_MODES = ['any', 'nla', 'nla-ext', 'tls', 'rdp'];

  $: passwordKey = `${protocol}_password`;
  $: saved = extras[`has_${passwordKey}`] === true;
  $: clearing = extras[`clear_${passwordKey}`] === true;
  $: label = protocol === 'rdp' ? 'RDP' : 'VNC';
</script>

<fieldset
  class="rounded-2xl border border-slate-800 bg-slate-900/40 p-4"
  data-testid={`console-credentials-${protocol}`}
>
  <legend class="px-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">
    {label} console credentials
  </legend>
  <p class="text-xs text-slate-400">
    The HTML5 console uses this password to sign in. Saved passwords are encrypted and hidden.
  </p>

  <div class="mt-3 grid gap-3 md:grid-cols-2">
    {#if protocol === 'rdp'}
      <div class="block">
        <label
          for="console-credentials-rdp-username"
          class="mb-1 block text-[10px] uppercase tracking-[0.05em] text-slate-500"
        >
          Username
        </label>
        <input
          id="console-credentials-rdp-username"
          type="text"
          autocomplete="off"
          spellcheck="false"
          value={String(extras.rdp_username ?? '')}
          {disabled}
          on:input={(event) => dispatch('change', { rdp_username: event.currentTarget.value })}
          class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
        />
      </div>
    {/if}
    <div class="block">
      <label
        for={`console-credentials-${passwordKey}`}
        class="mb-1 block text-[10px] uppercase tracking-[0.05em] text-slate-500"
      >
        Password
      </label>
      <input
        id={`console-credentials-${passwordKey}`}
        type="password"
        autocomplete="new-password"
        spellcheck="false"
        placeholder={saved && !clearing ? 'Saved' : ''}
        value={String(extras[passwordKey] ?? '')}
        {disabled}
        on:input={(event) =>
          dispatch('change', { [passwordKey]: event.currentTarget.value, [`clear_${passwordKey}`]: false })}
        class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
      />
    </div>
    {#if saved}
      <label class="flex items-center gap-2 text-xs text-slate-300 md:col-span-2">
        <input
          type="checkbox"
          checked={clearing}
          {disabled}
          data-testid={`clear-${protocol}-password`}
          on:change={(event) =>
            dispatch('change', { [`clear_${passwordKey}`]: event.currentTarget.checked, [passwordKey]: '' })}
        />
        Clear saved password
      </label>
    {/if}
    {#if protocol === 'rdp'}
      <div class="block">
        <label
          for="console-credentials-rdp-domain"
          class="mb-1 block text-[10px] uppercase tracking-[0.05em] text-slate-500"
        >
          Domain
        </label>
        <input
          id="console-credentials-rdp-domain"
          type="text"
          autocomplete="off"
          spellcheck="false"
          value={String(extras.rdp_domain ?? '')}
          {disabled}
          on:input={(event) => dispatch('change', { rdp_domain: event.currentTarget.value })}
          class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
        />
      </div>
      <div class="block">
        <label
          for="console-credentials-rdp-security"
          class="mb-1 block text-[10px] uppercase tracking-[0.05em] text-slate-500"
        >
          Security
        </label>
        <select
          id="console-credentials-rdp-security"
          value={String(extras.rdp_security ?? 'any')}
          {disabled}
          on:change={(event) => dispatch('change', { rdp_security: event.currentTarget.value })}
          class="w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500"
        >
          {#each RDP_SECURITY_MODES as mode (mode)}
            <option value={mode}>{mode}</option>
          {/each}
        </select>
      </div>
      <label class="flex items-center gap-2 text-xs text-slate-300 md:col-span-2">
        <input
          type="checkbox"
          checked={String(extras.rdp_ignore_cert ?? 'true') !== 'false'}
          {disabled}
          on:change={(event) =>
            dispatch('change', { rdp_ignore_cert: event.currentTarget.checked ? 'true' : 'false' })}
        />
        Ignore RDP certificate
      </label>
    {/if}
  </div>
</fieldset>
