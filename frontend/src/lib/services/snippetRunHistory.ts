/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Client-side support for the shared snippet run history (#429): the
 * node/snippet/status filters, their options, and the per-step view of what
 * a run planned against what actually reached the console. Pure functions —
 * SnippetRunsPanel owns the requests.
 */

import type { SnippetRun, SnippetRunStatus } from '$lib/types';

export type SnippetRunStatusFilter = SnippetRunStatus | '';

export const SNIPPET_RUN_STATUSES: readonly SnippetRunStatus[] = [
  'running',
  'succeeded',
  'failed',
  'cancelled',
  'interrupted'
];

export interface SnippetRunFilters {
  /** `String(node_id)`, or '' for every node. */
  node: string;
  /** Snippet id, or '' for every snippet. */
  snippet: string;
  status: SnippetRunStatusFilter;
}

export const NO_RUN_FILTERS: SnippetRunFilters = { node: '', snippet: '', status: '' };

export function hasRunFilter(filters: SnippetRunFilters): boolean {
  return filters.node !== '' || filters.snippet !== '' || filters.status !== '';
}

/** Runs matching every non-empty filter, in the order they were listed. */
export function filterSnippetRuns(runs: SnippetRun[], filters: SnippetRunFilters): SnippetRun[] {
  return runs.filter(
    (run) =>
      (!filters.node || String(run.node_id) === filters.node) &&
      (!filters.snippet || run.snippet_id === filters.snippet) &&
      (!filters.status || run.status === filters.status)
  );
}

/**
 * `[value, label]` options of one filter, sorted by label. Runs arrive
 * newest first, so the first occurrence of an id carries its most recent
 * name — the snapshot taken when that run started.
 */
function filterOptions(
  runs: SnippetRun[],
  value: (run: SnippetRun) => string,
  label: (run: SnippetRun) => string
): [string, string][] {
  const seen = new Map<string, string>();
  for (const run of runs) {
    const key = value(run);
    if (!seen.has(key)) seen.set(key, label(run));
  }
  return [...seen].sort((a, b) => a[1].localeCompare(b[1]) || a[0].localeCompare(b[0]));
}

export function snippetNodeOptions(runs: SnippetRun[]): [string, string][] {
  return filterOptions(
    runs,
    (run) => String(run.node_id),
    (run) => run.node_name || `Node ${run.node_id}`
  );
}

export function snippetOptions(runs: SnippetRun[]): [string, string][] {
  return filterOptions(
    runs,
    (run) => run.snippet_id,
    (run) => run.snippet_name || run.snippet_id
  );
}

/** What became of one planned step. */
export type PlanStepState = 'sent' | 'failed' | 'skipped' | 'not_sent' | 'unconfirmed';

/**
 * One state per planned step. A step the run reported is `sent` or
 * `failed`; `unconfirmed` means it was dispatched but the run ended (cancel,
 * disconnect, restart) before the console confirmed it. A conditional step
 * (`when_mode`) left out of a *successful* run was `skipped` because the
 * console was not in that mode; anything else was never reached, because the
 * run stopped early or is still going.
 */
export function planStepStates(run: Pick<SnippetRun, 'plan' | 'sent' | 'status'>): PlanStepState[] {
  const sent = new Map(run.sent.map((step) => [step.index, step.status]));
  return run.plan.map((step, position) => {
    const state = sent.get(step.index ?? position);
    if (state === 'done') return 'sent';
    if (state === 'failed') return 'failed';
    // `pending` on a finished run is the backend's in-flight marker left by an
    // older record; the outcome of that command is not known.
    if (state === 'unknown' || (state === 'pending' && run.status !== 'running')) return 'unconfirmed';
    if (run.status === 'succeeded' && step.when_mode) return 'skipped';
    return 'not_sent';
  });
}

export function planStepLabel(state: PlanStepState): string {
  switch (state) {
    case 'sent':
      return 'Sent';
    case 'failed':
      return 'Failed';
    case 'skipped':
      return 'Skipped';
    case 'unconfirmed':
      return 'Unconfirmed';
    default:
      return 'Not sent';
  }
}

/** Whole seconds a run took; null while it is running or has no finish time. */
export function snippetRunSeconds(run: Pick<SnippetRun, 'started_at' | 'finished_at'>): number | null {
  if (!run.finished_at) return null;
  const elapsed = new Date(run.finished_at).getTime() - new Date(run.started_at).getTime();
  return Number.isFinite(elapsed) ? Math.max(0, Math.round(elapsed / 1000)) : null;
}

/** A run timestamp in the viewer's time zone; the raw value if it does not parse. */
export function snippetRunTime(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString();
}
