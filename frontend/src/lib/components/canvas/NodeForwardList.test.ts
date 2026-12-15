// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { cleanup, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { NodeData } from '$lib/types';
import NodeForwardList from './NodeForwardList.svelte';

const apiGetData = vi.hoisted(() => vi.fn());
vi.mock('$lib/api', () => ({ apiGetData, ApiError: class ApiError extends Error {} }));
const node = { id: 7, name: 'edge', type: 'qemu', status: 2 } as unknown as NodeData;

function valueOf(label: string): string {
  const term = screen.getByText(label);
  return term.nextElementSibling?.textContent ?? '';
}

describe('NodeForwardList', () => {
  beforeEach(() => {
    apiGetData.mockReset();
  });
  afterEach(cleanup);

  it('lists the running forwards of a local node on this server', async () => {
    apiGetData.mockResolvedValue({
      host: '127.0.0.1',
      port_forwards: [
        { id: 'web', protocol: 'tcp', host_port: 40001, target_port: 8080, target_ip: '10.0.0.9', console_role: null },
        { id: 'console-primary', protocol: 'tcp', host_port: 20001, target_port: 22, target_ip: '', console_role: 'primary' },
        { id: 'site', protocol: 'tcp', host_port: 40002, target_port: 80, target_ip: '127.0.0.1', console_role: null },
      ],
    });
    render(NodeForwardList, { props: { labId: 'lab/edge', node } });

    expect(await screen.findByText('TCP 40001')).toBeTruthy();
    expect(valueOf('Forward host')).toBe(window.location.hostname);
    expect(valueOf('TCP 40001')).toBe('10.0.0.9:8080');
    expect(valueOf('TCP 20001')).toBe('port 22, primary console');
    expect(valueOf('TCP 40002')).toBe('port 80');
    expect(apiGetData).toHaveBeenCalledWith('/labs/lab/edge/nodes/7/console', { suppressToast: true, retry: 0 });
  });

  it('names the controller for relayed forwards and the node host for the others', async () => {
    apiGetData.mockResolvedValue({
      host: '127.0.0.1',
      port_forwards: [
        { id: 'web', protocol: 'tcp', host_port: 40001, target_port: 8080, target_ip: '', port: 31001, host: '127.0.0.1' },
        { id: 'dns', protocol: 'udp', host_port: 40002, target_port: 53, target_ip: '' },
      ],
    });
    render(NodeForwardList, { props: { labId: 'lab/edge', node: { ...node, assigned_host_name: 'agent-2' } } });

    expect(await screen.findByText('TCP 40001')).toBeTruthy();
    expect(valueOf('Forward host')).toBe('127.0.0.1');
    expect(valueOf('TCP 40001')).toBe('port 8080');
    expect(valueOf('UDP 40002')).toBe('port 53 on agent-2');
  });

  it('says the forwards are unavailable when they cannot be read', async () => {
    apiGetData.mockRejectedValue(new Error('node is not running'));
    render(NodeForwardList, { props: { labId: 'lab/edge', node } });

    expect(await screen.findByText('unavailable')).toBeTruthy();
  });
});
