// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Approval card of review mode (#562).
 *
 * A request the assistant stored is approved here, as the signed-in user:
 * the card shows what the server stored (summary, text, before and after),
 * applies it by id, asks a second time before deleting data, makes a stale
 * request be checked again and then approved again, and reports every outcome
 * in words.
 */

import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api';
import AssistantApprovalCard from '$lib/components/labs/AssistantApprovalCard.svelte';
import type { AssistantReviewPlan } from '$lib/services/labAssistant';
import {
  REMOVE_PLAN_ID, REVIEW_PLAN_ID, lifecyclePlan, linkPlan, nodeRemovePlan, reviewEditPlan
} from './labAssistantFixtures';

const applyAssistantPlan = vi.fn();
const discardAssistantPlan = vi.fn();
const refreshAssistantPlan = vi.fn();
const loadAssistantPlan = vi.fn();

vi.mock('$lib/services/labAssistant', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/labAssistant')>();
  return {
    ...actual,
    applyAssistantPlan: (...args: unknown[]) => applyAssistantPlan(...args),
    discardAssistantPlan: (...args: unknown[]) => discardAssistantPlan(...args),
    refreshAssistantPlan: (...args: unknown[]) => refreshAssistantPlan(...args),
    loadAssistantPlan: (...args: unknown[]) => loadAssistantPlan(...args)
  };
});

function renderCard(plan: AssistantReviewPlan, props: Record<string, unknown> = {}) {
  return render(AssistantApprovalCard, { props: { plan, ...props } });
}

/** Wait past the moment after which a confirmation counts as a fresh press. */
const pastConfirmGuard = () => new Promise((resolve) => setTimeout(resolve, 450));

/** Each diff row as its cells: setting, before, after. */
function diffRows(): string[][] {
  return screen.getAllByTestId('approval-diff-row').map((row) =>
    Array.from(row.children).map((cell) => cell.textContent?.replace(/\s+/g, ' ').trim() ?? '')
  );
}

function refusal(reason: string, message = '', statusCode = 409) {
  return new ApiError(message, { statusCode, reason });
}

beforeEach(() => {
  vi.resetAllMocks();
  discardAssistantPlan.mockResolvedValue(undefined);
});

describe('approval card contents', () => {
  it('shows an edit as a before and after table with the server text and a restart note', () => {
    renderCard(reviewEditPlan());
    expect(screen.getByTestId('approval-title')).toHaveTextContent('Change a node');
    expect(screen.getByTestId('approval-summary')).toHaveTextContent('Change R1: 2 settings and 1 interface setting');
    expect(diffRows()).toEqual([
      ['R1 ram', '1024 MB', '2048 MB'],
      ['R1 ethernet', '2', '4'],
      ['R1 interface 0 planned mac', 'not set', '52:54:00:aa:bb:01']
    ]);
    expect(screen.getByTestId('approval-text')).toHaveTextContent('~ R1 ram: 1024 -> 2048');
    expect(screen.getByTestId('approval-restart')).toHaveTextContent('Restart required');
    expect(screen.getByTestId('approval-restart')).toHaveTextContent('R1 (ram)');
    expect(screen.getByTestId('approval-expiry')).toHaveTextContent('Expires in');
  });

  it('shows no restart note when nothing needs a restart', () => {
    const plan = reviewEditPlan();
    plan.preview.diff.restart_required = [];
    renderCard(plan);
    expect(screen.queryByTestId('approval-restart')).toBeNull();
  });

  it('shows a lifecycle request as one row per node, from state to state', () => {
    renderCard(lifecyclePlan('start'));
    expect(screen.getByTestId('approval-title')).toHaveTextContent('Start nodes');
    const rows = screen.getAllByTestId('approval-lifecycle-row').map((row) => row.textContent?.replace(/\s+/g, ' ').trim());
    expect(rows).toEqual(['R1: stopped → running', 'R2: stopped → running']);
    expect(screen.queryByTestId('approval-disk-warning')).toBeNull();
  });

  it('shows a link request as the settings that change', () => {
    renderCard(linkPlan());
    expect(screen.getByTestId('approval-link-target')).toHaveTextContent('Link lnk_001 · R1 eth0');
    expect(diffRows()).toEqual([
      ['state', 'up', 'down'],
      ['delay (ms)', '0', '80']
    ]);
  });

  it('shows a node removal with its facts, its links and the disk warning', () => {
    renderCard(nodeRemovePlan());
    expect(screen.getByTestId('approval-title')).toHaveTextContent('Remove a node');
    expect(screen.getByTestId('approval-node-facts')).toHaveTextContent('R2 · qemu vyos · vyos-1.4 · 1 vCPU · 1024 MB · 3 interfaces');
    expect(screen.getByTestId('approval-links-removed')).toHaveTextContent('R1 eth0 ↔ R2 eth0');
    expect(screen.getByTestId('approval-disk-warning')).toHaveTextContent('Deletes the node’s disk state.');
  });

  it('labels the card and its buttons so a screen reader knows what is approved', () => {
    renderCard(reviewEditPlan());
    expect(screen.getByRole('region', { name: 'Approval request: Change R1: 2 settings and 1 interface setting' })).toBeTruthy();
    // The scrollable text has its own name, so it is not a second region of the same name.
    expect(screen.getByRole('group', { name: 'Exact changes, as text: Change R1: 2 settings and 1 interface setting' })).toBeTruthy();
    expect(screen.getByRole('button', { name: /^Approve: Change R1/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /^Discard: Change R1/ })).toBeTruthy();
  });
});

describe('approving', () => {
  it('applies the stored request by id, with nothing else, and says it was applied', async () => {
    applyAssistantPlan.mockResolvedValue({
      plan_id: REVIEW_PLAN_ID, kind: 'edit', replayed: false, edit: { base_revision: 4, revision: 5 }
    });
    renderCard(reviewEditPlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applied'));
    expect(applyAssistantPlan).toHaveBeenCalledTimes(1);
    expect(applyAssistantPlan).toHaveBeenCalledWith(REVIEW_PLAN_ID, { revision: 4 });
    expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Applied: lab is now at revision 5.');
    // Approve is gone, so the focus moves to the card instead of falling to the page.
    await waitFor(() => expect(screen.getByTestId('approval-title')).toHaveFocus());
    expect(screen.queryByTestId('approval-approve')).toBeNull();
    expect(screen.queryByTestId('approval-discard')).toBeNull();
    // What changed stays on screen, including the restart it needs.
    expect(screen.getByTestId('approval-restart')).toBeTruthy();
  });

  it('shows the message the operation stored for a lifecycle request', async () => {
    applyAssistantPlan.mockResolvedValue({
      plan_id: lifecyclePlan().id, kind: 'lifecycle', replayed: false, lifecycle: { status: 'success', message: 'Started 2 nodes.' }
    });
    renderCard(lifecyclePlan('start'));
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Applied: Started 2 nodes.'));
  });

  it('reports a failed apply with the operation’s own reason and locks the card', async () => {
    applyAssistantPlan.mockRejectedValue(refusal('quota_exceeded', 'RAM is over your limit.', 409));
    loadAssistantPlan.mockResolvedValue({
      ...reviewEditPlan(), status: 'failed', valid: false, result: { status: 'fail', reason: 'quota_exceeded', message: 'RAM is over your limit.' }
    });
    renderCard(reviewEditPlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Failed: RAM is over your limit.'));
    expect(screen.queryByTestId('approval-approve')).toBeNull();
    // The stored reason is shown once, not again as an error.
    expect(screen.queryByTestId('approval-error')).toBeNull();
  });

  it('says a request that is already being applied is, and reads it again until it is done', async () => {
    applyAssistantPlan.mockRejectedValue(refusal('busy', 'This plan is being applied. Wait for its outcome.'));
    loadAssistantPlan.mockResolvedValue({ ...reviewEditPlan(), status: 'applying' });
    renderCard(reviewEditPlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Already being applied'));
    expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applying');
    expect(screen.queryByTestId('approval-approve')).toBeNull();
    expect(loadAssistantPlan).toHaveBeenCalledWith(REVIEW_PLAN_ID);
  });

  it('turns an expired answer into the Expired state', async () => {
    applyAssistantPlan.mockRejectedValue(refusal('plan_expired', 'This plan expired. Ask again to review a fresh one.', 410));
    renderCard(reviewEditPlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'expired'));
    expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Expired');
    expect(screen.queryByTestId('approval-approve')).toBeNull();
    expect(loadAssistantPlan).not.toHaveBeenCalled();
  });

  it('shows a request past its time as Expired without asking the server', () => {
    const plan = reviewEditPlan({ expires_at: new Date(Date.now() - 1000).toISOString() });
    renderCard(plan);
    expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'expired');
    expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Expired');
    expect(screen.queryByTestId('approval-approve')).toBeNull();
    expect(applyAssistantPlan).not.toHaveBeenCalled();
  });

  it('discards on request and shows that nothing was changed', async () => {
    renderCard(reviewEditPlan());
    await fireEvent.click(screen.getByTestId('approval-discard'));
    await waitFor(() => expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Discarded. Nothing was changed.'));
    expect(discardAssistantPlan).toHaveBeenCalledWith(REVIEW_PLAN_ID);
    expect(applyAssistantPlan).not.toHaveBeenCalled();
    expect(screen.queryByTestId('approval-approve')).toBeNull();
  });
});

describe('a stale request', () => {
  it('cannot be approved until it is checked again, and then needs approving again', async () => {
    const fresh = reviewEditPlan();
    fresh.preview.text = '~ R1 ram: 4096 -> 2048';
    fresh.preview.diff.changed = [{ node_id: 1, node: 'R1', field: 'ram', before: 4096, after: 2048 }];
    refreshAssistantPlan.mockResolvedValue(fresh);
    applyAssistantPlan.mockResolvedValue({
      plan_id: REVIEW_PLAN_ID, kind: 'edit', replayed: false, edit: { base_revision: 5, revision: 6 }
    });
    renderCard(reviewEditPlan({ stale: true, errors: [{ message: 'The lab changed after this was proposed.' }] }));
    expect(screen.getByTestId('approval-stale')).toHaveTextContent('The lab changed since this was proposed');
    expect(screen.getByTestId('approval-errors')).toHaveTextContent('The lab changed after this was proposed.');
    expect(screen.getByTestId('approval-expiry')).toHaveTextContent('Stale');
    expect(screen.getByTestId('approval-approve')).toBeDisabled();

    await fireEvent.click(screen.getByTestId('approval-refresh'));
    await waitFor(() => expect(screen.getByTestId('approval-rechecked')).toBeTruthy());
    expect(refreshAssistantPlan).toHaveBeenCalledWith(REVIEW_PLAN_ID);
    // The new preview is shown, and nothing was applied by checking.
    expect(screen.getByTestId('approval-text')).toHaveTextContent('4096 -> 2048');
    expect(screen.getAllByTestId('approval-diff-row')[0]).toHaveTextContent('4096 MB');
    expect(screen.queryByTestId('approval-stale')).toBeNull();
    expect(applyAssistantPlan).not.toHaveBeenCalled();

    expect(screen.getByTestId('approval-approve')).not.toBeDisabled();
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applied'));
    expect(applyAssistantPlan).toHaveBeenCalledTimes(1);
  });

  it('turns stale when the server refuses the apply because the lab changed', async () => {
    applyAssistantPlan.mockRejectedValue(refusal('plan_stale', 'The lab changed since this plan was reviewed.'));
    loadAssistantPlan.mockResolvedValue({ ...reviewEditPlan(), stale: true });
    renderCard(reviewEditPlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-stale')).toBeTruthy());
    expect(screen.getByTestId('approval-error')).toHaveTextContent('Check it again before applying.');
    expect(screen.getByTestId('approval-approve')).toBeDisabled();
    expect(screen.getByTestId('approval-refresh')).toBeTruthy();
  });
});

describe('a request that changed under its preview', () => {
  it('sends the revision it showed, and on plan_changed shows the new preview and needs a fresh Approve', async () => {
    const moved = reviewEditPlan({ lab: { ...reviewEditPlan().lab, revision: 6 } });
    moved.preview.text = '~ R1 ram: 4096 -> 2048';
    moved.preview.diff.changed = [{ node_id: 1, node: 'R1', field: 'ram', before: 4096, after: 2048 }];
    applyAssistantPlan.mockRejectedValueOnce(
      refusal('plan_changed', 'This request changed since you reviewed it; review it again')
    );
    loadAssistantPlan.mockResolvedValue(moved);
    applyAssistantPlan.mockResolvedValueOnce({
      plan_id: REVIEW_PLAN_ID, kind: 'edit', replayed: false, edit: { base_revision: 6, revision: 7 }
    });
    renderCard(reviewEditPlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-text')).toHaveTextContent('4096 -> 2048'));
    expect(applyAssistantPlan).toHaveBeenCalledTimes(1);
    expect(applyAssistantPlan).toHaveBeenLastCalledWith(REVIEW_PLAN_ID, { revision: 4 });
    expect(screen.getByTestId('approval-error')).toHaveTextContent('This request changed since you reviewed it');
    expect(screen.getByTestId('approval-rechecked')).toBeTruthy();
    expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'proposed');

    // Nothing was applied: a fresh Approve sends the revision of the preview now on screen.
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applied'));
    expect(applyAssistantPlan).toHaveBeenCalledTimes(2);
    expect(applyAssistantPlan).toHaveBeenLastCalledWith(REVIEW_PLAN_ID, { revision: 6 });
  });
});

describe('a request that deletes data', () => {
  it('asks a second time before removing a node, and sends the confirmation with it', async () => {
    applyAssistantPlan.mockResolvedValue({
      plan_id: REMOVE_PLAN_ID, kind: 'node_remove', replayed: false, node_remove: { node_id: 2, revision: 5, message: 'Removed R2.' }
    });
    renderCard(nodeRemovePlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    const confirm = screen.getByTestId('approval-confirm');
    expect(within(confirm).getByText('Remove R2 and delete its disk?')).toBeTruthy();
    expect(applyAssistantPlan).not.toHaveBeenCalled();
    // Focus lands on the safe answer, so a held Enter cannot reach the destructive button.
    await waitFor(() => expect(screen.getByTestId('approval-confirm-back')).toHaveFocus());

    await pastConfirmGuard();
    await fireEvent.click(screen.getByTestId('approval-confirm-apply'));
    await waitFor(() => expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Applied: Removed R2.'));
    expect(applyAssistantPlan).toHaveBeenCalledTimes(1);
    expect(applyAssistantPlan).toHaveBeenCalledWith(REMOVE_PLAN_ID, { revision: 4, confirm: true });
  });

  it('ignores a confirmation that arrives with the question, and a held key, and takes a fresh press', async () => {
    applyAssistantPlan.mockResolvedValue({
      plan_id: REMOVE_PLAN_ID, kind: 'node_remove', replayed: false, node_remove: { node_id: 2, revision: 5, message: 'Removed R2.' }
    });
    renderCard(nodeRemovePlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    const confirm = screen.getByTestId('approval-confirm-apply');
    // A double or held Enter lands within moments of the question appearing.
    await fireEvent.click(confirm);
    expect(applyAssistantPlan).not.toHaveBeenCalled();

    await pastConfirmGuard();
    // A key repeat is refused (its default action, a click, is cancelled); the first press is not.
    expect(await fireEvent.keyDown(confirm, { key: 'Enter', repeat: true })).toBe(false);
    expect(await fireEvent.keyDown(confirm, { key: 'Enter', repeat: false })).toBe(true);
    expect(applyAssistantPlan).not.toHaveBeenCalled();

    await fireEvent.click(confirm);
    await waitFor(() => expect(applyAssistantPlan).toHaveBeenCalledTimes(1));
  });

  it('closes the question with Escape and puts the focus back on Approve', async () => {
    renderCard(nodeRemovePlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await fireEvent.keyDown(screen.getByTestId('approval-confirm-back'), { key: 'Escape' });
    expect(screen.queryByTestId('approval-confirm')).toBeNull();
    await waitFor(() => expect(screen.getByTestId('approval-approve')).toHaveFocus());
    expect(applyAssistantPlan).not.toHaveBeenCalled();
  });

  it('puts the focus back on Approve after Keep it', async () => {
    renderCard(nodeRemovePlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await fireEvent.click(screen.getByTestId('approval-confirm-back'));
    await waitFor(() => expect(screen.getByTestId('approval-approve')).toHaveFocus());
  });

  it('applies nothing when the second question is declined', async () => {
    renderCard(nodeRemovePlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await fireEvent.click(screen.getByTestId('approval-confirm-back'));
    expect(screen.queryByTestId('approval-confirm')).toBeNull();
    expect(screen.getByTestId('approval-approve')).toBeTruthy();
    expect(applyAssistantPlan).not.toHaveBeenCalled();
  });

  it('asks about the disk state before wiping nodes', async () => {
    applyAssistantPlan.mockResolvedValue({
      plan_id: lifecyclePlan().id, kind: 'lifecycle', replayed: false, lifecycle: { status: 'success', message: 'Wiped 2 nodes.' }
    });
    renderCard(lifecyclePlan('wipe'));
    expect(screen.getByTestId('approval-disk-warning')).toHaveTextContent('Wiping deletes the nodes’ disk state.');
    await fireEvent.click(screen.getByTestId('approval-approve'));
    expect(screen.getByTestId('approval-confirm')).toHaveTextContent('Wipe R1, R2 and delete their disk state?');
    await pastConfirmGuard();
    await fireEvent.click(screen.getByTestId('approval-confirm-apply'));
    await waitFor(() => expect(applyAssistantPlan).toHaveBeenCalledWith(lifecyclePlan().id, { revision: 4, confirm: true }));
  });

  it('does not ask twice for a request that deletes nothing', async () => {
    applyAssistantPlan.mockResolvedValue({
      plan_id: lifecyclePlan().id, kind: 'lifecycle', replayed: false, lifecycle: { status: 'success', message: 'Stopped 2 nodes.' }
    });
    renderCard(lifecyclePlan('stop'));
    await fireEvent.click(screen.getByTestId('approval-approve'));
    expect(screen.queryByTestId('approval-confirm')).toBeNull();
    await waitFor(() => expect(applyAssistantPlan).toHaveBeenCalledWith(lifecyclePlan().id, { revision: 4 }));
  });
});


describe('the outcome reaches the page even when the card is gone', () => {
  it('reports the result of an apply that finishes after the card was removed', async () => {
    let finish: (value: unknown) => void = () => {};
    applyAssistantPlan.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    const onUpdate = vi.fn();
    const onApplied = vi.fn();
    const onApplyStart = vi.fn();
    const onApplyEnd = vi.fn();
    const view = renderCard(reviewEditPlan(), { onUpdate, onApplied, onApplyStart, onApplyEnd });
    await fireEvent.click(screen.getByTestId('approval-approve'));
    // Marked in progress at once, for whichever card the page shows meanwhile.
    expect(onApplyStart).toHaveBeenCalledWith(REVIEW_PLAN_ID);
    expect(onUpdate).toHaveBeenLastCalledWith(expect.objectContaining({ status: 'applying' }));
    view.unmount();

    const result = { plan_id: REVIEW_PLAN_ID, kind: 'edit', replayed: false, edit: { base_revision: 4, revision: 5 } };
    finish(result);
    await waitFor(() => expect(onApplied).toHaveBeenCalledWith(result));
    expect(onUpdate).toHaveBeenLastCalledWith(expect.objectContaining({ status: 'applied' }));
    expect(onApplyEnd).toHaveBeenCalledWith(REVIEW_PLAN_ID);
  });

  it('shows a rebuilt card as being applied, and does not offer Approve again', () => {
    renderCard(reviewEditPlan({ status: 'applying' }), { inFlight: true });
    expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applying');
    expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Already being applied');
    expect(screen.queryByTestId('approval-approve')).toBeNull();
  });

  it('keeps following an apply that is on its way when the server still says proposed', async () => {
    vi.useFakeTimers();
    try {
      loadAssistantPlan.mockResolvedValue(reviewEditPlan());
      renderCard(reviewEditPlan({ status: 'applying' }), { inFlight: true });
      await vi.advanceTimersByTimeAsync(1600);
      expect(loadAssistantPlan).toHaveBeenCalled();
      expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applying');
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('an apply that takes long', () => {
  it('follows it for three minutes, then offers to look again instead of sticking', async () => {
    vi.useFakeTimers();
    try {
      loadAssistantPlan.mockResolvedValue(reviewEditPlan({ status: 'applying' }));
      renderCard(reviewEditPlan({ status: 'applying' }));
      await vi.advanceTimersByTimeAsync(150_000);
      expect(screen.queryByTestId('approval-still-running')).toBeNull();
      await vi.advanceTimersByTimeAsync(35_000);
      expect(screen.getByTestId('approval-still-running')).toHaveTextContent('Still running');
      const reads = loadAssistantPlan.mock.calls.length;

      loadAssistantPlan.mockResolvedValue({ ...reviewEditPlan(), status: 'applied', result: { message: 'Done late.' } });
      await fireEvent.click(screen.getByTestId('approval-look-again'));
      await vi.advanceTimersByTimeAsync(0);
      expect(loadAssistantPlan.mock.calls.length).toBeGreaterThan(reads);
      expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Applied: Done late.');
      expect(screen.queryByTestId('approval-still-running')).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('stops its clock once the request is no longer waiting for approval', async () => {
    vi.useFakeTimers();
    try {
      applyAssistantPlan.mockResolvedValue({
        plan_id: REVIEW_PLAN_ID, kind: 'edit', replayed: false, edit: { base_revision: 4, revision: 5 }
      });
      renderCard(reviewEditPlan());
      expect(vi.getTimerCount()).toBe(1);
      await fireEvent.click(screen.getByTestId('approval-approve'));
      await vi.advanceTimersByTimeAsync(0);
      expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applied');
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('a result that another approval produced', () => {
  it('reads the stored plan instead of marking the preview on screen as applied', async () => {
    applyAssistantPlan.mockResolvedValue({
      plan_id: REVIEW_PLAN_ID, kind: 'edit', replayed: true, edit: { base_revision: 4, revision: 5 }
    });
    loadAssistantPlan.mockResolvedValue({ ...reviewEditPlan(), status: 'applied', result: { revision: 9, message: 'Updated by the other approval.' } });
    const onApplied = vi.fn();
    renderCard(reviewEditPlan(), { onApplied });
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Applied: Updated by the other approval.'));
    expect(loadAssistantPlan).toHaveBeenCalledWith(REVIEW_PLAN_ID);
    expect(onApplied).toHaveBeenCalledTimes(1);
  });
});


describe('what the card does not undo or steal', () => {
  it('keeps the focus where the user is typing when the apply ends', async () => {
    applyAssistantPlan.mockResolvedValue({
      plan_id: REVIEW_PLAN_ID, kind: 'edit', replayed: false, edit: { base_revision: 4, revision: 5 }
    });
    const box = document.createElement('textarea');
    document.body.appendChild(box);
    try {
      renderCard(reviewEditPlan());
      await fireEvent.click(screen.getByTestId('approval-approve'));
      box.focus();
      await waitFor(() => expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applied'));
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(box).toHaveFocus();
    } finally {
      box.remove();
    }
  });

  it('does not show a finished request as waiting again when a read that predates its end arrives', async () => {
    vi.useFakeTimers();
    try {
      let answer: (plan: unknown) => void = () => {};
      loadAssistantPlan.mockReturnValue(new Promise((resolve) => (answer = resolve)));
      const onUpdate = vi.fn();
      const view = renderCard(reviewEditPlan({ status: 'applying' }), { onUpdate });
      await vi.advanceTimersByTimeAsync(1600);
      expect(loadAssistantPlan).toHaveBeenCalledTimes(1);

      // The apply ends while the read is on its way.
      await view.rerender({ plan: reviewEditPlan({ status: 'applied', valid: false, result: { message: 'Done.' } }) });
      answer(reviewEditPlan());
      await vi.advanceTimersByTimeAsync(0);
      expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applied');
      expect(screen.queryByTestId('approval-approve')).toBeNull();
      expect(onUpdate).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it('closes the second question when the plan goes stale or moves to another revision under it', async () => {
    const view = renderCard(nodeRemovePlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    expect(screen.getByTestId('approval-confirm')).toBeTruthy();
    await view.rerender({ plan: nodeRemovePlan({ stale: true }) });
    expect(screen.queryByTestId('approval-confirm')).toBeNull();
    expect(screen.getByTestId('approval-refresh')).toBeTruthy();
    expect(screen.getByTestId('approval-approve')).toBeDisabled();

    await view.rerender({ plan: nodeRemovePlan() });
    await fireEvent.click(screen.getByTestId('approval-approve'));
    expect(screen.getByTestId('approval-confirm')).toBeTruthy();
    await view.rerender({ plan: nodeRemovePlan({ lab: { ...nodeRemovePlan().lab, revision: 5 } }) });
    expect(screen.queryByTestId('approval-confirm')).toBeNull();
    expect(applyAssistantPlan).not.toHaveBeenCalled();
  });
});
