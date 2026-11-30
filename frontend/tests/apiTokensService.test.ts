// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * #438 — personal access token helpers: tolerant parsing of token entries,
 * endpoint settings (connection payload and system settings), draft
 * validation against the token policy, the quick-start examples (placeholder
 * only, never a secret), the requests (including FastAPI's `detail`-nested
 * refusals) and the connection-check classification that keeps 401 / 403 /
 * disabled / unavailable apart.
 */

import { afterEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));

import { ApiError } from '$lib/api';
import { authStore } from '$lib/stores/session';
import {
  EXAMPLE_PROTOCOL_VERSION,
  EXPIRY_PRESETS,
  MAX_EXPIRY_DAYS,
  MIN_EXPIRY_DAYS,
  READ_SCOPE,
  TOKEN_PLACEHOLDER,
  TOKEN_SCOPES,
  checkApiTokenConnection,
  testApiTokenConnection,
  classifyConnectionFailure,
  clientConfigExample,
  connectionFailure,
  connectionFromPayload,
  copyText,
  createApiToken,
  describeRelative,
  describeScope,
  describeTokenLifetimes,
  displayLabPrefix,
  expiryLabel,
  expiryOptions,
  firstCallExample,
  formatTokenDate,
  listApiTokens,
  mcpEndpointUrl,
  mcpSettings,
  mergeMcpSettings,
  normalizeLabPrefix,
  normalizeScopes,
  parseMcpSettings,
  parseTokenEntry,
  parseTokenList,
  readSystemMcpSettings,
  revokeApiToken,
  scopeCatalog,
  settingsFromSystemSettings,
  sortTokens,
  tokenStatus,
  validateTokenDraft,
  type ApiTokenEntry
} from '$lib/services/apiTokens';

const NOW = Date.parse('2026-11-29T17:05:00Z');
const SECRET = 'nova_pat_9f3a1c7e5b2d4a6f8e0c1b3d5a7f9e2b4d6c8a0f1e3b5d7c9a2f4e6b8d0c1a3';

function entry(overrides: Partial<ApiTokenEntry> = {}): ApiTokenEntry {
  return {
    id: 'tok-1',
    name: 'Laptop client',
    prefix: 'nova_pat_9f3a1c7e5b2d',
    scopes: [READ_SCOPE],
    expires_at: '2026-12-29T17:05:00Z',
    last_used_at: null,
    revoked_at: null,
    lab_prefix: null,
    ...overrides
  };
}

/** The backend's connection payload for a signed-in session. */
function connectionPayload(overrides: Record<string, unknown> = {}) {
  return {
    capabilities: {
      scopes: [
        { name: 'labs:read', description: 'List folders and labs.', implies: [], available: true },
        { name: 'labs:write', description: 'Everything in labs:read, plus editing.', implies: ['labs:read'], available: true },
        { name: 'admin', description: 'Administrative endpoints.', implies: [], available: false }
      ],
      limits: { max_active_tokens: 20, max_creations_per_window: 10, window_seconds: 3600, min_expiry_days: 1, max_expiry_days: 365 },
      default_scopes: ['labs:read'],
      default_expiry_days: 30
    },
    endpoint: { path: '/mcp', enabled: true },
    auth: 'session',
    user: { username: 'alice', role: 'editor' },
    token: null,
    scopes: [],
    ...overrides
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  authStore.clear();
});

describe('token entries', () => {
  it('parses an entry and keeps the secret only when the server sends one', () => {
    const created = parseTokenEntry({ ...entry(), token: SECRET });
    expect(created).toMatchObject({ id: 'tok-1', name: 'Laptop client', prefix: 'nova_pat_9f3a1c7e5b2d', token: SECRET });
    expect(parseTokenEntry(entry())).not.toHaveProperty('token');
    expect(parseTokenEntry({ ...entry(), token: '' })).not.toHaveProperty('token');
  });

  it('tolerates missing optional fields, numeric ids and alias keys', () => {
    expect(parseTokenEntry({ id: 7, name: 'Script', scopes: ['labs:write'] })).toEqual({
      id: '7',
      name: 'Script',
      prefix: '',
      scopes: [READ_SCOPE, 'labs:write'],
      expires_at: null,
      last_used_at: null,
      revoked_at: null,
      lab_prefix: null
    });
    expect(parseTokenEntry({ token_id: 'alias', name: 'x', folder: 'training' })).toMatchObject({ id: 'alias', lab_prefix: 'training' });
    expect(parseTokenEntry({ id: 'x' })).toMatchObject({ name: 'Untitled token' });
  });

  it('drops junk instead of throwing', () => {
    for (const value of [null, undefined, 'x', 3, [], {}, { name: 'no id' }]) {
      expect(parseTokenEntry(value)).toBeNull();
    }
  });

  it('accepts a bare array (the list response), a wrapped list or a single entry', () => {
    const list = [entry(), entry({ id: 'tok-2', name: 'Second' })];
    expect(parseTokenList(list).map((item) => item.id)).toEqual(['tok-1', 'tok-2']);
    expect(parseTokenList({ tokens: list })).toHaveLength(2);
    expect(parseTokenList(entry())).toHaveLength(1);
    expect(parseTokenList({ code: 200 })).toEqual([]);
    expect(parseTokenList(null)).toEqual([]);
    expect(parseTokenList([entry(), 'junk', null, entry({ id: 'tok-3' })]).map((item) => item.id)).toEqual(['tok-1', 'tok-3']);
  });

  it('normalizes scopes: read first, deduplicated, empty means read-only', () => {
    expect(normalizeScopes(['labs:write', READ_SCOPE, 'labs:write', ' nodes:run '])).toEqual([READ_SCOPE, 'labs:write', 'nodes:run']);
    expect(normalizeScopes([])).toEqual([READ_SCOPE]);
    expect(normalizeScopes(undefined)).toEqual([READ_SCOPE]);
    expect(normalizeScopes([42, null, 'console:config'])).toEqual([READ_SCOPE, 'console:config']);
  });
});

describe('MCP endpoint settings', () => {
  it('reads the connection payload: endpoint switch, scope catalog and token policy', () => {
    const settings = parseMcpSettings(connectionPayload());
    expect(settings).toEqual({
      allowedRoles: null,
      enabled: true,
      configuredEnabled: null,
      endpoint: '/mcp',
      assistantEnabled: null,
      assistantConfigured: null,
      scopes: [
        { id: 'labs:read', label: 'labs:read', description: 'List folders and labs.', implies: [], available: true },
        { id: 'labs:write', label: 'labs:write', description: 'Everything in labs:read, plus editing.', implies: ['labs:read'], available: true },
        { id: 'admin', label: 'admin', description: 'Administrative endpoints.', implies: [], available: false }
      ],
      defaultScopes: [READ_SCOPE],
      minExpiryDays: 1,
      maxExpiryDays: 365,
      defaultExpiryDays: 30,
      maxActiveTokens: 20,
      maxCreationsPerWindow: 10,
      windowSeconds: 3600
    });
    expect(parseMcpSettings(connectionPayload({ endpoint: { path: '/mcp', enabled: false } }))?.enabled).toBe(false);
    // A deployment without the switch reports null: unknown, never "off".
    expect(parseMcpSettings(connectionPayload({ endpoint: { path: '/mcp', enabled: null } }))?.enabled).toBeNull();
    expect(parseMcpSettings(connectionPayload({ endpoint: { path: '/mcp', enabled: null } }))?.endpoint).toBe('/mcp');
  });

  it('reads the lab_automation block of system settings with its configured and effective switches', () => {
    expect(
      settingsFromSystemSettings({
        auth: {},
        lab_automation: { mcp_enabled: true, mcp_effective: false, assistant_enabled: true, assistant_effective: true, assistant_configured: true }
      })
    ).toMatchObject({ enabled: false, configuredEnabled: true, assistantEnabled: true, assistantConfigured: true });
    expect(settingsFromSystemSettings({ lab_automation: { mcp_enabled: false, mcp_effective: false } })).toMatchObject({
      enabled: false,
      configuredEnabled: false
    });
    expect(settingsFromSystemSettings({ lab_automation: {} })).toBeNull();
    expect(settingsFromSystemSettings(null)).toBeNull();
    expect(settingsFromSystemSettings({ auth: {} })).toBeNull();
  });

  it('returns null when nothing recognizable is present, so unknown stays distinct from disabled', () => {
    expect(parseMcpSettings({})).toBeNull();
    expect(parseMcpSettings({ enabled: 'yes' })).toBeNull();
    expect(parseMcpSettings(null)).toBeNull();
    expect(parseMcpSettings([])).toBeNull();
    expect(mcpSettings().enabled).toBeNull();
  });

  it('overlays a later source field by field, null meaning "not reported"', () => {
    const system = mcpSettings({ enabled: false, configuredEnabled: true, assistantEnabled: true });
    const probe = parseMcpSettings(connectionPayload());
    const merged = mergeMcpSettings(system, probe);
    // The check observed the running endpoint: its switch wins.
    expect(merged).toMatchObject({ enabled: true, configuredEnabled: true, assistantEnabled: true, endpoint: '/mcp', maxExpiryDays: 365 });
    expect(mergeMcpSettings(null, probe)).toBe(probe);
    expect(mergeMcpSettings(system, null)).toBe(system);
    expect(mergeMcpSettings(null, null)).toBeNull();
    // A probe that did not see the switch keeps the system settings' value.
    expect(mergeMcpSettings(system, parseMcpSettings(connectionPayload({ endpoint: { enabled: null } })))?.enabled).toBe(false);
  });

  it('renders a published scope catalog with the built-in labels and descriptions filled in, read scope first', () => {
    expect(scopeCatalog(null)).toBe(TOKEN_SCOPES);
    expect(scopeCatalog(mcpSettings())).toBe(TOKEN_SCOPES);
    const catalog = scopeCatalog(parseMcpSettings(connectionPayload()));
    expect(catalog.map((scope) => [scope.id, scope.label, scope.available])).toEqual([
      [READ_SCOPE, 'Read labs', true],
      ['labs:write', 'Edit topology', true],
      ['admin', 'Administer', false]
    ]);
    expect(catalog[0].description).toBe('List folders and labs.');
    expect(catalog[2].description).toBe('Administrative endpoints.');
    expect(describeScope('labs:custom', null)).toEqual({ id: 'labs:custom', label: 'labs:custom', description: '', implies: [], available: null });
    expect(describeScope('nodes:run', null)).toMatchObject({ label: 'Operate nodes', implies: [READ_SCOPE] });
  });

  it('mirrors the backend scope ids and canonical order', () => {
    expect(TOKEN_SCOPES.map((scope) => scope.id)).toEqual([READ_SCOPE, 'labs:write', 'nodes:run', 'console:config', 'admin']);
    expect(TOKEN_SCOPES.find((scope) => scope.id === READ_SCOPE)).toMatchObject({ label: 'Read labs', implies: [] });
  });
});

describe('token status and lifetimes', () => {
  it('separates active, expired and revoked', () => {
    expect(tokenStatus(entry(), NOW)).toBe('active');
    expect(tokenStatus(entry({ expires_at: '2026-11-29T17:04:59Z' }), NOW)).toBe('expired');
    expect(tokenStatus(entry({ expires_at: null }), NOW)).toBe('active');
    expect(tokenStatus(entry({ expires_at: 'not a date' }), NOW)).toBe('active');
    expect(tokenStatus(entry({ expires_at: '2020-01-01T00:00:00Z', revoked_at: '2026-01-01T00:00:00Z' }), NOW)).toBe('revoked');
  });

  it('sorts live tokens first, then expired, then revoked, keeping the server order within a group', () => {
    const sorted = sortTokens(
      [
        entry({ id: 'revoked', revoked_at: '2026-01-01T00:00:00Z' }),
        entry({ id: 'expired', expires_at: '2026-01-01T00:00:00Z' }),
        entry({ id: 'live-b' }),
        entry({ id: 'expired-2', expires_at: '2026-02-01T00:00:00Z' }),
        entry({ id: 'live-a' })
      ],
      NOW
    );
    expect(sorted.map((item) => item.id)).toEqual(['live-b', 'live-a', 'expired', 'expired-2', 'revoked']);
  });

  it('formats dates locally and falls back to a dash', () => {
    const expected = new Date(NOW).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
    expect(formatTokenDate('2026-11-29T17:05:00Z')).toBe(expected);
    expect(formatTokenDate(null)).toBe('—');
    expect(formatTokenDate('garbage')).toBe('—');
    expect(formatTokenDate(undefined)).toBe('—');
  });

  it('describes relative times in the largest unit that fits', () => {
    expect(describeRelative('2026-11-29T17:05:30Z', NOW)).toBe('now');
    expect(describeRelative('2026-11-29T17:35:00Z', NOW)).toBe('in 30 minutes');
    expect(describeRelative('2026-11-29T19:05:00Z', NOW)).toBe('in 2 hours');
    expect(describeRelative('2026-12-02T17:05:00Z', NOW)).toBe('in 3 days');
    expect(describeRelative('2026-11-28T17:05:00Z', NOW)).toBe('1 day ago');
    expect(describeRelative('2026-11-29T17:04:30Z', NOW)).toBe('just now');
    expect(describeRelative(null, NOW)).toBe('');
    expect(describeRelative('nope', NOW)).toBe('');
    // 23.5 h reads as a day rather than "24 hours".
    expect(describeRelative('2026-11-30T16:35:00Z', NOW)).toBe('in 1 day');
  });

  it('renders expiry and last use as one line each, and the stored restriction as a path', () => {
    const live = describeTokenLifetimes(entry({ last_used_at: '2026-11-28T10:00:00Z' }), NOW);
    expect(live.expiry).toBe(`Expires ${formatTokenDate('2026-12-29T17:05:00Z')} (in 30 days)`);
    expect(live.lastUse).toBe(`Last used ${formatTokenDate('2026-11-28T10:00:00Z')}`);
    expect(describeTokenLifetimes(entry(), NOW).lastUse).toBe('Never used');
    expect(describeTokenLifetimes(entry({ expires_at: null }), NOW).expiry).toBe('No expiry recorded');
    expect(describeTokenLifetimes(entry({ expires_at: '2026-11-01T00:00:00Z' }), NOW).expiry).toBe(
      `Expires ${formatTokenDate('2026-11-01T00:00:00Z')} (29 days ago)`
    );
    expect(displayLabPrefix('training/bgp.json')).toBe('/training/bgp.json');
    expect(displayLabPrefix('/training')).toBe('/training');
    expect(displayLabPrefix(null)).toBeNull();
    expect(displayLabPrefix('  ')).toBeNull();
  });
});

describe('draft validation', () => {
  const base = { name: 'Laptop client', scopes: ['labs:write'], expiresInDays: 30, labPrefix: '' };

  it('builds the request body with the read scope first and omits empty restrictions', () => {
    expect(validateTokenDraft(base)).toEqual({
      errors: {},
      body: { name: 'Laptop client', scopes: [READ_SCOPE, 'labs:write'], expires_in_days: 30 }
    });
    expect(validateTokenDraft({ ...base, labPrefix: ' /training/ ' }).body).toEqual({
      name: 'Laptop client',
      scopes: [READ_SCOPE, 'labs:write'],
      expires_in_days: 30,
      lab_prefix: '/training'
    });
    // "/" is every lab: no restriction.
    expect(validateTokenDraft({ ...base, labPrefix: '/' }).body).not.toHaveProperty('lab_prefix');
    expect(validateTokenDraft({ ...base, scopes: [] }).body?.scopes).toEqual([READ_SCOPE]);
  });

  it('refuses a missing, oversized or invisible name without a body', () => {
    expect(validateTokenDraft({ ...base, name: '   ' })).toEqual({
      errors: { name: 'Give the token a name so you can recognize it later.' },
      body: null
    });
    expect(validateTokenDraft({ ...base, name: 'x'.repeat(65) }).errors.name).toBe('Keep the name under 64 characters.');
    expect(validateTokenDraft({ ...base, name: 'x'.repeat(64) }).body?.name).toHaveLength(64);
    expect(validateTokenDraft({ ...base, name: 'bad\u0007name' }).errors.name).toBe('The name cannot contain control characters.');
  });

  it('requires an expiry inside the published policy — every token expires', () => {
    expect(validateTokenDraft({ ...base, expiresInDays: 0 }).errors.expiry).toBe(`Choose an expiry of ${MIN_EXPIRY_DAYS} to ${MAX_EXPIRY_DAYS} days.`);
    expect(validateTokenDraft({ ...base, expiresInDays: 1.5 }).errors.expiry).toBe('Choose an expiry of 1 to 365 days.');
    expect(validateTokenDraft({ ...base, expiresInDays: 366 }).errors.expiry).toBe('Choose an expiry of 1 to 365 days.');
    expect(validateTokenDraft({ ...base, expiresInDays: 365 }).body?.expires_in_days).toBe(365);
    expect(validateTokenDraft({ ...base, expiresInDays: 90 }, { maxExpiryDays: 30 }).errors.expiry).toBe('Choose an expiry of 1 to 30 days.');
    expect(validateTokenDraft({ ...base, expiresInDays: 90 }, { maxExpiryDays: 30 }).body).toBeNull();
    expect(validateTokenDraft({ ...base, expiresInDays: 30 }, { minExpiryDays: 7, maxExpiryDays: 30 }).body?.expires_in_days).toBe(30);
    expect(validateTokenDraft({ ...base, expiresInDays: 3 }, { minExpiryDays: 7 }).errors.expiry).toBe('Choose an expiry of 7 to 365 days.');
    expect(validateTokenDraft({ ...base, expiresInDays: 3 }, { minExpiryDays: 3, maxExpiryDays: 3 }).body?.expires_in_days).toBe(3);
    expect(validateTokenDraft({ ...base, expiresInDays: 5 }, { minExpiryDays: 3, maxExpiryDays: 3 }).errors.expiry).toBe('This instance issues tokens for exactly 3 days.');
  });

  it('normalizes the folder restriction and rejects what is not a plain path', () => {
    expect(normalizeLabPrefix('')).toEqual({ ok: true, value: null });
    expect(normalizeLabPrefix('   ')).toEqual({ ok: true, value: null });
    expect(normalizeLabPrefix('/')).toEqual({ ok: true, value: null });
    expect(normalizeLabPrefix('//training//bcc//')).toEqual({ ok: true, value: '/training/bcc' });
    expect(normalizeLabPrefix('training')).toEqual({ ok: true, value: '/training' });
    expect(normalizeLabPrefix('/My Labs')).toEqual({ ok: true, value: '/My Labs' });
    expect(normalizeLabPrefix('/training/routing.json')).toEqual({ ok: true, value: '/training/routing.json' });
    expect(normalizeLabPrefix('/a/../b')).toEqual({ ok: false, error: 'The path cannot contain . or .. segments.' });
    expect(normalizeLabPrefix('/a/./b').ok).toBe(false);
    expect(normalizeLabPrefix('/a?x=1').ok).toBe(false);
    expect(normalizeLabPrefix('/a#b').ok).toBe(false);
    expect(normalizeLabPrefix('/a\\b').ok).toBe(false);
    expect(normalizeLabPrefix('/a\u0000b').ok).toBe(false);
    expect(normalizeLabPrefix(`/${'a'.repeat(256)}`).ok).toBe(false);
    expect(validateTokenDraft({ ...base, labPrefix: '/a/../b' }).errors.lab_prefix).toBe('The path cannot contain . or .. segments.');
    expect(validateTokenDraft({ ...base, labPrefix: '/a?x' }).errors.lab_prefix).toBe('Use a plain path: no ? # \\ or control characters.');
  });

  it('offers presets that fit the policy and labels them', () => {
    expect(expiryOptions()).toEqual([...EXPIRY_PRESETS]);
    expect(expiryOptions({ minExpiryDays: 1, maxExpiryDays: 365 })).toEqual([7, 30, 90, 365]);
    expect(expiryOptions({ maxExpiryDays: 90 })).toEqual([7, 30, 90]);
    expect(expiryOptions({ minExpiryDays: 2, maxExpiryDays: 3 })).toEqual([2, 3]);
    expect(expiryOptions({ minExpiryDays: 5, maxExpiryDays: 3 })).toEqual([]);
    expect(expiryLabel(7)).toBe('7 days');
    expect(expiryLabel(1)).toBe('1 day');
    expect(expiryLabel(365)).toBe('1 year');
    expect(expiryLabel(30)).toBe('30 days');
  });
});

describe('connection examples', () => {
  it('derives the endpoint from the advertisement or the app origin', () => {
    expect(mcpEndpointUrl('https://ve.example/mcp', 'http://localhost:5173')).toBe('https://ve.example/mcp');
    expect(mcpEndpointUrl('/mcp', 'http://localhost:5173')).toBe('http://localhost:5173/mcp');
    expect(mcpEndpointUrl(null, 'http://localhost:5173')).toBe('http://localhost:5173/mcp');
    expect(mcpEndpointUrl('', 'http://localhost:5173')).toBe('http://localhost:5173/mcp');
    expect(mcpEndpointUrl('ve.example', 'http://localhost:5173')).toBe('http://localhost:5173/mcp');
    expect(mcpEndpointUrl(null, '')).toBe('/mcp');
  });

  it('renders a client-neutral config with the placeholder and the endpoint', () => {
    const example = clientConfigExample('https://ve.example/mcp');
    expect(example).toContain(TOKEN_PLACEHOLDER);
    expect(example).not.toContain(SECRET);
    expect(JSON.parse(example)).toEqual({
      mcpServers: { 'nova-ve': { url: 'https://ve.example/mcp', headers: { Authorization: `Bearer ${TOKEN_PLACEHOLDER}` } } }
    });
  });

  it('renders the quick-start calls: initialize, then the read-only whoami, with the same placeholder', () => {
    const example = firstCallExample('https://ve.example/mcp');
    const [initialize, whoami] = example.split('\n\n');
    expect(initialize).toContain('curl --fail-with-body -sS https://ve.example/mcp \\');
    expect(initialize).toContain(`-H "Authorization: Bearer ${TOKEN_PLACEHOLDER}"`);
    expect(initialize).toContain("-H 'Accept: application/json, text/event-stream' \\");
    expect(JSON.parse(initialize.split("--data '")[1].slice(0, -1))).toEqual({
      jsonrpc: '2.0',
      id: 1,
      method: 'initialize',
      params: { protocolVersion: EXAMPLE_PROTOCOL_VERSION, capabilities: {}, clientInfo: { name: 'curl', version: '1.0' } }
    });
    expect(whoami).toContain(`-H 'MCP-Protocol-Version: ${EXAMPLE_PROTOCOL_VERSION}' \\`);
    expect(JSON.parse(whoami.split("--data '")[1].slice(0, -1))).toEqual({
      jsonrpc: '2.0',
      id: 2,
      method: 'tools/call',
      params: { name: 'whoami', arguments: {} }
    });
    expect(example).not.toContain(SECRET);
    expect(example.match(new RegExp(TOKEN_PLACEHOLDER, 'g'))).toHaveLength(2);
    expect(EXAMPLE_PROTOCOL_VERSION).toBe('2025-11-25');
  });
});

describe('connection check classification', () => {
  const refusal = (statusCode: number, extra: Partial<ApiError> = {}) => Object.assign(new ApiError('refused', { statusCode }), extra);

  it('keeps 401, 403, unavailable and disabled apart', () => {
    expect(classifyConnectionFailure(refusal(401))).toMatchObject({ state: 'unauthorized', httpStatus: 401 });
    expect(classifyConnectionFailure(refusal(403))).toMatchObject({ state: 'forbidden', httpStatus: 403 });
    expect(classifyConnectionFailure(refusal(404))).toMatchObject({ state: 'unavailable', httpStatus: 404 });
    expect(classifyConnectionFailure(refusal(503))).toMatchObject({ state: 'unavailable', httpStatus: 503 });
    expect(classifyConnectionFailure(refusal(502))).toMatchObject({ state: 'unavailable' });
    expect(classifyConnectionFailure(refusal(0))).toMatchObject({ state: 'unavailable', httpStatus: null });
    expect(classifyConnectionFailure(new ApiError('offline'))).toMatchObject({ state: 'unavailable' });
  });

  it('lets an explicit disabled reason win over any status', () => {
    for (const reason of ['disabled', 'mcp_disabled', 'feature_disabled', 'endpoint_disabled']) {
      expect(classifyConnectionFailure(refusal(503, { reason })).state).toBe('disabled');
      expect(classifyConnectionFailure(refusal(403, { reason })).state).toBe('disabled');
      // The endpoint itself answers 404 mcp_disabled when it is off.
      expect(classifyConnectionFailure(refusal(404, { reason })).state).toBe('disabled');
    }
    expect(classifyConnectionFailure(refusal(403, { reason: 'MCP_DISABLED' })).state).toBe('disabled');
    expect(classifyConnectionFailure(refusal(503, { data: { reason: 'disabled' } })).state).toBe('disabled');
  });

  it('understands the backend reasons and envelope codes on a 200', () => {
    const envelope = (code: number, reason: string) => new ApiError('refused', { statusCode: 200, responseCode: code, reason });
    expect(classifyConnectionFailure(envelope(401, 'invalid_credentials'))).toMatchObject({ state: 'unauthorized', httpStatus: 401 });
    expect(classifyConnectionFailure(envelope(403, 'insufficient_permission'))).toMatchObject({ state: 'forbidden', httpStatus: 403 });
    expect(classifyConnectionFailure(envelope(503, 'endpoint_unavailable')).state).toBe('unavailable');
    expect(classifyConnectionFailure(envelope(422, 'whatever'))).toMatchObject({ state: 'failed', httpStatus: 422 });
    // A token may not manage tokens: the backend's session_required refusal.
    expect(classifyConnectionFailure(refusal(403, { reason: 'session_required' })).state).toBe('forbidden');
    expect(classifyConnectionFailure(refusal(403, { reason: 'origin_not_allowed' })).state).toBe('forbidden');
    expect(classifyConnectionFailure(refusal(401, { reason: 'revoked' })).state).toBe('unauthorized');
  });

  it('keeps a refused role, a missing scope and throttling apart from other refusals', () => {
    expect(classifyConnectionFailure(refusal(403, { reason: 'role_not_allowed' })).state).toBe('role');
    expect(classifyConnectionFailure(refusal(403, { reason: 'insufficient_scope' })).state).toBe('scope');
    expect(classifyConnectionFailure(refusal(429, { reason: 'authentication_throttled' })).state).toBe('throttled');
    expect(classifyConnectionFailure(refusal(429)).state).toBe('throttled');
  });

  it('never mistakes a credential’s own scopes for the grantable catalog', () => {
    const result = connectionFromPayload({
      auth: 'token',
      enabled: true,
      endpoint: '/mcp',
      allowed_roles: ['admin'],
      scopes: ['labs:read'],
      identity: { username: 'alice', role: 'admin' }
    });
    expect(result.endpoint).toBe('/mcp');
    expect(result.identity?.scopes).toEqual(['labs:read']);
    expect(result.settings).toMatchObject({ enabled: true, allowedRoles: ['admin'], scopes: null });
    expect(connectionFromPayload({ auth: 'session', allowed_roles: [], scopes: [] }).settings?.allowedRoles).toEqual([]);
  });

  it('maps other failures honestly', () => {
    // fetch() rejects with a TypeError before any response exists.
    expect(classifyConnectionFailure(new TypeError('Failed to fetch')).state).toBe('unavailable');
    expect(classifyConnectionFailure(new Error('boom'))).toEqual({ state: 'failed', httpStatus: null, reason: null });
    expect(classifyConnectionFailure('nope').state).toBe('failed');
    expect(classifyConnectionFailure(new ApiError('x', { unauthorized: true })).state).toBe('unauthorized');
    expect(classifyConnectionFailure(refusal(418)).state).toBe('failed');
  });

  it('builds a result with headline, explanation and detail', () => {
    const result = connectionFailure(new ApiError('Token expired.', { statusCode: 403 }), '2026-11-29T17:05:00Z');
    expect(result).toMatchObject({
      state: 'forbidden',
      title: 'Insufficient permission (403)',
      httpStatus: 403,
      detail: 'Token expired.',
      checkedAt: '2026-11-29T17:05:00Z',
      identity: null,
      settings: null
    });
    expect(result.explanation).toMatch(/not permitted/);
    expect(connectionFailure(new TypeError('Failed to fetch')).title).toBe('Endpoint unavailable');
    expect(connectionFailure(new ApiError('x', { statusCode: 503, reason: 'mcp_disabled' })).title).toBe('MCP endpoint disabled');
    expect(connectionFailure(new ApiError('x', { statusCode: 401 })).title).toBe('Invalid credentials (401)');
    expect(connectionFailure(new ApiError('odd', { statusCode: 418 })).title).toBe('Connection check failed');
  });

  it('reads a session check: who the backend saw, the endpoint switch and the capabilities', () => {
    const result = connectionFromPayload(connectionPayload(), '2026-11-29T17:05:00Z');
    expect(result).toMatchObject({
      state: 'ok',
      title: 'Credential accepted',
      httpStatus: 200,
      auth: 'session',
      identity: { username: 'alice', role: 'editor', scopes: [] },
      token: null,
      endpoint: '/mcp',
      endpointEnabled: true,
      checkedAt: '2026-11-29T17:05:00Z'
    });
    expect(result.settings).toMatchObject({ enabled: true, maxExpiryDays: 365, defaultExpiryDays: 30 });
    expect(result.settings?.scopes?.map((scope) => scope.id)).toEqual(['labs:read', 'labs:write', 'admin']);
  });

  it('reads a token check and treats an endpoint that is off as disabled', () => {
    const result = connectionFromPayload(
      connectionPayload({
        auth: 'token',
        user: { username: 'alice', role: 'admin' },
        token: { id: 't1', name: 'Script', prefix: 'nova_pat_abc', scopes: ['labs:read', 'admin'], expires_at: '2026-12-01T00:00:00Z', lab_prefix: null },
        scopes: ['labs:read', 'admin'],
        endpoint: { path: '/mcp', enabled: false }
      })
    );
    expect(result).toMatchObject({
      state: 'disabled',
      title: 'MCP endpoint disabled',
      auth: 'token',
      identity: { username: 'alice', role: 'admin', scopes: ['labs:read', 'admin'] },
      token: { name: 'Script', prefix: 'nova_pat_abc', expiresAt: '2026-12-01T00:00:00Z' },
      endpointEnabled: false,
      settings: { enabled: false }
    });
  });

  it('accepts alternate keys and a bare success', () => {
    expect(connectionFromPayload({ url: '/mcp', whoami: { name: 'bob' }, enabled: true })).toMatchObject({
      state: 'ok',
      endpoint: '/mcp',
      endpointEnabled: true,
      identity: { username: 'bob', role: null }
    });
    expect(connectionFromPayload(null)).toMatchObject({ state: 'ok', identity: null, token: null, endpoint: null, endpointEnabled: null });
    expect(connectionFromPayload({ enabled: false }).state).toBe('disabled');
    expect(connectionFromPayload({ endpoint: { enabled: null } }).state).toBe('ok');
  });

  it('treats a refusal inside a successful envelope like the status it reports', () => {
    expect(connectionFromPayload({ ok: false, status: 401, reason: 'invalid_credentials', message: 'bad token' })).toMatchObject({
      state: 'unauthorized',
      httpStatus: 401,
      detail: 'bad token'
    });
    expect(connectionFromPayload({ ok: false, code: 403, message: 'role not allowed' })).toMatchObject({ state: 'forbidden', httpStatus: 403 });
    expect(connectionFromPayload({ ok: false, reason: 'disabled' }).state).toBe('disabled');
    expect(connectionFromPayload({ ok: false, state: 'mcp_disabled' }).state).toBe('disabled');
    expect(connectionFromPayload({ success: false, status: 503 }).state).toBe('unavailable');
    expect(connectionFromPayload({ ok: false }).state).toBe('failed');
    expect(connectionFromPayload({ ok: false }).detail).toBe('The connection check did not succeed.');
  });
});

describe('requests', () => {
  function ok(data: unknown): Response {
    return new Response(JSON.stringify({ code: 200, status: 'success', message: 'ok', data }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' }
    });
  }

  /** A refusal as the token routes render it: `HTTPException(detail={...})` → `{"detail": {...}}`. */
  function refused(status: number, detail: unknown): Response {
    return new Response(JSON.stringify({ detail }), { status, headers: { 'Content-Type': 'application/json' } });
  }

  it('lists tokens sorted with the session credentials', async () => {
    const fetchMock = vi.fn(async () => ok([entry({ id: 'revoked', revoked_at: '2026-01-01T00:00:00Z' }), entry({ id: 'live' })]));
    vi.stubGlobal('fetch', fetchMock);

    expect((await listApiTokens()).map((item) => item.id)).toEqual(['live', 'revoked']);
    expect(fetchMock).toHaveBeenCalledWith('/api/account/api-tokens', expect.objectContaining({ method: 'GET', credentials: 'include' }));
  });

  it('creates a token and revokes by encoded id, resolving to the entry the server returns', async () => {
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url === '/api/account/api-tokens' && init?.method === 'POST') return ok({ ...entry({ id: 'new' }), token: SECRET });
      if (url === '/api/account/api-tokens/a%2Fb' && init?.method === 'DELETE') return ok(entry({ id: 'a/b', revoked_at: '2026-11-29T17:05:00Z' }));
      throw new Error(`unexpected ${init?.method} ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    expect(await createApiToken({ name: 'x', scopes: [READ_SCOPE], expires_in_days: 7, lab_prefix: '/training' })).toMatchObject({ id: 'new', token: SECRET });
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(init.headers).toEqual({ 'Content-Type': 'application/json' });
    expect(JSON.parse(init.body as string)).toEqual({ name: 'x', scopes: [READ_SCOPE], expires_in_days: 7, lab_prefix: '/training' });

    expect(await revokeApiToken('a/b')).toMatchObject({ id: 'a/b', revoked_at: '2026-11-29T17:05:00Z' });
    expect(fetchMock.mock.calls[1][0]).toBe('/api/account/api-tokens/a%2Fb');
    expect((fetchMock.mock.calls[1][1] as RequestInit).method).toBe('DELETE');
  });

  it('keeps the server message, reason and field of a detail-nested refusal', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    fetchMock.mockResolvedValue(
      refused(403, { code: 403, status: 'forbidden', message: 'Only an administrator can create a token with the admin scope.', reason: 'admin_scope_requires_admin_role' })
    );
    const error = await createApiToken({ name: 'x', scopes: ['admin'], expires_in_days: 7 }).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ statusCode: 403, responseCode: 403, reason: 'admin_scope_requires_admin_role' });
    expect((error as Error).message).toBe('Only an administrator can create a token with the admin scope.');

    // pydantic's 422 names the offending field.
    fetchMock.mockResolvedValue(refused(422, [{ loc: ['body', 'expires_in_days'], msg: 'Input should be less than or equal to 365', type: 'less_than_equal' }]));
    const invalid = await createApiToken({ name: 'x', scopes: [READ_SCOPE], expires_in_days: 400 }).catch((e: unknown) => e);
    expect(invalid).toMatchObject({ statusCode: 422, field: 'expires_in_days' });
    expect((invalid as Error).message).toBe('expires_in_days: Input should be less than or equal to 365');

    // A top-level envelope (other routers) still works, as does a body-less failure.
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ code: 404, status: 'fail', message: 'Token not found.' }), { status: 404 }));
    expect(await revokeApiToken('gone').catch((e: unknown) => e)).toMatchObject({ statusCode: 404, message: 'Token not found.' });
    fetchMock.mockResolvedValue(new Response(null, { status: 500 }));
    expect(await revokeApiToken('gone').catch((e: unknown) => e)).toMatchObject({ statusCode: 500, message: 'Request failed.' });
  });

  it('returns an expired session to the sign-in page like the shared client', async () => {
    const { goto } = await import('$app/navigation');
    authStore.setUser({ username: 'alice', role: 'editor' });
    window.history.pushState({}, '', '/profile');
    vi.stubGlobal('fetch', vi.fn(async () => refused(401, { code: 401, status: 'unauthorized', message: 'User is not authenticated or session timed out (90001).' })));

    const error = await listApiTokens().catch((e: unknown) => e);
    expect(error).toMatchObject({ statusCode: 401, unauthorized: true, message: 'User is not authenticated or session timed out (90001).' });
    expect(goto).toHaveBeenCalledWith('/login?next=%2Fprofile');
    expect(get(authStore)).toMatchObject({ user: null, authenticated: false, loading: false });
    window.history.pushState({}, '', '/');
  });

  it('never throws for the connection check: the outcome is the result', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    fetchMock.mockResolvedValue(ok(connectionPayload()));
    const okResult = await checkApiTokenConnection();
    expect(okResult).toMatchObject({ state: 'ok', auth: 'session', endpointEnabled: true });
    expect(okResult.settings).toMatchObject({ enabled: true, maxExpiryDays: 365 });

    fetchMock.mockResolvedValue(ok(connectionPayload({ endpoint: { path: '/mcp', enabled: false } })));
    expect(await checkApiTokenConnection()).toMatchObject({ state: 'disabled', endpointEnabled: false });

    fetchMock.mockResolvedValue(refused(403, { code: 403, status: 'forbidden', message: 'Tokens are managed from a signed-in session.', reason: 'session_required' }));
    expect(await checkApiTokenConnection()).toMatchObject({ state: 'forbidden', httpStatus: 403, detail: 'Tokens are managed from a signed-in session.' });

    fetchMock.mockResolvedValue(refused(503, { code: 503, status: 'fail', message: 'Down.', reason: 'mcp_disabled' }));
    expect((await checkApiTokenConnection()).state).toBe('disabled');

    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'));
    expect((await checkApiTokenConnection()).state).toBe('unavailable');
  });

  describe('testing a token', () => {
    /** `data` of the connection route as the backend answers a bearer token. */
    const verified = (overrides: Record<string, unknown> = {}) => ({
      enabled: true,
      assistant_enabled: false,
      endpoint: '/mcp',
      allowed_roles: ['admin', 'editor', 'user'],
      auth: 'token',
      identity: { username: 'alice', role: 'editor' },
      scopes: ['labs:read'],
      token: { id: 't1', name: 'Script', prefix: 'nova_pat_abc', expires_at: '2026-12-01T00:00:00Z' },
      ...overrides
    });

    it('sends only the token, without the browser session, and keeps the secret out of the result', async () => {
      const fetchMock = vi.fn(async () => ok(verified()));
      vi.stubGlobal('fetch', fetchMock);
      const logs = (['log', 'info', 'warn', 'error', 'debug'] as const).map((level) => vi.spyOn(console, level));

      const result = await testApiTokenConnection(`  ${SECRET}\n`);

      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(fetchMock).toHaveBeenCalledWith('/api/account/api-tokens/connection', {
        method: 'GET',
        credentials: 'omit',
        cache: 'no-store',
        redirect: 'error',
        headers: { Authorization: `Bearer ${SECRET}` }
      });
      expect(result).toMatchObject({ state: 'ok', title: 'Token accepted', auth: 'token', endpoint: '/mcp' });
      expect(result.explanation).toMatch(/does not test the \/mcp transport/);
      expect(JSON.stringify(result)).not.toContain(SECRET);
      for (const log of logs) expect(log).not.toHaveBeenCalled();
    });

    it('does not send something that is not a token secret', async () => {
      const fetchMock = vi.fn();
      vi.stubGlobal('fetch', fetchMock);

      for (const value of ['', 'eyJhbGciOiJIUzI1NiJ9.a.b', 'nova_pat_abc def', 'nova_pat_…']) {
        expect(await testApiTokenConnection(value)).toMatchObject({ state: 'unauthorized', title: 'Not a personal access token', httpStatus: null });
      }
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it.each([
      ['disabled', () => ok(verified({ enabled: false }))],
      ['scope', () => ok(verified({ scopes: [] }))],
      ['unauthorized', () => refused(401, { code: 401, status: 'unauthorized', message: 'Invalid, expired or revoked token (90001).' })],
      ['role', () => refused(403, { code: 403, status: 'forbidden', message: 'Role refused.', reason: 'role_not_allowed' })],
      ['unavailable', () => refused(503, { code: 503, status: 'fail', message: 'Down.' })],
      ['failed', () => ok(verified({ auth: 'session' }))],
      ['failed', () => new Response('<!doctype html>', { status: 200 })]
    ] as const)('reports %s', async (state, answer) => {
      vi.stubGlobal('fetch', vi.fn(async () => answer()));

      expect((await testApiTokenConnection(SECRET)).state).toBe(state);
    });

    it('leaves the signed-in session alone when the token is refused', async () => {
      const { goto } = await import('$app/navigation');
      vi.mocked(goto).mockClear();
      authStore.setUser({ username: 'alice', role: 'editor' });
      vi.stubGlobal('fetch', vi.fn(async () => refused(401, { code: 401, status: 'unauthorized', message: `No: ${SECRET}` })));

      const result = await testApiTokenConnection(SECRET);

      expect(result.detail).toBe('No: [redacted]');
      expect(goto).not.toHaveBeenCalled();
      expect(get(authStore).user).toMatchObject({ username: 'alice' });
      authStore.clear();
    });

    it('says how long a throttled address must wait', async () => {
      vi.stubGlobal(
        'fetch',
        vi.fn(async () =>
          new Response(JSON.stringify({ detail: { code: 429, status: 'fail', message: 'Too many invalid credentials. Retry later.', reason: 'authentication_throttled' } }), {
            status: 429,
            headers: { 'Retry-After': '42' }
          })
        )
      );

      expect(await testApiTokenConnection(SECRET)).toMatchObject({
        state: 'throttled',
        detail: 'Too many invalid credentials. Retry later. Try again in 42 seconds.'
      });
    });

    it('drops the text of a network rejection', async () => {
      vi.stubGlobal('fetch', vi.fn(async () => Promise.reject(new TypeError(`bad header ${SECRET}`))));

      const result = await testApiTokenConnection(SECRET);

      expect(result.state).toBe('unavailable');
      expect(JSON.stringify(result)).not.toContain(SECRET);
    });
  });

  it('reads the configured switches from system settings', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ok({ lab_automation: { mcp_enabled: true, mcp_effective: false, assistant_enabled: false, assistant_effective: false, assistant_configured: false } }))
    );
    expect(await readSystemMcpSettings()).toMatchObject({ enabled: false, configuredEnabled: true, assistantEnabled: false });
  });

  it('copies through the clipboard and reports refusal', async () => {
    const writeText = vi.fn(async () => {});
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    expect(await copyText('example')).toBe(true);
    expect(writeText).toHaveBeenCalledWith('example');
    writeText.mockRejectedValue(new Error('denied'));
    expect(await copyText('example')).toBe(false);
    vi.stubGlobal('navigator', {});
    expect(await copyText('example')).toBe(false);
  });
});
