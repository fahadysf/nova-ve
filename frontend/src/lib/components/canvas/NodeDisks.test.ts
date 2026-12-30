// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * The disks panel of a QEMU node (#701 Lane 3):
 *
 * 1. inventory — attached rows (slot chip, boot badge, backing, size),
 *    detached disks, orphans, and the section-header stats event;
 * 2. read-only states — a running node and a remote host hide every
 *    action and say why;
 * 3. legacy — derived disks plus the one-click migrate;
 * 4. every managed operation posts the documented payload — add, move,
 *    swap, detach, attach, grow, delete (two-step confirm);
 * 5. the single↔multi boundary refusal turns into a confirm dialog whose
 *    acceptance retries with force; other refusals render their message;
 * 6. a successful operation applies the answered inventory and guards the
 *    next write with If-Match on the answered revision.
 */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import NodeDisks from './NodeDisks.svelte';

const apiRequestMock = vi.fn();
const toastPushMock = vi.fn();

vi.mock('$lib/api', () => ({
  apiRequest: (...args: unknown[]) => apiRequestMock(...args),
}));

vi.mock('$lib/stores/toasts', () => ({
  toastStore: { push: (...args: unknown[]) => toastPushMock(...args) },
}));

const LAB = 'folder/demo.json';
const NODE = 3;
const BASE = `/labs/${LAB}/nodes/${NODE}/disks`;
const ID_A = 'a'.repeat(32);
const ID_B = 'b'.repeat(32);
const ID_C = 'c'.repeat(32);

function envelope(data: unknown, revision = 7) {
  return { code: 200, status: 'success', message: 'Node disks listed.', revision, data };
}

function opEnvelope(
  data: unknown,
  revision = 9,
  message = 'Node disk moved.',
  pending?: { op: string; completed: boolean },
) {
  return {
    code: 200,
    status: 'success',
    message,
    revision,
    data,
    ...(pending ? { pending_disks_op: pending } : {}),
  };
}

const MANAGED = {
  layout: 'managed',
  mode: 'multi',
  host: 'local',
  attached: [
    { id: ID_A, bus: 'virtio', slot: 0, slot_name: 'virtioa', boot: true, backing: 'qemu/vyos-1.4/hda.qcow2', size_mib: 8192 },
    { id: ID_B, bus: 'virtio', slot: 1, slot_name: 'virtiob', boot: false, backing: null, size_mib: 5120 },
  ],
  detached: [{ id: ID_C, backing: 'qemu/vyos-1.4/hda.qcow2', size_mib: 2048 }],
  orphans: ['hdz.qcow2'],
};

const LEGACY = {
  layout: 'legacy',
  mode: null,
  host: 'local',
  attached: [
    { id: null, bus: 'virtio', slot: 0, slot_name: 'virtioa', boot: true, backing: 'qemu/vyos-1.4/hda.qcow2', size_mib: null },
  ],
  detached: [],
  orphans: [],
};

function refusal(message: string, reason: string): Error & { reason: string } {
  return Object.assign(new Error(message), { reason });
}

function lastCall(): [string, Record<string, unknown>] {
  const calls = apiRequestMock.mock.calls as unknown as Array<[string, Record<string, unknown>]>;
  return calls[calls.length - 1];
}

async function renderPanel(props: Record<string, unknown> = {}) {
  const stats = vi.fn();
  render(NodeDisks, {
    props: { labId: LAB, nodeId: NODE, running: false, ...props },
    events: { stats: (event: CustomEvent) => stats(event.detail) },
  });
  await waitFor(() => expect(screen.getByTestId('node-disks')).toBeTruthy());
  return stats;
}

beforeEach(() => {
  apiRequestMock.mockReset();
  toastPushMock.mockReset();
});

afterEach(() => {
  cleanup();
});

describe('NodeDisks', () => {
  it('renders the attached rows, detached disks and orphans of a managed node', async () => {
    apiRequestMock.mockResolvedValueOnce(envelope(MANAGED));
    const stats = await renderPanel();

    expect(apiRequestMock).toHaveBeenCalledWith(BASE, { suppressToast: true });

    const rowA = screen.getByTestId('node-disk-row-virtioa');
    expect(rowA.textContent).toContain('virtioa');
    expect(rowA.textContent).toContain('Boot');
    expect(rowA.textContent).toContain('hda.qcow2');
    expect(rowA.textContent).toContain('8 GiB');

    const rowB = screen.getByTestId('node-disk-row-virtiob');
    expect(rowB.textContent).toContain('blank');
    expect(rowB.textContent).toContain('5 GiB');
    expect(rowB.textContent).not.toContain('Boot');

    const detachedRow = screen.getByTestId('node-detached-row-cccccccc');
    expect(detachedRow.textContent).toContain('hda.qcow2');
    expect(detachedRow.textContent).toContain('2 GiB');

    expect(screen.getByTestId('node-disks-orphans').textContent).toContain('hdz.qcow2');

    // The section header learns the live summary (#721 hint).
    await waitFor(() => {
      expect(stats).toHaveBeenLastCalledWith({ hint: '2 attached, 1 detached', attention: false });
    });
  });

  it('keeps a running node read-only and says why', async () => {
    apiRequestMock.mockResolvedValueOnce(envelope(MANAGED));
    await renderPanel({ running: true });

    expect(screen.getByTestId('node-disks-running-hint').textContent).toContain('Stop the node');
    expect(screen.getByTestId('node-disk-row-virtioa')).toBeTruthy();
    expect(screen.queryByTestId('node-disk-virtioa-move')).toBeNull();
    expect(screen.queryByTestId('node-disk-virtioa-detach')).toBeNull();
    expect(screen.queryByTestId('node-disk-virtioa-delete')).toBeNull();
    expect(screen.queryByTestId('node-detached-cccccccc-attach')).toBeNull();
    expect(screen.queryByTestId('node-disks-add')).toBeNull();
  });

  it('keeps a remote node read-only and says why', async () => {
    apiRequestMock.mockResolvedValueOnce(envelope({ ...MANAGED, host: 'remote', detached: [], orphans: [] }));
    await renderPanel();

    expect(screen.getByTestId('node-disks-remote-hint').textContent).toContain('another compute host');
    expect(screen.queryByTestId('node-disk-virtioa-move')).toBeNull();
    expect(screen.queryByTestId('node-disks-add')).toBeNull();
  });

  it('shows a derived legacy inventory read-only and upgrades it on request', async () => {
    apiRequestMock
      .mockResolvedValueOnce(envelope(LEGACY))
      .mockResolvedValueOnce(opEnvelope(MANAGED, 11, 'Node disks migrated to a managed layout.'));

    const stats = await renderPanel();

    // Derived disks: no size, no row actions.
    const row = screen.getByTestId('node-disk-row-virtioa');
    expect(row.textContent).toContain('hda.qcow2');
    expect(row.textContent).toContain('—');
    expect(screen.queryByTestId('node-disk-virtioa-move')).toBeNull();
    expect(screen.queryByTestId('node-disks-add')).toBeNull();
    await waitFor(() => {
      expect(stats).toHaveBeenLastCalledWith({ hint: 'legacy · 1 disk', attention: false });
    });

    await fireEvent.click(screen.getByTestId('node-disks-migrate'));
    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenLastCalledWith(`${BASE}/migrate`, {
        method: 'POST',
        body: { force: false },
        suppressToast: true,
      });
    });
    // The answered managed inventory replaces the derived one.
    await waitFor(() => expect(screen.getByTestId('node-disk-row-virtiob')).toBeTruthy());
    expect(screen.queryByTestId('node-disks-legacy')).toBeNull();
    expect(toastPushMock).toHaveBeenCalledWith('Node disks migrated to a managed layout.', 'success');
  });

  it('shows probed sizes on a running legacy node instead of the em dash (#827)', async () => {
    apiRequestMock.mockResolvedValueOnce(envelope({
      ...LEGACY,
      mode: 'multi',
      attached: [
        { id: null, bus: 'virtio', slot: 0, slot_name: 'virtioa', boot: true, backing: 'qemu/router-1.0/virtioa.qcow2', size_mib: 10240 },
        { id: null, bus: 'virtio', slot: 1, slot_name: 'virtiob', boot: false, backing: 'qemu/router-1.0/virtiob.qcow2', size_mib: 5120 },
      ],
    }));
    await renderPanel({ running: true });

    expect(screen.getByTestId('node-disks-running-hint').textContent).toContain('Stop the node');
    const rowA = screen.getByTestId('node-disk-row-virtioa');
    expect(rowA.textContent).toContain('virtioa.qcow2');
    expect(rowA.textContent).toContain('10 GiB');
    expect(rowA.textContent).not.toContain('—');
    const rowB = screen.getByTestId('node-disk-row-virtiob');
    expect(rowB.textContent).toContain('virtiob.qcow2');
    expect(rowB.textContent).toContain('5 GiB');
    expect(rowB.textContent).not.toContain('—');
    // Still read-only: no migrate upgrade, no row actions.
    expect(screen.queryByTestId('node-disks-migrate')).toBeNull();
    expect(screen.queryByTestId('node-disk-virtioa-move')).toBeNull();
  });

  it('adds a blank disk with the chosen bus, slot and size', async () => {
    apiRequestMock
      .mockResolvedValueOnce(envelope(MANAGED))
      .mockResolvedValueOnce(opEnvelope(MANAGED, 12, 'Node disk added.'));

    await renderPanel();
    await fireEvent.click(screen.getByTestId('node-disks-add'));

    const form = screen.getByTestId('node-disks-add-form');
    expect(form).toBeTruthy();
    await fireEvent.change(screen.getByTestId('node-disks-add-bus'), { target: { value: 'scsi' } });
    // virtio a and b are taken; the default slot is the first free one.
    await fireEvent.change(screen.getByLabelText('Slot'), { target: { value: '2' } });
    await fireEvent.input(screen.getByTestId('node-disks-add-size'), { target: { value: '20' } });
    await fireEvent.click(screen.getByTestId('node-disks-add-apply'));

    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenLastCalledWith(BASE, {
        method: 'POST',
        body: { bus: 'scsi', slot: 2, size_gib: 20, boot: false, force: false },
        suppressToast: true,
      });
    });
  });

  it('moves an attached disk to another slot and boot role', async () => {
    apiRequestMock
      .mockResolvedValueOnce(envelope(MANAGED))
      .mockResolvedValueOnce(opEnvelope(MANAGED, 13, 'Node disk moved.'));

    await renderPanel();
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-move'));

    await fireEvent.change(screen.getByTestId('node-disk-virtiob-move-slot'), { target: { value: '2' } });
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-move-boot'));
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-move-apply'));

    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenLastCalledWith(`${BASE}/move`, {
        method: 'POST',
        body: { disk_id: ID_B, bus: 'virtio', slot: 2, boot: true, force: false },
        suppressToast: true,
      });
    });
  });

  it('swaps the slots of two attached disks', async () => {
    apiRequestMock
      .mockResolvedValueOnce(envelope(MANAGED))
      .mockResolvedValueOnce(opEnvelope(MANAGED, 14, 'Node disks swapped.'));

    await renderPanel();
    await fireEvent.click(screen.getByTestId('node-disk-virtioa-swap'));

    const banner = screen.getByTestId('node-disks-swap-banner');
    expect(banner.textContent).toContain('virtioa');
    // The other rows offer the completion; the origin row does not.
    expect(screen.queryByTestId('node-disk-virtioa-swap-with')).toBeNull();
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-swap-with'));

    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenLastCalledWith(`${BASE}/swap`, {
        method: 'POST',
        body: { disk_id_a: ID_A, disk_id_b: ID_B, force: false },
        suppressToast: true,
      });
    });
  });

  it('detaches a disk with a POST to its own route', async () => {
    apiRequestMock
      .mockResolvedValueOnce(envelope(MANAGED))
      .mockResolvedValueOnce(opEnvelope(MANAGED, 15, 'Node disk detached.'));

    await renderPanel();
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-detach'));

    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenLastCalledWith(`${BASE}/${ID_B}/detach`, {
        method: 'POST',
        body: { force: false },
        suppressToast: true,
      });
    });
  });

  it('attaches a detached disk at the first free slot', async () => {
    apiRequestMock
      .mockResolvedValueOnce(envelope(MANAGED))
      .mockResolvedValueOnce(opEnvelope(MANAGED, 16, 'Node disk attached.'));

    await renderPanel();
    await fireEvent.click(screen.getByTestId('node-detached-cccccccc-attach'));

    await fireEvent.click(screen.getByTestId('node-detached-cccccccc-attach-apply'));

    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenLastCalledWith(`${BASE}/attach`, {
        method: 'POST',
        body: { disk_id: ID_C, bus: 'virtio', slot: 2, boot: false, force: false },
        suppressToast: true,
      });
    });
  });

  it('grows a disk to an absolute size one notch above the current one', async () => {
    apiRequestMock
      .mockResolvedValueOnce(envelope(MANAGED))
      .mockResolvedValueOnce(opEnvelope(MANAGED, 17, 'Node disk grown.'));

    await renderPanel();
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-grow'));

    const size = screen.getByTestId('node-disk-virtiob-grow-size') as HTMLInputElement;
    expect(size.value).toBe('6');
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-grow-apply'));

    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenLastCalledWith(`${BASE}/${ID_B}/grow`, {
        method: 'POST',
        body: { size_gib: 6, force: false },
        suppressToast: true,
      });
    });
  });

  it('deletes a disk only after the inline two-step confirm names it', async () => {
    apiRequestMock
      .mockResolvedValueOnce(envelope(MANAGED))
      .mockResolvedValueOnce(opEnvelope(MANAGED, 18, 'Node disk deleted.'));

    await renderPanel();
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-delete'));

    const confirm = screen.getByTestId('node-disk-virtiob-delete-confirm');
    expect(confirm.textContent).toContain('Delete virtiob');
    expect(confirm.textContent).toContain('blank');
    expect(confirm.textContent).toContain('cannot be undone');

    // Step back: nothing is requested.
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-delete-cancel'));
    expect(screen.queryByTestId('node-disk-virtiob-delete-confirm')).toBeNull();
    expect(apiRequestMock).toHaveBeenCalledTimes(1);

    // Step through: the DELETE carries confirm=true and no body.
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-delete'));
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-delete-apply'));
    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenLastCalledWith(`${BASE}/${ID_B}?confirm=true`, {
        method: 'DELETE',
        suppressToast: true,
      });
    });
  });

  it('asks before crossing the single/multi boundary and retries with force', async () => {
    const single = {
      layout: 'managed',
      mode: 'single',
      host: 'local',
      attached: [
        { id: ID_A, bus: 'virtio', slot: 0, slot_name: 'virtioa', boot: true, backing: null, size_mib: 8192 },
      ],
      detached: [{ id: ID_C, backing: null, size_mib: 2048 }],
      orphans: [],
    };
    const multi = {
      ...single,
      mode: 'multi',
      attached: [
        ...single.attached,
        { id: ID_C, bus: 'virtio', slot: 1, slot_name: 'virtiob', boot: false, backing: null, size_mib: 2048 },
      ],
      detached: [],
    };
    apiRequestMock
      .mockResolvedValueOnce(envelope(single))
      .mockRejectedValueOnce(
        refusal(
          'This node presents a single disk; a second attached disk switches its storage layout (guest PCI addresses change). Retry with force=true to switch it to multi.',
          'layout_boundary',
        ),
      )
      .mockResolvedValueOnce(opEnvelope(multi, 19, 'Node disk attached.'));

    await renderPanel();
    await fireEvent.click(screen.getByTestId('node-detached-cccccccc-attach'));
    await fireEvent.click(screen.getByTestId('node-detached-cccccccc-attach-apply'));

    // The refusal becomes a confirm, not an error.
    const dialog = screen.getByTestId('node-disks-boundary');
    expect(dialog.getAttribute('role')).toBe('dialog');
    expect(dialog.textContent).toContain('guest PCI addresses');
    expect(screen.queryByTestId('node-disks-op-error')).toBeNull();

    await fireEvent.click(screen.getByTestId('node-disks-boundary-confirm'));

    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenLastCalledWith(`${BASE}/attach`, {
        method: 'POST',
        body: { disk_id: ID_C, bus: 'virtio', slot: 1, boot: false, force: true },
        suppressToast: true,
      });
    });
    await waitFor(() => {
      expect(screen.queryByTestId('node-disks-boundary')).toBeNull();
    });
    // The answered multi inventory replaces the single one.
    await waitFor(() => expect(screen.getByTestId('node-disk-row-virtiob')).toBeTruthy());
  });

  it('dismisses the boundary confirm and keeps the node untouched', async () => {
    const single = {
      layout: 'managed',
      mode: 'single',
      host: 'local',
      attached: [{ id: ID_A, bus: 'virtio', slot: 0, slot_name: 'virtioa', boot: true, backing: null, size_mib: 8192 }],
      detached: [{ id: ID_C, backing: null, size_mib: 2048 }],
      orphans: [],
    };
    apiRequestMock
      .mockResolvedValueOnce(envelope(single))
      .mockRejectedValueOnce(refusal('Retry with force=true to switch it to multi.', 'layout_boundary'));

    await renderPanel();
    await fireEvent.click(screen.getByTestId('node-detached-cccccccc-attach'));
    await fireEvent.click(screen.getByTestId('node-detached-cccccccc-attach-apply'));
    expect(screen.getByTestId('node-disks-boundary')).toBeTruthy();

    await fireEvent.click(screen.getByTestId('node-disks-boundary-cancel'));
    expect(screen.queryByTestId('node-disks-boundary')).toBeNull();
    expect(apiRequestMock).toHaveBeenCalledTimes(2);
  });

  it('shows the refusal message of a failed operation', async () => {
    apiRequestMock
      .mockResolvedValueOnce(envelope(MANAGED))
      .mockRejectedValueOnce(refusal('Stop the node before changing its disks.', 'node_running'));

    const stats = await renderPanel();
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-detach'));

    const error = await screen.findByTestId('node-disks-op-error');
    expect(error.getAttribute('role')).toBe('alert');
    expect(error.textContent).toContain('Stop the node before changing its disks.');
    await waitFor(() => {
      expect(stats).toHaveBeenLastCalledWith({ hint: '2 attached, 1 detached', attention: true });
    });
  });

  it('guards the second write with If-Match on the answered revision', async () => {
    apiRequestMock
      .mockResolvedValueOnce(envelope(MANAGED))
      .mockResolvedValueOnce(opEnvelope(MANAGED, 21, 'Node disk detached.'))
      .mockResolvedValueOnce(opEnvelope(MANAGED, 22, 'Node disk detached.'));

    await renderPanel();
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-detach'));
    await waitFor(() => expect(apiRequestMock).toHaveBeenCalledTimes(2));
    expect(lastCall()[1]).not.toHaveProperty('headers');

    await fireEvent.click(screen.getByTestId('node-disk-virtioa-detach'));
    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenLastCalledWith(`${BASE}/${ID_A}/detach`, {
        method: 'POST',
        body: { force: false },
        headers: { 'If-Match': '21' },
        suppressToast: true,
      });
    });
  });

  it('refreshes without the guard when a write meets a stale revision', async () => {
    apiRequestMock
      .mockResolvedValueOnce(envelope(MANAGED))
      .mockRejectedValueOnce(refusal('Lab changed elsewhere; reload and re-apply (stale revision).', 'stale_revision'))
      .mockResolvedValueOnce(envelope(MANAGED, 30));

    await renderPanel();
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-detach'));
    await waitFor(() => expect(apiRequestMock).toHaveBeenCalledTimes(3));

    // The guard is dropped, the inventory re-read, the message shown.
    expect(apiRequestMock).toHaveBeenNthCalledWith(3, BASE, { suppressToast: true });
    expect(screen.getByTestId('node-disks-op-error').textContent).toContain('stale revision');
  });

  it('applies the answered inventory and toasts a recovered journal', async () => {
    const afterDelete = {
      ...MANAGED,
      attached: [MANAGED.attached[0]],
      detached: [],
      orphans: [],
    };
    apiRequestMock
      .mockResolvedValueOnce(envelope(MANAGED))
      .mockResolvedValueOnce(
        opEnvelope(afterDelete, 23, 'Node disk deleted.', { op: 'detach', completed: true }),
      );

    await renderPanel();
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-delete'));
    await fireEvent.click(screen.getByTestId('node-disk-virtiob-delete-apply'));

    await waitFor(() => {
      expect(screen.queryByTestId('node-disk-row-virtiob')).toBeNull();
    });
    expect(screen.getByTestId('node-disk-row-virtioa')).toBeTruthy();
    const recovered = toastPushMock.mock.calls.find((call) => String(call[0]).includes('interrupted'));
    expect(recovered).toBeTruthy();
    expect(recovered![1]).toBe('info');
  });

  it('offers a retry when the inventory cannot be read', async () => {
    apiRequestMock
      .mockRejectedValueOnce(new Error('nope'))
      .mockResolvedValueOnce(envelope(MANAGED));

    await renderPanel();
    expect(screen.getByTestId('node-disks-error').textContent).toContain('unavailable');

    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.getByTestId('node-disk-row-virtioa')).toBeTruthy());
  });
});
