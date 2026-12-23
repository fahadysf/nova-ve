// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ConfigBackupsDialog from './ConfigBackupsDialog.svelte';
import ConfigBackupsDialogHarness from './ConfigBackupsDialogHarness.svelte';
import type { ConfigBackupDiff, ConfigBackupSummary } from '$lib/services/configBackups';

const listConfigBackupsMock = vi.fn();
const diffConfigBackupsMock = vi.fn();

vi.mock('$lib/services/configBackups', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/configBackups')>();
  return {
    ...actual,
    listConfigBackups: (...args: unknown[]) => listConfigBackupsMock(...args),
    diffConfigBackups: (...args: unknown[]) => diffConfigBackupsMock(...args)
  };
});

const LAB = 'folder/demo.json';
const NODE = { labId: LAB, nodeId: 3, nodeName: 'edge-r1', nodeStopped: true };

function summary(overrides: Partial<ConfigBackupSummary> = {}): ConfigBackupSummary {
  return {
    name: '20261220T120000Z-stopped.tar',
    bytes: 4096,
    captured_at: '2026-12-20T12:00:00Z',
    method: 'libguestfs',
    consistency: 'stopped-clean',
    files: 2,
    ...overrides
  };
}

function renderDialog(props: Record<string, unknown> = {}) {
  return render(ConfigBackupsDialog, { props: { ...NODE, ...props } });
}

describe('ConfigBackupsDialog', () => {
  beforeEach(() => {
    listConfigBackupsMock.mockReset();
    diffConfigBackupsMock.mockReset();
  });

  it('loads the archive list newest first and renders provenance with download links', async () => {
    listConfigBackupsMock.mockResolvedValue([
      summary({ name: '20261221T080000Z-running.tar', bytes: 8192, consistency: 'crash-consistent' }),
      summary()
    ]);
    renderDialog();

    const dialog = screen.getByRole('dialog', { name: 'Config backups for edge-r1' });
    expect(listConfigBackupsMock).toHaveBeenCalledWith(LAB, 3);
    const rows = await within(dialog).findAllByTestId('config-backup-row');
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain('20261221T080000Z-running.tar');
    expect(rows[0].textContent).toContain('20261221T080000Z-running.tar');
    expect(rows[0].textContent).toContain('crash-consistent');
    expect(rows[0].textContent).toContain('8.0 KB');
    expect(rows[1].textContent).toContain('4.0 KB');
    expect(rows[1].textContent).toContain('stopped-clean');
    expect(rows[1].textContent).toContain('2 files');

    const links = screen.getAllByRole('link', { name: 'Download' });
    expect(links[0].getAttribute('href')).toBe(
      `/api/labs/${LAB}/nodes/3/config-backups/20261221T080000Z-running.tar`
    );
    expect(links[0].getAttribute('download')).toBe('20261221T080000Z-running.tar');
  });

  it('shows an empty state when the node has no backups', async () => {
    listConfigBackupsMock.mockResolvedValue([]);
    renderDialog();
    expect(await screen.findByText('No configuration backups for this node yet.')).toBeTruthy();
    expect(screen.queryByTestId('config-backup-row')).toBeNull();
  });

  it('shows the load error inline and retries on demand', async () => {
    listConfigBackupsMock.mockRejectedValueOnce(new Error('host unreachable')).mockResolvedValue([summary()]);
    renderDialog();
    expect((await screen.findByTestId('config-backups-error')).textContent).toContain('host unreachable');
    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.getByTestId('config-backup-row')).toBeTruthy());
    expect(listConfigBackupsMock).toHaveBeenCalledTimes(2);
  });

  it('compares two archives with the exact direction (baseline left, candidate right)', async () => {
    listConfigBackupsMock.mockResolvedValue([summary({ name: 'b.tar' }), summary({ name: 'a.tar' })]);
    const diff: ConfigBackupDiff = {
      left: { kind: 'archive', identity: { archive: 'a.tar', captured_at: '2026-12-20T12:00:00Z' } },
      right: { kind: 'archive', identity: { archive: 'b.tar', captured_at: '2026-12-21T08:00:00Z' } },
      counts: { added: 1, removed: 1, changed: 1, unchanged: 1 },
      files: [],
      diff_digest: 'ab'.repeat(32)
    };
    diffConfigBackupsMock.mockResolvedValue(diff);
    renderDialog();
    await screen.findAllByTestId('config-backup-row');

    await fireEvent.change(screen.getByTestId('config-backup-baseline'), { target: { value: 'a.tar' } });
    await fireEvent.change(screen.getByTestId('config-backup-candidate'), { target: { value: 'b.tar' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Compare' }));

    await waitFor(() => expect(diffConfigBackupsMock).toHaveBeenCalledWith(LAB, 3, 'a.tar', 'b.tar'));
    const result = await screen.findByTestId('config-backup-diff');
    expect(result.textContent).toContain('Baseline: a.tar');
    expect(result.textContent).toContain('Candidate: b.tar');
    expect(screen.getByTestId('config-backup-counts').textContent).toContain('added 1');
    expect(screen.getByTestId('config-backup-counts').textContent).toContain('removed 1');
    expect(screen.getByTestId('config-backup-counts').textContent).toContain('changed 1');
    expect(screen.getByTestId('config-backup-counts').textContent).toContain('unchanged 1');
  });

  it('compares a baseline against the stopped disk by passing a null right archive', async () => {
    listConfigBackupsMock.mockResolvedValue([summary({ name: 'a.tar' })]);
    diffConfigBackupsMock.mockResolvedValue({
      left: { kind: 'archive', identity: { archive: 'a.tar' } },
      right: { kind: 'disk', identity: { source_disk: 'overlay.qcow2', consistency: 'stopped-clean' } },
      counts: { added: 0, removed: 0, changed: 0, unchanged: 1 },
      files: [],
      diff_digest: 'cd'.repeat(32)
    });
    renderDialog();
    await screen.findAllByTestId('config-backup-row');

    await fireEvent.change(screen.getByTestId('config-backup-baseline'), { target: { value: 'a.tar' } });
    await fireEvent.change(screen.getByTestId('config-backup-target'), { target: { value: 'disk' } });
    expect((screen.getByTestId('config-backup-candidate') as HTMLSelectElement).disabled).toBe(true);
    await fireEvent.click(screen.getByRole('button', { name: 'Compare' }));

    await waitFor(() => expect(diffConfigBackupsMock).toHaveBeenCalledWith(LAB, 3, 'a.tar', null));
    expect((await screen.findByTestId('config-backup-diff')).textContent).toContain(
      'Candidate: stopped disk (stopped-clean)'
    );
  });

  it('disables compare-with-disk while the node is running and explains why', async () => {
    listConfigBackupsMock.mockResolvedValue([summary()]);
    renderDialog({ nodeStopped: false });
    await screen.findAllByTestId('config-backup-row');

    const target = screen.getByTestId('config-backup-target') as HTMLSelectElement;
    expect(target.disabled).toBe(false);
    const diskOption = within(target).getByRole('option', { name: /stopped disk/i }) as HTMLOptionElement;
    expect(diskOption.disabled).toBe(true);
    expect(screen.getByTestId('config-backup-disk-help').textContent).toContain('Stop the node');
  });

  it('renders per-file statuses, provenance and the exact diff text', async () => {
    listConfigBackupsMock.mockResolvedValue([summary({ name: 'a.tar' }), summary({ name: 'b.tar' })]);
    const diffText = [
      '--- /boot/1.4/rw/opt/vyatta/etc/config/config.boot',
      '+++ /boot/1.4/rw/opt/vyatta/etc/config/config.boot',
      '@@ -1,2 +1,2 @@',
      ' set interfaces ethernet eth0 address 10.0.0.1/24',
      '-set service ssh port 22',
      '+set service ssh port 2222'
    ].join('\n');
    diffConfigBackupsMock.mockResolvedValue({
      left: { kind: 'archive', identity: { archive: 'a.tar' } },
      right: { kind: 'archive', identity: { archive: 'b.tar' } },
      counts: { added: 1, removed: 1, changed: 1, unchanged: 0 },
      files: [
        {
          path: 'config.boot',
          status: 'changed',
          text: true,
          diff: diffText,
          truncated: false,
          left: { fs: '/dev/sda3', disk_path: '/boot/1.4/rw/opt/vyatta/etc/config/config.boot', bytes: 120, sha256: 'aa'.repeat(32) },
          right: { fs: '/dev/sda3', disk_path: '/boot/1.4/rw/opt/vyatta/etc/config/config.boot', bytes: 130, sha256: 'bb'.repeat(32) }
        },
        {
          path: 'key.pem',
          status: 'added',
          left: null,
          right: { fs: '/dev/sda3', disk_path: '/root/key.pem', bytes: 32, sha256: 'cc'.repeat(32) }
        },
        {
          path: 'old.conf',
          status: 'removed',
          left: { fs: '/dev/sda3', disk_path: '/root/old.conf', bytes: 10, sha256: 'dd'.repeat(32) },
          right: null
        }
      ],
      diff_digest: 'ef'.repeat(32)
    });
    renderDialog();
    await screen.findAllByTestId('config-backup-row');
    await fireEvent.change(screen.getByTestId('config-backup-baseline'), { target: { value: 'a.tar' } });
    await fireEvent.change(screen.getByTestId('config-backup-candidate'), { target: { value: 'b.tar' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Compare' }));
    expect(await screen.findByTestId('config-backup-diff')).toBeTruthy();

    const changed = screen.getByTestId('config-backup-file-config.boot');
    expect(changed.textContent).toContain('changed');
    expect(changed.textContent).toContain('/dev/sda3');
    expect(changed.textContent).toContain('120 B');
    expect(changed.textContent).toContain('130 B');
    expect(changed.textContent).toContain('aa'.repeat(32));
    expect(changed.textContent).toContain('bb'.repeat(32));
    expect(within(changed).getByTestId('config-backup-diff-text').textContent).toBe(diffText);

    const keyPem = screen.getByTestId('config-backup-file-key.pem');
    expect(keyPem.textContent).toContain('added');
    expect(within(keyPem).queryByTestId('config-backup-diff-text')).toBeNull();
    expect(screen.getByTestId('config-backup-file-old.conf').textContent).toContain('removed');
  });

  it('labels a truncated diff and keeps partial text', async () => {
    listConfigBackupsMock.mockResolvedValue([summary({ name: 'a.tar' }), summary({ name: 'b.tar' })]);
    diffConfigBackupsMock.mockResolvedValue({
      left: { kind: 'archive', identity: { archive: 'a.tar' } },
      right: { kind: 'archive', identity: { archive: 'b.tar' } },
      counts: { added: 0, removed: 0, changed: 1, unchanged: 0 },
      files: [
        {
          path: 'config.boot',
          status: 'changed',
          text: true,
          diff: '@@ -1 +1 @@\n-set a\n+set b',
          truncated: true,
          left: { fs: '/dev/sda3', disk_path: '/p', bytes: 5, sha256: '11'.repeat(32) },
          right: { fs: '/dev/sda3', disk_path: '/p', bytes: 5, sha256: '22'.repeat(32) }
        }
      ],
      diff_digest: '33'.repeat(32)
    });
    renderDialog();
    await screen.findAllByTestId('config-backup-row');
    await fireEvent.change(screen.getByTestId('config-backup-baseline'), { target: { value: 'a.tar' } });
    await fireEvent.change(screen.getByTestId('config-backup-candidate'), { target: { value: 'b.tar' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Compare' }));
    const file = await screen.findByTestId('config-backup-file-config.boot');
    expect(file.textContent).toContain('Diff truncated');
  });

  it('shows an inline error when the comparison fails without leaking config text', async () => {
    listConfigBackupsMock.mockResolvedValue([summary({ name: 'a.tar' }), summary({ name: 'b.tar' })]);
    diffConfigBackupsMock.mockRejectedValue(new Error('Stop the node before comparing its disk against a backup.'));
    renderDialog({ nodeStopped: false });
    await screen.findAllByTestId('config-backup-row');
    await fireEvent.change(screen.getByTestId('config-backup-baseline'), { target: { value: 'a.tar' } });
    await fireEvent.change(screen.getByTestId('config-backup-target'), { target: { value: 'disk' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Compare' }));
    expect((await screen.findByTestId('config-backup-diff-error')).textContent).toContain(
      'Stop the node before comparing its disk against a backup.'
    );
    expect(screen.queryByTestId('config-backup-diff')).toBeNull();
  });

  it('ignores a stale comparison that resolves after the selection changed', async () => {
    listConfigBackupsMock.mockResolvedValue([summary({ name: 'a.tar' }), summary({ name: 'b.tar' })]);
    let resolveFirst!: (value: ConfigBackupDiff) => void;
    diffConfigBackupsMock
      .mockImplementationOnce(() => new Promise<ConfigBackupDiff>((resolve) => { resolveFirst = resolve; }))
      .mockResolvedValueOnce({
        left: { kind: 'archive', identity: { archive: 'a.tar' } },
        right: { kind: 'archive', identity: { archive: 'b.tar' } },
        counts: { added: 0, removed: 0, changed: 1, unchanged: 0 },
        files: [],
        diff_digest: '44'.repeat(32)
      });
    renderDialog();
    await screen.findAllByTestId('config-backup-row');
    await fireEvent.change(screen.getByTestId('config-backup-baseline'), { target: { value: 'a.tar' } });
    await fireEvent.change(screen.getByTestId('config-backup-candidate'), { target: { value: 'b.tar' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Compare' }));
    expect(diffConfigBackupsMock).toHaveBeenCalledTimes(1);

    // New selection while the first comparison is in flight: the first
    // result must be dropped when it finally resolves.
    await fireEvent.change(screen.getByTestId('config-backup-baseline'), { target: { value: 'b.tar' } });
    resolveFirst({
      left: { kind: 'archive', identity: { archive: 'a.tar' } },
      right: { kind: 'archive', identity: { archive: 'b.tar' } },
      counts: { added: 9, removed: 9, changed: 9, unchanged: 9 },
      files: [],
      diff_digest: '55'.repeat(32)
    });
    await waitFor(() => expect(screen.queryByTestId('config-backup-diff')).toBeNull());
    expect(screen.queryByText('added 9')).toBeNull();

    await fireEvent.click(screen.getByRole('button', { name: 'Compare' }));
    await waitFor(() => expect(diffConfigBackupsMock).toHaveBeenLastCalledWith(LAB, 3, 'b.tar', 'b.tar'));
    expect(await screen.findByTestId('config-backup-diff')).toBeTruthy();
  });

  it('closes via the close button and the Escape key', async () => {
    listConfigBackupsMock.mockResolvedValue([]);
    render(ConfigBackupsDialogHarness, { props: NODE });
    await screen.findByText('No configuration backups for this node yet.');

    await fireEvent.click(screen.getByTestId('config-backups-close'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByTestId('close-count').textContent).toBe('1');
  });

  it('closes on Escape and aborts a stale comparison quietly', async () => {
    listConfigBackupsMock.mockResolvedValue([summary({ name: 'a.tar' }), summary({ name: 'b.tar' })]);
    let resolvePending!: (value: ConfigBackupDiff) => void;
    diffConfigBackupsMock.mockImplementation(
      () => new Promise<ConfigBackupDiff>((resolve) => { resolvePending = resolve; })
    );
    render(ConfigBackupsDialogHarness, { props: NODE });
    await screen.findAllByTestId('config-backup-row');
    await fireEvent.change(screen.getByTestId('config-backup-baseline'), { target: { value: 'a.tar' } });
    await fireEvent.change(screen.getByTestId('config-backup-candidate'), { target: { value: 'b.tar' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Compare' }));
    expect(diffConfigBackupsMock).toHaveBeenCalledTimes(1);

    await fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByTestId('close-count').textContent).toBe('1');

    // A late resolution after close must not throw nor render anything.
    resolvePending({
      left: { kind: 'archive', identity: { archive: 'a.tar' } },
      right: { kind: 'archive', identity: { archive: 'b.tar' } },
      counts: { added: 1, removed: 0, changed: 0, unchanged: 0 },
      files: [],
      diff_digest: '66'.repeat(32)
    });
    await waitFor(() => expect(diffConfigBackupsMock).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId('config-backup-diff')).toBeNull();
  });
});
