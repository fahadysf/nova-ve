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
  CONFIG_PLAN_ID, REMOVE_PLAN_ID, REVIEW_PLAN_ID, consoleConfigPlan, consoleConfigRunResult, lifecyclePlan, linkPlan, nodeRemovePlan, reviewEditPlan, tasksPlan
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

/** A configuration line row as the user reads it: the space markers drawn as spaces again. */
const readLine = (row: HTMLElement) => row.textContent?.replace(/·/g, ' ').replace(/\s+/g, ' ').trim();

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


describe('a console configuration request', () => {
  it('cannot be approved while the turn that proposed it is still running, and says why', async () => {
    const plan = consoleConfigPlan();
    const { rerender } = renderCard(plan, { turnRunning: true });
    const approve = screen.getByTestId('approval-approve') as HTMLButtonElement;
    expect(approve.disabled).toBe(true);
    expect(screen.getByTestId('approval-wait-turn')).toHaveTextContent('Approve once the assistant has finished its reply.');
    await fireEvent.click(approve);
    expect(applyAssistantPlan).not.toHaveBeenCalled();

    await rerender({ plan, turnRunning: false });
    expect((screen.getByTestId('approval-approve') as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByTestId('approval-wait-turn')).toBeNull();
  });

  it('leaves other requests approvable while the turn runs', () => {
    renderCard(reviewEditPlan(), { turnRunning: true });
    expect((screen.getByTestId('approval-approve') as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByTestId('approval-wait-turn')).toBeNull();
  });

  it('shows the node and profile, a warning, how lines are applied, every line numbered, and the save choice', () => {
    renderCard(consoleConfigPlan());
    expect(screen.getByTestId('approval-title')).toHaveTextContent('Type on R1 console (Cisco IOS family)');
    expect(screen.getByTestId('approval-device-warning')).toHaveTextContent('Changes the device configuration.');
    expect(screen.getByTestId('approval-config-note')).toHaveTextContent('applied line by line as typed');
    expect(screen.getByTestId('approval-config-note')).toHaveTextContent('no rollback');
    // Every space between words is drawn as a marker, so none is lost at a wrap.
    const rows = screen.getAllByTestId('approval-config-line');
    expect(rows.map((row) => row.textContent?.replace(/\s+/g, ' ').trim())).toEqual([
      '1 interface·Ethernet0/1', '2 ·ip·address·10.0.0.1·255.255.255.0', '3 ·no·shutdown'
    ]);
    expect(rows.map(readLine)).toEqual(['1 interface Ethernet0/1', '2 ip address 10.0.0.1 255.255.255.0', '3 no shutdown']);
    expect(screen.getByTestId('approval-config-save')).toHaveTextContent('Save to startup: requested');
    expect(screen.getByTestId('approval-config-prompt')).toHaveTextContent('R1#');
    expect(screen.queryByTestId('approval-redacted-note')).toBeNull();
    expect(screen.queryByTestId('approval-confirm')).toBeNull();
    expect(screen.getByTestId('approval-approve')).toBeTruthy();
  });

  it('says no to saving and shows the commit behaviour of a platform that commits', () => {
    const plan = consoleConfigPlan({}, ['set interfaces ethernet eth1 address 10.0.0.1/24'], false);
    plan.preview.diff.apply_mode = 'commit';
    plan.preview.diff.profile = { id: 'vyos', name: 'VyOS' };
    plan.preview.diff.note = 'Typed in configuration mode and committed together at the end; on an error nothing is committed and the changes are discarded.';
    plan.preview.diff.prompt = null;
    renderCard(plan);
    expect(screen.getByTestId('approval-title')).toHaveTextContent('Type on R1 console (VyOS)');
    expect(screen.getByTestId('approval-config-note')).toHaveTextContent('nothing is committed');
    expect(screen.getByTestId('approval-config-save')).toHaveTextContent('Save to startup: no');
    expect(screen.queryByTestId('approval-config-prompt')).toBeNull();
  });

  it('shows a save-only request as saving the running configuration, with no lines', () => {
    renderCard(consoleConfigPlan({}, [], true));
    expect(screen.getByTestId('approval-title')).toHaveTextContent('Save the running configuration on R1');
    expect(screen.queryByTestId('approval-config-lines')).toBeNull();
    expect(screen.getByTestId('approval-config-note')).toHaveTextContent('Saves the running configuration; nothing else is typed.');
    expect(screen.getByTestId('approval-config-save')).toHaveTextContent('Save to startup: requested');
  });

  it('renders every value as plain text, never as markup', () => {
    renderCard(consoleConfigPlan({}, ['banner motd <img src=x onerror=alert(1)>']));
    expect(readLine(screen.getByTestId('approval-config-line'))).toBe('1 banner motd <img src=x onerror=alert(1)>');
    expect(document.querySelector('[data-testid=approval-card] img')).toBeNull();
  });

  it('keeps long lines inside the card: they wrap anywhere without hiding a space or splitting a word silently', () => {
    renderCard(consoleConfigPlan({}, ['x'.repeat(240), 'ip route 0.0.0.0/0 10.0.0.254 name uplink-to-the-core']));
    const block = screen.getByTestId('approval-config-lines');
    const long = within(block).getByText('x'.repeat(240));
    // `break-all` would split a word wherever the row ends; `overflow-wrap:anywhere` only when it cannot fit.
    expect(long.className).toContain('[overflow-wrap:anywhere]');
    expect(long.className).not.toContain('break-all');
    expect(long.className).toContain('whitespace-pre-wrap');
    expect(long.className).toContain('min-w-0');
    expect(block.className).not.toMatch(/overflow-x|whitespace-nowrap|break-all/);
    expect(screen.getByTestId('approval-card').className).toContain('min-w-0');
    // The text stays whole in the page, so a wrap never changes what is copied or read.
    const route = screen.getAllByTestId('approval-config-line')[1];
    expect(readLine(route)).toBe('2 ip route 0.0.0.0/0 10.0.0.254 name uplink-to-the-core');
  });

  it('draws a marker for every space, so a space at a wrap or beside a hyphen is never invisible', () => {
    const long = 'description uplink-to-core-switch-through-a-very-long-unbroken-description-ENDOFLINE';
    renderCard(consoleConfigPlan({}, [long, ' ip address  10.0.0.1 ', 'exit']));
    const [hyphenated, odd, plain] = screen.getAllByTestId('approval-config-line');
    // One marker per space, in the DOM, not only in a class name.
    const markers = within(hyphenated).getAllByTestId('approval-space');
    expect(markers).toHaveLength(long.split(' ').length - 1);
    expect(markers.every((marker) => marker.textContent === '·' && marker.getAttribute('aria-hidden') === 'true')).toBe(true);
    expect(markers[0].className).toContain('text-gray-400');
    // A hyphen break and a space break can no longer look alike: the first has a marker, the second none.
    expect(hyphenated.textContent).toContain('description·uplink-to-core-switch-through');
    expect(hyphenated.textContent).not.toMatch(/core-·switch/);
    // Leading, trailing and doubled spaces each get theirs, too (an empty word on either side).
    expect(within(odd).getAllByTestId('approval-space')).toHaveLength(5);
    expect(readLine(odd)).toBe('2 ip address 10.0.0.1');
    // The whole line is what a screen reader hears; the markers are silent.
    expect(within(hyphenated).getByRole('img')).toHaveAttribute('aria-label', long);
    expect(within(odd).getByRole('img')).toHaveAttribute('aria-label', ' ip address  10.0.0.1 ');
    // A one-word line has no space to mark.
    expect(within(plain).queryAllByTestId('approval-space')).toHaveLength(0);
    expect(within(plain).queryByRole('img')).toBeNull();
    expect(plain).toHaveTextContent('3 exit');
  });

  it('shows a tab as an arrow', () => {
    renderCard(consoleConfigPlan({}, ['description\tuplink']));
    const [tab] = screen.getAllByTestId('approval-config-line');
    expect(tab).toHaveTextContent('description→uplink');
    expect(within(tab).getByRole('img')).toHaveAttribute('aria-label', 'description\tuplink');
  });

  it('gives the line numbers a fixed column and announces them with the list', () => {
    renderCard(consoleConfigPlan());
    const list = screen.getByRole('list', { name: 'Lines to type, in order' });
    const first = within(list).getAllByRole('listitem')[0];
    const number = first.firstElementChild as HTMLElement;
    expect(number).toHaveTextContent('1');
    expect(number.className).toContain('w-[2ch]');
    expect(number.className).toContain('text-right');
    expect(number.className).toContain('tabular-nums');
    expect(number).not.toHaveAttribute('aria-hidden');
  });

  it('approves like the other requests: by id, with the revision on screen, no second confirm', async () => {
    applyAssistantPlan.mockResolvedValue({
      plan_id: CONFIG_PLAN_ID, kind: 'console_config', replayed: false, console_config: consoleConfigRunResult()
    });
    renderCard(consoleConfigPlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applied'));
    expect(applyAssistantPlan).toHaveBeenCalledTimes(1);
    expect(applyAssistantPlan).toHaveBeenCalledWith(CONFIG_PLAN_ID, { revision: 4 });
    expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Applied: Typed 3 lines on R1 and saved.');
  });

  it('after the run shows each line with its status, the redacted lines, and what the run did', async () => {
    applyAssistantPlan.mockResolvedValue({
      plan_id: CONFIG_PLAN_ID, kind: 'console_config', replayed: false, console_config: consoleConfigRunResult()
    });
    renderCard(consoleConfigPlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-run-lines')).toBeTruthy());
    const rows = screen.getAllByTestId('approval-run-line');
    expect(rows.map((row) => row.getAttribute('data-line-status'))).toEqual(['ok', 'ok', 'ok']);
    expect(readLine(rows[0])).toBe('1 interface [redacted] ok');
    // The lines the plan held while open are gone from the screen: the card shows the redacted ones.
    expect(screen.queryByText(/10\.0\.0\.1/)).toBeNull();
    expect(screen.queryByTestId('approval-config-lines')).toBeNull();
    expect(screen.getByTestId('approval-redacted-note')).toHaveTextContent('Lines are stored redacted.');
    const badges = screen.getByTestId('approval-run-badges');
    expect(badges).toHaveTextContent('Saved');
    expect(screen.getByTestId('approval-config-save')).toHaveTextContent('Save to startup: yes');
    expect(badges).not.toHaveTextContent('Rolled back');
    expect(screen.queryByTestId('approval-approve')).toBeNull();
  });

  it('keeps the device answer of a line collapsed until it is opened, and only offers it when there is one', async () => {
    renderCard(consoleConfigPlan({ status: 'applied', valid: false, result: consoleConfigRunResult() }));
    expect(screen.queryByTestId('approval-run-output')).toBeNull();
    const [first, second, third] = screen.getAllByTestId('approval-run-line');
    // A line with no answer is not a button.
    expect(within(second).queryByRole('button')).toBeNull();
    const toggle = within(first).getByRole('button');
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByTestId('approval-run-output')).toHaveTextContent('R1(config-if)#');
    await fireEvent.click(within(third).getByRole('button'));
    expect(screen.getAllByTestId('approval-run-output')).toHaveLength(2);
    await fireEvent.click(toggle);
    expect(screen.getAllByTestId('approval-run-output')).toHaveLength(1);
  });

  it('shows a failed run: the failing line, the reason, the lines not sent, and no rollback on IOS', () => {
    const run = consoleConfigRunResult({
      status: 'failed', reason: 'line_failed', message: 'R1 refused line 2: % Invalid input detected.', saved: false,
      rolled_back: false,
      lines: [
        { index: 0, line: 'interface [redacted]', status: 'ok', output: 'R1(config-if)#' },
        { index: 1, line: 'ip [redacted]', status: 'error', output: '% Invalid input detected at the marker.' },
        { index: 2, line: 'no [redacted]', status: 'not_sent', output: '' }
      ],
      counts: { lines: 3, ok: 1, error: 1, unknown: 0, not_sent: 1 }
    });
    renderCard(consoleConfigPlan({ status: 'failed', valid: false, result: run }));
    expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'failed');
    expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Failed: R1 refused line 2: % Invalid input detected.');
    expect(screen.getByTestId('approval-failed-line')).toHaveTextContent('Stopped at line 2 (ip [redacted]): line failed.');
    expect(screen.getAllByTestId('approval-run-line').map((row) => row.getAttribute('data-line-status'))).toEqual([
      'ok', 'error', 'not_sent'
    ]);
    const badges = screen.getByTestId('approval-run-badges');
    expect(badges).toHaveTextContent('Not saved');
    expect(screen.getByTestId('approval-config-save')).toHaveTextContent('Save to startup: requested');
    expect(screen.getByTestId('approval-config-save')).not.toHaveTextContent('yes');
    // Badges and per-line statuses never wrap, so "not sent" stays on one line on a narrow screen.
    for (const badge of [...badges.querySelectorAll('li'), ...screen.getAllByTestId('approval-run-line').map((row) => row.querySelector('span.font-sans')!)]) {
      expect(badge).toHaveClass('whitespace-nowrap', 'shrink-0');
    }
    expect(screen.queryByTestId('approval-approve')).toBeNull();
  });

  it('shows a rolled back and discarded run on a platform that commits', () => {
    const run = consoleConfigRunResult({
      status: 'failed', reason: 'commit_failed', message: 'The commit failed.', committed: false, saved: false, rolled_back: true, discarded: true
    });
    renderCard(consoleConfigPlan({ status: 'failed', valid: false, result: run }));
    const badges = screen.getByTestId('approval-run-badges');
    expect(badges).toHaveTextContent('Not committed');
    expect(badges).toHaveTextContent('Rolled back');
    expect(badges).toHaveTextContent('Changes discarded');
  });

  it('says each line status in words as well as by icon, and shows an unknown result as unknown', () => {
    const run = consoleConfigRunResult({
      lines: [
        { index: 0, line: 'interface [redacted]', status: 'unknown', output: '' },
        { index: 1, line: 'ip [redacted]', status: 'not_sent', output: '' }
      ]
    });
    renderCard(consoleConfigPlan({ status: 'applied', valid: false, result: run }));
    const [unknown, notSent] = screen.getAllByTestId('approval-run-line');
    expect(unknown).toHaveTextContent('unknown');
    expect(notSent).toHaveTextContent('not sent');
  });

  it('redacts the lines of a finished plan even when the card still holds the full ones', () => {
    // A plan that ended but whose preview is the one read while it was open (no run stored).
    renderCard(consoleConfigPlan({ status: 'failed', valid: false, result: { status: 'failed', message: 'The node is stopped.', reason: 'node_stopped' } }));
    expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Failed: The node is stopped.');
    const lines = screen.getAllByTestId('approval-config-line').map(readLine);
    expect(lines).toEqual(['1 interface [redacted]', '2 ip [redacted]', '3 no [redacted]']);
    expect(screen.queryByText(/Ethernet0\/1/)).toBeNull();
    expect(screen.getByTestId('approval-redacted-note')).toBeTruthy();
  });

  it('goes stale and is checked again like the other requests', async () => {
    const fresh = consoleConfigPlan();
    refreshAssistantPlan.mockResolvedValue(fresh);
    renderCard(consoleConfigPlan({ stale: true, errors: [{ message: 'The node was renamed.' }] }));
    expect(screen.getByTestId('approval-stale')).toBeTruthy();
    expect(screen.getByTestId('approval-approve')).toBeDisabled();
    await fireEvent.click(screen.getByTestId('approval-refresh'));
    await waitFor(() => expect(screen.getByTestId('approval-rechecked')).toBeTruthy());
    expect(screen.getByTestId('approval-approve')).not.toBeDisabled();
  });

  it('stays on the card for another try when the console was busy and nothing was typed', async () => {
    applyAssistantPlan.mockRejectedValue(refusal('console_in_use', 'Another user has this console open.'));
    loadAssistantPlan.mockResolvedValue(consoleConfigPlan());
    renderCard(consoleConfigPlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-error')).toHaveTextContent('Another user has this console open.'));
    expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'proposed');
    expect(screen.getByTestId('approval-approve')).not.toBeDisabled();
  });
});


describe('console configuration details', () => {
  it('says lines are stored redacted only when there are lines', () => {
    const { unmount } = renderCard(consoleConfigPlan({ status: 'applied', valid: false, result: { status: 'applied', message: 'Saved.', saved: true, lines: [] } }, [], true));
    expect(screen.queryByTestId('approval-redacted-note')).toBeNull();
    unmount();
    renderCard(consoleConfigPlan({ status: 'applied', valid: false, result: consoleConfigRunResult() }));
    expect(screen.getByTestId('approval-redacted-note')).toBeTruthy();
  });

  it('shows a run whose outcome is not known as not known, not as failed', () => {
    const run = consoleConfigRunResult({
      status: 'pending', reason: 'outcome_pending', message: 'The run ended without an answer.', saved: null,
      lines: [{ index: 0, line: 'interface [redacted]', status: 'unknown', output: '' }]
    });
    renderCard(consoleConfigPlan({ status: 'failed', valid: false, result: run }));
    const outcome = screen.getByTestId('approval-outcome');
    expect(outcome).toHaveTextContent('Outcome not known yet.');
    expect(outcome).not.toHaveTextContent('Failed');
    expect(screen.getByTestId('approval-pending-hint')).toHaveTextContent('Check its configuration before asking again.');
  });

  it('names the line a refusal is about', () => {
    renderCard(consoleConfigPlan({
      errors: [
        { loc: ['lines', 2], message: 'This line is not allowed.' },
        { message: 'The node is stopped.' }
      ]
    }));
    const items = within(screen.getByTestId('approval-errors')).getAllByRole('listitem').map((item) => item.textContent);
    expect(items).toEqual(['Line 3: This line is not allowed.', 'The node is stopped.']);
  });

  it('warns when the device on the console was not confirmed', () => {
    const plan = consoleConfigPlan();
    plan.preview.diff.device_confirmed = false;
    plan.preview.diff.prompt = null;
    renderCard(plan);
    expect(screen.getByTestId('approval-device-unconfirmed')).toHaveTextContent(
      'The device on this console was not confirmed; check it before approving.'
    );
    expect(screen.queryByTestId('approval-config-prompt')).toBeNull();
    // A confirmed device (or a server that does not say) gets no warning.
    renderCard(consoleConfigPlan());
    expect(screen.getAllByTestId('approval-device-unconfirmed')).toHaveLength(1);
  });

  it('shows the prompt it was checked against, and after the run the prompt the device is at', () => {
    const { unmount } = renderCard(consoleConfigPlan());
    expect(screen.getByTestId('approval-config-prompt')).toHaveTextContent('Checked against the prompt R1#');
    unmount();
    renderCard(consoleConfigPlan({ status: 'applied', valid: false, result: consoleConfigRunResult({ prompt: 'R1(config)#' }) }));
    expect(screen.getByTestId('approval-run-prompt')).toHaveTextContent('Prompt after the run R1(config)#');
    expect(screen.queryByTestId('approval-config-prompt')).toBeNull();
  });

  it('hides the lines of a plan that expired in the browser', () => {
    renderCard(consoleConfigPlan({ expires_at: new Date(Date.now() - 1000).toISOString() }));
    expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'expired');
    const lines = screen.getAllByTestId('approval-config-line').map(readLine);
    expect(lines).toEqual(['1 interface [redacted]', '2 ip [redacted]', '3 no [redacted]']);
    expect(screen.queryByText(/10\.0\.0\.1/)).toBeNull();
    expect(screen.getByTestId('approval-redacted-note')).toBeTruthy();
  });

  it('sends the binding version of the plan with the revision, when it has one', async () => {
    applyAssistantPlan.mockResolvedValue({
      plan_id: CONFIG_PLAN_ID, kind: 'console_config', replayed: false, console_config: consoleConfigRunResult()
    });
    renderCard(consoleConfigPlan({ binding_version: 9 }));
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(applyAssistantPlan).toHaveBeenCalledTimes(1));
    expect(applyAssistantPlan).toHaveBeenCalledWith(CONFIG_PLAN_ID, { revision: 4, binding_version: 9 });
  });
});


describe('console configuration: device and warnings', () => {
  it('shows the device the console showed and how it was learned, with the prompt as a secondary line', () => {
    const plan = consoleConfigPlan();
    plan.preview.diff.host = 'R1';
    plan.preview.diff.device_source = 'console_prompt';
    plan.preview.diff.device_confirmed = true;
    renderCard(plan);
    expect(screen.getByTestId('approval-config-device')).toHaveTextContent('Device: R1 (console_prompt)');
    expect(screen.getByTestId('approval-config-prompt')).toHaveTextContent('Checked against the prompt R1#');
    expect(screen.getByTestId('approval-config-prompt').className).toContain('text-[10px]');
    expect(screen.queryByTestId('approval-device-unconfirmed')).toBeNull();
  });

  it('shows no device line when the server names none', () => {
    renderCard(consoleConfigPlan());
    expect(screen.queryByTestId('approval-config-device')).toBeNull();
  });

  it('shows the warnings only while the request is open', () => {
    const open = consoleConfigPlan();
    open.preview.diff.device_confirmed = false;
    const { unmount } = renderCard(open);
    expect(screen.getByTestId('approval-device-warning')).toBeTruthy();
    expect(screen.getByTestId('approval-device-unconfirmed')).toBeTruthy();
    unmount();
    for (const status of ['applied', 'failed', 'discarded', 'expired'] as const) {
      const ended = consoleConfigPlan({ status, valid: false, result: status === 'applied' ? consoleConfigRunResult() : null });
      ended.preview.diff.device_confirmed = false;
      const view = renderCard(ended);
      expect(screen.queryByTestId('approval-device-warning')).toBeNull();
      expect(screen.queryByTestId('approval-device-unconfirmed')).toBeNull();
      view.unmount();
    }
  });

  it.each([
    ['nested_session', 'The console is inside another session (ssh or telnet). Leave it first.'],
    ['wrong_device', 'The device on this console is not R1.']
  ])('shows the refusal %s as the server wrote it, and leaves the request open to approve again', async (reason, message) => {
    applyAssistantPlan.mockRejectedValue(refusal(reason, message));
    loadAssistantPlan.mockResolvedValue(consoleConfigPlan());
    renderCard(consoleConfigPlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-error')).toHaveTextContent(message));
    expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'proposed');
    expect(screen.getByTestId('approval-approve')).not.toBeDisabled();
    expect(screen.getByTestId('approval-config-lines')).toBeTruthy();
  });
});

describe('a tasks request (#564)', () => {
  it('shows the task list before and after with counts, and every change as text in a collapsed section', () => {
    renderCard(tasksPlan());
    expect(screen.getByTestId('approval-title').textContent).toContain('tasks');
    expect(screen.getByTestId('approval-summary').textContent).toBe('save 2 tasks (now 1)');
    const before = screen.getByTestId('approval-tasks-before');
    const after = screen.getByTestId('approval-tasks-after');
    expect(before.textContent).toContain('Before: 1 task');
    expect(after.textContent).toContain('After: 2 tasks');
    expect(after.textContent).toContain('Add a loopback');
    expect(after.textContent).toContain('1 check');
    expect(after.textContent).toContain('1 check,');
    expect(after.textContent).not.toMatch(/\b1 (checks|hints|steps)\b/);
    const details = screen.getByTestId('approval-tasks-details') as HTMLDetailsElement;
    expect(details.open).toBe(false);
    expect(screen.getByTestId('approval-text').textContent).toContain('+ task 2: Add a loopback');
    expect(screen.getByTestId('approval-text').textContent).toContain('must appear: lo');
  });

  it('marks a changed task and opens the text when only a pattern or a hint changed', () => {
    const base = tasksPlan();
    const kept = structuredClone(base.preview.diff.before[0]);
    const changed = structuredClone(kept);
    changed.steps[0].hints = { nudge: 'A different nudge' };
    renderCard({ ...base, preview: { ...base.preview, diff: { before: [kept], after: [changed] } } });
    expect(screen.getByTestId('approval-task-changed').textContent).toContain('changed: hints');
    expect((screen.getByTestId('approval-tasks-details') as HTMLDetailsElement).open).toBe(true);
  });

  it('applies the stored plan by id with the binding it showed', async () => {
    applyAssistantPlan.mockResolvedValue({ plan_id: 'x', kind: 'tasks', replayed: false, tasks: { revision: 5, tasks: 2, steps: 2 } });
    renderCard(tasksPlan());
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(applyAssistantPlan).toHaveBeenCalled());
    expect(applyAssistantPlan.mock.calls[0][0]).toBe(tasksPlan().id);
  });
});
