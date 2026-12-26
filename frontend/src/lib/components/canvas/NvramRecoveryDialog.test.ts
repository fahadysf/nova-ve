// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import NvramRecoveryDialog from './NvramRecoveryDialog.svelte';
import NvramRecoveryDialogHarness from './NvramRecoveryDialogHarness.svelte';
import type { NvramRecoveryPoint } from '$lib/services/nvramRecoveryPoints';

const listNvramRecoveryPointsMock = vi.fn();
const captureNvramRecoveryPointMock = vi.fn();
const deleteNvramRecoveryPointMock = vi.fn();

vi.mock('$lib/services/nvramRecoveryPoints', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/nvramRecoveryPoints')>();
  return {
    ...actual,
    listNvramRecoveryPoints: (...args: unknown[]) => listNvramRecoveryPointsMock(...args),
    captureNvramRecoveryPoint: (...args: unknown[]) => captureNvramRecoveryPointMock(...args),
    deleteNvramRecoveryPoint: (...args: unknown[]) => deleteNvramRecoveryPointMock(...args)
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
