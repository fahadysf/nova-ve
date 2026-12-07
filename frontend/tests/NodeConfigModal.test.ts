// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0
/**
 * Tests for US-305: capabilities banner in NodeConfigModal.
 *
 * NOTE: Full reactive-lifecycle tests (banner visible after template auto-select)
 * are deferred to US-305b. @testing-library/svelte v5 + Svelte 5 legacy reactive
 * labels ($:) require flushSync / rerender-based patterns that are out of scope
 * here. The tests below verify:
 *   1. The modal renders without error for each capability variant.
 *   2. The "no capabilities" path confirms banner absence on a freshly mounted
 *      modal whose catalog template has no capabilities field.
 *   3. The TemplateCapabilities TypeScript type is structurally correct.
 *
 * TODO(US-305b): add full reactive banner-visibility tests once the team picks
 * a canonical Svelte 5 testing pattern (flushSync or rerender).
 */

import { fireEvent, render, screen } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import NodeConfigModal from '$lib/components/canvas/NodeConfigModal.svelte';
import NodeConfigModalHarness from './NodeConfigModalHarness.svelte';
import { apiGetData, apiRequest } from '$lib/api';
import { formatInterfaceName } from '$lib/services/interfaceNaming';
import type { NodeCatalog, NodeCatalogExtraField, NodeCatalogTemplate, NodeData, TemplateCapabilities } from '$lib/types';

vi.mock('$lib/api', () => ({
  apiGetData: vi.fn(),
  apiRequest: vi.fn(),
}));

beforeEach(() => {
  vi.clearAllMocks();
});

it('shows that the node catalog is retrying after an initial failure', async () => {
  const { rerender } = render(NodeConfigModal, { props: { open: true } });
  expect(screen.getByText('Loading node catalog…')).toBeVisible();

  await rerender({ catalogUnavailable: true });

  expect(screen.getByRole('status')).toHaveTextContent('Node catalog temporarily unavailable. Retrying');
});

it('updates Dynamips Ethernet totals and preserves an explicitly empty slot 0', async () => {
  const platform: NodeCatalogExtraField = {
    key: 'platform', label: 'Platform', type: 'select', default: 'c3725',
    options: [{ value: 'c3725' }, { value: 'c7200' }],
  };
  const slot = (index: number, options: NodeCatalogExtraField['options']): NodeCatalogExtraField => ({
    key: `slot${index}`, label: `Slot ${index}`, type: 'select', default: options?.[0]?.value, options,
  });
  const c3725 = [
    platform,
    slot(0, [{ value: 'GT96100-FE', ethernetPorts: 2 }]),
    slot(1, [
      { value: '', label: '(empty)', ethernetPorts: 0 },
      { value: 'NM-1FE-TX', ethernetPorts: 1 },
      { value: 'NM-4T', ethernetPorts: 0 },
    ]),
  ];
  const c7200 = [
    { ...platform, default: 'c7200' },
    slot(0, [
      { value: 'C7200-IO-FE', ethernetPorts: 1 },
      { value: 'none', label: '(empty)', ethernetPorts: 0 },
    ]),
    slot(1, [{ value: '', label: '(empty)', ethernetPorts: 0 }, { value: 'PA-GE', ethernetPorts: 1 }]),
  ];
  const base = makeTemplate();
  const template: NodeCatalogTemplate = {
    ...base,
    key: 'c3725', name: 'C3725', type: 'dynamips',
    defaults: { ...base.defaults, type: 'dynamips', template: 'c3725' },
    extras_schema: c3725,
  };
  const catalog = makeCatalog(template, {
    ...template,
    key: 'c7200', name: 'C7200',
    defaults: { ...template.defaults, template: 'c7200', image: 'c7200-image' },
    images: [{ image: 'c7200-image' }],
    extras_schema: c7200,
  });
  catalog.dynamips_profiles = { c3725, c7200 };
  render(NodeConfigModalHarness, { props: { open: true, mode: 'create', catalog } });
  await tick();
  expect(screen.getByText('2 (derived from slots)')).toBeVisible();
  await fireEvent.change(screen.getByLabelText('Slot 1'), { target: { value: 'NM-1FE-TX' } });
  expect(screen.getByText('3 (derived from slots)')).toBeVisible();
  await fireEvent.change(screen.getByLabelText('Slot 1'), { target: { value: 'NM-4T' } });
  expect(screen.getByText('2 (derived from slots)')).toBeVisible();
  expect(screen.getByLabelText('Platform')).toBeDisabled();
  await fireEvent.change(screen.getByLabelText('Template'), { target: { value: 'dynamips:c7200' } });
  expect(screen.getByText('1 (derived from slots)')).toBeVisible();
  expect(screen.getByLabelText('Slot 1')).not.toHaveTextContent('NM-1FE-TX');
  await fireEvent.change(screen.getByLabelText('Slot 0'), { target: { value: 'none' } });
  expect(screen.getByText('0 (derived from slots)')).toBeVisible();
  expect(screen.getByText('Slot 0 is empty. This router has no built-in I/O card.')).toBeVisible();
  await fireEvent.submit(screen.getByRole('dialog').querySelector('form')!);
  expect(JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null')).toMatchObject({
    mode: 'create', payload: {
      template: 'c7200', image: 'c7200-image', extras: { platform: 'c7200', slot0: 'none', slot1: '' },
    },
  });
});

function makeTemplate(caps?: TemplateCapabilities): NodeCatalogTemplate {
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
    ...(caps !== undefined ? { capabilities: caps } : {}),
  };
}

function makeDockerTemplate(): NodeCatalogTemplate {
  return {
    key: 'docker',
    type: 'docker',
    name: 'Docker',
    description: 'Docker container',
    defaults: {
      type: 'docker',
      template: 'docker',
      image: 'accetto/ubuntu-vnc-xfce-firefox-g3:latest',
      icon_type: 'server',
      icon: 'Server.png',
      cpu: 1,
      ram: 1024,
      ethernet: 1,
      console_type: 'vnc',
      delay: 0,
      cpulimit: 1,
      extras: { vnc_port: 5900 },
    },
    images: [
      {
        image: 'accetto/ubuntu-vnc-xfce-firefox-g3:latest',
        source: 'docker',
        vnc_port: 5901,
      },
    ],
    icon_options: ['Server.png'],
    extras_schema: [
      {
        key: 'vnc_port',
        label: 'VNC port',
        type: 'number',
        default: 5900,
        stoppedOnly: true,
        runtime: true,
      },
    ],
    capabilities: { hotplug: true, max_nics: 99, machine: null },
  };
}

function makeIolTemplate(caps?: TemplateCapabilities): NodeCatalogTemplate {
  return {
    key: 'iol',
    type: 'iol',
    name: 'Cisco IOL',
    description: 'IOL image',
    defaults: {
      type: 'iol',
      template: 'iol',
      image: 'i86bi_Linux.bin',
      icon_type: 'router',
      icon: 'Router.png',
      cpu: 1,
      ram: 512,
      ethernet: 4,
      console_type: 'telnet',
      delay: 0,
      cpulimit: 1,
    },
    images: [{ image: 'i86bi_Linux.bin' }],
    icon_options: ['Router.png'],
    extras_schema: [],
    ...(caps !== undefined ? { capabilities: caps } : {}),
  };
}

function makeWindowsTemplate(): NodeCatalogTemplate {
  const base = makeTemplate();
  return {
    ...base,
    key: 'win',
    name: 'Windows',
    description: 'Windows VM',
    defaults: {
      ...base.defaults,
      template: 'win',
      image: 'win',
      icon_type: 'server',
      icon: 'Server.png',
      cpu: 4,
      ram: 4096,
      ethernet: 1,
      console_type: 'rdp',
    },
    images: [{ image: 'win' }],
    icon_options: ['Server.png'],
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

function interfaceNamingInput(): HTMLInputElement {
  const input = screen
    .getAllByRole('textbox')
    .find((element) => (element as HTMLInputElement).placeholder.includes('mgmt0'));
  if (!input) {
    throw new Error('Interface naming input not found');
  }
  return input as HTMLInputElement;
}

function consoleSelect(): HTMLSelectElement {
  const label = screen.getByText('Console').closest('label');
  const select = label?.querySelector('select');
  if (!select) {
    throw new Error('Console select not found');
  }
  return select as HTMLSelectElement;
}

describe('NodeConfigModal capabilities banner — static paths', () => {
  it('renders without error when catalog template has hotplug=true', async () => {
    const catalog = makeCatalog(makeTemplate({ hotplug: true, max_nics: 8, machine: 'q35' }));
    render(NodeConfigModal, { props: { open: true, mode: 'create', catalog, node: null } });
    await tick();
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it('renders without error when catalog template has hotplug=false', async () => {
    const catalog = makeCatalog(makeTemplate({ hotplug: false, max_nics: 8, machine: 'pc' }));
    render(NodeConfigModal, { props: { open: true, mode: 'create', catalog, node: null } });
    await tick();
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it('renders without error for docker template with max_nics=99 and machine=null', async () => {
    const catalog = makeCatalog(makeTemplate({ hotplug: true, max_nics: 99, machine: null }));
    render(NodeConfigModal, { props: { open: true, mode: 'create', catalog, node: null } });
    await tick();
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it('no capabilities banner when template has no capabilities field (backward compat)', async () => {
    const catalog = makeCatalog(makeTemplate(undefined));
    render(NodeConfigModal, { props: { open: true, mode: 'create', catalog, node: null } });
    await tick();
    expect(screen.getByRole('dialog')).toBeTruthy();
    // Banner must be absent — capabilities field is undefined on this template
    expect(screen.queryByTestId('capabilities-banner')).toBeNull();
  });

  it.each([
    { type: 'iol' as const, config: 'Exported', expected: 'Unconfigured' },
    { type: 'iou' as const, config: 'Exported', expected: 'Unconfigured' },
    { type: 'iol' as const, config: 'Saved', expected: 'Saved' },
  ])('presents $type startup $config as $expected and retains other extras', async ({ type, config, expected }) => {
    const template = makeIolTemplate();
    template.extras_schema = [{
      key: 'config',
      label: 'Config',
      type: 'select',
      default: 'Unconfigured',
      options: [{ value: 'Unconfigured' }, { value: 'Saved' }],
    }];
    const catalog = makeCatalog(template);
    const node = makeNode({ type, template: template.key, image: template.defaults.image, extras: { config, nvram: 512 } });
    render(NodeConfigModalHarness, { props: { open: true, mode: 'edit', catalog, node } });

    await tick();
    const select = screen.getByRole<HTMLSelectElement>('combobox', { name: 'Config' });
    expect(select).toHaveValue(expected);
    expect(Array.from(select.options, (option) => option.value)).toEqual(['Unconfigured', 'Saved']);
    await fireEvent.submit(screen.getByRole('dialog').querySelector('form')!);
    expect(JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null')).toMatchObject({
      payload: { extras: { config: expected, nvram: 512 } },
    });
  });

  it.each([
    { config: 'Exported', expected: 'Unconfigured' },
    { config: 'Saved', expected: 'Saved' },
  ])('creates IOL nodes with $expected when the catalog defaults to $config', async ({ config, expected }) => {
    const template = makeIolTemplate();
    template.defaults.extras = { config, nvram: 512 };
    template.extras_schema = [{
      key: 'config',
      label: 'Config',
      type: 'select',
      default: 'Unconfigured',
      options: [{ value: 'Unconfigured' }, { value: 'Saved' }],
    }];
    render(NodeConfigModalHarness, { props: { open: true, mode: 'create', catalog: makeCatalog(template) } });

    await tick();
    const select = screen.getByRole<HTMLSelectElement>('combobox', { name: 'Config' });
    expect(select).toHaveValue(expected);
    expect(Array.from(select.options, (option) => option.value)).toEqual(['Unconfigured', 'Saved']);
    await fireEvent.submit(screen.getByRole('dialog').querySelector('form')!);
    expect(JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null')).toMatchObject({
      payload: { extras: { config: expected, nvram: 512 } },
    });
  });

  it('can rename a running legacy IOL node without changing its stored config', async () => {
    const template = makeIolTemplate();
    template.extras_schema = [{
      key: 'config',
      label: 'Config',
      type: 'select',
      default: 'Unconfigured',
      options: [{ value: 'Unconfigured' }, { value: 'Saved' }],
      stoppedOnly: true,
    }];
    const node = makeNode({
      type: 'iol', status: 2, template: template.key, image: template.defaults.image,
      extras: { config: 'Exported', nvram: 512 },
    });
    render(NodeConfigModalHarness, { props: { open: true, mode: 'edit', catalog: makeCatalog(template), node } });

    await tick();
    expect(screen.getByRole('combobox', { name: 'Config' })).toHaveValue('Unconfigured');
    expect(screen.getByRole('combobox', { name: 'Config' })).toBeDisabled();
    await fireEvent.submit(screen.getByRole('dialog').querySelector('form')!);
    expect(JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null').payload).not.toHaveProperty('extras');
  });

  it('shows hot-plug supported for IOL when the catalog marks hotplug true', async () => {
    const catalog = makeCatalog(makeIolTemplate({ hotplug: true, max_nics: 8, machine: null }));
    vi.mocked(apiGetData).mockResolvedValueOnce({
      installed: true,
      directory: '/var/lib/nova-ve/iourc',
      path: '/var/lib/nova-ve/iourc/iourc',
      filename: 'iourc',
      size: 12,
      hostname: 'nova-host',
      fqdn: 'nova-host',
      ips: ['192.0.2.10'],
      host_id: '00000000',
    });

    render(NodeConfigModal, { props: { open: true, mode: 'create', catalog, node: null } });
    await tick();

    expect(screen.getByTestId('capabilities-banner')).toBeTruthy();
    expect(screen.getByText('Hot-plug supported')).toBeTruthy();
    expect(screen.queryByText('Live link changes: boot NICs only')).toBeNull();
  });

  it('shows boot NICs only for IOL when the catalog marks hotplug false', async () => {
    const catalog = makeCatalog(makeIolTemplate({ hotplug: false, max_nics: 8, machine: null }));
    vi.mocked(apiGetData).mockResolvedValueOnce({
      installed: true,
      directory: '/var/lib/nova-ve/iourc',
      path: '/var/lib/nova-ve/iourc/iourc',
      filename: 'iourc',
      size: 12,
      hostname: 'nova-host',
      fqdn: 'nova-host',
      ips: ['192.0.2.10'],
      host_id: '00000000',
    });

    render(NodeConfigModal, { props: { open: true, mode: 'create', catalog, node: null } });
    await tick();

    expect(screen.getByTestId('capabilities-banner')).toBeTruthy();
    expect(screen.getByText('Live link changes: boot NICs only')).toBeTruthy();
    expect(screen.queryByText('Hot-plug supported')).toBeNull();
  });

  it('TemplateCapabilities type accepts all three variants (type-level smoke)', () => {
    const qemu: TemplateCapabilities = { hotplug: true, max_nics: 8, machine: 'q35' };
    const docker: TemplateCapabilities = { hotplug: true, max_nics: 99, machine: null };
    const legacy: TemplateCapabilities = { hotplug: false, max_nics: 8, machine: 'pc' };

    expect(qemu.machine).toBe('q35');
    expect(docker.machine).toBeNull();
    expect(legacy.hotplug).toBe(false);
  });

  it('offers all 6 console modes for qemu templates and allows rdp with default port_forward', async () => {
    const catalog = makeCatalog(makeWindowsTemplate());
    render(NodeConfigModalHarness, { props: { open: true, mode: 'create', catalog, node: null } });
    await tick();

    const select = consoleSelect();
    expect(select.value).toBe('rdp');
    expect([...select.options].map((option) => option.value)).toEqual([
      'telnet',
      'vnc',
      'rdp',
      'ssh',
      'http',
      'https',
    ]);
  });

  it('offers all 6 console modes for either console on a Docker node', async () => {
    const catalog = makeCatalog(makeDockerTemplate());
    render(NodeConfigModal, { props: { open: true, mode: 'create', catalog, node: null } });
    await tick();

    const primary = consoleSelect();
    expect([...primary.options].map((option) => option.value)).toEqual([
      'telnet',
      'vnc',
      'rdp',
      'ssh',
      'http',
      'https',
    ]);
    expect(primary.querySelector('option[value="rdp"]')?.textContent).toBe('rdp');

    const second = screen.getByTestId('node-second-console');
    expect(second.querySelector('option[value="rdp"]')?.textContent).toBe('rdp');
    await fireEvent.change(primary, { target: { value: 'rdp' } });
    expect(second.querySelector('option[value="rdp"]')).toBeNull();
  });

  it('limits iol templates to telnet consoles', async () => {
    const catalog = makeCatalog(makeIolTemplate());
    vi.mocked(apiGetData).mockResolvedValueOnce({
      installed: true,
      directory: '/var/lib/nova-ve/iourc',
      path: '/var/lib/nova-ve/iourc/iourc',
      filename: 'iourc',
      size: 12,
      hostname: 'nova-host',
      fqdn: 'nova-host',
      ips: ['192.0.2.10'],
      host_id: '00000000',
    });
    render(NodeConfigModal, { props: { open: true, mode: 'create', catalog, node: null } });
    await tick();

    expect([...consoleSelect().options].map((option) => option.value)).toEqual(['telnet']);
  });

  it('shows missing IOURC status and opens upload dialog with host details', async () => {
    const catalog = makeCatalog(makeIolTemplate());
    vi.mocked(apiGetData).mockResolvedValueOnce({
      installed: false,
      directory: '/var/lib/nova-ve/iourc',
      path: null,
      filename: null,
      size: null,
      hostname: 'nova-host',
      fqdn: 'nova-host.example',
      ips: ['192.0.2.10'],
      host_id: 'abc12345',
    });

    render(NodeConfigModal, { props: { open: true, mode: 'create', catalog, node: null } });

    expect(await screen.findByText('Not available')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Upload IOURC' }));
    await tick();

    expect(screen.getByRole('dialog', { name: 'Upload IOURC license' })).toBeTruthy();
    expect(screen.getByText('nova-host')).toBeTruthy();
    expect(screen.getByText('192.0.2.10')).toBeTruthy();
  });

  it('uploads IOURC file and refreshes installed state', async () => {
    const catalog = makeCatalog(makeIolTemplate());
    vi.mocked(apiGetData).mockResolvedValueOnce({
      installed: false,
      directory: '/var/lib/nova-ve/iourc',
      path: null,
      filename: null,
      size: null,
      hostname: 'nova-host',
      fqdn: 'nova-host',
      ips: [],
      host_id: null,
    });
    vi.mocked(apiRequest).mockResolvedValueOnce({
      code: 200,
      status: 'success',
      message: 'IOURC license uploaded.',
      data: {
        installed: true,
        directory: '/var/lib/nova-ve/iourc',
        path: '/var/lib/nova-ve/iourc/iourc',
        filename: 'iourc',
        size: 10,
        hostname: 'nova-host',
        fqdn: 'nova-host',
        ips: [],
        host_id: null,
      },
    });

    render(NodeConfigModal, { props: { open: true, mode: 'create', catalog, node: null } });

    await screen.findByText('Not available');
    await fireEvent.click(screen.getByRole('button', { name: 'Upload IOURC' }));
    const input = screen.getByLabelText('License file') as HTMLInputElement;
    const file = new File(['[license]\n'], 'iourc', { type: 'text/plain' });
    await fireEvent.change(input, { target: { files: [file] } });
    await fireEvent.click(screen.getByRole('button', { name: 'Upload' }));
    await tick();

    expect(vi.mocked(apiRequest)).toHaveBeenCalledWith(
      '/system/iourc',
      expect.objectContaining({ method: 'POST', body: expect.any(FormData) }),
    );
    expect(screen.queryByRole('dialog', { name: 'Upload IOURC license' })).toBeNull();
    expect(screen.getByText('Installed')).toBeTruthy();
  });

  it('preserves qemu rdp console mode on edit', async () => {
    const catalog = makeCatalog(makeWindowsTemplate());
    const node = makeNode({
      template: 'win',
      image: 'win',
      console: 'rdp',
      icon: 'Server.png',
    });
    render(NodeConfigModal, { props: { open: true, mode: 'edit', catalog, node } });
    await tick();

    const select = consoleSelect();
    expect(select.value).toBe('rdp');
    expect([...select.options].map((option) => option.value)).toEqual([
      'telnet',
      'vnc',
      'rdp',
      'ssh',
      'http',
      'https',
    ]);
  });

  it('offers registered icons and clears the persisted override to inherit the template', async () => {
    const template = makeTemplate();
    template.defaults.icon = 'template.png';
    const catalog = { ...makeCatalog(template), icon_assets: ['override.png', 'template.png'] };
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'edit', catalog, node: makeNode({ icon: 'override.png' }) },
    });
    await tick();

    const iconSelect = screen.getByRole<HTMLSelectElement>('combobox', { name: 'Icon' });
    expect(iconSelect.value).toBe('override.png');
    expect(iconSelect).toHaveTextContent('Use template default (template.png)');
    await fireEvent.change(iconSelect, { target: { value: '' } });
    await fireEvent.submit(screen.getByRole('dialog').querySelector('form')!);

    expect(JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null')).toMatchObject({
      mode: 'edit',
      payload: { icon: '' },
    });
  });

  it('dispatches interface_naming_scheme in create payloads', async () => {
    const catalog = makeCatalog(makeTemplate());
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog, node: null },
    });

    await tick();
    await fireEvent.input(interfaceNamingInput(), {
      target: { value: 'Port{n}' },
    });
    const createForm = screen.getByRole('dialog').querySelector('form');
    expect(createForm).not.toBeNull();
    await fireEvent.submit(createForm as HTMLFormElement);
    await tick();

    expect(screen.getByTestId('submit-payload').textContent).toBeTruthy();
    expect(JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null')).toEqual(
      expect.objectContaining({
        mode: 'create',
        payload: expect.objectContaining({
          interface_naming_scheme: 'Port{n}',
        }),
      }),
    );
  });

  it('dispatches interface_naming_scheme in edit payloads', async () => {
    const catalog = makeCatalog(makeTemplate());
    const node = makeNode({ interface_naming_scheme: 'eth{n}' });
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'edit', catalog, node },
    });

    await tick();
    await fireEvent.input(interfaceNamingInput(), {
      target: { value: '' },
    });
    const editForm = screen.getByRole('dialog').querySelector('form');
    expect(editForm).not.toBeNull();
    await fireEvent.submit(editForm as HTMLFormElement);
    await tick();

    expect(screen.getByTestId('submit-payload').textContent).toBeTruthy();
    expect(JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null')).toEqual(
      expect.objectContaining({
        mode: 'edit',
        payload: expect.objectContaining({
          interface_naming_scheme: null,
        }),
      }),
    );
  });

  it('blocks submit when interface naming input is invalid', async () => {
    const catalog = makeCatalog(makeTemplate());
    const node = makeNode({ interface_naming_scheme: 'eth{n}' });
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'edit', catalog, node },
    });

    await tick();
    await fireEvent.input(interfaceNamingInput(), {
      target: { value: 'mgmt{n},Gi{port}' },
    });
    await tick();
    const editForm = screen.getByRole('dialog').querySelector('form');
    await fireEvent.submit(editForm as HTMLFormElement);
    await tick();

    expect(screen.getByTestId('submit-payload').textContent).toBe('');
  });

  it('accepts a comma-separated list with placeholder on the last entry', async () => {
    const catalog = makeCatalog(makeTemplate());
    const node = makeNode({ interface_naming_scheme: 'eth{n}' });
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'edit', catalog, node },
    });

    await tick();
    await fireEvent.input(interfaceNamingInput(), {
      target: { value: 'mgmt0,eth{n}' },
    });
    await tick();
    const editForm = screen.getByRole('dialog').querySelector('form');
    await fireEvent.submit(editForm as HTMLFormElement);
    await tick();

    expect(JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null')).toEqual(
      expect.objectContaining({
        mode: 'edit',
        payload: expect.objectContaining({
          interface_naming_scheme: 'mgmt0,eth{n}',
        }),
      }),
    );
  });

  it('offers only naming presets whose labels keep to four leading letters', async () => {
    const catalog = makeCatalog(makeTemplate());
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog, node: null },
    });
    await tick();

    const select = screen.getByLabelText('Interface naming preset') as HTMLSelectElement;
    const values = [...select.options].map((option) => option.value);
    const offences: string[] = [];
    for (const value of values) {
      // '' follows the template; '__custom__' is the free-text entry.
      if (!value || value === '__custom__') continue;
      const fixed = value.split(',').length - 1;
      for (let index = 0; index <= fixed + 2; index += 1) {
        const label = formatInterfaceName(value, index);
        // Text before the first digit, slash or dot is the part that must stay short.
        const head = label.split(/[\d/.]/)[0];
        if (head === label) continue;
        if (/\s/.test(head) || head.replace(/[^A-Za-z]/g, '').length > 4) offences.push(label);
      }
    }

    expect(offences).toEqual([]);
    expect(values).toEqual(
      expect.arrayContaining(['Gi0/0/{n}', 'Et{port}', 'Ma1,Et{port}', 'Ma0/0,Gi0/{n}'])
    );
  });

  it('uses the selected Docker image VNC port as the default extra', async () => {
    const catalog = makeCatalog(makeTemplate(), makeDockerTemplate());
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog, node: null },
    });

    await tick();
    await fireEvent.click(screen.getByRole('button', { name: /docker/i }));
    await tick();
    const createForm = screen.getByRole('dialog').querySelector('form');
    expect(createForm).not.toBeNull();
    await fireEvent.submit(createForm as HTMLFormElement);
    await tick();

    expect(JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null')).toEqual(
      expect.objectContaining({
        mode: 'create',
        payload: expect.objectContaining({
          image: 'accetto/ubuntu-vnc-xfce-firefox-g3:latest',
          console: 'vnc',
          extras: expect.objectContaining({ vnc_port: 5901 }),
        }),
      }),
    );
  });

  it('lets the operator override the Docker VNC port in the modal', async () => {
    const catalog = makeCatalog(makeTemplate(), makeDockerTemplate());
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog, node: null },
    });

    await tick();
    await fireEvent.click(screen.getByRole('button', { name: /docker/i }));
    await tick();
    await tick();
    const vncPortInput = screen.getByDisplayValue('5901') as HTMLInputElement;
    await fireEvent.input(vncPortInput, { target: { value: '5902' } });
    const createForm = screen.getByRole('dialog').querySelector('form');
    expect(createForm).not.toBeNull();
    await fireEvent.submit(createForm as HTMLFormElement);
    await tick();

    expect(JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null')).toEqual(
      expect.objectContaining({
        mode: 'create',
        payload: expect.objectContaining({
          extras: expect.objectContaining({ vnc_port: 5902 }),
        }),
      }),
    );
  });
});


it.each([false, true])('refreshes catalog choices without resetting an open draft (added template: %s)', async (added) => {
  const template = makeTemplate();
  const { rerender } = render(NodeConfigModalHarness, {
    props: { open: true, mode: 'create', catalog: makeCatalog(template) },
  });
  await tick();
  await fireEvent.input(screen.getByLabelText('Name prefix'), { target: { value: 'Custom router' } });
  const refreshed = { ...template, images: [...template.images, { image: 'vyos-next' }] };
  await rerender({
    catalog: makeCatalog(refreshed, ...(added ? [{ ...template, key: 'extra', name: 'Extra' }] : [])),
  });
  await tick();

  expect(screen.getByLabelText('Name prefix')).toHaveValue('Custom router');
  expect(screen.getByLabelText('Image')).toHaveTextContent('vyos-next');
});

it('keeps paired name overrides and blocks submission if the selected pair disappears', async () => {
  const catalog = makeCatalog(makeTemplate());
  const pair = {
    key: 'paired', name: 'Paired fixture', vendor: 'fixture', child_count: 1, link_count: 0,
    children: [{ id: 'first', kind: 'qemu', name: 'Guest', image: 'vyos-1.4', cpu: 1, ram: 1024, ethernet: 4 }],
    links: [],
  };
  const fullCatalog = { ...catalog, paired_templates: [pair] };
  const { rerender } = render(NodeConfigModalHarness, {
    props: { open: true, mode: 'create', catalog: fullCatalog },
  });
  await tick();
  const picker = screen.getByRole('option', { name: /Paired fixture/ }).closest('select')!;
  await fireEvent.change(picker, { target: { value: 'paired' } });
  await fireEvent.input(screen.getByLabelText('Name · first'), { target: { value: 'Custom guest' } });

  await rerender({ catalog });
  const form = screen.getByRole('dialog').querySelector('form')!;
  expect(form.querySelector('[type=submit]')).toBeDisabled();
  await fireEvent.submit(form);
  expect(screen.getByTestId('submit-payload').textContent).toBe('');

  await rerender({ catalog: fullCatalog });
  expect(screen.getByLabelText('Name · first')).toHaveValue('Custom guest');
});

it('sorts template dropdown options by display name regardless of catalog input order', async () => {
  const base = makeTemplate();
  const zebra: NodeCatalogTemplate = {
    ...base,
    key: 'a-zebra',
    name: 'Zebra Router',
    defaults: { ...base.defaults, template: 'a-zebra', image: 'img-z' },
    images: [{ image: 'img-z' }],
  };
  const huawei: NodeCatalogTemplate = {
    ...base,
    key: 'z-huawei',
    name: 'Huawei NE40E',
    defaults: { ...base.defaults, template: 'z-huawei', image: 'img-h' },
    images: [{ image: 'img-h' }],
  };
  const alpha: NodeCatalogTemplate = {
    ...base,
    key: 'm-alpha',
    name: 'alpha Switch',
    defaults: { ...base.defaults, template: 'm-alpha', image: 'img-a' },
    images: [{ image: 'img-a' }],
  };

  render(NodeConfigModalHarness, {
    props: { open: true, mode: 'create', catalog: makeCatalog(zebra, huawei, alpha) },
  });
  await tick();

  const select = screen.getByLabelText('Template') as HTMLSelectElement;
  expect([...select.options].map((option) => option.textContent?.trim())).toEqual([
    'alpha Switch',
    'Huawei NE40E',
    'Zebra Router',
  ]);
  expect(select.value).toBe('qemu:m-alpha');
});

it('links QEMU rdp/ssh/telnet console selection with port_forwards rules and write-only credentials', async () => {
  const base = makeTemplate();
  render(NodeConfigModalHarness, {
    props: { open: true, mode: 'create', catalog: makeCatalog(base) },
  });
  await tick();

  // Switch primary console to rdp -> auto-creates primary port_forward target_port=3389 locked to tcp
  await fireEvent.change(consoleSelect(), { target: { value: 'rdp' } });
  await tick();
  const primaryPortInput = screen.getByTestId('primary-console-target-port') as HTMLInputElement;
  expect(primaryPortInput.value).toBe('3389');

  // Override Guest port to 3390 and set RDP security=nla + password
  await fireEvent.input(primaryPortInput, { target: { value: '3390' } });
  await fireEvent.change(screen.getByLabelText('RDP security'), { target: { value: 'nla' } });
  await fireEvent.input(screen.getByLabelText('RDP password'), { target: { value: 'WinPass!1' } });
  await fireEvent.change(screen.getByLabelText('Management access'), { target: { value: 'true' } });
  await fireEvent.change(screen.getByLabelText('Management NIC position'), { target: { value: 'manual' } });
  await fireEvent.input(screen.getByLabelText('Management NIC index'), { target: { value: '0' } });

  await fireEvent.click(screen.getByRole('button', { name: 'Add node' }));
  await tick();
  const submitted = JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null');
  const payload = submitted.payload;
  expect(payload.console).toBe('rdp');
  expect(payload.extras.rdp_security).toBe('nla');
  expect(payload.extras.rdp_password).toBe('WinPass!1');
  expect(payload.extras.mgmt_access).toBe('true');
  expect(payload.extras.mgmt_nic_position).toBe('manual');
  expect(payload.extras.mgmt_nic_index).toBe(0);
  expect(payload.extras.port_forwards).toEqual([
    expect.objectContaining({ protocol: 'tcp', target_port: 3390, console_role: 'primary' }),
  ]);
});

it('supports telnet/vnc guest port toggle, write-only credential masking & clear flags, OOB bounds, and generic port_forwards', async () => {
  const dockerTemplate = makeDockerTemplate();
  dockerTemplate.extras_schema = [
    ...(dockerTemplate.extras_schema ?? []),
    { key: 'environment', label: 'Environment variables', type: 'env', default: [], stoppedOnly: true },
    { key: 'mgmt_access', label: 'Management access', type: 'select', default: 'false', options: [{ value: 'false' }, { value: 'true' }], stoppedOnly: true },
    { key: 'mgmt_nic_position', label: 'Management NIC position', type: 'select', default: 'last', options: [{ value: 'last' }, { value: 'first' }, { value: 'manual' }], stoppedOnly: true },
    { key: 'mgmt_nic_index', label: 'Management NIC index', type: 'number', default: 0, stoppedOnly: true },
  ];
  const node = makeNode({
    id: 11,
    type: 'docker',
    template: 'docker',
    image: 'accetto/ubuntu-vnc-xfce-firefox-g3:latest',
    console: 'ssh',
    secondConsole: 'telnet',
    ethernet: 0,
    extras: {
      has_ssh_password: true,
      has_telnet_password: true,
      environment: [
        { key: 'NOVA_VE_MGMT_PASSWORD', value: '', has_value: true },
        { key: 'PLAIN_VAR', value: 'hello' },
      ],
      mgmt_access: 'true',
      mgmt_nic_position: 'last',
      port_forwards: [
        { id: 'console-primary', protocol: 'tcp', host_port: 0, target_port: 2222, console_role: 'primary' },
      ],
    },
  });

  render(NodeConfigModalHarness, {
    props: { open: true, mode: 'edit', catalog: makeCatalog(dockerTemplate), node },
  });
  await tick();

  const sshPasswordInput = screen.getByLabelText('SSH password') as HTMLInputElement;
  expect(sshPasswordInput.placeholder).toBe('(saved — leave blank to keep)');
  expect(sshPasswordInput.value).toBe('');

  const secretEnvValue = screen.getByLabelText('Environment variables value 1') as HTMLInputElement;
  expect(secretEnvValue.placeholder).toBe('(saved — leave blank to keep)');

  // When ethernet === 0, 'first' option must be disabled
  const mgmtPosSelect = screen.getByLabelText('Management NIC position') as HTMLSelectElement;
  const firstOption = mgmtPosSelect.querySelector('option[value="first"]') as HTMLOptionElement;
  expect(firstOption.disabled).toBe(true);

  // Clear saved telnet password and secret env value; add generic UDP forward
  await fireEvent.click(screen.getByTestId('clear-telnet-password'));
  await fireEvent.click(screen.getByTestId('clear-env-value-0'));

  // Set 2nd console telnet guest port to 2323 -> creates second port_forward
  const secondPortInput = screen.getByTestId('second-console-target-port') as HTMLInputElement;
  expect(secondPortInput.value).toBe('');
  await fireEvent.input(secondPortInput, { target: { value: '2323' } });

  // Add generic UDP forward rule
  await fireEvent.click(screen.getByRole('button', { name: 'Add port forward' }));
  await tick();
  const protoSelects = screen.getAllByTestId(/^port-forward-protocol-/) as HTMLSelectElement[];
  // Primary console row is locked to tcp
  expect(protoSelects[0].disabled).toBe(true);
  const genericIdx = protoSelects.length - 1;
  await fireEvent.change(protoSelects[genericIdx], { target: { value: 'udp' } });
  await fireEvent.input(screen.getByTestId(`port-forward-host-port-${genericIdx}`), { target: { value: '41000' } });
  await fireEvent.input(screen.getByTestId(`port-forward-target-port-${genericIdx}`), { target: { value: '500' } });

  await fireEvent.click(screen.getByRole('button', { name: 'Save node' }));
  await tick();
  const submitted = JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null');
  const payload = submitted.payload;
  expect(payload.extras.clear_telnet_password).toBe(true);
  expect(payload.extras.environment[0]).toMatchObject({
    key: 'NOVA_VE_MGMT_PASSWORD',
    clear_value: true,
  });
  expect(payload.extras.port_forwards).toEqual([
    expect.objectContaining({ protocol: 'tcp', target_port: 2222, console_role: 'primary' }),
    expect.objectContaining({ protocol: 'tcp', target_port: 2323, console_role: 'second' }),
    expect.objectContaining({ protocol: 'udp', host_port: 41000, target_port: 500, console_role: null }),
  ]);
});

it('disables extras controls and omits extras on running-node rename without schema drift', async () => {
  const base = makeTemplate();
  base.extras_schema = [
    { key: 'mgmt_access', label: 'Management access', type: 'select', default: 'false', options: [{ value: 'false' }, { value: 'true' }], stoppedOnly: true },
    { key: 'mgmt_nic_position', label: 'Management NIC position', type: 'select', default: 'last', options: [{ value: 'last' }, { value: 'first' }, { value: 'manual' }], stoppedOnly: true },
    { key: 'mgmt_nic_index', label: 'Management NIC index', type: 'number', default: 0, stoppedOnly: true },
    { key: 'port_forwards', label: 'Port forwards', type: 'port_forwards', default: [], stoppedOnly: true },
  ];
  const catalog = {
    ...makeCatalog(base),
    runtime_editability: { always: ['name', 'icon'], stopped_only: ['image', 'cpu', 'ram', 'ethernet', 'console', 'second_console', 'delay', 'extras'], immutable: [] },
  };
  const runningNode = makeNode({
    id: 21,
    name: 'old-router',
    status: 2,
    console: 'rdp',
    extras: {},
  });
  render(NodeConfigModalHarness, {
    props: { open: true, mode: 'edit', catalog, node: runningNode },
  });
  await tick();

  expect(screen.getByTestId('primary-console-target-port')).toBeDisabled();
  expect(screen.getByLabelText('RDP password')).toBeDisabled();
  expect(screen.getByLabelText('Management access')).toBeDisabled();
  expect(screen.getByRole('button', { name: 'Add port forward' })).toBeDisabled();

  await fireEvent.input(screen.getByLabelText('Name'), { target: { value: 'renamed-router' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Save node' }));
  await tick();
  const submitted = JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null');
  expect(submitted.payload.name).toBe('renamed-router');
  expect(submitted.payload.extras).toBeUndefined();
});

it('clears primary port_forwards rule when switching Docker platform desktop from ssh back to rdp', async () => {
  const desktopTemplate: NodeCatalogTemplate = {
    ...makeDockerTemplate(),
    key: 'desktop',
    name: 'Lab Desktop',
    defaults: {
      ...makeDockerTemplate().defaults,
      template: 'desktop',
      image: 'nova-ve/desktop:latest',
      console_type: 'rdp',
    },
    images: [{ image: 'nova-ve/desktop:latest', source: 'template-declared' }],
  };
  render(NodeConfigModalHarness, {
    props: { open: true, mode: 'create', catalog: makeCatalog(desktopTemplate) },
  });
  await tick();

  await fireEvent.change(consoleSelect(), { target: { value: 'ssh' } });
  await tick();
  expect((screen.getByTestId('primary-console-target-port') as HTMLInputElement).value).toBe('22');

  await fireEvent.change(consoleSelect(), { target: { value: 'rdp' } });
  await tick();
  expect((screen.getByTestId('primary-console-target-port') as HTMLInputElement).value).toBe('');

  await fireEvent.click(screen.getByRole('button', { name: 'Add node' }));
  await tick();
  const submitted = JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null');
  expect(submitted.payload.extras.port_forwards).toEqual([]);
});

it('validates port_forwards bounds/duplicates/loopback and cleans clear/env flags', async () => {
  const base = makeTemplate();
  base.extras_schema = [
    { key: 'environment', label: 'Environment variables', type: 'env', default: [], stoppedOnly: true },
  ];
  const node = makeNode({
    id: 30,
    console: 'rdp',
    extras: {
      has_rdp_password: true,
      environment: [{ key: 'NOVA_VE_MGMT_PASSWORD', value: '', has_value: true }],
      port_forwards: [{ id: 'console-primary', protocol: 'tcp', host_port: 35001, target_port: 3389, console_role: 'primary' }],
    },
  });
  render(NodeConfigModalHarness, {
    props: { open: true, mode: 'edit', catalog: makeCatalog(base), node },
  });
  await tick();

  // Toggle Clear password on then off: clear_rdp_password must not linger in extras
  const clearCb = screen.getByTestId('clear-rdp-password') as HTMLInputElement;
  await fireEvent.click(clearCb);
  await fireEvent.click(clearCb);

  // Rename masked env key while value is blank: has_value placeholder must disappear
  const envKeyInput = screen.getByLabelText('Environment variables key 1') as HTMLInputElement;
  await fireEvent.input(envKeyInput, { target: { value: 'OTHER_VAR' } });
  await tick();
  expect((screen.getByLabelText('Environment variables value 1') as HTMLInputElement).placeholder).toBe('value');

  // Add invalid privileged host_port -> submit disabled + alert shown
  await fireEvent.click(screen.getByRole('button', { name: 'Add port forward' }));
  await tick();
  await fireEvent.input(screen.getByTestId('port-forward-host-port-1'), { target: { value: '80' } });
  await tick();
  expect(screen.getByRole('alert')).toHaveTextContent('host port must be 0 (auto) or an integer between 1024 and 65535');
  expect(screen.getByRole('button', { name: 'Save node' })).toBeDisabled();

  // Fix host_port to duplicate 35001 -> duplicate binding error
  await fireEvent.input(screen.getByTestId('port-forward-host-port-1'), { target: { value: '35001' } });
  await tick();
  expect(screen.getByRole('alert')).toHaveTextContent('Duplicate port forward host binding: tcp/35001');
  expect(screen.getByRole('button', { name: 'Save node' })).toBeDisabled();

  // Fix host_port to valid 40200, verify loopback target_ip rejected on QEMU
  await fireEvent.input(screen.getByTestId('port-forward-host-port-1'), { target: { value: '40200' } });
  await fireEvent.input(screen.getByTestId('port-forward-target-ip-1'), { target: { value: '127.0.0.1' } });
  await tick();
  expect(screen.getByRole('alert')).toHaveTextContent('127.0.0.0/8');
  expect(screen.getByRole('button', { name: 'Save node' })).toBeDisabled();

  // Clear target_ip and submit valid form
  await fireEvent.input(screen.getByTestId('port-forward-target-ip-1'), { target: { value: '' } });
  await tick();
  await fireEvent.click(screen.getByRole('button', { name: 'Save node' }));
  await tick();
  const submitted = JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null');
  expect(submitted.payload.extras).not.toHaveProperty('clear_rdp_password');
});

it('renders QEMU Management mode selector, switches static/dhcp_server fields, validates inputs, and hides mode on Docker', async () => {
  const qemuTemplate = makeTemplate();
  const dockerTemplate = makeDockerTemplate();
  render(NodeConfigModalHarness, {
    props: { open: true, mode: 'create', catalog: makeCatalog(qemuTemplate, dockerTemplate) },
  });
  await tick();

  // Mode selector hidden until Management access is enabled
  expect(screen.queryByLabelText('Management mode')).toBeNull();

  await fireEvent.change(screen.getByLabelText('Management access'), { target: { value: 'true' } });
  await tick();

  const modeSelect = screen.getByLabelText('Management mode') as HTMLSelectElement;
  expect(modeSelect.value).toBe('dhcp_client');
  expect(screen.queryByLabelText('Device static IP / CIDR')).toBeNull();
  expect(screen.queryByLabelText('Device target IP')).toBeNull();

  // Switch to static: missing CIDR blocks submit and shows alert
  await fireEvent.change(modeSelect, { target: { value: 'static' } });
  await tick();
  expect(screen.getByLabelText('Device static IP / CIDR')).toBeVisible();
  expect(screen.getByLabelText('Host peer IP (optional)')).toBeVisible();
  expect(screen.getByRole('alert')).toHaveTextContent(/CIDR/i);
  expect(screen.getByRole('button', { name: 'Add node' })).toBeDisabled();

  // Network or broadcast address in CIDR is rejected
  const cidrInput = screen.getByLabelText('Device static IP / CIDR') as HTMLInputElement;
  await fireEvent.input(cidrInput, { target: { value: '192.168.1.0/24' } });
  await tick();
  expect(screen.getByRole('alert')).toHaveTextContent(/network or broadcast/i);
  expect(screen.getByRole('button', { name: 'Add node' })).toBeDisabled();

  // Valid CIDR + host peer IP outside subnet -> rejected
  await fireEvent.input(cidrInput, { target: { value: '192.168.1.99/24' } });
  const hostInput = screen.getByLabelText('Host peer IP (optional)') as HTMLInputElement;
  await fireEvent.input(hostInput, { target: { value: '10.0.0.1' } });
  await tick();
  expect(screen.getByRole('alert')).toHaveTextContent(/subnet/i);
  expect(screen.getByRole('button', { name: 'Add node' })).toBeDisabled();

  // Host peer IP equal to guest IP -> rejected
  await fireEvent.input(hostInput, { target: { value: '192.168.1.99' } });
  await tick();
  expect(screen.getByRole('alert')).toHaveTextContent(/equal|same/i);
  expect(screen.getByRole('button', { name: 'Add node' })).toBeDisabled();

  // Valid static config -> submits cleanly
  await fireEvent.input(hostInput, { target: { value: '192.168.1.1' } });
  await tick();
  expect(screen.getByRole('button', { name: 'Add node' })).toBeEnabled();

  // Switch to dhcp_server: loopback target rejected, valid explicit IP accepted
  await fireEvent.change(modeSelect, { target: { value: 'dhcp_server' } });
  await tick();
  expect(screen.queryByLabelText('Device static IP / CIDR')).toBeNull();
  const targetInput = screen.getByLabelText('Device target IP') as HTMLInputElement;
  await fireEvent.input(targetInput, { target: { value: '127.0.0.1' } });
  await tick();
  expect(screen.getByRole('alert')).toBeVisible();
  expect(screen.getByRole('button', { name: 'Add node' })).toBeDisabled();

  await fireEvent.input(targetInput, { target: { value: '10.10.20.1' } });
  await tick();
  await fireEvent.click(screen.getByRole('button', { name: 'Add node' }));
  await tick();
  const submitted = JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null');
  expect(submitted.payload.extras).toMatchObject({
    mgmt_access: 'true',
    mgmt_mode: 'dhcp_server',
    mgmt_dhcp_target: '10.10.20.1',
  });

  // Docker node type hides Management mode even when Management access is enabled
  await fireEvent.click(screen.getByRole('button', { name: /docker/i }));
  await tick();
  await fireEvent.change(screen.getByLabelText('Management access'), { target: { value: 'true' } });
  await tick();
  expect(screen.queryByLabelText('Management mode')).toBeNull();
  expect(screen.queryByLabelText('Device static IP / CIDR')).toBeNull();
  expect(screen.queryByLabelText('Device target IP')).toBeNull();
});

it('loads and submits static OOB fields in edit mode without duplicating them in generic options', async () => {
  const qemuTemplate = makeTemplate();
  qemuTemplate.extras_schema = [
    { key: 'mgmt_access', label: 'Management access', type: 'select', default: 'false', options: [{ value: 'false' }, { value: 'true' }], stoppedOnly: true },
    { key: 'mgmt_nic_position', label: 'Management NIC position', type: 'select', default: 'last', options: [{ value: 'last' }, { value: 'first' }, { value: 'manual' }], stoppedOnly: true },
    { key: 'mgmt_nic_index', label: 'Management NIC index', type: 'number', default: 0, stoppedOnly: true },
    { key: 'mgmt_mode', label: 'Management mode', type: 'select', default: 'dhcp_client', options: [{ value: 'dhcp_client' }, { value: 'dhcp_server' }, { value: 'static' }], stoppedOnly: true },
    { key: 'mgmt_static_cidr', label: 'Device static IP / CIDR', type: 'text', default: '', stoppedOnly: true },
    { key: 'mgmt_host_ip', label: 'Host peer IP (optional)', type: 'text', default: '', stoppedOnly: true },
    { key: 'mgmt_dhcp_target', label: 'Device target IP', type: 'text', default: 'gateway', stoppedOnly: true },
  ];
  const node = makeNode({
    id: 42,
    type: 'qemu',
    extras: {
      mgmt_access: 'true',
      mgmt_nic_position: 'first',
      mgmt_mode: 'static',
      mgmt_static_cidr: '192.168.1.99/24',
      mgmt_host_ip: '192.168.1.1',
    },
  });

  render(NodeConfigModalHarness, {
    props: { open: true, mode: 'edit', catalog: makeCatalog(qemuTemplate), node },
  });
  await tick();

  expect(screen.getAllByLabelText('Management mode')).toHaveLength(1);
  expect(screen.getAllByLabelText('Device static IP / CIDR')).toHaveLength(1);
  expect(screen.getAllByLabelText('Host peer IP (optional)')).toHaveLength(1);
  expect((screen.getByLabelText('Device static IP / CIDR') as HTMLInputElement).value).toBe('192.168.1.99/24');
  expect((screen.getByLabelText('Host peer IP (optional)') as HTMLInputElement).value).toBe('192.168.1.1');

  await fireEvent.input(screen.getByLabelText('Device static IP / CIDR'), { target: { value: '192.168.2.99/24' } });
  await fireEvent.input(screen.getByLabelText('Host peer IP (optional)'), { target: { value: '192.168.2.1' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Save node' }));
  await tick();

  const submitted = JSON.parse(screen.getByTestId('submit-payload').textContent ?? 'null');
  expect(submitted.payload.extras).toMatchObject({
    mgmt_mode: 'static',
    mgmt_static_cidr: '192.168.2.99/24',
    mgmt_host_ip: '192.168.2.1',
  });
});
