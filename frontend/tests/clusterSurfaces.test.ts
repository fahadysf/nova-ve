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
import { infoPanels } from '$lib/stores/infoPanels';
import type { NetworkData, NetworkInfo, NodeData } from '$lib/types';

const PLACEMENT_HOSTS = {
  hosts: [
    { id: 'host-a', name: 'Host A', is_local: true, eligible: true },
    { id: 'host-b', name: 'Host B', eligible: true }
  ],
  cluster_enabled: true,
  limit: 3
};

/** Current network-info payload; tests override before rendering. */
let currentInfo: NetworkInfo = info();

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

function clusterInfo(): Partial<NetworkInfo> {
  return {
    cluster: {
      network_uid: 'a.json.3',
      vni: 4103,
      mtu: 1450,
      ready: false,
      participating_hosts: ['host-a', 'host-b'],
      service_host_id: 'host-a',
      overlay: { state: 'ready', issues: [] },
      peers: [
        { host_id: 'host-b', address: '10.0.0.2', state: 'ok' },
        { host_id: 'host-c', address: '10.0.0.3', state: 'mtu_failure' }
      ],
      service: { role: 'owner', state: 'degraded', issues: ['DHCP probe failed'] }
    }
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
  // Route the data probe: lab network info hits its endpoint; the host-name
  // prime hits the placement endpoint.
  apiGetData.mockImplementation(async (path: string) => {
    if (path === '/cluster/placement') return PLACEMENT_HOSTS;
    return currentInfo;
  });
});

afterEach(() => infoPanels.reset());

describe('Network Info cluster section (#436)', () => {
  it('summarizes link and service health, names the service host, and shows the effective MTU', async () => {
    currentInfo = info(clusterInfo());

    render(NetworkInfoContent, { labId: 'a.json', network: network() });

    const section = await screen.findByTestId('network-info-cluster');
    // The service-host label resolves once the name prime lands.
    await waitFor(() => expect(screen.getByTestId('network-info-cluster-summary')).toHaveTextContent('on Host A'));
    expect(screen.getByTestId('network-info-cluster-summary')).toHaveTextContent('Layer 2 connected');
    expect(screen.getByTestId('network-info-cluster-summary')).toHaveTextContent('service unavailable');
    expect(within(section).getByText('Host A')).toBeInTheDocument();
    expect(within(section).getByText('4103')).toBeInTheDocument();
    expect(within(section).getByText('1450')).toBeInTheDocument();
    expect(within(section).getByText('Host A, Host B')).toBeInTheDocument();
    // The effective MTU is below 1500: guests must be configured with it.
    expect(within(section).getByText(/Statically addressed guests/i)).toBeInTheDocument();
  });

  it('announces service and peer problems while noting L2 keeps forwarding', async () => {
    currentInfo = info(clusterInfo());

    render(NetworkInfoContent, { labId: 'a.json', network: network() });

    const issues = await screen.findByTestId('network-info-cluster-issues');
    expect(issues).toHaveAttribute('role', 'alert');
    expect(issues).toHaveTextContent('DHCP probe failed');
    expect(issues).toHaveTextContent('1 peer not reachable');
    expect(issues).toHaveTextContent('host-c: mtu_failure');
    expect(issues).toHaveTextContent(/L2 forwarding between surviving peers continues/i);
  });

  it('stays hidden for single-host networks without a cluster view', async () => {
    render(NetworkInfoContent, { labId: 'a.json', network: network() });
    await screen.findByTestId('network-info-content');

    expect(screen.queryByTestId('network-info-cluster')).toBeNull();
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
    expect(within(screen.getByTestId('status-cluster-host-host-b')).getByText('(stale)')).toBeInTheDocument();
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
