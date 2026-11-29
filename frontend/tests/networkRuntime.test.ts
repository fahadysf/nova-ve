// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/** Network runtime service (#436 F3): per-lab state, no stale or cross-lab data. */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';

const { apiGetData } = vi.hoisted(() => ({ apiGetData: vi.fn() }));
vi.mock('$lib/api', () => ({ apiGetData }));

import {
  loadNetworkRuntime,
  networkRuntimeStore,
  refreshNetworkRuntime,
  resetNetworkRuntimeCache
} from '$lib/services/networkRuntime';

const net = (id: number, vni: number) => ({ network_id: id, vni });

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

beforeEach(() => {
  apiGetData.mockReset();
  resetNetworkRuntimeCache();
});

describe('networkRuntime service', () => {
  it('does not show the previous lab runtime when the new lab read fails', async () => {
    apiGetData.mockResolvedValueOnce({ networks: [net(1, 4001)] });
    await loadNetworkRuntime('a.json');
    expect(get(networkRuntimeStore).networks).toHaveLength(1);

    apiGetData.mockRejectedValueOnce(new Error('offline'));
    await loadNetworkRuntime('b.json');

    expect(get(networkRuntimeStore)).toMatchObject({ labPath: 'b.json', networks: [], error: 'offline' });
  });

  it('keeps the last runtime of the same lab when a refresh fails', async () => {
    apiGetData.mockResolvedValueOnce({ networks: [net(1, 4001)] });
    await loadNetworkRuntime('a.json');
    refreshNetworkRuntime();
    apiGetData.mockRejectedValueOnce(new Error('offline'));
    await loadNetworkRuntime('a.json');

    expect(get(networkRuntimeStore)).toMatchObject({
      labPath: 'a.json', networks: [net(1, 4001)], error: 'offline'
    });
  });

  it('ignores a result that was in flight when a refresh dropped the cache', async () => {
    const stale = deferred<unknown>();
    apiGetData.mockReturnValueOnce(stale.promise);
    const first = loadNetworkRuntime('a.json');
    refreshNetworkRuntime();
    apiGetData.mockResolvedValueOnce({ networks: [net(1, 4002)] });
    await loadNetworkRuntime('a.json');
    stale.resolve({ networks: [net(1, 4001)] });
    await first;

    expect(get(networkRuntimeStore).networks).toEqual([net(1, 4002)]);
    // The fresh read is what is cached.
    await loadNetworkRuntime('a.json');
    expect(apiGetData).toHaveBeenCalledTimes(2);
  });

  it('lets only the newest lab win when loads for two labs overlap', async () => {
    const a = deferred<unknown>();
    const b = deferred<unknown>();
    apiGetData.mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise);
    const loadA = loadNetworkRuntime('a.json');
    const loadB = loadNetworkRuntime('b.json');
    b.resolve({ networks: [net(2, 5002)] });
    await loadB;
    a.resolve({ networks: [net(1, 4001)] });
    await loadA;

    expect(get(networkRuntimeStore)).toMatchObject({ labPath: 'b.json', networks: [net(2, 5002)] });
  });

  it('shares one request between concurrent loads of the same lab', async () => {
    apiGetData.mockResolvedValue({ networks: [net(1, 4001)] });
    await Promise.all([loadNetworkRuntime('a.json'), loadNetworkRuntime('a.json')]);
    expect(apiGetData).toHaveBeenCalledTimes(1);
  });
});
