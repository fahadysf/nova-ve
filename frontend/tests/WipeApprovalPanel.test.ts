import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import LabApprovalPanel from '$lib/components/profile/LabApprovalPanel.svelte';

const { request } = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock('$lib/api', () => ({ apiRequest: request }));

beforeEach(() => request.mockReset());

describe('LabApprovalPanel', () => {
  it('shows the exact target before submitting a signed-in approval', async () => {
    request.mockResolvedValueOnce({
      data: {
        approvals: [
          {
            id: 'opaque-review',
            state: 'pending',
            credential_name: 'Training client',
            credential_id: 'public-prefix',
            lab: '/Training/lab.json',
            revision: 7,
            effects: ['Deletes the node runtime disk.'],
            nodes: [{ node_id: 4, name: 'Router A', observed: 'stopped' }],
            expires_at: new Date(Date.now() + 5 * 60_000).toISOString()
          }
        ]
      }
    });
    request.mockResolvedValueOnce({ data: {} });
    request.mockResolvedValueOnce({ data: { approvals: [] } });
    const { container } = render(LabApprovalPanel);
    await screen.findByText('/Training/lab.json · 1 node');
    // #470: the row counts what waits, and its buttons are the profile's
    // action and danger buttons.
    expect(screen.getByTestId('lab-approvals-wipe-pending')).toHaveTextContent('1 request');
    expect(screen.getByRole('button', { name: 'Deny request' })).toHaveClass('inline-flex', 'items-center', 'whitespace-nowrap');
    expect(screen.getByRole('button', { name: 'Approve wipe' })).toHaveClass('border-red-500/50', 'whitespace-nowrap');
    container.querySelector('details')!.open = true;
    expect(screen.getByText('Deletes the node runtime disk.')).toBeInTheDocument();
    expect(screen.getByText('Router A · node 4 · stopped')).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Approve wipe' }));
    await waitFor(() => {
      expect(request).toHaveBeenCalledWith('/labs/_/wipe-approvals/opaque-review/decision', {
        method: 'POST', body: { approve: true }, suppressToast: true
      });
    });
    expect(await screen.findByRole('status')).toHaveTextContent('Wipe approved');
  });

  it('reviews the exact console snippet and node through the same panel', async () => {
    request.mockResolvedValue({
      data: {
        approvals: [{
          id: 'console-review', state: 'pending', credential_name: 'Training client',
          lab: '/Training/lab.json', revision: 8,
          node: { id: 4, name: 'Router A' }, snippet: { name: 'Interface settings' },
          effects: ['Change the selected interface settings.'],
          expires_at: new Date(Date.now() + 5 * 60_000).toISOString()
        }]
      }
    });
    const { container } = render(LabApprovalPanel, { props: { operation: 'console' } });
    await screen.findByText('/Training/lab.json · Router A · node 4');
    container.querySelector('details')!.open = true;
    expect(screen.getByText('Interface settings')).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Deny request' }));
    await waitFor(() => {
      expect(request).toHaveBeenCalledWith('/labs/_/console-approvals/console-review/decision', {
        method: 'POST', body: { approve: false }, suppressToast: true
      });
    });
  });
});
