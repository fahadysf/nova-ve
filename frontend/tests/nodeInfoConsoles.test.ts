// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Node Info console rows (#788): each configured console shows its type
 * with an icon and, while the node runs, the mapped external port — in
 * the same compact row. Ports are runtime state; types render stopped.
 */

import { render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiGetData = vi.fn();

vi.mock('$lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/api')>();
  return { ...actual, apiGetData: (...args: unknown[]) => apiGetData(...args) };
});

import InfoPanelStack from '$lib/components/canvas/InfoPanelStack.svelte';
import { infoPanels } from '$lib/stores/infoPanels';
import { resetHostNameCache } from '$lib/services/cluster';
import type { NodeData } from '$lib/types';

function node(overrides: Partial<NodeData> = {}): NodeData {
  return {
    id: 1, name: 'edge-1', type: 'qemu', template: 'vyos', image: 'vyos-1.4',
    console: 'telnet', status: 2, delay: 0, cpu: 1, ram: 1024, ethernet: 2,
    left: 0, top: 0, icon: 'Router.png', interfaces: [],
    ...overrides
  } as NodeData;
}

function renderPanel(overrides: Partial<NodeData> = {}) {
  const view = render(InfoPanelStack, {
    props: { nodesById: { '1': node(overrides) }, networksById: {}, labId: 'a.json' }
  });
  infoPanels.open('node', 1);
  return view;
}

beforeEach(() => {
  apiGetData.mockReset();
  resetHostNameCache();
  apiGetData.mockImplementation(async (path: string) => {
    if (path === '/cluster/placement') {
      return {
        hosts: [{ id: 'h1', name: 'Host 1', is_local: true, eligible: true }],
        cluster_enabled: true,
        limit: 3,
        service_host_id: 'h1'
      };
    }
    if (path === '/labs/a.json/nodes/1/console?mode=second') {
      return { console: 'https', port: 8443, port_forwards: [] };
    }
    if (path === '/labs/a.json/nodes/1/console') {
      return { console: 'telnet', port: 20001, port_forwards: [] };
    }
    return {};
  });
});

afterEach(() => {
  infoPanels.reset();
});

describe('Node Info console rows (#788)', () => {
  it('shows icon, type and mapped port for primary and secondary consoles', async () => {
    renderPanel({ secondConsole: 'https' });

    const primary = await screen.findByTestId('node-console-row-primary');
    expect(primary).toHaveTextContent('telnet');
    await waitFor(() => expect(primary).toHaveTextContent(':20001'));
    expect(primary.querySelector('svg')).not.toBeNull();

    const second = await screen.findByTestId('node-console-row-second');
    expect(second).toHaveTextContent('https');
    await waitFor(() => expect(second).toHaveTextContent(':8443'));
    expect(second.querySelector('svg')).not.toBeNull();

    expect(apiGetData).toHaveBeenCalledWith('/labs/a.json/nodes/1/console?mode=second', expect.anything());
  });

  it('shows only the primary row when no second console is configured', async () => {
    renderPanel();

    const primary = await screen.findByTestId('node-console-row-primary');
    await waitFor(() => expect(primary).toHaveTextContent(':20001'));
    expect(screen.queryByTestId('node-console-row-second')).toBeNull();
  });

  it('shows types without ports (and does not fetch) for a stopped node', async () => {
    renderPanel({ status: 0, secondConsole: 'vnc' });

    const primary = await screen.findByTestId('node-console-row-primary');
    expect(primary).toHaveTextContent('telnet');
    expect(primary).not.toHaveTextContent(':');
    const second = await screen.findByTestId('node-console-row-second');
    expect(second).toHaveTextContent('vnc');
    expect(second).not.toHaveTextContent(':');
    expect(apiGetData).not.toHaveBeenCalledWith(
      expect.stringContaining('/nodes/1/console'),
      expect.anything()
    );
  });

  it('keeps the type row when the port fetch fails', async () => {
    apiGetData.mockImplementation(async (path: string) => {
      if (path.includes('/nodes/1/console')) throw new Error('down');
      if (path === '/cluster/placement') return { hosts: [] };
      return {};
    });

    renderPanel();

    const primary = await screen.findByTestId('node-console-row-primary');
    expect(primary).toHaveTextContent('telnet');
    await waitFor(() => expect(apiGetData).toHaveBeenCalled());
    expect(primary).not.toHaveTextContent(':');
  });
});
