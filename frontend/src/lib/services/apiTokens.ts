// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/*
 * Personal access tokens for the MCP endpoint (#438).
 *
 * Typed helpers behind the account "Personal access tokens" section
 * (components/profile/ApiTokens.svelte): the requests, tolerant parsing of
 * entries and endpoint settings, draft validation, the client-neutral
 * examples and the connection check, whose classification keeps invalid
 * credentials, a refused role, missing permission, throttling, a disabled
 * endpoint and an unavailable one apart.
 *
 * A secret arrives on the creation response, or is pasted to be tested, and
 * leaves only as that test's `Authorization` header. Nothing here writes to
 * browser storage or logs.
 */

import { goto } from '$app/navigation';
import { browser } from '$app/environment';
import { ApiError } from '$lib/api';
import { authStore } from '$lib/stores/session';

const TOKENS_PATH = '/api/account/api-tokens';

/** Granted to every token; the UI shows it checked and locked. */
export const READ_SCOPE = 'labs:read';
export const ADMIN_SCOPE = 'admin';
export const MAX_TOKEN_NAME_LENGTH = 64;
export const MAX_LAB_PREFIX_LENGTH = 255;
/** Stand-in for the secret in every copyable example. */
export const TOKEN_PLACEHOLDER = '<NOVA_VE_TOKEN>';
/** The backend mounts Streamable HTTP here (same origin as the app). */
export const MCP_ENDPOINT_PATH = '/mcp';
/** Newest revision with an `initialize` handshake — what the examples speak. */
export const EXAMPLE_PROTOCOL_VERSION = '2025-11-25';
export const MIN_EXPIRY_DAYS = 1;
export const MAX_EXPIRY_DAYS = 365;
export const DEFAULT_EXPIRY_DAYS = 30;
export const EXPIRY_PRESETS: readonly number[] = [7, 30, 90, 365];

// --- Scopes -----------------------------------------------------------------

export interface TokenScopeInfo {
  id: string;
  label: string;
  description: string;
  /** What holding this scope also grants (the backend's `implies`). */
  implies: readonly string[];
  /** False when the signed-in account's role cannot hold it; null = not reported. */
  available: boolean | null;
}

/**
 * Built-in catalog in the backend's canonical order. The read scope is the
 * default; every other grant is an explicit opt-in. A server-published
 * catalog (see `scopeCatalog`) replaces the descriptions when present.
 */
export const TOKEN_SCOPES: readonly TokenScopeInfo[] = [
  {
    id: 'labs:read',
    label: 'Read labs',
    description:
      'List folders and labs; read topologies, nodes, interfaces, links, networks, runtime state and the placeable template catalog.',
    implies: [],
    available: null
  },
  {
    id: 'labs:write',
    label: 'Edit topology',
    description:
      'Everything in labs:read, plus creating, moving and deleting labs and editing folders, metadata, nodes, networks, links and layout.',
    implies: ['labs:read'],
    available: null
  },
  {
    id: 'nodes:run',
    label: 'Operate nodes',
    description: "Everything in labs:read, plus starting, stopping and wiping nodes and reconciling a lab's runtime state.",
    implies: ['labs:read'],
    available: null
  },
  {
    id: 'console:config',
    label: 'Console and config',
    description:
      'Everything in labs:read, plus console output, console snippets, startup and running configurations, recordings and packet capture.',
    implies: ['labs:read'],
    available: null
  },
  {
    id: ADMIN_SCOPE,
    label: 'Administer',
    description:
      'Administrative endpoints: users, compute hosts, system logs and settings, and the template and image library. Only effective while the account is an administrator.',
    implies: [],
    available: null
  }
];

// --- Small readers ----------------------------------------------------------

function record(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function bool(value: unknown): boolean | null {
  return typeof value === 'boolean' ? value : null;
}

function text(value: unknown): string | null {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed === '' ? null : trimmed;
  }
  return typeof value === 'number' && Number.isFinite(value) ? String(value) : null;
}

function firstText(...values: unknown[]): string | null {
  for (const value of values) {
    const item = text(value);
    if (item !== null) return item;
  }
  return null;
}

function firstBool(...values: unknown[]): boolean | null {
  for (const value of values) {
    const item = bool(value);
    if (item !== null) return item;
  }
  return null;
}

function stringList(value: unknown): string[] | null {
  if (!Array.isArray(value)) return null;
  return value.map(text).filter((item): item is string => item !== null);
}

function positiveInt(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? Math.floor(value) : null;
}

/** Scope ids are strings; anything else in the list is dropped. */
function scopeId(value: unknown): string | null {
  return typeof value === 'string' && value.trim() !== '' ? value.trim() : null;
}

// --- Endpoint settings ------------------------------------------------------

/**
 * What the instance tells a signed-in user about the MCP endpoint and its
 * token policy. Every field is optional: the backend reports the switch and
 * the capabilities through `GET …/api-tokens/connection`, and the configured
 * (possibly restart-pending) values through `GET /api/system/settings`.
 */
export interface McpEndpointSettings {
  /** The switch the running backend serves; null when not reported. */
  enabled: boolean | null;
  /** The persisted switch while it differs from `enabled` (a restart is pending); else null. */
  configuredEnabled: boolean | null;
  /** Advertised endpoint path or URL, e.g. `/mcp`. */
  endpoint: string | null;
  assistantEnabled: boolean | null;
  /** The assistant has a model endpoint and model configured. */
  assistantConfigured: boolean | null;
  /** Account roles the endpoint admits; empty admits nobody, null = not reported. */
  allowedRoles: string[] | null;
  scopes: TokenScopeInfo[] | null;
  defaultScopes: string[] | null;
  minExpiryDays: number | null;
  maxExpiryDays: number | null;
  defaultExpiryDays: number | null;
  maxActiveTokens: number | null;
  maxCreationsPerWindow: number | null;
  windowSeconds: number | null;
}

function parseScopeCatalog(value: unknown): TokenScopeInfo[] | null {
  if (!Array.isArray(value)) return null;
  const scopes: TokenScopeInfo[] = [];
  for (const item of value) {
    const id = scopeId(item);
    if (id !== null) {
      scopes.push({ id, label: id, description: '', implies: [], available: null });
      continue;
    }
    const scope = record(item);
    const scopeIdValue = scope ? firstText(scope.name, scope.id, scope.key) : null;
    if (!scope || scopeIdValue === null) continue;
    scopes.push({
      id: scopeIdValue,
      label: firstText(scope.label, scope.title) ?? scopeIdValue,
      description: text(scope.description) ?? '',
      implies: stringList(scope.implies) ?? [],
      available: firstBool(scope.available, scope.granted)
    });
  }
  return scopes;
}

const NO_SETTINGS: McpEndpointSettings = {
  enabled: null,
  configuredEnabled: null,
  endpoint: null,
  assistantEnabled: null,
  assistantConfigured: null,
  allowedRoles: null,
  scopes: null,
  defaultScopes: null,
  minExpiryDays: null,
  maxExpiryDays: null,
  defaultExpiryDays: null,
  maxActiveTokens: null,
  maxCreationsPerWindow: null,
  windowSeconds: null
};

/** Settings with only the given facts known; the rest read as "not reported". */
export function mcpSettings(overrides: Partial<McpEndpointSettings> = {}): McpEndpointSettings {
  return { ...NO_SETTINGS, ...overrides };
}

/**
 * Read the settings from whichever shape the backend uses: a connection
 * payload (`endpoint`, `capabilities`), the `lab_automation` block of system
 * settings (`mcp_enabled`, `mcp_effective`, …) or a plain settings object.
 * Returns null when nothing recognizable is present, so "not reported" stays
 * distinguishable from "disabled".
 */
export function parseMcpSettings(source: unknown): McpEndpointSettings | null {
  const data = record(source);
  if (!data) return null;
  const endpoint = record(data.endpoint);
  const capabilities = record(data.capabilities);
  const limits = record(capabilities?.limits);
  const settings = mcpSettings({
    enabled: firstBool(endpoint?.enabled, data.mcp_effective, data.enabled_effective, data.enabled, data.mcp_enabled),
    configuredEnabled: firstBool(data.mcp_enabled, data.configured_enabled),
    endpoint: firstText(endpoint?.path, endpoint?.url, data.path, data.endpoint),
    assistantEnabled: firstBool(data.assistant_effective, data.assistant_enabled),
    assistantConfigured: bool(data.assistant_configured),
    allowedRoles: stringList(data.allowed_roles ?? data.mcp_allowed_roles),
    scopes: parseScopeCatalog(capabilities?.scopes ?? data.scopes),
    defaultScopes: stringList(capabilities?.default_scopes ?? data.default_scopes),
    minExpiryDays: positiveInt(limits?.min_expiry_days ?? data.min_expires_in_days),
    maxExpiryDays: positiveInt(limits?.max_expiry_days ?? data.max_expires_in_days),
    defaultExpiryDays: positiveInt(capabilities?.default_expiry_days ?? data.default_expiry_days),
    maxActiveTokens: positiveInt(limits?.max_active_tokens ?? data.max_active_tokens),
    maxCreationsPerWindow: positiveInt(limits?.max_creations_per_window ?? data.max_creations_per_window),
    windowSeconds: positiveInt(limits?.window_seconds ?? data.window_seconds)
  });
  if (Object.values(settings).every((value) => value === null)) return null;
  return settings;
}

/** The `lab_automation` block of `GET /api/system/settings`, when published. */
export function settingsFromSystemSettings(data: unknown): McpEndpointSettings | null {
  const holder = record(data);
  if (!holder) return null;
  for (const key of ['lab_automation', 'mcp', 'mcp_endpoint']) {
    if (key in holder) {
      const parsed = parseMcpSettings(holder[key]);
      if (parsed) return parsed;
    }
  }
  return null;
}

/**
 * Overlay what a later source reported onto an earlier one. The connection
 * check observed the running endpoint, so its `enabled` wins; system
 * settings contribute the configured switch and the assistant state.
 */
export function mergeMcpSettings(base: McpEndpointSettings | null, extra: McpEndpointSettings | null): McpEndpointSettings | null {
  if (!base) return extra;
  if (!extra) return base;
  return {
    ...base,
    ...Object.fromEntries(Object.entries(extra).filter(([, value]) => value !== null))
  };
}

/** Scope catalog to render: the server's when it publishes one, else the built-in list. */
export function scopeCatalog(settings: McpEndpointSettings | null): readonly TokenScopeInfo[] {
  const published = settings?.scopes;
  if (!published || published.length === 0) return TOKEN_SCOPES;
  const builtIn = new Map(TOKEN_SCOPES.map((scope) => [scope.id, scope]));
  const merged = published.map((scope) => {
    const known = builtIn.get(scope.id);
    return {
      ...scope,
      label: known && scope.label === scope.id ? known.label : scope.label,
      description: scope.description || known?.description || '',
      implies: scope.implies.length > 0 ? scope.implies : (known?.implies ?? [])
    };
  });
  // Keep the read scope first; it is the locked default.
  return [...merged.filter((scope) => scope.id === READ_SCOPE), ...merged.filter((scope) => scope.id !== READ_SCOPE)];
}

/** Display info for a scope id; unknown ids fall back to the id itself. */
export function describeScope(id: string, settings: McpEndpointSettings | null): TokenScopeInfo {
  return scopeCatalog(settings).find((scope) => scope.id === id) ?? { id, label: id, description: '', implies: [], available: null };
}

// --- Token entries ----------------------------------------------------------

export interface ApiTokenEntry {
  id: string;
  name: string;
  /** Public, stored prefix of the secret, e.g. `nova_pat_9f3a1c7e5b2d`. */
  prefix: string;
  scopes: string[];
  /** ISO; every token expires. */
  expires_at: string | null;
  /** ISO of the last authenticated use; null = never used. */
  last_used_at: string | null;
  /** ISO once revoked; null while the token is live. */
  revoked_at: string | null;
  /** LABS_DIR-relative folder or lab file, stored without a leading slash; null = unrestricted. */
  lab_prefix: string | null;
  /** The secret — present only on the creation response, never on list reads. */
  token?: string;
}

export type ApiTokenCreateRequest = {
  name: string;
  scopes: string[];
  expires_in_days: number;
  lab_prefix?: string;
};

/** Deduplicated scope ids with the read scope first, as the server stores them. */
export function normalizeScopes(scopes: unknown): string[] {
  const ids = new Set<string>();
  for (const item of Array.isArray(scopes) ? scopes : []) {
    const id = scopeId(item);
    if (id !== null) ids.add(id);
  }
  ids.delete(READ_SCOPE);
  return [READ_SCOPE, ...ids];
}

export function parseTokenEntry(value: unknown): ApiTokenEntry | null {
  const entry = record(value);
  if (!entry) return null;
  const id = firstText(entry.id, entry.token_id);
  if (id === null) return null;
  return {
    id,
    name: text(entry.name) ?? 'Untitled token',
    prefix: text(entry.prefix) ?? '',
    scopes: normalizeScopes(entry.scopes),
    expires_at: text(entry.expires_at),
    last_used_at: text(entry.last_used_at),
    revoked_at: text(entry.revoked_at),
    lab_prefix: firstText(entry.lab_prefix, entry.folder),
    ...(typeof entry.token === 'string' && entry.token !== '' ? { token: entry.token } : {})
  };
}

/** Accepts a bare array (the list response), `{tokens: [...]}` or a single entry. */
export function parseTokenList(data: unknown): ApiTokenEntry[] {
  if (Array.isArray(data)) {
    return data.map(parseTokenEntry).filter((entry): entry is ApiTokenEntry => entry !== null);
  }
  const wrapper = record(data);
  if (!wrapper) return [];
  for (const key of ['tokens', 'items', 'results']) {
    if (Array.isArray(wrapper[key])) return parseTokenList(wrapper[key]);
  }
  const single = parseTokenEntry(wrapper);
  return single ? [single] : [];
}

export type TokenStatus = 'active' | 'expired' | 'revoked';

export function parseDate(value: string | null | undefined): number | null {
  if (!value) return null;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms : null;
}

export function tokenStatus(entry: Pick<ApiTokenEntry, 'expires_at' | 'revoked_at'>, now = Date.now()): TokenStatus {
  if (entry.revoked_at) return 'revoked';
  const expires = parseDate(entry.expires_at);
  return expires !== null && expires <= now ? 'expired' : 'active';
}

const STATUS_RANK: Record<TokenStatus, number> = { active: 0, expired: 1, revoked: 2 };

/** Live tokens first, then expired, then revoked; the server order holds within a group. */
export function sortTokens(tokens: readonly ApiTokenEntry[], now = Date.now()): ApiTokenEntry[] {
  return [...tokens].sort((a, b) => STATUS_RANK[tokenStatus(a, now)] - STATUS_RANK[tokenStatus(b, now)]);
}

/** Localized `12 Nov 2026, 10:30`; `—` when absent or unparsable. */
export function formatTokenDate(value: string | null | undefined): string {
  const ms = parseDate(value);
  if (ms === null) return '—';
  return new Date(ms).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

/**
 * `in 3 days`, `in 2 hours`, `3 days ago` in the largest unit that fits;
 * anything under a minute reads as `now`. '' when unknown.
 */
export function describeRelative(value: string | null | undefined, now = Date.now()): string {
  const ms = parseDate(value);
  if (ms === null) return '';
  const delta = ms - now;
  const minutes = Math.floor(Math.abs(delta) / 60_000);
  if (minutes < 1) return delta >= 0 ? 'now' : 'just now';
  const plural = (count: number, unit: string) => `${count} ${unit}${count === 1 ? '' : 's'}`;
  let span: string;
  if (minutes < 60) span = plural(minutes, 'minute');
  else if (minutes < 23.5 * 60) span = plural(Math.round(minutes / 60), 'hour');
  else span = plural(Math.round(minutes / 1_440), 'day');
  return delta >= 0 ? `in ${span}` : `${span} ago`;
}

/** The stored restriction (`training/bgp.json`) as the UI writes paths (`/training/bgp.json`). */
export function displayLabPrefix(value: string | null | undefined): string | null {
  const path = text(value);
  return path ? (path.startsWith('/') ? path : `/${path}`) : null;
}

/** The copy under a token's name: lifetime and last use, one line each. */
export function describeTokenLifetimes(entry: ApiTokenEntry, now = Date.now()): { expiry: string; lastUse: string } {
  const expires = parseDate(entry.expires_at);
  const expiry = expires === null ? 'No expiry recorded' : `Expires ${formatTokenDate(entry.expires_at)} (${describeRelative(entry.expires_at, now)})`;
  const lastUse = entry.last_used_at ? `Last used ${formatTokenDate(entry.last_used_at)}` : 'Never used';
  return { expiry, lastUse };
}

// --- Draft ------------------------------------------------------------------

export interface TokenDraft {
  name: string;
  /** Explicit opt-in scope ids; the read scope is implicit. */
  scopes: string[];
  /** Days until expiry; every token expires. */
  expiresInDays: number;
  /** Folder or lab restriction as typed; '' = unrestricted. */
  labPrefix: string;
}

export type TokenDraftErrors = Partial<Record<'name' | 'scopes' | 'expiry' | 'lab_prefix', string>>;

export interface TokenDraftLimits {
  minExpiryDays?: number | null;
  maxExpiryDays?: number | null;
}

/** Presets that fit the published policy; the bounds themselves when no preset fits. */
export function expiryOptions(limits: { minExpiryDays?: number | null; maxExpiryDays?: number | null } = {}): number[] {
  const min = positiveInt(limits.minExpiryDays) ?? MIN_EXPIRY_DAYS;
  const max = positiveInt(limits.maxExpiryDays) ?? MAX_EXPIRY_DAYS;
  if (max < min) return [];
  const fitting = EXPIRY_PRESETS.filter((days) => days >= min && days <= max);
  if (fitting.length > 0) return fitting;
  return [...new Set([min, max])];
}

export function expiryLabel(days: number): string {
  if (days % 365 === 0) {
    const years = days / 365;
    return `${years} year${years === 1 ? '' : 's'}`;
  }
  return `${days} day${days === 1 ? '' : 's'}`;
}

export type LabPrefixResult = { ok: true; value: string | null } | { ok: false; error: string };

/**
 * The restriction as the UI sends it: an absolute-looking path with one
 * leading slash, no trailing slash, no `.`/`..` segments. The server stores
 * it relative to the labs directory and checks that the account can open
 * it. Empty and `/` both mean every lab, sent as no restriction at all.
 */
export function normalizeLabPrefix(value: string): LabPrefixResult {
  const trimmed = value.trim();
  if (trimmed === '') return { ok: true, value: null };
  if (/[?#\\\u0000-\u001f\u007f]/.test(trimmed)) {
    return { ok: false, error: 'Use a plain path: no ? # \\ or control characters.' };
  }
  const segments = trimmed.split('/').filter((segment) => segment !== '');
  if (segments.some((segment) => segment === '.' || segment === '..')) {
    return { ok: false, error: 'The path cannot contain . or .. segments.' };
  }
  if (segments.length === 0) return { ok: true, value: null };
  const path = `/${segments.join('/')}`;
  if (path.length > MAX_LAB_PREFIX_LENGTH) {
    return { ok: false, error: `Keep the path under ${MAX_LAB_PREFIX_LENGTH} characters.` };
  }
  return { ok: true, value: path };
}

export interface TokenDraftValidation {
  errors: TokenDraftErrors;
  /** The request body once the draft is valid; null otherwise. */
  body: ApiTokenCreateRequest | null;
}

export function validateTokenDraft(draft: TokenDraft, limits: TokenDraftLimits = {}): TokenDraftValidation {
  const errors: TokenDraftErrors = {};
  const name = draft.name.trim();
  if (!name) errors.name = 'Give the token a name so you can recognize it later.';
  else if (name.length > MAX_TOKEN_NAME_LENGTH) errors.name = `Keep the name under ${MAX_TOKEN_NAME_LENGTH} characters.`;
  // The server counts control characters as invisible: refuse them here too.
  else if (/[\u0000-\u001f\u007f]/.test(name)) errors.name = 'The name cannot contain control characters.';

  const days = draft.expiresInDays;
  const min = positiveInt(limits.minExpiryDays) ?? MIN_EXPIRY_DAYS;
  const max = positiveInt(limits.maxExpiryDays) ?? MAX_EXPIRY_DAYS;
  if (!Number.isInteger(days) || days < min || days > max) {
    errors.expiry = min === max ? `This instance issues tokens for exactly ${expiryLabel(min)}.` : `Choose an expiry of ${min} to ${max} days.`;
  }

  const prefix = normalizeLabPrefix(draft.labPrefix);
  if (!prefix.ok) errors.lab_prefix = prefix.error;

  if (Object.keys(errors).length > 0) return { errors, body: null };
  return {
    errors,
    body: {
      name,
      scopes: normalizeScopes(draft.scopes),
      expires_in_days: days,
      ...(prefix.ok && prefix.value ? { lab_prefix: prefix.value } : {})
    }
  };
}

// --- Examples ---------------------------------------------------------------

/**
 * Absolute endpoint URL: the backend's advertisement when it carries a
 * scheme, else the advertised path (default `/mcp`) on the app's origin.
 */
export function mcpEndpointUrl(advertised: string | null | undefined, origin: string): string {
  const candidate = text(advertised);
  if (candidate && /^https?:\/\/\S+$/i.test(candidate)) return candidate;
  const path = candidate && candidate.startsWith('/') ? candidate : MCP_ENDPOINT_PATH;
  try {
    return new URL(path, origin).href;
  } catch {
    return path;
  }
}

/** Client-neutral server entry with a secret placeholder, as most clients configure Streamable HTTP. */
export function clientConfigExample(endpointUrl: string): string {
  return JSON.stringify(
    {
      mcpServers: {
        'nova-ve': {
          url: endpointUrl,
          headers: { Authorization: `Bearer ${TOKEN_PLACEHOLDER}` }
        }
      }
    },
    null,
    2
  );
}

/**
 * The read-only first calls from the quick start: the `initialize`
 * handshake, then `whoami`, which reports identity, effective scopes and
 * quota without touching a lab. Same placeholder, same headers.
 */
export function firstCallExample(endpointUrl: string, protocolVersion: string = EXAMPLE_PROTOCOL_VERSION): string {
  const initialize = JSON.stringify({
    jsonrpc: '2.0',
    id: 1,
    method: 'initialize',
    params: { protocolVersion, capabilities: {}, clientInfo: { name: 'curl', version: '1.0' } }
  });
  const whoami = JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: 'whoami', arguments: {} } });
  const common = [
    `  -H "Authorization: Bearer ${TOKEN_PLACEHOLDER}" \\`,
    "  -H 'Content-Type: application/json' \\",
    "  -H 'Accept: application/json, text/event-stream' \\"
  ];
  return [
    `curl --fail-with-body -sS ${endpointUrl} \\`,
    ...common,
    `  --data '${initialize}'`,
    '',
    `curl --fail-with-body -sS ${endpointUrl} \\`,
    ...common,
    `  -H 'MCP-Protocol-Version: ${protocolVersion}' \\`,
    `  --data '${whoami}'`
  ].join('\n');
}

// --- Connection check -------------------------------------------------------

export type ConnectionState =
  | 'ok'
  | 'disabled'
  | 'unauthorized'
  | 'role'
  | 'scope'
  | 'forbidden'
  | 'throttled'
  | 'unavailable'
  | 'failed';

export interface ConnectionIdentity {
  username: string | null;
  role: string | null;
  /** Effective scopes: the token's when a token was checked, else empty for a session. */
  scopes: string[] | null;
}

export interface ConnectionResult {
  state: ConnectionState;
  /** One-line headline. */
  title: string;
  /** What the outcome means and what to do next. */
  explanation: string;
  /** Server-provided detail, when any. */
  detail: string | null;
  httpStatus: number | null;
  /** Which credential the backend verified: `session` or `token`. */
  auth: 'session' | 'token' | null;
  identity: ConnectionIdentity | null;
  /** The verified token's public facts, when a token was checked. */
  token: { name: string | null; prefix: string | null; expiresAt: string | null } | null;
  /** Advertised endpoint path, e.g. `/mcp`. */
  endpoint: string | null;
  /** The endpoint switch as the running backend reported it; null = not reported. */
  endpointEnabled: boolean | null;
  /** Settings and capabilities learned from the check. */
  settings: McpEndpointSettings | null;
  /** When the check finished (ISO). */
  checkedAt: string;
}

const CONNECTION_COPY: Record<ConnectionState, { title: string; explanation: string }> = {
  ok: {
    title: 'Credential accepted',
    explanation:
      'The REST API accepted the credential and reports the MCP endpoint as available to it. This does not test the /mcp transport itself: a client’s network path, TLS, the reverse proxy and the Origin policy are not exercised.'
  },
  disabled: {
    title: 'MCP endpoint disabled',
    explanation: 'The credential is valid, but the MCP endpoint is turned off on this instance. Tokens can be created and listed; no client can connect until an administrator enables it.'
  },
  unauthorized: {
    title: 'Invalid credentials (401)',
    explanation: 'The credential was not accepted: it is mistyped, expired or revoked, or its account can no longer sign in. Give the client a new, unexpired token.'
  },
  role: {
    title: 'Role not allowed (403)',
    explanation: 'The token is valid, but its account’s role may not use the MCP endpoint. Ask an administrator.'
  },
  scope: {
    title: 'No usable permission',
    explanation: 'The token is valid, but the permissions it was granted do not allow this. Create a token with the permissions the client needs.'
  },
  forbidden: {
    title: 'Insufficient permission (403)',
    explanation: 'The credentials are valid, but this request is not permitted for them. Review the detail below or ask an administrator.'
  },
  throttled: {
    title: 'Too many invalid attempts (429)',
    explanation: 'Too many refused credentials came from this address, so this one was not checked. Wait, then test it again.'
  },
  unavailable: {
    title: 'Endpoint unavailable',
    explanation: 'The backend could not be reached or does not offer the check. Check that it is running and reachable from here, then try again.'
  },
  failed: {
    title: 'Connection check failed',
    explanation: 'The check did not complete. Review the detail below, then try again.'
  }
};

const DISABLED_REASONS = new Set(['disabled', 'mcp_disabled', 'feature_disabled', 'endpoint_disabled', 'mcp_endpoint_disabled']);
const UNAUTHORIZED_REASONS = new Set(['invalid_credentials', 'unauthorized', 'invalid_token', 'token_invalid', 'not_authenticated', 'unknown', 'revoked', 'expired']);
const FORBIDDEN_REASONS = new Set(['forbidden', 'insufficient_permission', 'insufficient_permissions', 'permission_denied', 'session_required', 'origin_not_allowed']);
const UNAVAILABLE_REASONS = new Set(['unavailable', 'endpoint_unavailable', 'unreachable', 'not_found', 'not_mounted']);

export interface ConnectionClassification {
  state: ConnectionState;
  httpStatus: number | null;
  reason: string | null;
}

/** The HTTP status a refusal carries: the real one, else the envelope code on a 200. */
function statusOf(error: ApiError): number | null {
  if (error.statusCode >= 400) return error.statusCode;
  const code = error.responseCode;
  return typeof code === 'number' && code >= 400 ? code : error.statusCode > 0 ? error.statusCode : null;
}

/**
 * Map a failed check onto the outcomes the UI distinguishes: an explicit
 * "disabled" reason wins, then 429 (throttled), 401 (invalid credentials),
 * the role and scope refusals, any other 403 (insufficient permission), and
 * unreachable/5xx/404 (endpoint unavailable). A bare `TypeError` is `fetch`
 * rejecting before any response.
 */
export function classifyConnectionFailure(error: unknown): ConnectionClassification {
  if (!(error instanceof ApiError)) {
    return { state: error instanceof TypeError ? 'unavailable' : 'failed', httpStatus: null, reason: null };
  }
  const reason = firstText(error.reason, record(error.data)?.reason)?.toLowerCase() ?? null;
  const httpStatus = statusOf(error);
  if (reason && DISABLED_REASONS.has(reason)) return { state: 'disabled', httpStatus, reason };
  if (httpStatus === 429 || reason === 'authentication_throttled') return { state: 'throttled', httpStatus, reason };
  if (httpStatus === 401 || error.unauthorized || (reason && UNAUTHORIZED_REASONS.has(reason))) {
    return { state: 'unauthorized', httpStatus, reason };
  }
  if (reason === 'role_not_allowed') return { state: 'role', httpStatus, reason };
  if (reason === 'insufficient_scope') return { state: 'scope', httpStatus, reason };
  if (httpStatus === 403 || (reason && FORBIDDEN_REASONS.has(reason))) return { state: 'forbidden', httpStatus, reason };
  if (httpStatus === null || httpStatus === 404 || httpStatus >= 500 || (reason && UNAVAILABLE_REASONS.has(reason))) {
    return { state: 'unavailable', httpStatus, reason };
  }
  return { state: 'failed', httpStatus, reason };
}

export function connectionFailure(error: unknown, checkedAt: string = new Date().toISOString()): ConnectionResult {
  const { state, httpStatus, reason } = classifyConnectionFailure(error);
  const detail = error instanceof Error && error.message ? error.message : reason;
  return {
    state,
    ...CONNECTION_COPY[state],
    detail,
    httpStatus,
    auth: null,
    identity: null,
    token: null,
    endpoint: null,
    endpointEnabled: null,
    settings: null,
    checkedAt
  };
}

/**
 * A successful check's payload (HTTP 200). The backend answers for the
 * credential it saw — the signed-in session here — and reports the endpoint
 * switch; a switch that is off reads as "disabled", a refusal inside the
 * envelope is classified like the status it names.
 */
export function connectionFromPayload(data: unknown, checkedAt: string = new Date().toISOString()): ConnectionResult {
  const payload = record(data) ?? {};
  const endpoint = record(payload.endpoint);
  const endpointEnabled = bool(endpoint?.enabled) ?? bool(payload.enabled);
  if (payload.ok === false || payload.success === false) {
    const status = typeof payload.status === 'number' ? payload.status : null;
    const refusal = new ApiError(text(payload.message) ?? 'The connection check did not succeed.', {
      statusCode: status ?? 200,
      responseCode: typeof payload.code === 'number' ? payload.code : undefined,
      reason: firstText(payload.reason, payload.error, payload.state) ?? undefined,
      data: payload
    });
    return connectionFailure(refusal, checkedAt);
  }
  const who = record(payload.user) ?? record(payload.identity) ?? record(payload.whoami);
  const token = record(payload.token);
  const scopes = stringList(payload.scopes) ?? stringList(token?.scopes);
  const auth = text(payload.auth);
  const state: ConnectionState = endpointEnabled === false ? 'disabled' : 'ok';
  return {
    state,
    ...CONNECTION_COPY[state],
    detail: text(payload.message),
    httpStatus: 200,
    auth: auth === 'session' || auth === 'token' ? auth : null,
    identity: who ? { username: firstText(who.username, who.name), role: firstText(who.role), scopes } : null,
    token: token
      ? { name: text(token.name), prefix: text(token.prefix), expiresAt: text(token.expires_at) }
      : null,
    endpoint: firstText(endpoint?.path, endpoint?.url, payload.endpoint, payload.url),
    endpointEnabled,
    // The payload's own `scopes` are what this credential holds, not the
    // catalog of scopes a new token may be granted.
    settings: parseMcpSettings(auth === null ? payload : { ...payload, scopes: undefined }),
    checkedAt
  };
}

// --- Requests ---------------------------------------------------------------

interface Envelope {
  code?: number;
  status?: string;
  message?: string;
  reason?: string;
  /** Request field a validation error names, e.g. `expires_in_days`. */
  field?: string;
  data?: unknown;
}

/**
 * Message, code, status and reason whether the backend sent them at the
 * top level (the success envelope) or under `detail` (FastAPI's rendering of
 * `HTTPException`, which the token routes use for refusals, and of
 * pydantic's 422 lists).
 */
function envelopeOf(payload: unknown): Envelope {
  const body = record(payload) ?? {};
  const detail = record(body.detail);
  const merged = detail ? { ...detail, ...body } : body;
  const first = Array.isArray(body.detail) ? record(body.detail[0]) : null;
  const loc = Array.isArray(first?.loc) ? first.loc.map(String) : [];
  const field = loc.length > 0 ? loc[loc.length - 1] : undefined;
  return {
    code: typeof merged.code === 'number' ? merged.code : undefined,
    status: typeof merged.status === 'string' ? merged.status : undefined,
    message:
      text(merged.message) ??
      (first ? `${field ?? 'body'}: ${text(first.msg) ?? 'invalid'}` : undefined),
    reason: text(merged.reason) ?? undefined,
    field,
    data: 'data' in body ? body.data : (detail ?? undefined)
  };
}

/** Same hand-off as the shared client: an expired session returns to the sign-in page. */
async function expireSession(): Promise<void> {
  authStore.clear();
  if (browser && window.location.pathname !== '/login') {
    const next = encodeURIComponent(window.location.pathname + window.location.search);
    await goto(`/login?next=${next}`);
  }
}

type TokenRequestMethod = 'GET' | 'POST' | 'DELETE';

/** Whether a response refuses the request, by HTTP status or by its envelope. */
function isRefusal(response: Response, envelope: Envelope): boolean {
  return (
    !response.ok ||
    (envelope.code ?? 0) >= 400 ||
    envelope.status === 'fail' ||
    envelope.status === 'error' ||
    envelope.status === 'unauthorized' ||
    envelope.status === 'forbidden'
  );
}

/**
 * Request against the account token routes and resolve to the envelope's
 * `data`. Refusals become `ApiError` with the server's message, reason and
 * field kept — the shared `apiRequest` reads only top-level envelopes, so a
 * `detail`-nested refusal would otherwise surface as "Request failed."
 * There is no toast: the section reports outcomes inline.
 */
export async function tokenRequest<T = unknown>(path: string, init: { method?: TokenRequestMethod; body?: ApiTokenCreateRequest } = {}): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, {
      method: init.method ?? 'GET',
      credentials: 'include',
      headers: init.body ? { 'Content-Type': 'application/json' } : undefined,
      body: init.body ? JSON.stringify(init.body) : undefined
    });
  } catch {
    throw new ApiError('Unable to reach the API. Check the backend connection and try again.', { statusCode: 0 });
  }
  const payload = await response.json().catch(() => null);
  const envelope = envelopeOf(payload);
  const code = envelope.code ?? 0;
  if (response.status === 401 || code === 401 || envelope.status === 'unauthorized') {
    await expireSession();
    throw new ApiError(envelope.message ?? 'Your session has expired.', {
      statusCode: 401,
      responseCode: 401,
      unauthorized: true,
      reason: envelope.reason
    });
  }
  if (isRefusal(response, envelope)) {
    throw new ApiError(envelope.message ?? 'Request failed.', {
      statusCode: response.status,
      responseCode: envelope.code,
      reason: envelope.reason,
      field: envelope.field,
      data: envelope.data
    });
  }
  return (record(payload)?.data ?? null) as T;
}

/** `GET /api/account/api-tokens` — the account's tokens, newest first; never carries secrets. */
export async function listApiTokens(): Promise<ApiTokenEntry[]> {
  return sortTokens(parseTokenList(await tokenRequest<unknown>(TOKENS_PATH)));
}

/** `POST /api/account/api-tokens` — the only response that carries the secret. */
export async function createApiToken(body: ApiTokenCreateRequest): Promise<ApiTokenEntry | null> {
  const data = await tokenRequest<unknown>(TOKENS_PATH, { method: 'POST', body });
  return parseTokenEntry(data);
}

/** `DELETE /api/account/api-tokens/{id}` — revokes; resolves to the entry with `revoked_at` set. */
export async function revokeApiToken(id: string): Promise<ApiTokenEntry | null> {
  const data = await tokenRequest<unknown>(`${TOKENS_PATH}/${encodeURIComponent(id)}`, { method: 'DELETE' });
  return parseTokenEntry(data);
}

/** The characters a secret can hold; anything else is not sent anywhere. */
const TOKEN_SHAPE = /^nova_pat_[A-Za-z0-9_-]+$/;

/**
 * "Test connection": the identity and capabilities request made with a
 * token's own secret and nothing else — `credentials: 'omit'` keeps the
 * browser session out, so the answer is about that token. A refused token
 * never ends the signed-in session. The secret goes into the one request
 * header and is not stored, logged or repeated in the result. Never throws.
 */
export async function testApiTokenConnection(secret: string): Promise<ConnectionResult> {
  const checkedAt = new Date().toISOString();
  const token = secret.trim();
  if (!TOKEN_SHAPE.test(token)) {
    return {
      ...connectionFailure(new ApiError('Paste the whole secret; it starts with nova_pat_.', { unauthorized: true }), checkedAt),
      title: 'Not a personal access token'
    };
  }
  let response: Response;
  try {
    response = await fetch(`${TOKENS_PATH}/connection`, {
      method: 'GET',
      credentials: 'omit',
      cache: 'no-store',
      redirect: 'error',
      headers: { Authorization: `Bearer ${token}` }
    });
  } catch {
    // The rejection's own text is dropped: it may quote the request.
    return connectionFailure(new ApiError('Unable to reach the API. Check the backend connection and try again.', { statusCode: 0 }), checkedAt);
  }
  const payload = await response.json().catch(() => null);
  const envelope = envelopeOf(payload);
  const redact = (value: string) => value.split(token).join('[redacted]');
  if (isRefusal(response, envelope)) {
    const wait = response.headers.get('Retry-After');
    const message = envelope.message ?? 'Request failed.';
    const error = new ApiError(redact(wait && /^\d+$/.test(wait) ? `${message} Try again in ${wait} seconds.` : message), {
      statusCode: response.status,
      responseCode: envelope.code,
      reason: envelope.reason
    });
    return connectionFailure(error, checkedAt);
  }
  const data = record(record(payload)?.data);
  if (data?.auth !== 'token') {
    return connectionFailure(new ApiError('The response did not verify a token.', { statusCode: response.status }), checkedAt);
  }
  const result = connectionFromPayload(data, checkedAt);
  if (result.state === 'ok') {
    if (stringList(data.scopes)?.length === 0) return { ...result, state: 'scope', ...CONNECTION_COPY.scope };
    return { ...result, title: 'Token accepted' };
  }
  return result;
}

/**
 * `GET /api/account/api-tokens/connection` with the signed-in session: how the
 * page learns the endpoint's state. It says nothing about any token. Never
 * throws; the outcome is the result.
 */
export async function checkApiTokenConnection(): Promise<ConnectionResult> {
  const checkedAt = new Date().toISOString();
  try {
    const data = await tokenRequest<unknown>(`${TOKENS_PATH}/connection`);
    return connectionFromPayload(data, checkedAt);
  } catch (error) {
    return connectionFailure(error, checkedAt);
  }
}

/** The configured (possibly restart-pending) switches from `GET /api/system/settings`. */
export async function readSystemMcpSettings(): Promise<McpEndpointSettings | null> {
  const data = await tokenRequest<unknown>('/api/system/settings');
  return settingsFromSystemSettings(data);
}

/** Clipboard write; false when the browser refuses or lacks the API. */
export async function copyText(value: string): Promise<boolean> {
  try {
    if (typeof navigator === 'undefined' || !navigator.clipboard?.writeText) return false;
    await navigator.clipboard.writeText(value);
    return true;
  } catch {
    return false;
  }
}
