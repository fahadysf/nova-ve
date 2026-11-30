// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Running Nodes page (#263) usage columns with the #468 backend poller:
 * CPU renders the last-polled percentage and the RAM column shows the
 * measured RSS of the node process with the allocated figure as the
 * baseline; stopped nodes keep showing only the allocation.
 */
import { cleanup, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/api')>()),
  apiRequest: vi.fn()
}));

vi.mock('$lib/services/cluster', async () => {
  const { writable } = await import('svelte/store');
  return {
    clusterEnabledStore: writable(false),
    hostNamesStore: writable(new Map()),
    hostNameFor: vi.fn(() => undefined),
    primeHostNames: vi.fn(async () => {})
  };
});

import ManageNodesPage from '../src/routes/(shell)/manage/nodes/+page.svelte';
import { apiRequest } from '$lib/api';

function nodeRow(overrides: Record<string, unknown> = {}) {
  return {
    lab_path: '/alpha.json',
    lab_name: 'Alpha',
    node_id: 1,
    name: 'rtr-1',
    type: 'qemu',
    template: 'veos',
    image: 'veos-4.1.0',
    status: 2,
    state: 'running',
    console: 'telnet',
    url: null,
    cpu_allocated: 2,
    ram_allocated_mb: 2048,
    cpu_usage: 0,
    ram_usage: 0,
    disk_usage: 0,
    ...overrides
  };
}

function manageNodesEnvelope(nodes: Record<string, unknown>[]) {
  return {
    code: 200,
    status: 'success',
    message: 'ok',
    data: {
      nodes,
      totals: {
        nodes: nodes.length,
        running: nodes.filter((node) => node.state === 'running').length,
        cpu_allocated: 2,
        ram_allocated_mb: 2048
      }
    }
  };
}

beforeEach(() => {
  vi.mocked(apiRequest).mockReset();
});

afterEach(() => cleanup());

describe('manage nodes usage columns (#468)', () => {
  it('renders the last-polled CPU percentage and measured RSS with the allocation baseline', async () => {
    vi.mocked(apiRequest).mockImplementation(async () =>
      manageNodesEnvelope([
        nodeRow({ cpu_usage: 37, ram_usage: 734_003_200 }) // 700 MiB RSS
      ])
    );

    render(ManageNodesPage);

    const cpuCell = await screen.findByTitle('Last-polled CPU usage (sampled server-side every few seconds)');
    expect(cpuCell).toHaveTextContent('37%');

    const ramCell = await screen.findByTitle('Last-polled memory usage (RSS) of the node process');
    expect(ramCell).toHaveTextContent('0.7 GB');
    expect(screen.getByTestId('node-row-rtr-1')).toHaveTextContent('2.0 GB alloc.');
  });

  it('keeps the allocation-only cell for nodes without a usage sample', async () => {
    vi.mocked(apiRequest).mockImplementation(async () =>
      manageNodesEnvelope([nodeRow({ state: 'stopped', status: 0, cpu_usage: 0, ram_usage: 0 })])
    );

    render(ManageNodesPage);

    await screen.findByTestId('nodes-table');
    expect(screen.queryByTitle('Last-polled memory usage (RSS) of the node process')).toBeNull();
    const row = screen.getByTestId('node-row-rtr-1');
    expect(row).toHaveTextContent('2.0 GB');
    expect(row).not.toHaveTextContent('alloc.');
  });
});
