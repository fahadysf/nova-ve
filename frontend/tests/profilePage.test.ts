// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Profile page (#261) with the personal access tokens section (#438): the
 * account form still loads and saves, and the token section mounts
 * independently of that load — including while the backend predates the
 * token endpoint.
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));

// The account form goes through the shared client; the token section calls
// its routes directly (stubbed below through fetch).
vi.mock('$lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/api')>()),
  apiRequest: vi.fn()
}));

import ProfilePage from '../src/routes/(shell)/profile/+page.svelte';
import { ApiError, apiRequest } from '$lib/api';
import { authStore } from '$lib/stores/session';
import { READ_SCOPE } from '$lib/services/apiTokens';

const NOW = Date.parse('2026-11-29T17:05:00Z');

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

describe('Profile page with personal access tokens (#438)', () => {
  it('shows the token section with the endpoint state and tokens beside the account form', async () => {
    fakeApi();
    render(ProfilePage);

    expect(await screen.findByTestId('profile-name')).toHaveValue('Alice');
    expect(await screen.findByTestId('api-token-row-tok-1')).toHaveTextContent('Laptop client');
    expect(screen.getByTestId('mcp-endpoint')).toHaveAttribute('data-state', 'enabled');
    expect(screen.getByTestId('appearance-section')).toBeInTheDocument();
    // Tokens come after the account cards and before appearance.
    const info = screen.getByTestId('profile-info');
    const tokens = screen.getByTestId('api-tokens-section');
    const appearance = screen.getByTestId('appearance-section');
    expect(info.compareDocumentPosition(tokens) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(tokens.compareDocumentPosition(appearance) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('still saves the profile with the token section mounted', async () => {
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

  it('keeps the token section useful when the token endpoint is missing or the profile fails to load', async () => {
    fakeApi({ tokens: false });
    const view = render(ProfilePage);
    expect(await screen.findByTestId('api-token-unsupported')).toBeInTheDocument();
    expect(screen.getByTestId('api-tokens-section')).toBeInTheDocument();
    expect(screen.getByTestId('api-token-new')).toBeDisabled();
    expect(screen.getByTestId('profile-name')).toHaveValue('Alice');
    view.unmount();
    cleanup();

    fakeApi({ tokens: false, userFailure: true });
    render(ProfilePage);
    expect(await screen.findByTestId('api-token-unsupported')).toBeInTheDocument();
    expect(screen.getByText('Loading profile…')).toBeInTheDocument();
    expect(screen.getByTestId('appearance-section')).toBeInTheDocument();
  });
});
