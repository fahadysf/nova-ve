// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Host placement controls in the node form (#436):
 *
 * 1. Automatic + named hosts with eligibility reasons from /cluster/placement;
 * 2. submit normalization — null = Automatic, id = pinned, omitted = legacy;
 * 3. edit mode keeps an existing pin and shows the assigned host;
 * 4. single-host / no-controller deployments keep the control hidden.
 */

import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const loadPlacementOptions = vi.fn();

vi.mock('$lib/services/cluster', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/cluster')>();
  return {
    ...actual,
    loadPlacementOptions: (...args: unknown[]) => loadPlacementOptions(...args),
    // Info panels resolve names through the cache; keep it inert here.
    primeHostNames: vi.fn().mockResolvedValue(undefined),
  };
});

vi.mock('$lib/api', () => ({
  apiGetData: vi.fn(),
  apiRequest: vi.fn(),
}));

import NodeConfigModalHarness from './NodeConfigModalHarness.svelte';
import type { NodeCatalog, NodeCatalogTemplate, NodeData, PlacementOptions } from '$lib/types';

function makeTemplate(): NodeCatalogTemplate {
  return {
    key: 'vyos',
    type: 'qemu',
    name: 'VyOS',
    description: 'VyOS router',
    defaults: {
      type: 'qemu',
      template: 'vyos',
      image: 'vyos-1.4',
      icon_type: 'router',
      icon: 'Router.png',
      cpu: 1,
      ram: 1024,
      ethernet: 4,
      console_type: 'telnet',
      delay: 0,
      cpulimit: 1,
    },
    images: [{ image: 'vyos-1.4' }],
    icon_options: ['Router.png'],
    extras_schema: [],
  };
}

function makeCatalog(...templates: NodeCatalogTemplate[]): NodeCatalog {
  return {
    templates,
    icon_options: ['Router.png'],
    create_fields: [],
    edit_fields: [],
    runtime_editability: { always: [], stopped_only: [], immutable: [] },
  };
}

function makeNode(overrides: Partial<NodeData> = {}): NodeData {
  return {
    id: 7,
    name: 'vyos-1',
    type: 'qemu',
    template: 'vyos',
    image: 'vyos-1.4',
    console: 'telnet',
    status: 0,
    delay: 0,
    cpu: 1,
    ram: 1024,
    ethernet: 4,
    left: 100,
    top: 120,
    icon: 'Router.png',
    interfaces: [],
    ...overrides,
  };
}

function options(overrides: Partial<PlacementOptions> = {}): PlacementOptions {
  return {
    hosts: [
      { id: 'host-a', name: 'Host A', is_local: true, eligible: true },
      {
        id: 'host-b',
        name: 'Host B',
        eligible: false,
        reasons: [{ reason: 'missing_image', message: 'Image not transferred yet' }],
      },
    ],
    cluster_enabled: true,
    limit: 3,
    ...overrides,
  };
}

async function submitCreate(): Promise<Record<string, unknown>> {
  await fireEvent.submit(screen.getByRole('dialog').querySelector('form')!);
  await waitFor(() => {
    const raw = screen.getByTestId('submit-payload').textContent;
    expect(raw).not.toBe('');
  });
  return JSON.parse(screen.getByTestId('submit-payload').textContent ?? '{}');
}

beforeEach(() => {
  loadPlacementOptions.mockReset();
});

describe('node form placement controls (#436)', () => {
  it('offers Automatic plus named hosts, disabling ineligible ones with reasons', async () => {
    loadPlacementOptions.mockResolvedValue(options());

    render(NodeConfigModalHarness, { props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) } });

    const select = await screen.findByTestId('node-config-host');
    expect(select).toBeInTheDocument();
    const automatic = select.querySelector('option[value=""]')!;
    expect(automatic).toHaveTextContent('Automatic');
    expect(select.querySelector('option[value="host-a"]')).toHaveTextContent('Host A (local)');
    const ineligible = select.querySelector('option[value="host-b"]')!;
    expect(ineligible).toBeDisabled();
    expect(ineligible).toHaveTextContent('Host B — unavailable');
    expect(screen.getByText(/Image not transferred yet/)).toBeInTheDocument();
    expect(loadPlacementOptions).toHaveBeenCalledWith(
      expect.objectContaining({ type: 'qemu', template: 'vyos' }),
      expect.objectContaining({ suppressToast: true })
    );
  });

  it('submits null for Automatic and the host id for a pin', async () => {
    loadPlacementOptions.mockResolvedValue(options());

    render(NodeConfigModalHarness, { props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) } });
    await screen.findByTestId('node-config-host');

    let payload = await submitCreate();
    expect(payload.payload).toMatchObject({ placement_host_id: null });

    await fireEvent.change(screen.getByTestId('node-config-host'), { target: { value: 'host-a' } });
    payload = await submitCreate();
    expect(payload.payload).toMatchObject({ placement_host_id: 'host-a' });
  });

  it('omits the placement field entirely without cluster options', async () => {
    loadPlacementOptions.mockRejectedValue(new Error('no controller'));

    render(NodeConfigModalHarness, { props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) } });

    // The debounced probe resolves to "hidden" without surfacing an error.
    await waitFor(() => expect(loadPlacementOptions).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByTestId('node-config-host')).toBeNull();

    const payload = await submitCreate();
    expect(payload.payload).not.toHaveProperty('placement_host_id');
  });

  it('hides the control on a single-host deployment (cluster disabled)', async () => {
    loadPlacementOptions.mockResolvedValue(options({ cluster_enabled: false }));

    render(NodeConfigModalHarness, { props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) } });

    await waitFor(() => expect(loadPlacementOptions).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByTestId('node-config-host')).toBeNull();
  });

  it('initializes from the node pin in edit mode and echoes it back when options are gone', async () => {
    loadPlacementOptions.mockResolvedValue(options());

    render(NodeConfigModalHarness, {
      props: {
        open: true,
        mode: 'edit',
        catalog: makeCatalog(makeTemplate()),
        node: makeNode({ placement_host_id: 'host-a', assigned_host_id: 'host-b' }),
      },
    });

    const select = await screen.findByTestId('node-config-host');
    expect((select as HTMLSelectElement).value).toBe('host-a');
    expect(screen.getByTestId('node-config-assigned-host')).toHaveTextContent('Currently running on Host B.');

    const payload = await submitCreate();
    expect(payload.payload).toMatchObject({ placement_host_id: 'host-a' });
  });

  it('echoes an existing pin back when placement options never load', async () => {
    loadPlacementOptions.mockRejectedValue(new Error('no controller'));

    render(NodeConfigModalHarness, {
      props: {
        open: true,
        mode: 'edit',
        catalog: makeCatalog(makeTemplate()),
        node: makeNode({ placement_host_id: 'host-a' }),
      },
    });

    await waitFor(() => expect(loadPlacementOptions).toHaveBeenCalled());
    const payload = await submitCreate();
    expect(payload.payload).toMatchObject({ placement_host_id: 'host-a' });
  });

  it('keeps a pinned host visible when it no longer appears in the choices', async () => {
    loadPlacementOptions.mockResolvedValue(options());

    render(NodeConfigModalHarness, {
      props: {
        open: true,
        mode: 'edit',
        catalog: makeCatalog(makeTemplate()),
        node: makeNode({ placement_host_id: 'host-zz' }),
      },
    });

    const select = await screen.findByTestId('node-config-host');
    const missing = select.querySelector('option[value="host-zz"]')!;
    expect(missing).toHaveTextContent('host-zz (no longer available)');
    expect((select as HTMLSelectElement).value).toBe('host-zz');
  });

  it('submits Automatic when a legacy node never had the field', async () => {
    loadPlacementOptions.mockResolvedValue(options());

    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'edit', catalog: makeCatalog(makeTemplate()), node: makeNode() },
    });

    await screen.findByTestId('node-config-host');
    const payload = await submitCreate();
    expect(payload.payload).toMatchObject({ placement_host_id: null });
  });
});
