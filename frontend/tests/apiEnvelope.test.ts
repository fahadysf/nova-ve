// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * api request envelope parsing (#436 F7): `ClusterError.envelope()` puts
 * the machine `reason` at the TOP level of the failure body —
 * `{code, status: "fail", reason, message}` — while some routes nest it
 * under `data`. `apiRequest` must surface both, top level first, so
 * `host_limit`, `data_pinned` and friends reach callers.
 */

import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));

import { apiRequest, ApiError } from '$lib/api';
import { toastStore } from '$lib/stores/toasts';

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function envelope(body: Record<string, unknown>, status = 409): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' }
  });
}

describe('apiRequest refusal reasons (#436 F7)', () => {
  it('reads the top-level reason of a ClusterError envelope', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => envelope({
      code: 409, status: 'fail', reason: 'host_limit', message: 'The host limit is reached.'
    })));

    const error = await apiRequest('/cluster/enrollment', { method: 'POST', body: null })
      .catch((err: unknown) => err);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).reason).toBe('host_limit');
    expect((error as ApiError).message).toBe('The host limit is reached.');
  });

  it('still reads a reason nested under data (older routes)', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => envelope({
      code: 409, status: 'fail', message: 'Refused.',
      data: { reason: 'data_pinned', dependencies: { running_nodes: [] } }
    })));

    const error = await apiRequest('/cluster/hosts/x').catch((err: unknown) => err);
    expect((error as ApiError).reason).toBe('data_pinned');
    expect((error as ApiError).data).toMatchObject({ reason: 'data_pinned' });
  });

  it('prefers the top-level reason when both exist', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => envelope({
      code: 409, status: 'fail', reason: 'top_level', message: 'x', data: { reason: 'nested' }
    })));

    const error = await apiRequest('/cluster/hosts/x').catch((err: unknown) => err);
    expect((error as ApiError).reason).toBe('top_level');
  });

  it('keeps dependency data reachable for host refusals', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => envelope({
      code: 409, status: 'fail', reason: 'host_has_dependencies', message: 'Host still has dependencies.',
      data: { dependencies: { running_nodes: [{ lab_id: 'a.json', node_id: 3 }] } }
    })));

    const error = await apiRequest('/cluster/hosts/x', { method: 'DELETE' }).catch((err: unknown) => err);
    const data = (error as ApiError).data as { dependencies?: { running_nodes?: unknown[] } };
    expect(data.dependencies?.running_nodes).toHaveLength(1);
    // No toast for suppressed probes.
    const toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
    try {
      await apiRequest('/cluster/hosts/x', { suppressToast: true }).catch(() => undefined);
      expect(toast).not.toHaveBeenCalled();
    } finally {
      toast.mockRestore();
    }
  });
});
