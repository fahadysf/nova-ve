// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, within } from '@testing-library/svelte';
import { describe, expect, it, vi } from 'vitest';
import NodeConfigModal from './NodeConfigModal.svelte';
import type { NodeCatalog, NodeData } from '$lib/types';

vi.mock('$lib/api', () => ({
  apiRequest: vi.fn().mockResolvedValue({ code: 200, status: 'success', data: { hosts: [] } }),
}));

vi.mock('$lib/services/cluster', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/cluster')>();
  return {
    ...actual,
    fetchPlacementHosts: vi.fn().mockResolvedValue([]),
  };
});

const CATALOG: NodeCatalog = {
  templates: [
    {
      key: 'nxosv9k',
      name: 'Cisco NX-OSv 9000',
      description: 'Cisco NX-OSv 9000 switch',
      type: 'qemu',
      images: [{ image: 'nxosv9k-9300v-10.5.2.F' }],
      icon_options: ['Switch.png'],
      defaults: {
        type: 'qemu',
        template: 'nxosv9k',
        image: 'nxosv9k-9300v-10.5.2.F',
        icon_type: 'switch',
        icon: 'Switch.png',
        cpu: 2,
        ram: 8192,
        ethernet: 8,
        console_type: 'telnet',
        second_console: null,
        delay: 0,
        cpulimit: 1,
        extras: {
          architecture: 'x86_64',
          qemu_nic: 'e1000',
          disk_bus: 'auto',
        },
      },
      extras_schema: [
        {
          key: 'architecture',
          label: 'Architecture',
          type: 'select',
          options: [{ value: 'x86_64', label: 'x86_64' }],
          default: 'x86_64',
          stoppedOnly: true,
        },
        {
          key: 'qemu_nic',
          label: 'NIC model',
          type: 'select',
          options: [{ value: 'e1000', label: 'e1000' }],
          default: 'e1000',
          stoppedOnly: true,
        },
        {
          key: 'disk_bus',
          label: 'Disk bus',
          type: 'select',
          options: [
            { value: 'virtio', label: 'VirtIO (virtioa)' },
            { value: 'ide', label: 'IDE (hda)' },
            { value: 'auto', label: 'From image filenames' },
          ],
          default: 'virtio',
          stoppedOnly: true,
        },
      ],
    },
    {
      key: 'desktop',
      name: 'Desktop',
      description: 'Docker desktop',
      type: 'docker',
      images: [{ image: 'example/desktop:latest' }],
      icon_options: ['Server.png'],
      defaults: {
        type: 'docker',
        template: 'desktop',
        image: 'example/desktop:latest',
        icon_type: 'server',
        icon: 'Server.png',
        cpu: 1,
        ram: 512,
        ethernet: 1,
        console_type: 'rdp',
        second_console: null,
        delay: 0,
        cpulimit: 1,
        extras: {},
      },
      extras_schema: [],
    },
  ],
  icon_options: ['Switch.png', 'Server.png'],
  create_fields: [],
  edit_fields: [],
  runtime_editability: {
    always: ['icon', 'interface_naming_scheme', 'left', 'name', 'top'],
    stopped_only: [
      'console',
      'cpu',
      'delay',
      'ethernet',
      'extras',
      'image',
      'placement_host_id',
      'ram',
      'second_console',
    ],
    immutable: ['type', 'template', 'uuid'],
  },
};

function makeNode(overrides: Partial<NodeData> = {}): NodeData {
  return {
    id: 5,
    name: 'NX-1',
    type: 'qemu',
    template: 'nxosv9k',
    image: 'nxosv9k-9300v-10.5.2.F',
    console: 'telnet',
    status: 2,
    cpu: 2,
    ram: 8192,
    ethernet: 8,
    delay: 0,
    left: 100,
    top: 100,
    icon: 'Switch.png',
    interface_naming_scheme: null,
    // Deliberately omits newer template default `disk_bus`.
    extras: { architecture: 'x86_64', qemu_nic: 'e1000' },
    interfaces: [],
    ...overrides,
  } as NodeData;
}

describe('NodeConfigModal live interface naming (#639)', () => {
  it('omits stopped-only fields when saving interface naming on a running node', async () => {
    const onSubmit = vi.fn();
    render(NodeConfigModal, {
      props: {
        open: true,
        mode: 'edit',
        catalog: CATALOG,
        node: makeNode({ status: 2 }),
      },
      events: {
        submit: (event: CustomEvent) => onSubmit(event.detail),
      },
    });

    const namingInput = screen.getByPlaceholderText(/eth\{n\}/) as HTMLInputElement;
    expect(namingInput.disabled).toBe(false);
    await fireEvent.input(namingInput, { target: { value: 'Eth1/{port}' } });

    await fireEvent.click(screen.getByRole('button', { name: /save/i }));

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit).toHaveBeenCalledWith({
      mode: 'edit',
      nodeId: 5,
      payload: {
        name: 'NX-1',
        icon: 'Switch.png',
        interface_naming_scheme: 'Eth1/{port}',
      },
    });
  });

  it('sends null when clearing interface naming on a running node', async () => {
    const onSubmit = vi.fn();
    render(NodeConfigModal, {
      props: {
        open: true,
        mode: 'edit',
        catalog: CATALOG,
        node: makeNode({ status: 2, interface_naming_scheme: 'Eth1/{port}' }),
      },
      events: {
        submit: (event: CustomEvent) => onSubmit(event.detail),
      },
    });

    const namingInput = screen.getByPlaceholderText(/eth\{n\}/) as HTMLInputElement;
    expect(namingInput.value).toBe('Eth1/{port}');
    await fireEvent.input(namingInput, { target: { value: '' } });

    await fireEvent.click(screen.getByRole('button', { name: /save/i }));

    expect(onSubmit).toHaveBeenCalledWith({
      mode: 'edit',
      nodeId: 5,
      payload: {
        name: 'NX-1',
        icon: 'Switch.png',
        interface_naming_scheme: null,
      },
    });
  });

  it('keeps submitting stopped-only fields when editing a stopped node', async () => {
    const onSubmit = vi.fn();
    render(NodeConfigModal, {
      props: {
        open: true,
        mode: 'edit',
        catalog: CATALOG,
        node: makeNode({ status: 0 }),
      },
      events: {
        submit: (event: CustomEvent) => onSubmit(event.detail),
      },
    });

    const namingInput = screen.getByPlaceholderText(/eth\{n\}/) as HTMLInputElement;
    await fireEvent.input(namingInput, { target: { value: 'Eth1/{port}' } });

    await fireEvent.click(screen.getByRole('button', { name: /save/i }));

    expect(onSubmit).toHaveBeenCalledTimes(1);
    const submitted = onSubmit.mock.calls[0][0];
    expect(submitted.mode).toBe('edit');
    expect(submitted.payload.interface_naming_scheme).toBe('Eth1/{port}');
    expect(submitted.payload.cpu).toBe(2);
    expect(submitted.payload.ram).toBe(8192);
    expect(submitted.payload.extras).toEqual({
      architecture: 'x86_64',
      qemu_nic: 'e1000',
      disk_bus: 'virtio',
    });
  });

  it('keeps the stored disk layout out of the edit payload (#701 — the disks API owns it)', async () => {
    const onSubmit = vi.fn();
    render(NodeConfigModal, {
      props: {
        open: true,
        mode: 'edit',
        catalog: CATALOG,
        node: makeNode({
          status: 0,
          extras: {
            architecture: 'x86_64',
            qemu_nic: 'e1000',
            disks: {
              attached: [{ id: 'a'.repeat(32), bus: 'virtio', slot: 0, name: 'virtioa', backing: 'hda.qcow2' }],
              detached: [],
              mode: 'single',
            },
          },
        }),
        labPath: 'demo.json',
      },
      events: {
        submit: (event: CustomEvent) => onSubmit(event.detail),
      },
    });

    // The console sign-in buttons also say "Save …" once a lab path is
    // present, so the modal's submit is addressed exactly.
    await fireEvent.click(screen.getByRole('button', { name: 'Save node' }));

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][0].payload.extras).not.toHaveProperty('disks');
    expect(onSubmit.mock.calls[0][0].payload.extras).toEqual({
      architecture: 'x86_64',
      qemu_nic: 'e1000',
      disk_bus: 'virtio',
    });
  });
});


describe('NodeConfigModal QEMU disk bus', () => {
  it.each([
    { extras: {}, expectedBus: 'virtio' },
    { extras: { disk_bus: 'ide' }, expectedBus: 'ide' },
    { extras: { disk_bus: 'auto' }, expectedBus: 'auto' },
  ])('shows and saves $expectedBus when editing with persisted extras $extras', async ({ extras, expectedBus }) => {
    const onSubmit = vi.fn();
    render(NodeConfigModal, {
      props: {
        open: true,
        mode: 'edit',
        catalog: CATALOG,
        node: makeNode({ status: 0, extras }),
      },
      events: {
        submit: (event: CustomEvent) => onSubmit(event.detail),
      },
    });

    await fireEvent.click(screen.getByText('QEMU options'));
    const bus = screen.getByRole<HTMLSelectElement>('combobox', { name: 'Disk bus' });
    expect(bus.value).toBe(expectedBus);

    await fireEvent.click(screen.getByRole('button', { name: 'Save node' }));
    expect(onSubmit.mock.calls[0][0].payload.extras.disk_bus).toBe(expectedBus);
  });

  it('lets a legacy node explicitly choose the filename-based bus', async () => {
    const onSubmit = vi.fn();
    render(NodeConfigModal, {
      props: { open: true, mode: 'edit', catalog: CATALOG, node: makeNode({ status: 0 }) },
      events: {
        submit: (event: CustomEvent) => onSubmit(event.detail),
      },
    });

    await fireEvent.click(screen.getByText('QEMU options'));
    const bus = screen.getByRole('combobox', { name: 'Disk bus' });
    const auto = within(bus).getByRole<HTMLOptionElement>('option', { name: 'From image filenames' });
    await fireEvent.change(bus, { target: { value: auto.value } });

    await fireEvent.click(screen.getByRole('button', { name: 'Save node' }));
    expect(onSubmit.mock.calls[0][0].payload.extras.disk_bus).toBe('auto');
  });

  it('uses the opt-in template disk bus when creating a node', async () => {
    const onSubmit = vi.fn();
    render(NodeConfigModal, {
      props: { open: true, mode: 'create', catalog: CATALOG },
      events: {
        submit: (event: CustomEvent) => onSubmit(event.detail),
      },
    });

    await fireEvent.click(screen.getByRole('button', { name: 'Add node' }));
    expect(onSubmit.mock.calls[0][0].payload.extras.disk_bus).toBe('auto');
  });
});

describe('NodeConfigModal console credentials', () => {
  it('sends a typed RDP password with the node extras', async () => {
    const onSubmit = vi.fn();
    render(NodeConfigModal, {
      props: {
        open: true,
        mode: 'edit',
        catalog: CATALOG,
        node: makeNode({
          type: 'docker',
          template: 'desktop',
          image: 'example/desktop:latest',
          console: 'rdp',
          status: 0,
          cpu: 1,
          ram: 512,
          ethernet: 1,
          icon: 'Server.png',
          extras: { has_rdp_password: true },
        }),
      },
      events: {
        submit: (event: CustomEvent) => onSubmit(event.detail),
      },
    });

    const fields = within(screen.getByTestId('console-credentials-rdp'));
    await fireEvent.input(fields.getByLabelText('Password'), { target: { value: 'secret-1' } });
    await fireEvent.click(screen.getByRole('button', { name: /save/i }));

    expect(onSubmit.mock.calls[0][0].payload.extras).toMatchObject({
      rdp_password: 'secret-1',
      has_rdp_password: true,
    });
  });

  it('offers no console credentials to a telnet-only node', () => {
    render(NodeConfigModal, {
      props: { open: true, mode: 'edit', catalog: CATALOG, node: makeNode({ status: 0 }) },
    });

    expect(screen.queryByTestId('console-credentials-vnc')).toBeNull();
    expect(screen.queryByTestId('console-credentials-rdp')).toBeNull();
  });
});

describe('NodeConfigModal setup notes (#731)', () => {
  const catalogWithNotes: NodeCatalog = {
    ...CATALOG,
    templates: CATALOG.templates.map((template) =>
      template.key === 'nxosv9k'
        ? { ...template, setup_notes: 'Connect em1 to em1.\nConfigure on the VCP.' }
        : template,
    ),
  };

  it('shows the selected template setup notes', () => {
    render(NodeConfigModal, {
      props: { open: true, mode: 'edit', catalog: catalogWithNotes, node: makeNode({ status: 0 }) },
    });

    const notes = screen.getByTestId('template-setup-notes');
    expect(notes.textContent).toContain('Connect em1 to em1.');
    expect(notes.textContent).toContain('Configure on the VCP.');
  });

  it('renders no setup notes block when the template has none', () => {
    render(NodeConfigModal, {
      props: { open: true, mode: 'edit', catalog: CATALOG, node: makeNode({ status: 0 }) },
    });

    expect(screen.queryByTestId('template-setup-notes')).toBeNull();
  });
});
