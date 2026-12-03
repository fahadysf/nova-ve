/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Console snippets (#429): typed-variable forms, preview/start/status of a
 * run on the caller's attached built-in console, the per-lab run history and
 * the administrator definition library.
 *
 * Every function talks to the same-origin API; nothing here trusts a snippet
 * id, variable or revision the server did not hand out first. The variable
 * helpers mirror the server's rules so the form can explain a refusal inline,
 * but the server re-validates everything before a console write.
 */

import { apiRequest } from '$lib/api';
import type {
  EligibleSnippets,
  SnippetConsoleRole,
  SnippetDispatchStatus,
  SnippetFileContent,
  SnippetImportResult,
  SnippetLibrary,
  SnippetLibraryDetail,
  SnippetPreview,
  SnippetRun,
  SnippetRunFilter,
  SnippetRunStatus,
  SnippetRunStep,
  SnippetVariable
} from '$lib/types';

export type SnippetVariableValues = Record<string, string | number>;

/** Conservative single-token allowlist for string values (mirrors the server). */
export const SNIPPET_STRING_VALUE = /^[A-Za-z0-9][A-Za-z0-9._:/-]*$/;
const SNIPPET_STRING_MAX = 64;

function labSegments(labId: string): string {
  return labId.split('/').filter(Boolean).map(encodeURIComponent).join('/');
}

function nodeSnippetsUrl(labId: string, nodeId: number): string {
  return `/labs/${labSegments(labId)}/nodes/${nodeId}/snippets`;
}

function runsUrl(labId: string): string {
  return `/labs/${labSegments(labId)}/snippets/runs`;
}

function runUrl(labId: string, runId: string): string {
  return `${runsUrl(labId)}/${encodeURIComponent(runId)}`;
}

// ---------------------------------------------------------------------------
// Variable form helpers
// ---------------------------------------------------------------------------

/** Starting values of a form: every declared default, nothing for required fields. */
export function defaultSnippetValues(variables: SnippetVariable[]): SnippetVariableValues {
  const values: SnippetVariableValues = {};
  for (const variable of variables) {
    if (variable.default !== null && variable.default !== undefined) values[variable.name] = variable.default;
  }
  return values;
}

/** Why ``value`` is not acceptable for ``variable``, or null when it is. */
export function validateSnippetValue(variable: SnippetVariable, value: unknown): string | null {
  if (value === undefined || value === null || value === '') {
    return variable.required ? `Enter a value for ${variable.name}.` : null;
  }
  if (variable.type === 'string') {
    if (typeof value !== 'string') return 'Enter text.';
    if (/[^\x20-\x7e]/.test(value) || /[\r\n]/.test(value)) return 'Use printable characters without line breaks.';
    if (value.length > SNIPPET_STRING_MAX) return `Use at most ${SNIPPET_STRING_MAX} characters.`;
    if (!SNIPPET_STRING_VALUE.test(value)) return 'Use only letters, digits and . _ : / -';
    const minLength = variable.min_length ?? 0;
    const maxLength = variable.max_length ?? SNIPPET_STRING_MAX;
    if (value.length < minLength) return `Use at least ${minLength} characters.`;
    if (value.length > maxLength) return `Use at most ${maxLength} characters.`;
    if (variable.pattern) {
      try {
        if (!new RegExp(`^(?:${variable.pattern})$`).test(value)) return 'Does not match the required format.';
      } catch {
        return 'This variable has an unsupported pattern.';
      }
    }
    return null;
  }
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    return variable.type === 'integer' ? 'Enter a whole number.' : 'Enter a number.';
  }
  if (variable.type === 'integer' && !Number.isInteger(value)) return 'Enter a whole number.';
  if (variable.min !== null && value < variable.min) return `Must be at least ${variable.min}.`;
  if (variable.max !== null && value > variable.max) return `Must be at most ${variable.max}.`;
  return null;
}

/**
 * Turn typed text into the value the API expects, or say why it cannot be.
 * Integer and float fields keep text until it parses, so a half-typed number
 * is reported rather than silently coerced.
 */
export function parseSnippetInput(
  variable: SnippetVariable,
  raw: string
): { value: string | number | undefined; problem: string | null } {
  const text = raw.trim();
  if (variable.type === 'integer') {
    if (text === '') return { value: undefined, problem: validateSnippetValue(variable, undefined) };
    if (!/^[+-]?\d+$/.test(text)) return { value: undefined, problem: 'Enter a whole number.' };
    const value = Number(text);
    if (!Number.isSafeInteger(value)) return { value: undefined, problem: 'Enter a smaller whole number.' };
    return { value, problem: validateSnippetValue(variable, value) };
  }
  if (variable.type === 'float') {
    if (text === '') return { value: undefined, problem: validateSnippetValue(variable, undefined) };
    if (!/^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$/.test(text)) return { value: undefined, problem: 'Enter a number.' };
    const value = Number(text);
    return { value, problem: Number.isFinite(value) ? validateSnippetValue(variable, value) : 'Enter a number.' };
  }
  const value = raw === '' ? undefined : raw;
  return { value, problem: validateSnippetValue(variable, value) };
}

/**
 * Validate a whole form. Returns the typed values to send and, per variable
 * name, the first problem found; ``values`` is complete only when ``errors``
 * is empty.
 */
export function validateSnippetVariables(
  variables: SnippetVariable[],
  values: Record<string, unknown>
): { values: SnippetVariableValues; errors: Record<string, string> } {
  const typed: SnippetVariableValues = {};
  const errors: Record<string, string> = {};
  for (const variable of variables) {
    let supplied: unknown = values[variable.name];
    if (typeof supplied === 'string' && variable.type !== 'string') {
      supplied = parseSnippetInput(variable, supplied).value;
    } else if (typeof supplied === 'string') {
      supplied = supplied.trim();
    }
    if ((supplied === undefined || supplied === null) && variable.default !== null && variable.default !== undefined) {
      supplied = variable.default;
    }
    const problem = validateSnippetValue(variable, supplied);
    if (problem) {
      errors[variable.name] = problem;
    } else if (supplied !== undefined && supplied !== null) {
      typed[variable.name] = supplied as string | number;
    }
  }
  return { values: typed, errors };
}

// ---------------------------------------------------------------------------
// Runs on a node console
// ---------------------------------------------------------------------------

/** Per-launch console attachment nonce: 32 lower-case hex characters (#429). */
export const ATTACHMENT_NONCE_RE = /^[0-9a-f]{32}$/;

/**
 * A fresh attachment nonce for one built-in console launch or reload. The
 * canvas sends it on the HTML5 URL and hands it to the runner, so two
 * windows of the same account never resolve to each other's console relay.
 * `crypto.getRandomValues` works on plain-HTTP lab origins, where
 * `crypto.randomUUID` is unavailable.
 */
export function newAttachmentNonce(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
}

export type SnippetEligibleOptions = {
  signal?: AbortSignal;
  /** The console tab's `attachment` nonce; omit only for legacy callers. */
  attachment?: string | null;
  /** Also list definitions outside the node's template allowlist or image match (#463). */
  showAll?: boolean;
};

export async function loadEligibleSnippets(
  labId: string,
  nodeId: number,
  console: SnippetConsoleRole,
  options?: SnippetEligibleOptions | AbortSignal
): Promise<EligibleSnippets> {
  const resolved: SnippetEligibleOptions = options instanceof AbortSignal ? { signal: options } : (options ?? {});
  const params = new URLSearchParams({ console });
  if (resolved.attachment) params.set('attachment', resolved.attachment);
  if (resolved.showAll) params.set('show_all', 'true');
  return apiGetDataWithSignal<EligibleSnippets>(
    `${nodeSnippetsUrl(labId, nodeId)}?${params.toString()}`,
    resolved.signal
  );
}

export type SnippetPreviewRequest = {
  variables: SnippetVariableValues;
  revision: string;
  console: SnippetConsoleRole;
  /** Explicit override for an out-of-scope definition (#463). */
  show_all?: boolean;
};

export async function previewSnippet(
  labId: string,
  nodeId: number,
  snippetId: string,
  body: SnippetPreviewRequest,
  signal?: AbortSignal
): Promise<SnippetPreview> {
  return apiGetDataWithSignal<SnippetPreview>(
    `${nodeSnippetsUrl(labId, nodeId)}/${encodeURIComponent(snippetId)}/preview`,
    signal,
    body
  );
}

export type SnippetStartRequest = SnippetPreviewRequest & {
  /** Id of the caller's attached relay session, as the eligibility response reported it. */
  console_session: string;
  /** Node runtime generation the eligibility response reported. */
  runtime_generation: string;
};

export async function startSnippetRun(
  labId: string,
  nodeId: number,
  snippetId: string,
  body: SnippetStartRequest
): Promise<SnippetRun> {
  const response = await apiRequest<SnippetRun>(
    `${nodeSnippetsUrl(labId, nodeId)}/${encodeURIComponent(snippetId)}/runs`,
    { method: 'POST', body, suppressToast: true }
  );
  return response.data;
}

export async function loadSnippetRun(labId: string, runId: string, signal?: AbortSignal): Promise<SnippetRun> {
  return apiGetDataWithSignal<SnippetRun>(runUrl(labId, runId), signal);
}

export async function cancelSnippetRun(labId: string, runId: string): Promise<SnippetRun> {
  const response = await apiRequest<SnippetRun>(`${runUrl(labId, runId)}/cancel`, {
    method: 'POST',
    suppressToast: true
  });
  return response.data;
}

export async function listSnippetRuns(
  labId: string,
  filter: SnippetRunFilter = {},
  signal?: AbortSignal
): Promise<SnippetRun[]> {
  const params = new URLSearchParams();
  if (filter.node_id !== undefined && filter.node_id !== null) params.set('node_id', String(filter.node_id));
  if (filter.snippet_id) params.set('snippet_id', filter.snippet_id);
  if (filter.status) params.set('status', filter.status);
  const query = params.toString();
  return apiGetDataWithSignal<SnippetRun[]>(`${runsUrl(labId)}${query ? `?${query}` : ''}`, signal);
}

export async function deleteSnippetRun(labId: string, runId: string): Promise<void> {
  await apiRequest(runUrl(labId, runId), { method: 'DELETE', suppressToast: true });
}

/** Same-origin download URL of one published capture. */
export function snippetFileUrl(labId: string, runId: string, name: string): string {
  return `/api${runUrl(labId, runId)}/files/${encodeURIComponent(name)}`;
}

export async function loadSnippetFileContent(
  labId: string,
  runId: string,
  name: string,
  signal?: AbortSignal
): Promise<SnippetFileContent> {
  return apiGetDataWithSignal<SnippetFileContent>(`${runUrl(labId, runId)}/files/${encodeURIComponent(name)}/content`, signal);
}

async function apiGetDataWithSignal<T>(
  path: string,
  signal?: AbortSignal,
  body?: Record<string, unknown>
): Promise<T> {
  const response = await apiRequest<T>(path, {
    method: body === undefined ? 'GET' : 'POST',
    body,
    signal,
    retry: 0,
    suppressToast: true
  });
  return response.data;
}

// ---------------------------------------------------------------------------
// Definition library (administrators)
// ---------------------------------------------------------------------------

const LIBRARY_URL = '/library/snippets';

export async function listSnippetLibrary(): Promise<SnippetLibrary> {
  const response = await apiRequest<SnippetLibrary>(LIBRARY_URL, { suppressToast: true });
  return response.data;
}

export async function loadSnippet(id: string): Promise<SnippetLibraryDetail> {
  const response = await apiRequest<SnippetLibraryDetail>(`${LIBRARY_URL}/${encodeURIComponent(id)}`, {
    suppressToast: true
  });
  return response.data;
}

/** Create (``id`` null) or replace a custom definition from YAML text. */
export async function saveSnippet(id: string | null, yaml: string): Promise<SnippetLibraryDetail> {
  const response = await apiRequest<SnippetLibraryDetail>(
    id === null ? LIBRARY_URL : `${LIBRARY_URL}/${encodeURIComponent(id)}`,
    { method: id === null ? 'POST' : 'PUT', body: { yaml }, suppressToast: true }
  );
  return response.data;
}

/** Create a custom definition from YAML text, with the server's own words for what it did (created or replaced). */
export async function createSnippetWithMessage(yaml: string): Promise<{ id: string; message: string }> {
  const response = await apiRequest<SnippetLibraryDetail>(LIBRARY_URL, {
    method: 'POST', body: { yaml }, suppressToast: true
  });
  return { id: response.data.id, message: response.message };
}

export async function deleteSnippet(id: string): Promise<void> {
  await apiRequest(`${LIBRARY_URL}/${encodeURIComponent(id)}`, { method: 'DELETE', suppressToast: true });
}

export async function importSnippets(file: File, overwrite: boolean): Promise<SnippetImportResult> {
  const body = new FormData();
  body.append('file', file);
  body.append('overwrite', overwrite ? '1' : '0');
  const response = await apiRequest<SnippetImportResult>(`${LIBRARY_URL}/import`, {
    method: 'POST',
    body,
    suppressToast: true
  });
  return response.data;
}

/** Download URL of every definition (``id`` omitted) or of one. */
export function snippetExportUrl(id?: string): string {
  return `/api${LIBRARY_URL}${id === undefined ? '' : `/${encodeURIComponent(id)}`}/export`;
}

/** Download URL of a definition file that failed validation, for inspection. */
export function invalidSnippetExportUrl(filename: string): string {
  return `/api${LIBRARY_URL}/files/${encodeURIComponent(filename)}/export`;
}

/** Remove a custom definition file that failed validation. */
export async function deleteInvalidSnippet(filename: string): Promise<void> {
  await apiRequest(`${LIBRARY_URL}/files/${encodeURIComponent(filename)}`, {
    method: 'DELETE',
    suppressToast: true
  });
}

// ---------------------------------------------------------------------------
// Presentation helpers
// ---------------------------------------------------------------------------

const REASON_TEXT: Record<string, string> = {
  cancelled: 'The run was cancelled.',
  prompt_timeout: 'No command prompt appeared in time. Make sure the console is at a CLI prompt.',
  login_required: 'The console is waiting at a login prompt. Sign in on the console, then run the snippet again.',
  privilege_required: 'Privileged EXEC (enable) access is required. Enter enable mode on the console, then run the snippet again.',
  config_mode: 'The console is in configuration mode and this snippet does not leave it. Exit configuration mode, then run the snippet again.',
  unexpected_paging: 'The console is paging output. Press q or Space at the console, then run the snippet again.',
  unrecognized_prompt: 'The console is not at a prompt this snippet recognizes.',
  command_error: 'The device reported an error.',
  incomplete_capture: 'The response ended before its expected final line, so nothing was saved for that step.',
  echo_missing: 'The command echo could not be found, so the response could not be separated reliably.',
  output_limit: 'The response exceeded the output limit.',
  run_timeout: 'The run exceeded its time limit.',
  console_disconnected: 'The console session closed during the run.',
  backend_restarted: 'The backend restarted during the run.',
  console_busy: 'Another snippet is already running on this console.',
  console_not_attached: 'Open the built-in console for this node first.',
  console_replaced: 'The console session changed. Refresh, then start again.',
  console_unresponsive: 'The console stopped accepting input during the run.',
  console_not_idle:
    'The console is not at an idle command prompt. Press Enter at the console, or finish the command line, so the prompt shows on its own, then run the snippet again.',
  run_active: 'Cancel the snippet run before deleting it.',
  internal_error: 'The run ended because of an unexpected server error.',
  runtime_changed: 'The node was stopped or restarted. Start it, then run the snippet again.',
  stale_revision: 'The snippet definition changed. Refresh the preview, then start again.',
  snippet_ineligible: 'This snippet is not enabled for the node.',
  feature_disabled: 'Console snippets are disabled on this instance.',
  node_stopped: 'Start the node before running a snippet.',
  console_not_telnet: 'This console is not a text (telnet) console.',
  console_unavailable: 'The node has no console session of that kind.',
  no_snippets: 'No snippets are enabled for this node.',
  invalid_variables: 'Check the highlighted fields.'
};

/** The server's message when it sent one, else the standard text for a reason code. */
export function describeSnippetReason(reason: string | null | undefined, message?: string | null): string {
  if (message) return message;
  if (!reason) return '';
  return REASON_TEXT[reason] ?? reason.replace(/_/g, ' ');
}

const STATUS_LABEL: Record<SnippetRunStatus, string> = {
  running: 'Running',
  succeeded: 'Succeeded',
  failed: 'Failed',
  cancelled: 'Cancelled',
  interrupted: 'Interrupted'
};

export function snippetStatusLabel(status: SnippetRunStatus): string {
  return STATUS_LABEL[status] ?? status;
}

/** Whether a run can be deleted: only one that is no longer running. */
export function snippetRunIsFinished(run: Pick<SnippetRun, 'status'>): boolean {
  return run.status !== 'running';
}

/** One word for how far a dispatched command got. */
export function snippetDispatchLabel(status: SnippetDispatchStatus | 'not_sent'): string {
  switch (status) {
    case 'done':
      return 'Sent';
    case 'failed':
      return 'Failed';
    case 'pending':
      return 'In flight';
    case 'unknown':
      return 'Unconfirmed';
    default:
      return 'Not sent';
  }
}

/** One line per plan step: the command, or the pause. */
export function snippetStepText(step: SnippetRunStep): string {
  if (step.kind === 'wait') return `wait ${step.seconds}s`;
  return step.when_mode ? `${step.command}  (only in ${step.when_mode} mode)` : String(step.command);
}

/** Short text for the output cap. */
export function snippetOutputLimitLabel(maxBytes: number): string {
  return maxBytes >= 1024 * 1024 ? `${Math.round(maxBytes / (1024 * 1024))} MiB` : `${Math.round(maxBytes / 1024)} KiB`;
}
