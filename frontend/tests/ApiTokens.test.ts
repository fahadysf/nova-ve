// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * #438 — the account "Personal access tokens" section against the real
 * backend shapes: endpoint state from the identity/capabilities probe and
 * system settings, the token list with lifetime and last use, the
 * create/replace form (read scope locked, other grants explicit, optional
 * folder/lab restriction, bounded expiry), the one-time secret reveal,
 * revoke, and a connection check that keeps 401 / 403 / disabled /
 * unavailable apart. The secret must never leave component memory.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import { get } from 'svelte/store';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));

import ApiTokens from '$lib/components/profile/ApiTokens.svelte';
import { authStore } from '$lib/stores/session';
import { toastStore } from '$lib/stores/toasts';
import { READ_SCOPE, TOKEN_PLACEHOLDER, type ApiTokenCreateRequest, type ApiTokenEntry } from '$lib/services/apiTokens';

const NOW = Date.parse('2026-11-29T17:05:00Z');
const SECRET = 'nova_pat_9f3a1c7e5b2d4a6f8e0c1b3d5a7f9e2b4d6c8a0f1e3b5d7c9a2f4e6b8d0c1a3';
const ORIGIN = window.location.origin;
const DAY = 86_400_000;

/** The backend's scope catalog for a non-administrator, as `GET …/connection` reports it. */
function capabilities(role = 'editor') {
  return {
    scopes: [
      { name: 'labs:read', description: 'List folders and labs; read topologies.', implies: [], available: true },
      { name: 'labs:write', description: 'Everything in labs:read, plus creating, moving and deleting labs.', implies: ['labs:read'], available: true },
      { name: 'nodes:run', description: 'Everything in labs:read, plus starting, stopping and wiping nodes.', implies: ['labs:read'], available: true },
      { name: 'console:config', description: 'Everything in labs:read, plus console output and configurations.', implies: ['labs:read'], available: true },
      { name: 'admin', description: 'Administrative endpoints.', implies: [], available: role === 'admin' }
    ],
    limits: { max_active_tokens: 20, max_creations_per_window: 10, window_seconds: 3600, min_expiry_days: 1, max_expiry_days: 365 },
    default_scopes: ['labs:read'],
    default_expiry_days: 30
  };
}

/** `GET /api/account/api-tokens/connection` data for a signed-in session. */
function connection(enabled: boolean | null = true, role = 'editor') {
  return {
    capabilities: capabilities(role),
    endpoint: { path: '/mcp', enabled },
    auth: 'session',
    user: { username: 'alice', role },
    token: null,
    scopes: []
  };
}

/** `data` of the connection route as the backend answers a bearer token. */
function tokenConnection(overrides: Record<string, unknown> = {}) {
  return {
    enabled: true,
    endpoint: '/mcp',
    allowed_roles: ['admin', 'editor', 'user'],
    auth: 'token',
    identity: { username: 'alice', role: 'editor' },
    scopes: ['labs:read'],
    token: { id: 'tok-1', name: 'Laptop client', prefix: 'nova_pat_9f3a1c7e5b2d', expires_at: '2026-12-29T17:05:00Z' },
    ...overrides
  };
}

async function testPastedToken(value: string = SECRET): Promise<HTMLElement> {
  await fireEvent.input(screen.getByTestId('api-token-test-secret'), { target: { value } });
  await fireEvent.click(screen.getByTestId('api-token-check-connection'));
  return screen.findByTestId('api-token-connection-result');
}

interface Refusal {
  status: number;
  detail: unknown;
}

interface FakeState {
  tokens: ApiTokenEntry[];
  listStatus: number;
  connectionData: unknown;
  connectionRefusal: Refusal | null;
  /** The connection route's answer to a bearer token rather than the session. */
  tokenData: unknown;
  tokenRefusal: Refusal | null;
  /** `data` of `GET /api/system/settings`; a refusal when it carries `status`. */
  system: Record<string, unknown> | Refusal;
  createRefusal: Refusal | null;
  revokeRefusal: Refusal | null;
  /** Paths whose request rejects before any response (the backend is unreachable). */
  unreachable: string[];
  created: ApiTokenCreateRequest[];
  revoked: string[];
}

function token(overrides: Partial<ApiTokenEntry> = {}): ApiTokenEntry {
  return {
    id: 'tok-1',
    name: 'Laptop client',
    prefix: 'nova_pat_9f3a1c7e5b2d',
    scopes: [READ_SCOPE],
    expires_at: new Date(NOW + 30 * DAY).toISOString(),
    last_used_at: null,
    revoked_at: null,
    lab_prefix: null,
    ...overrides
  };
}

function ok(data: unknown): Response {
  return new Response(JSON.stringify({ code: 200, status: 'success', message: 'ok', data }), {
    status: 200,
    headers: { 'Content-Type': 'application/json' }
  });
}

function refused(status: number, detail: unknown): Response {
  return new Response(JSON.stringify({ detail }), { status, headers: { 'Content-Type': 'application/json' } });
}

/** A stateful fake of the three token routes, the connection check and system settings. */
function fakeApi(initial: Partial<FakeState> = {}): FakeState {
  const state: FakeState = {
    tokens: [],
    listStatus: 200,
    connectionData: connection(),
    connectionRefusal: null,
    tokenData: tokenConnection(),
    tokenRefusal: null,
    system: {},
    createRefusal: null,
    revokeRefusal: null,
    unreachable: [],
    created: [],
    revoked: [],
    ...initial
  };
  let counter = 100;
  const fetchMock = vi.fn(async (url: string, init?: RequestInit): Promise<Response> => {
    const method = init?.method ?? 'GET';
    if (state.unreachable.includes(url)) throw new TypeError('Failed to fetch');
    if (url === '/api/account/api-tokens' && method === 'GET') {
      return state.listStatus === 200
        ? ok(state.tokens)
        : refused(state.listStatus, {
            code: state.listStatus,
            status: 'fail',
            message: state.listStatus === 404 ? 'Not Found.' : 'Internal Server Error.'
          });
    }
    if (url === '/api/account/api-tokens' && method === 'POST') {
      if (state.createRefusal) return refused(state.createRefusal.status, state.createRefusal.detail);
      const body = JSON.parse(init?.body as string) as ApiTokenCreateRequest;
      state.created.push(body);
      const entry = {
        id: `tok-${counter++}`,
        name: body.name,
        prefix: 'nova_pat_c0ffee12ab34',
        scopes: body.scopes,
        expires_at: new Date(NOW + body.expires_in_days * DAY).toISOString(),
        last_used_at: null,
        revoked_at: null,
        // The server stores the restriction relative to the labs directory.
        lab_prefix: body.lab_prefix ? body.lab_prefix.replace(/^\//, '') : null
      };
      state.tokens = [entry, ...state.tokens];
      return ok({ ...entry, token: SECRET });
    }
    if (url.startsWith('/api/account/api-tokens/tok-') && method === 'DELETE') {
      if (state.revokeRefusal) return refused(state.revokeRefusal.status, state.revokeRefusal.detail);
      const id = decodeURIComponent(url.slice('/api/account/api-tokens/'.length));
      state.revoked.push(id);
      const row = state.tokens.find((item) => item.id === id);
      const revoked = row ? { ...row, revoked_at: new Date(NOW).toISOString() } : null;
      state.tokens = state.tokens.map((item) => (item.id === id && revoked ? revoked : item));
      return row ? ok(revoked) : refused(404, { code: 404, status: 'fail', message: 'Token not found.' });
    }
    if (url === '/api/account/api-tokens/connection') {
      if (new Headers(init?.headers).has('Authorization')) {
        if (state.tokenRefusal) return refused(state.tokenRefusal.status, state.tokenRefusal.detail);
        return ok(state.tokenData);
      }
      if (state.connectionRefusal) return refused(state.connectionRefusal.status, state.connectionRefusal.detail);
      return ok(state.connectionData);
    }
    if (url === '/api/system/settings') {
      return 'status' in state.system ? refused((state.system as Refusal).status, (state.system as Refusal).detail) : ok(state.system);
    }
    throw new Error(`unexpected request ${method} ${url}`);
  });
  vi.stubGlobal('fetch', fetchMock);
  return state;
}

function pushedToasts(): string[] {
  const messages: string[] = [];
  const unsubscribe = toastStore.subscribe((items) => {
    messages.length = 0;
    messages.push(...items.map((item) => item.message));
  });
  unsubscribe();
  return messages;
}

function clearToasts(): void {
  const unsubscribe = toastStore.subscribe((items) => items.forEach((item) => toastStore.remove(item.id)));
  unsubscribe();
}

function browserStorage(): string {
  return JSON.stringify([Object.entries(window.localStorage), Object.entries(window.sessionStorage), document.cookie]);
}

function fetchCalls(method: string): Array<[string, RequestInit | undefined]> {
  return (vi.mocked(fetch).mock.calls as Array<[string, RequestInit | undefined]>).filter(([, init]) => (init?.method ?? 'GET') === method);
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date(NOW));
  window.localStorage.clear();
  window.sessionStorage.clear();
  clearToasts();
  authStore.setUser({ username: 'alice', role: 'editor' });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
  authStore.clear();
  delete (navigator as { clipboard?: unknown }).clipboard;
});

async function openCreateForm(): Promise<HTMLElement> {
  await fireEvent.click(screen.getByTestId('api-token-new'));
  return screen.getByTestId('api-token-form');
}

async function fillCreateForm(values: { name: string; scopes?: string[]; expiry?: string; labPrefix?: string }) {
  await fireEvent.input(screen.getByTestId('api-token-name'), { target: { value: values.name } });
  for (const scope of values.scopes ?? []) {
    await fireEvent.click(screen.getByTestId(`api-token-scope-input-${scope}`));
  }
  if (values.expiry !== undefined) {
    await fireEvent.change(screen.getByTestId('api-token-expiry'), { target: { value: values.expiry } });
  }
  if (values.labPrefix !== undefined) {
    await fireEvent.input(screen.getByTestId('api-token-lab-prefix'), { target: { value: values.labPrefix } });
  }
}

describe('ApiTokens (#438)', () => {
  it('renders the endpoint with the switch the running backend reported, and examples that carry only a placeholder', async () => {
    fakeApi({ system: { lab_automation: { mcp_enabled: true, mcp_effective: true, assistant_enabled: false, assistant_effective: false, assistant_configured: true } } });
    render(ApiTokens);
    await screen.findByTestId('api-token-list');

    expect(screen.getByTestId('mcp-endpoint')).toHaveAttribute('data-state', 'enabled');
    expect(screen.getByTestId('mcp-endpoint-state')).toHaveTextContent('Enabled');
    expect(screen.getByTestId('mcp-endpoint-url')).toHaveTextContent(`${ORIGIN}/mcp`);
    expect(screen.queryByTestId('mcp-endpoint-disabled-note')).toBeNull();
    expect(screen.queryByTestId('mcp-endpoint-restart-note')).toBeNull();
    expect(screen.getByTestId('mcp-assistant-state')).toHaveTextContent('Lab assistant: disabled');
    expect(screen.getByTestId('api-token-empty')).toBeInTheDocument();
    // The probe runs once on mount, silently: no result panel until asked.
    expect(screen.queryByTestId('api-token-connection-result')).toBeNull();

    const config = screen.getByTestId('api-token-config-example');
    expect(config).toHaveTextContent(TOKEN_PLACEHOLDER);
    expect(JSON.parse(config.textContent ?? '')).toMatchObject({
      mcpServers: { 'nova-ve': { url: `${ORIGIN}/mcp`, headers: { Authorization: `Bearer ${TOKEN_PLACEHOLDER}` } } }
    });
    const call = screen.getByTestId('api-token-call-example').textContent ?? '';
    expect(call).toContain(`curl --fail-with-body -sS ${ORIGIN}/mcp`);
    expect(call).toContain(`Authorization: Bearer ${TOKEN_PLACEHOLDER}`);
    expect(call).toContain('"method":"initialize"');
    expect(call).toContain('"method":"tools/call","params":{"name":"whoami"');
    expect(document.body.textContent).not.toContain(SECRET);
    expect(fetchCalls('GET').map(([url]) => url)).toEqual(
      expect.arrayContaining(['/api/account/api-tokens', '/api/account/api-tokens/connection', '/api/system/settings'])
    );
  });

  // #470
  it('keeps the curl example closed until it is opened, and copies it whole either way', async () => {
    fakeApi();
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    render(ApiTokens);
    await screen.findByTestId('api-token-list');

    const disclosure = screen.getByTestId('api-token-call-disclosure');
    expect(disclosure.tagName).toBe('DETAILS');
    expect(disclosure).not.toHaveAttribute('open');
    // The complete example sits behind the disclosure, not a trimmed copy.
    const example = screen.getByTestId('api-token-call-example').textContent ?? '';
    expect(example).toContain('"method":"initialize"');
    expect(example).toContain('"name":"whoami"');

    await fireEvent.click(screen.getByTestId('api-token-call-copy'));
    expect(writeText).toHaveBeenLastCalledWith(example);
    // Copying is not opening.
    expect(disclosure).not.toHaveAttribute('open');

    await fireEvent.click(disclosure.querySelector('summary')!);
    expect(disclosure).toHaveAttribute('open');
    expect(screen.getByTestId('api-token-call-example')).toHaveTextContent('"method":"initialize"');
  });

  it('lays its buttons out as one row that never wraps the label beside its icon', async () => {
    fakeApi();
    render(ApiTokens);
    await screen.findByTestId('api-token-list');
    // Tailwind's preflight makes <svg> a block box; without the flex row the
    // icon stacks over the label and the button grows tall (#470).
    const iconButtons = ['api-token-new', 'mcp-endpoint-copy', 'api-token-config-copy', 'api-token-call-copy', 'api-token-check-connection'];
    for (const id of iconButtons) {
      expect(screen.getByTestId(id), id).toHaveClass('inline-flex', 'items-center', 'whitespace-nowrap');
      expect(screen.getByTestId(id).querySelector('svg')).not.toBeNull();
    }
    await openCreateForm();
    expect(screen.getByTestId('api-token-submit')).toHaveClass('inline-flex', 'items-center', 'whitespace-nowrap');
    expect(screen.getByTestId('api-token-form-cancel')).toHaveClass('inline-flex', 'items-center', 'whitespace-nowrap');
  });

  it('lists tokens with status, permissions, restriction, expiry and last use', async () => {
    fakeApi({
      tokens: [
        token({ scopes: [READ_SCOPE, 'labs:write', 'nodes:run', 'custom:thing'], lab_prefix: 'training', last_used_at: new Date(NOW - 3_600_000).toISOString() }),
        token({ id: 'tok-exp', name: 'Old script', expires_at: new Date(NOW - DAY).toISOString(), last_used_at: null, lab_prefix: 'training/bgp.json' }),
        token({ id: 'tok-rev', name: 'Leaked', revoked_at: new Date(NOW - 2 * DAY).toISOString() })
      ]
    });
    render(ApiTokens);
    await screen.findByTestId('api-token-list');

    const live = screen.getByTestId('api-token-row-tok-1');
    expect(live).toHaveAttribute('data-status', 'active');
    expect(live).toHaveTextContent('Laptop client');
    expect(live).toHaveTextContent('nova_pat_9f3a1c7e5b2d…');
    expect(screen.getByTestId('api-token-status-tok-1')).toHaveTextContent('Active');
    expect(screen.getByTestId('api-token-scope-chip-tok-1-labs:read')).toHaveTextContent('Read labs');
    expect(screen.getByTestId('api-token-scope-chip-tok-1-labs:write')).toHaveTextContent('Edit topology');
    expect(screen.getByTestId('api-token-scope-chip-tok-1-nodes:run')).toHaveTextContent('Operate nodes');
    expect(screen.getByTestId('api-token-scope-chip-tok-1-custom:thing')).toHaveTextContent('custom:thing');
    expect(screen.getByTestId('api-token-lifetimes-tok-1')).toHaveTextContent('Restricted to /training');
    expect(screen.getByTestId('api-token-lifetimes-tok-1')).toHaveTextContent('(in 30 days)');
    expect(screen.getByTestId('api-token-lifetimes-tok-1')).toHaveTextContent('Last used');
    expect(within(live).getByTestId('api-token-revoke-tok-1')).toBeInTheDocument();
    expect(within(live).getByTestId('api-token-replace-tok-1')).toBeInTheDocument();

    const expired = screen.getByTestId('api-token-row-tok-exp');
    expect(expired).toHaveAttribute('data-status', 'expired');
    expect(screen.getByTestId('api-token-status-tok-exp')).toHaveTextContent('Expired');
    expect(screen.getByTestId('api-token-lifetimes-tok-exp')).toHaveTextContent('Restricted to /training/bgp.json');
    expect(screen.getByTestId('api-token-lifetimes-tok-exp')).toHaveTextContent('Never used');

    // Revoked tokens stay listed for the record, without actions.
    const revoked = screen.getByTestId('api-token-row-tok-rev');
    expect(revoked).toHaveAttribute('data-status', 'revoked');
    expect(screen.getByTestId('api-token-status-tok-rev')).toHaveTextContent('Revoked');
    expect(screen.getByTestId('api-token-lifetimes-tok-rev')).toHaveTextContent('All labs you can open');
    expect(within(revoked).queryByRole('button')).toBeNull();
  });

  describe('creating a token', () => {
    it('opens a labelled form with the read scope locked, the server catalog and the name focused', async () => {
      fakeApi();
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      const form = await openCreateForm();

      expect(document.activeElement).toBe(screen.getByTestId('api-token-name'));
      expect((within(form).getByLabelText('Name') as HTMLInputElement).id).toBe('api-token-name');
      expect((within(form).getByLabelText(/^Expires after/) as HTMLSelectElement).value).toBe('30');
      expect((within(form).getByLabelText('Restrict to folder or lab (optional)') as HTMLInputElement).value).toBe('');
      const read = screen.getByTestId(`api-token-scope-input-${READ_SCOPE}`);
      expect(read).toBeChecked();
      expect(read).toBeDisabled();
      expect(screen.getByTestId('api-token-scope-nodes:run')).toHaveTextContent('starting, stopping and wiping nodes');
      expect(screen.getByTestId('api-token-scope-labs:write')).toHaveTextContent('Includes read access.');
      expect(within(form).getByRole('checkbox', { name: /Edit topology labs:write/ })).not.toBeChecked();
      expect(within(form).getByRole('group', { name: 'Permissions' })).toBe(screen.getByTestId('api-token-scopes'));
      expect([...screen.getByTestId('api-token-expiry').querySelectorAll('option')].map((option) => option.value)).toEqual(['7', '30', '90', '365']);
      expect(screen.getByTestId('api-token-expiry-help')).toHaveTextContent(
        'Tokens expire after 1 to 365 days, never without an expiry; this account may hold 20 active tokens and create 10 per hour.'
      );
      await fireEvent.click(screen.getByTestId('api-token-form-cancel'));
      expect(screen.queryByTestId('api-token-form')).toBeNull();
      expect(document.activeElement).toBe(screen.getByTestId('api-token-new'));
    });

    it('locks the admin scope to administrators', async () => {
      fakeApi();
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      await openCreateForm();
      const admin = screen.getByTestId('api-token-scope-input-admin');
      expect(admin).toBeDisabled();
      expect(admin).not.toBeChecked();
      expect(screen.getByTestId('api-token-scope-admin')).toHaveTextContent('Needs an administrator account.');
      cleanup();

      authStore.setUser({ username: 'root', role: 'admin' });
      fakeApi({ connectionData: connection(true, 'admin') });
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      await openCreateForm();
      expect(screen.getByTestId('api-token-scope-input-admin')).toBeEnabled();
      expect(screen.getByTestId('api-token-scope-admin')).not.toHaveTextContent('Needs an administrator account.');
    });

    it('validates locally before sending anything', async () => {
      const state = fakeApi();
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      await openCreateForm();

      await fireEvent.click(screen.getByTestId('api-token-submit'));
      await screen.findByTestId('api-token-name-error');
      expect(screen.getByTestId('api-token-name-error')).toHaveTextContent('Give the token a name');
      expect(screen.getByTestId('api-token-name')).toHaveAttribute('aria-invalid', 'true');
      await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('api-token-name')));

      await fireEvent.input(screen.getByTestId('api-token-name'), { target: { value: 'Laptop' } });
      await fireEvent.input(screen.getByTestId('api-token-lab-prefix'), { target: { value: '/a/../b' } });
      await fireEvent.click(screen.getByTestId('api-token-submit'));
      await screen.findByTestId('api-token-lab-prefix-error');
      expect(screen.getByTestId('api-token-lab-prefix-error')).toHaveTextContent('. or ..');
      expect(screen.getByTestId('api-token-lab-prefix')).toHaveAttribute('aria-invalid', 'true');
      await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('api-token-lab-prefix')));
      expect(screen.queryByTestId('api-token-name-error')).toBeNull();
      expect(state.created).toEqual([]);
    });

    it('sends explicit grants, the chosen expiry and the restriction, then shows the secret once', async () => {
      const state = fakeApi();
      const logs = ['log', 'info', 'debug', 'warn', 'error'].map((level) => vi.spyOn(console, level as 'log').mockImplementation(() => {}));
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      await openCreateForm();
      await fillCreateForm({ name: '  Laptop client  ', scopes: ['labs:write', 'nodes:run'], expiry: '7', labPrefix: ' /training/ ' });

      await fireEvent.click(screen.getByTestId('api-token-submit'));

      const created = await screen.findByTestId('api-token-created');
      expect(state.created).toEqual([{ name: 'Laptop client', scopes: [READ_SCOPE, 'labs:write', 'nodes:run'], expires_in_days: 7, lab_prefix: '/training' }]);
      expect(screen.getByTestId('api-token-secret')).toHaveTextContent(SECRET);
      expect(created).toHaveTextContent('Token “Laptop client” created');
      await waitFor(() => expect(document.activeElement).toBe(created));
      expect(screen.queryByTestId('api-token-form')).toBeNull();
      // Listed already, without the secret; the stored restriction reads as a path.
      const row = screen.getByTestId('api-token-row-tok-100');
      expect(row).toHaveTextContent('Restricted to /training');
      expect(row).not.toHaveTextContent(SECRET);
      expect(screen.getByTestId('api-token-config-example')).not.toHaveTextContent(SECRET);
      // Nothing persistent, nothing logged.
      expect(browserStorage()).not.toContain(SECRET);
      for (const spy of logs) {
        for (const call of spy.mock.calls) expect(JSON.stringify(call)).not.toContain(SECRET);
      }

      // Dismissing drops the secret from the page and returns focus.
      await fireEvent.click(screen.getByTestId('api-token-created-dismiss'));
      expect(screen.queryByTestId('api-token-created')).toBeNull();
      expect(document.body.textContent).not.toContain(SECRET);
      expect(browserStorage()).not.toContain(SECRET);
      expect(document.activeElement).toBe(screen.getByTestId('api-token-new'));
    });

    it('keeps the form and names the field when the server refuses', async () => {
      fakeApi({ createRefusal: { status: 422, detail: [{ loc: ['body', 'lab_prefix'], msg: 'Input should be a valid path', type: 'value_error' }] } });
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      await openCreateForm();
      await fillCreateForm({ name: 'Laptop', labPrefix: '/nowhere' });

      await fireEvent.click(screen.getByTestId('api-token-submit'));

      await screen.findByTestId('api-token-form-error');
      expect(screen.getByTestId('api-token-form-error')).toHaveTextContent('lab_prefix: Input should be a valid path');
      expect(screen.getByTestId('api-token-lab-prefix-error')).toHaveTextContent('Input should be a valid path');
      expect(screen.getByTestId('api-token-lab-prefix')).toHaveAttribute('aria-invalid', 'true');
      expect(screen.getByTestId('api-token-name')).not.toHaveAttribute('aria-invalid');
      expect(screen.getByTestId('api-token-form')).toBeInTheDocument();
      expect(screen.queryByTestId('api-token-created')).toBeNull();
      await waitFor(() => expect(screen.getByTestId('api-token-submit')).toBeEnabled());
    });

    it('maps a reason-coded refusal onto its control and shows the server message', async () => {
      fakeApi({
        createRefusal: {
          status: 403,
          detail: { code: 403, status: 'forbidden', message: 'Only an administrator can create a token with the admin scope.', reason: 'admin_scope_requires_admin_role' }
        }
      });
      authStore.setUser({ username: 'root', role: 'admin' });
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      await openCreateForm();
      await fillCreateForm({ name: 'Ops', scopes: ['admin'] });

      await fireEvent.click(screen.getByTestId('api-token-submit'));

      await screen.findByTestId('api-token-form-error');
      expect(screen.getByTestId('api-token-form-error')).toHaveTextContent('Only an administrator can create a token with the admin scope.');
      expect(screen.getByTestId('api-token-scopes-error')).toHaveTextContent('Only an administrator');
      // Focus lands on the first scope this account can grant.
      await waitFor(() =>
        expect(document.activeElement).toBe(screen.getByTestId('api-token-scope-input-labs:write'))
      );
    });

    it('copies the secret and the examples through the clipboard only', async () => {
      fakeApi();
      const writeText = vi.fn(async () => {});
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      await openCreateForm();
      await fireEvent.input(screen.getByTestId('api-token-name'), { target: { value: 'Laptop' } });
      await fireEvent.click(screen.getByTestId('api-token-submit'));
      await screen.findByTestId('api-token-secret');

      await fireEvent.click(screen.getByTestId('api-token-config-copy'));
      expect(writeText).toHaveBeenLastCalledWith(screen.getByTestId('api-token-config-example').textContent);
      expect(String(writeText.mock.calls.at(-1)?.[0])).toContain(TOKEN_PLACEHOLDER);
      expect(screen.getByTestId('api-token-config-copy')).toHaveTextContent('Copied');

      await fireEvent.click(screen.getByTestId('api-token-secret-copy'));
      expect(writeText).toHaveBeenLastCalledWith(SECRET);
      expect(screen.getByTestId('api-token-secret-copy')).toHaveTextContent('Copied');

      writeText.mockRejectedValue(new Error('denied'));
      await fireEvent.click(screen.getByTestId('mcp-endpoint-copy'));
      expect(screen.getByTestId('api-token-copy-failed')).toHaveTextContent('Copy failed');
    });
  });

  describe('replace', () => {
    it('starts from the old token and revokes it once the replacement exists', async () => {
      const state = fakeApi({ tokens: [token({ scopes: [READ_SCOPE, 'console:config'], lab_prefix: 'training' })] });
      render(ApiTokens);
      await screen.findByTestId('api-token-row-tok-1');
      screen.getByTestId('api-token-replace-tok-1').focus();
      await fireEvent.click(screen.getByTestId('api-token-replace-tok-1'));

      expect(screen.getByTestId('api-token-form-title')).toHaveTextContent('Replace token');
      expect((screen.getByTestId('api-token-name') as HTMLInputElement).value).toBe('Laptop client');
      expect(screen.getByTestId('api-token-scope-input-console:config')).toBeChecked();
      expect(screen.getByTestId('api-token-scope-input-labs:write')).not.toBeChecked();
      expect((screen.getByTestId('api-token-lab-prefix') as HTMLInputElement).value).toBe('/training');
      const revokeOld = screen.getByTestId('api-token-revoke-old');
      expect(revokeOld).toHaveTextContent('Revoke “Laptop client” once the replacement is created');
      expect(within(revokeOld).getByRole('checkbox')).toBeChecked();

      await fireEvent.click(screen.getByTestId('api-token-submit'));

      await screen.findByTestId('api-token-created');
      expect(state.created).toEqual([{ name: 'Laptop client', scopes: [READ_SCOPE, 'console:config'], expires_in_days: 30, lab_prefix: '/training' }]);
      await waitFor(() => expect(state.revoked).toEqual(['tok-1']));
      // The old row retires once the revoke lands.
      await waitFor(() => expect(screen.getByTestId('api-token-status-tok-1')).toHaveTextContent('Revoked'));
      expect(screen.queryByTestId('api-token-revoke-tok-1')).toBeNull();
      expect(screen.getByTestId('api-token-row-tok-100')).toHaveAttribute('data-status', 'active');
      expect(pushedToasts().some((message) => message.includes('Revoked the replaced token'))).toBe(true);
    });

    it('leaves the old token alone when the box is cleared, and when the server refuses the create', async () => {
      const state = fakeApi({ tokens: [token()] });
      render(ApiTokens);
      await screen.findByTestId('api-token-row-tok-1');
      await fireEvent.click(screen.getByTestId('api-token-replace-tok-1'));
      await fireEvent.click(within(screen.getByTestId('api-token-revoke-old')).getByRole('checkbox'));
      await fireEvent.click(screen.getByTestId('api-token-submit'));
      await screen.findByTestId('api-token-created');
      expect(state.revoked).toEqual([]);
      expect(screen.getByTestId('api-token-status-tok-1')).toHaveTextContent('Active');

      cleanup();
      const refusing = fakeApi({
        tokens: [token()],
        createRefusal: { status: 409, detail: { code: 409, status: 'fail', message: 'This account already holds 20 active tokens, the most allowed. Revoke one first.', reason: 'active_token_limit' } }
      });
      render(ApiTokens);
      await screen.findByTestId('api-token-row-tok-1');
      await fireEvent.click(screen.getByTestId('api-token-replace-tok-1'));
      await fireEvent.click(screen.getByTestId('api-token-submit'));
      await screen.findByTestId('api-token-form-error');
      expect(screen.getByTestId('api-token-form-error')).toHaveTextContent('Revoke one first.');
      expect(refusing.revoked).toEqual([]);
      expect(screen.getByTestId('api-token-form')).toBeInTheDocument();
    });

    it('keeps the replacement and says so when the old token cannot be revoked', async () => {
      fakeApi({ tokens: [token()], revokeRefusal: { status: 500, detail: { code: 500, status: 'error', message: 'Database unavailable.' } } });
      render(ApiTokens);
      await screen.findByTestId('api-token-row-tok-1');
      await fireEvent.click(screen.getByTestId('api-token-replace-tok-1'));
      await fireEvent.click(screen.getByTestId('api-token-submit'));
      await screen.findByTestId('api-token-created');
      await waitFor(() =>
        expect(pushedToasts().some((message) => message.includes('could not be revoked') && message.includes('Database unavailable.'))).toBe(true)
      );
      expect(screen.getByTestId('api-token-status-tok-1')).toHaveTextContent('Active');
    });
  });

  describe('revoke', () => {
    it('asks first, cancels without a request, and returns focus', async () => {
      const state = fakeApi({ tokens: [token()] });
      render(ApiTokens);
      await screen.findByTestId('api-token-row-tok-1');
      const revoke = screen.getByTestId('api-token-revoke-tok-1');
      revoke.focus();
      await fireEvent.click(revoke);

      const confirm = screen.getByTestId('api-token-revoke-confirm');
      expect(confirm).toHaveTextContent('Revoke token');
      expect(confirm).toHaveTextContent('stops working immediately');
      await fireEvent.click(within(confirm).getByTestId('api-token-revoke-confirm-cancel'));
      expect(state.revoked).toEqual([]);
      expect(screen.queryByTestId('api-token-revoke-confirm')).toBeNull();
      expect(document.activeElement).toBe(revoke);
    });

    it('revokes on confirmation, retires the row and lands focus inside the section', async () => {
      const state = fakeApi({ tokens: [token()] });
      render(ApiTokens);
      await screen.findByTestId('api-token-row-tok-1');
      screen.getByTestId('api-token-revoke-tok-1').focus();
      await fireEvent.click(screen.getByTestId('api-token-revoke-tok-1'));

      await fireEvent.click(within(screen.getByTestId('api-token-revoke-confirm')).getByTestId('api-token-revoke-confirm-confirm'));

      await waitFor(() => expect(state.revoked).toEqual(['tok-1']));
      await waitFor(() => expect(screen.queryByTestId('api-token-revoke-confirm')).toBeNull());
      await waitFor(() => expect(screen.getByTestId('api-token-status-tok-1')).toHaveTextContent('Revoked'));
      expect(screen.queryByTestId('api-token-revoke-tok-1')).toBeNull();
      expect(pushedToasts().some((message) => message.startsWith('Revoked “Laptop client”'))).toBe(true);
      expect(document.activeElement).toBe(screen.getByTestId('api-token-new'));
    });

    it('reports a refused revoke and leaves the token listed as active', async () => {
      fakeApi({ tokens: [token()], revokeRefusal: { status: 404, detail: { code: 404, status: 'fail', message: 'Token not found.' } } });
      render(ApiTokens);
      await screen.findByTestId('api-token-row-tok-1');
      await fireEvent.click(screen.getByTestId('api-token-revoke-tok-1'));
      await fireEvent.click(within(screen.getByTestId('api-token-revoke-confirm')).getByTestId('api-token-revoke-confirm-confirm'));

      await waitFor(() => expect(pushedToasts()).toContain('Token not found.'));
      expect(screen.queryByTestId('api-token-revoke-confirm')).toBeNull();
      expect(screen.getByTestId('api-token-status-tok-1')).toHaveTextContent('Active');
      expect(screen.getByTestId('api-token-revoke-tok-1')).toBeInTheDocument();
    });
  });

  describe('connection check', () => {
    it('tests a pasted token on its own and forgets the pasted secret', async () => {
      fakeApi();
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      expect(screen.getByTestId('api-token-check-connection')).toBeDisabled();

      const result = await testPastedToken();

      expect(result).toHaveAttribute('data-state', 'ok');
      expect(screen.getByTestId('api-token-connection-title')).toHaveTextContent('Token accepted');
      expect(result).toHaveTextContent('does not test the /mcp transport');
      expect(screen.getByTestId('api-token-connection-identity')).toHaveTextContent('Verified the token as alice (role: editor)');
      expect(screen.getByTestId('api-token-connection-endpoint')).toHaveTextContent('Endpoint /mcp: enabled');
      const probes = fetchCalls('GET').filter(([url]) => url === '/api/account/api-tokens/connection');
      expect(probes).toHaveLength(2);
      expect(probes[1][1]).toMatchObject({ credentials: 'omit', headers: { Authorization: `Bearer ${SECRET}` } });
      expect(screen.getByTestId('api-token-test-secret')).toHaveValue('');
      expect(document.body.textContent).not.toContain(SECRET);
      expect(browserStorage()).not.toContain(SECRET);
      // The token's own scopes do not narrow what a new token may be granted.
      await openCreateForm();
      expect(screen.getByTestId('api-token-scope-input-nodes:run')).toBeEnabled();
    });

    it('tests the newly created token, and only until its secret is dismissed', async () => {
      fakeApi();
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      await openCreateForm();
      await fillCreateForm({ name: 'Fresh' });
      await fireEvent.click(screen.getByTestId('api-token-submit'));
      await screen.findByTestId('api-token-created');

      await fireEvent.click(screen.getByTestId('api-token-check-connection'));
      await screen.findByTestId('api-token-connection-result');

      const probe = fetchCalls('GET').filter(([url]) => url === '/api/account/api-tokens/connection')[1];
      expect(probe[1]).toMatchObject({ credentials: 'omit', headers: { Authorization: `Bearer ${SECRET}` } });
      await fireEvent.click(screen.getByTestId('api-token-created-dismiss'));
      expect(screen.getByTestId('api-token-check-connection')).toBeDisabled();
    });

    it.each([
      ['an invalid token', 401, { code: 401, status: 'unauthorized', message: 'Invalid, expired or revoked token (90001).' }, 'unauthorized', 'Invalid credentials (401)'],
      ['a refused role', 403, { code: 403, status: 'forbidden', message: 'Role refused.', reason: 'role_not_allowed' }, 'role', 'Role not allowed (403)'],
      ['a missing scope', 403, { code: 403, status: 'forbidden', message: 'Token lacks the required scope.', reason: 'insufficient_scope' }, 'scope', 'No usable permission'],
      ['a throttled address', 429, { code: 429, status: 'fail', message: 'Too many invalid credentials. Retry later.', reason: 'authentication_throttled' }, 'throttled', 'Too many invalid attempts (429)'],
      ['a 404', 404, { code: 404, status: 'fail', message: 'Not Found.' }, 'unavailable', 'Endpoint unavailable'],
      ['an odd status', 418, { code: 418, status: 'fail', message: 'Short and stout.' }, 'failed', 'Connection check failed']
    ] as const)('distinguishes %s and keeps the session', async (_label, status, detail, state, title) => {
      fakeApi({ tokenRefusal: { status, detail } });
      render(ApiTokens);
      await screen.findByTestId('api-token-list');

      const result = await testPastedToken();

      expect(result).toHaveAttribute('data-state', state);
      expect(screen.getByTestId('api-token-connection-title')).toHaveTextContent(title);
      expect(screen.getByTestId('api-token-connection-detail')).toHaveTextContent(detail.message);
      expect(get(authStore).user).toMatchObject({ username: 'alice' });
    });

    it('names the roles the endpoint admits and says when yours is not one', async () => {
      fakeApi({ connectionData: { ...connection(), allowed_roles: ['admin'] } });
      render(ApiTokens);
      await screen.findByTestId('api-token-list');

      expect(screen.getByTestId('mcp-allowed-roles')).toHaveTextContent('Roles allowed to connect: admin. Your role (editor) is not one of them.');
    });

    it('tells an unreachable backend and a switch that is off apart', async () => {
      const f = fakeApi({ unreachable: ['/api/account/api-tokens/connection'] });
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      expect(screen.getByTestId('mcp-endpoint')).toHaveAttribute('data-state', 'unknown');
      expect(await testPastedToken()).toHaveAttribute('data-state', 'unavailable');

      f.unreachable = [];
      f.tokenData = tokenConnection({ enabled: false });
      await testPastedToken();
      expect(screen.getByTestId('api-token-connection-result')).toHaveAttribute('data-state', 'disabled');
      expect(screen.getByTestId('api-token-connection-title')).toHaveTextContent('MCP endpoint disabled');
      expect(screen.getByTestId('api-token-connection-endpoint')).toHaveTextContent('Endpoint /mcp: disabled');
      expect(screen.getByTestId('mcp-endpoint')).toHaveAttribute('data-state', 'disabled');
      expect(screen.getByTestId('mcp-endpoint-disabled-note')).toBeInTheDocument();
    });
  });

  describe('endpoint settings state', () => {
    it('reads the configured and effective switches from system settings when the probe is unavailable', async () => {
      fakeApi({
        unreachable: ['/api/account/api-tokens/connection'],
        system: { lab_automation: { mcp_enabled: true, mcp_effective: false, assistant_enabled: true, assistant_effective: false, assistant_configured: true } }
      });
      render(ApiTokens);
      await screen.findByTestId('api-token-list');

      expect(screen.getByTestId('mcp-endpoint')).toHaveAttribute('data-state', 'disabled');
      expect(screen.getByTestId('mcp-endpoint-state')).toHaveTextContent('Disabled');
      expect(screen.getByTestId('mcp-endpoint-disabled-note')).toHaveTextContent('prepare tokens');
      expect(screen.getByTestId('mcp-endpoint-restart-note')).toHaveTextContent('turned the endpoint on; the change applies after the backend restarts');
      expect(screen.getByTestId('mcp-assistant-state')).toHaveTextContent('Lab assistant: disabled');
      expect(screen.getByTestId('api-token-new')).toBeEnabled();
    });

    it('lets the running endpoint override a stale configured value and never claims a switch it was not told', async () => {
      const f = fakeApi({ system: { lab_automation: { mcp_enabled: false, mcp_effective: false } }, connectionData: connection(true) });
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      expect(screen.getByTestId('mcp-endpoint')).toHaveAttribute('data-state', 'enabled');
      expect(screen.getByTestId('mcp-endpoint-restart-note')).toHaveTextContent('turned the endpoint off; the change applies after the backend restarts');
      cleanup();

      fakeApi({ system: {}, connectionData: connection(null) });
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      expect(screen.getByTestId('mcp-endpoint')).toHaveAttribute('data-state', 'unknown');
      expect(screen.getByTestId('mcp-endpoint-unknown-note')).toBeInTheDocument();
      expect(screen.queryByTestId('mcp-endpoint-restart-note')).toBeNull();
      expect(screen.queryByTestId('mcp-assistant-state')).toBeNull();
      expect(f.created).toEqual([]);
    });

    it('applies the published token policy to the expiry choices', async () => {
      fakeApi({ connectionData: { ...connection(), capabilities: { ...capabilities(), limits: { max_active_tokens: 5, max_creations_per_window: 3, window_seconds: 1800, min_expiry_days: 1, max_expiry_days: 30 }, default_expiry_days: 7 } } });
      render(ApiTokens);
      await screen.findByTestId('api-token-list');
      await openCreateForm();

      const select = screen.getByTestId('api-token-expiry') as HTMLSelectElement;
      expect([...select.querySelectorAll('option')].map((option) => option.value)).toEqual(['7', '30']);
      expect(select.value).toBe('7');
      expect(screen.getByTestId('api-token-expiry-help')).toHaveTextContent('Tokens expire after 1 to 30 days');
      expect(screen.getByTestId('api-token-expiry-help')).toHaveTextContent('hold 5 active tokens and create 3 per 30 minutes');
      expect(screen.getByTestId('api-token-expiry')).toHaveAccessibleDescription(/1 to 30 days/);
    });
  });

  describe('loading', () => {
    it('says plainly when the backend has no token endpoint, and recovers on retry after an outage', async () => {
      const state = fakeApi({ listStatus: 404 });
      render(ApiTokens);
      await screen.findByTestId('api-token-unsupported');
      expect(screen.getByTestId('api-token-new')).toBeDisabled();
      expect(screen.getByTestId('mcp-endpoint')).toHaveAttribute('data-state', 'enabled');
      cleanup();

      state.listStatus = 500;
      render(ApiTokens);
      await screen.findByTestId('api-token-load-error');
      expect(screen.getByTestId('api-token-load-error')).toHaveTextContent('Internal Server Error.');
      expect(screen.queryByTestId('api-token-new')).not.toBeDisabled();
      state.listStatus = 200;
      state.tokens = [token()];
      await fireEvent.click(screen.getByTestId('api-token-retry'));
      await screen.findByTestId('api-token-row-tok-1');
      expect(screen.queryByTestId('api-token-load-error')).toBeNull();
    });

    it('shows the server message when the list is refused', async () => {
      fakeApi({ unreachable: ['/api/account/api-tokens'] });
      render(ApiTokens);
      await screen.findByTestId('api-token-load-error');
      expect(screen.getByTestId('api-token-load-error')).toHaveTextContent('Unable to reach the API. Check the backend connection and try again.');
    });

    it('drops the secret with the component', async () => {
      fakeApi();
      const view = render(ApiTokens);
      await screen.findByTestId('api-token-list');
      await openCreateForm();
      await fireEvent.input(screen.getByTestId('api-token-name'), { target: { value: 'Ephemeral' } });
      await fireEvent.click(screen.getByTestId('api-token-submit'));
      await screen.findByTestId('api-token-secret');

      view.unmount();
      await tick();
      expect(document.body.textContent).not.toContain(SECRET);
      expect(browserStorage()).not.toContain(SECRET);
    });
  });
});
