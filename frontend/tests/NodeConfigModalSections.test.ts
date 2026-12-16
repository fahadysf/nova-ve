// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Collapsible sections of the node form (#721):
 *
 * 1. defaults — the sections an add or edit usually touches are open, the
 *    informational and specialist ones wait behind a header that says what
 *    they hold;
 * 2. a click toggles a section and its content really is hidden while closed;
 * 3. every open starts from the defaults again;
 * 4. a section that needs attention expands itself and stays marked.
 */

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const loadPlacementOptions = vi.fn();

vi.mock('$lib/services/cluster', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/cluster')>();
  return {
    ...actual,
    loadPlacementOptions: (...args: unknown[]) => loadPlacementOptions(...args),
    primeHostNames: vi.fn().mockResolvedValue(undefined),
  };
});

vi.mock('$lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/api')>();
  return { ...actual, apiGetData: vi.fn(), apiRequest: vi.fn() };
});

import NodeConfigModalHarness from './NodeConfigModalHarness.svelte';
import { ApiError, apiGetData, apiRequest } from '$lib/api';
import type {
  NodeCatalog,
  NodeCatalogExtraField,
  NodeCatalogTemplate,
  NodeData,
  PlacementOptions,
  TemplateCapabilities,
} from '$lib/types';

const SECTION = {
  general: 'node-config-section-general',
  console: 'node-config-section-console',
  iourc: 'node-config-section-iourc',
  resources: 'node-config-section-resources',
  disks: 'node-config-section-disks',
  advanced: 'node-config-section-advanced',
  options: 'node-config-section-options',
  details: 'node-config-section-details',
} as const;
type SectionKey = keyof typeof SECTION;

const QEMU_EXTRAS: NodeCatalogExtraField[] = [
  { key: 'qemu_nic', label: 'NIC model', type: 'select', default: 'virtio-net-pci', options: [{ value: 'virtio-net-pci' }] },
  { key: 'nested_virt', label: 'Nested virtualization', type: 'select', default: 'false', options: [{ value: 'false' }, { value: 'true' }] },
  { key: 'uuid', label: 'UUID', type: 'text', default: '' },
];
const CAPABILITIES: TemplateCapabilities = { hotplug: true, max_nics: 8, machine: 'q35' };

const IOURC_INSTALLED = {
  installed: true,
  directory: '/var/lib/nova-ve/iourc',
  path: '/var/lib/nova-ve/iourc/iourc',
  filename: 'iourc',
  size: 12,
  hostname: 'nova-host',
  fqdn: 'nova-host',
  ips: ['192.0.2.10'],
  host_id: '00000000',
};
const IOURC_MISSING = {
  ...IOURC_INSTALLED,
  installed: false,
  path: null,
  filename: null,
  size: null,
};

function makeTemplate(overrides: Partial<NodeCatalogTemplate> = {}): NodeCatalogTemplate {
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
    extras_schema: [...QEMU_EXTRAS],
    capabilities: CAPABILITIES,
    ...overrides,
  };
}

function makeIolTemplate(): NodeCatalogTemplate {
  return makeTemplate({
    key: 'iol',
    type: 'iol',
    name: 'Cisco IOL',
    description: 'IOL image',
    defaults: {
      type: 'iol', template: 'iol', image: 'i86bi_Linux.bin', icon_type: 'router', icon: 'Router.png',
      cpu: 1, ram: 512, ethernet: 4, console_type: 'telnet', delay: 0, cpulimit: 1,
    },
    images: [{ image: 'i86bi_Linux.bin' }],
    extras_schema: [],
  });
}

function makeDockerTemplate(): NodeCatalogTemplate {
  return makeTemplate({
    key: 'docker',
    type: 'docker',
    name: 'Docker',
    description: 'Docker container',
    defaults: {
      type: 'docker', template: 'docker', image: 'accetto/ubuntu-vnc-xfce-firefox-g3:latest',
      icon_type: 'server', icon: 'Server.png', cpu: 1, ram: 1024, ethernet: 1, console_type: 'vnc', delay: 0, cpulimit: 1,
    },
    images: [{ image: 'accetto/ubuntu-vnc-xfce-firefox-g3:latest', source: 'docker', vnc_port: 5901 }],
  });
}

function makeDynamipsTemplate(): NodeCatalogTemplate {
  const platform: NodeCatalogExtraField = {
    key: 'platform', label: 'Platform', type: 'select', default: 'c7200',
    options: [{ value: 'c7200' }],
  };
  const slot = (index: number, options: NodeCatalogExtraField['options']): NodeCatalogExtraField => ({
    key: `slot${index}`, label: `Slot ${index}`, type: 'select', default: options?.[0]?.value, options,
  });
  const schema = [
    platform,
    // The default slot 0 is empty: a c7200 then has no built-in I/O card.
    slot(0, [{ value: '', label: '(empty)', ethernetPorts: 0 }, { value: 'C7200-IO-FE', ethernetPorts: 1 }]),
    slot(1, [{ value: '', label: '(empty)', ethernetPorts: 0 }, { value: 'PA-FE-TX', ethernetPorts: 1 }]),
  ];
  return makeTemplate({
    key: 'c7200', type: 'dynamips', name: 'C7200', extras_schema: schema,
    defaults: {
      type: 'dynamips', template: 'c7200', image: 'c7200-image', icon_type: 'router', icon: 'Router.png',
      cpu: 1, ram: 256, ethernet: 3, console_type: 'telnet', delay: 0, cpulimit: 1,
    },
    images: [{ image: 'c7200-image' }],
  });
}

function makeCatalog(...templates: NodeCatalogTemplate[]): NodeCatalog {
  return {
    templates,
    icon_options: ['Router.png'],
    create_fields: [],
    edit_fields: [],
    runtime_editability: {
      always: ['name', 'icon', 'interface_naming_scheme'],
      stopped_only: ['image', 'cpu', 'ram', 'ethernet', 'console', 'second_console', 'delay', 'extras'],
      immutable: ['type', 'template'],
    },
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

function placementOptions(): PlacementOptions {
  return {
    hosts: [{ id: 'host-a', name: 'Host A', is_local: true, eligible: true }],
    cluster_enabled: true,
    limit: 3,
  };
}

function section(key: SectionKey): HTMLDetailsElement {
  return screen.getByTestId(SECTION[key]) as HTMLDetailsElement;
}

function headerText(key: SectionKey): string {
  return (section(key).querySelector('summary')?.textContent ?? '').replace(/\s+/g, ' ').trim();
}

function attentionMarker(key: SectionKey): HTMLElement | null {
  return within(section(key)).queryByRole('img', { name: 'Needs attention' });
}

/**
 * A click on the summary. jsdom runs the summary's activation behaviour for
 * a dispatched click and queues its `toggle` as a task, as a browser does.
 * The section cancels that behaviour and sets the state itself (#725), so
 * the element ends up following the state; the assertion pins that.
 */
async function clickHeader(key: SectionKey, open: boolean): Promise<void> {
  await fireEvent.click(section(key).querySelector('summary') as HTMLElement);
  expect(section(key).open).toBe(open);
}

function expectOpenState(expected: Record<SectionKey, boolean>): void {
  for (const [key, open] of Object.entries(expected) as Array<[SectionKey, boolean]>) {
    if (open) expect(section(key)).toHaveAttribute('open');
    else expect(section(key)).not.toHaveAttribute('open');
  }
}

function interfaceNamingInput(): HTMLInputElement {
  const input = screen
    .getAllByRole('textbox')
    .find((element) => (element as HTMLInputElement).placeholder.includes('mgmt0'));
  if (!input) throw new Error('Interface naming input not found');
  return input as HTMLInputElement;
}

async function resolvePlacementProbe(): Promise<void> {
  // Flush the form update that schedules the placement debounce before advancing it.
  await tick();
  await vi.advanceTimersByTimeAsync(300);
  await tick();
}

beforeEach(() => {
  loadPlacementOptions.mockReset();
  vi.mocked(apiGetData).mockReset();
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('node form sections (#721)', () => {
  it('opens the everyday sections and keeps the informational and specialist ones collapsed', async () => {
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) },
    });
    await tick();

    expectOpenState({
      general: true, console: true, resources: true,
      advanced: false, options: false, details: false,
    });
    // Everything an add usually touches is on screen without a click.
    expect(screen.getByLabelText('Template')).toBeVisible();
    expect(screen.getByLabelText('Name prefix')).toBeVisible();
    expect(screen.getByLabelText('Image')).toBeVisible();
    expect(screen.getByTestId('node-second-console')).toBeVisible();
    expect(screen.getByLabelText('CPU')).toBeVisible();
    expect(screen.getByLabelText('RAM (MB)')).toBeVisible();

    // The rest is one click away: present in the form, hidden from view.
    expect(interfaceNamingInput()).not.toBeVisible();
    expect(screen.getByLabelText('NIC model')).not.toBeVisible();
    expect(screen.getByTestId('capabilities-banner')).not.toBeVisible();
    expect(screen.getByText('Template summary')).not.toBeVisible();
    // The licence section only exists for IOL.
    expect(screen.queryByTestId(SECTION.iourc)).toBeNull();
  });

  it('names every section for what it holds and describes the collapsed ones', async () => {
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) },
    });
    await tick();

    expect(headerText('general')).toBe('General');
    expect(headerText('console')).toBe('Console access');
    expect(headerText('resources')).toBe('Resources');
    expect(headerText('advanced')).toBe('Advanced Delay, Interface naming, Canvas placement');
    expect(headerText('options')).toBe('QEMU options 3 settings');
    expect(headerText('details')).toBe('Details Template summary, Capabilities');

    // Each section holds its own fields.
    const consoleHeader = screen.getByText('Console', { exact: true }).closest('label')!.closest('details');
    const imageHeader = screen.getByLabelText('Image').closest('details');
    expect(consoleHeader).toBe(section('console'));
    expect(imageHeader).toBe(section('general'));
    expect(screen.getByLabelText('NIC model').closest('details')).toBe(section('options'));
    expect(screen.getByText('Template summary').closest('details')).toBe(section('details'));
  });

  it('describes the edit-mode sections, including the computed command', async () => {
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'edit', catalog: makeCatalog(makeTemplate()), node: makeNode() },
    });
    await tick();

    expectOpenState({ general: true, console: true, resources: true, advanced: false, options: false, details: false });
    expect(headerText('advanced')).toBe('Advanced Delay, Interface naming');
    expect(headerText('details')).toBe('Details Template summary, Capabilities, Computed command');
  });

  it('expands a collapsed section on click and collapses an open one', async () => {
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) },
    });
    await tick();

    await clickHeader('advanced', true);
    expect(section('advanced')).toHaveAttribute('open');
    expect(interfaceNamingInput()).toBeVisible();

    await clickHeader('advanced', false);
    expect(section('advanced')).not.toHaveAttribute('open');
    expect(interfaceNamingInput()).not.toBeVisible();

    await clickHeader('resources', false);
    expect(section('resources')).not.toHaveAttribute('open');
    expect(screen.getByLabelText('CPU')).not.toBeVisible();
  });

  it('starts every open from the defaults again', async () => {
    const { rerender } = render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) },
    });
    await tick();

    await clickHeader('options', true);
    await clickHeader('resources', false);
    expectOpenState({ options: true, resources: false });

    await rerender({ open: false });
    await rerender({ open: true });
    await tick();

    expectOpenState({ options: false, resources: true });
  });

  it('expands Advanced when a typed scheme turns invalid on another node type', async () => {
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate(), makeDockerTemplate()) },
    });
    await tick();

    await clickHeader('advanced', true);
    await fireEvent.input(interfaceNamingInput(), { target: { value: 'mgmt0,Gi{port}' } });
    await clickHeader('advanced', false);
    expect(section('advanced')).not.toHaveAttribute('open');

    // Docker only knows eth{n}, so the scheme left in place is now refused.
    await fireEvent.click(screen.getByRole('button', { name: 'Docker' }));
    await tick();

    expect(section('advanced')).toHaveAttribute('open');
    expect(interfaceNamingInput()).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByRole('button', { name: 'Add node' })).toBeDisabled();
    expect(attentionMarker('advanced')).not.toBeNull();
  });

  it('hides the sections for a multi-node template and brings them back as they were', async () => {
    const pair = {
      key: 'paired', name: 'Paired fixture', vendor: 'fixture', child_count: 1, link_count: 0,
      children: [{ id: 'first', kind: 'qemu', name: 'Guest', image: 'vyos-1.4', cpu: 1, ram: 1024, ethernet: 4 }],
      links: [],
    };
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog: { ...makeCatalog(makeTemplate()), paired_templates: [pair] } },
    });
    await tick();
    await clickHeader('options', true);

    const picker = screen.getByRole('option', { name: /Paired fixture/ }).closest('select')!;
    await fireEvent.change(picker, { target: { value: 'paired' } });
    for (const key of Object.keys(SECTION) as SectionKey[]) {
      expect(screen.queryByTestId(SECTION[key])).toBeNull();
    }

    await fireEvent.change(picker, { target: { value: '' } });
    expectOpenState({ general: true, console: true, resources: true, options: true, advanced: false, details: false });
  });

  it('expands Advanced by itself when the stored interface naming no longer validates, and marks it', async () => {
    // A placeholder on an entry that is not the last one is refused.
    const node = makeNode({ interface_naming_scheme: 'mgmt{n},Gi{port}' });
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'edit', catalog: makeCatalog(makeTemplate()), node },
    });
    await tick();

    expect(section('advanced')).toHaveAttribute('open');
    expect(interfaceNamingInput()).toHaveAttribute('aria-invalid', 'true');
    expect(attentionMarker('advanced')).not.toBeNull();

    // Collapsed again, the marker still points at the blocked field.
    await clickHeader('advanced', false);
    expect(section('advanced')).not.toHaveAttribute('open');
    expect(attentionMarker('advanced')).not.toBeNull();

    // Fixing the scheme clears the marker.
    await fireEvent.input(interfaceNamingInput(), { target: { value: 'mgmt0,Gi{port}' } });
    await tick();
    expect(attentionMarker('advanced')).toBeNull();
  });

  it('expands Advanced when the placement lookup fails, so the blocked Add button has a visible cause', async () => {
    loadPlacementOptions.mockRejectedValue(new ApiError('backend down', { statusCode: 502 }));
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) },
    });

    expect(section('advanced')).not.toHaveAttribute('open');
    await resolvePlacementProbe();

    expect(screen.getByRole('button', { name: 'Add node' })).toBeDisabled();
    expect(section('advanced')).toHaveAttribute('open');
    expect(screen.getByTestId('node-config-placement-error')).toBeVisible();
    expect(attentionMarker('advanced')).not.toBeNull();

    // A recovered lookup leaves the section open, without the marker.
    loadPlacementOptions.mockResolvedValue(placementOptions());
    await fireEvent.click(screen.getByTestId('node-config-placement-retry'));
    await tick();
    expect(screen.queryByTestId('node-config-placement-error')).toBeNull();
    expect(section('advanced')).toHaveAttribute('open');
    expect(attentionMarker('advanced')).toBeNull();
  });

  it('keeps a section open that was clicked just before the placement lookup fails (#725)', async () => {
    loadPlacementOptions.mockRejectedValue(new ApiError('backend down', { statusCode: 502 }));
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) },
    });
    await tick();

    // The failed lookup lands right after the click. Until #725 a click
    // reached the state only with its toggle event, a later task, and the
    // lookup's flush closed the section again.
    await fireEvent.click(section('details').querySelector('summary') as HTMLElement);
    expect(section('details')).toHaveAttribute('open');

    await resolvePlacementProbe();

    expect(section('advanced')).toHaveAttribute('open');
    expect(section('details')).toHaveAttribute('open');
  });

  it('does not open Advanced for a placement lookup that only says there is no cluster', async () => {
    loadPlacementOptions.mockRejectedValue(new ApiError('No cluster controller', { statusCode: 404 }));
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()) },
    });
    await resolvePlacementProbe();

    expectOpenState({ advanced: false });
    expect(screen.queryByTestId('node-config-placement-error')).toBeNull();
  });

  it('names the options section after the node type and marks it when a Dynamips router lacks an I/O card', async () => {
    render(NodeConfigModalHarness, {
      props: { open: true, mode: 'create', catalog: makeCatalog(makeDynamipsTemplate()) },
    });
    await tick();

    expect(headerText('options')).toBe('Dynamips options 3 settings');
    expect(section('options')).not.toHaveAttribute('open');
    expect(attentionMarker('options')).not.toBeNull();
    expect(screen.getByText('Slot 0 is empty. This router has no built-in I/O card.')).toBeVisible();

    // Fitting the I/O card clears the marker.
    await fireEvent.change(screen.getByLabelText('Slot 0'), { target: { value: 'C7200-IO-FE' } });
    await tick();
    expect(attentionMarker('options')).toBeNull();
  });

  describe('IOURC licence section', () => {
    it('stays collapsed with an "installed" hint while the licence is in place', async () => {
      vi.mocked(apiGetData).mockResolvedValue(IOURC_INSTALLED);
      render(NodeConfigModalHarness, {
        props: { open: true, mode: 'create', catalog: makeCatalog(makeIolTemplate()) },
      });

      expect(await screen.findByText('Installed')).not.toBeVisible();
      expect(section('iourc')).not.toHaveAttribute('open');
      expect(headerText('iourc')).toBe('IOURC license installed');
      expect(attentionMarker('iourc')).toBeNull();
    });

    it('expands by itself and is marked while the licence is missing', async () => {
      vi.mocked(apiGetData).mockResolvedValue(IOURC_MISSING);
      render(NodeConfigModalHarness, {
        props: { open: true, mode: 'create', catalog: makeCatalog(makeIolTemplate()) },
      });

      expect(await screen.findByText('Not available')).toBeVisible();
      expect(section('iourc')).toHaveAttribute('open');
      expect(screen.getByRole('button', { name: 'Upload IOURC' })).toBeVisible();
      expect(headerText('iourc')).toBe('IOURC license not installed');

      await clickHeader('iourc', false);
      expect(section('iourc')).not.toHaveAttribute('open');
      expect(attentionMarker('iourc')).not.toBeNull();
    });

    it('ignores a reply that lands after the operator moved off IOL', async () => {
      let reply: (value: unknown) => void = () => {};
      vi.mocked(apiGetData)
        .mockReturnValueOnce(new Promise((resolve) => { reply = resolve; }) as never)
        .mockResolvedValue(IOURC_INSTALLED);
      render(NodeConfigModalHarness, {
        props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate(), makeIolTemplate()) },
      });
      await tick();
      expect(screen.queryByTestId(SECTION.iourc)).toBeNull();

      await fireEvent.click(screen.getByRole('button', { name: 'IOL' }));
      await tick();
      await fireEvent.click(screen.getByRole('button', { name: 'QEMU' }));
      await tick();
      expect(screen.queryByTestId(SECTION.iourc)).toBeNull();

      // The missing-licence reply arrives now; it belongs to a form that is gone.
      reply(IOURC_MISSING);
      await tick();

      await fireEvent.click(screen.getByRole('button', { name: 'IOL' }));
      expect(await screen.findByText('Installed')).not.toBeVisible();
      expect(section('iourc')).not.toHaveAttribute('open');
      expect(headerText('iourc')).toBe('IOURC license installed');
    });

    it('is marked but stays collapsed when the licence status cannot be read', async () => {
      vi.mocked(apiGetData).mockRejectedValue(new Error('offline'));
      render(NodeConfigModalHarness, {
        props: { open: true, mode: 'create', catalog: makeCatalog(makeIolTemplate()) },
      });

      expect(await screen.findByText('IOURC status unavailable.')).not.toBeVisible();
      expect(section('iourc')).not.toHaveAttribute('open');
      expect(headerText('iourc')).toBe('IOURC license status unavailable');
      expect(attentionMarker('iourc')).not.toBeNull();
    });
  });

  describe('Disks section (#701)', () => {
    const DISKS_URL = '/labs/folder/demo.json/nodes/7/disks';
    const MANAGED_INVENTORY = {
      layout: 'managed',
      mode: 'multi',
      host: 'local',
      attached: [
        { id: 'a'.repeat(32), bus: 'virtio', slot: 0, slot_name: 'virtioa', boot: true, backing: 'qemu/vyos-1.4/hda.qcow2', size_mib: 8192 },
      ],
      detached: [{ id: 'c'.repeat(32), backing: null, size_mib: 2048 }],
      orphans: [],
    };

    beforeEach(() => {
      vi.mocked(apiRequest).mockReset();
    });

    afterEach(() => {
      vi.mocked(apiRequest).mockReset();
    });

    it('sits collapsed after Resources for an editable QEMU node and loads its inventory on open', async () => {
      vi.mocked(apiRequest).mockResolvedValue({
        code: 200, status: 'success', message: 'Node disks listed.', data: MANAGED_INVENTORY,
      });
      render(NodeConfigModalHarness, {
        props: { open: true, mode: 'edit', catalog: makeCatalog(makeTemplate()), node: makeNode(), labPath: 'folder/demo.json' },
      });
      await tick();

      // Between Resources and Advanced; collapsed like the other
      // specialist sections, with the live inventory as its hint.
      expect(section('disks').previousElementSibling).toBe(section('resources'));
      expect(section('resources').nextElementSibling).toBe(section('disks'));
      expect(section('disks')).not.toHaveAttribute('open');
      // A collapsed <details> keeps its content, so the disks load without
      // a click — the section is ready the moment it is opened.
      expect(apiRequest).toHaveBeenCalledWith(DISKS_URL, expect.objectContaining({ suppressToast: true }));
      await waitFor(() => expect(headerText('disks')).toBe('Disks 1 attached, 1 detached'));

      await clickHeader('disks', true);
      expect(screen.getByTestId('node-disk-row-virtioa')).toBeVisible();
      expect(screen.getByTestId('node-detached-row-cccccccc')).toBeVisible();
    });

    it('is absent in create mode, for non-QEMU nodes, and without a lab path', async () => {
      const first = render(NodeConfigModalHarness, {
        props: { open: true, mode: 'create', catalog: makeCatalog(makeTemplate()), labPath: 'folder/demo.json' },
      });
      await tick();
      expect(screen.queryByTestId(SECTION.disks)).toBeNull();
      expect(apiRequest).not.toHaveBeenCalledWith(DISKS_URL, expect.anything());
      first.unmount();

      const second = render(NodeConfigModalHarness, {
        props: {
          open: true, mode: 'edit',
          catalog: makeCatalog(makeTemplate(), makeDockerTemplate()),
          node: makeNode({ type: 'docker', template: 'docker', image: 'accetto/ubuntu-vnc-xfce-firefox-g3:latest' }),
          labPath: 'folder/demo.json',
        },
      });
      await tick();
      expect(screen.queryByTestId(SECTION.disks)).toBeNull();
      second.unmount();

      const third = render(NodeConfigModalHarness, {
        props: { open: true, mode: 'edit', catalog: makeCatalog(makeTemplate()), node: makeNode() },
      });
      await tick();
      expect(screen.queryByTestId(SECTION.disks)).toBeNull();
      third.unmount();
    });

    it('stays for a running node but keeps the panel read-only', async () => {
      vi.mocked(apiRequest).mockResolvedValue({
        code: 200, status: 'success', message: 'Node disks listed.', data: MANAGED_INVENTORY,
      });
      render(NodeConfigModalHarness, {
        props: { open: true, mode: 'edit', catalog: makeCatalog(makeTemplate()), node: makeNode({ status: 2 }), labPath: 'folder/demo.json' },
      });
      await tick();

      await clickHeader('disks', true);
      expect(screen.getByTestId('node-disks-running-hint')).toBeVisible();
      expect(screen.getByTestId('node-disk-row-virtioa')).toBeVisible();
      expect(screen.queryByTestId('node-disk-virtioa-move')).toBeNull();
      expect(screen.queryByTestId('node-disks-add')).toBeNull();
    });

    it('is marked with an unavailable hint when the inventory cannot be read', async () => {
      vi.mocked(apiRequest).mockRejectedValue(new Error('offline'));
      render(NodeConfigModalHarness, {
        props: { open: true, mode: 'edit', catalog: makeCatalog(makeTemplate()), node: makeNode(), labPath: 'folder/demo.json' },
      });

      await waitFor(() => {
        expect(headerText('disks')).toBe('Disks unavailable');
        expect(attentionMarker('disks')).not.toBeNull();
      });
    });
  });
});
