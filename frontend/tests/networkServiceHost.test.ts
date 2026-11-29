// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Managed-network service host choice (#436 F2). The server accepts any
 * enrolled, non-draining host that can carry cross-host networks (it
 * preflights a remote one), and refuses an overlay-incapable remote host
 * with a 409, so the form offers exactly those and defaults to the
 * controller's own host from the placement response.
 */

import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const { apiGetData, apiRequest } = vi.hoisted(() => ({ apiGetData: vi.fn(), apiRequest: vi.fn() }));
vi.mock('$lib/api', () => ({ apiGetData, apiRequest, ApiError: class extends Error {} }));

import NetworkConfigModal from '$lib/components/canvas/NetworkConfigModal.svelte';
import { resetHostNameCache } from '$lib/services/cluster';

const PLACEMENT = {
  cluster_enabled: true,
  service_host_id: 'host-a',
  hosts: [
    { id: 'host-a', name: 'Host A', is_local: true, eligible: true, capabilities: { overlay: true } },
    { id: 'host-b', name: 'Host B', eligible: true, capabilities: { overlay: true } },
    { id: 'host-c', name: 'Host C', eligible: true, capabilities: { overlay: false } },
    { id: 'host-d', name: 'Host D', eligible: false, capabilities: { overlay: true } }
  ]
};

beforeEach(() => {
  apiGetData.mockReset();
  apiRequest.mockReset();
  resetHostNameCache();
  apiGetData.mockResolvedValue(PLACEMENT);
  apiRequest.mockResolvedValue({ code: 200, status: 'success', message: 'ok', data: {} });
});

async function openForm() {
  const confirmed = vi.fn();
  render(NetworkConfigModal, {
    props: { open: true, labId: 'a.json', defaultName: 'net-1', defaultType: 'nat_cloud' },
    events: { confirm: (event: CustomEvent) => confirmed(event.detail) }
  } as never);
  const select = (await screen.findByTestId('nat-service-host')).querySelector('select') as HTMLSelectElement;
  return { select, confirmed };
}

describe('NetworkConfigModal service host (#436 F2)', () => {
  it('offers eligible, overlay-capable hosts and defaults to the controller host', async () => {
    const { select } = await openForm();

    const labels = Array.from(select.options).map((option) => option.textContent?.trim());
    expect(labels).toEqual(['Host A (local)', 'Host B']);
    expect(select.value).toBe('host-a');
  });

  it('submits a remote service host the server accepts', async () => {
    const { select, confirmed } = await openForm();

    await fireEvent.change(select, { target: { value: 'host-b' } });
    await fireEvent.click(screen.getByTestId('network-confirm-button'));

    await waitFor(() => expect(confirmed).toHaveBeenCalled());
    expect(confirmed.mock.calls[0][0].config).toMatchObject({ service_host_id: 'host-b' });
  });
});
