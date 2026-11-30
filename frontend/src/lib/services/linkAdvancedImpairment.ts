// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { LinkAdvancedImpairment, LinkBurstLoss, LinkJitterDistribution } from '$lib/types';
import type { ImpairmentProfile } from '$lib/services/linkRuntime';

export const DISTRIBUTIONS: Readonly<Record<LinkJitterDistribution, string>> = {
  default: 'Kernel default',
  uniform: 'Uniform',
  normal: 'Normal',
  pareto: 'Pareto',
  paretonormal: 'Pareto-normal',
};

export const ADVANCED_NUMBERS = {
  jitter_correlation_pct: { label: 'Jitter correlation', unit: '%', min: 0, max: 100 },
  loss_correlation_pct: { label: 'Random loss correlation', unit: '%', min: 0, max: 100 },
  duplicate_pct: { label: 'Duplication', unit: '%', min: 0, max: 100 },
  corrupt_pct: { label: 'Corruption', unit: '%', min: 0, max: 100 },
  reorder_pct: { label: 'Reordering', unit: '%', min: 0, max: 100 },
  queue_limit_packets: { label: 'Queue limit', unit: 'packets', min: 0, max: 100_000 },
  enter_pct: { label: 'Enter burst', unit: '%', min: 0, max: 100 },
  exit_pct: { label: 'Exit burst', unit: '%', min: 0.01, max: 100 },
  bad_loss_pct: { label: 'Loss during burst', unit: '%', min: 0, max: 100 },
  good_loss_pct: { label: 'Loss outside burst', unit: '%', min: 0, max: 100 },
} as const;

export type AdvancedNumber = keyof typeof ADVANCED_NUMBERS;
export type AdvancedInput = Record<AdvancedNumber, string> & {
  jitter_distribution: LinkJitterDistribution;
  loss_model: 'random' | 'burst';
};
export type AdvancedErrors = Partial<Record<AdvancedNumber | 'jitter_distribution', string>>;
export type AdvancedReadback = {
  [K in Exclude<keyof LinkAdvancedImpairment, 'burst_loss'>]: LinkAdvancedImpairment[K] | null;
} & { burst_loss: { [K in keyof LinkBurstLoss]: number | null } | null };

const DEFAULT_ADVANCED: LinkAdvancedImpairment = {
  version: 1,
  jitter_distribution: 'default',
  jitter_correlation_pct: 0,
  loss_correlation_pct: 0,
  burst_loss: null,
  duplicate_pct: 0,
  corrupt_pct: 0,
  reorder_pct: 0,
  queue_limit_packets: 0,
};

const DEFAULT_BURST: LinkBurstLoss = {
  enter_pct: 1, exit_pct: 25, bad_loss_pct: 100, good_loss_pct: 0,
};

export function toAdvancedInput(advanced: LinkAdvancedImpairment | null | undefined): AdvancedInput {
  const profile = advanced ?? DEFAULT_ADVANCED;
  const burst = profile.burst_loss ?? DEFAULT_BURST;
  return {
    jitter_distribution: profile.jitter_distribution,
    loss_model: profile.burst_loss ? 'burst' : 'random',
    jitter_correlation_pct: String(profile.jitter_correlation_pct),
    loss_correlation_pct: String(profile.loss_correlation_pct),
    duplicate_pct: String(profile.duplicate_pct),
    corrupt_pct: String(profile.corrupt_pct),
    reorder_pct: String(profile.reorder_pct),
    queue_limit_packets: String(profile.queue_limit_packets),
    enter_pct: String(burst.enter_pct),
    exit_pct: String(burst.exit_pct),
    bad_loss_pct: String(burst.bad_loss_pct),
    good_loss_pct: String(burst.good_loss_pct),
  };
}

export function advancedProfilesDiffer(
  left: LinkAdvancedImpairment | null | undefined,
  right: LinkAdvancedImpairment | null | undefined,
): boolean {
  if ((left ?? null) === (right ?? null)) return false;
  const a = toAdvancedInput(left);
  const b = toAdvancedInput(right);
  return (Object.keys(a) as (keyof AdvancedInput)[]).some((key) => a[key] !== b[key]);
}

export function advancedReadbackAgrees(
  desired: LinkAdvancedImpairment | null | undefined,
  observed: AdvancedReadback | null | undefined,
): boolean {
  if (!observed) return !advancedProfilesDiffer(desired, null);
  const expected = desired ?? DEFAULT_ADVANCED;
  const burst = expected.burst_loss;
  const observedBurst = observed.burst_loss;
  const queueAgrees = observed.queue_limit_packets === expected.queue_limit_packets
    || ([0, 1000].includes(expected.queue_limit_packets)
      && (observed.queue_limit_packets === 0 || observed.queue_limit_packets === 1000));
  return observed.version === expected.version
    && (observed.jitter_distribution === null || observed.jitter_distribution === expected.jitter_distribution)
    && observed.jitter_correlation_pct === expected.jitter_correlation_pct
    && observed.loss_correlation_pct === expected.loss_correlation_pct
    && observed.duplicate_pct === expected.duplicate_pct
    && observed.corrupt_pct === expected.corrupt_pct
    && observed.reorder_pct === expected.reorder_pct
    && queueAgrees
    && (burst && observedBurst
      ? (Object.keys(burst) as (keyof LinkBurstLoss)[]).every((key) => burst[key] === observedBurst[key])
      : burst === observedBurst);
}

export function describeAdvanced(advanced: LinkAdvancedImpairment | null | undefined): string[] {
  if (!advanced) return [];
  const parts: string[] = [];
  if (advanced.jitter_distribution !== 'default') {
    parts.push(`${DISTRIBUTIONS[advanced.jitter_distribution]} jitter`);
  }
  if (advanced.jitter_correlation_pct) parts.push(`${advanced.jitter_correlation_pct}% jitter correlation`);
  if (advanced.loss_correlation_pct) parts.push(`${advanced.loss_correlation_pct}% random loss correlation`);
  if (advanced.burst_loss) {
    const { enter_pct, exit_pct, bad_loss_pct, good_loss_pct } = advanced.burst_loss;
    parts.push(`burst loss (${enter_pct}% enter, ${exit_pct}% exit, ${bad_loss_pct}% during, ${good_loss_pct}% outside)`);
  }
  if (advanced.duplicate_pct) parts.push(`${advanced.duplicate_pct}% duplication`);
  if (advanced.corrupt_pct) parts.push(`${advanced.corrupt_pct}% corruption`);
  if (advanced.reorder_pct) parts.push(`${advanced.reorder_pct}% reordering`);
  if (advanced.queue_limit_packets) parts.push(`${advanced.queue_limit_packets} packet queue`);
  return parts;
}

export function validateAdvanced(
  input: AdvancedInput,
  basic: ImpairmentProfile,
): { values: LinkAdvancedImpairment | null; errors: AdvancedErrors } {
  const errors: AdvancedErrors = {};
  function number(field: AdvancedNumber): number {
    const { min, max, unit } = ADVANCED_NUMBERS[field];
    const raw = input[field].trim();
    const value = Number(raw);
    if (raw === '') {
      errors[field] = 'Enter a value.';
    } else if (unit === '%' ? !/^(?:\d+(?:\.\d{0,2})?|\.\d{1,2})$/.test(raw) : !/^\d+$/.test(raw)) {
      errors[field] = unit === '%' ? 'Use up to two decimal places.' : 'Use a whole number.';
    } else if (!Number.isFinite(value) || value < min || value > max) {
      errors[field] = `Between ${min} and ${max.toLocaleString('en-US')} ${unit}.`;
    }
    return value;
  }

  const burst = input.loss_model === 'burst';
  const values: LinkAdvancedImpairment = {
    version: 1,
    jitter_distribution: input.jitter_distribution,
    jitter_correlation_pct: number('jitter_correlation_pct'),
    loss_correlation_pct: burst ? 0 : number('loss_correlation_pct'),
    burst_loss: burst ? {
      enter_pct: number('enter_pct'), exit_pct: number('exit_pct'),
      bad_loss_pct: number('bad_loss_pct'), good_loss_pct: number('good_loss_pct'),
    } : null,
    duplicate_pct: number('duplicate_pct'),
    corrupt_pct: number('corrupt_pct'),
    reorder_pct: number('reorder_pct'),
    queue_limit_packets: number('queue_limit_packets'),
  };
  if (basic.jitter_ms === 0) {
    if (values.jitter_distribution !== 'default') {
      errors.jitter_distribution = 'Set Jitter above 0 ms to choose a distribution.';
    }
    if (!errors.jitter_correlation_pct && values.jitter_correlation_pct > 0) {
      errors.jitter_correlation_pct = 'Set Jitter above 0 ms to add correlation.';
    }
  }
  if (!errors.loss_correlation_pct && values.loss_correlation_pct > 0 && basic.loss_pct === 0) {
    errors.loss_correlation_pct = 'Set Loss above 0% to add correlation.';
  }
  if (!errors.reorder_pct && values.reorder_pct > 0 && basic.delay_ms === 0) {
    errors.reorder_pct = 'Set Delay above 0 ms to reorder packets.';
  }
  return { values: Object.keys(errors).length ? null : values, errors };
}
