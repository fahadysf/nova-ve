// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Link runtime pure logic (#473): validation against the backend limits,
 * endpoint/direction resolution for merged (pair) and shared (spoke) edges,
 * request builders, status wording, failure mapping and indicator
 * precedence — plus the exact wire shape of the two API calls.
 */

import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api';
import {
  CARRIER_ACKNOWLEDGED,
  CARRIER_UNREAD,
  INDICATOR_GLYPHS,
  LINK_SHAPE_LIMITS,
  SHAPING_VERIFIED,
  capturePointLabel,
  carrierTargets,
  defaultDirection,
  describeProfile,
  describeRuntimeFailure,
  directionOptions,
  edgeAccessibleName,
  edgeEndpoints,
  edgeIndicators,
  edgeLinkIds,
  formatRate,
  impairmentTargets,
  isCarrierDown,
  isImpaired,
  linkForInterface,
  portIndicators,
  postLinkRuntime,
  profilesDiffer,
  readLinkRuntime,
  resetTargets,
  statusFor,
  validateProfile,
  type LabStateSlice,
  type LinkRuntimeResult,
} from '$lib/services/linkRuntime';
import type { Link, NetworkData, NodeData } from '$lib/types';

function node(id: number, name: string, ifaces: string[], scheme: string | null = null): NodeData {
  return {
    id,
    name,
    type: 'qemu',
    template: 'vyos',
    image: 'vyos',
    console: 'telnet',
    status: 2,
    delay: 0,
    cpu: 1,
    ram: 1024,
    ethernet: ifaces.length,
    left: 0,
    top: 0,
    icon: 'Router.png',
    interface_naming_scheme: scheme,
    interfaces: ifaces.map((name, index) => ({ index, name, network_id: 0, planned_mac: null })),
  } as NodeData;
}

const NETWORKS: Record<string, NetworkData> = {
  '10': { id: 10, name: 'p2p-10', type: 'linux_bridge', left: 0, top: 0, icon: '', visibility: false, implicit: true } as NetworkData,
  '20': { id: 20, name: 'LAN', type: 'linux_bridge', left: 0, top: 0, icon: '', visibility: true } as NetworkData,
};

const LINK_A: Link = { id: 'lnk_a', from: { node_id: 1, interface_index: 0 }, to: { network_id: 10 } };
const LINK_B: Link = {
  id: 'lnk_b',
  from: { node_id: 2, interface_index: 1 },
  to: { network_id: 10 },
  control: { up: true, delay_ms: 100, jitter_ms: 10, loss_pct: 0, bandwidth_kbps: 0 },
};
const LINK_SPOKE: Link = { id: 'lnk_s', from: { node_id: 1, interface_index: 1 }, to: { network_id: 20 } };

function state(links: Link[] = [LINK_B, LINK_A, LINK_SPOKE]): LabStateSlice {
  return {
    links,
    nodes: { '1': node(1, 'R1', ['eth0', 'eth1']), '2': node(2, 'R2', ['eth0', 'eth1']) },
    networks: NETWORKS,
  };
}

const PAIR_EDGE = { id: 'pair:net10', data: { implicit_bridge_link_ids: ['lnk_b', 'lnk_a'] } };
const SPOKE_EDGE = { id: 'link:lnk_s', data: {} };

function result(overrides: Partial<LinkRuntimeResult> = {}): LinkRuntimeResult {
  return {
    lab: '/demo.json',
    link_id: 'lnk_b',
    interface: { node_id: 2, interface_index: 1, name: 'eth1', node_type: 'qemu' },
    network_id: 10,
    mode: 'read',
    revision: 7,
    changed: false,
    supported: true,
    reasons: [],
    previous: null,
    desired: { up: true, delay_ms: 0, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 },
    outcome: 'observed',
    verification: 'verified',
    observed: { node_state: 'running' },
    notes: [],
    ...overrides,
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('validateProfile', () => {
  const ok = { delay_ms: '100', jitter_ms: '10', loss_pct: '5', bandwidth_kbps: '0' };

  it('accepts whole numbers within bounds and returns numbers', () => {
    expect(validateProfile(ok)).toEqual({
      ok: true,
      values: { delay_ms: 100, jitter_ms: 10, loss_pct: 5, bandwidth_kbps: 0 },
      errors: {},
    });
  });

  it('accepts every upper bound exactly (inclusive) and rejects one above', () => {
    const max = {
      delay_ms: LINK_SHAPE_LIMITS.delay_ms.max,
      jitter_ms: LINK_SHAPE_LIMITS.jitter_ms.max,
      loss_pct: LINK_SHAPE_LIMITS.loss_pct.max,
      bandwidth_kbps: LINK_SHAPE_LIMITS.bandwidth_kbps.max,
    };
    expect(max).toEqual({ delay_ms: 10000, jitter_ms: 1000, loss_pct: 100, bandwidth_kbps: 10000000 });
    expect(validateProfile(max).ok).toBe(true);
    for (const field of ['delay_ms', 'jitter_ms', 'loss_pct', 'bandwidth_kbps'] as const) {
      const over = validateProfile({ ...max, [field]: max[field] + 1 });
      expect(over.ok).toBe(false);
      expect(over.errors[field]).toMatch(/^Between 0 and /);
    }
  });

  it('rejects empty, negative, fractional and non-numeric input', () => {
    expect(validateProfile({ ...ok, delay_ms: '' }).errors.delay_ms).toBe('Enter a value (0 for none).');
    expect(validateProfile({ ...ok, loss_pct: '-1' }).errors.loss_pct).toBe('Use a whole number.');
    expect(validateProfile({ ...ok, loss_pct: '1.5' }).errors.loss_pct).toBe('Use a whole number.');
    expect(validateProfile({ ...ok, bandwidth_kbps: 'fast' }).errors.bandwidth_kbps).toBe('Use a whole number.');
    expect(validateProfile({ ...ok, delay_ms: null }).values).toBeNull();
  });

  it('allows jitter equal to delay and refuses jitter above delay', () => {
    expect(validateProfile({ ...ok, delay_ms: '10', jitter_ms: '10' }).ok).toBe(true);
    const refused = validateProfile({ ...ok, delay_ms: '10', jitter_ms: '11' });
    expect(refused.ok).toBe(false);
    expect(refused.errors.jitter_ms).toBe('Jitter cannot exceed the delay (10 ms).');
  });
});

describe('profiles', () => {
  it('compares impairment separately from the carrier', () => {
    const base = { up: true, delay_ms: 5, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 };
    expect(profilesDiffer(base, { ...base, up: false })).toBe(false);
    expect(profilesDiffer(base, { ...base, loss_pct: 1 })).toBe(true);
    expect(profilesDiffer(null, { up: true, delay_ms: 0, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 })).toBe(false);
  });

  it('reports impaired and carrier-down state separately', () => {
    expect(isImpaired({ bandwidth_kbps: 1 })).toBe(true);
    expect(isImpaired({ up: false })).toBe(false);
    expect(isCarrierDown({ up: false })).toBe(true);
    expect(isCarrierDown(undefined)).toBe(false);
  });

  it('describes a profile and formats rates', () => {
    expect(describeProfile({ delay_ms: 100, jitter_ms: 10, loss_pct: 2, bandwidth_kbps: 10_000 }))
      .toBe('100 ms delay ±10 ms, 2% loss, 10 Mbit/s limit');
    expect(describeProfile({ delay_ms: 5 })).toBe('5 ms delay');
    expect(describeProfile(null)).toBe('no impairment');
    expect(formatRate(2_000_000)).toBe('2 Gbit/s');
    expect(formatRate(1_500)).toBe('1500 kbit/s');
  });
});

describe('edgeEndpoints and directions', () => {
  it('resolves a merged pair edge to both node interfaces in edge orientation', () => {
    const info = edgeEndpoints(PAIR_EDGE, state())!;
    expect(info.kind).toBe('pair');
    expect(info.endpoints.map((entry) => [entry.linkId, entry.label])).toEqual([
      ['lnk_a', 'R1 eth0'],
      ['lnk_b', 'R2 eth1'],
    ]);
    expect(info.heading).toBe('R1 eth0 ↔ R2 eth1');
    expect(info.endpoints[1].control?.delay_ms).toBe(100);
    expect(edgeAccessibleName(info)).toBe('Link R1 eth0 to R2 eth1');
  });

  it('prefers data.endpoints, then implicit ids, then the spoke id', () => {
    expect(edgeLinkIds({ id: 'pair:net1', data: { endpoints: [{ link_id: 'x', node_id: 1, interface_index: 0, network_id: 1 }], implicit_bridge_link_ids: ['y'] } })).toEqual(['x']);
    expect(edgeLinkIds(PAIR_EDGE)).toEqual(['lnk_b', 'lnk_a']);
    expect(edgeLinkIds(SPOKE_EDGE)).toEqual(['lnk_s']);
    expect(edgeLinkIds({ id: 'other', data: {} })).toEqual([]);
  });

  it('resolves a shared-network spoke to its port and names the network', () => {
    const info = edgeEndpoints(SPOKE_EDGE, state())!;
    expect(info.kind).toBe('spoke');
    expect(info.endpoints.map((entry) => entry.label)).toEqual(['R1 eth1']);
    expect(info.networkName).toBe('LAN');
    expect(info.heading).toBe('R1 eth1 on LAN');
    expect(edgeAccessibleName(info)).toBe('Link R1 eth1 to network LAN');
  });

  it('uses the node interface naming scheme like the port does', () => {
    const slice = state();
    slice.nodes['1'] = node(1, 'R1', ['eth0', 'eth1'], 'Gi0/{n}');
    const info = edgeEndpoints(SPOKE_EDGE, slice)!;
    expect(info.endpoints[0].interfaceName).toBe('Gi0/1');
  });

  it('returns null when no link record of the edge exists', () => {
    expect(edgeEndpoints({ id: 'link:gone', data: {} }, state())).toBeNull();
    expect(edgeAccessibleName(null)).toBe('Link');
  });

  it('A → B is enforced on B, the reverse on A, both on both', () => {
    const info = edgeEndpoints(PAIR_EDGE, state());
    const options = directionOptions(info);
    expect(options.map((option) => option.id)).toEqual(['forward', 'reverse', 'both']);
    expect(options[0].label).toBe('R1 eth0 → R2 eth1');
    expect(options[0].targets.map((entry) => entry.linkId)).toEqual(['lnk_b']);
    expect(options[1].label).toBe('R2 eth1 → R1 eth0');
    expect(options[1].targets.map((entry) => entry.linkId)).toEqual(['lnk_a']);
    expect(options[2].label).toBe('Both directions');
    expect(options[2].targets.map((entry) => entry.linkId)).toEqual(['lnk_a', 'lnk_b']);
    expect(defaultDirection(info)).toBe('forward');
  });

  it('a spoke offers only the receiving-port scope', () => {
    const info = edgeEndpoints(SPOKE_EDGE, state());
    const options = directionOptions(info);
    expect(options).toHaveLength(1);
    expect(options[0].id).toBe('arriving');
    expect(options[0].label).toBe('Traffic arriving at this port from the network');
    expect(options[0].description).toBe('Shapes traffic from every peer on LAN as it arrives at R1 eth1.');
    expect(defaultDirection(info)).toBe('arriving');
    expect(directionOptions(null)).toEqual([]);
  });

  it('labels the capture point with the actual interface', () => {
    expect(capturePointLabel({ label: 'R2 eth1' })).toBe('host TAP of R2 eth1 (frames to and from the device)');
  });
});

describe('request builders', () => {
  const [a, b] = edgeEndpoints(PAIR_EDGE, state())!.endpoints;

  it('apply sends only the four impairment fields', () => {
    const targets = impairmentTargets([b], { delay_ms: 1, jitter_ms: 0, loss_pct: 2, bandwidth_kbps: 3 });
    expect(targets).toEqual([
      { link_id: 'lnk_b', interface: { node_id: 2, interface_index: 1 }, delay_ms: 1, jitter_ms: 0, loss_pct: 2, bandwidth_kbps: 3 },
    ]);
    expect('up' in targets[0]).toBe(false);
  });

  it('reset clears the impairment of every selected endpoint and keeps the carrier', () => {
    const targets = resetTargets([a, b]);
    expect(targets.map((target) => target.link_id)).toEqual(['lnk_a', 'lnk_b']);
    for (const target of targets) {
      expect(Object.keys(target).sort()).toEqual(['interface', 'link_id', 'reset_impairment']);
      expect(target.reset_impairment).toBe(true);
    }
  });

  it('carrier sends only up', () => {
    expect(carrierTargets([a], false)).toEqual([
      { link_id: 'lnk_a', interface: { node_id: 1, interface_index: 0 }, up: false },
    ]);
  });
});

describe('statusFor', () => {
  it('maps each verification to the contract wording', () => {
    expect(statusFor(result({ verification: 'verified' }))).toEqual({ kind: 'applied', label: 'Applied', detail: SHAPING_VERIFIED });
    expect(statusFor(result({ verification: 'acknowledged' }))).toEqual({ kind: 'applied', label: 'Applied', detail: CARRIER_ACKNOWLEDGED });
    expect(statusFor(result({ verification: 'pending', outcome: 'pending' })).label).toBe('Saved for next start');
    expect(statusFor(result({ verification: 'mismatch', notes: ['delay reads 50 ms'] }))).toEqual({
      kind: 'attention', label: 'Needs attention', detail: 'delay reads 50 ms',
    });
    expect(statusFor(result({ verification: 'unverified' })).label).toBe('Needs attention');
  });

  describe('a read whose only unknown is the carrier (#483)', () => {
    const SHAPED = { up: true, delay_ms: 20, jitter_ms: 5, loss_pct: 1, bandwidth_kbps: 10000 };
    // What the host returns for a healthy running QEMU endpoint.
    const healthy = (overrides: Partial<LinkRuntimeResult> = {}) => result({
      verification: 'unverified',
      desired: SHAPED,
      observed: {
        node_state: 'running', carrier: null,
        tap: { present: true, attached: true, up: true },
        impairment: { qdisc: 'netem', delay_ms: 20, jitter_ms: 5, loss_pct: 1, bandwidth_kbps: 10000 },
      },
      notes: ['QEMU has no query for link state, so the guest-visible carrier is not read back.'],
      ...overrides,
    });

    it('is Applied, and says the carrier is not read back', () => {
      expect(statusFor(healthy())).toEqual({ kind: 'applied', label: 'Applied', detail: CARRIER_UNREAD });
      // No impairment saved and the kernel's default queue: also Applied.
      expect(statusFor(healthy({
        desired: { up: true, delay_ms: 0, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 },
        observed: {
          node_state: 'running', carrier: null, tap: { present: true, attached: true, up: true },
          impairment: { qdisc: 'fq_codel', delay_ms: 0, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 },
        },
      })).label).toBe('Applied');
    });

    it('still Needs attention when anything readable is missing or differs', () => {
      const base = healthy().observed;
      const cases: Array<LinkRuntimeResult['observed']> = [
        { ...base, tap: null },
        { ...base, tap: { present: true, attached: false, up: true } },
        { ...base, tap: { present: true, attached: true, up: false } },
        { ...base, impairment: null },
        { ...base, impairment: { ...base.impairment!, qdisc: null } },
        { ...base, impairment: { ...base.impairment!, loss_pct: null } },
        { ...base, impairment: { ...base.impairment!, delay_ms: 50 } },
        { ...base, impairment: { qdisc: 'fq_codel', delay_ms: 0, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 } },
      ];
      for (const observed of cases) {
        expect(statusFor(healthy({ observed })).label).toBe('Needs attention');
      }
      // A foreign root qdisc where nothing is saved is not the kernel default.
      expect(statusFor(healthy({
        desired: { up: true, delay_ms: 0, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 },
        observed: { ...base, impairment: { qdisc: 'tbf', delay_ms: 0, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 } },
      })).label).toBe('Needs attention');
    });

    it('agrees with observable advanced settings while explaining the unreadable distribution', () => {
      const base = healthy();
      const advanced = {
        version: 1 as const, jitter_distribution: 'normal' as const, jitter_correlation_pct: 25,
        loss_correlation_pct: 0, burst_loss: { enter_pct: 2, exit_pct: 30, bad_loss_pct: 50, good_loss_pct: 1 },
        duplicate_pct: 0, corrupt_pct: 0, reorder_pct: 0, queue_limit_packets: 1000,
      };
      const desired = { ...base.desired, advanced };
      const impairment = {
        ...base.observed.impairment!, loss_pct: 0,
        advanced: { ...advanced, jitter_distribution: null, queue_limit_packets: 0 },
      };
      const observed = { ...base.observed, impairment };
      expect(statusFor(healthy({ desired, observed }))).toMatchObject({
        label: 'Applied',
        detail: expect.stringContaining('Linux does not report the jitter distribution.'),
      });
      expect(statusFor(healthy({ desired, observed: {
        ...observed, impairment: { ...impairment, advanced: { ...impairment.advanced, reorder_pct: 3 } },
      } })).label).toBe('Needs attention');
      expect(statusFor(healthy({ desired, observed: {
        ...observed, impairment: { ...impairment, advanced: null },
      } })).label).toBe('Needs attention');
      expect(isImpaired({ advanced })).toBe(true);
    });
  });

  it('keeps shaping readback and the QEMU carrier acknowledgement distinct', () => {
    expect(SHAPING_VERIFIED).toContain('kernel readback');
    expect(SHAPING_VERIFIED).not.toContain('QEMU');
    expect(CARRIER_ACKNOWLEDGED).toContain('acknowledged by QEMU');
  });

  it('an unsupported endpoint is Unavailable with the backend reason', () => {
    const status = statusFor(result({
      supported: false,
      outcome: 'unsupported',
      verification: 'pending',
      reasons: [{ code: 'remote_placement', message: 'The node runs on another host.' }],
    }));
    expect(status).toEqual({ kind: 'unavailable', label: 'Unavailable', detail: 'The node runs on another host.' });
  });
});

describe('describeRuntimeFailure', () => {
  it('a revision mismatch is a conflict with the current revision', () => {
    const failure = describeRuntimeFailure(new ApiError('stale', {
      statusCode: 409, reason: 'revision_mismatch', data: { current_revision: 9, expected_revision: 7 },
    }));
    expect(failure.kind).toBe('conflict');
    expect(failure.currentRevision).toBe(9);
    expect(failure.message).toContain('Reload and review');
  });

  it('unsupported carries a status per target', () => {
    const failure = describeRuntimeFailure(new ApiError('Cannot control lnk_b.', {
      statusCode: 422,
      reason: 'unsupported',
      data: { results: [result({ supported: false, reasons: [{ code: 'remote_placement', message: 'Remote host.' }] })] },
    }));
    expect(failure.kind).toBe('unsupported');
    expect(failure.statuses.lnk_b).toEqual({ kind: 'unavailable', label: 'Unavailable', detail: 'Remote host.' });
  });

  it('reconciliation_required flags the failed targets as Needs attention', () => {
    const failure = describeRuntimeFailure(new ApiError('Re-apply or reset.', {
      statusCode: 500,
      reason: 'reconciliation_required',
      data: { results: [result({ link_id: 'lnk_a' }), result({ link_id: 'lnk_b' })], failed_targets: ['lnk_b'] },
    }));
    expect(failure.kind).toBe('reconciliation');
    expect(failure.message).toBe('Re-apply or reset.');
    expect(failure.statuses.lnk_b.label).toBe('Needs attention');
    expect(failure.statuses.lnk_b.detail).toContain('may still hold the new values');
    expect(failure.statuses.lnk_a.detail).toBe('Restored to the previous settings.');
  });

  it('a failed apply keeps the server message and per-endpoint readback', () => {
    const failure = describeRuntimeFailure(new ApiError('Link lnk_b: tc refused. The saved settings were restored.', {
      statusCode: 500, reason: 'failed', data: { results: [result({ verification: 'verified' })] },
    }));
    expect(failure.kind).toBe('failed');
    expect(failure.message).toBe('Link lnk_b: tc refused. The saved settings were restored.');
    // A readback of the restored settings must not read as a success.
    expect(failure.statuses.lnk_b).toMatchObject({ kind: 'attention', label: 'Not changed' });
    const drifted = describeRuntimeFailure(new ApiError('tc refused.', {
      statusCode: 500, reason: 'failed', data: { results: [result({ verification: 'mismatch' })] },
    }));
    expect(drifted.statuses.lnk_b.label).toBe('Needs attention');
    expect(describeRuntimeFailure(new ApiError('', { reason: 'failed' })).message)
      .toBe('The host refused the change; the previous settings were restored on every endpoint.');
  });

  it('busy, invalid and unknown errors keep the server message', () => {
    expect(describeRuntimeFailure(new ApiError('In flight.', { reason: 'busy' }))).toMatchObject({ kind: 'busy', message: 'In flight.' });
    expect(describeRuntimeFailure(new ApiError('Bad.', { reason: 'invalid_settings' }))).toMatchObject({ kind: 'invalid', message: 'Bad.' });
    expect(describeRuntimeFailure(new Error('offline'))).toMatchObject({ kind: 'other', message: 'offline' });
  });
});

describe('indicators', () => {
  it('a missing attachment is dominant and shown alone', () => {
    const divergent = edgeIndicators({ divergent: true, last_checked: 'T', indicators: { down: true, impaired: true } }, true);
    expect(divergent.map((entry) => entry.kind)).toEqual(['divergent']);
    expect(divergent[0].text).toBe('Declared in lab.json but not present in kernel. Last checked T.');
    const orphan = edgeIndicators({ orphan_implicit: true, indicators: { down: true } }, true);
    expect(orphan.map((entry) => entry.kind)).toEqual(['orphan']);
  });

  it('orders down, capturing, impaired, each with a distinct glyph and text', () => {
    const list = edgeIndicators({ indicators: { down: true, impaired: true, impaired_summary: '5 ms delay' } }, true);
    expect(list.map((entry) => entry.kind)).toEqual(['down', 'capturing', 'impaired']);
    expect(list.map((entry) => entry.text)).toEqual(['Carrier down', 'Capturing packets', 'Impaired: 5 ms delay']);
    const glyphs = new Set([INDICATOR_GLYPHS.divergent, INDICATOR_GLYPHS.down, INDICATOR_GLYPHS.capturing, INDICATOR_GLYPHS.impaired]);
    expect(glyphs.size).toBe(4);
    expect(edgeIndicators({ indicators: { impaired: true } }, false).map((entry) => entry.kind)).toEqual(['impaired']);
    expect(edgeIndicators(undefined, false)).toEqual([]);
  });

  it('port indicators read the receiving port control', () => {
    expect(portIndicators({ up: false, delay_ms: 5, jitter_ms: 0, loss_pct: 0, bandwidth_kbps: 0 }, false).map((entry) => entry.text))
      .toEqual(['Carrier down', 'Impaired: 5 ms delay']);
    expect(portIndicators(null, true).map((entry) => entry.kind)).toEqual(['capturing']);
    expect(linkForInterface([LINK_A, LINK_B], 2, 1)?.id).toBe('lnk_b');
    expect(linkForInterface([LINK_A, LINK_B], 2, 0)).toBeNull();
  });
});

describe('API client', () => {
  function stubFetch(body: unknown, status = 200) {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify(body), {
      status, headers: { 'Content-Type': 'application/json' },
    }));
    vi.stubGlobal('fetch', fetchMock);
    return fetchMock;
  }

  it('reads one endpoint from the existing runtime route', async () => {
    const fetchMock = stubFetch({ code: 200, status: 'success', message: 'ok', data: result() });
    const report = await readLinkRuntime('Shared/x.json', 'lnk/b');
    expect(report.link_id).toBe('lnk_b');
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('/api/labs/Shared/x.json/links/lnk%2Fb/runtime');
    expect(init.method).toBe('GET');
  });

  it('posts a paired apply with one expected revision and reports partial', async () => {
    const fetchMock = stubFetch({
      code: 200, status: 'partial', message: 'Readback incomplete.',
      data: { lab: '/demo.json', mode: 'apply', revision: 8, changed: true, results: [result()] },
    });
    const request = {
      expected_revision: 7,
      mode: 'apply' as const,
      targets: resetTargets(edgeEndpoints(PAIR_EDGE, state())!.endpoints),
    };
    const response = await postLinkRuntime('demo.json', request);
    expect(response.status).toBe('partial');
    expect(response.data.revision).toBe(8);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('/api/labs/demo.json/link-runtime');
    expect(init.method).toBe('POST');
    expect(JSON.parse(String(init.body))).toEqual(request);
  });

  it('surfaces the refusal reason and data on ApiError', async () => {
    stubFetch({ code: 409, status: 'fail', reason: 'revision_mismatch', message: 'stale', data: { current_revision: 9, expected_revision: 7 } }, 409);
    const error = await postLinkRuntime('demo.json', { expected_revision: 7, mode: 'apply', targets: [] }).catch((err) => err);
    expect(error).toBeInstanceOf(ApiError);
    expect(describeRuntimeFailure(error).kind).toBe('conflict');
  });
});
