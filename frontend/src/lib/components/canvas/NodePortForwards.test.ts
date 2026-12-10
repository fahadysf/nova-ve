// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from '@testing-library/svelte';
import { describe, expect, it, vi } from 'vitest';
import NodePortForwards from './NodePortForwards.svelte';

type Props = {
  nodeType: string | undefined;
  ethernet: number;
  extras: Record<string, unknown>;
};

const web = {
  id: '',
  protocol: 'tcp',
  host_port: 0,
  target_port: 8080,
  interface_index: 0,
  target_ip: '',
  console_role: null,
} as const;

function renderForm(props: Partial<Props> = {}) {
  const change = vi.fn();
  render(NodePortForwards, {
    props: { nodeType: 'qemu', ethernet: 2, extras: {}, ...props },
    events: { change: (event: CustomEvent) => change(event.detail) },
  });
  return change;
}

describe('NodePortForwards', () => {
  it('offers to add the first forward of a node without rules', async () => {
    const change = renderForm();
    expect(screen.queryByTestId('pf-0-protocol')).toBeNull();
    await fireEvent.click(screen.getByTestId('pf-add'));
    expect(change).toHaveBeenLastCalledWith({
      port_forwards: [{ ...web, interface_index: null, target_port: 80 }],
    });
  });

  it('reports the whole list with the one field that changed', async () => {
    const change = renderForm({ extras: { port_forwards: [{ ...web, protocol: 'udp' }, { ...web, target_port: 22 }] } });

    await fireEvent.change(screen.getByTestId('pf-1-protocol'), { target: { value: 'udp' } });

    expect(change).toHaveBeenLastCalledWith({
      port_forwards: [{ ...web, protocol: 'udp' }, { ...web, target_port: 22, protocol: 'udp' }],
    });
  });

  it('reads a blank host port as an automatic one', async () => {
    const change = renderForm({ extras: { port_forwards: [{ ...web, host_port: 40001 }] } });

    await fireEvent.input(screen.getByTestId('pf-0-host-port'), { target: { value: '' } });

    expect(change).toHaveBeenLastCalledWith({ port_forwards: [{ ...web, host_port: 0 }] });
  });

  it('reads a cleared interface as the default one', async () => {
    const change = renderForm({ extras: { port_forwards: [web] } });

    await fireEvent.change(screen.getByTestId('pf-0-interface'), { target: { value: '' } });

    expect(change).toHaveBeenLastCalledWith({ port_forwards: [{ ...web, interface_index: null }] });
  });

  it('removes the forward whose button was pressed', async () => {
    const change = renderForm({ extras: { port_forwards: [{ ...web, target_port: 22 }, { ...web, target_port: 443 }] } });

    await fireEvent.click(screen.getByRole('button', { name: 'Remove forward 2' }));

    expect(change).toHaveBeenLastCalledWith({ port_forwards: [{ ...web, target_port: 22 }] });
  });

  it('names the default interface after the management NIC of a node that has one', () => {
    renderForm({ extras: { mgmt_access: true, port_forwards: [web] } });

    const select = screen.getByTestId('pf-0-interface') as HTMLSelectElement;
    expect([...select.options].map((option) => [option.value, option.textContent])).toEqual([
      ['', 'Management NIC'],
      ['0', 'Interface 0'],
      ['1', 'Interface 1'],
    ]);
  });

  it('asks for the interface of a VM only', () => {
    renderForm({ nodeType: 'docker', extras: { port_forwards: [web] } });

    expect(screen.queryByTestId('pf-0-interface')).toBeNull();
  });
});
