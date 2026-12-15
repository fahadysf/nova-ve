// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from '@testing-library/svelte';
import { describe, expect, it, vi } from 'vitest';
import NodeMgmtNic from './NodeMgmtNic.svelte';

type Props = {
  nodeType: string | undefined;
  ethernet: number;
  extras: Record<string, unknown>;
};

function renderForm(props: Partial<Props> = {}) {
  const change = vi.fn();
  render(NodeMgmtNic, {
    props: { nodeType: 'qemu', ethernet: 2, extras: {}, ...props },
    events: { change: (event: CustomEvent) => change(event.detail) },
  });
  return change;
}

describe('NodeMgmtNic', () => {
  it('only asks whether to attach a management NIC while it is off', async () => {
    const change = renderForm();

    expect(screen.queryByTestId('mgmt-nic-position')).toBeNull();
    await fireEvent.click(screen.getByTestId('mgmt-access'));
    expect(change).toHaveBeenLastCalledWith({ mgmt_access: true });
  });

  it('offers a QEMU node the three wirings and reports the chosen one', async () => {
    const change = renderForm({ extras: { mgmt_access: true } });

    const mode = screen.getByTestId('mgmt-mode') as HTMLSelectElement;
    expect(mode.value).toBe('dhcp_client');
    expect([...mode.options].map((option) => option.value)).toEqual(['dhcp_client', 'static', 'dhcp_server']);
    await fireEvent.change(mode, { target: { value: 'dhcp_server' } });
    expect(change).toHaveBeenLastCalledWith({ mgmt_mode: 'dhcp_server' });
  });

  it('asks for the addresses of a static management NIC', async () => {
    const change = renderForm({ extras: { mgmt_access: true, mgmt_mode: 'static' } });

    await fireEvent.input(screen.getByTestId('mgmt-static-cidr'), { target: { value: '10.0.0.2/24' } });
    await fireEvent.input(screen.getByTestId('mgmt-host-ip'), { target: { value: '10.0.0.1' } });

    expect(change).toHaveBeenNthCalledWith(1, { mgmt_static_cidr: '10.0.0.2/24' });
    expect(change).toHaveBeenNthCalledWith(2, { mgmt_host_ip: '10.0.0.1' });
    expect(screen.queryByTestId('mgmt-dhcp-target')).toBeNull();
  });

  it('asks for the management target of a node that serves DHCP', async () => {
    const change = renderForm({ extras: { mgmt_access: true, mgmt_mode: 'dhcp_server' } });

    await fireEvent.input(screen.getByTestId('mgmt-dhcp-target'), { target: { value: '10.9.8.7' } });

    expect(change).toHaveBeenLastCalledWith({ mgmt_dhcp_target: '10.9.8.7' });
    expect(screen.queryByTestId('mgmt-static-cidr')).toBeNull();
  });

  it('asks for the interface index only for a chosen position', async () => {
    const change = renderForm({ extras: { mgmt_access: true, mgmt_nic_position: 'manual' } });

    const index = screen.getByTestId('mgmt-nic-index') as HTMLInputElement;
    expect(index.max).toBe('2');
    await fireEvent.input(index, { target: { value: '1' } });
    expect(change).toHaveBeenLastCalledWith({ mgmt_nic_index: '1' });

    await fireEvent.change(screen.getByTestId('mgmt-nic-position'), { target: { value: 'first' } });
    expect(change).toHaveBeenLastCalledWith({ mgmt_nic_position: 'first' });
  });

  it('leaves a Docker node with the single choice of its lab management bridge', () => {
    renderForm({ nodeType: 'docker', extras: { mgmt_access: true } });

    expect(screen.queryByTestId('mgmt-nic-position')).toBeNull();
    expect(screen.queryByTestId('mgmt-mode')).toBeNull();
  });
});
