// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * #767 — the config-restore approval row of the profile's approvals group:
 * the token's request surfaces the archive identity, review digest,
 * consistency, action counts, node state, effects and (once applied) the
 * outcome — metadata only, never configuration payload. The decision POSTs
 * to the config-restore-approvals route exactly like the other operations.
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import LabApprovalPanel from '$lib/components/profile/LabApprovalPanel.svelte';

const { request } = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock('$lib/api', () => ({ apiRequest: request }));

const DIGEST = 'ab'.repeat(32);

function restoreApproval(overrides: Record<string, unknown> = {}) {
  return {
    id: 'restore-review-1',
    state: 'pending',
    credential_name: 'Training client',
    credential_id: 'public-prefix',
    lab: '/Training/lab.json',
    lab_id: 'lab-uuid',
    lab_name: 'lab.json',
    revision: 7,
    node_id: 4,
    node_name: 'Router A',
    node_type: 'qemu',
    node_template: 'vyos',
    node_image: 'vyos-2026.11.20-0016-rolling-clean',
    stopped: true,
    archive: {
      name: '20261220T120000Z-stopped.tar',
      manifest_sha256: 'aa'.repeat(32),
      template: 'vyos',
      image: 'vyos-old',
      consistency: 'crash-consistent'
    },
    counts: { create: 1, replace: 1, unchanged: 0, disk_only: 1 },
    acknowledged: true,
    review_digest: DIGEST,
    effects: {
      requires_stopped: true,
      downtime:
        'The node must stay stopped while the restore writes its configuration; plan for node downtime.',
      summary:
        '1 file(s) would be replaced; 1 would be created; 0 already match; 1 disk-only file(s) would be left untouched.'
    },
    files: [
      {
        path: 'config.boot',
        action: 'replace',
        deletes: false,
        current: { fs: '/dev/sda3', disk_path: '/p', bytes: 120, sha256: '11'.repeat(32), member: null },
        archive: { fs: '/dev/sda3', disk_path: '/p', bytes: 130, sha256: '22'.repeat(32), member: 'config.boot' }
      },
      {
        path: 'old.conf',
        action: 'disk_only',
        deletes: false,
        current: { fs: '/dev/sda3', disk_path: '/p', bytes: 10, sha256: '33'.repeat(32), member: null },
        archive: null
      }
    ],
    created_at: '2026-12-22T12:00:00Z',
    expires_at: new Date(Date.now() + 5 * 60_000).toISOString(),
    ...overrides
  };
}

describe('LabApprovalPanel restore operation (#767)', () => {
  beforeEach(() => request.mockReset());

  it('lists a pending restore request with archive, digest, counts, node state and effects', async () => {
    request.mockResolvedValueOnce({ data: { approvals: [restoreApproval()] } });
    request.mockResolvedValue({ data: { approvals: [] } });
    const { container } = render(LabApprovalPanel, { props: { operation: 'restore' } });

    expect(
      screen.getByRole('heading', { level: 3, name: 'Configuration restore approvals' })
    ).toBeTruthy();
    expect(
      (await screen.findByTestId('lab-approvals-restore-pending')).textContent
    ).toContain('1 request');
    expect(screen.getByText('/Training/lab.json · Router A · node 4 · stopped')).toBeTruthy();

    container.querySelector('details')!.open = true;
    const row = screen.getByTestId('lab-approvals-restore');
    // Archive identity, review digest and consistency.
    expect(row.textContent).toContain('20261220T120000Z-stopped.tar');
    expect(row.textContent).toContain('aa'.repeat(32));
    expect(row.textContent).toContain(DIGEST);
    expect(row.textContent).toContain('crash-consistent');
    // Action counts and the acknowledged mismatch.
    expect(row.textContent).toContain('create 1');
    expect(row.textContent).toContain('replace 1');
    expect(row.textContent).toContain('disk only 1');
    expect(row.textContent).toContain('Acknowledged');
    // Effects: downtime and the count-driven summary.
    expect(row.textContent).toContain('plan for node downtime');
    expect(row.textContent).toContain('1 file(s) would be replaced');
    // Per-file actions are metadata only (path + action, no content).
    expect(row.textContent).toContain('config.boot · replace');
    expect(row.textContent).toContain('old.conf · disk_only (left untouched)');
    expect(row.textContent).not.toContain('set interfaces ethernet');

    await fireEvent.click(screen.getByRole('button', { name: 'Approve restore' }));
    await waitFor(() => {
      expect(request).toHaveBeenCalledWith('/labs/_/config-restore-approvals/restore-review-1/decision', {
        method: 'POST',
        body: { approve: true },
        suppressToast: true
      });
    });
    expect((await screen.findByRole('status')).textContent).toContain('Configuration restore approved');
  });

  it('denies a restore request through the same decision route', async () => {
    request.mockResolvedValueOnce({ data: { approvals: [restoreApproval()] } });
    request.mockResolvedValue({ data: { approvals: [] } });
    const { container } = render(LabApprovalPanel, { props: { operation: 'restore' } });
    await screen.findByText('/Training/lab.json · Router A · node 4 · stopped');
    container.querySelector('details')!.open = true;

    await fireEvent.click(screen.getByRole('button', { name: 'Deny request' }));
    await waitFor(() => {
      expect(request).toHaveBeenCalledWith('/labs/_/config-restore-approvals/restore-review-1/decision', {
        method: 'POST',
        body: { approve: false },
        suppressToast: true
      });
    });
  });

  it('renders the recorded apply outcome metadata when the list carries it', async () => {
    request.mockResolvedValue({
      data: {
        approvals: [
          restoreApproval({
            apply: {
              status: 200,
              outcome: 'restored',
              reason: null,
              counts: { create: 1, replace: 1, unchanged: 0, disk_only: 1 }
            }
          })
        ]
      }
    });
    const { container } = render(LabApprovalPanel, { props: { operation: 'restore' } });
    await screen.findByText('/Training/lab.json · Router A · node 4 · stopped');
    container.querySelector('details')!.open = true;
    const outcome = screen.getByTestId('lab-approvals-restore-apply');
    expect(outcome.textContent).toContain('restored');
    expect(outcome.textContent).toContain('HTTP 200');
    expect(outcome.textContent).toContain('replaced 1');
    expect(outcome.textContent).toContain('created 1');
  });

  it('surfaces an apply failure outcome with its typed reason', async () => {
    request.mockResolvedValue({
      data: {
        approvals: [
          restoreApproval({
            apply: { status: 409, outcome: 'failed', reason: 'node_running', counts: null }
          })
        ]
      }
    });
    const { container } = render(LabApprovalPanel, { props: { operation: 'restore' } });
    await screen.findByText('/Training/lab.json · Router A · node 4 · stopped');
    container.querySelector('details')!.open = true;
    const outcome = screen.getByTestId('lab-approvals-restore-apply');
    expect(outcome.textContent).toContain('failed');
    expect(outcome.textContent).toContain('node_running');
  });

  it('ignores decided restore approvals, which leave the pending list', async () => {
    request.mockResolvedValue({
      data: { approvals: [restoreApproval({ state: 'applied' })] }
    });
    render(LabApprovalPanel, { props: { operation: 'restore' } });
    await screen.findByText('No pending requests.');
    expect(screen.queryByTestId('lab-approvals-restore-pending')).toBeNull();
  });
});


describe('LabApprovalPanel NVRAM restore operation (#796 task 16)', () => {
  beforeEach(() => request.mockReset());

  const REVIEW_DIGEST = 'cd'.repeat(32);

  function nvramApproval(overrides: Record<string, unknown> = {}) {
    return {
      id: 'nvram-review-1',
      operation: 'nvram_restore',
      state: 'pending',
      credential_name: 'Training client',
      credential_id: 'public-prefix',
      lab: '/Training/lab.json',
      lab_id: 'lab-uuid',
      lab_name: 'lab.json',
      revision: 7,
      node_id: 4,
      node_name: 'Router A',
      node_type: 'iol',
      node_template: 'iol',
      node_image: 'L3-ADVENTERPRISE',
      stopped: true,
      archive: {
        name: '20261220T120000Z-pre-change.tar',
        manifest_sha256: 'aa'.repeat(32),
        template: null,
        image: null,
        consistency: 'legacy-imported'
      },
      counts: { create: 1, replace: 2, unchanged: 1, delete: 1 },
      acknowledged: true,
      review_digest: REVIEW_DIGEST,
      effects: {
        requires_stopped: true,
        downtime: 'Keep the node stopped while the selection changes; the selected recovery point is applied on the next Saved boot.',
        summary: '3 NVRAM component(s) would change on the next Saved boot; 1 would stay as they are. 1 current component(s) have no counterpart in the point.'
      },
      files: [
        {
          path: 'nvram',
          action: 'replace',
          deletes: false,
          current: { fs: null, disk_path: 'nvram', bytes: 4096, sha256: '11'.repeat(32), member: null },
          archive: { fs: null, disk_path: null, bytes: 2048, sha256: 'cc'.repeat(32), member: 'files/nvram' }
        },
        {
          path: 'startup',
          action: 'create',
          deletes: false,
          current: null,
          archive: { fs: null, disk_path: null, bytes: 512, sha256: 'dd'.repeat(32), member: 'files/startup' }
        },
        {
          path: 'private-config',
          action: 'replace',
          deletes: true,
          current: { fs: null, disk_path: 'private-config', bytes: 64, sha256: '22'.repeat(32), member: null },
          archive: null
        }
      ],
      created_at: '2026-12-22T12:00:00Z',
      expires_at: new Date(Date.now() + 5 * 60_000).toISOString(),
      ...overrides
    };
  }

  it('lists an NVRAM restore request with operation title, archive identity, component actions/deletes and next-Saved effects', async () => {
    request.mockResolvedValueOnce({ data: { approvals: [nvramApproval()] } });
    request.mockResolvedValue({ data: { approvals: [] } });
    const { container } = render(LabApprovalPanel, { props: { operation: 'restore' } });

    expect(
      (await screen.findByTestId('lab-approvals-restore-pending')).textContent
    ).toContain('1 request');
    expect(screen.getByText('/Training/lab.json · Router A · node 4 · stopped')).toBeTruthy();
    container.querySelector('details')!.open = true;
    const row = screen.getByTestId('lab-approvals-restore');

    // NVRAM operation title and archive identity.
    expect(row.textContent).toContain('NVRAM restore');
    expect(row.textContent).toContain('20261220T120000Z-pre-change.tar');
    expect(row.textContent).toContain('aa'.repeat(32));
    expect(row.textContent).toContain('legacy-imported');
    expect(row.textContent).toContain(REVIEW_DIGEST);
    expect(row.textContent).toContain('Acknowledged');
    // Action counts: create/replace/unchanged/delete, no QEMU disk-only axis.
    expect(row.textContent).toContain('create 1');
    expect(row.textContent).toContain('replace 2');
    expect(row.textContent).toContain('delete 1');
    expect(row.textContent).not.toContain('disk only');
    // Generic component rendering: path + action + delete annotation, no
    // QEMU disk-path assumptions.
    expect(row.textContent).toContain('nvram · replace');
    expect(row.textContent).toContain('startup · create');
    expect(row.textContent).toContain('private-config · replace (deleted');
    expect(row.textContent).not.toContain('/dev/sda');
    // Effects: downtime and the explicit next-Saved instruction.
    expect(row.textContent).toContain('Keep the node stopped');
    expect(row.textContent).toContain('next Saved boot');

    await fireEvent.click(screen.getByRole('button', { name: 'Approve NVRAM restore' }));
    await waitFor(() => {
      expect(request).toHaveBeenCalledWith('/labs/_/config-restore-approvals/nvram-review-1/decision', {
        method: 'POST',
        body: { approve: true },
        suppressToast: true
      });
    });
    expect((await screen.findByRole('status')).textContent).toContain('NVRAM restore approved');
  });

  it('renders the NVRAM apply outcome without QEMU restore wording', async () => {
    request.mockResolvedValue({
      data: {
        approvals: [
          nvramApproval({
            apply: {
              status: 200,
              outcome: 'selected',
              reason: null,
              counts: { create: 1, replace: 2, unchanged: 1, delete: 1 }
            }
          })
        ]
      }
    });
    const { container } = render(LabApprovalPanel, { props: { operation: 'restore' } });
    await screen.findByText('/Training/lab.json · Router A · node 4 · stopped');
    container.querySelector('details')!.open = true;
    const outcome = screen.getByTestId('lab-approvals-restore-apply');
    expect(outcome.textContent).toContain('selected');
    expect(outcome.textContent).toContain('HTTP 200');
    expect(outcome.textContent).toContain('replaced 2');
    expect(outcome.textContent).toContain('created 1');
    expect(outcome.textContent).not.toContain('restored');
  });

  it('surfaces a refused NVRAM apply with its typed reason', async () => {
    request.mockResolvedValue({
      data: {
        approvals: [
          nvramApproval({
            apply: { status: 409, outcome: 'failed', reason: 'node_running', counts: null }
          })
        ]
      }
    });
    const { container } = render(LabApprovalPanel, { props: { operation: 'restore' } });
    await screen.findByText('/Training/lab.json · Router A · node 4 · stopped');
    container.querySelector('details')!.open = true;
    const outcome = screen.getByTestId('lab-approvals-restore-apply');
    expect(outcome.textContent).toContain('failed');
    expect(outcome.textContent).toContain('node_running');
  });
});
