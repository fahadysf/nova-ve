// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Profile page (#261) in three sub-tabs (#470): User Profile, Appearance
 * (#421) and MCP (#438). The account form still loads and saves; the other
 * two panels mount independently of that load — including while the backend
 * predates the token endpoint — and a tab switch shows a panel without
 * remounting it.
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));

// The account form and the approval rows go through the shared client; the
// token section calls its routes directly (stubbed below through fetch).
vi.mock('$lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/api')>()),
  apiRequest: vi.fn()
}));

import ProfilePage from '../src/routes/(shell)/profile/+page.svelte';
import { ApiError, apiRequest } from '$lib/api';
import { authStore } from '$lib/stores/session';
import { READ_SCOPE } from '$lib/services/apiTokens';

const NOW = Date.parse('2026-11-29T17:05:00Z');
const ISSUE = 'https://github.com/fahadysf/nova-ve/issues/';

function ok(data: unknown): Response {
  return new Response(JSON.stringify({ code: 200, status: 'success', message: 'ok', data }), {
    status: 200,
    headers: { 'Content-Type': 'application/json' }
  });
}

function fakeApi(options: { user?: Record<string, unknown>; userFailure?: boolean; tokens?: boolean } = {}) {
  vi.mocked(apiRequest).mockImplementation(async (path: string, init?: { method?: string; body?: unknown }) => {
    const method = init?.method ?? 'GET';
    if (path === '/users/alice' && options.userFailure) throw new ApiError('Database unavailable.', { statusCode: 500 });
    if (path === '/users/alice' && method === 'GET') {
      return {
        code: 200,
        status: 'success',
        message: 'ok',
        data: options.user ?? { username: 'alice', email: 'alice@example.org', name: 'Alice', html5: true }
      };
    }
    if (path === '/users/alice' && method === 'PATCH') {
      return { code: 200, status: 'success', message: 'ok', data: { ...(init?.body as object) } };
    }
    if (path.startsWith('/labs/_/') && path.endsWith('-approvals')) {
      return { code: 200, status: 'success', message: 'ok', data: { approvals: [] } };
    }
    throw new Error(`unexpected request ${method} ${path}`);
  });
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string): Promise<Response> => {
      if (url === '/api/account/api-tokens') {
        if (options.tokens === false) {
          return new Response(JSON.stringify({ detail: { code: 404, status: 'fail', message: 'Not Found.' } }), { status: 404 });
        }
        return ok([
          {
            id: 'tok-1',
            name: 'Laptop client',
            prefix: 'nova_pat_9f3a1c7e5b2d',
            scopes: [READ_SCOPE],
            expires_at: new Date(NOW + 86_400_000).toISOString(),
            last_used_at: null,
            revoked_at: null,
            lab_prefix: null
          }
        ]);
      }
      if (url === '/api/account/api-tokens/connection') return ok({ endpoint: { path: '/mcp', enabled: true }, auth: 'session', user: { username: 'alice', role: 'editor' } });
      if (url === '/api/system/settings') return ok({});
      throw new Error(`unexpected request ${url}`);
    })
  );
}

const tabButton = (key: string) => screen.getByTestId(`profile-tab-${key}`);
const panel = (key: string) => screen.getByTestId(`profile-panel-${key}`);
const headerChip = () => screen.getByRole('link', { name: /tracked in #\d+/ });
const tokenLoads = () => vi.mocked(fetch).mock.calls.filter(([url]) => url === '/api/account/api-tokens').length;

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date(NOW));
  window.localStorage.clear();
  authStore.setUser({ username: 'alice', role: 'editor' });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  authStore.clear();
});

describe('Profile page tabs (#470)', () => {
  it('offers User Profile, Appearance and MCP in that order and opens on User Profile', async () => {
    fakeApi();
    render(ProfilePage);
    await screen.findByTestId('profile-name');

    expect(screen.getAllByRole('tab').map((tab) => tab.textContent?.trim())).toEqual(['User Profile', 'Appearance', 'MCP']);
    for (const key of ['profile', 'appearance', 'mcp']) {
      const selected = key === 'profile';
      expect(tabButton(key)).toHaveAttribute('aria-selected', String(selected));
      expect(tabButton(key)).toHaveAttribute('aria-controls', `profile-panel-${key}`);
      expect(tabButton(key)).toHaveAttribute('tabindex', selected ? '0' : '-1');
      // Every panel is mounted from the start; only the selected one is shown.
      if (selected) expect(panel(key)).not.toHaveAttribute('hidden');
      else expect(panel(key)).toHaveAttribute('hidden');
      expect(panel(key)).toHaveAttribute('aria-labelledby', `profile-tab-${key}`);
    }
    expect(screen.getAllByRole('tabpanel')).toHaveLength(1);
    expect(screen.getByRole('tabpanel', { name: 'User Profile' })).toContainElement(screen.getByTestId('profile-info'));
    expect(headerChip()).toHaveAttribute('href', `${ISSUE}261`);
    expect(screen.getByRole('button', { name: 'Save profile' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'New token' })).toBeNull();
  });

  it('shows only the chosen panel and points the header chip at that tab', async () => {
    fakeApi();
    render(ProfilePage);
    await screen.findByTestId('profile-name');

    await fireEvent.click(tabButton('appearance'));
    expect(screen.getAllByRole('tabpanel')).toHaveLength(1);
    expect(screen.getByRole('tabpanel', { name: 'Appearance' })).toContainElement(screen.getByTestId('appearance-section'));
    expect(tabButton('appearance')).toHaveAttribute('aria-selected', 'true');
    expect(tabButton('profile')).toHaveAttribute('aria-selected', 'false');
    expect(headerChip()).toHaveAttribute('href', `${ISSUE}421`);
    expect(screen.queryByRole('button', { name: 'Save profile' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'New token' })).toBeNull();

    await fireEvent.click(tabButton('mcp'));
    expect(screen.getAllByRole('tabpanel')).toHaveLength(1);
    const mcp = screen.getByRole('tabpanel', { name: 'MCP' });
    expect(mcp).toContainElement(screen.getByTestId('api-tokens-section'));
    expect(mcp).toContainElement(screen.getByTestId('lab-approvals'));
    expect(headerChip()).toHaveAttribute('href', `${ISSUE}438`);
    expect(screen.getByRole('button', { name: 'New token' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save profile' })).toBeNull();
    expect(screen.queryByTestId('appearance-theme-list')).not.toBeNull();

    await fireEvent.click(tabButton('profile'));
    expect(screen.getByRole('tabpanel', { name: 'User Profile' })).toContainElement(screen.getByTestId('profile-name'));
    expect(screen.getByRole('button', { name: 'Save profile' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'New token' })).toBeNull();
  });

  it('moves between tabs with the arrow, Home and End keys and takes focus along', async () => {
    fakeApi();
    render(ProfilePage);
    await screen.findByTestId('profile-name');

    tabButton('profile').focus();
    await fireEvent.keyDown(tabButton('profile'), { key: 'ArrowRight' });
    expect(tabButton('appearance')).toHaveFocus();
    expect(tabButton('appearance')).toHaveAttribute('aria-selected', 'true');
    expect(tabButton('appearance')).toHaveAttribute('tabindex', '0');
    expect(tabButton('profile')).toHaveAttribute('tabindex', '-1');
    expect(screen.getByRole('tabpanel', { name: 'Appearance' })).toBeInTheDocument();

    await fireEvent.keyDown(tabButton('appearance'), { key: 'End' });
    expect(tabButton('mcp')).toHaveFocus();
    expect(tabButton('mcp')).toHaveAttribute('aria-selected', 'true');

    // The ends wrap.
    await fireEvent.keyDown(tabButton('mcp'), { key: 'ArrowRight' });
    expect(tabButton('profile')).toHaveFocus();
    await fireEvent.keyDown(tabButton('profile'), { key: 'ArrowLeft' });
    expect(tabButton('mcp')).toHaveFocus();

    await fireEvent.keyDown(tabButton('mcp'), { key: 'Home' });
    expect(tabButton('profile')).toHaveFocus();
    expect(tabButton('profile')).toHaveAttribute('aria-selected', 'true');

    // Any other key is left to the tab button.
    await fireEvent.keyDown(tabButton('profile'), { key: 'a' });
    expect(tabButton('profile')).toHaveFocus();
    expect(tabButton('profile')).toHaveAttribute('aria-selected', 'true');
  });

  it('keeps what the other panels hold across a tab switch and does not reload them', async () => {
    fakeApi();
    render(ProfilePage);
    await screen.findByTestId('profile-name');
    await screen.findByTestId('api-token-row-tok-1');
    expect(tokenLoads()).toBe(1);

    // An unsaved edit in the profile form…
    await fireEvent.input(screen.getByTestId('profile-name'), { target: { value: 'Alice Example' } });
    await fireEvent.click(tabButton('mcp'));
    // …and a token form left open in the MCP panel.
    await fireEvent.click(screen.getByTestId('api-token-new'));
    await fireEvent.input(screen.getByTestId('api-token-name'), { target: { value: 'Laptop' } });

    await fireEvent.click(tabButton('profile'));
    expect(screen.getByTestId('profile-name')).toHaveValue('Alice Example');
    await fireEvent.click(tabButton('appearance'));
    await fireEvent.click(tabButton('mcp'));
    expect(screen.getByRole('textbox', { name: 'Name' })).toHaveValue('Laptop');

    expect(tokenLoads()).toBe(1);
    // The unsaved edit is still there to save.
    await fireEvent.click(tabButton('profile'));
    await fireEvent.click(screen.getByTestId('profile-save'));
    await waitFor(() =>
      expect(vi.mocked(apiRequest).mock.calls.some(([path, init]) => path === '/users/alice' && init?.method === 'PATCH')).toBe(true)
    );
    expect(vi.mocked(apiRequest).mock.calls.find(([path, init]) => path === '/users/alice' && init?.method === 'PATCH')?.[1]?.body).toMatchObject({
      email: 'alice@example.org',
      name: 'Alice Example',
      html5: true
    });
  });

  it('still saves the profile with the other panels mounted', async () => {
    fakeApi();
    render(ProfilePage);
    await screen.findByTestId('profile-name');
    await screen.findByTestId('api-token-row-tok-1');

    await fireEvent.input(screen.getByTestId('profile-name'), { target: { value: 'Alice Example' } });
    await fireEvent.click(screen.getByTestId('profile-save'));

    await waitFor(() =>
      expect(vi.mocked(apiRequest).mock.calls.some(([path, init]) => path === '/users/alice' && init?.method === 'PATCH')).toBe(true)
    );
    expect(vi.mocked(apiRequest).mock.calls.find(([path, init]) => path === '/users/alice' && init?.method === 'PATCH')?.[1]?.body).toMatchObject({
      email: 'alice@example.org',
      name: 'Alice Example',
      html5: true
    });
  });

  it('keeps the MCP tab useful when the token endpoint is missing or the profile fails to load', async () => {
    fakeApi({ tokens: false });
    const view = render(ProfilePage);
    expect(await screen.findByTestId('api-token-unsupported')).toBeInTheDocument();
    expect(screen.getByTestId('profile-name')).toHaveValue('Alice');
    await fireEvent.click(tabButton('mcp'));
    expect(screen.getByRole('button', { name: 'New token' })).toBeDisabled();
    expect(screen.getByRole('tabpanel', { name: 'MCP' })).toHaveTextContent('This backend does not offer personal access tokens yet.');
    view.unmount();
    cleanup();

    fakeApi({ tokens: false, userFailure: true });
    render(ProfilePage);
    await waitFor(() => expect(vi.mocked(apiRequest).mock.calls.some(([path]) => path === '/users/alice')).toBe(true));
    expect(screen.getByRole('tabpanel', { name: 'User Profile' })).toHaveTextContent('Loading profile…');
    expect(screen.getByTestId('appearance-section')).toBeInTheDocument();
    await fireEvent.click(tabButton('mcp'));
    expect(await screen.findByTestId('api-token-unsupported')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'New token' })).toBeDisabled();
  });
});
