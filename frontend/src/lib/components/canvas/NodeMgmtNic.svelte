<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  The management NIC of a node. Its options are node extras; a changed one
  leaves with the node's next save.
-->
<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import { hasMgmtNic, mgmtMode, mgmtNicPosition } from '$lib/services/mgmtNic';

  export let nodeType: string | undefined;
  export let ethernet: number;
  export let extras: Record<string, unknown>;
  export let disabled = false;

  const dispatch = createEventDispatcher<{ change: Record<string, unknown> }>();
  const inputClass =
    'w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500';
  const labelClass = 'mb-1 block text-[10px] uppercase tracking-[0.05em] text-slate-500';

  $: enabled = hasMgmtNic(extras);
  $: qemu = nodeType === 'qemu';
  $: position = mgmtNicPosition(extras);
  $: mode = mgmtMode(nodeType, extras);
</script>

<fieldset
  class="rounded-2xl border border-slate-800 bg-slate-900/40 p-4"
  data-testid="node-mgmt-nic"
>
  <legend class="px-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">
    Management NIC
  </legend>

  <label class="flex items-center gap-2 text-sm text-slate-300">
    <input
      type="checkbox"
      data-testid="mgmt-access"
      checked={enabled}
      {disabled}
      on:change={(event) => dispatch('change', { mgmt_access: event.currentTarget.checked })}
    />
    Attach a management NIC
  </label>

  {#if enabled}
    <div class="mt-3 grid gap-3 md:grid-cols-2">
      {#if qemu}
        <div class="block">
          <label for="mgmt-nic-position" class={labelClass}>Position</label>
          <select
            id="mgmt-nic-position"
            data-testid="mgmt-nic-position"
            {disabled}
            value={position}
            on:change={(event) => dispatch('change', { mgmt_nic_position: event.currentTarget.value })}
            class={inputClass}
          >
            <option value="last">After the data interfaces</option>
            <option value="first">Interface 0</option>
            <option value="manual">A chosen interface</option>
          </select>
        </div>
        {#if position === 'manual'}
          <div class="block">
            <label for="mgmt-nic-index" class={labelClass}>Interface index</label>
            <input
              id="mgmt-nic-index"
              type="number"
              min="0"
              max={ethernet}
              step="1"
              data-testid="mgmt-nic-index"
              value={String(extras.mgmt_nic_index ?? '')}
              {disabled}
              on:input={(event) =>
                dispatch('change', { mgmt_nic_index: event.currentTarget.value })}
              class={inputClass}
            />
          </div>
        {/if}
        <div class="block">
          <label for="mgmt-mode" class={labelClass}>Wiring</label>
          <select
            id="mgmt-mode"
            data-testid="mgmt-mode"
            {disabled}
            value={mode}
            on:change={(event) => dispatch('change', { mgmt_mode: event.currentTarget.value })}
            class={inputClass}
          >
            <option value="dhcp_client">DHCP client on the lab management bridge</option>
            <option value="static">Static address on a segment of its own</option>
            <option value="dhcp_server">Node serves DHCP on a segment of its own</option>
          </select>
        </div>
        {#if mode === 'static'}
          <div class="block">
            <label for="mgmt-static-cidr" class={labelClass}>Device address</label>
            <input
              id="mgmt-static-cidr"
              type="text"
              autocomplete="off"
              spellcheck="false"
              placeholder="192.168.1.99/24"
              data-testid="mgmt-static-cidr"
              value={String(extras.mgmt_static_cidr ?? '')}
              {disabled}
              on:input={(event) => dispatch('change', { mgmt_static_cidr: event.currentTarget.value })}
              class={inputClass}
            />
          </div>
          <div class="block">
            <label for="mgmt-host-ip" class={labelClass}>Host address</label>
            <input
              id="mgmt-host-ip"
              type="text"
              autocomplete="off"
              spellcheck="false"
              placeholder="first free address of the subnet"
              data-testid="mgmt-host-ip"
              value={String(extras.mgmt_host_ip ?? '')}
              {disabled}
              on:input={(event) => dispatch('change', { mgmt_host_ip: event.currentTarget.value })}
              class={inputClass}
            />
          </div>
        {:else if mode === 'dhcp_server'}
          <div class="block">
            <label for="mgmt-dhcp-target" class={labelClass}>Management target</label>
            <input
              id="mgmt-dhcp-target"
              type="text"
              autocomplete="off"
              spellcheck="false"
              placeholder="gateway"
              data-testid="mgmt-dhcp-target"
              value={String(extras.mgmt_dhcp_target ?? '')}
              {disabled}
              on:input={(event) => dispatch('change', { mgmt_dhcp_target: event.currentTarget.value })}
              class={inputClass}
            />
          </div>
        {/if}
      {/if}
    </div>
  {/if}
</fieldset>
