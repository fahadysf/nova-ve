// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Link inspector (#473): merged pair and shared spoke edges, direction to
 * receiving-TAP mapping, asymmetric prefill with explicit overwrite, the
 * revision conflict → Reload and review path, unsupported endpoints with
 * Appearance still usable, read-only state, carrier confirmation, capture
 * endpoint choice and labels, Escape and focus return.
 */

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
import LinkInspector from '$lib/components/canvas/LinkInspector.svelte';
import { labState } from '$lib/stores/labState';
import { applySavedLinkAppearance } from '$lib/services/canvasHistoryWire';
import { resetCaptureSession } from '$lib/services/captureSession';
import { PCAP_MEDIA_TYPE } from '$lib/services/interfaceCapture';
import type { LinkRuntimeResult, LinkRuntimeSettings } from '$lib/services/linkRuntime';
import type { LabMeta, Link, LinkAdvancedImpairment, LinkControl, NetworkData, NodeData } from '$lib/types';

function node(id: number, name: string, status: 0 | 2 = 2): NodeData {
  return {
    id, name, type: 'qemu', template: 'vyos', image: 'vyos', console: 'telnet', status,
    delay: 0, cpu: 1, ram: 1024, ethernet: 2, left: 0, top: 0, icon: 'Router.png',
    interfaces: [
      { index: 0, name: 'eth0', network_id: 0, planned_mac: null },
      { index: 1, name: 'eth1', network_id: 0, planned_mac: null },
    ],
  } as NodeData;
}

const NETWORKS: Record<string, NetworkData> = {
  '10': { id: 10, name: 'p2p', type: 'linux_bridge', left: 0, top: 0, icon: '', visibility: false, implicit: true } as NetworkData,
  '20': { id: 20, name: 'LAN', type: 'linux_bridge', left: 0, top: 0, icon: '', visibility: true } as NetworkData,
};

const ZERO: LinkControl = { up: true, delay_ms: 0, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 };
const ADVANCED: LinkAdvancedImpairment = {
  version: 1, jitter_distribution: 'default', jitter_correlation_pct: 0, loss_correlation_pct: 0,
  burst_loss: null, duplicate_pct: 0, corrupt_pct: 0, reorder_pct: 0, queue_limit_packets: 0,
};

function seed(controls: { a?: LinkControl; b?: LinkControl } = {}, nodeStatus: 0 | 2 = 2) {
  const links: Link[] = [
    { id: 'lnk_a', from: { node_id: 1, interface_index: 0 }, to: { network_id: 10 }, label: 'core', color: '', style_override: null, control: controls.a },
    { id: 'lnk_b', from: { node_id: 2, interface_index: 1 }, to: { network_id: 10 }, label: 'core', color: '', style_override: null, control: controls.b },
    { id: 'lnk_s', from: { node_id: 1, interface_index: 1 }, to: { network_id: 20 }, label: '', color: '', style_override: null },
  ];
  labState.reset();
  labState.setLabId('demo.json');
  labState.applySnapshot({
    meta: { id: 'demo-lab-id', revision: 7 } as LabMeta,
    nodes: { '1': node(1, 'R1', nodeStatus), '2': node(2, 'R2', nodeStatus) },
    networks: NETWORKS,
    topology: [],
    links,
    defaults: { link_style: 'orthogonal' },
  });
  labState.setRevision(7);
}

const PAIR_EDGE = {
  id: 'pair:net10',
  data: {
    label: 'core', color: '', style_override: null, default_style: 'orthogonal',
    endpoints: [
      { link_id: 'lnk_a', node_id: 1, interface_index: 0, network_id: 10 },
      { link_id: 'lnk_b', node_id: 2, interface_index: 1, network_id: 10 },
    ],
  },
};
const SPOKE_EDGE = {
  id: 'link:lnk_s',
  data: { label: '', color: '', style_override: null, endpoints: [{ link_id: 'lnk_s', node_id: 1, interface_index: 1, network_id: 20 }] },
};

const IFACES: Record<string, [number, number]> = { lnk_a: [1, 0], lnk_b: [2, 1], lnk_s: [1, 1] };

function report(linkId: string, desired: Partial<LinkRuntimeSettings> = {}, overrides: Partial<LinkRuntimeResult> = {}): LinkRuntimeResult {
  const [nodeId, index] = IFACES[linkId];
  return {
    lab: '/demo.json', link_id: linkId,
    interface: { node_id: nodeId, interface_index: index, name: `eth${index}`, node_type: 'qemu' },
    network_id: 10, mode: 'read', revision: 7, changed: false, supported: true, reasons: [],
    advanced_impairment_supported: true,
    previous: null, desired: { ...ZERO, ...desired }, outcome: 'observed', verification: 'verified',
    observed: { node_state: 'running' }, notes: [],
    ...overrides,
  };
}

type Handler = (url: string, init: RequestInit) => Response | Promise<Response>;

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

/** Route fetches: GET runtime per link, POST link-runtime, capture. */
function stubApi(options: {
  read?: (linkId: string) => LinkRuntimeResult;
  apply?: Handler;
  capture?: Handler;
} = {}) {
  const calls: Array<{ url: string; method: string; body: unknown }> = [];
  const fetchMock = vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET';
    calls.push({ url, method, body: init.body ? JSON.parse(String(init.body)) : null });
    const runtime = /\/links\/([^/]+)\/runtime$/.exec(url);
    if (runtime && method === 'GET') {
      const linkId = decodeURIComponent(runtime[1]);
      return json({ code: 200, status: 'success', message: 'ok', data: (options.read ?? ((id) => report(id)))(linkId) });
    }
    if (url.endsWith('/link-runtime') && options.apply) return options.apply(url, init);
    if (url.includes('/capture') && options.capture) return options.capture(url, init);
    return json({ code: 500, status: 'fail', message: `unexpected ${method} ${url}` }, 500);
  });
  vi.stubGlobal('fetch', fetchMock);
  return { fetchMock, calls };
}

function applySuccess(results: (body: { targets: Array<Record<string, unknown>> }) => LinkRuntimeResult[], status = 'success'): Handler {
  return (_url, init) => {
    const body = JSON.parse(String(init.body));
    return json({
      code: 200, status, message: 'Settings applied.',
      data: { lab: '/demo.json', mode: 'apply', revision: 8, changed: true, results: results(body) },
    });
  };
}

function renderInspector(props: Record<string, unknown> = {}) {
  return render(LinkInspector, { props: {
    labPath: 'demo.json', edge: PAIR_EDGE, onSaveAppearance: savedAppearance, ...props,
  } });
}

async function savedAppearance(): Promise<number> {
  labState.setRevision(8);
  return 8;
}

const byTestId = (id: string) => screen.getByTestId(id);
const queryTestId = (id: string) => screen.queryByTestId(id);

async function setField(field: string, value: string) {
  await fireEvent.input(byTestId(`link-field-${field}`), { target: { value } });
}

beforeEach(() => {
  resetCaptureSession();
  seed();
});

afterEach(async () => {
  await new Promise((resolve) => setTimeout(resolve, 5));
  cleanup();
  resetCaptureSession();
  labState.reset();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('LinkInspector — merged point-to-point edge', () => {
  it('names both devices and interfaces and maps directions to the receiving TAP', async () => {
    const { calls } = stubApi({
      apply: applySuccess((body) => body.targets.map((target) =>
        report(String(target.link_id), { delay_ms: 25 }, { mode: 'apply', outcome: 'completed', revision: 8 }))),
    });
    renderInspector();

    expect(byTestId('link-inspector-heading').textContent?.trim()).toBe('R1 eth0 ↔ R2 eth1');
    expect(byTestId('link-direction-forward').closest('label')?.textContent).toContain('R1 eth0 → R2 eth1');
    expect(byTestId('link-direction-reverse').closest('label')?.textContent).toContain('R2 eth1 → R1 eth0');
    expect(byTestId('link-direction-both').closest('label')?.textContent).toContain('Both directions');
    expect((byTestId('link-direction-forward') as HTMLInputElement).checked).toBe(true);

    await waitFor(() => expect(screen.getAllByTestId('link-status-chip')).toHaveLength(2));
    expect(screen.getAllByTestId('link-status-chip').map((chip) => chip.textContent)).toEqual(['Applied', 'Applied']);
    expect(calls.filter((call) => call.method === 'GET').map((call) => call.url).sort()).toEqual([
      '/api/labs/demo.json/links/lnk_a/runtime',
      '/api/labs/demo.json/links/lnk_b/runtime',
    ]);

    expect(byTestId('link-carrier-target').textContent).toContain('R2 eth1');
    await setField('delay_ms', '25');
    await fireEvent.click(byTestId('link-apply'));

    await waitFor(() => expect(byTestId('link-behavior-banner').dataset.tone).toBe('success'));
    const post = calls.find((call) => call.method === 'POST')!;
    expect(post.url).toBe('/api/labs/demo.json/link-runtime');
    expect(post.body).toEqual({
      expected_revision: 7,
      mode: 'apply',
      targets: [{
        link_id: 'lnk_b', interface: { node_id: 2, interface_index: 1 },
        delay_ms: 25, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0,
      }],
    });
    // The post-write revision and the saved control land in the lab state.
    expect(get(labState).revision).toBe(8);
    expect(get(labState).links.find((link) => link.id === 'lnk_b')?.control?.delay_ms).toBe(25);
    expect(get(labState).links.find((link) => link.id === 'lnk_a')?.control).toBeUndefined();
    expect(byTestId('link-inspector-live').textContent).toContain('R2 eth1: Applied');
  });

  it('the reverse direction targets A, and a stopped node reads Saved for next start', async () => {
    seed({}, 0);
    const { calls } = stubApi({
      read: (id) => report(id, {}, { verification: 'pending', observed: { node_state: 'stopped' } }),
      apply: applySuccess((body) => body.targets.map((target) =>
        report(String(target.link_id), {}, { mode: 'apply', outcome: 'pending', verification: 'pending', revision: 8 }))),
    });
    renderInspector();
    await fireEvent.change(byTestId('link-direction-reverse'));
    expect(byTestId('link-carrier-target').textContent).toContain('R1 eth0');
    await fireEvent.click(byTestId('link-reset'));
    await waitFor(() => expect(calls.some((call) => call.method === 'POST')).toBe(true));
    const post = calls.find((call) => call.method === 'POST')!;
    expect((post.body as { targets: Array<Record<string, unknown>> }).targets).toEqual([{
      link_id: 'lnk_a', interface: { node_id: 1, interface_index: 0 },
      reset_impairment: true,
    }]);
    await waitFor(() => {
      const row = byTestId('link-endpoint-status-lnk_a');
      expect(within(row).getByTestId('link-status-chip').textContent).toBe('Saved for next start');
    });
  });

  it('validates jitter against delay before sending anything', async () => {
    const { calls } = stubApi();
    renderInspector();
    await setField('delay_ms', '10');
    await setField('jitter_ms', '20');
    await fireEvent.click(byTestId('link-apply'));
    expect(byTestId('link-field-error-jitter_ms').textContent).toBe('Jitter cannot exceed the delay (10 ms).');
    expect(byTestId('link-field-jitter_ms').getAttribute('aria-invalid')).toBe('true');
    expect(calls.some((call) => call.method === 'POST')).toBe(false);
    expect(byTestId('link-inspector-live').textContent).toBe('Fix the highlighted link behavior fields before applying.');
  });

  it('shows defaults and bounds beside the fields, with zero bandwidth unlimited', () => {
    stubApi();
    renderInspector();
    const panel = byTestId('link-inspector-behavior');
    expect(panel.textContent).toContain('Delay (ms)');
    expect(panel.textContent).toContain('Default 0 · 0–10,000 ms');
    expect(panel.textContent).toContain('0–1,000 ms, at most the delay');
    expect(panel.textContent).toContain('Default 0 = unlimited · 0–10,000,000 kbit/s');
    expect(panel.textContent).toContain('Default 0 · 0–100 %');
  });
});

describe('LinkInspector — asymmetric profiles', () => {
  it('shows both saved values and requires an explicit overwrite for Both directions', async () => {
    seed({ b: { ...ZERO, delay_ms: 100 } });
    const { calls } = stubApi({
      read: (id) => report(id, id === 'lnk_b' ? { delay_ms: 100 } : {}),
      apply: applySuccess((body) => body.targets.map((target) =>
        report(String(target.link_id), { delay_ms: 30 }, { mode: 'apply', outcome: 'completed', revision: 8 }))),
    });
    renderInspector();
    // The forward direction is prefilled from B's record.
    await waitFor(() => expect((byTestId('link-field-delay_ms') as HTMLInputElement).value).toBe('100'));
    expect(queryTestId('link-asymmetric')).toBeNull();

    await fireEvent.change(byTestId('link-direction-both'));
    expect(byTestId('link-asymmetric-forward').textContent).toContain('R1 eth0 → R2 eth1: 100 ms delay');
    expect(byTestId('link-asymmetric-reverse').textContent).toContain('R2 eth1 → R1 eth0: no impairment');
    expect((byTestId('link-apply') as HTMLButtonElement).disabled).toBe(true);

    await setField('delay_ms', '30');
    await fireEvent.click(byTestId('link-overwrite-both'));
    expect((byTestId('link-apply') as HTMLButtonElement).disabled).toBe(false);
    await fireEvent.click(byTestId('link-apply'));

    await waitFor(() => expect(calls.some((call) => call.method === 'POST')).toBe(true));
    const targets = (calls.find((call) => call.method === 'POST')!.body as { targets: Array<{ link_id: string; delay_ms: number }> }).targets;
    expect(targets.map((target) => [target.link_id, target.delay_ms])).toEqual([['lnk_a', 30], ['lnk_b', 30]]);
    await waitFor(() => expect(queryTestId('link-asymmetric')).toBeNull());
  });
});

describe('LinkInspector — advanced impairment', () => {
  async function openAdvanced() {
    const disclosure = byTestId('link-advanced-impairment') as HTMLDetailsElement;
    await fireEvent.click(disclosure.querySelector('summary')!);
    await waitFor(() => expect(disclosure.open).toBe(true));
    return disclosure;
  }

  it('keeps the existing advanced profile of each direction when editing both basic profiles', async () => {
    const advancedFor = (id: string) => ({ ...ADVANCED, duplicate_pct: id === 'lnk_a' ? 3 : 7 });
    const { calls } = stubApi({
      read: (id) => report(id, { advanced: advancedFor(id) }),
      apply: applySuccess(({ targets }) => targets.map((target) => {
        const id = String(target.link_id);
        return report(id, { delay_ms: 20, advanced: advancedFor(id) }, { mode: 'apply', revision: 8 });
      })),
    });
    renderInspector();
    await waitFor(() => expect(byTestId('link-endpoint-status-lnk_b').textContent).toContain('7% duplication'));
    await fireEvent.change(byTestId('link-direction-both'));
    expect(byTestId('link-asymmetric').textContent).toContain('different saved profiles');
    expect(queryTestId('link-overwrite-both')).toBeNull();
    await setField('delay_ms', '20');
    await fireEvent.click(byTestId('link-apply'));
    const post = calls.find((call) => call.method === 'POST');
    expect(post?.body).toMatchObject({
      targets: [{ link_id: 'lnk_a', delay_ms: 20 }, { link_id: 'lnk_b', delay_ms: 20 }],
    });
    for (const target of (post?.body as { targets: Record<string, unknown>[] }).targets) {
      expect(target).not.toHaveProperty('advanced');
    }
    await waitFor(() => expect(get(labState).links[1].control?.advanced?.duplicate_pct).toBe(7));
    expect(get(labState).links[0].control?.advanced?.duplicate_pct).toBe(3);
  });

  it('keeps asymmetric basic settings when applying advanced options to both directions', async () => {
    const delay = (id: string) => id === 'lnk_a' ? 50 : 90;
    const { calls } = stubApi({
      read: (id) => report(id, { delay_ms: delay(id) }),
      apply: applySuccess(({ targets }) => targets.map((target) => {
        const id = String(target.link_id);
        return report(id, { delay_ms: delay(id), advanced: { ...ADVANCED, corrupt_pct: 1.25 } });
      })),
    });
    renderInspector();
    await openAdvanced();
    await fireEvent.change(byTestId('link-direction-both'));
    await waitFor(() => expect(byTestId('link-overwrite-both')).toBeTruthy());
    await fireEvent.input(byTestId('link-advanced-corrupt_pct'), { target: { value: '1.25' } });
    expect(queryTestId('link-overwrite-both')).toBeNull();
    await fireEvent.click(byTestId('link-apply'));
    const { targets } = calls.find((call) => call.method === 'POST')!.body as {
      targets: Array<Record<string, unknown>>;
    };
    expect(targets.map((target) => target.link_id)).toEqual(['lnk_a', 'lnk_b']);
    for (const target of targets) {
      expect(Object.keys(target).sort()).toEqual(['advanced', 'interface', 'link_id']);
      expect(target.advanced).toEqual({ ...ADVANCED, corrupt_pct: 1.25 });
    }
    await waitFor(() => expect(get(labState).links[1].control?.delay_ms).toBe(90));
    expect(get(labState).links[0].control?.delay_ms).toBe(50);
  });

  it('keeps a draft on its original direction until explicitly discarded', async () => {
    const reverse = { ...ADVANCED, corrupt_pct: 8, queue_limit_packets: 400 };
    const forward = { ...ADVANCED, duplicate_pct: 1, queue_limit_packets: 150 };
    const { calls } = stubApi({
      read: (id) => report(id, { advanced: id === 'lnk_a' ? reverse : forward }),
      apply: applySuccess(() => [report('lnk_a', { advanced: { ...reverse, duplicate_pct: 5 } })]),
    });
    const onClose = vi.fn();
    renderInspector({ onClose });
    await openAdvanced();
    const duplicate = byTestId('link-advanced-duplicate_pct') as HTMLInputElement;
    await waitFor(() => expect(duplicate.value).toBe('1'));
    await fireEvent.input(duplicate, { target: { value: '12' } });

    await fireEvent.click(byTestId('link-direction-reverse'));
    const keep = within(byTestId('link-direction-confirm')).getByRole('button', { name: 'Keep editing' });
    expect(document.activeElement).toBe(keep);
    expect(byTestId('link-direction-forward')).toHaveProperty('checked', true);
    expect(duplicate.value).toBe('12');
    await fireEvent.keyDown(keep, { key: 'Escape' });
    expect(onClose).not.toHaveBeenCalled();
    expect(queryTestId('link-direction-confirm')).toBeNull();
    expect(duplicate.value).toBe('12');

    await fireEvent.click(byTestId('link-direction-reverse'));
    await fireEvent.click(within(byTestId('link-direction-confirm')).getByRole('button', { name: 'Discard and switch' }));
    expect(byTestId('link-direction-reverse')).toHaveProperty('checked', true);
    expect(duplicate.value).toBe('0');
    expect(byTestId('link-advanced-corrupt_pct')).toHaveProperty('value', '8');
    expect(byTestId('link-advanced-queue_limit_packets')).toHaveProperty('value', '400');

    await fireEvent.input(duplicate, { target: { value: '5' } });
    await fireEvent.click(byTestId('link-apply'));
    expect(calls.find((call) => call.method === 'POST')?.body).toMatchObject({
      targets: [{ link_id: 'lnk_a', advanced: { ...reverse, duplicate_pct: 5 } }],
    });
  });

  it('validates jitter, reordering and loss dependencies and sends a typed burst profile', async () => {
    const { calls } = stubApi({
      read: (id) => report(id, { loss_pct: 3 }),
      apply: applySuccess(({ targets }) => targets.map((target) =>
        report(String(target.link_id), { ...target }, { mode: 'apply', revision: 8 }))),
    });
    renderInspector();
    const disclosure = await openAdvanced();
    const distribution = byTestId('link-advanced-jitter_distribution');
    await waitFor(() => expect(distribution.matches(':disabled')).toBe(false));
    await fireEvent.change(distribution, { target: { value: 'normal' } });
    await fireEvent.input(byTestId('link-advanced-reorder_pct'), { target: { value: '3.25' } });
    await fireEvent.click(byTestId('link-apply'));
    expect(calls.some((call) => call.method === 'POST')).toBe(false);
    expect(disclosure.textContent).toContain('Set Jitter above 0 ms');
    expect(disclosure.textContent).toContain('Set Delay above 0 ms');

    await setField('delay_ms', '20');
    await setField('jitter_ms', '5');
    await fireEvent.change(byTestId('link-advanced-loss_model'), { target: { value: 'burst' } });
    expect(disclosure.textContent).toContain('The basic Loss value is saved for Random mode.');
    await fireEvent.input(byTestId('link-advanced-exit_pct'), { target: { value: '0' } });
    await fireEvent.click(byTestId('link-apply'));
    expect(calls.some((call) => call.method === 'POST')).toBe(false);
    expect(byTestId('link-advanced-exit_pct').getAttribute('aria-invalid')).toBe('true');

    await fireEvent.input(byTestId('link-advanced-exit_pct'), { target: { value: '20' } });
    await fireEvent.click(byTestId('link-apply'));
    expect(calls.find((call) => call.method === 'POST')?.body).toMatchObject({
      targets: [{
        link_id: 'lnk_b', loss_pct: 3, delay_ms: 20, jitter_ms: 5,
        advanced: {
          ...ADVANCED, jitter_distribution: 'normal', reorder_pct: 3.25,
          burst_loss: { enter_pct: 1, exit_pct: 20, bad_loss_pct: 100, good_loss_pct: 0 },
        },
      }],
    });
  });

  it('resets advanced drafts and saved impairment with an explicit reset', async () => {
    const { calls } = stubApi({
      read: (id) => report(id, { advanced: { ...ADVANCED, queue_limit_packets: 500 } }),
      apply: applySuccess(() => [report('lnk_b', {}, { mode: 'apply', revision: 8 })]),
    });
    renderInspector();
    await openAdvanced();
    const queue = byTestId('link-advanced-queue_limit_packets') as HTMLInputElement;
    await waitFor(() => expect(queue.value).toBe('500'));
    await fireEvent.input(queue, { target: { value: '420' } });
    await fireEvent.click(byTestId('link-reset'));
    expect(calls.find((call) => call.method === 'POST')?.body).toMatchObject({
      targets: [{ link_id: 'lnk_b', interface: { node_id: 2, interface_index: 1 }, reset_impairment: true }],
    });
    await waitFor(() => expect(queue.value).toBe('0'));
  });

  it('explains why advanced options are unavailable while basic edits still work', async () => {
    const { calls } = stubApi({
      read: (id) => report(id, {}, {
        advanced_impairment_supported: false,
        advanced_impairment_reason: 'Upgrade the network helper to edit advanced impairment.',
      }),
      apply: applySuccess(() => [report('lnk_b', { delay_ms: 15 }, { mode: 'apply', revision: 8 })]),
    });
    renderInspector();
    await openAdvanced();
    await waitFor(() => expect(byTestId('link-advanced-unavailable').textContent).toContain('Upgrade the network helper'));
    expect(byTestId('link-advanced-duplicate_pct').matches(':disabled')).toBe(true);
    await setField('delay_ms', '15');
    await fireEvent.click(byTestId('link-apply'));
    expect(calls.find((call) => call.method === 'POST')?.body).toMatchObject({
      targets: [{ link_id: 'lnk_b', delay_ms: 15 }],
    });
  });
});

describe('LinkInspector — conflicts and failures', () => {
  it('a revision conflict keeps the unsaved values and offers Reload and review', async () => {
    let reads = 0;
    let posts = 0;
    const onSnapshotNeeded = vi.fn();
    const { calls } = stubApi({
      read: (id) => {
        reads += 1;
        return report(id, {}, { revision: reads > 2 ? 9 : 7 });
      },
      apply: (url, init) => {
        posts += 1;
        if (posts === 1) {
          return json({
            code: 409, status: 'fail', reason: 'revision_mismatch', message: 'Stale.',
            data: { current_revision: 9, expected_revision: 7 },
          }, 409);
        }
        return applySuccess((body) => body.targets.map((target) =>
          report(String(target.link_id), { loss_pct: 3 }, { mode: 'apply', outcome: 'completed', revision: 8 })))(url, init);
      },
    });
    renderInspector({ onSnapshotNeeded });
    await waitFor(() => expect(reads).toBe(2));
    await setField('loss_pct', '3');
    await fireEvent.click(byTestId('link-apply'));

    await waitFor(() => expect(byTestId('link-behavior-banner').dataset.tone).toBe('error'));
    expect(byTestId('link-behavior-banner').textContent).toContain('The lab changed since these settings were read');
    expect((byTestId('link-field-loss_pct') as HTMLInputElement).value).toBe('3');

    await fireEvent.click(byTestId('link-reload-review'));
    await waitFor(() => expect(byTestId('link-behavior-banner').dataset.tone).toBe('info'));
    expect(onSnapshotNeeded).toHaveBeenCalledTimes(1);
    expect(reads).toBe(4);
    // Reads never move the canvas revision; the reviewed one is used next.
    expect(get(labState).revision).toBe(7);
    expect(queryTestId('link-reload-review')).toBeNull();
    expect(byTestId('link-behavior-banner').textContent).toContain('Your unsaved values are kept');
    expect((byTestId('link-field-loss_pct') as HTMLInputElement).value).toBe('3');

    await fireEvent.click(byTestId('link-apply'));
    await waitFor(() => expect(byTestId('link-behavior-banner').dataset.tone).toBe('success'));
    const postBodies = calls.filter((call) => call.method === 'POST').map((call) => call.body as { expected_revision: number });
    expect(postBodies.map((body) => body.expected_revision)).toEqual([7, 9]);
    // The post-write revision of the apply response is adopted.
    expect(get(labState).revision).toBe(8);
  });

  it('re-reads when another session changes the link and there are no unsaved edits', async () => {
    let reads = 0;
    stubApi({
      read: (id) => {
        reads += 1;
        return reads > 2 && id === 'lnk_b' ? report(id, { loss_pct: 5 }, { revision: 8 }) : report(id, {}, { revision: reads > 2 ? 8 : 7 });
      },
    });
    renderInspector();
    await waitFor(() => expect(reads).toBe(2));
    expect((byTestId('link-field-loss_pct') as HTMLInputElement).value).toBe('0');

    // Another session applied loss 5 % on R2: the canvas snapshot moves on.
    labState.setLinks(get(labState).links.map((link) =>
      link.id === 'lnk_b' ? { ...link, control: { ...ZERO, loss_pct: 5 } } : link));
    labState.setRevision(8);

    await waitFor(() => expect(reads).toBe(4));
    await waitFor(() => expect((byTestId('link-field-loss_pct') as HTMLInputElement).value).toBe('5'));
  });

  it('with unsaved edits, another session\'s change is a conflict and Apply sends the revision that was read', async () => {
    const { calls } = stubApi({
      apply: () => json({
        code: 409, status: 'fail', reason: 'revision_mismatch', message: 'Stale.',
        data: { current_revision: 8, expected_revision: 7 },
      }, 409),
    });
    renderInspector();
    await waitFor(() => expect(screen.getAllByTestId('link-status-chip')).toHaveLength(2));
    await setField('delay_ms', '100');

    labState.setLinks(get(labState).links.map((link) =>
      link.id === 'lnk_b' ? { ...link, control: { ...ZERO, loss_pct: 5 } } : link));
    labState.setRevision(8);

    await waitFor(() => expect(byTestId('link-behavior-banner').textContent).toContain('Another session changed'));
    expect(byTestId('link-reload-review')).toBeTruthy();
    expect((byTestId('link-field-delay_ms') as HTMLInputElement).value).toBe('100');

    await fireEvent.click(byTestId('link-apply'));
    await waitFor(() => expect(calls.some((call) => call.method === 'POST')).toBe(true));
    // Never the live canvas revision: that would overwrite the other change.
    const post = calls.find((call) => call.method === 'POST')!.body as { expected_revision: number };
    expect(post.expected_revision).toBe(7);
  });

  it('a reconciliation failure marks the endpoint Needs attention and never reports success', async () => {
    stubApi({
      apply: () => json({
        code: 500, status: 'fail', reason: 'reconciliation_required',
        message: 'Compensation failed on R2 eth1; re-apply or reset.',
        data: { results: [report('lnk_b')], failed_targets: ['lnk_b'] },
      }, 500),
    });
    renderInspector();
    await setField('delay_ms', '5');
    await fireEvent.click(byTestId('link-apply'));
    await waitFor(() => expect(byTestId('link-behavior-banner').textContent).toContain('Compensation failed'));
    const row = byTestId('link-endpoint-status-lnk_b');
    expect(within(row).getByTestId('link-status-chip').textContent).toBe('Needs attention');
    expect((byTestId('link-field-delay_ms') as HTMLInputElement).value).toBe('5');
  });
});

describe('LinkInspector — unsupported endpoint', () => {
  it('shows Unavailable with the backend reason and keeps Appearance working on both records', async () => {
    stubApi({
      read: (id) => report(id, {}, {
        supported: false, outcome: 'unsupported',
        reasons: [{ code: 'remote_placement', message: 'The device runs on another host.' }],
      }),
    });
    const onSaveAppearance = vi.fn(savedAppearance);
    renderInspector({ onSaveAppearance });
    await waitFor(() => expect(screen.getAllByTestId('link-status-chip').map((chip) => chip.textContent)).toEqual(['Unavailable', 'Unavailable']));
    expect(screen.getAllByTestId('link-status-detail')[0].textContent).toBe('The device runs on another host.');
    expect(byTestId('link-behavior-unavailable').textContent).toContain('The device runs on another host.');
    expect((byTestId('link-apply') as HTMLButtonElement).disabled).toBe(true);
    expect((byTestId('link-carrier-down') as HTMLButtonElement).disabled).toBe(true);

    await fireEvent.input(byTestId('link-appearance-label'), { target: { value: 'uplink' } });
    await fireEvent.change(byTestId('link-appearance-routing'), { target: { value: 'straight' } });
    // Live preview on both underlying records.
    expect(get(labState).links.filter((link) => link.id !== 'lnk_s').map((link) => [link.label, link.style_override]))
      .toEqual([['uplink', 'straight'], ['uplink', 'straight']]);

    await fireEvent.click(byTestId('link-appearance-save'));
    expect(onSaveAppearance).toHaveBeenCalledTimes(1);
    expect(onSaveAppearance).toHaveBeenCalledWith(
      [
        { link_id: 'lnk_a', label: 'uplink', style_override: 'straight' },
        { link_id: 'lnk_b', label: 'uplink', style_override: 'straight' },
      ],
      { labId: 'demo-lab-id', revision: 7 },
    );
    await waitFor(() => expect(byTestId('link-inspector-live').textContent).toBe('Appearance saved.'));
    expect(get(labState).revision).toBe(8);
  });

  it('an unsaved appearance preview is reverted when the inspector closes', async () => {
    stubApi();
    const view = renderInspector();
    await fireEvent.click(byTestId('link-appearance-color-default'));
    await fireEvent.input(byTestId('link-appearance-color'), { target: { value: '#ff0000' } });
    expect(get(labState).links.find((link) => link.id === 'lnk_a')?.color).toBe('#ff0000');
    view.unmount();
    expect(get(labState).links.filter((link) => link.id !== 'lnk_s').map((link) => link.color)).toEqual(['', '']);
  });

  it('previews and reverts each half without flattening its other appearance fields', async () => {
    stubApi();
    labState.setLinks(get(labState).links.map((link) =>
      link.id === 'lnk_b' ? { ...link, label: 'other', style_override: 'bezier' } : link
    ));
    const onSaveAppearance = vi.fn().mockRejectedValue(new Error('Lab changed elsewhere.'));
    const view = renderInspector({ onSaveAppearance });
    await fireEvent.input(byTestId('link-appearance-label'), { target: { value: 'draft' } });
    expect(get(labState).links.slice(0, 2).map((link) => [link.label, link.style_override]))
      .toEqual([['draft', null], ['draft', 'bezier']]);

    await fireEvent.click(byTestId('link-appearance-save'));
    expect(onSaveAppearance).toHaveBeenCalledTimes(1);
    expect(onSaveAppearance).toHaveBeenCalledWith(
      [{ link_id: 'lnk_a', label: 'draft' }, { link_id: 'lnk_b', label: 'draft' }],
      { labId: 'demo-lab-id', revision: 7 },
    );
    await waitFor(() => expect(byTestId('link-appearance-error').textContent).toContain('Lab changed elsewhere.'));
    expect((byTestId('link-appearance-label') as HTMLInputElement).value).toBe('draft');

    labState.setLinks(get(labState).links.map((link) =>
      link.id === 'lnk_b' ? { ...link, label: 'concurrent' } : link
    ));
    await fireEvent.input(byTestId('link-appearance-label'), { target: { value: 'updated draft' } });
    view.unmount();
    expect(get(labState).links.slice(0, 2).map((link) => [link.label, link.style_override]))
      .toEqual([['core', null], ['concurrent', 'bezier']]);
  });

  it('can follow an unrelated revision while a draft is open', async () => {
    stubApi();
    const onSaveAppearance = vi.fn(async () => {
      labState.setRevision(9);
      return 9;
    });
    renderInspector({ onSaveAppearance });
    await fireEvent.input(byTestId('link-appearance-label'), { target: { value: 'draft' } });
    labState.setRevision(8);
    await fireEvent.click(byTestId('link-appearance-save'));
    await waitFor(() => expect(byTestId('link-inspector-live').textContent).toBe('Appearance saved.'));
    expect(onSaveAppearance).toHaveBeenCalledWith(
      [{ link_id: 'lnk_a', label: 'draft' }, { link_id: 'lnk_b', label: 'draft' }],
      { labId: 'demo-lab-id', revision: 8 },
    );
  });

  it('keeps a revised saved field available for review instead of overwriting it', async () => {
    stubApi();
    const onSaveAppearance = vi.fn(savedAppearance);
    renderInspector({ onSaveAppearance });
    await fireEvent.input(byTestId('link-appearance-label'), { target: { value: 'draft' } });
    labState.setLinks(get(labState).links.map((link) =>
      link.id === 'lnk_a' ? { ...link, label: 'updated by another editor' } : link
    ));
    labState.setRevision(8);
    await fireEvent.click(byTestId('link-appearance-save'));
    expect(onSaveAppearance).not.toHaveBeenCalled();
    expect(byTestId('link-appearance-error').textContent).toContain('Revert to review');
    await fireEvent.click(byTestId('link-appearance-revert'));
    expect((byTestId('link-appearance-label') as HTMLInputElement).value).toBe('updated by another editor');
  });

  it('keeps a matching authoritative snapshot when reverting a preview', async () => {
    stubApi();
    const onSaveAppearance = vi.fn(savedAppearance);
    const opening = get(labState);
    renderInspector({ onSaveAppearance });
    await fireEvent.input(byTestId('link-appearance-label'), { target: { value: 'draft' } });
    expect(get(labState).links.slice(0, 2).map((link) => link.label)).toEqual(['draft', 'draft']);

    labState.applySnapshot({
      ...opening,
      meta: { ...opening.meta!, revision: 8 },
      links: opening.links.map((link) => ({
        ...link,
        label: link.id === 'lnk_a' ? 'draft' : link.label,
      })),
    });
    await fireEvent.click(byTestId('link-appearance-save'));
    expect(onSaveAppearance).not.toHaveBeenCalled();
    expect(byTestId('link-appearance-error').textContent).toContain('Revert to review');
    await fireEvent.click(byTestId('link-appearance-revert'));
    expect((byTestId('link-appearance-label') as HTMLInputElement).value).toBe('draft');
    expect(get(labState).links.slice(0, 2).map((link) => link.label)).toEqual(['draft', 'core']);
  });

  it('reverts a locally copied preview on close while preserving the runtime update', async () => {
    stubApi();
    const view = renderInspector();
    await fireEvent.input(byTestId('link-appearance-label'), { target: { value: 'draft' } });
    labState.setLinks(get(labState).links.map((link) =>
      link.id === 'lnk_a' ? { ...link, control: { ...ZERO, delay_ms: 20 } } : link
    ));
    view.unmount();
    expect(get(labState).links.slice(0, 2).map((link) => link.label)).toEqual(['core', 'core']);
    expect(get(labState).links[0].control?.delay_ms).toBe(20);
  });

  it('keeps a matching routing receipt while reverting an unrelated label draft', async () => {
    stubApi();
    renderInspector();
    await fireEvent.input(byTestId('link-appearance-label'), { target: { value: 'draft' } });
    await fireEvent.change(byTestId('link-appearance-routing'), { target: { value: 'straight' } });
    expect(get(labState).links.slice(0, 2).map((link) => [link.label, link.style_override]))
      .toEqual([['draft', 'straight'], ['draft', 'straight']]);

    labState.setLinks(get(labState).links.map((link) =>
      link.id === 'lnk_s' ? link : applySavedLinkAppearance(link, { style_override: 'straight' })
    ));
    labState.setRevision(8);
    await fireEvent.click(byTestId('link-appearance-revert'));
    expect(get(labState).links.slice(0, 2).map((link) => [link.label, link.style_override]))
      .toEqual([['core', 'straight'], ['core', 'straight']]);
  });
});

describe('LinkInspector — read-only', () => {
  it('disables edits with an explanation while capture stays available', async () => {
    stubApi();
    renderInspector({ readOnly: true, readOnlyReason: 'The canvas is locked.' });
    expect(byTestId('link-inspector-readonly').textContent).toContain('The canvas is locked.');
    for (const id of ['link-appearance-label', 'link-appearance-routing', 'link-appearance-save', 'link-field-delay_ms', 'link-apply', 'link-reset', 'link-carrier-down']) {
      expect((byTestId(id) as HTMLInputElement).disabled, id).toBe(true);
    }
    await fireEvent.click(byTestId('link-capture-endpoint-lnk_b'));
    expect((byTestId('link-capture-start') as HTMLButtonElement).disabled).toBe(false);
  });
});

describe('LinkInspector — carrier', () => {
  it('explains the interruption, names the endpoint and confirms before bringing the link down', async () => {
    const { calls } = stubApi({
      apply: applySuccess((body) => body.targets.map((target) =>
        report(String(target.link_id), { up: false }, { mode: 'apply', outcome: 'completed', verification: 'acknowledged', revision: 8 }))),
    });
    renderInspector();
    await fireEvent.click(byTestId('link-carrier-down'));
    const confirm = byTestId('link-carrier-confirm');
    expect(confirm.textContent).toContain('Bring the link down at R2 eth1?');
    expect(confirm.textContent).toContain('traffic through it stops in both directions');
    expect(calls.some((call) => call.method === 'POST')).toBe(false);
    await waitFor(() => expect(document.activeElement).toBe(byTestId('link-carrier-down-confirm')));

    await fireEvent.click(byTestId('link-carrier-down-confirm'));
    await waitFor(() => expect(calls.some((call) => call.method === 'POST')).toBe(true));
    expect((calls.find((call) => call.method === 'POST')!.body as { targets: unknown[] }).targets).toEqual([
      { link_id: 'lnk_b', interface: { node_id: 2, interface_index: 1 }, up: false },
    ]);
    await waitFor(() => expect(queryTestId('link-carrier-up')).not.toBeNull());
    const row = byTestId('link-endpoint-status-lnk_b');
    expect(within(row).getByTestId('link-status-detail').textContent).toContain('acknowledged by QEMU');
    expect(within(row).getByTestId('link-status-saved').textContent).toContain('carrier down');
    expect(get(labState).links.find((link) => link.id === 'lnk_b')?.control?.up).toBe(false);
  });

  it('Escape in the confirmation cancels it instead of closing the inspector', async () => {
    stubApi();
    const onClose = vi.fn();
    renderInspector({ onClose });
    await fireEvent.click(byTestId('link-carrier-down'));
    await fireEvent.keyDown(byTestId('link-carrier-down-confirm'), { key: 'Escape' });
    expect(onClose).not.toHaveBeenCalled();
    expect(queryTestId('link-carrier-confirm')).toBeNull();
  });
});

describe('LinkInspector — capture', () => {
  function stubPcap(packets: string) {
    const createUrl = vi.fn(() => 'blob:pcap');
    vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: createUrl, revokeObjectURL: vi.fn() }));
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    return {
      click,
      handler: (() => new Response('pcap', {
        status: 200,
        headers: {
          'Content-Type': PCAP_MEDIA_TYPE,
          'Content-Disposition': 'attachment; filename="node2-if1-x.pcap"',
          'X-Capture-Stop-Reason': 'duration',
          'X-Capture-Packets': packets,
        },
      })) as Handler,
    };
  }

  it('asks for a named endpoint on a two-ended edge and captures on the chosen one', async () => {
    const { handler, click } = stubPcap('42');
    const { calls } = stubApi({ capture: handler });
    renderInspector({ initialSection: 'capture' });

    expect(byTestId('link-capture-endpoint-lnk_a').closest('label')?.textContent).toContain('R1 eth0');
    expect(byTestId('link-capture-endpoint-lnk_b').closest('label')?.textContent).toContain('R2 eth1');
    expect((byTestId('link-capture-start') as HTMLButtonElement).disabled).toBe(true);
    expect(byTestId('link-capture-eligibility').textContent).toContain('Choose which endpoint to capture on.');
    await waitFor(() => expect(document.activeElement?.textContent).toBe('Capture'));

    await fireEvent.click(byTestId('link-capture-endpoint-lnk_b'));
    expect(byTestId('link-capture-eligibility').textContent)
      .toContain('Selected: R2 eth1 — host TAP of R2 eth1 (frames to and from the device)');
    await fireEvent.change(byTestId('link-capture-duration'), { target: { value: '5' } });
    await fireEvent.click(byTestId('link-capture-start'));

    await waitFor(() => expect(byTestId('link-capture-result').dataset.status).toBe('saved'));
    expect(calls.find((call) => call.url.includes('/capture'))?.url)
      .toBe('/api/labs/demo.json/nodes/2/interfaces/1/capture?duration_s=5');
    const result = byTestId('link-capture-result');
    expect(result.textContent).toContain('R2 eth1 · host TAP of R2 eth1');
    expect(byTestId('link-capture-packets').textContent).toContain('42 packets');
    expect(result.textContent).toContain('Stopped because the duration limit was reached.');
    expect(click).toHaveBeenCalledTimes(1);
    await fireEvent.click(byTestId('link-capture-download'));
    expect(click).toHaveBeenCalledTimes(2);
    expect(byTestId('link-inspector-live').textContent).toBe('Capture on R2 eth1 finished with 42 packets.');
  });

  it('a spoke preselects its port, discloses the network side and reports zero packets clearly', async () => {
    const { handler } = stubPcap('0');
    stubApi({ capture: handler });
    renderInspector({ edge: SPOKE_EDGE });
    expect(byTestId('link-inspector-heading').textContent?.trim()).toBe('R1 eth1 on LAN');
    expect(byTestId('link-direction-arriving').closest('label')?.textContent)
      .toContain('Traffic arriving at this port from the network');
    expect((byTestId('link-capture-endpoint-lnk_s') as HTMLInputElement).checked).toBe(true);
    expect(byTestId('link-capture-network-note').textContent).toContain('The network side (LAN) cannot be captured directly.');

    await fireEvent.click(byTestId('link-capture-start'));
    await waitFor(() => expect(queryTestId('link-capture-zero')).not.toBeNull());
    expect(byTestId('link-capture-zero').textContent).toContain('No packets were captured in 10 s.');
    expect(byTestId('link-inspector-live').textContent).toBe('Capture on R1 eth1 finished with no packets.');
  });

  it('explains why a stopped device cannot be captured before Start', () => {
    seed({}, 0);
    stubApi();
    renderInspector({ edge: SPOKE_EDGE });
    expect(byTestId('link-capture-unavailable').textContent).toBe('Start the device to capture packets.');
    expect((byTestId('link-capture-start') as HTMLButtonElement).disabled).toBe(true);
  });

  it('closing the inspector keeps a running capture; reopening shows its progress and Cancel', async () => {
    let signal: AbortSignal | undefined;
    stubApi({
      capture: (_url, init) => new Promise<Response>((_resolve, reject) => {
        signal = init.signal ?? undefined;
        signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
      }),
    });
    const first = renderInspector({ edge: SPOKE_EDGE });
    await fireEvent.click(byTestId('link-capture-start'));
    expect(byTestId('link-capture-progress').textContent).toContain('Capturing on R1 eth1');
    first.unmount();
    await new Promise((resolve) => setTimeout(resolve, 5));
    expect(signal?.aborted).toBe(false);

    renderInspector({ edge: SPOKE_EDGE });
    expect(byTestId('link-capture-progress')).toBeTruthy();
    await fireEvent.click(byTestId('link-capture-cancel'));
    await waitFor(() => expect(byTestId('link-capture-result').dataset.status).toBe('cancelled'));
    expect(signal?.aborted).toBe(true);
  });
});

describe('LinkInspector — focus and Escape', () => {
  it('takes focus on open, closes on Escape and returns focus to the invoking control', async () => {
    stubApi();
    const invoker = document.createElement('button');
    invoker.textContent = 'Link settings';
    document.body.appendChild(invoker);
    invoker.focus();
    const onClose = vi.fn();
    const view = renderInspector({ onClose, returnFocusTo: invoker });
    await waitFor(() => expect(document.activeElement).toBe(byTestId('link-inspector-heading')));

    await fireEvent.keyDown(byTestId('link-inspector'), { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
    view.unmount();
    expect(document.activeElement).toBe(invoker);
    invoker.remove();
  });

  it('keeps focus in the panel after Save disables itself, so Escape still closes', async () => {
    stubApi();
    const onClose = vi.fn();
    renderInspector({ onClose });
    await fireEvent.input(byTestId('link-appearance-label'), { target: { value: 'uplink' } });
    const save = byTestId('link-appearance-save') as HTMLButtonElement;
    save.focus();
    await fireEvent.click(save);
    await waitFor(() => expect(byTestId('link-inspector-live').textContent).toBe('Appearance saved.'));
    expect(save.disabled).toBe(true);
    await waitFor(() => expect(document.activeElement).toBe(byTestId('link-inspector')));
    // And with focus on the body, Escape on the window still closes.
    (document.activeElement as HTMLElement).blur();
    await fireEvent.keyDown(window, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('the close button calls onClose', async () => {
    stubApi();
    const onClose = vi.fn();
    renderInspector({ onClose });
    await fireEvent.click(byTestId('link-inspector-close'));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
