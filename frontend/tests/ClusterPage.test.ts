// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * System → Cluster page (#436):
 *
 * 1. lists hosts with health, capacity, reservations, and the release limit;
 * 2. flags stale/missing telemetry instead of presenting it as healthy;
 * 3. degrades to an explanatory state when the backend has no controller;
 * 4. generates a single-use enrollment command with copy + live progress;
 * 5. drain / remove confirmations surface dependency lists and 409 reasons;
 * 6. the release limit disables enrollment once reached.
 */

import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const loadCluster = vi.fn();
const loadClusterHost = vi.fn();
const createEnrollment = vi.fn();
const cancelEnrollment = vi.fn();
const checkHost = vi.fn();
const drainHost = vi.fn();
const resumeHost = vi.fn();
const removeHost = vi.fn();

vi.mock('$lib/services/cluster', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/cluster')>();
  return {
    ...actual,
    // Pure helpers stay real so the page is exercised against actual
    // service semantics; only the API-touching wrappers are mocked.
    loadCluster: (...args: unknown[]) => loadCluster(...args),
    loadClusterHost: (...args: unknown[]) => loadClusterHost(...args),
    createEnrollment: (...args: unknown[]) => createEnrollment(...args),
    cancelEnrollment: (...args: unknown[]) => cancelEnrollment(...args),
    checkHost: (...args: unknown[]) => checkHost(...args),
    drainHost: (...args: unknown[]) => drainHost(...args),
    resumeHost: (...args: unknown[]) => resumeHost(...args),
    removeHost: (...args: unknown[]) => removeHost(...args),
  };
});

import ClusterPage from '../src/routes/(shell)/system/cluster/+page.svelte';
import { ApiError } from '$lib/api';
import { toastStore } from '$lib/stores/toasts';
import type { ClusterHost, ClusterStatus } from '$lib/types';

const NOW = Date.parse('2026-11-29T17:05:00Z');

function host(overrides: Partial<ClusterHost> = {}): ClusterHost {
  return {
    id: 'host-b',
    name: 'Host B',
    is_local: false,
    roles: ['compute'],
    status: 'ready',
    drained: false,
    last_seen: new Date(NOW - 30_000).toISOString(),
    sample_time: new Date(NOW - 10_000).toISOString(),
    stale: false,
    version: '1.9.0',
    capabilities: { runtimes: { qemu: true, docker: false, iol: true, dynamips: false } },
    resources: {
      cpu_count: 8, cpu_capacity: 8, cpu_reserved: 2, cpu_percent: 41,
      ram_total_mb: 16384, ram_reserved_mb: 4096, ram_used_mb: 8192,
      disk_total_mb: 204800, disk_free_mb: 102400, running_nodes: 3
    },
    checks: [],
    ...overrides
  };
}

function status(overrides: Partial<ClusterStatus> = {}): ClusterStatus {
  return {
    hosts: [host()],
    limit: 3,
    cluster_enabled: true,
    pending_enrollments: [],
    ...overrides
  };
}

let toast: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(NOW));
  loadCluster.mockReset();
  loadCluster.mockResolvedValue(status());
  loadClusterHost.mockReset();
  loadClusterHost.mockResolvedValue({ ...host(), dependencies: null });
  createEnrollment.mockReset();
  createEnrollment.mockResolvedValue({
    command: 'nova-ve enroll --token abc123',
    expires_at: Math.floor(NOW / 1000) + 900,
    enrollment_id: 'enr-1',
    ca_fingerprint: 'SHA256:aaaa'
  });
  cancelEnrollment.mockReset();
  cancelEnrollment.mockResolvedValue(undefined);
  checkHost.mockReset();
  drainHost.mockReset();
  resumeHost.mockReset();
  removeHost.mockReset();
  toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
});

afterEach(() => {
  toast.mockRestore();
  vi.useRealTimers();
});

describe('System → Cluster page (#436)', () => {
  it('lists hosts with health, capacity, reservations, and the release limit', async () => {
    const hosts = [
      host({ id: 'host-a', name: 'Host A', is_local: true, roles: ['controller', 'compute'] }),
      host()
    ];
    loadCluster.mockResolvedValue(status({ hosts }));

    render(ClusterPage);

    expect(await screen.findByTestId('cluster-kpi-hosts')).toHaveTextContent('2 / 3');
    expect(screen.getByTestId('cluster-kpi-running')).toHaveTextContent('6');
    expect(screen.getByTestId('cluster-kpi-reserved')).toHaveTextContent('4');

    const row = within(screen.getByTestId('cluster-host-host-b'));
    expect(row.getByText('Host B')).toBeInTheDocument();
    expect(row.getByText('compute · 1.9.0')).toBeInTheDocument();
    expect(row.getByText('Ready')).toBeInTheDocument();
    expect(row.getByText('3')).toBeInTheDocument();
    expect(row.getByText('41%')).toBeInTheDocument();
    expect(row.getByText('2 of 8 vCPU reserved')).toBeInTheDocument();
    expect(row.getByText('8.0 GB / 16.0 GB')).toBeInTheDocument();
    expect(row.getByText('100.0 GB / 200.0 GB')).toBeInTheDocument();
    expect(row.getByTestId('cluster-host-drain-host-b')).toBeInTheDocument();

    const localRow = within(screen.getByTestId('cluster-host-host-a'));
    expect(localRow.getByText('local')).toBeInTheDocument();
    // The local host cannot be removed (controller reason local_host_required).
    expect(localRow.getByTestId('cluster-host-remove-host-a')).toBeDisabled();
    expect(screen.queryByTestId('cluster-host-stale-host-b')).toBeNull();
  });

  it('flags stale and missing telemetry instead of presenting it as healthy', async () => {
    loadCluster.mockResolvedValue(status({
      hosts: [
        host({ id: 'host-stale', stale: true }),
        host({ id: 'host-nosample', sample_time: null, stale: null }),
      ]
    }));

    render(ClusterPage);

    expect(await screen.findByTestId('cluster-host-stale-host-stale')).toHaveTextContent('stale sample');
    expect(screen.getByTestId('cluster-host-stale-host-nosample')).toHaveTextContent('no sample');
    expect(within(screen.getByTestId('cluster-host-host-stale')).getByText('Stale telemetry')).toBeInTheDocument();
    expect(within(screen.getByTestId('cluster-host-host-nosample')).getByText('No telemetry')).toBeInTheDocument();
  });

  it('degrades to an explanatory state when the backend has no cluster controller', async () => {
    loadCluster.mockRejectedValue(new ApiError('Not Found', { statusCode: 404 }));

    render(ClusterPage);

    const notice = await screen.findByTestId('cluster-unavailable');
    expect(notice).toHaveAttribute('role', 'status');
    expect(notice).toHaveTextContent(/not available on this server yet/i);
    expect(screen.queryByTestId('cluster-kpis')).toBeNull();
  });

  it('shows a retryable error state for real failures', async () => {
    loadCluster.mockRejectedValueOnce(new ApiError('boom', { statusCode: 502 }));

    render(ClusterPage);

    const error = await screen.findByTestId('cluster-load-error');
    expect(error).toHaveAttribute('role', 'alert');
    loadCluster.mockResolvedValue(status());
    await fireEvent.click(screen.getByTestId('cluster-retry'));
    await waitFor(() => expect(screen.getByTestId('cluster-kpi-hosts')).toBeInTheDocument());
  });

  it('labels the Hosts tile so the fraction is readable', async () => {
    render(ClusterPage);
    await screen.findByTestId('cluster-kpi-hosts');
    expect(screen.getByTestId('cluster-kpi-hosts-label')).toHaveTextContent(/^\s*\d+ of \d+ hosts enrolled\s*$/);
  });

  it('keeps the loaded inventory with a banner when a later poll fails, without toasting', async () => {
    render(ClusterPage);
    await screen.findByTestId('cluster-kpi-hosts');

    loadCluster.mockRejectedValue(new ApiError('boom', { statusCode: 502 }));
    await fireEvent.click(screen.getByTestId('cluster-refresh'));

    const banner = await screen.findByTestId('cluster-refresh-error');
    expect(banner).toHaveTextContent('boom');
    // The page content stays; the full error state is only for a first load.
    expect(screen.getByTestId('cluster-kpi-hosts')).toBeInTheDocument();
    expect(screen.queryByTestId('cluster-load-error')).toBeNull();
    expect(loadCluster).toHaveBeenLastCalledWith({ suppressToast: true });

    loadCluster.mockResolvedValue(status());
    await fireEvent.click(screen.getByTestId('cluster-refresh'));
    await waitFor(() => expect(screen.queryByTestId('cluster-refresh-error')).toBeNull());
  });

  it('generates a single-use enrollment command with copy, expiry, and progress', async () => {
    render(ClusterPage);
    await screen.findByTestId('cluster-kpi-hosts');

    await fireEvent.click(screen.getByTestId('cluster-add-host'));

    expect(createEnrollment).toHaveBeenCalledWith('');
    const panel = await screen.findByTestId('cluster-enrollment-panel');
    expect(within(panel).getByTestId('cluster-enrollment-command')).toHaveTextContent('nova-ve enroll --token abc123');
    expect(within(panel).getByText(/CA fingerprint SHA256:aaaa/i)).toBeInTheDocument();
    expect(within(panel).getByTestId('cluster-enrollment-waiting')).toBeInTheDocument();

    const clipboard = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText: clipboard } });
    await fireEvent.click(screen.getByTestId('cluster-enrollment-copy'));
    await waitFor(() => expect(within(panel).getByText('Copied')).toBeInTheDocument());
    expect(clipboard).toHaveBeenCalledWith('nova-ve enroll --token abc123');
  });

  it('names the enrolled host and its failed checks, and retries them via the check endpoint (F8)', async () => {
    // No hosts yet; the command is generated, then the agent enrolls.
    const enrolling = host({
      id: 'host-c',
      name: 'Host C',
      status: 'pending',
      checks: [
        { id: 'identity', state: 'ok' },
        { id: 'runtime', state: 'failed', message: 'KVM module missing' },
        { id: 'overlay', state: 'pending' },
        { id: 'ready', state: 'pending' }
      ]
    });
    loadCluster.mockResolvedValue(status({ hosts: [] }));

    render(ClusterPage);
    await screen.findByTestId('cluster-kpi-hosts');

    await fireEvent.click(screen.getByTestId('cluster-add-host'));
    await screen.findByTestId('cluster-enrollment-panel');

    // The command is consumed and Host C appears — the panel binds to it.
    loadCluster.mockResolvedValue(status({ hosts: [enrolling], pending_enrollments: [] }));
    await fireEvent.click(screen.getByTestId('cluster-refresh'));

    const failed = await screen.findByTestId('cluster-enrollment-failed');
    expect(failed).toHaveTextContent('Host C');
    expect(failed).toHaveTextContent('Runtime discovery');
    expect(failed).toHaveTextContent('KVM module missing');

    checkHost.mockResolvedValue({ ...enrolling });
    await fireEvent.click(within(failed).getByTestId('cluster-enrollment-retry'));
    await waitFor(() => expect(checkHost).toHaveBeenCalledWith('host-c'));
    expect(toast).toHaveBeenCalledWith(expect.stringContaining('Readiness checks'), 'success');
  });

  it('drains through a confirmation that lists blocking dependencies, then shows the drain response dependencies (F5)', async () => {
    loadClusterHost.mockResolvedValue({
      ...host(),
      dependencies: {
        running_nodes: [{ lab_id: 'a.json', node_id: 3, state: 'running' }],
        stored_nodes: [{ lab_id: 'a.json', node_id: 5 }],
        networks: [{ network_uid: 'a.json.2', lab_id: 'a.json', network_id: 2 }]
      }
    });
    drainHost.mockResolvedValue({
      host: { ...host(), drained: true },
      dependencies: {
        running_nodes: [{ lab_id: 'a.json', node_id: 3, state: 'running' }],
        stored_nodes: [],
        networks: [{ network_uid: 'a.json.2', lab_id: 'a.json', network_id: 2 }]
      }
    });

    render(ClusterPage);
    await fireEvent.click(await screen.findByTestId('cluster-host-drain-host-b'));

    const dialog = screen.getByTestId('cluster-drain-confirm');
    expect(within(dialog).getByTestId('cluster-drain-dependencies')).toHaveTextContent('Running devices: #3 (a.json)');
    expect(within(dialog).getByTestId('cluster-drain-dependencies')).toHaveTextContent('Stored device state: #5 (a.json)');
    expect(within(dialog).getByTestId('cluster-drain-dependencies')).toHaveTextContent('Managed networks: a.json.2');

    await fireEvent.click(within(dialog).getByTestId('cluster-drain-confirm-button'));
    await waitFor(() => expect(drainHost).toHaveBeenCalledWith('host-b'));
    expect(toast).toHaveBeenCalledWith(expect.stringContaining('Host B drained'), 'success');

    // F5 — the drain response's dependencies stay visible until dismissed.
    const result = await screen.findByTestId('cluster-drain-result');
    expect(within(result).getByTestId('cluster-drain-result-dependencies')).toHaveTextContent('Running devices: #3 (a.json)');
    await fireEvent.click(within(result).getByTestId('cluster-drain-result-done'));
    expect(screen.queryByTestId('cluster-drain-result')).toBeNull();
  });

  it('returns focus to the row after a drain replaced the opener with Resume (F14)', async () => {
    loadClusterHost.mockResolvedValue({ ...host(), dependencies: null });
    drainHost.mockResolvedValue({ host: { ...host(), drained: true }, dependencies: null });

    render(ClusterPage);
    const drain = await screen.findByTestId('cluster-host-drain-host-b');
    drain.focus();
    await fireEvent.click(drain);
    // After the drain the inventory reports the host drained: Drain is gone.
    loadCluster.mockResolvedValue(status({ hosts: [host({ drained: true })] }));
    await fireEvent.click(await screen.findByTestId('cluster-drain-confirm-button'));

    const result = await screen.findByTestId('cluster-drain-result');
    await waitFor(() => expect(screen.queryByTestId('cluster-host-drain-host-b')).toBeNull());
    await fireEvent.click(within(result).getByTestId('cluster-drain-result-done'));

    await waitFor(() => expect(screen.getByTestId('cluster-host-resume-host-b')).toHaveFocus());
  });

  it('a failed dependency lookup shows an error with retry instead of "no dependencies" (F5)', async () => {
    loadClusterHost.mockRejectedValueOnce(new ApiError('detail lookup failed', { statusCode: 502 }));
    drainHost.mockResolvedValue({ host: { ...host(), drained: true }, dependencies: null });

    render(ClusterPage);
    await fireEvent.click(await screen.findByTestId('cluster-host-drain-host-b'));

    const dialog = screen.getByTestId('cluster-drain-confirm');
    expect(within(dialog).getByTestId('cluster-drain-detail-error')).toHaveTextContent('detail lookup failed');
    expect(within(dialog).queryByText('No dependencies reported for this host.')).toBeNull();

    loadClusterHost.mockResolvedValue({ ...host(), dependencies: null });
    await fireEvent.click(within(dialog).getByTestId('cluster-drain-detail-retry'));
    await waitFor(() => expect(within(dialog).queryByTestId('cluster-drain-detail-error')).toBeNull());
    expect(within(dialog).getByText('No dependencies reported for this host.')).toBeInTheDocument();
  });

  it('drops a stale dependency response that no longer belongs to the open dialog (F5)', async () => {
    let releaseDetail: ((value: ClusterHostDetail) => void) | null = null;
    loadClusterHost.mockImplementationOnce(
      () => new Promise((resolve) => { releaseDetail = resolve as (value: ClusterHostDetail) => void; })
    );
    drainHost.mockResolvedValue({ host: { ...host(), drained: true }, dependencies: null });

    render(ClusterPage);
    await fireEvent.click(await screen.findByTestId('cluster-host-drain-host-b'));
    expect(screen.getByTestId('cluster-drain-confirm')).toBeInTheDocument();

    // The operator closes the dialog for host B before the response lands…
    await fireEvent.click(screen.getByTestId('cluster-drain-cancel'));
    expect(screen.queryByTestId('cluster-drain-confirm')).toBeNull();

    releaseDetail?.({ ...host(), dependencies: { running_nodes: [{ lab_id: 'x', node_id: 9 }] } });
    await vi.advanceTimersByTimeAsync(20);
    // …a late response for the closed host must not resurrect anything.
    expect(screen.queryByTestId('cluster-drain-confirm')).toBeNull();
  });

  it('removal refusal: top-level envelope reason reaches the dialog (F7)', async () => {
    const dependencies = {
      running_nodes: [{ lab_id: 'a.json', node_id: 3, state: 'running' }],
      stored_nodes: [],
      networks: [{ network_uid: 'a.json.2', lab_id: 'a.json', network_id: 2 }]
    };
    // Models the real ClusterError.envelope(): reason at the TOP level —
    // api.ts must surface it, not only data.reason.
    removeHost.mockRejectedValue(new ApiError('Host still has dependencies', {
      statusCode: 409,
      reason: 'host_has_dependencies',
      data: { dependencies }
    }));

    render(ClusterPage);
    await fireEvent.click(await screen.findByTestId('cluster-host-remove-host-b'));

    await fireEvent.click(within(screen.getByTestId('cluster-remove-confirm')).getByTestId('cluster-remove-confirm-button'));

    const error = await screen.findByTestId('cluster-remove-error');
    expect(error).toHaveAttribute('role', 'alert');
    expect(error).toHaveTextContent('Host still has dependencies');
    expect(error).toHaveTextContent('host_has_dependencies');
    expect(error).toHaveTextContent('Running devices: #3 (a.json)');
    expect(error).toHaveTextContent('Managed networks: a.json.2');
    // The dialog stays open so the operator can resolve the dependencies.
    expect(screen.getByTestId('cluster-remove-confirm')).toBeInTheDocument();
  });

  it('resumes a drained host', async () => {
    loadCluster.mockResolvedValue(status({ hosts: [host({ drained: true })] }));
    resumeHost.mockResolvedValue({ host: { ...host(), drained: false } });

    render(ClusterPage);
    await fireEvent.click(await screen.findByTestId('cluster-host-resume-host-b'));

    await waitFor(() => expect(resumeHost).toHaveBeenCalledWith('host-b'));
    expect(toast).toHaveBeenCalledWith(expect.stringContaining('Host B resumed'), 'success');
  });

  it('disables enrollment once the release limit is reached, counting pending commands as slots (F8)', async () => {
    loadCluster.mockResolvedValue(status({
      hosts: [host({ id: 'host-a' }), host({ id: 'host-b' }), host({ id: 'host-c' })],
      limit: 3
    }));

    render(ClusterPage);

    const addButton = await screen.findByTestId('cluster-add-host');
    expect(addButton).toBeDisabled();
    expect(screen.getByTestId('cluster-limit-note')).toHaveTextContent('3 of 3 host slots in use');
    expect(createEnrollment).not.toHaveBeenCalled();
  });

  it('notes when only a single host is enrolled, without calling it disabled (F10)', async () => {
    loadCluster.mockResolvedValue(status({ cluster_enabled: false }));

    render(ClusterPage);

    expect(await screen.findByTestId('cluster-disabled-note')).toHaveTextContent(/Single host/i);
    expect(screen.getByTestId('cluster-disabled-note')).not.toHaveTextContent(/disabled on this server/i);
  });

  it('lists pending enrollment commands with expiry and cancels them to free the slot (F8)', async () => {
    const pending = [{
      enrollment_id: 'enr-9',
      name: 'lab-c host',
      expires_at: Math.floor(NOW / 1000) + 600,
      created_by: 'admin'
    }];
    loadCluster.mockResolvedValue(status({ pending_enrollments: pending }));

    render(ClusterPage);

    const list = await screen.findByTestId('cluster-pending-enrollments');
    expect(within(list).getByText('enr-9')).toBeInTheDocument();
    expect(within(list).getByText('lab-c host')).toBeInTheDocument();
    expect(within(list).getByText(/by admin/)).toBeInTheDocument();
    expect(within(list).getByText(/expires/)).toBeInTheDocument();

    await fireEvent.click(within(list).getByTestId('cluster-pending-cancel-enr-9'));
    await waitFor(() => expect(cancelEnrollment).toHaveBeenCalledWith('enr-9'));
    expect(toast).toHaveBeenCalledWith(expect.stringContaining('host slot is free'), 'success');
  });

  it('attributes the panel to the host the command enrolled, matching any status (F8)', async () => {
    // The command is pending; a *foreign* host appears meanwhile — no bind.
    loadCluster.mockResolvedValue(status({
      hosts: [host()],
      pending_enrollments: [{ enrollment_id: 'enr-1', expires_at: Math.floor(NOW / 1000) + 900 }]
    }));
    render(ClusterPage);
    await screen.findByTestId('cluster-host-host-b');
    await fireEvent.click(screen.getByTestId('cluster-add-host'));
    await screen.findByTestId('cluster-enrollment-panel');
    await waitFor(() => expect(createEnrollment).toHaveBeenCalled());

    // The command is consumed (leaves the pending list) and a new host
    // checks in — even unreachable on its first poll — the panel binds to it.
    loadCluster.mockResolvedValue(status({
      hosts: [host(), host({ id: 'host-new', name: 'Host New', status: 'unreachable' })],
      pending_enrollments: []
    }));
    await fireEvent.click(screen.getByTestId('cluster-refresh'));
    await waitFor(() => expect(screen.queryByTestId('cluster-enrollment-waiting')).toBeNull());
    expect(screen.getByTestId('cluster-host-host-new')).toBeInTheDocument();
    expect(within(screen.getByTestId('cluster-host-host-new')).getByText('Unreachable')).toBeInTheDocument();
  });

  it('marks an unused command that outlived its expiry, instead of waiting forever (F8)', async () => {
    loadCluster.mockResolvedValue(status());
    render(ClusterPage);
    await screen.findByTestId('cluster-kpi-hosts');
    await fireEvent.click(screen.getByTestId('cluster-add-host'));
    // The command renders while pending.
    await screen.findByTestId('cluster-enrollment-panel');

    // 21 minutes later it is gone from the pending list and expired.
    loadCluster.mockResolvedValue(status({ pending_enrollments: [] }));
    vi.setSystemTime(new Date(NOW + 21 * 60_000));
    await fireEvent.click(screen.getByTestId('cluster-refresh'));

    expect(await screen.findByTestId('cluster-enrollment-expired')).toHaveTextContent(/expired unused/i);
  });

  it('shows failing checks and an inline retry on an enrolled degraded host row (F8)', async () => {
    loadCluster.mockResolvedValue(status({
      hosts: [host({
        status: 'degraded',
        checks: [{ id: 'runtime', state: 'failed', message: 'KVM module missing' }]
      })]
    }));
    checkHost.mockResolvedValue(host());

    render(ClusterPage);
    const row = await screen.findByTestId('cluster-host-host-b');
    expect(within(row).getByText('Degraded')).toBeInTheDocument();
    expect(within(row).getByTestId('cluster-host-checks-host-b')).toHaveTextContent('KVM module missing');

    await fireEvent.click(within(row).getByTestId('cluster-host-retry-host-b'));
    await waitFor(() => expect(checkHost).toHaveBeenCalledWith('host-b'));
    expect(toast).toHaveBeenCalledWith(expect.stringContaining('Readiness checks'), 'success');
  });

  it('reads an unreachable host as unknown, never as a real zero (F9)', async () => {
    loadCluster.mockResolvedValue(status({
      hosts: [
        host({ id: 'host-unreachable', status: 'unreachable', stale: true }),
        host({ id: 'host-stale', stale: true }),
      ]
    }));

    render(ClusterPage);

    expect(await screen.findByTestId('cluster-host-devices-host-unreachable')).toHaveTextContent('—');
    expect(screen.getByTestId('cluster-host-devices-host-stale')).toHaveTextContent('—');
    expect(within(screen.getByTestId('cluster-host-host-unreachable')).getByText('Unreachable')).toBeInTheDocument();
    // Drained must not repaint an unreachable host as healthy amber.
    loadCluster.mockResolvedValue(status({
      hosts: [host({ status: 'unreachable', stale: true, drained: true })]
    }));
    await fireEvent.click(screen.getByTestId('cluster-refresh'));
    await waitFor(() => {
      expect(within(screen.getByTestId('cluster-host-host-b')).getByText('Unreachable')).toBeInTheDocument();
      expect(within(screen.getByTestId('cluster-host-host-b')).queryByText('Drained')).toBeNull();
    });
  });

  it('says how many hosts contribute to the KPIs and keeps stale reservations counted (F9)', async () => {
    loadCluster.mockResolvedValue(status({
      hosts: [
        host(),
        host({ id: 'host-stale', stale: true,
          resources: { ...host().resources!, running_nodes: 5, cpu_reserved: 4, ram_reserved_mb: 2048 } })
      ]
    }));

    render(ClusterPage);

    await waitFor(() => expect(screen.getByTestId('cluster-kpi-hosts')).toHaveTextContent('2 / 3'));
    // Reservations survive a stale sample; running devices does not.
    expect(screen.getByTestId('cluster-kpi-reserved')).toHaveTextContent('6');
    expect(screen.getByTestId('cluster-kpi-running')).toHaveTextContent('3');
    expect(screen.getByTestId('cluster-kpi-reporting')).toHaveTextContent('1 of 2 hosts');
  });
});
