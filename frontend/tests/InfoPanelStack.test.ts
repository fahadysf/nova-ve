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
});
