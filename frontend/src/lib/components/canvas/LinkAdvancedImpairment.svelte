<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import {
    ADVANCED_NUMBERS,
    DISTRIBUTIONS,
    type AdvancedErrors,
    type AdvancedInput,
    type AdvancedNumber,
  } from '$lib/services/linkAdvancedImpairment';
  import type { LinkJitterDistribution } from '$lib/types';

  export let uid: string;
  export let form: AdvancedInput;
  export let errors: AdvancedErrors;
  export let open: boolean;
  export let disabled: boolean;
  export let reason: string;
  export let fieldClass: (error?: string) => string;
  export let onChange: <K extends keyof AdvancedInput>(field: K, value: AdvancedInput[K]) => void;
</script>

{#snippet numberField(field: AdvancedNumber, hint: string)}
  {@const spec = ADVANCED_NUMBERS[field]}
  <label class="block space-y-0.5">
    <span class="text-[11px] text-gray-300">{spec.label} ({spec.unit})</span>
    <input
      type="number"
      inputmode={spec.unit === '%' ? 'decimal' : 'numeric'}
      min={spec.min}
      max={spec.max}
      step={spec.unit === '%' ? '0.01' : '1'}
      class={fieldClass(errors[field])}
      value={form[field]}
      aria-invalid={errors[field] ? 'true' : undefined}
      aria-describedby={errors[field] || hint ? `${uid}-advanced-${field}-help` : undefined}
      data-testid={`link-advanced-${field}`}
      on:input={(event) => onChange(field, event.currentTarget.value)}
    />
    {#if errors[field] || hint}
      <span
        id={`${uid}-advanced-${field}-help`}
        class={`block text-[10px] ${errors[field] ? 'text-red-300' : 'text-gray-500'}`}
      >{errors[field] || hint}</span>
    {/if}
  </label>
{/snippet}

<details
  bind:open
  class="rounded-lg border border-gray-800"
  data-testid="link-advanced-impairment"
>
  <summary class="cursor-pointer rounded-lg px-3 py-2 text-[11px] font-medium text-gray-300 focus-visible:ring-2 focus-visible:ring-[color:var(--accent-ring)]">
    Advanced impairment
    {#if reason}<span class="ml-1 text-[10px] font-normal text-gray-500">Unavailable</span>{/if}
  </summary>
  {#if reason}
    <p class="px-3 pb-2 text-[11px] text-gray-400" data-testid="link-advanced-unavailable">{reason}</p>
  {/if}
  <fieldset class="space-y-2 px-3 pb-3" {disabled} aria-label="Advanced impairment options">
    <div class="grid grid-cols-2 gap-2">
      <label class="block space-y-0.5">
        <span class="text-[11px] text-gray-300">Jitter distribution</span>
        <select
          class={fieldClass(errors.jitter_distribution)}
          value={form.jitter_distribution}
          aria-invalid={errors.jitter_distribution ? 'true' : undefined}
          aria-describedby={`${uid}-advanced-distribution-help`}
          data-testid="link-advanced-jitter_distribution"
          on:change={(event) => onChange('jitter_distribution', event.currentTarget.value as LinkJitterDistribution)}
        >
          {#each Object.entries(DISTRIBUTIONS) as [value, label] (value)}
            <option {value}>{label}</option>
          {/each}
        </select>
        <span
          id={`${uid}-advanced-distribution-help`}
          class={`block text-[10px] ${errors.jitter_distribution ? 'text-red-300' : 'text-gray-500'}`}
        >{errors.jitter_distribution || 'Requires positive jitter.'}</span>
      </label>
      {@render numberField('jitter_correlation_pct', 'Requires positive jitter.')}
    </div>
    <div class="grid grid-cols-2 gap-2">
      <label class="block space-y-0.5">
        <span class="text-[11px] text-gray-300">Loss model</span>
        <select
          class={fieldClass()}
          value={form.loss_model}
          data-testid="link-advanced-loss_model"
          on:change={(event) => onChange('loss_model', event.currentTarget.value as AdvancedInput['loss_model'])}
        >
          <option value="random">Random</option>
          <option value="burst">Burst</option>
        </select>
      </label>
      {#if form.loss_model === 'random'}
        {@render numberField('loss_correlation_pct', 'Requires positive Loss.')}
      {/if}
    </div>
    {#if form.loss_model === 'burst'}
      <p class="text-[10px] text-gray-500">
        Burst loss uses the Gilbert–Elliott model. The basic Loss value is saved for Random mode.
      </p>
      <div class="grid grid-cols-2 gap-2">
        {@render numberField('enter_pct', 'Chance of entering a burst per packet outside one.')}
        {@render numberField('exit_pct', 'Chance of leaving a burst per packet during one.')}
        {@render numberField('bad_loss_pct', 'Chance of dropping a packet during a burst.')}
        {@render numberField('good_loss_pct', 'Chance of dropping a packet outside a burst.')}
      </div>
    {/if}
    <div class="grid grid-cols-2 gap-2">
      {@render numberField('duplicate_pct', '')}
      {@render numberField('corrupt_pct', '')}
      {@render numberField('reorder_pct', 'Requires positive delay.')}
      {@render numberField('queue_limit_packets', '0 uses the default of 1,000 packets.')}
    </div>
  </fieldset>
</details>
