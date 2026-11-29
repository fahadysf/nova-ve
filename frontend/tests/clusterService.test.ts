// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Cluster service units (#436) — contract-shaped helpers from
 * controller-contract.md: timestamp parsing (epoch seconds), health and
 * telemetry staleness, enrollment checklists, placement payload
 * normalization, totals, host-name cache, and the API wrapper paths.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/api')>();
  return { ...actual, apiGetData: vi.fn(), apiRequest: vi.fn() };
});

import { get } from 'svelte/store';
import { ApiError, apiGetData, apiRequest } from '$lib/api';
import {
  cancelEnrollment,
  checkHost,
  clusterTotals,
  createEnrollment,
  describeAge,
  describePlacement,
  drainHost,
  enrollmentChecklist,
  formatExpiry,
  hasFailedCheck,
  hostDisplayName,
  hostHealth,
  hostNameFor,
  hostCaptureStore,
  hostNamesStore,
  hostRoleLabel,
  hostRunningNodes,
  isClusterUnavailable,
  loadCluster,
  loadClusterHost,
  loadClusterSummary,
  loadPlacementOptions,
  parseTimestamp,
  placementHostIdPayload,
  placementReasonLines,
  primeHostNames,
  removeHost,
  resetHostNameCache,
  resumeHost,
  runtimesLabel,
  sampleStaleness,
  snapshotHostNames,
} from '$lib/services/cluster';
import { NAV_SECTIONS } from '$lib/components/shell/nav';
import type { ClusterHost, PlacementOptions } from '$lib/types';

const apiGetDataMock = vi.mocked(apiGetData);
const apiRequestMock = vi.mocked(apiRequest);

const NOW = Date.parse('2026-11-29T17:05:00Z');

function host(overrides: Partial<ClusterHost> = {}): ClusterHost {
  return {
    id: 'host-b',
    name: 'Host B',
    is_local: false,
    roles: ['compute'],
    status: 'ready',
    drained: false,
    last_seen: '2026-11-29T17:04:50Z',
    sample_time: '2026-11-29T17:04:55Z',
    stale: false,
    version: '1.9.0',
    capabilities: { runtimes: { qemu: true, docker: true, iol: false, dynamips: false }, kvm: true, overlay: true, capture: false },
    resources: {
      cpu_count: 8, cpu_capacity: 8, cpu_reserved: 2, cpu_percent: 41,
      ram_total_mb: 16384, ram_capacity_mb: 15360, ram_reserved_mb: 4096, ram_used_mb: 8192,
      disk_total_mb: 204800, disk_free_mb: 102400, running_nodes: 3
    },
    checks: [],
    ...overrides
  };
}

beforeEach(() => {
  apiGetDataMock.mockReset();
  apiRequestMock.mockReset();
  resetHostNameCache();
});

describe('parseTimestamp + age (#436)', () => {
  it('accepts epoch seconds, epoch milliseconds, and ISO strings', () => {
    const epochSeconds = Math.floor(NOW / 1000);
    expect(parseTimestamp(epochSeconds, NOW)).toBe(NOW);
    expect(parseTimestamp(NOW, NOW)).toBe(NOW);
    expect(parseTimestamp('2026-11-29T17:04:00Z', NOW)).toBe(Date.parse('2026-11-29T17:04:00Z'));
    expect(parseTimestamp(String(epochSeconds), NOW)).toBe(NOW);
    expect(parseTimestamp(null, NOW)).toBeNull();
    expect(parseTimestamp('not-a-time', NOW)).toBeNull();
  });

  it('describes relative age with fallbacks', () => {
    expect(describeAge('2026-11-29T17:04:57Z', NOW)).toBe('just now');
    expect(describeAge('2026-11-29T17:03:30Z', NOW)).toBe('1m ago');
    expect(describeAge(Math.floor((NOW - 7200_000) / 1000), NOW)).toBe('2h ago');
    expect(describeAge(null, NOW)).toBe('never');
  });

  it('formats the enrollment expiry for display', () => {
    expect(formatExpiry(Math.floor(NOW / 1000))).not.toBe('');
    expect(formatExpiry(null)).toBe('');
    expect(formatExpiry('bogus')).toBe('');
  });
});

describe('host health (#436)', () => {
  it('reads a healthy host as ready', () => {
    const health = hostHealth(host(), NOW);
    expect(health.level).toBe('ok');
    expect(health.label).toBe('Ready');
  });

  it('downgrades ready without a fresh sample — missing means unknown, never free capacity', () => {
    expect(hostHealth(host({ sample_time: null, stale: null }), NOW).label).toBe('No telemetry');
    expect(hostHealth(host({ stale: true }), NOW).label).toBe('Stale telemetry');
    // F9 — the server's stale flag wins over the browser clock: a host the
    // controller reports current reads Ready even with clock skew.
    const skewed = host({ sample_time: '2026-11-29T16:00:00Z', stale: false });
    expect(hostHealth(skewed, NOW).label).toBe('Ready');
    // Without a server flag (older backends) the browser clock decides.
    const aged = host({ sample_time: '2026-11-29T16:00:00Z', stale: null });
    expect(hostHealth(aged, NOW).label).toBe('Stale telemetry');
  });

  it('covers maintenance, enrollment, and contact states with distinct labels', () => {
    expect(hostHealth(host({ drained: true }), NOW).label).toBe('Drained');
    expect(hostHealth(host({ status: 'draining' }), NOW).label).toBe('Draining');
    expect(hostHealth(host({ status: 'pending' }), NOW).label).toBe('Enrolling');
    expect(hostHealth(host({ status: 'unreachable' }), NOW).label).toBe('Unreachable');
    expect(hostHealth(host({ status: 'degraded' }), NOW).label).toBe('Degraded');
    expect(hostHealth(host({ status: undefined }), NOW).label).toBe('Unknown');
    const failed = host({ status: 'pending', checks: [{ id: 'runtime', state: 'failed', message: 'no KVM' }] });
    expect(hostHealth(failed, NOW).label).toBe('Enrollment failed');
    expect(hasFailedCheck(failed)).toBe(true);
  });

  it('F9 — a lost connection or failing checks is not repainted as a healthy amber Drained', () => {
    expect(hostHealth(host({ status: 'unreachable', drained: true }), NOW).label).toBe('Unreachable');
    expect(hostHealth(host({ status: 'degraded', drained: true }), NOW).label).toBe('Degraded');
    // Drained still reads as Drained while the host is otherwise fine.
    expect(hostHealth(host({ status: 'ready', drained: true }), NOW).label).toBe('Drained');
  });

  it('labels roles and runtimes from the contract shapes', () => {
    expect(hostRoleLabel({ roles: ['controller', 'compute'] })).toBe('controller + compute');
    expect(hostRoleLabel({ roles: [] })).toBe('host');
    expect(runtimesLabel(host().capabilities)).toBe('qemu · docker');
    expect(hostDisplayName({ id: 'x', name: '' })).toBe('x');
  });
});

describe('enrollment checklist (#436)', () => {
  it('maps contract check ids to the canonical phases with messages', () => {
    const pendingHost = host({
      status: 'pending',
      checks: [
        { id: 'identity', state: 'ok' },
        { id: 'runtime', state: 'failed', message: 'KVM module missing' },
        { id: 'overlay', state: 'pending' },
        { id: 'ready', state: 'pending' }
      ]
    });
    const steps = enrollmentChecklist(pendingHost);
    expect(steps.map((step) => step.label)).toEqual([
      'Identity verification', 'Runtime discovery', 'Overlay reachability', 'Readiness'
    ]);
    expect(steps[0].state).toBe('passed');
    expect(steps[1].state).toBe('failed');
    expect(steps[1].detail).toBe('KVM module missing');
  });

  it('derives settled phases for an enrolled host and tolerates label aliases', () => {
    expect(enrollmentChecklist(host()).every((step) => step.state === 'passed')).toBe(true);
    const aliased = host({ status: 'pending', checks: [{ label: 'Custom probe', state: 'running', detail: 'x' }] });
    expect(enrollmentChecklist(aliased)[0]).toMatchObject({ label: 'Custom probe', state: 'running' });
  });
});

describe('placement payload (#436)', () => {
  const options: PlacementOptions = {
    hosts: [
      { id: 'host-a', name: 'Host A', is_local: true, eligible: true },
      { id: 'host-b', name: 'Host B', eligible: false, reasons: [{ reason: 'missing_image', message: 'Image not transferred yet' }, 'drained'] }
    ],
    cluster_enabled: true,
    limit: 3
  };

  it('maps the empty choice to Automatic (null) and a pick to the host id', () => {
    expect(placementHostIdPayload('', options)).toBeNull();
    expect(placementHostIdPayload('host-a', options)).toBe('host-a');
  });

  it('omits the field entirely without options or on a single-host deployment', () => {
    expect(placementHostIdPayload('', null)).toBeUndefined();
    expect(placementHostIdPayload('host-a', { ...options, cluster_enabled: false })).toBeUndefined();
  });

  it('describes requested placement, distinguishing legacy omission from Automatic', () => {
    const names = new Map([['host-a', 'Host A']]);
    expect(describePlacement({}, names)).toBeNull();
    expect(describePlacement({ placement_host_id: null }, names)).toBe('Automatic');
    expect(describePlacement({ placement_host_id: 'host-a' }, names)).toBe('Host A');
    expect(describePlacement({ placement_host_id: 'zz' }, names)).toBe('zz');
  });

  it('renders ineligibility reasons from objects and plain strings', () => {
    expect(placementReasonLines(options.hosts[1])).toEqual(['Image not transferred yet', 'drained']);
  });
});

describe('cluster totals (#436)', () => {
  it('keeps reservations from stale hosts but counts only fresh observations (F9)', () => {
    const totals = clusterTotals([
      host(),
      host({ id: 'host-a', name: 'Host A', stale: true, resources: { ...host().resources!, running_nodes: 5, cpu_reserved: 4, ram_reserved_mb: 2048 } }),
      host({ id: 'host-c', sample_time: null, resources: { ...host().resources!, running_nodes: 7 } })
    ], NOW);
    expect(totals).toMatchObject({
      hosts: 3, hostsReporting: 1, hostsStale: 1,
      runningNodes: 3, cpuReserved: 6, ramReservedMb: 6144
    });
  });

  it('reads running nodes as unknown when the sample is not fresh (F9)', () => {
    expect(hostRunningNodes(host(), NOW)).toBe(3);
    expect(hostRunningNodes(host({ stale: true }), NOW)).toBeNull();
    expect(hostRunningNodes(host({ sample_time: null, stale: null }), NOW)).toBeNull();
  });
});

describe('availability probing (#436)', () => {
  it('treats 404/403/501 as "no cluster controller", not hard failures', () => {
    expect(isClusterUnavailable(new ApiError('missing', { statusCode: 404 }))).toBe(true);
    expect(isClusterUnavailable(new ApiError('forbidden', { statusCode: 403 }))).toBe(true);
    expect(isClusterUnavailable(new ApiError('not implemented', { statusCode: 501 }))).toBe(true);
    expect(isClusterUnavailable(new ApiError('boom', { statusCode: 500 }))).toBe(false);
    expect(isClusterUnavailable(new Error('network'))).toBe(false);
  });
});

describe('API wrappers (#436 contract routes)', () => {
  it('targets the documented /api/cluster routes', async () => {
    apiGetDataMock.mockResolvedValue({ hosts: [], limit: 3, cluster_enabled: true });
    await loadCluster();
    expect(apiGetDataMock).toHaveBeenCalledWith('/cluster/hosts', {});

    await loadClusterHost('host b');
    expect(apiGetDataMock).toHaveBeenCalledWith('/cluster/hosts/host%20b', expect.objectContaining({ suppressToast: true, retry: 0 }));

    await loadClusterSummary({ suppressToast: true });
    expect(apiGetDataMock).toHaveBeenCalledWith('/cluster/status', expect.objectContaining({ suppressToast: true }));

    await loadPlacementOptions({ type: 'qemu', image: 'vyos', template: 'vyos', cpu: 2, ram: 1024 }, { suppressToast: true });
    expect(apiGetDataMock).toHaveBeenCalledWith(
      '/cluster/placement?type=qemu&image=vyos&template=vyos&cpu=2&ram=1024',
      expect.objectContaining({ suppressToast: true, retry: 0 })
    );

    apiRequestMock.mockResolvedValue({ code: 200, status: 'success', message: 'ok', data: { id: 'host-b' } });
    await checkHost('host-b');
    expect(apiRequestMock).toHaveBeenCalledWith('/cluster/hosts/host-b/check', { method: 'POST', body: null });

    await createEnrollment('  lab-c  ');
    expect(apiRequestMock).toHaveBeenCalledWith('/cluster/enrollment', { method: 'POST', body: { name: 'lab-c' } });
    await createEnrollment();
    expect(apiRequestMock).toHaveBeenCalledWith('/cluster/enrollment', { method: 'POST', body: null });

    await cancelEnrollment('enr-9');
    expect(apiRequestMock).toHaveBeenCalledWith('/cluster/enrollment/enr-9', { method: 'DELETE' });

    await drainHost('host-b');
    expect(apiRequestMock).toHaveBeenCalledWith('/cluster/hosts/host-b/drain', { method: 'POST', body: null });
    await resumeHost('host-b');
    expect(apiRequestMock).toHaveBeenCalledWith('/cluster/hosts/host-b/resume', { method: 'POST', body: null });
    await removeHost('host-b');
    expect(apiRequestMock).toHaveBeenCalledWith('/cluster/hosts/host-b', { method: 'DELETE' });
  });

  it('omits empty placement filters from the query', async () => {
    apiGetDataMock.mockResolvedValue({ hosts: [], cluster_enabled: true });
    await loadPlacementOptions({ type: '', cpu: 0, ram: 0, image: '', template: undefined });
    expect(apiGetDataMock).toHaveBeenCalledWith('/cluster/placement', expect.anything());
  });
});

describe('host-name cache (#436)', () => {
  it('resolves names after a prime and falls back to the raw id', async () => {
    expect(hostNameFor('host-a')).toBeUndefined();
    apiGetDataMock.mockResolvedValue({
      hosts: [{ id: 'host-a', name: 'Alpha', eligible: true }, { id: 'host-b', name: ' ', eligible: true }],
      cluster_enabled: true
    });
    await primeHostNames();
    expect(hostNameFor('host-a')).toBe('Alpha');
    expect(hostNameFor('host-b')).toBe('host-b');
    expect(snapshotHostNames().get('host-a')).toBe('Alpha');
  });

  it('records which hosts report packet capture; an absent flag stays unknown', async () => {
    apiGetDataMock.mockResolvedValue({
      hosts: [
        { id: 'host-a', name: 'Alpha', capabilities: { capture: true } },
        { id: 'host-b', name: 'Beta', capabilities: { capture: false } },
        { id: 'host-c', name: 'Gamma', capabilities: {} }
      ],
      cluster_enabled: true
    });
    await primeHostNames();
    const capture = get(hostCaptureStore);
    expect(capture.get('host-a')).toBe(true);
    expect(capture.get('host-b')).toBe(false);
    expect(capture.has('host-c')).toBe(false);
  });

  it('keeps the cache untouched when the placement probe fails', async () => {
    apiGetDataMock.mockResolvedValue({ hosts: [{ id: 'host-a', name: 'Alpha' }], cluster_enabled: true });
    await primeHostNames();
    apiGetDataMock.mockRejectedValue(new ApiError('down', { statusCode: 503 }));
    await primeHostNames();
    expect(hostNameFor('host-a')).toBe('Alpha');
  });

  it('re-primes on an unknown id after the TTL so a new host resolves without a remount (F13)', async () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date(NOW));
      apiGetDataMock.mockResolvedValue({ hosts: [{ id: 'host-a', name: 'Alpha' }], cluster_enabled: true });
      await primeHostNames();
      expect(hostNameFor('host-a')).toBe('Alpha');

      // A newly enrolled host id is unknown; past the TTL window a lookup
      // schedules a re-prime and the store notifies its subscribers.
      vi.setSystemTime(new Date(NOW + 61_000));
      apiGetDataMock.mockResolvedValue({
        hosts: [{ id: 'host-a', name: 'Alpha' }, { id: 'host-b', name: 'Beta' }],
        cluster_enabled: true
      });
      let notified = false;
      const unsubscribe = hostNamesStore.subscribe(() => { notified = true; });
      expect(hostNameFor('host-b')).toBeUndefined();
      await vi.waitFor(() => expect(apiGetDataMock).toHaveBeenCalledTimes(2));
      await vi.waitFor(() => expect(hostNameFor('host-b')).toBe('Beta'));
      expect(notified).toBe(true);
      unsubscribe();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('navigation (#436)', () => {
  it('exposes Cluster to admins under System', () => {
    const system = NAV_SECTIONS.find((section) => section.title === 'System');
    expect(system?.adminOnly).toBe(true);
    expect(system?.items.some((item) => item.label === 'Cluster' && item.href === '/system/cluster')).toBe(true);
  });
});
