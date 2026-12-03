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

import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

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

vi.mock('$lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/api')>();
  return {
    ...actual,
    apiGetData: vi.fn(),
    apiRequest: vi.fn(),
  };
});

import NodeConfigModalHarness from './NodeConfigModalHarness.svelte';
import { ApiError } from '$lib/api';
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

async function resolvePlacementProbe(): Promise<void> {
  // Flush the form update that schedules the placement debounce before advancing it.
  await tick();
  await vi.advanceTimersByTimeAsync(300);
  await tick();
}

async function submitCreate(): Promise<Record<string, unknown>> {
  await fireEvent.submit(screen.getByRole('dialog').querySelector('form')!);
  const raw = screen.getByTestId('submit-payload').textContent ?? '';
  expect(raw).not.toBe('');
  return JSON.parse(raw);
}

beforeEach(() => {
  loadPlacementOptions.mockReset();
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('node form placement controls (#436)', () => {
  it('offers Automatic plus named hosts, disabling ineligible ones with reasons', async () => {
    loadPlacementOptions.mockResolvedValue(options());

    render(NodeConfigModalHarness, { props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) } });

    await resolvePlacementProbe();
    const select = screen.getByTestId('node-config-host');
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
    await resolvePlacementProbe();
    expect(screen.getByTestId('node-config-host')).toBeInTheDocument();

    let payload = await submitCreate();
    expect(payload.payload).toMatchObject({ placement_host_id: null });

    await fireEvent.change(screen.getByTestId('node-config-host'), { target: { value: 'host-a' } });
    payload = await submitCreate();
    expect(payload.payload).toMatchObject({ placement_host_id: 'host-a' });
  });

  it('omits the placement field entirely without cluster options', async () => {
    // A backend without a cluster controller answers 404 (isClusterUnavailable).
    loadPlacementOptions.mockRejectedValue(new ApiError('no controller', { statusCode: 404 }));

    render(NodeConfigModalHarness, { props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) } });

    // The debounced probe resolves to "hidden" without surfacing an error.
    await resolvePlacementProbe();
    expect(loadPlacementOptions).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId('node-config-host')).toBeNull();

    const payload = await submitCreate();
    expect(payload.payload).not.toHaveProperty('placement_host_id');
  });

  it('hides the control on a single-host deployment (cluster disabled)', async () => {
    loadPlacementOptions.mockResolvedValue(options({ cluster_enabled: false }));

    render(NodeConfigModalHarness, { props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) } });

    await resolvePlacementProbe();
    expect(loadPlacementOptions).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId('node-config-host')).toBeNull();
  });

  it('initializes from the node pin and displays the assigned host in edit mode', async () => {
    loadPlacementOptions.mockResolvedValue(options());

    render(NodeConfigModalHarness, {
      props: {
        open: true,
        mode: 'edit',
        catalog: makeCatalog(makeTemplate()),
        node: makeNode({ status: 2, placement_host_id: 'host-a', assigned_host_id: 'host-b' }),
      },
    });

    await resolvePlacementProbe();
    const select = screen.getByTestId('node-config-host');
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

    await resolvePlacementProbe();
    expect(loadPlacementOptions).toHaveBeenCalledTimes(1);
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

    await resolvePlacementProbe();
    const select = screen.getByTestId('node-config-host');
    const missing = select.querySelector('option[value="host-zz"]')!;
    expect(missing).toHaveTextContent('host-zz (no longer available)');
    expect((select as HTMLSelectElement).value).toBe('host-zz');
  });

  it('submits the three placement states distinctly for a legacy node (F1)', async () => {
    loadPlacementOptions.mockResolvedValue(options());

    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'edit', catalog: makeCatalog(makeTemplate()), node: makeNode() },
    });

    await resolvePlacementProbe();
    const select = screen.getByTestId('node-config-host');
    // An absent field reads as the legacy local default, NOT Automatic.
    expect((select as HTMLSelectElement).value).toBe('__local_default__');
    expect(select.querySelector('option[value="__local_default__"]')).toHaveTextContent('Local (default)');

    // Unchanged (e.g. a rename): the field stays absent — a legacy local
    // node must not silently become Automatic placement.
    let payload = await submitCreate();
    expect(payload.payload).not.toHaveProperty('placement_host_id');

    // An explicit change to Automatic writes null.
    await fireEvent.change(select, { target: { value: '' } });
    payload = await submitCreate();
    expect(payload.payload).toMatchObject({ placement_host_id: null });

    // Changing back to Local (default) keeps the field absent.
    await fireEvent.change(select, { target: { value: '__local_default__' } });
    payload = await submitCreate();
    expect(payload.payload).not.toHaveProperty('placement_host_id');
  });

  it('preserves an explicit null (Automatic) on edit without a user change', async () => {
    loadPlacementOptions.mockResolvedValue(options());

    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'edit', catalog: makeCatalog(makeTemplate()), node: makeNode({ placement_host_id: null }) },
    });

    await resolvePlacementProbe();
    const select = screen.getByTestId('node-config-host');
    expect((select as HTMLSelectElement).value).toBe('');
    const payload = await submitCreate();
    expect(payload.payload).toMatchObject({ placement_host_id: null });
  });

  it('keeps the control, the chosen pin, and offers a retry on a transient probe failure (F11)', async () => {
    loadPlacementOptions.mockResolvedValueOnce(options());
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) }
    });

    await resolvePlacementProbe();
    const select = screen.getByTestId('node-config-host');
    await fireEvent.change(select, { target: { value: 'host-a' } });

    // cpu/ram edits re-run the debounced probe; this one fails transiently.
    loadPlacementOptions.mockRejectedValueOnce(new ApiError('backend down', { statusCode: 502 }));
    const cpuInput = screen.getByLabelText('CPU');
    await fireEvent.input(cpuInput, { target: { value: '2' } });
    expect(loadPlacementOptions).toHaveBeenCalledTimes(1);
    await resolvePlacementProbe();
    expect(loadPlacementOptions).toHaveBeenCalledTimes(2);

    // The control (and the pin) survive; the error shows a Retry.
    expect(screen.getByTestId('node-config-placement-error')).toHaveTextContent('backend down');
    expect(screen.getByTestId('node-config-host')).toBeInTheDocument();
    expect((screen.getByTestId('node-config-host') as HTMLSelectElement).value).toBe('host-a');

    const payload = await submitCreate();
    expect(payload.payload).toMatchObject({ placement_host_id: 'host-a' });

    // Retry recovers.
    loadPlacementOptions.mockResolvedValue(options());
    await fireEvent.click(screen.getByTestId('node-config-placement-retry'));
    await tick();
    expect(screen.queryByTestId('node-config-placement-error')).toBeNull();
  });

  it('blocks Create when the first placement probe fails, until it succeeds or the user continues locally', async () => {
    loadPlacementOptions.mockRejectedValue(new ApiError('backend down', { statusCode: 502 }));
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) }
    });

    await resolvePlacementProbe();
    expect(screen.getByTestId('node-config-placement-error')).toHaveTextContent('backend down');
    const create = screen.getByRole('button', { name: 'Add node' });
    expect(create).toBeDisabled();
    // A forced submit is refused too: nothing is created silently.
    await fireEvent.submit(screen.getByRole('dialog').querySelector('form')!);
    expect(screen.getByTestId('submit-payload').textContent).toBe('');

    // Explicit consent to the local default unblocks it, with the field omitted.
    await fireEvent.click(screen.getByTestId('node-config-placement-continue-local'));
    expect(create).toBeEnabled();
    const payload = await submitCreate();
    expect(payload.payload).not.toHaveProperty('placement_host_id');
  });

  it('unblocks Create when a retry of the placement probe succeeds', async () => {
    loadPlacementOptions.mockRejectedValueOnce(new ApiError('backend down', { statusCode: 502 }));
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) }
    });
    await resolvePlacementProbe();
    expect(screen.getByRole('button', { name: 'Add node' })).toBeDisabled();

    loadPlacementOptions.mockResolvedValue(options());
    await fireEvent.click(screen.getByTestId('node-config-placement-retry'));
    await tick();
    expect(screen.getByRole('button', { name: 'Add node' })).toBeEnabled();
    expect(screen.getByTestId('node-config-host')).toBeInTheDocument();
  });

  it('locks the select while the node data pins its host and drops the network-requirements claim (F11)', async () => {
    loadPlacementOptions.mockResolvedValue(options());

    render(NodeConfigModalHarness, {
      props: {
        open: true,
        mode: 'edit',
        catalog: makeCatalog(makeTemplate()),
        node: makeNode({ placement_host_id: 'host-a', assigned_host_id: 'host-b', data_host_id: 'host-b' }),
      },
    });

    await resolvePlacementProbe();
    const select = screen.getByTestId('node-config-host');
    expect(select).toBeDisabled();
    expect(screen.getByTestId('node-config-placement-locked')).toHaveTextContent(/Placement is fixed/i);
    // The placement query does not evaluate network requirements.
    expect(screen.queryByText(/network requirements/i)).toBeNull();
  });

  it('labels the assigned host by node status, not any assigned_host_id (F11)', async () => {
    loadPlacementOptions.mockResolvedValue(options());

    render(NodeConfigModalHarness, {
      props: {
        open: true,
        mode: 'edit',
        catalog: makeCatalog(makeTemplate()),
        node: makeNode({ status: 0, assigned_host_id: 'host-b' }),
      },
    });

    await resolvePlacementProbe();
    const note = screen.getByTestId('node-config-assigned-host');
    expect(note).toHaveTextContent('Last placed on Host B (stopped).');
    expect(note).not.toHaveTextContent('Currently running');
  });
});
