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
  ['startup', 'Startup configuration approvals']
];
const PATHS = OPERATIONS.map(([operation]) => `/labs/_/${operation === 'startup' ? 'startup-config' : operation}-approvals`);
const empty = { data: { approvals: [] } };

beforeEach(() => request.mockReset());

describe('LabApprovals (#470)', () => {
  it('lists the four operations as compact rows in one card, with Refresh as their only button', async () => {
    request.mockResolvedValue(empty);
    render(LabApprovals);

    expect(await screen.findAllByText('No pending requests.')).toHaveLength(4);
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
    await waitFor(() => expect(request).toHaveBeenCalledTimes(4));
    const paths = () => request.mock.calls.map(([path]) => path);
    expect(paths()).toEqual(PATHS);

    await fireEvent.click(screen.getByTestId('lab-approvals-refresh'));
    await waitFor(() => expect(request).toHaveBeenCalledTimes(8));
    expect(paths()).toEqual([...PATHS, ...PATHS]);
    expect(screen.getAllByText('No pending requests.')).toHaveLength(4);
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
    expect(screen.getAllByText('No pending requests.')).toHaveLength(3);
    expect(screen.getAllByRole('button', { name: 'Deny request' })).toHaveLength(2);
  });

  it('says so on the row when a list cannot be read', async () => {
    request.mockRejectedValueOnce(new Error('boom'));
    request.mockResolvedValue(empty);
    render(LabApprovals);

    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load approvals.');
    expect(screen.getByTestId('lab-approvals-wipe')).toContainElement(screen.getByRole('alert'));
    expect(screen.getAllByText('No pending requests.')).toHaveLength(3);
  });
});
