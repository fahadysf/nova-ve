// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import NvramRecoveryDialog from './NvramRecoveryDialog.svelte';
import NvramRecoveryDialogHarness from './NvramRecoveryDialogHarness.svelte';
import type {
  NvramComparison,
  NvramRecoveryPoint,
  NvramRestoreReview
} from '$lib/services/nvramRecoveryPoints';

const listNvramRecoveryPointsMock = vi.fn();
const captureNvramRecoveryPointMock = vi.fn();
const deleteNvramRecoveryPointMock = vi.fn();
const compareNvramRecoveryPointsMock = vi.fn();
const reviewNvramRecoveryRestoreMock = vi.fn();
const restoreNvramRecoveryPointMock = vi.fn();

vi.mock('$lib/services/nvramRecoveryPoints', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/nvramRecoveryPoints')>();
  return {
    ...actual,
    listNvramRecoveryPoints: (...args: unknown[]) => listNvramRecoveryPointsMock(...args),
    captureNvramRecoveryPoint: (...args: unknown[]) => captureNvramRecoveryPointMock(...args),
    deleteNvramRecoveryPoint: (...args: unknown[]) => deleteNvramRecoveryPointMock(...args),
    compareNvramRecoveryPoints: (...args: unknown[]) => compareNvramRecoveryPointsMock(...args),
    reviewNvramRecoveryRestore: (...args: unknown[]) => reviewNvramRecoveryRestoreMock(...args),
    restoreNvramRecoveryPoint: (...args: unknown[]) => restoreNvramRecoveryPointMock(...args)
  };
});

const LAB = 'folder/demo.json';
const NODE = { labId: LAB, nodeId: 3, nodeName: 'core-r1', nodeStopped: true };

function point(overrides: Partial<NvramRecoveryPoint> = {}): NvramRecoveryPoint {
  return {
    name: '20261220T120000Z-pre-change.tar',
    label: 'pre-change',
    captured_at: '2026-12-20T12:00:00Z',
    bytes: 4096,
    sha256: 'aa'.repeat(32),
    manifest_sha256: 'bb'.repeat(32),
    files: [
      { name: 'nvram', member: 'files/nvram', component: 'nvram', bytes: 2048, sha256: 'cc'.repeat(32) },
      { name: 'startup', member: 'files/startup', component: 'startup', bytes: 512, sha256: 'dd'.repeat(32) }
    ],
    legacy_source: false,
    legacy: false,
    valid: true,
    active: false,
    ...overrides
  };
}

function renderDialog(props: Record<string, unknown> = {}) {
  return render(NvramRecoveryDialog, { props: { ...NODE, ...props } });
}

describe('NvramRecoveryDialog (#796)', () => {
  beforeEach(() => {
    listNvramRecoveryPointsMock.mockReset();
    captureNvramRecoveryPointMock.mockReset();
    deleteNvramRecoveryPointMock.mockReset();
    compareNvramRecoveryPointsMock.mockReset();
    reviewNvramRecoveryRestoreMock.mockReset();
    restoreNvramRecoveryPointMock.mockReset();
  });

  it('loads the history and renders label, name, time, bytes, components and the active badge', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue([
      point({ name: '20261221T080000Z-current.tar', label: 'current', active: true }),
      point()
    ]);
    renderDialog();

    const dialog = screen.getByRole('dialog', { name: 'NVRAM recovery points for core-r1' });
    expect(listNvramRecoveryPointsMock).toHaveBeenCalledWith(LAB, 3);
    const rows = await within(dialog).findAllByTestId('nvram-recovery-row');
    expect(rows).toHaveLength(2);

    const active = rows[0];
    expect(active.textContent).toContain('current');
    expect(active.textContent).toContain('20261221T080000Z-current.tar');
    expect(active.textContent).toContain('Active');

    const inactive = rows[1];
    expect(inactive.textContent).toContain('pre-change');
    expect(inactive.textContent).toContain('20261220T120000Z-pre-change.tar');
    expect(inactive.textContent).toContain('4.0 KB');
    expect(inactive.textContent).toContain('2 components');
  });

  it('marks legacy imports and shows the invalid-archive state without fake metadata', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue([
      point({
        name: 'iol nvram',
        label: 'Legacy snapshot',
        legacy: true,
        legacy_source: true,
        active: true
      }),
      { name: 'corrupt-20261219.tar', valid: false, active: false } as NvramRecoveryPoint
    ]);
    renderDialog();

    const rows = await screen.findAllByTestId('nvram-recovery-row');
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain('Legacy');
    expect(rows[0].textContent).toContain('Legacy snapshot');
    expect(rows[1].textContent).toContain('Invalid archive');
    expect(rows[1].textContent).toContain('corrupt-20261219.tar');
    expect(rows[1].textContent).not.toContain('components');
    expect(rows[1].textContent).not.toContain('4.0 KB');
  });

  it('captures a trimmed label and reloads the history; a blank label sends null', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue([point()]);
    captureNvramRecoveryPointMock.mockResolvedValue(point());
    renderDialog();
    await screen.findAllByTestId('nvram-recovery-row');

    const input = screen.getByTestId('nvram-capture-label');
    await fireEvent.input(input, { target: { value: '  before upgrade  ' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Capture recovery point' }));
    await waitFor(() =>
      expect(captureNvramRecoveryPointMock).toHaveBeenCalledWith(LAB, 3, 'before upgrade')
    );
    await waitFor(() => expect(listNvramRecoveryPointsMock).toHaveBeenCalledTimes(2));

    captureNvramRecoveryPointMock.mockClear();
    await fireEvent.input(input, { target: { value: '   ' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Capture recovery point' }));
    await waitFor(() => expect(captureNvramRecoveryPointMock).toHaveBeenCalledWith(LAB, 3, null));
  });

  it('disables capture while the node is running and explains why', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue([point()]);
    renderDialog({ nodeStopped: false });
    await screen.findAllByTestId('nvram-recovery-row');

    expect(
      (screen.getByRole('button', { name: 'Capture recovery point' }) as HTMLButtonElement)
        .disabled
    ).toBe(true);
    expect(screen.getByTestId('nvram-capture-running-note').textContent).toContain('Stop the node');
  });

  it('points the download link at the versioned archive URL', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue([point()]);
    renderDialog();
    const rows = await screen.findAllByTestId('nvram-recovery-row');

    const link = within(rows[0]).getByRole('link', { name: 'Download' });
    expect(link.getAttribute('href')).toBe(
      `/api/labs/${LAB}/nodes/3/nvram-recovery-points/${encodeURIComponent('20261220T120000Z-pre-change.tar')}`
    );
    expect(link.getAttribute('download')).toBe('20261220T120000Z-pre-change.tar');
  });

  it('asks inline confirmation naming the point before deleting an inactive point, and reloads after', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue([
      point({ active: true }),
      point({ name: 'b.tar', label: 'older' })
    ]);
    deleteNvramRecoveryPointMock.mockResolvedValue(undefined);
    renderDialog();
    const rows = await screen.findAllByTestId('nvram-recovery-row');

    const inactive = rows[1];
    await fireEvent.click(within(inactive).getByRole('button', { name: 'Delete' }));
    const warning = await within(inactive).findByTestId('nvram-delete-confirm');
    expect(warning.textContent).toContain('b.tar');
    expect(warning.textContent).toMatch(/cannot be undone/);
    expect(deleteNvramRecoveryPointMock).not.toHaveBeenCalled();

    // Cancel dismisses the confirmation without deleting.
    await fireEvent.click(within(inactive).getByRole('button', { name: 'Cancel' }));
    expect(within(inactive).queryByTestId('nvram-delete-confirm')).toBeNull();
    expect(deleteNvramRecoveryPointMock).not.toHaveBeenCalled();

    // Confirming deletes and reloads the history.
    await fireEvent.click(within(inactive).getByRole('button', { name: 'Delete' }));
    await within(inactive).findByTestId('nvram-delete-confirm');
    await fireEvent.click(
      within(inactive).getByRole('button', { name: 'Delete permanently' })
    );
    await waitFor(() => expect(deleteNvramRecoveryPointMock).toHaveBeenCalledWith(LAB, 3, 'b.tar'));
    await waitFor(() => expect(listNvramRecoveryPointsMock).toHaveBeenCalledTimes(2));
  });

  it('shows a Deleting… busy state on the row and disables conflicting actions until completion', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue([
      point({ active: true }),
      point({ name: 'b.tar' }),
      point({ name: 'c.tar' })
    ]);
    let resolveDelete!: () => void;
    deleteNvramRecoveryPointMock.mockImplementation(
      () => new Promise<void>((resolve) => { resolveDelete = resolve; })
    );
    renderDialog();
    const rows = await screen.findAllByTestId('nvram-recovery-row');

    await fireEvent.click(within(rows[2]).getByRole('button', { name: 'Delete' }));
    await fireEvent.click(within(rows[2]).getByRole('button', { name: 'Delete permanently' }));

    // The row being deleted shows its busy state…
    expect(await within(rows[2]).findByText('Deleting…')).toBeTruthy();
    // …and conflicting actions stay disabled while the delete is in flight.
    expect(
      (screen.getByRole('button', { name: 'Capture recovery point' }) as HTMLButtonElement).disabled
    ).toBe(true);
    expect(
      (within(rows[1]).getByRole('button', { name: 'Delete' }) as HTMLButtonElement).disabled
    ).toBe(true);

    // Late completion reloads and clears the busy state.
    resolveDelete();
    await waitFor(() => expect(listNvramRecoveryPointsMock).toHaveBeenCalledTimes(2));
    // The reload replaces the row elements, so query fresh nodes afterwards.
    const reloadedRows = await screen.findAllByTestId('nvram-recovery-row');
    await waitFor(() =>
      expect(within(reloadedRows[2]).queryByText('Deleting…')).toBeNull()
    );
    expect(
      (screen.getByRole('button', { name: 'Capture recovery point' }) as HTMLButtonElement).disabled
    ).toBe(false);
  });

  it('keeps the delete button disabled on the active point', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue([point({ active: true })]);
    renderDialog();
    const rows = await screen.findAllByTestId('nvram-recovery-row');
    const button = within(rows[0]).getByRole('button', { name: 'Delete' }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
  });

  it('shows the load error as an accessible alert without fabricated history', async () => {
    listNvramRecoveryPointsMock.mockRejectedValue(new Error('store exploded'));
    renderDialog();

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('store exploded');
    expect(screen.queryByTestId('nvram-recovery-row')).toBeNull();
  });

  it('keeps the existing history when capture or delete fails', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue([point()]);
    captureNvramRecoveryPointMock.mockRejectedValue(new Error('node still running'));
    renderDialog();
    await screen.findAllByTestId('nvram-recovery-row');

    await fireEvent.input(screen.getByTestId('nvram-capture-label'), { target: { value: 'x' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Capture recovery point' }));
    const alert = await screen.findByTestId('nvram-capture-error');
    expect(alert.textContent).toContain('node still running');
    // The failed capture neither cleared the history nor stopped the input.
    expect(screen.getAllByTestId('nvram-recovery-row')).toHaveLength(1);
    expect((screen.getByTestId('nvram-capture-label') as HTMLInputElement).value).toBe('x');

    deleteNvramRecoveryPointMock.mockRejectedValue(new Error('delete refused'));
    await fireEvent.click(
      within(screen.getByTestId('nvram-recovery-row')).getByRole('button', { name: 'Delete' })
    );
    await fireEvent.click(
      within(screen.getByTestId('nvram-recovery-row')).getByRole('button', {
        name: 'Delete permanently'
      })
    );
    const deleteAlert = await screen.findByTestId('nvram-delete-error');
    expect(deleteAlert.textContent).toContain('delete refused');
    expect(screen.getAllByTestId('nvram-recovery-row')).toHaveLength(1);
  });

  it('closes via the close button and the Escape key, returning focus outside', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue([]);
    const outside = document.createElement('button');
    outside.textContent = 'outside';
    document.body.appendChild(outside);
    outside.focus();
    try {
      render(NvramRecoveryDialogHarness, { props: NODE });
      await screen.findByText('No NVRAM recovery points for this node yet.');
      await waitFor(() =>
        expect(screen.getByRole('dialog').contains(document.activeElement)).toBe(true)
      );

      await fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(screen.getByTestId('close-count').textContent).toBe('1');
      expect(document.activeElement).toBe(outside);
    } finally {
      outside.remove();
    }
  });

  it('ignores late list and capture resolutions after close', async () => {
    let resolveList!: (value: NvramRecoveryPoint[]) => void;
    listNvramRecoveryPointsMock.mockImplementation(
      () => new Promise<NvramRecoveryPoint[]>((resolve) => { resolveList = resolve; })
    );
    let resolveCapture!: (value: NvramRecoveryPoint) => void;
    captureNvramRecoveryPointMock.mockImplementation(
      () => new Promise<NvramRecoveryPoint>((resolve) => { resolveCapture = resolve; })
    );
    render(NvramRecoveryDialogHarness, { props: NODE });
    expect(listNvramRecoveryPointsMock).toHaveBeenCalledTimes(1);
    const dialog = await screen.findByRole('dialog');

    // Start a capture so its late resolution is covered too.
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Capture recovery point' }));
    expect(captureNvramRecoveryPointMock).toHaveBeenCalledTimes(1);

    await fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    resolveList([point()]);
    resolveCapture(point());
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.queryByTestId('nvram-recovery-row')).toBeNull();
    expect(screen.getByTestId('captured-count').textContent).toBe('0');
    expect(screen.getByTestId('close-count').textContent).toBe('1');
  });
});

describe('NvramRecoveryDialog compare and restore (#796 task 16)', () => {
  beforeEach(() => {
    listNvramRecoveryPointsMock.mockReset();
    captureNvramRecoveryPointMock.mockReset();
    deleteNvramRecoveryPointMock.mockReset();
    compareNvramRecoveryPointsMock.mockReset();
    reviewNvramRecoveryRestoreMock.mockReset();
    restoreNvramRecoveryPointMock.mockReset();
  });

  const POINT_A = '20261219T080000Z-oldest.tar';
  const POINT_B = '20261220T120000Z-pre-change.tar';
  const POINT_C = '20261221T080000Z-current.tar';

  function history() {
    return [
      point({ name: POINT_C, label: 'current', active: true }),
      point({ name: POINT_B, label: 'pre-change' }),
      point({ name: POINT_A, label: 'oldest' })
    ];
  }

  function comparison(): NvramComparison {
    const side = (component: string, bytes: number, sha256: string) => ({
      name: component,
      component,
      bytes,
      sha256
    });
    return {
      left: { name: POINT_B, sha256: 'aa'.repeat(32), manifest_sha256: 'ab'.repeat(32) },
      right: { name: POINT_C, sha256: 'bb'.repeat(32), manifest_sha256: 'bc'.repeat(32) },
      components: [
        { component: 'nvram', status: 'changed', left: side('nvram', 2048, 'c1'.repeat(32)), right: side('nvram', 4096, 'c2'.repeat(32)) },
        { component: 'startup', status: 'removed', left: side('startup', 512, 'dd'.repeat(32)), right: null },
        { component: 'vlan.dat', status: 'added', left: null, right: side('vlan.dat', 128, 'ee'.repeat(32)) },
        { component: 'private-config', status: 'unchanged', left: side('private-config', 64, 'ff'.repeat(32)), right: side('private-config', 64, 'ff'.repeat(32)) }
      ]
    };
  }

  function pointMeta(name: string, overrides: Record<string, unknown> = {}) {
    return {
      name,
      label: 'pre-change',
      captured_at: '2026-12-20T12:00:00Z',
      bytes: 4096,
      sha256: 'aa'.repeat(32),
      manifest_sha256: 'bb'.repeat(32),
      legacy_source: false,
      ...overrides
    };
  }

  function review(overrides: Partial<NvramRestoreReview> = {}): NvramRestoreReview {
    return {
      selected: pointMeta(POINT_B),
      active: pointMeta(POINT_C, { label: 'current' }),
      current_files: [
        { name: 'nvram', member: 'files/nvram', component: 'nvram', bytes: 4096, sha256: '11'.repeat(32) },
        { name: 'private-config', member: 'files/private-config', component: 'private-config', bytes: 64, sha256: '22'.repeat(32) }
      ],
      components: [
        { name: 'nvram', member: 'files/nvram', component: 'nvram', bytes: 2048, sha256: 'cc'.repeat(32), action: 'replace', omitted: false },
        { name: 'startup', member: 'files/startup', component: 'startup', bytes: 512, sha256: 'dd'.repeat(32), action: 'create', omitted: false },
        { name: 'private-config', member: 'files/private-config', component: 'private-config', bytes: 64, sha256: 'ff'.repeat(32), action: 'unchanged', omitted: false },
        { name: 'vlan.dat', member: 'files/vlan.dat', component: 'vlan.dat', bytes: 128, sha256: 'ee'.repeat(32), action: 'replace', omitted: true }
      ],
      mismatches: [{ kind: 'image', archive: 'iol-2024', current: 'iol-2025' }],
      provenance: {},
      acknowledged: false,
      next_boot: 'Saved',
      downtime: 'Keep the node stopped while the selection changes; the selected recovery point is applied on the next Saved boot.',
      acknowledge_required: true,
      review_digest: '11'.repeat(32),
      ...overrides
    };
  }

  it('selects exactly two points for comparison; a third selection replaces the oldest', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue(history());
    renderDialog();
    await screen.findAllByTestId('nvram-recovery-row');

    const boxes = screen.getAllByRole('checkbox');
    expect(boxes).toHaveLength(3);
    const compareButton = screen.getByRole('button', { name: 'Compare' }) as HTMLButtonElement;
    expect(compareButton.disabled).toBe(true);

    // Oldest-first order: the two earliest selections are baseline/candidate.
    await fireEvent.click(boxes[2]); // POINT_A
    await fireEvent.click(boxes[1]); // POINT_B
    expect(compareButton.disabled).toBe(false);

    // A third check drops the oldest selection, deterministically.
    await fireEvent.click(boxes[0]); // POINT_C replaces POINT_A
    compareNvramRecoveryPointsMock.mockResolvedValue(comparison());
    await fireEvent.click(compareButton);
    await waitFor(() =>
      expect(compareNvramRecoveryPointsMock).toHaveBeenCalledWith(LAB, 3, POINT_B, POINT_C)
    );

    // Deselecting one of the two disables Compare again.
    compareNvramRecoveryPointsMock.mockClear();
    await fireEvent.click(screen.getAllByRole('checkbox')[1]);
    expect((screen.getByRole('button', { name: 'Compare' }) as HTMLButtonElement).disabled).toBe(true);
    expect(compareNvramRecoveryPointsMock).not.toHaveBeenCalled();
  });

  it('renders the per-side comparison entries: both hashes for changed, absent for the missing side', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue(history());
    renderDialog();
    const boxes = await screen.findAllByRole('checkbox');
    await fireEvent.click(boxes[2]);
    await fireEvent.click(boxes[1]);
    compareNvramRecoveryPointsMock.mockResolvedValue(comparison());
    await fireEvent.click(screen.getByRole('button', { name: 'Compare' }));

    const result = await screen.findByTestId('nvram-compare-result');
    const rows = await within(result).findAllByTestId('nvram-compare-row');
    expect(rows).toHaveLength(4);
    expect(rows[0].textContent).toContain('nvram');
    expect(rows[0].textContent).toContain('changed');
    expect(rows[0].textContent).toContain('2.0 KB');
    expect(rows[0].textContent).toContain('c1'.repeat(32));
    expect(rows[0].textContent).toContain('4.0 KB');
    expect(rows[0].textContent).toContain('c2'.repeat(32));
    expect(rows[1].textContent).toContain('startup');
    expect(rows[1].textContent).toContain('removed');
    expect(rows[1].textContent).toContain('dd'.repeat(32));
    expect(rows[1].textContent).toContain('absent');
    expect(rows[2].textContent).toContain('vlan.dat');
    expect(rows[2].textContent).toContain('added');
    expect(rows[2].textContent).toContain('ee'.repeat(32));
    expect(rows[2].textContent).toContain('absent');
    expect(rows[3].textContent).toContain('private-config');
    expect(rows[3].textContent).toContain('unchanged');
    expect(rows[3].textContent).toContain('ff'.repeat(32));
  });

  it('keeps the history visible when the comparison fails', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue(history());
    renderDialog();
    const boxes = await screen.findAllByRole('checkbox');
    await fireEvent.click(boxes[2]);
    await fireEvent.click(boxes[1]);
    compareNvramRecoveryPointsMock.mockRejectedValue(new Error('points diverged'));
    await fireEvent.click(screen.getByRole('button', { name: 'Compare' }));

    const alert = await screen.findByTestId('nvram-compare-error');
    expect(alert.textContent).toContain('points diverged');
    expect(screen.getAllByTestId('nvram-recovery-row')).toHaveLength(3);
  });

  it('reviews a point: selected/active/current metadata, component effects, warnings, downtime and next-Saved guidance', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue(history());
    reviewNvramRecoveryRestoreMock.mockResolvedValue(review());
    renderDialog();
    const rows = await screen.findAllByTestId('nvram-recovery-row');

    await fireEvent.click(within(rows[1]).getByRole('button', { name: 'Review pre-change' }));
    await waitFor(() =>
      expect(reviewNvramRecoveryRestoreMock).toHaveBeenCalledWith(LAB, 3, POINT_B, false)
    );

    const view = await screen.findByTestId('nvram-restore-review');
    // Selected point identity and digest.
    expect(within(view).getByTestId('nvram-review-selected').textContent).toContain(POINT_B);
    expect(within(view).getByTestId('nvram-review-selected').textContent).toContain('aa'.repeat(32));
    // Active point identity and digest.
    expect(within(view).getByTestId('nvram-review-active').textContent).toContain(POINT_C);
    expect(within(view).getByTestId('nvram-review-active').textContent).toContain('aa'.repeat(32));
    // The node's current state is summarised by identity and digest only.
    const current = within(view).getByTestId('nvram-review-current');
    expect(current.textContent).toContain('nvram');
    expect(current.textContent).toContain('11'.repeat(32));
    // Component effects: create/replace/unchanged plus omitted (delete) rows.
    const effects = within(view).getByTestId('nvram-review-components');
    expect(effects.textContent).toContain('nvram · replace');
    expect(effects.textContent).toContain('startup · create');
    expect(effects.textContent).toContain('private-config · unchanged');
    expect(effects.textContent).toContain('vlan.dat · replace (deleted');
    // Compatibility warnings, downtime and the explicit next-Saved guidance.
    expect(within(view).getByTestId('nvram-review-mismatches').textContent).toContain('image');
    expect(within(view).getByTestId('nvram-review-mismatches').textContent).toContain('iol-2024');
    expect(within(view).getByTestId('nvram-review-mismatches').textContent).toContain('iol-2025');
    expect(within(view).getByTestId('nvram-review-downtime').textContent).toContain('Keep the node stopped');
    expect(within(view).getByTestId('nvram-review-next-boot').textContent).toContain('next Saved boot');
  });

  it('re-fetches the review with acknowledge_mismatch=true and restores with the new digest', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue(history());
    reviewNvramRecoveryRestoreMock
      .mockResolvedValueOnce(review({ review_digest: '11'.repeat(32) }))
      .mockResolvedValueOnce(review({ acknowledged: true, review_digest: '22'.repeat(32) }));
    renderDialog();
    const rows = await screen.findAllByTestId('nvram-recovery-row');
    await fireEvent.click(within(rows[1]).getByRole('button', { name: 'Review pre-change' }));
    await screen.findByTestId('nvram-restore-review');

    // A required acknowledgement keeps the restore disabled…
    const restoreButton = screen.getByRole('button', { name: 'Select for next Saved boot' }) as HTMLButtonElement;
    expect(restoreButton.disabled).toBe(true);

    // …and toggling it re-fetches the review before the restore can submit.
    await fireEvent.click(screen.getByTestId('nvram-restore-acknowledge'));
    await waitFor(() =>
      expect(reviewNvramRecoveryRestoreMock).toHaveBeenLastCalledWith(LAB, 3, POINT_B, true)
    );
    const digest = await screen.findByTestId('nvram-review-digest');
    expect(digest.textContent).toContain('22'.repeat(32));

    restoreNvramRecoveryPointMock.mockResolvedValue({
      kind: 'executed',
      outcome: 'selected',
      active: pointMeta(POINT_B, { active: true }),
      next_boot: 'Saved'
    });
    await fireEvent.click(restoreButton);
    await waitFor(() =>
      expect(restoreNvramRecoveryPointMock).toHaveBeenCalledWith(LAB, 3, POINT_B, '22'.repeat(32), true)
    );
    // The false-acknowledgement digest is never submitted.
    expect(restoreNvramRecoveryPointMock).not.toHaveBeenCalledWith(
      LAB, 3, POINT_B, '11'.repeat(32), expect.anything()
    );
  });

  it.each(['selected', 'already_selected'] as const)(
    'a %s restore reloads the history and dispatches restored',
    async (outcome) => {
      listNvramRecoveryPointsMock.mockResolvedValue(history());
      reviewNvramRecoveryRestoreMock.mockResolvedValue(
        review({ mismatches: [], acknowledge_required: false, acknowledged: false })
      );
      render(NvramRecoveryDialogHarness, { props: NODE });
      const rows = await screen.findAllByTestId('nvram-recovery-row');
      await fireEvent.click(within(rows[1]).getByRole('button', { name: 'Review pre-change' }));
      await screen.findByTestId('nvram-restore-review');

      restoreNvramRecoveryPointMock.mockResolvedValue({
        kind: 'executed',
        outcome,
        active: pointMeta(POINT_B, { active: true }),
        next_boot: 'Saved'
      });
      await fireEvent.click(screen.getByRole('button', { name: 'Select for next Saved boot' }));

      const status = await screen.findByTestId('nvram-restore-outcome');
      expect(status.textContent).toContain(outcome);
      expect(screen.getByTestId('restored-count').textContent).toBe('1');
      expect(screen.getByTestId('restored-outcome').textContent).toBe(outcome);
      await waitFor(() => expect(listNvramRecoveryPointsMock).toHaveBeenCalledTimes(2));
    }
  );

  it('blocks review and restore while the node runs, with a stop-the-node note', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue(history());
    reviewNvramRecoveryRestoreMock.mockResolvedValue(
      review({ mismatches: [], acknowledge_required: false, acknowledged: false })
    );
    const view = renderDialog({ nodeStopped: false });
    const rows = await screen.findAllByTestId('nvram-recovery-row');

    // The note explains why, and the review action cannot be opened at all.
    expect(screen.getByTestId('nvram-restore-running-note').textContent).toContain('Stop the node');
    const reviewButton = within(rows[1]).getByRole('button', {
      name: 'Review pre-change'
    }) as HTMLButtonElement;
    expect(reviewButton.disabled).toBe(true);
    await fireEvent.click(reviewButton);
    expect(reviewNvramRecoveryRestoreMock).not.toHaveBeenCalled();

    // Production-like path: stopped, the review loads and restores fine…
    await view.rerender({ ...NODE, nodeStopped: true });
    const stoppedRows = screen.getAllByTestId('nvram-recovery-row');
    await fireEvent.click(
      within(stoppedRows[1]).getByRole('button', { name: 'Review pre-change' })
    );
    await screen.findByTestId('nvram-restore-review');
    expect(
      (screen.getByRole('button', { name: 'Select for next Saved boot' }) as HTMLButtonElement)
        .disabled
    ).toBe(false);

    // …and the moment the node runs again, the loaded review cannot submit.
    await view.rerender({ ...NODE, nodeStopped: false });
    const restoreButton = screen.getByRole('button', {
      name: 'Select for next Saved boot'
    }) as HTMLButtonElement;
    expect(restoreButton.disabled).toBe(true);
    await fireEvent.click(restoreButton);
    expect(restoreNvramRecoveryPointMock).not.toHaveBeenCalled();
  });

  it('surfaces a server refusal when the review cannot load, keeping the history', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue(history());
    reviewNvramRecoveryRestoreMock.mockRejectedValue(new Error('The review store exploded.'));
    renderDialog();
    const rows = await screen.findAllByTestId('nvram-recovery-row');

    await fireEvent.click(within(rows[1]).getByRole('button', { name: 'Review pre-change' }));
    const alert = await screen.findByTestId('nvram-restore-review-error');
    expect(alert.textContent).toContain('The review store exploded.');
    expect(restoreNvramRecoveryPointMock).not.toHaveBeenCalled();
    // The history data is preserved: going back shows the untouched list.
    await fireEvent.click(screen.getByTestId('nvram-review-back'));
    expect(screen.getAllByTestId('nvram-recovery-row')).toHaveLength(3);
    expect(listNvramRecoveryPointsMock).toHaveBeenCalledTimes(1);
  });

  it('an acknowledgement re-fetch failure keeps the loaded review and offers a retry', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue(history());
    reviewNvramRecoveryRestoreMock.mockResolvedValueOnce(review({ review_digest: '11'.repeat(32) }));
    renderDialog();
    const rows = await screen.findAllByTestId('nvram-recovery-row');
    await fireEvent.click(within(rows[1]).getByRole('button', { name: 'Review pre-change' }));
    await screen.findByTestId('nvram-restore-review');

    // The re-fetch for the ticked acknowledgement fails…
    reviewNvramRecoveryRestoreMock.mockRejectedValueOnce(new Error('review store exploded'));
    await fireEvent.click(screen.getByTestId('nvram-restore-acknowledge'));
    const alert = await screen.findByTestId('nvram-restore-review-error');
    expect(alert.textContent).toContain('review store exploded');
    expect(within(alert).getByRole('button', { name: 'Retry' })).toBeTruthy();

    // …the previously loaded review survives, but its digest does not bind
    // the ticked acknowledgement, so the restore stays disabled.
    expect(screen.getByTestId('nvram-review-digest').textContent).toContain('11'.repeat(32));
    expect(
      (screen.getByRole('button', { name: 'Select for next Saved boot' }) as HTMLButtonElement)
        .disabled
    ).toBe(true);

    // Retrying lands the acknowledged review; the new digest unlocks restore.
    reviewNvramRecoveryRestoreMock.mockResolvedValueOnce(
      review({ acknowledged: true, review_digest: '22'.repeat(32) })
    );
    await fireEvent.click(within(alert).getByRole('button', { name: 'Retry' }));
    await waitFor(() =>
      expect(screen.getByTestId('nvram-review-digest').textContent).toContain('22'.repeat(32))
    );
    expect(
      (screen.getByRole('button', { name: 'Select for next Saved boot' }) as HTMLButtonElement)
        .disabled
    ).toBe(false);
  });

  it('prunes comparison selections to points still present and valid after a reload', async () => {
    listNvramRecoveryPointsMock.mockResolvedValueOnce(history());
    const remaining = [
      point({ name: POINT_C, label: 'current', active: true }),
      point({ name: POINT_B, label: 'pre-change', valid: false })
    ];
    listNvramRecoveryPointsMock.mockResolvedValue(remaining);
    deleteNvramRecoveryPointMock.mockResolvedValue(undefined);
    renderDialog();
    const rows = await screen.findAllByTestId('nvram-recovery-row');

    // Select A (oldest) and B, then delete A: the reload must drop A.
    await fireEvent.click(screen.getAllByRole('checkbox')[2]);
    await fireEvent.click(screen.getAllByRole('checkbox')[1]);
    await fireEvent.click(within(rows[2]).getByRole('button', { name: 'Delete' }));
    await fireEvent.click(within(rows[2]).getByRole('button', { name: 'Delete permanently' }));
    await waitFor(() => expect(listNvramRecoveryPointsMock).toHaveBeenCalledTimes(2));

    // B came back invalid and A is gone: nothing stale can be compared.
    const boxes = screen.getAllByRole('checkbox') as HTMLInputElement[];
    expect(boxes).toHaveLength(1);
    expect(boxes.filter((box) => box.checked)).toHaveLength(0);
    expect(
      (screen.getByRole('button', { name: 'Compare' }) as HTMLButtonElement).disabled
    ).toBe(true);
    expect(screen.queryByTestId('nvram-compare-result')).toBeNull();
    expect(compareNvramRecoveryPointsMock).not.toHaveBeenCalled();
  });

  it('names each compare checkbox and review button for its point', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue([
      ...history(),
      point({ name: '20261222T080000Z-unlabeled.tar', label: null })
    ]);
    renderDialog();
    await screen.findAllByTestId('nvram-recovery-row');

    expect(screen.getByRole('checkbox', { name: 'Compare current' })).toBeTruthy();
    expect(screen.getByRole('checkbox', { name: 'Compare pre-change' })).toBeTruthy();
    expect(screen.getByRole('checkbox', { name: 'Compare oldest' })).toBeTruthy();
    // No label: the point's own name is the accessible name.
    expect(
      screen.getByRole('checkbox', { name: 'Compare 20261222T080000Z-unlabeled.tar' })
    ).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Review current' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Review pre-change' })).toBeTruthy();
    expect(
      screen.getByRole('button', { name: 'Review 20261222T080000Z-unlabeled.tar' })
    ).toBeTruthy();
  });

  it('stale or unacknowledged refusals surface the server reason without touching the history', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue(history());
    reviewNvramRecoveryRestoreMock.mockResolvedValue(
      review({ mismatches: [], acknowledge_required: false, acknowledged: false })
    );
    renderDialog();
    const rows = await screen.findAllByTestId('nvram-recovery-row');
    await fireEvent.click(within(rows[1]).getByRole('button', { name: 'Review pre-change' }));
    await screen.findByTestId('nvram-restore-review');

    const stale = Object.assign(new Error('The reviewed state is stale; run the review again.'), {
      reason: 'stale_review'
    });
    restoreNvramRecoveryPointMock.mockRejectedValue(stale);
    await fireEvent.click(screen.getByRole('button', { name: 'Select for next Saved boot' }));

    const alert = await screen.findByTestId('nvram-restore-error');
    expect(alert.textContent).toContain('stale');
    // The history data is preserved: going back shows the untouched list.
    await fireEvent.click(screen.getByTestId('nvram-review-back'));
    expect(screen.getAllByTestId('nvram-recovery-row')).toHaveLength(3);
    expect(listNvramRecoveryPointsMock).toHaveBeenCalledTimes(1);
  });

  it('disables acknowledgement and Back during an in-flight restore and always clears the busy state', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue(history());
    reviewNvramRecoveryRestoreMock
      .mockResolvedValueOnce(review({ review_digest: '11'.repeat(32) }))
      .mockResolvedValue(review({ acknowledged: true, review_digest: '22'.repeat(32) }));
    renderDialog();
    const rows = await screen.findAllByTestId('nvram-recovery-row');
    await fireEvent.click(within(rows[1]).getByRole('button', { name: 'Review pre-change' }));
    await screen.findByTestId('nvram-restore-review');

    // Acknowledge so the re-fetched digest binds, then submit a deferred restore.
    await fireEvent.click(screen.getByTestId('nvram-restore-acknowledge'));
    await waitFor(() =>
      expect(reviewNvramRecoveryRestoreMock).toHaveBeenLastCalledWith(LAB, 3, POINT_B, true)
    );
    let resolveRestore!: (value: unknown) => void;
    restoreNvramRecoveryPointMock.mockImplementation(
      () => new Promise((resolve) => { resolveRestore = resolve; })
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Select for next Saved boot' }));
    await waitFor(() =>
      expect(restoreNvramRecoveryPointMock).toHaveBeenCalledWith(
        LAB, 3, POINT_B, '22'.repeat(32), true
      )
    );

    // While the restore is in flight the review-mutating controls are disabled…
    const ack = screen.getByTestId('nvram-restore-acknowledge') as HTMLInputElement;
    const back = screen.getByRole('button', { name: 'Back to history' }) as HTMLButtonElement;
    expect(ack.disabled).toBe(true);
    expect(back.disabled).toBe(true);
    // …and activating them anyway neither re-fetches the review nor leaves it.
    await fireEvent.click(ack);
    await fireEvent.click(back);
    expect(reviewNvramRecoveryRestoreMock).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId('nvram-restore-review')).toBeTruthy();

    // Completion always exits the busy state and renders the outcome.
    resolveRestore({
      kind: 'executed',
      outcome: 'selected',
      active: pointMeta(POINT_B, { active: true }),
      next_boot: 'Saved'
    });
    const status = await screen.findByTestId('nvram-restore-outcome');
    expect(status.textContent).toContain('selected');
    await waitFor(() =>
      expect(
        (screen.getByRole('button', { name: 'Select for next Saved boot' }) as HTMLButtonElement)
          .disabled
      ).toBe(false)
    );
  });

  it('a 202 pending approval renders the approval-pending state without dispatching restored', async () => {
    listNvramRecoveryPointsMock.mockResolvedValue(history());
    reviewNvramRecoveryRestoreMock.mockResolvedValue(
      review({ mismatches: [], acknowledge_required: false, acknowledged: false })
    );
    render(NvramRecoveryDialogHarness, { props: NODE });
    const rows = await screen.findAllByTestId('nvram-recovery-row');
    await fireEvent.click(within(rows[1]).getByRole('button', { name: 'Review pre-change' }));
    await screen.findByTestId('nvram-restore-review');

    restoreNvramRecoveryPointMock.mockResolvedValue({
      kind: 'approval_pending',
      approval: {
        id: 'approval-1',
        operation: 'nvram_restore',
        state: 'pending',
        lab: `/${LAB}`,
        node_id: 3,
        node_name: 'core-r1',
        review_digest: '33'.repeat(32),
        expires_at: new Date(Date.now() + 5 * 60_000).toISOString()
      }
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Select for next Saved boot' }));

    const pending = await screen.findByTestId('nvram-restore-pending');
    expect(pending.textContent).toContain('approval');
    // A pending approval is not a completed restore: no restored event, no reload.
    expect(screen.getByTestId('restored-count').textContent).toBe('0');
    expect(listNvramRecoveryPointsMock).toHaveBeenCalledTimes(1);
  });
});
