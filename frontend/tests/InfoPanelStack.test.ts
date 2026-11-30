// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { cleanup, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, describe, expect, it } from 'vitest';

import InfoPanelStack from '$lib/components/canvas/InfoPanelStack.svelte';
import { infoPanels } from '$lib/stores/infoPanels';
import type { NodeData } from '$lib/types';

afterEach(() => {
  infoPanels.reset();
  cleanup();
});

describe('InfoPanelStack OOB management & port_forwards', () => {
  it('displays Second console, Management position/IP, and effective Port forwards', async () => {
    const node = {
      id: 4,
      name: 'win-box',
      type: 'qemu',
      template: 'win',
      image: 'win11',
      console: 'rdp',
      secondConsole: 'ssh',
      status: 2,
      delay: 0,
      cpu: 4,
      ram: 4096,
      ethernet: 1,
      left: 0,
      top: 0,
      icon: 'Server.png',
      interfaces: [{ index: 0, name: 'eth0', network_id: 0 }],
      extras: {
        mgmt_access: 'true',
        mgmt_nic_position: 'last',
        port_forwards: [
          {
            id: 'console-primary',
            protocol: 'tcp',
            host_port: 35001,
            target_port: 3389,
            target_ip: '172.16.10.5',
            console_role: 'primary',
          },
          {
            id: 'udp-500',
            protocol: 'udp',
            host_port: 40100,
            target_port: 500,
            target_ip: '172.16.10.5',
            console_role: null,
          },
        ],
      },
      runtime: {
        pid: 4242,
        mgmt: {
          iface: 'net1',
          ip: '172.16.10.5',
        },
        port_forwards: [
          {
            id: 'console-primary',
            protocol: 'tcp',
            host_port: 35001,
            target_port: 3389,
            target_ip: '172.16.10.5',
            console_role: 'primary',
          },
          {
            id: 'udp-500',
            protocol: 'udp',
            host_port: 40100,
            target_port: 500,
            target_ip: '172.16.10.5',
            console_role: null,
          },
        ],
      },
    } as unknown as NodeData;

    render(InfoPanelStack, {
      props: {
        labId: 'demo.json',
        nodesById: { '4': node },
        networksById: {},
      },
    });
    infoPanels.open('node', 4);
    await tick();

    expect(screen.getByText('Second console')).toBeInTheDocument();
    expect(screen.getByText('ssh')).toBeInTheDocument();
    expect(screen.getByText('Management')).toBeInTheDocument();
    expect(screen.getByText('last (172.16.10.5)')).toBeInTheDocument();
    expect(screen.getByText('Port forwards')).toBeInTheDocument();
    expect(screen.getByText(/tcp 35001 → 172\.16\.10\.5:3389/)).toBeInTheDocument();
    expect(screen.getByText(/udp 40100 → 172\.16\.10\.5:500/)).toBeInTheDocument();
  });

  it('treats truthy mgmt_access spellings like "yes" consistently', async () => {
    const node = {
      id: 5,
      name: 'yes-mgmt',
      type: 'docker',
      template: 'docker',
      image: 'alpine:latest',
      console: 'telnet',
      status: 0,
      delay: 0,
      cpu: 1,
      ram: 256,
      ethernet: 1,
      left: 0,
      top: 0,
      icon: 'Server.png',
      interfaces: [],
      extras: { mgmt_access: 'yes', mgmt_nic_position: 'first' },
    } as unknown as NodeData;

    render(InfoPanelStack, {
      props: { labId: 'demo.json', nodesById: { '5': node }, networksById: {} },
    });
    infoPanels.open('node', 5);
    await tick();
    expect(screen.getByText('Management')).toBeInTheDocument();
    expect(screen.getByText('first')).toBeInTheDocument();
  });

  it('displays static OOB mode when stopped and when running with host peer IP', async () => {
    const stoppedNode = {
      id: 6,
      name: 'fortiadc-stopped',
      type: 'qemu',
      template: 'fortiadc',
      image: 'fortiadc-7.4',
      console: 'https',
      status: 0,
      delay: 0,
      cpu: 2,
      ram: 4096,
      ethernet: 4,
      left: 0,
      top: 0,
      icon: 'Server.png',
      interfaces: [],
      extras: {
        mgmt_access: 'true',
        mgmt_nic_position: 'first',
        mgmt_mode: 'static',
        mgmt_static_cidr: '192.168.1.99/24',
      },
    } as unknown as NodeData;

    const stoppedWithHostNode = {
      ...stoppedNode,
      id: 8,
      name: 'fortiadc-stopped-host',
      extras: {
        mgmt_access: 'true',
        mgmt_nic_position: 'last',
        mgmt_mode: 'static',
        mgmt_static_cidr: '192.168.1.99/24',
        mgmt_host_ip: '192.168.1.5',
      },
    } as unknown as NodeData;

    const runningNode = {
      ...stoppedNode,
      id: 7,
      name: 'fortiadc-running',
      status: 2,
      runtime: {
        pid: 5150,
        mgmt: {
          mode: 'static',
          ip: '192.168.1.99',
          host_cidr: '192.168.1.1/24',
        },
      },
    } as unknown as NodeData;

    render(InfoPanelStack, {
      props: {
        labId: 'demo.json',
        nodesById: { '6': stoppedNode, '7': runningNode, '8': stoppedWithHostNode },
        networksById: {},
      },
    });
    infoPanels.open('node', 6);
    infoPanels.open('node', 7);
    infoPanels.open('node', 8);
    await tick();

    expect(screen.getByText('first · static (192.168.1.99/24)')).toBeInTheDocument();
    expect(screen.getByText('first · static (192.168.1.99, host 192.168.1.1)')).toBeInTheDocument();
    expect(screen.getByText('last · static (192.168.1.99/24, host 192.168.1.5)')).toBeInTheDocument();
  });

  it('displays dhcp_server OOB lease states (discovering, bound, missing_target, expired)', async () => {
    const base = {
      type: 'qemu',
      template: 'vyos',
      image: 'vyos-1.4',
      console: 'ssh',
      status: 2,
      delay: 0,
      cpu: 1,
      ram: 1024,
      ethernet: 2,
      left: 0,
      top: 0,
      icon: 'Router.png',
      interfaces: [],
      extras: {
        mgmt_access: 'true',
        mgmt_nic_position: 'last',
        mgmt_mode: 'dhcp_server',
      },
    };
    const nodesById = {
      '10': { ...base, id: 10, name: 'gw-disc', runtime: { mgmt: { mode: 'dhcp_server', lease_status: 'discovering' } } },
      '11': { ...base, id: 11, name: 'gw-bound', runtime: { mgmt: { mode: 'dhcp_server', lease_status: 'bound', ip: '192.168.10.1', host_ip: '192.168.10.100' } } },
      '12': { ...base, id: 12, name: 'gw-miss', runtime: { mgmt: { mode: 'dhcp_server', lease_status: 'missing_target', host_ip: '192.168.10.100' } } },
      '13': { ...base, id: 13, name: 'gw-exp', runtime: { mgmt: { mode: 'dhcp_server', lease_status: 'expired', lease_error: 'timeout' } } },
    } as unknown as Record<string, NodeData>;

    render(InfoPanelStack, {
      props: { labId: 'demo.json', nodesById, networksById: {} },
    });
    infoPanels.open('node', 10);
    infoPanels.open('node', 11);
    infoPanels.open('node', 12);
    infoPanels.open('node', 13);
    await tick();

    expect(screen.getByText('last · dhcp_server (discovering lease…)')).toBeInTheDocument();
    expect(screen.getByText('last · dhcp_server (192.168.10.1, host 192.168.10.100)')).toBeInTheDocument();
    expect(screen.getByText('last · dhcp_server (missing target, host 192.168.10.100)')).toBeInTheDocument();
    expect(screen.getByText('last · dhcp_server (lease expired: timeout)')).toBeInTheDocument();
  });

  it('displays stopped dhcp_server target override and ignores default gateway string', async () => {
    const stoppedExplicit = {
      id: 14,
      name: 'gw-stopped-explicit',
      type: 'qemu',
      template: 'vyos',
      image: 'vyos-1.4',
      console: 'ssh',
      status: 0,
      delay: 0,
      cpu: 1,
      ram: 1024,
      ethernet: 2,
      left: 0,
      top: 0,
      icon: 'Router.png',
      interfaces: [],
      extras: {
        mgmt_access: 'true',
        mgmt_nic_position: 'last',
        mgmt_mode: 'dhcp_server',
        mgmt_dhcp_target: '10.10.10.2',
      },
    } as unknown as NodeData;

    const stoppedGateway = {
      ...stoppedExplicit,
      id: 15,
      name: 'gw-stopped-default',
      extras: {
        mgmt_access: 'true',
        mgmt_nic_position: 'first',
        mgmt_mode: 'dhcp_server',
        mgmt_dhcp_target: 'gateway',
      },
    } as unknown as NodeData;

    render(InfoPanelStack, {
      props: {
        labId: 'demo.json',
        nodesById: { '14': stoppedExplicit, '15': stoppedGateway },
        networksById: {},
      },
    });
    infoPanels.open('node', 14);
    infoPanels.open('node', 15);
    await tick();

    expect(screen.getByText('last · dhcp_server (10.10.10.2)')).toBeInTheDocument();
    expect(screen.getByText('first · dhcp_server')).toBeInTheDocument();
  });
});
