// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * #470 — the approvals group on the profile's MCP tab: one card, a compact
 * row per operation that says how many requests wait, and a Refresh that
 * reads every list again.
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import LabApprovals from '$lib/components/profile/LabApprovals.svelte';

const { request } = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock('$lib/api', () => ({ apiRequest: request }));

const OPERATIONS: ReadonlyArray<[string, string]> = [
  ['wipe', 'Node wipe approvals'],
  ['console', 'Console configuration approvals'],
  ['delete', 'Lab deletion approvals'],
  ['folder', 'Folder deletion approvals'],
  ['startup', 'Startup configuration approvals'],
  ['restore', 'Configuration restore approvals']
];
const PATHS = [
  '/labs/_/wipe-approvals',
  '/labs/_/console-approvals',
  '/labs/_/delete-approvals',
  '/folders/_/delete-approvals',
  '/labs/_/startup-config-approvals',
  '/labs/_/config-restore-approvals'
];
const empty = { data: { approvals: [] } };

beforeEach(() => request.mockReset());

describe('LabApprovals (#470)', () => {
  it('lists the operations as compact rows in one card, with Refresh as their only button', async () => {
    request.mockResolvedValue(empty);
    render(LabApprovals);

    expect(await screen.findAllByText('No pending requests.')).toHaveLength(OPERATIONS.length);
    expect(screen.getByRole('heading', { level: 2, name: 'Approvals' })).toBeInTheDocument();
    const rows = OPERATIONS.map(([operation]) => screen.getByTestId(`lab-approvals-${operation}`));
    for (let index = 1; index < rows.length; index += 1) {
      expect(rows[index - 1].compareDocumentPosition(rows[index]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    }
    for (const [operation, title] of OPERATIONS) {
      expect(screen.getByRole('heading', { level: 3, name: title })).toHaveAttribute('id', `${operation}-approvals-heading`);
      expect(screen.getByTestId(`lab-approvals-${operation}`)).toHaveAttribute('aria-labelledby', `${operation}-approvals-heading`);
      expect(screen.queryByTestId(`lab-approvals-${operation}-pending`)).toBeNull();
    }
    expect(screen.getAllByRole('button').map((button) => button.textContent?.trim())).toEqual(['Refresh']);
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('reads every list again on Refresh', async () => {
    request.mockResolvedValue(empty);
    render(LabApprovals);
    await waitFor(() => expect(request).toHaveBeenCalledTimes(OPERATIONS.length));
    const paths = () => request.mock.calls.map(([path]) => path);
    expect(paths()).toEqual(PATHS);

    await fireEvent.click(screen.getByTestId('lab-approvals-refresh'));
    await waitFor(() => expect(request).toHaveBeenCalledTimes(OPERATIONS.length * 2));
    expect(paths()).toEqual([...PATHS, ...PATHS]);
    expect(screen.getAllByText('No pending requests.')).toHaveLength(OPERATIONS.length);
  });

  it('counts the requests waiting on a row', async () => {
    request.mockResolvedValueOnce({
      data: {
        approvals: [
          {
            id: 'review-1', state: 'pending', credential_name: 'Training client', credential_id: 'public-prefix',
            lab: '/Training/one.json', revision: 3, effects: ['Deletes the node runtime disk.'],
            nodes: [{ node_id: 4, name: 'Router A', observed: 'stopped' }],
            expires_at: new Date(Date.now() + 5 * 60_000).toISOString()
          },
          {
            id: 'review-2', state: 'pending', credential_name: 'Training client', credential_id: 'public-prefix',
            lab: '/Training/two.json', revision: 5, effects: ['Deletes the node runtime disk.'],
            nodes: [{ node_id: 1, name: 'Router B', observed: 'stopped' }],
            expires_at: new Date(Date.now() + 5 * 60_000).toISOString()
          }
        ]
      }
    });
    request.mockResolvedValue(empty);
    render(LabApprovals);

    expect(await screen.findByTestId('lab-approvals-wipe-pending')).toHaveTextContent('2 requests');
    expect(screen.getByText('/Training/one.json · 1 node')).toBeInTheDocument();
    expect(screen.getByText('/Training/two.json · 1 node')).toBeInTheDocument();
    expect(screen.getAllByText('No pending requests.')).toHaveLength(OPERATIONS.length - 1);
    expect(screen.getAllByRole('button', { name: 'Deny request' })).toHaveLength(2);
  });

  it('shows a folder deletion as its labs and their nodes, and decides it on the folder route (#782)', async () => {
    const router = { node_id: 1, name: 'Router A', observed: 'running' };
    const approval = {
      id: 'folder-1', state: 'pending', credential_name: 'Training client', credential_id: 'public-prefix',
      folder: '/Training/old', effects: ['Permanently deletes the folder /Training/old.'],
      labs: [
        { path: '/Training/old/one.json', name: 'One', owner: 'alice', nodes: [router] },
        // The same node id in another lab is another node.
        { path: '/Training/old/two.json', name: 'Two', owner: null, nodes: [{ ...router, name: 'Router B' }] }
      ],
      expires_at: new Date(Date.now() + 5 * 60_000).toISOString()
    };
    request.mockImplementation(async (path: string) =>
      path === '/folders/_/delete-approvals' ? { data: { approvals: [approval] } } : empty
    );
    render(LabApprovals);

    expect(await screen.findByTestId('lab-approvals-folder-pending')).toHaveTextContent('1 request');
    const row = screen.getByTestId('lab-approvals-folder');
    expect(screen.getByText('/Training/old · 2 labs')).toBeInTheDocument();
    expect(row).toHaveTextContent('One · /Training/old/one.json · owner alice');
    expect(row).toHaveTextContent('Two · /Training/old/two.json');
    expect(row).toHaveTextContent('Router A · node 1 · running');
    expect(row).toHaveTextContent('Router B · node 1 · running');
    expect(row).not.toHaveTextContent('Revision');
    expect(row).toHaveTextContent('Permanently deletes the folder /Training/old.');

    await fireEvent.click(screen.getByRole('button', { name: 'Approve folder deletion' }));

    await waitFor(() =>
      expect(request).toHaveBeenCalledWith('/folders/_/delete-approvals/folder-1/decision', {
        method: 'POST', body: { approve: true }, suppressToast: true
      })
    );
    expect(await screen.findByRole('status')).toHaveTextContent('Folder deletion approved.');
  });

  it('lists an NVRAM restore request in the shared configuration restore queue (#796)', async () => {
    const approval = {
      id: 'nvram-review-1',
      operation: 'nvram_restore',
      state: 'pending',
      credential_name: 'Training client',
      credential_id: 'public-prefix',
      lab: '/Training/lab.json',
      node_id: 4,
      node_name: 'Router A',
      stopped: true,
      archive: { name: '20261220T120000Z-pre-change.tar', manifest_sha256: 'aa'.repeat(32) },
      counts: { create: 1, replace: 1, unchanged: 0, delete: 0 },
      acknowledged: false,
      review_digest: 'cd'.repeat(32),
      effects: {
        requires_stopped: true,
        downtime: 'Keep the node stopped while the selection changes.',
        summary: '2 NVRAM component(s) would change on the next Saved boot.'
      },
      files: [],
      expires_at: new Date(Date.now() + 5 * 60_000).toISOString()
    };
    request.mockImplementation(async (path: string) =>
      path === '/labs/_/config-restore-approvals'
        ? { data: { approvals: [approval] } }
        : empty
    );
    render(LabApprovals);

    expect(await screen.findByTestId('lab-approvals-restore-pending')).toHaveTextContent('1 request');
    expect(screen.getByText('/Training/lab.json · Router A · node 4 · stopped')).toBeInTheDocument();
    expect(screen.getByText('NVRAM restore')).toBeInTheDocument();
    expect(screen.getAllByText('No pending requests.')).toHaveLength(OPERATIONS.length - 1);
  });

  it('says so on the row when a list cannot be read', async () => {
    request.mockRejectedValueOnce(new Error('boom'));
    request.mockResolvedValue(empty);
    render(LabApprovals);

    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load approvals.');
    expect(screen.getByTestId('lab-approvals-wipe')).toContainElement(screen.getByRole('alert'));
    expect(screen.getAllByText('No pending requests.')).toHaveLength(OPERATIONS.length - 1);
  });
});
