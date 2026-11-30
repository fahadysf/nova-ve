/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Presentation logic behind the console snippet entry points and the runner
 * (#429). Pure functions only. The server stays the single authority on what a
 * node may run; everything here decides what to show and when the Run button
 * may be pressed, and always fails open to the server's own answer.
 */

import {
  defaultSnippetValues,
  describeSnippetReason,
  parseSnippetInput,
  validateSnippetVariables,
  type SnippetVariableValues
} from '$lib/services/consoleSnippets';
import type {
  EligibleSnippets,
  NodeCatalogTemplate,
  NodeData,
  SnippetConsoleRole,
  SnippetLibraryEntry,
  SnippetRun,
  SnippetSummary,
  SnippetVariable
} from '$lib/types';

// ---------------------------------------------------------------------------
// Consoles
// ---------------------------------------------------------------------------

export function consoleRoleLabel(role: SnippetConsoleRole): string {
  return role === 'second' ? '2nd console' : 'primary console';
}

/** Whether a console mode is the built-in text (telnet) console a snippet runs on. */
export function isSnippetConsole(mode: NodeData['console'] | null | undefined): boolean {
  return mode === 'telnet';
}

/** The node catalog lists the allowlist the server resolves for each template. */
function templateAllowsSnippets(entry: NodeCatalogTemplate | null | undefined): boolean {
  // ``console_snippets`` is part of the catalog payload (#429); the shared
  // type does not declare it yet, so read it without trusting its shape.
  const allowlist = (entry as { console_snippets?: unknown } | null | undefined)?.console_snippets;
  return !(Array.isArray(allowlist) && allowlist.length === 0);
}

/**
 * Whether the canvas offers "Run snippet" for ``role`` on ``node``.
 *
 * The node menu offers it on a running node with a text console for that role
 * and a template that allows at least one snippet. A template entry that is
 * missing (catalog still loading) does not hide it: the runner then shows what
 * the server decides. The console toolbar always offers the runner, whose
 * Show all reaches every other definition (#463).
 */
export function nodeOffersSnippetRun(
  node: Pick<NodeData, 'status' | 'transientStatus' | 'console' | 'secondConsole'>,
  role: SnippetConsoleRole,
  catalogEntry: NodeCatalogTemplate | null | undefined
): boolean {
  if (node.status !== 2 || node.transientStatus) return false;
  const mode = role === 'second' ? node.secondConsole : node.console;
  if (!isSnippetConsole(mode)) return false;
  return templateAllowsSnippets(catalogEntry);
}

// ---------------------------------------------------------------------------
// Variable form
// ---------------------------------------------------------------------------

export interface SnippetFormField {
  variable: SnippetVariable;
  /** Text currently in the input. */
  value: string;
  /** One line naming the type and limits of the variable. */
  constraint: string;
  /** Why ``value`` is not acceptable, null when it is. */
  problem: string | null;
}

export interface SnippetFormState {
  fields: SnippetFormField[];
  /** Typed values to send; complete only when ``valid``. */
  values: SnippetVariableValues;
  errors: Record<string, string>;
  valid: boolean;
}

/** Starting text of every field: the declared default, else empty. */
export function snippetInputDefaults(variables: SnippetVariable[]): Record<string, string> {
  const defaults = defaultSnippetValues(variables);
  const inputs: Record<string, string> = {};
  for (const variable of variables) {
    const fallback = defaults[variable.name];
    inputs[variable.name] = fallback === undefined ? '' : String(fallback);
  }
  return inputs;
}

function variableConstraint(variable: SnippetVariable): string {
  if (variable.type === 'string') return 'One word: letters, digits and . _ : / -';
  const kind = variable.type === 'integer' ? 'whole number' : 'number';
  if (variable.min !== null && variable.max !== null) return `${kind}, ${variable.min} to ${variable.max}`;
  if (variable.min !== null) return `${kind}, at least ${variable.min}`;
  if (variable.max !== null) return `${kind}, at most ${variable.max}`;
  return kind;
}

/**
 * Validate a form the way the server will. Each field is parsed on its own so
 * a half-typed number or an out-of-range value is reported at that field
 * instead of silently falling back to its default; only clean values reach the
 * shared whole-form check, which applies defaults and remaining constraints.
 * A field's own problem always wins over the whole-form one: an unparseable
 * value is "not a whole number", not "missing".
 */
export function deriveSnippetForm(
  definition: SnippetSummary | null,
  raw: Record<string, string>
): SnippetFormState {
  if (!definition) return { fields: [], values: {}, errors: {}, valid: true };
  const clean: Record<string, string | number> = {};
  const fields = definition.variables.map((variable) => {
    const value = raw[variable.name] ?? '';
    // Strings are single tokens: surrounding whitespace is not part of the value.
    const parsed = parseSnippetInput(variable, variable.type === 'string' ? value.trim() : value);
    if (parsed.problem === null && parsed.value !== undefined) clean[variable.name] = parsed.value;
    return { variable, value, constraint: variableConstraint(variable), problem: parsed.problem };
  });
  const checked = validateSnippetVariables(definition.variables, clean);
  const errors = { ...checked.errors };
  for (const field of fields) {
    if (field.problem) errors[field.variable.name] = field.problem;
  }
  return { fields, values: checked.values, errors, valid: Object.keys(errors).length === 0 };
}

// ---------------------------------------------------------------------------
// Readiness of the caller's console
// ---------------------------------------------------------------------------

export type SnippetReadinessTone = 'ready' | 'waiting' | 'busy' | 'blocked';

export interface SnippetReadiness {
  tone: SnippetReadinessTone;
  /** One line naming the state. */
  text: string;
  /** What to do about it, when there is something to do. */
  hint: string;
  /** A run may start once a snippet and valid values are chosen. */
  ready: boolean;
  /** The state changes on its own and the dialog keeps checking. */
  polling: boolean;
}

/**
 * Turn an eligibility response into the status the runner shows. ``attach``
 * and ``busy`` say whether automatic re-checks are still allowed for those
 * two passing states; ``showAll`` that the response lists every definition.
 */
export function snippetReadiness(
  eligibility: EligibleSnippets,
  polls: { attach: boolean; busy: boolean } = { attach: true, busy: true },
  showAll = false
): SnippetReadiness {
  const blocked = (reason: string, hint = ''): SnippetReadiness => ({
    tone: 'blocked', text: describeSnippetReason(reason), hint, ready: false, polling: false
  });

  if (!eligibility.enabled) return blocked('feature_disabled');
  if (!eligibility.running) return blocked('node_stopped');
  if (eligibility.console_type !== 'telnet') return blocked('console_not_telnet');
  if (eligibility.reason === 'console_unavailable') return blocked('console_unavailable');
  if (eligibility.reason === 'no_snippets' || !eligibility.snippets?.length) {
    return showAll
      ? { ...blocked('no_snippets'), text: 'The library has no snippets for this console.' }
      : blocked('no_snippets', 'Turn on Show all to choose from every snippet written for this console.');
  }
  // Any other refusal the server attaches is final too: show its own text.
  if (eligibility.reason) return blocked(eligibility.reason);

  if (eligibility.console_busy) {
    return {
      tone: 'busy',
      text: describeSnippetReason('console_busy'),
      hint: polls.busy ? 'This dialog checks again by itself.' : 'Check again once the other snippet has finished.',
      ready: false,
      polling: polls.busy
    };
  }
  // The run must echo the session and the runtime generation the server
  // named for this console; until both are there nothing can start.
  if (!eligibility.console_attached || !eligibility.console_session || !eligibility.runtime_generation) {
    return {
      tone: 'waiting',
      text: polls.attach ? 'Waiting for the console to attach…' : 'The console has not attached yet.',
      hint: polls.attach
        ? 'Keep the built-in console open. This dialog updates by itself.'
        : describeSnippetReason('console_not_attached'),
      ready: false,
      polling: polls.attach
    };
  }
  return { tone: 'ready', text: 'Console attached and ready.', hint: '', ready: true, polling: false };
}

// ---------------------------------------------------------------------------
// Applicability and the Show all override (#463)
// ---------------------------------------------------------------------------

/** Whether listing every definition can help: this console can run snippets. */
export function snippetListOffered(eligibility: EligibleSnippets): boolean {
  return eligibility.enabled && eligibility.running && eligibility.console_type === 'telnet'
    && (!eligibility.reason || eligibility.reason === 'no_snippets');
}

export function isOutOfScope(snippet: Pick<SnippetSummary, 'out_of_scope'> | null | undefined): boolean {
  return Boolean(snippet?.out_of_scope?.length);
}

/** One sentence per reason a definition is outside the node's normal applicability. */
export function snippetScopeProblems(snippet: Pick<SnippetSummary, 'out_of_scope' | 'images'>): string[] {
  return (snippet.out_of_scope ?? []).map((issue) =>
    issue === 'image'
      ? `It is written for images matching ${(snippet.images ?? []).join(', ')}, not this node's image.`
      : "The node's template does not allow this snippet."
  );
}

/** Name of one choice; the id is added when two definitions share the name. */
export function snippetChoiceLabel(snippet: SnippetSummary, listed: readonly SnippetSummary[]): string {
  const shared = listed.some((other) => other.id !== snippet.id && other.name === snippet.name);
  return `${snippet.name}${shared ? ` · ${snippet.id}` : ''}${isOutOfScope(snippet) ? ' (out of scope)' : ''}`;
}

// ---------------------------------------------------------------------------
// Run progress
// ---------------------------------------------------------------------------

export type RunnerStepState = 'done' | 'failed' | 'current' | 'unconfirmed' | 'pending';

/**
 * State of each planned step: what was sent, what is in flight, what is left.
 * While the run is going, the step recorded as `pending` is the one in
 * flight; once the run has ended, a step still `pending` or `unknown` was
 * dispatched but never confirmed.
 */
export function runnerStepStates(run: SnippetRun): RunnerStepState[] {
  const sent = new Map((run.sent ?? []).map((step) => [step.index, step.status]));
  return (run.plan ?? []).map((_, index) => {
    const status = sent.get(index);
    if (status === 'done') return 'done';
    if (status === 'failed') return 'failed';
    if (run.status === 'running') return run.current_step === index + 1 ? 'current' : 'pending';
    if (status === 'pending' || status === 'unknown') return 'unconfirmed';
    return 'pending';
  });
}

// ---------------------------------------------------------------------------
// Template allowlist editor
// ---------------------------------------------------------------------------

export interface TemplateSnippetOption {
  id: string;
  /** Display name of the definition, else the id itself. */
  label: string;
  /** Console role the definition runs on, when known. */
  detail: string;
  /** Short text beside the name, only when something sets the row apart. */
  note: string;
  /** Allowed on the template but missing from the library. */
  missing: boolean;
}

/**
 * One checkbox per definition the library offers, followed by ids the
 * template already allows but the library no longer has — those stay visible
 * so they can be removed, never silently dropped.
 */
export function templateSnippetOptions(
  library: { snippets?: SnippetLibraryEntry[] } | null,
  allowed: readonly string[]
): TemplateSnippetOption[] {
  const entries = Array.isArray(library?.snippets) ? library.snippets : [];
  const known = new Set(entries.map((entry) => entry.id));
  const names = entries.map((entry) => entry.name);
  return [
    ...entries.map((entry) => ({
      id: entry.id,
      label: entry.name,
      detail: consoleRoleLabel(entry.console),
      note: [
        // A custom copy may share a built-in's name: the id tells them apart.
        names.indexOf(entry.name) === names.lastIndexOf(entry.name) ? '' : entry.id,
        entry.console === 'second' ? consoleRoleLabel(entry.console) : ''
      ].filter(Boolean).join(' · '),
      missing: false
    })),
    ...[...new Set(allowed)].filter((id) => !known.has(id)).map((id) => ({
      id,
      label: id,
      detail: '',
      // Until the library has answered, nothing is known to be missing.
      note: library ? 'not in library' : '',
      missing: true
    }))
  ];
}

/**
 * ``options`` with the template's saved allowlist first, so a long list opens
 * on what is already checked. The order follows the saved template rather than
 * the draft: rows never move while they are being edited.
 */
export function savedSnippetsFirst(
  options: readonly TemplateSnippetOption[],
  saved: readonly string[]
): TemplateSnippetOption[] {
  const kept = new Set(saved);
  return [...options.filter((option) => kept.has(option.id)), ...options.filter((option) => !kept.has(option.id))];
}

/** Whether two allowlists name the same ids, order aside. */
export function sameSnippetSet(left: readonly string[], right: readonly string[]): boolean {
  const a = new Set(left);
  const b = new Set(right);
  return a.size === b.size && [...a].every((id) => b.has(id));
}

/** The ids of ``allowed`` in ``order``, then any left over, each once. */
export function orderSnippetAllowlist(allowed: readonly string[], order: readonly string[]): string[] {
  const chosen = new Set(allowed);
  const ordered = [...new Set([...order, ...allowed])].filter((id) => chosen.has(id));
  return ordered;
}

// ---------------------------------------------------------------------------
// Request failures
// ---------------------------------------------------------------------------

export interface SnippetRequestFailure {
  message: string;
  /** Variable the server blames, else ''. */
  field: string;
  /** The console state or the definition changed: read eligibility again. */
  refresh: boolean;
}

const REFRESH_REASONS = new Set([
  'console_busy', 'console_not_attached', 'console_replaced', 'runtime_changed',
  'snippet_ineligible', 'feature_disabled', 'node_stopped', 'stale_revision'
]);

function failureOf(error: unknown, fallback: string): SnippetRequestFailure {
  if (!(error instanceof Error)) return { message: fallback, field: '', refresh: false };
  const { reason, field } = error as Error & { reason?: string; field?: string };
  return {
    // The server's own text is sanitized and actionable; keep it when sent.
    message: error.message || fallback,
    field: typeof field === 'string' ? field : '',
    refresh: reason !== undefined && REFRESH_REASONS.has(reason)
  };
}

export function describeStartFailure(error: unknown): SnippetRequestFailure {
  const failure = failureOf(error, 'Could not start the snippet.');
  if (failure.refresh && (error as { reason?: string }).reason === 'stale_revision') {
    return { ...failure, message: describeSnippetReason('stale_revision') };
  }
  return failure;
}

export function describePreviewFailure(error: unknown): SnippetRequestFailure {
  const failure = failureOf(error, 'Could not preview the commands.');
  if (failure.refresh && (error as { reason?: string }).reason === 'stale_revision') {
    return { ...failure, message: describeSnippetReason('stale_revision') };
  }
  return failure;
}
