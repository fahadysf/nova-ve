// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Cluster surfaces beyond the admin page (#436):
 *
 * 1. Network Info — service host, overlay/link health, effective MTU, and
 *    the "Layer 2 connected · service unavailable on Host A" style summary;
 * 2. Node Info — assigned host, requested placement, runtime state;
 * 3. Manage → Nodes — Host column with a client-side filter;
 * 4. System → Status — cluster summary section for multi-host deployments.
 */

import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';

const apiGetData = vi.fn();
const apiRequest = vi.fn();
const loadClusterSummary = vi.fn();

vi.mock('$lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/api')>();
  return { ...actual, apiGetData: (...args: unknown[]) => apiGetData(...args), apiRequest: (...args: unknown[]) => apiRequest(...args) };
});

vi.mock('$lib/services/cluster', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/cluster')>();
  // primeHostNames / hostNameFor stay real: they read the placement probe,
  // which is driven by the $lib/api mock below (integration-honest).
  return {
    ...actual,
    loadClusterSummary: (...args: unknown[]) => loadClusterSummary(...args),
  };
});

import NetworkInfoContent from '$lib/components/canvas/NetworkInfoContent.svelte';
import InfoPanelStack from '$lib/components/canvas/InfoPanelStack.svelte';
import ManageNodesPage from '../src/routes/(shell)/manage/nodes/+page.svelte';
import StatusPage from '../src/routes/(shell)/system/status/+page.svelte';
import { resetNetworkRuntimeCache } from '$lib/services/networkRuntime';
import { applyNetworkRuntimeEvent, resetNetworkRuntimeStore } from '$lib/stores/labWs';
import { resetHostNameCache } from '$lib/services/cluster';
import { infoPanels } from '$lib/stores/infoPanels';
import type { NetworkData, NetworkInfo, NodeData } from '$lib/types';

const PLACEMENT_HOSTS = {
  hosts: [
    { id: 'host-a', name: 'Host A', is_local: true, eligible: true },
    { id: 'host-b', name: 'Host B', eligible: true }
  ],
  cluster_enabled: true,
  limit: 3,
  service_host_id: 'host-a'
};

/** Current network-info payload; tests override before rendering. */
let currentInfo: NetworkInfo = info();

/**
 * F3 — the real cross-host contract is GET /labs/{lab}/network-runtime:
 * `{networks: [{network_id, vni, mtu, service_host_id, participants,
 * deleting, hosts: {id: {name, health, observation}}}]}`. The info
 * endpoint never carries a `cluster` payload.
 */
let currentRuntime: { networks: unknown[] } = { networks: [] };

function network(overrides: Partial<NetworkData> = {}): NetworkData {
  return {
    id: 3, name: 'internet', type: 'nat_cloud', left: 0, top: 0, icon: '', visibility: true, count: 2,
    config: {}, ...overrides
  };
}

function info(overrides: Partial<NetworkInfo> = {}): NetworkInfo {
  return {
    id: 3, name: 'internet', type: 'nat_cloud', type_label: 'NAT-Cloud', visible: true,
    created_at: null,
    bridge: {
      name: 'noveabcdn3', driver: 'nat_cloud', exists: true, admin_up: true,
      oper_state: 'up', mac: '02:00:00:00:00:01', mtu: 1500, ports: 2
    },
    host_bridge: null,
    ip: null,
    endpoints: [],
    mac_conflicts: [],
    sharing: { role: 'none', shareable: true, reason: null, owner_lab: null, owner_missing: false, labs: [] },
    ...overrides
  };
}

function clusterRuntime(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    network_id: 3,
    network_uid: 'a.json.3',
    scope: 'cross_host',
    vni: 4103,
    mtu: 1450,
    service_host_id: 'host-a',
    participants: ['host-a', 'host-b'],
    deleting: false,
    hosts: {
      'host-a': {
        name: 'Host A',
        health: 'ready',
        observation: {
          overlay: { state: 'ready', issues: [] },
          service: { role: 'owner', state: 'healthy', issues: [] }
        }
      },
      'host-b': {
        name: 'Host B',
        health: 'degraded',
        observation: {
          overlay: { state: 'degraded', issues: ['vxlan not proven'] },
          service: { role: 'remote', state: 'remote' }
        }
      }
    },
    ...overrides
  };
}

function node(overrides: Partial<NodeData> = {}): NodeData {
  return {
    id: 1, name: 'edge-1', type: 'qemu', template: 'vyos', image: 'vyos-1.4',
    console: 'telnet', status: 2, delay: 0, cpu: 1, ram: 1024, ethernet: 2,
    left: 0, top: 0, icon: 'Router.png', interfaces: [],
    ...overrides
  };
}

beforeEach(() => {
  apiGetData.mockReset();
  apiRequest.mockReset();
  loadClusterSummary.mockReset();
  currentInfo = info();
  currentRuntime = { networks: [] };
  resetNetworkRuntimeCache();
  resetHostNameCache();
  // Route the data probe: lab network info hits its endpoint, the cluster
  // view hits /network-runtime, and the host-name prime hits placement.
  apiGetData.mockImplementation(async (path: string) => {
    if (path === '/cluster/placement') return PLACEMENT_HOSTS;
    if (path === '/labs/a.json/network-runtime') return currentRuntime;
    return currentInfo;
  });
});

afterEach(() => {
  infoPanels.reset();
  resetNetworkRuntimeStore();
});

describe('Network Info cluster section (#436 F3)', () => {
  it('renders the real /network-runtime contract: VNI, MTU, service host, hosts, health', async () => {
    currentRuntime = { networks: [clusterRuntime()] };

    render(NetworkInfoContent, { labId: 'a.json', network: network() });

    const section = await screen.findByTestId('network-info-cluster');
    expect(apiGetData).toHaveBeenCalledWith('/labs/a.json/network-runtime', expect.anything());
    const summary = await screen.findByTestId('network-info-cluster-summary');
    // Host B is degraded → overall degraded, and the service host is named
    // from the payload's own hosts map.
    expect(summary).toHaveTextContent('Degraded');
    expect(summary).toHaveTextContent('services on Host A');
    expect(within(section).getByText('4103')).toBeInTheDocument();
    expect(within(section).getByText('1450')).toBeInTheDocument();
    expect(within(section).getByText('Host A, Host B')).toBeInTheDocument();
    // Per-host rows map health explicitly.
    expect(within(section).getAllByText('Host B').length).toBeGreaterThan(0);
    expect(within(section).getByText('degraded')).toBeInTheDocument();
    expect(within(section).getByText(/overlay degraded/)).toBeInTheDocument();
    // The effective MTU is below 1500: guests must be configured with it.
    expect(within(section).getByText(/Statically addressed guests/i)).toBeInTheDocument();
    // No unconditional forwarding claim without evidence (F3).
    expect(within(section).queryByText(/L2 forwarding between surviving peers/i)).toBeNull();
  });

  it('renders unknown host health and a deleting network explicitly (F3)', async () => {
    currentRuntime = {
      networks: [
        clusterRuntime({
          deleting: true,
          hosts: {
            'host-a': { name: 'Host A', health: 'unknown', observation: null }
          }
        })
      ]
    };

    render(NetworkInfoContent, { labId: 'a.json', network: network() });

    expect(await screen.findByTestId('network-info-cluster-deleting')).toHaveTextContent(/being removed/i);
    const rows = screen.getByTestId('network-info-cluster-hosts');
    expect(within(rows).getByText('unknown')).toBeInTheDocument();
    const summary = screen.getByTestId('network-info-cluster-summary');
    expect(summary).toHaveTextContent('Partially unknown');
  });

  it('stays hidden for single-host networks without a runtime record (F3)', async () => {
    render(NetworkInfoContent, { labId: 'a.json', network: network() });
    await screen.findByTestId('network-info-content');

    expect(screen.queryByTestId('network-info-cluster')).toBeNull();
  });

  it('keeps the last runtime while a refresh fails, without toasting (F3)', async () => {
    currentRuntime = { networks: [clusterRuntime()] };
    render(NetworkInfoContent, { labId: 'a.json', network: network() });
    await screen.findByTestId('network-info-cluster');

    apiGetData.mockImplementation(async (path: string) => {
      if (path === '/labs/a.json/network-runtime') throw new Error('offline');
      if (path === '/cluster/placement') return PLACEMENT_HOSTS;
      return currentInfo;
    });
    // A convergence observation for this network re-reads the runtime.
    applyNetworkRuntimeEvent({
      network_id: 3, network_uid: 'a.json.3', host_id: 'host-b', observation: {}
    });
    await screen.findByTestId('network-info-cluster-stale');
    // The section stays with its data.
    expect(screen.getByTestId('network-info-cluster-summary')).toHaveTextContent('Degraded');
  });
});

describe('Node Info cluster fields (#436)', () => {
  it('shows placement, assigned host, and the controller runtime state', async () => {
    infoPanels.open('node', 1);

    render(InfoPanelStack, {
      props: {
        nodesById: {
          '1': node({
            placement_host_id: null,
            assigned_host_id: 'host-b',
            data_host_id: 'host-b',
            runtime_state: 'unknown'
          })
        },
        networksById: {},
        labId: 'a.json'
      }
    });
    await tick();
    await screen.findByText('edge-1');
    // Names resolve after the session-wide prime lands.
    await waitFor(() => expect(screen.getByText('Host B')).toBeInTheDocument());

    expect(screen.getByText('Placement')).toBeInTheDocument();
    expect(screen.getByText('Automatic')).toBeInTheDocument();
    expect(screen.getByText('Host')).toBeInTheDocument();
    expect(screen.getByText('Runtime')).toBeInTheDocument();
    expect(screen.getByText('unknown')).toBeInTheDocument();
    // F12 — unknown runtime state must not read as a plain green running.
    expect(screen.getByText('Status')).toBeInTheDocument();
    expect(screen.getByText(/unknown \(last known: running\)/)).toBeInTheDocument();
    // Data host equals the assigned host — not duplicated as its own row.
    expect(screen.queryByText('Data host')).toBeNull();
  });

  it('reads a legacy node as local (no placement rows) and shows a distinct data host', async () => {
    infoPanels.open('node', 1);

    render(InfoPanelStack, {
      props: {
        nodesById: {
          '1': node({ assigned_host_id: 'host-b', data_host_id: 'host-a' })
        },
        networksById: {},
        labId: 'a.json'
      }
    });
    await tick();
    await screen.findByText('edge-1');
    await waitFor(() => expect(screen.getByText('Data host')).toBeInTheDocument());

    expect(screen.queryByText('Placement')).toBeNull();
    expect(screen.getByText('Host B')).toBeInTheDocument();
    expect(screen.getByText('Data host')).toBeInTheDocument();
    expect(screen.getByText('Host A')).toBeInTheDocument();
  });
});

describe('Manage → Nodes host column (#436)', () => {
  function nodesPayload() {
    return {
      code: 200, status: 'success', message: 'ok',
      data: {
        nodes: [
          {
            lab_path: '/a.json', lab_name: 'a', node_id: 1, name: 'edge-1', type: 'qemu',
            template: 'vyos', image: 'vyos-1.4', status: 2, state: 'running',
            assigned_host_id: 'host-b', console: 'telnet', url: null,
            cpu_allocated: 1, ram_allocated_mb: 1024, cpu_usage: 12, ram_usage: 30, disk_usage: 0
          },
          {
            lab_path: '/a.json', lab_name: 'a', node_id: 2, name: 'edge-2', type: 'qemu',
            template: 'vyos', image: 'vyos-1.4', status: 0, state: 'stopped',
            assigned_host_id: 'host-a', runtime_state: 'reserved', console: 'telnet', url: null,
            cpu_allocated: 1, ram_allocated_mb: 1024, cpu_usage: 0, ram_usage: 0, disk_usage: 0
          }
        ],
        totals: { nodes: 2, running: 1, cpu_allocated: 2, ram_allocated_mb: 2048 }
      }
    };
  }

  it('shows the assigned host per node and filters the column locally', async () => {
    apiRequest.mockResolvedValue(nodesPayload());

    render(ManageNodesPage);

    await waitFor(() => expect(screen.getByTestId('node-host-edge-1')).toHaveTextContent('Host B'));
    expect(screen.getByTestId('node-host-edge-2')).toHaveTextContent('Host A');
    // Controller-reported runtime state beyond 0|2 surfaces as a chip.
    expect(screen.getByTestId('node-runtime-state-edge-2')).toHaveTextContent('reserved');

    await fireEvent.input(screen.getByTestId('nodes-host-filter'), { target: { value: 'Host B' } });
    await tick();
    expect(screen.getByTestId('node-host-edge-1')).toBeInTheDocument();
    expect(screen.queryByTestId('node-host-edge-2')).toBeNull();
    expect(screen.getByTestId('nodes-host-filter-note')).toHaveTextContent('Showing 1 of 2 listed nodes');

    await fireEvent.input(screen.getByTestId('nodes-host-filter'), { target: { value: 'host-a' } });
    await tick();
    expect(screen.getByTestId('node-host-edge-2')).toBeInTheDocument();
    expect(screen.queryByTestId('node-host-edge-1')).toBeNull();
  });

  it('hides the Host column and filter on a single host (cluster not enabled)', async () => {
    apiGetData.mockImplementation(async (path: string) =>
      path === '/cluster/placement' ? { ...PLACEMENT_HOSTS, cluster_enabled: false } : currentInfo);
    apiRequest.mockResolvedValue(nodesPayload());

    render(ManageNodesPage);

    await screen.findByText('edge-1');
    await waitFor(() => expect(apiGetData).toHaveBeenCalledWith('/cluster/placement', expect.anything()));
    await tick();
    expect(screen.queryByTestId('nodes-host-filter')).toBeNull();
    expect(screen.queryByTestId('node-host-edge-1')).toBeNull();
    expect(screen.queryByRole('columnheader', { name: 'Host' })).toBeNull();
  });

  it('leaves the column blank for local nodes', async () => {
    const payload = nodesPayload();
    payload.data.nodes[0].assigned_host_id = null;
    payload.data.nodes[1].assigned_host_id = null;
    apiRequest.mockResolvedValue(payload);

    render(ManageNodesPage);

    expect(await screen.findByTestId('node-host-edge-1')).toHaveTextContent('—');
  });
});

describe('System → Status cluster section (#436)', () => {
  function statusPayload() {
    return {
      code: 200, status: 'success', message: 'ok',
      data: {
        cpu: '12%', vCPU: '8', cpu_percent: 12, mem: '40', swap: '0',
        mem_used_gb: 25, mem_total_gb: 64, disk_used_gb: 300, disk_total_gb: 900,
        kernel: 'Linux', hostname: 'a', uptime_seconds: 1000, version: '1.9.0',
        qemu: 2, docker: 1, iol: 0, dynamips: 0, vpcs: 0,
        labs_dir: '/labs', images_dir: '/images'
      }
    };
  }

  function labsPayload() {
    return {
      code: 200, status: 'success', message: 'ok',
      data: { totals: { running: 3, labs: 5, cpu_allocated: 6, ram_allocated_mb: 6144 } }
    };
  }

  function summaryPayload() {
    return {
      code: 200, status: 'success', message: 'ok',
      data: {
        hosts_total: 2,
        hosts_reporting: 2,
        totals: { running_nodes: 3, cpu_reserved: 6, ram_reserved_mb: 6144 },
        hosts: [
          { id: 'host-a', name: 'Host A', is_local: true, eligible: true, status: 'ready', resources: { running_nodes: 2, cpu_percent: 10, cpu_reserved: 4, ram_used_mb: 4096, ram_total_mb: 16384, ram_reserved_mb: 2048, disk_total_mb: 204800, disk_free_mb: 102400 } },
          { id: 'host-b', name: 'Host B', eligible: true, status: 'ready', stale: true, resources: { running_nodes: 1, cpu_percent: 5, cpu_reserved: 2, ram_used_mb: 2048, ram_total_mb: 16384, ram_reserved_mb: 4096, disk_total_mb: 204800, disk_free_mb: 153600 } }
        ]
      }
    };
  }

  it('adds the cluster view for multi-host deployments', async () => {
    apiRequest.mockImplementation(async (path: string) =>
      path === '/status' ? statusPayload() : labsPayload());
    loadClusterSummary.mockResolvedValue(summaryPayload().data);

    render(StatusPage);

    const section = await screen.findByTestId('status-cluster');
    expect(screen.getByTestId('status-cluster-samples')).toHaveTextContent('Samples from 2 of 2 hosts');
    expect(screen.getByTestId('status-cluster-totals')).toHaveTextContent('3 running devices');
    expect(screen.getByTestId('status-cluster-totals')).toHaveTextContent('6 vCPU reserved');
    expect(within(screen.getByTestId('status-cluster-host-host-a')).getByText('local')).toBeInTheDocument();
    expect(within(screen.getByTestId('status-cluster-host-host-b')).getByText('Host B')).toBeInTheDocument();
    // Stale sample on host-b is called out, not silently shown as data.
    expect(within(screen.getByTestId('status-cluster-host-host-b')).getByText('unknown (stale)')).toBeInTheDocument();
  });

  it('hides the section on single-host deployments and controller-less backends', async () => {
    apiRequest.mockImplementation(async (path: string) =>
      path === '/status' ? statusPayload() : labsPayload());
    const single = summaryPayload();
    single.data.hosts_total = 1;
    single.data.hosts = [single.data.hosts[0]];
    loadClusterSummary.mockResolvedValue(single.data);

    render(StatusPage);
    await waitFor(() => expect(screen.getByTestId('status-gauges')).toBeInTheDocument());
    expect(screen.queryByTestId('status-cluster')).toBeNull();

    const { ApiError } = await import('$lib/api');
    loadClusterSummary.mockRejectedValue(new ApiError('Not Found', { statusCode: 404 }));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByTestId('status-cluster')).toBeNull();
  });
});
