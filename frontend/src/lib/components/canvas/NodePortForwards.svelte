<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  The port forwards of a node. They are node extras; a changed one leaves
  with the node's next save.
-->
<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import { Plus, X } from 'lucide-svelte';
  import type { PortForwardRule } from '$lib/types';
  import {
    addPortForward,
    portForwardInterfaces,
    portForwardRules,
    removePortForward,
    updatePortForward,
  } from '$lib/services/portForwards';

  export let nodeType: string | undefined;
  export let ethernet: number;
  export let extras: Record<string, unknown>;
  export let disabled = false;

  const dispatch = createEventDispatcher<{ change: Record<string, unknown> }>();
  const inputClass =
    'w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500';
  const labelClass = 'mb-1 block text-[10px] uppercase tracking-[0.05em] text-slate-500';

  $: rules = portForwardRules(extras);
  $: interfaces = portForwardInterfaces(extras, ethernet);
  $: vm = nodeType === 'qemu';

  function set(rules: PortForwardRule[]) {
    dispatch('change', { port_forwards: rules });
  }
</script>

<fieldset
  class="rounded-2xl border border-slate-800 bg-slate-900/40 p-4"
  data-testid="node-port-forwards"
>
  <legend class="px-1 text-[10px] uppercase tracking-[0.05em] text-slate-500">
    Port forwards
  </legend>

  {#if rules.length > 0}
    <div class="flex flex-col gap-3">
      {#each rules as rule, index (index)}
        <div class="grid gap-2 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-[auto_repeat(5,minmax(0,1fr))]">
          <div class="flex items-end">
            <button
              type="button"
              aria-label="Remove forward {index + 1}"
              data-testid="pf-{index}-remove"
              title="Remove forward"
              class="rounded-xl border border-slate-800 p-2 text-slate-400 hover:text-slate-100 disabled:text-slate-600"
              {disabled}
              on:click={() => set(removePortForward(rules, index))}
            >
              <X size={14} />
            </button>
          </div>
          <div class="block">
            <label for="pf-{index}-protocol" class={labelClass}>Protocol</label>
            <select
              id="pf-{index}-protocol"
              data-testid="pf-{index}-protocol"
              {disabled}
              class={inputClass}
              value={rule.protocol}
              on:change={(event) =>
                set(updatePortForward(rules, index, { protocol: event.currentTarget.value as 'tcp' | 'udp' }))}
            >
              <option value="tcp">TCP</option>
              <option value="udp">UDP</option>
            </select>
          </div>
          <div class="block">
            <label for="pf-{index}-host-port" class={labelClass}>Host port</label>
            <input
              id="pf-{index}-host-port"
              type="number"
              min="0"
              max="65535"
              step="1"
              placeholder="auto"
              autocomplete="off"
              data-testid="pf-{index}-host-port"
              {disabled}
              class={inputClass}
              value={rule.host_port || ''}
              on:input={(event) =>
                set(updatePortForward(rules, index, { host_port: Number(event.currentTarget.value) || 0 }))}
            />
          </div>
          <div class="block">
            <label for="pf-{index}-target-port" class={labelClass}>Target port</label>
            <input
              id="pf-{index}-target-port"
              type="number"
              min="1"
              max="65535"
              step="1"
              required
              autocomplete="off"
              data-testid="pf-{index}-target-port"
              {disabled}
              class={inputClass}
              value={rule.target_port || ''}
              on:input={(event) =>
                set(updatePortForward(rules, index, { target_port: Number(event.currentTarget.value) || 0 }))}
            />
          </div>
          {#if vm}
            <div class="block">
              <label for="pf-{index}-interface" class={labelClass}>Interface</label>
              <select
                id="pf-{index}-interface"
                data-testid="pf-{index}-interface"
                {disabled}
                class={inputClass}
                value={rule.interface_index === null ? '' : String(rule.interface_index)}
                on:change={(event) =>
                  set(updatePortForward(rules, index, {
                    interface_index: event.currentTarget.value === '' ? null : Number(event.currentTarget.value),
                  }))}
              >
                {#each interfaces as option}
                  <option value={option.value}>{option.label}</option>
                {/each}
              </select>
            </div>
          {/if}
          <div class="block">
            <label for="pf-{index}-target-ip" class={labelClass}>Target address</label>
            <input
              id="pf-{index}-target-ip"
              type="text"
              autocomplete="off"
              spellcheck="false"
              placeholder="this node"
              data-testid="pf-{index}-target-ip"
              {disabled}
              class={inputClass}
              value={rule.target_ip}
              on:input={(event) => set(updatePortForward(rules, index, { target_ip: event.currentTarget.value }))}
            />
          </div>
          <div class="block">
            <label for="pf-{index}-console" class={labelClass}>Console</label>
            <select
              id="pf-{index}-console"
              data-testid="pf-{index}-console"
              {disabled}
              class={inputClass}
              value={rule.console_role ?? ''}
              on:change={(event) =>
                set(updatePortForward(rules, index, {
                  console_role:
                    event.currentTarget.value === 'primary' || event.currentTarget.value === 'second'
                      ? event.currentTarget.value
                      : null,
                }))}
            >
              <option value="">None</option>
              <option value="primary">Primary console</option>
              <option value="second">Secondary console</option>
            </select>
          </div>
        </div>
      {/each}
    </div>
  {/if}

  <button
    type="button"
    data-testid="pf-add"
    {disabled}
    class="mt-3 inline-flex items-center gap-1.5 rounded-xl border border-slate-800 px-3 py-1.5 text-sm text-slate-300 hover:text-slate-100 disabled:text-slate-600"
    on:click={() => set(addPortForward(rules))}
  >
    <Plus size={14} />
    Add a port forward
  </button>
</fieldset>
