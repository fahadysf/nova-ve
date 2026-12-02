// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Autonomous mode of the lab assistant (#563), first release.
 *
 * 1. the selector offers Autonomous only when the server allows it and a lab
 *    is open; choosing it opens an opt-in dialog that cannot be submitted
 *    without "I understand" and holds values to the admin caps;
 * 2. a live grant shows a sticky banner: countdown from the server's expiry,
 *    budget use and a Stop that calls the server; every ended state returns
 *    the panel to Review;
 * 3. plans that stayed cards say why, auto-applied ones say so;
 * 4. the summary shows plans, topology changes and an honest empty-nodes state.
 */

import { act, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api';
import AssistantApprovalCard from '$lib/components/labs/AssistantApprovalCard.svelte';
import AutonomyBanner from '$lib/components/labs/AutonomyBanner.svelte';
import AutonomySummaryPanel from '$lib/components/labs/AutonomySummaryPanel.svelte';
import LabAssistant from '$lib/components/labs/LabAssistant.svelte';
import AssistantActivity from '$lib/components/labs/AssistantActivity.svelte';
import {
  conversationStorageKey, describeAutonomyReason, isAutonomyHaltReason, stepFromEvent, type AssistantEventHandlers
} from '$lib/services/labAssistant';
import {
  CONVERSATION_ID, GRANT_ID, LAB, REVIEW_PLAN_ID, autonomyStatus, autonomySummary, grant, nodeRemovePlan, reviewEditPlan, status, turn
} from './labAssistantFixtures';

const loadLabAssistantStatus = vi.fn();
const startAssistantTurn = vi.fn();
const subscribeAssistantTurn = vi.fn();
const loadAssistantConversation = vi.fn();
const createAutonomyGrant = vi.fn();
const loadAutonomyGrant = vi.fn();
const stopAutonomy = vi.fn();
const loadAutonomySummary = vi.fn();

vi.mock('$lib/services/labAssistant', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/labAssistant')>();
  return {
    ...actual,
    loadLabAssistantStatus: (...args: unknown[]) => loadLabAssistantStatus(...args),
    startAssistantTurn: (...args: unknown[]) => startAssistantTurn(...args),
    subscribeAssistantTurn: (...args: unknown[]) => subscribeAssistantTurn(...args),
    loadAssistantConversation: (...args: unknown[]) => loadAssistantConversation(...args),
    createAutonomyGrant: (...args: unknown[]) => createAutonomyGrant(...args),
    loadAutonomyGrant: (...args: unknown[]) => loadAutonomyGrant(...args),
    stopAutonomy: (...args: unknown[]) => stopAutonomy(...args),
    loadAutonomySummary: (...args: unknown[]) => loadAutonomySummary(...args)
  };
});

function renderPanel(props: Record<string, unknown> = {}) {
  return render(LabAssistant, { props: { labId: LAB, labName: 'Existing lab', ...props } });
}

async function openDialog() {
  await screen.findByTestId('assistant-provider');
  await fireEvent.click(screen.getByTestId('assistant-mode-autonomous'));
  return screen.findByTestId('autonomy-dialog');
}

async function turnOn() {
  await openDialog();
  await fireEvent.click(screen.getByTestId('autonomy-understand'));
  await fireEvent.click(screen.getByTestId('autonomy-confirm'));
  await screen.findByTestId('autonomy-banner');
}

beforeEach(() => {
  vi.resetAllMocks();
  window.sessionStorage.clear();
  loadLabAssistantStatus.mockResolvedValue(autonomyStatus());
  startAssistantTurn.mockResolvedValue(turn());
  subscribeAssistantTurn.mockReturnValue(() => {});
  createAutonomyGrant.mockResolvedValue({ grant: grant(), conversation_id: 'c'.repeat(32) });
  loadAutonomyGrant.mockResolvedValue(grant());
  stopAutonomy.mockResolvedValue(grant({ state: 'stopped', end_reason: 'stopped' }));
  loadAutonomySummary.mockResolvedValue(autonomySummary());
});

afterEach(() => {
  vi.useRealTimers();
});

describe('Autonomous selector', () => {
  it('is offered when the server allows it and a lab is open', async () => {
    renderPanel();
    expect(await screen.findByTestId('assistant-mode-autonomous')).toBeInTheDocument();
  });

  it('is not offered when the server does not list it', async () => {
    loadLabAssistantStatus.mockResolvedValue(status({ tools: { enabled: true, modes: ['observe', 'review'], max_tool_calls: 24 } }));
    renderPanel();
    await screen.findByTestId('assistant-mode-review');
    expect(screen.queryByTestId('assistant-mode-autonomous')).toBeNull();
  });

  it('is not offered on the labs index, where no lab is open', async () => {
    renderPanel({ labId: null, labName: '' });
    await screen.findByTestId('assistant-provider');
    expect(screen.queryByTestId('assistant-mode-autonomous')).toBeNull();
  });
});

describe('Autonomous opt-in dialog', () => {
  it('names the lab, what is applied without asking, what still asks and where device output goes', async () => {
    renderPanel();
    await openDialog();
    expect(screen.getByTestId('autonomy-dialog-lab')).toHaveTextContent('Existing lab');
    expect(screen.getByTestId('autonomy-dialog-lab')).toHaveTextContent(LAB);
    expect(screen.getByTestId('autonomy-dialog-applies')).toHaveTextContent('Changes are applied without asking');
    const asks = screen.getByTestId('autonomy-dialog-asks');
    for (const text of ['removing nodes', 'wiping', 'external network', 'new labs', 'console configuration']) {
      expect(asks).toHaveTextContent(text);
    }
    expect(screen.getByTestId('autonomy-dialog-provider')).toHaveTextContent('model provider');
    expect(createAutonomyGrant).not.toHaveBeenCalled();
  });

  it('cannot be submitted without the checkbox, then sends confirm through the service', async () => {
    renderPanel();
    await openDialog();
    expect(screen.getByTestId('autonomy-confirm')).toBeDisabled();
    await fireEvent.click(screen.getByTestId('autonomy-understand'));
    expect(screen.getByTestId('autonomy-confirm')).toBeEnabled();
    await fireEvent.input(screen.getByTestId('autonomy-minutes'), { target: { value: '10' } });
    await fireEvent.input(screen.getByTestId('autonomy-plans'), { target: { value: '5' } });
    await fireEvent.click(screen.getByTestId('autonomy-confirm'));
    await screen.findByTestId('autonomy-banner');
    expect(createAutonomyGrant).toHaveBeenCalledTimes(1);
    expect(createAutonomyGrant.mock.calls[0][0]).toMatchObject({ lab: LAB, minutes: 10, max_plans: 5 });
    expect(createAutonomyGrant.mock.calls[0][0]).not.toHaveProperty('max_config_lines');
    expect(screen.getByTestId('assistant-mode-autonomous')).toHaveAttribute('aria-pressed', 'true');
  });

  it('holds minutes and changes to the admin caps and hides the lines input without console configuration', async () => {
    renderPanel();
    await openDialog();
    await fireEvent.click(screen.getByTestId('autonomy-understand'));
    await fireEvent.input(screen.getByTestId('autonomy-minutes'), { target: { value: '31' } });
    expect(screen.getByTestId('autonomy-confirm')).toBeDisabled();
    expect(screen.getByTestId('autonomy-caps-error')).toBeInTheDocument();
    await fireEvent.input(screen.getByTestId('autonomy-minutes'), { target: { value: '30' } });
    await fireEvent.input(screen.getByTestId('autonomy-plans'), { target: { value: '21' } });
    expect(screen.getByTestId('autonomy-confirm')).toBeDisabled();
    await fireEvent.input(screen.getByTestId('autonomy-plans'), { target: { value: '0' } });
    expect(screen.getByTestId('autonomy-confirm')).toBeDisabled();
    expect(screen.queryByTestId('autonomy-lines')).toBeNull();
  });

  it('shows the lines input, held to its cap, when console configuration is available', async () => {
    loadLabAssistantStatus.mockResolvedValue(autonomyStatus({ console_config: true }));
    renderPanel();
    await openDialog();
    await fireEvent.click(screen.getByTestId('autonomy-understand'));
    await fireEvent.input(screen.getByTestId('autonomy-lines'), { target: { value: '201' } });
    expect(screen.getByTestId('autonomy-confirm')).toBeDisabled();
    await fireEvent.input(screen.getByTestId('autonomy-lines'), { target: { value: '50' } });
    expect(screen.getByTestId('autonomy-confirm')).toBeEnabled();
  });

  it('returns to Review on Cancel and on Escape, and asks for nothing', async () => {
    renderPanel();
    await openDialog();
    await fireEvent.click(screen.getByTestId('autonomy-cancel'));
    expect(screen.queryByTestId('autonomy-dialog')).toBeNull();
    expect(screen.getByTestId('assistant-mode-review')).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByTestId('assistant-mode-autonomous')).toHaveAttribute('aria-pressed', 'false');
    await openDialog();
    await fireEvent.keyDown(screen.getByTestId('autonomy-dialog'), { key: 'Escape' });
    expect(screen.queryByTestId('autonomy-dialog')).toBeNull();
    expect(createAutonomyGrant).not.toHaveBeenCalled();
  });

  it('traps focus: Tab from the last control goes to the first', async () => {
    renderPanel();
    const dialog = await openDialog();
    const confirm = screen.getByTestId('autonomy-confirm') as HTMLButtonElement;
    await fireEvent.click(screen.getByTestId('autonomy-understand'));
    confirm.focus();
    await fireEvent.keyDown(dialog, { key: 'Tab' });
    expect(document.activeElement).toBe(screen.getByTestId('autonomy-minutes'));
    await fireEvent.keyDown(dialog, { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(confirm);
  });

  it('falls back to Review with the server’s words when the grant is refused', async () => {
    createAutonomyGrant.mockRejectedValue(new ApiError('Autonomous mode is not allowed for your role.', { statusCode: 403, reason: 'mode_not_allowed' } as never));
    renderPanel();
    await openDialog();
    await fireEvent.click(screen.getByTestId('autonomy-understand'));
    await fireEvent.click(screen.getByTestId('autonomy-confirm'));
    expect(await screen.findByTestId('assistant-error')).toHaveTextContent('not allowed for your role');
    expect(screen.queryByTestId('autonomy-dialog')).toBeNull();
    expect(screen.queryByTestId('autonomy-banner')).toBeNull();
  });

  it('is full width on a narrow screen', async () => {
    renderPanel();
    const dialog = await openDialog();
    expect(dialog.className).toContain('w-full');
    expect(dialog.className).toContain('sm:max-w-md');
  });
});

describe('Autonomous banner', () => {
  it('shows the warning, the countdown from the grant, the budget and a visible Stop', async () => {
    renderPanel();
    await turnOn();
    const banner = screen.getByTestId('autonomy-banner');
    expect(banner).toHaveAttribute('role', 'status');
    expect(banner).toHaveAttribute('aria-live', 'polite');
    expect(banner).toHaveTextContent('Autonomous: changes apply without asking');
    expect(screen.getByTestId('autonomy-countdown')).toHaveTextContent('30:00');
    expect(screen.getByTestId('autonomy-budget')).toHaveTextContent('3/20 changes');
    expect(screen.getByTestId('autonomy-budget')).not.toHaveTextContent('lines');
    expect(screen.getByTestId('autonomy-stop')).toBeVisible();
    expect(screen.queryByRole('button', { name: /dismiss/i })).toBeNull();
    // Narrow layout: it wraps and stays sticky.
    expect(banner.className).toContain('flex-wrap');
    expect(banner.className).toContain('sticky');
  });

  it('calls the server to stop, even while a turn is running, and ends the session', async () => {
    renderPanel();
    await turnOn();
    await fireEvent.input(screen.getByTestId('assistant-input'), { target: { value: 'add a router' } });
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await screen.findByTestId('assistant-cancel');
    await fireEvent.click(screen.getByTestId('autonomy-stop'));
    await waitFor(() => expect(stopAutonomy).toHaveBeenCalledWith(GRANT_ID));
    expect(await screen.findByTestId('autonomy-ended')).toHaveTextContent('Autonomous mode ended');
    expect(screen.getByTestId('autonomy-ended-reason')).toHaveTextContent('You stopped it');
    expect(screen.getByTestId('assistant-mode-autonomous')).toHaveAttribute('aria-pressed', 'false');
  });

  it('counts down from the server’s expiry and reloads the grant at zero', async () => {
    vi.useFakeTimers();
    const onExpired = vi.fn();
    render(AutonomyBanner, { props: { grant: grant({ expires_in: 3 }), onExpired } });
    expect(screen.getByTestId('autonomy-countdown')).toHaveTextContent('00:03');
    await act(async () => { vi.advanceTimersByTime(2000); });
    expect(screen.getByTestId('autonomy-countdown')).toHaveTextContent('00:01');
    expect(onExpired).not.toHaveBeenCalled();
    await act(async () => { vi.advanceTimersByTime(1000); });
    expect(screen.getByTestId('autonomy-countdown')).toHaveTextContent('00:00');
    expect(onExpired).toHaveBeenCalledTimes(1);
  });

  it('resynchronises when the grant view changes', async () => {
    const view = render(AutonomyBanner, { props: { grant: grant({ expires_in: 600 }) } });
    expect(screen.getByTestId('autonomy-countdown')).toHaveTextContent('10:00');
    await view.rerender({ grant: grant({ expires_in: 125 }, { plans_applied: 4 }) });
    expect(screen.getByTestId('autonomy-countdown')).toHaveTextContent('02:05');
    expect(screen.getByTestId('autonomy-budget')).toHaveTextContent('4/20 changes');
  });

  it('shows lines used when console configuration is on', () => {
    render(AutonomyBanner, { props: { grant: grant({ console_config: true }, { lines_used: 40 }) } });
    expect(screen.getByTestId('autonomy-budget')).toHaveTextContent('3/20 changes · 40/200 lines');
  });

  it('opens the summary from “Changes so far”', async () => {
    renderPanel();
    await turnOn();
    await fireEvent.click(screen.getByTestId('autonomy-summary-open'));
    expect(await screen.findByTestId('autonomy-summary')).toBeInTheDocument();
    expect(loadAutonomySummary).toHaveBeenCalledWith(GRANT_ID);
  });
});

describe('Autonomous ended states', () => {
  it.each([
    ['expired', 'expired', 'The time limit was reached'],
    ['stopped', 'stopped', 'You stopped it'],
    ['exhausted', 'exhausted', 'change budget was used up'],
    ['revoked', 'role_not_allowed', 'role is no longer allowed'],
    ['revoked', 'autonomy_disabled', 'administrator turned Autonomous mode off']
  ] as const)('%s (%s) shows the ended notice with a summary link', (state, reason, text) => {
    render(AutonomyBanner, { props: { grant: grant({ state, end_reason: reason }), ended: true } });
    expect(screen.getByTestId('autonomy-ended')).toHaveTextContent('Autonomous mode ended');
    expect(screen.getByTestId('autonomy-ended-reason')).toHaveTextContent(text);
    expect(screen.getByTestId('autonomy-summary-link')).toBeInTheDocument();
    expect(screen.queryByTestId('autonomy-stop')).toBeNull();
  });

  it('a 404 on the grant (server restarted) ends it and the selector returns to Review', async () => {
    renderPanel();
    await turnOn();
    loadAutonomyGrant.mockRejectedValue(new ApiError('Not found', { statusCode: 404, reason: 'not_found' } as never));
    // The panel re-reads the grant when the server refuses a turn for want of one.
    startAssistantTurn.mockRejectedValue(new ApiError('Turn on Autonomous mode for this conversation first.', { statusCode: 409, reason: 'autonomy_grant_required' } as never));
    await fireEvent.input(screen.getByTestId('assistant-input'), { target: { value: 'go' } });
    await fireEvent.click(screen.getByTestId('assistant-send'));
    expect(await screen.findByTestId('autonomy-ended')).toHaveTextContent('Autonomous mode ended');
    expect(screen.getByTestId('autonomy-ended-reason')).toHaveTextContent('server restarted');
    expect(screen.queryByTestId('autonomy-banner')).toBeNull();
    expect(screen.getByTestId('assistant-mode-autonomous')).toHaveAttribute('aria-pressed', 'false');
  });

  it('a stored Autonomous conversation without a live grant falls back to Review', async () => {
    window.sessionStorage.setItem(conversationStorageKey(LAB), 'c'.repeat(32));
    loadAssistantConversation.mockResolvedValue({
      id: 'c'.repeat(32), target: { kind: 'none' }, messages: [], plan: null, mode: 'autonomous',
      autonomy: grant({ state: 'expired', end_reason: 'expired' }), active_turn_id: null, turns_used: 0, max_turns: 20,
      usage: { limit: 1, used: 0, reserved: 0, remaining: 1, unlimited: false }, limits: status().limits
    });
    renderPanel();
    await screen.findByTestId('autonomy-ended');
    expect(screen.getByTestId('assistant-mode-autonomous')).toHaveAttribute('aria-pressed', 'false');
  });
});

describe('Autonomous timeline', () => {
  function renderCard(plan: Record<string, unknown>) {
    return render(AssistantApprovalCard, { props: { plan: plan as never } });
  }

  it('marks an automatically applied plan', () => {
    renderCard({ ...reviewEditPlan(), status: 'applied', applied_by: 'autonomy', result: { message: 'ok' } });
    expect(screen.getByTestId('approval-auto-badge')).toHaveTextContent('Applied automatically');
  });

  it.each([
    ['node_removal', 'Needs your confirmation: removes a node'],
    ['wipe', 'Needs your confirmation: wipes disks'],
    ['other_lab', 'Needs your confirmation: creates a new lab'],
    ['snapshot_failed', 'Needs your confirmation: the configuration snapshot of the node could not be taken']
  ])('says why a plan stayed a card: %s', (reason, text) => {
    renderCard({ ...nodeRemovePlan(), autonomy_reason: reason });
    expect(screen.getByTestId('approval-autonomy-reason')).toHaveTextContent(text);
    expect(screen.queryByTestId('approval-auto-badge')).toBeNull();
  });

  it('names the external network a plan would attach to, as text', () => {
    renderCard({ ...reviewEditPlan(), id: REVIEW_PLAN_ID, autonomy_reason: 'external_attach', attaches_external: [{ network_id: 7, name: 'Uplink <i>x</i>', type: 'nat' }] });
    const reason = screen.getByTestId('approval-autonomy-reason');
    expect(reason).toHaveTextContent('connects to external network Uplink <i>x</i>');
    expect(reason.querySelector('i')).toBeNull();
  });

  it('shows no reason on a plan from Review mode', () => {
    renderCard(reviewEditPlan());
    expect(screen.queryByTestId('approval-autonomy-reason')).toBeNull();
  });
});

describe('Autonomous summary', () => {
  it('lists plans with outcomes, topology changes with revert hints and the counts', () => {
    render(AutonomySummaryPanel, { props: { summary: autonomySummary() } });
    expect(screen.getByTestId('autonomy-summary-counts')).toHaveTextContent('2 applied');
    expect(screen.getByTestId('autonomy-summary-plans')).toHaveTextContent('Add router R3');
    expect(screen.getByTestId('autonomy-summary-plans')).toHaveTextContent('applied automatically');
    expect(screen.getByTestId('autonomy-summary-plans')).toHaveTextContent('Awaiting your approval');
    expect(screen.getByTestId('autonomy-summary-plans')).toHaveTextContent('removes a node');
    expect(screen.getByTestId('autonomy-revert-hint')).toHaveTextContent('To undo: Remove node R3');
  });

  it('shows server text as text, never as markup', () => {
    render(AutonomySummaryPanel, { props: { summary: autonomySummary() } });
    const topology = screen.getByTestId('autonomy-summary-topology');
    expect(topology).toHaveTextContent('R3 <b>x</b>');
    expect(topology.querySelector('b')).toBeNull();
  });

  it('says that no console configuration was changed when nodes is empty, without diffs or restores', () => {
    render(AutonomySummaryPanel, { props: { summary: autonomySummary({ nodes: [] }) } });
    const empty = screen.getByTestId('autonomy-summary-nodes-empty');
    expect(empty).toHaveTextContent('No console configuration was changed.');
    expect(empty.textContent).not.toMatch(/diff|restore/i);
    expect(screen.queryByTestId('autonomy-summary-refresh')).toBeNull();
    expect(screen.queryByTestId('autonomy-restore')).toBeNull();
  });

  it('shows a loading state and an unavailable state', () => {
    const view = render(AutonomySummaryPanel, { props: { loading: true } });
    expect(screen.getByText('Loading the summary…')).toBeInTheDocument();
    view.unmount();
    render(AutonomySummaryPanel, { props: { error: 'The summary is no longer available.' } });
    expect(screen.getByTestId('autonomy-summary-error')).toHaveTextContent('no longer available');
  });
});

describe('Autonomous shapes from the server (#563 backend)', () => {
  it.each([
    ['busy', 'the lab was busy, so it was not applied automatically'],
    ['plan_stale', 'the lab changed before it could be applied'],
    ['autonomy_stopped', 'you stopped Autonomous mode before it was applied'],
    ['halted', 'automatic changes stopped earlier in this answer'],
    ['budget_exhausted', 'the change budget was used up'],
    ['grant_stopped', 'you stopped Autonomous mode'],
    ['role_not_allowed', 'your role may no longer use Autonomous mode'],
    ['autonomy_disabled', 'an administrator turned Autonomous mode off']
  ])('words an apply-time or halt reason: %s', (reason, text) => {
    expect(describeAutonomyReason(reason)).toBe(`Needs your confirmation: ${text}`);
    render(AssistantApprovalCard, { props: { plan: { ...nodeRemovePlan(), autonomy_reason: reason } as never } });
    expect(screen.getByTestId('approval-autonomy-reason')).toHaveTextContent(text);
  });

  it('falls back to plain words for a reason it does not know, and to nothing without one', () => {
    expect(describeAutonomyReason('something_new')).toBe('Needs your confirmation');
    expect(describeAutonomyReason(null)).toBe('');
  });

  it('tells halt reasons from reasons about the kind of change', () => {
    for (const reason of ['halted', 'budget_exhausted', 'busy', 'plan_stale', 'autonomy_stopped', 'lab_changed']) {
      expect(isAutonomyHaltReason(reason)).toBe(true);
    }
    for (const reason of ['wipe', 'node_removal', 'other_lab', 'console_not_in_this_release', 'no_request_created']) {
      expect(isAutonomyHaltReason(reason)).toBe(false);
    }
  });

  it('keeps a step’s applied_by and badges it even without the plan at hand', () => {
    const step = stepFromEvent({ step: {
      id: 's1', tool: 'propose_lab_edit', label: 'Change the lab: applied', status: 'ok', summary: 'Applied automatically',
      plan_id: 'a'.repeat(32), plan_kind: 'edit', applied_by: 'autonomy'
    } });
    expect(step?.applied_by).toBe('autonomy');
    expect(stepFromEvent({ step: { id: 's2', label: 'x', status: 'ok', applied_by: 'someone' } })?.applied_by).toBeUndefined();
    render(AssistantActivity, { props: { steps: [step!], plans: {} } });
    expect(screen.getByTestId('assistant-step-auto')).toHaveTextContent('applied automatically');
  });

  it('shows an empty attaches_external on any kind without a reason line', () => {
    render(AssistantApprovalCard, { props: { plan: { ...nodeRemovePlan(), attaches_external: [], autonomy_reason: null } as never } });
    expect(screen.queryByTestId('approval-autonomy-reason')).toBeNull();
  });

  it('shows the applying outcome, a renamed network and a failure’s own reason in the summary', () => {
    render(AutonomySummaryPanel, { props: { summary: autonomySummary({
      plans: [
        { plan_id: 'p3', kind: 'lifecycle', summary: 'start R2', applied_by: 'autonomy', outcome: 'applying', reason: null, at: 1 },
        { plan_id: 'p4', kind: 'lifecycle', summary: 'start R4', applied_by: 'autonomy', outcome: 'failed', reason: 'quota_exceeded', at: 2 }
      ],
      topology: [
        { change: 'network_renamed', subject: 'Core LAN', before: 'LAN', after: 'Core LAN', plan_id: 'p1', revert_hint: 'Rename Core LAN back to LAN' }
      ]
    }) } });
    const plans = screen.getByTestId('autonomy-summary-plans');
    expect(plans).toHaveTextContent('Being applied');
    expect(plans).toHaveTextContent('Failed: quota exceeded');
    expect(plans).not.toHaveTextContent('Needs your confirmation');
    expect(screen.getByTestId('autonomy-summary-topology')).toHaveTextContent('network renamed: Core LAN');
  });

  it('shows the halt notice and reads the grant again', async () => {
    let stream: AssistantEventHandlers | null = null;
    subscribeAssistantTurn.mockImplementation((_id: string, handlers: AssistantEventHandlers) => {
      stream = handlers;
      return () => {};
    });
    renderPanel();
    await turnOn();
    await fireEvent.input(screen.getByTestId('assistant-input'), { target: { value: 'add a router' } });
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(stream).not.toBeNull());
    loadAutonomyGrant.mockClear();
    loadAutonomyGrant.mockResolvedValue(grant({ state: 'exhausted', end_reason: 'budget_exhausted' }));
    await act(() => stream!.onEvent({ id: 5, event: 'notice', data: {
      reason: 'budget_exhausted', message: 'The change budget of this Autonomous session is used up.'
    } }));
    const notice = await screen.findByText('The change budget of this Autonomous session is used up.');
    expect(notice.closest('[data-testid="assistant-notice"]')).toHaveAttribute('data-reason', 'budget_exhausted');
    await waitFor(() => expect(loadAutonomyGrant).toHaveBeenCalledWith(GRANT_ID));
    expect(await screen.findByTestId('autonomy-ended-reason')).toHaveTextContent('change budget was used up');
  });

  it('keeps an automatically applied proposal out of the proposal section', async () => {
    let stream: AssistantEventHandlers | null = null;
    subscribeAssistantTurn.mockImplementation((_id: string, handlers: AssistantEventHandlers) => {
      stream = handlers;
      return () => {};
    });
    const onPlan = vi.fn();
    renderPanel({ onPlan });
    await turnOn();
    await fireEvent.input(screen.getByTestId('assistant-input'), { target: { value: 'rename R1' } });
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(stream).not.toBeNull());
    const applied = { ...reviewEditPlan(), review: false, status: 'applied', applied_by: 'autonomy' };
    await act(() => stream!.onEvent({ id: 6, event: 'plan', data: { plan: applied } }));
    expect(onPlan).not.toHaveBeenCalledWith(expect.objectContaining({ id: applied.id }));
  });
});

describe('Autonomous critic round 1', () => {
  function liveStatus(own = grant()) {
    return { ...autonomyStatus(), autonomy_grant: own };
  }

  function conversationWith(autonomy: unknown) {
    return {
      id: CONVERSATION_ID, target: { kind: 'none' }, messages: [], plan: null, mode: 'autonomous', autonomy,
      active_turn_id: null, turns_used: 0, max_turns: 20,
      usage: { limit: 1, used: 0, reserved: 0, remaining: 1, unlimited: false }, limits: status().limits
    };
  }

  it('keeps New conversation unavailable while a session is live, and says why', async () => {
    renderPanel();
    await turnOn();
    const button = screen.getByTestId('assistant-new');
    expect(button).toBeDisabled();
    expect(screen.getByTestId('assistant-new-blocked')).toHaveTextContent('Stop Autonomous mode first');
    expect(button).toHaveAttribute('aria-describedby', 'assistant-new-blocked');
    await fireEvent.click(button);
    expect(screen.getByTestId('autonomy-banner')).toBeInTheDocument();
    expect(screen.getByTestId('autonomy-stop')).toBeVisible();
    await fireEvent.click(screen.getByTestId('autonomy-stop'));
    await screen.findByTestId('autonomy-ended');
    expect(screen.getByTestId('assistant-new')).not.toBeDisabled();
    expect(screen.queryByTestId('assistant-new-blocked')).toBeNull();
  });

  it('shows the banner and Stop for the live session status reports, with nothing stored in this tab', async () => {
    loadLabAssistantStatus.mockResolvedValue(liveStatus());
    loadAssistantConversation.mockResolvedValue(conversationWith(grant()));
    renderPanel();
    expect(await screen.findByTestId('autonomy-banner')).toBeInTheDocument();
    expect(screen.getByTestId('autonomy-stop')).toBeVisible();
    // A session for this lab brings its conversation back.
    await waitFor(() => expect(loadAssistantConversation).toHaveBeenCalledWith(CONVERSATION_ID, expect.anything()));
    expect(window.sessionStorage.getItem(conversationStorageKey(LAB))).toBe(CONVERSATION_ID);
    await fireEvent.click(screen.getByTestId('autonomy-stop'));
    await waitFor(() => expect(stopAutonomy).toHaveBeenCalledWith(GRANT_ID));
  });

  it('shows Stop for a live session of another lab without taking over this lab’s conversation', async () => {
    loadLabAssistantStatus.mockResolvedValue(liveStatus(grant({ lab: { path: '/team/other.json', lab_id: 'x' } })));
    renderPanel();
    expect(await screen.findByTestId('autonomy-stop')).toBeVisible();
    expect(loadAssistantConversation).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem(conversationStorageKey(LAB))).toBeNull();
  });

  it('does not let an ended session of the restored conversation hide another live one', async () => {
    loadLabAssistantStatus.mockResolvedValue(liveStatus(grant({ id: 'e'.repeat(32), conversation_id: 'd'.repeat(32) })));
    window.sessionStorage.setItem(conversationStorageKey(LAB), CONVERSATION_ID);
    loadAssistantConversation.mockResolvedValue(conversationWith(grant({ state: 'expired', end_reason: 'expired' })));
    renderPanel();
    await waitFor(() => expect(loadAssistantConversation).toHaveBeenCalled());
    expect(await screen.findByTestId('autonomy-banner')).toBeInTheDocument();
    expect(screen.queryByTestId('autonomy-ended')).toBeNull();
  });

  it('uses Autonomous words for the empty conversation and the input', async () => {
    renderPanel();
    await screen.findByTestId('assistant-provider');
    expect(screen.getByTestId('assistant-intro')).toHaveTextContent('you review every node');
    await turnOn();
    const intro = screen.getByTestId('assistant-intro');
    expect(intro).toHaveTextContent('applied without asking');
    expect(intro).toHaveTextContent('still wait for your confirmation');
    expect(intro).not.toHaveTextContent('before anything is created');
    expect(screen.getByTestId('assistant-input')).toHaveAttribute('placeholder', 'Ask for a change to this lab…');
  });

  it('refreshes an open summary on each plan event and when the session ends', async () => {
    let stream: AssistantEventHandlers | null = null;
    subscribeAssistantTurn.mockImplementation((_id: string, handlers: AssistantEventHandlers) => {
      stream = handlers;
      return () => {};
    });
    renderPanel();
    await turnOn();
    await fireEvent.click(screen.getByTestId('autonomy-summary-open'));
    await screen.findByTestId('autonomy-summary-counts');
    expect(loadAutonomySummary).toHaveBeenCalledTimes(1);
    await fireEvent.input(screen.getByTestId('assistant-input'), { target: { value: 'go' } });
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(stream).not.toBeNull());
    loadAutonomySummary.mockResolvedValue(autonomySummary({ counts: { plans_applied: 3, lines_used: 0, fallbacks: 1 } }));
    await act(() => stream!.onEvent({ id: 7, event: 'plan', data: { plan: { ...reviewEditPlan(), status: 'applied', applied_by: 'autonomy' } } }));
    await waitFor(() => expect(screen.getByTestId('autonomy-summary-counts')).toHaveTextContent('3 applied'));
    loadAutonomySummary.mockResolvedValue(autonomySummary({ counts: { plans_applied: 4, lines_used: 0, fallbacks: 1 } }));
    stopAutonomy.mockResolvedValue(grant({ state: 'stopped', end_reason: 'stopped' }));
    await fireEvent.click(screen.getByTestId('autonomy-stop'));
    await waitFor(() => expect(screen.getByTestId('autonomy-summary-counts')).toHaveTextContent('4 applied'));
  });

  it('gives Stop a proper touch target', () => {
    render(AutonomyBanner, { props: { grant: grant() } });
    const stop = screen.getByTestId('autonomy-stop');
    expect(stop.className).toContain('min-h-8');
    expect(stop.className).toContain('px-4');
    expect(stop.className).toContain('text-red-100');
  });

  it('keeps each field’s limits on one line in the opt-in dialog', async () => {
    renderPanel();
    await openDialog();
    for (const id of ['autonomy-minutes-limits', 'autonomy-plans-limits']) {
      expect(screen.getByTestId(id).className).toContain('whitespace-nowrap');
    }
    expect(screen.getByTestId('autonomy-minutes-limits')).toHaveTextContent('1–30 minutes');
    expect(screen.getByLabelText(/Duration/)).toBe(screen.getByTestId('autonomy-minutes'));
  });

  it('reports an apply that ended without an answer as unknown', () => {
    render(AutonomySummaryPanel, { props: { summary: autonomySummary({ plans: [
      { plan_id: 'p9', kind: 'edit', summary: 'R1 ram', applied_by: 'autonomy', outcome: 'unknown', reason: null, at: 1 }
    ] }) } });
    expect(screen.getByTestId('autonomy-summary-plans')).toHaveTextContent('Outcome unknown');
  });

  it('shows why a card waits under its step in the timeline', () => {
    const card = { ...nodeRemovePlan(), autonomy_reason: 'node_removal' };
    const step = { id: 's1', tool: 'remove_node', label: 'Remove R2: awaiting approval', status: 'ok' as const,
      summary: 'Waiting for your approval (node removal)', plan_id: card.id, plan_kind: 'node_remove' as const };
    render(AssistantActivity, { props: { steps: [step], plans: { [card.id]: card as never } } });
    expect(screen.getByTestId('approval-autonomy-reason')).toHaveTextContent('Needs your confirmation: removes a node');
    expect(screen.queryByTestId('assistant-step-auto')).toBeNull();
  });

  it('shows the applied chip once and the card line, with no duplicate subtitle from the server', () => {
    const applied = { ...reviewEditPlan(), status: 'applied', applied_by: 'autonomy', result: { message: 'ok' } };
    const step = { id: 's1', tool: 'update_node', label: 'Change R1: applied', status: 'ok' as const,
      summary: 'R1 ram 128->2048', plan_id: applied.id, plan_kind: 'edit' as const, applied_by: 'autonomy' as const };
    const view = render(AssistantActivity, { props: { steps: [step], plans: { [applied.id]: applied as never } } });
    expect(screen.getAllByTestId('assistant-step-auto')).toHaveLength(1);
    expect(screen.getAllByTestId('approval-auto-badge')).toHaveLength(1);
    expect(view.container.textContent?.match(/Applied automatically/gi)?.length).toBe(2);
  });
});

describe('Autonomous critic round 2', () => {
  function conversationFor(id: string, mode: string, autonomy: unknown = null) {
    return {
      id, target: { kind: 'none' }, messages: [], plan: null, mode, autonomy, active_turn_id: null, turns_used: 1,
      max_turns: 20, usage: { limit: 1, used: 0, reserved: 0, remaining: 1, unlimited: false }, limits: status().limits
    };
  }

  const recovering = () => ({
    ...reviewEditPlan(), status: 'proposed', recovery: true, applied_by: 'autonomy', autonomy_reason: 'apply_uncertain'
  });

  it('shows no automatic badge on a plan whose save ended without an answer, and says why it waits', () => {
    render(AssistantApprovalCard, { props: { plan: recovering() as never } });
    expect(screen.queryByTestId('approval-auto-badge')).toBeNull();
    expect(screen.getByTestId('approval-autonomy-reason')).toHaveTextContent(
      'the change ended without an answer; it may or may not have been made'
    );
  });

  it('shows the automatic chip on a step only while its plan is applied or applying', () => {
    const plan = recovering();
    const step = { id: 's1', tool: 'update_node', label: 'Change R1: outcome unknown', status: 'ok' as const,
      summary: 'Outcome unknown', plan_id: plan.id, plan_kind: 'edit' as const, applied_by: 'autonomy' as const };
    const view = render(AssistantActivity, { props: { steps: [step], plans: { [plan.id]: plan as never } } });
    expect(screen.queryByTestId('assistant-step-auto')).toBeNull();
    view.unmount();
    render(AssistantActivity, { props: { steps: [step], plans: { [plan.id]: { ...plan, status: 'applying', recovery: false } as never } } });
    expect(screen.getByTestId('assistant-step-auto')).toBeInTheDocument();
  });

  it('marks only applied or applying plans as automatic in the summary', () => {
    render(AutonomySummaryPanel, { props: { summary: autonomySummary({ plans: [
      { plan_id: 'p1', kind: 'edit', summary: 'R1 ram', applied_by: 'autonomy', outcome: 'unknown', reason: null, at: 1 },
      { plan_id: 'p2', kind: 'edit', summary: 'R2 ram', applied_by: 'autonomy', outcome: 'failed', reason: 'quota_exceeded', at: 2 }
    ] }) } });
    expect(screen.getByTestId('autonomy-summary-plans')).not.toHaveTextContent('applied automatically');
  });

  it('words an interrupted apply as a halt reason', () => {
    expect(describeAutonomyReason('apply_interrupted')).toContain('did not finish normally');
    expect(isAutonomyHaltReason('apply_interrupted')).toBe(true);
    expect(isAutonomyHaltReason('apply_uncertain')).toBe(true);
  });

  it('keeps Stop for a session in another lab without trapping this one', async () => {
    const elsewhere = grant({ lab: { path: '/team/other.json', lab_id: 'x' }, conversation_id: 'd'.repeat(32) });
    loadLabAssistantStatus.mockResolvedValue({ ...autonomyStatus(), autonomy_grant: elsewhere });
    window.sessionStorage.setItem(conversationStorageKey(LAB), CONVERSATION_ID);
    loadAssistantConversation.mockResolvedValue(conversationFor(CONVERSATION_ID, 'review'));
    renderPanel();
    expect(await screen.findByTestId('autonomy-elsewhere')).toHaveTextContent('Autonomous mode is on in /team/other.json');
    expect(screen.getByTestId('autonomy-stop')).toBeVisible();
    await waitFor(() => expect(loadAssistantConversation).toHaveBeenCalled());
    expect(screen.getByTestId('assistant-mode-autonomous')).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByTestId('assistant-intro')).toHaveTextContent('you review every node');
    expect(screen.getByTestId('assistant-new')).not.toBeDisabled();
    expect(screen.queryByTestId('assistant-new-blocked')).toBeNull();

    // Autonomous here opens the opt-in; the server refuses it while the other session lives.
    createAutonomyGrant.mockRejectedValue(new ApiError('Stop the current Autonomous session first.',
      { statusCode: 409, reason: 'grant_active' } as never));
    await fireEvent.click(screen.getByTestId('assistant-mode-autonomous'));
    await screen.findByTestId('autonomy-dialog');
    await fireEvent.click(screen.getByTestId('autonomy-understand'));
    await fireEvent.click(screen.getByTestId('autonomy-confirm'));
    expect(await screen.findByTestId('assistant-error')).toHaveTextContent('Stop the current Autonomous session first');
    expect(screen.getByTestId('autonomy-stop')).toBeVisible();
    expect(screen.getByTestId('assistant-mode-autonomous')).toHaveAttribute('aria-pressed', 'false');

    // New conversation here leaves the other session's banner and Stop in place.
    await fireEvent.click(screen.getByTestId('assistant-new'));
    expect(screen.getByTestId('autonomy-elsewhere')).toBeInTheDocument();
    await fireEvent.click(screen.getByTestId('autonomy-stop'));
    await waitFor(() => expect(stopAutonomy).toHaveBeenCalledWith(GRANT_ID));
  });

  it('names another conversation of the open lab and leaves this conversation free', async () => {
    const other = grant({ conversation_id: 'd'.repeat(32) });
    loadLabAssistantStatus.mockResolvedValue({ ...autonomyStatus(), autonomy_grant: other });
    window.sessionStorage.setItem(conversationStorageKey(LAB), CONVERSATION_ID);
    loadAssistantConversation.mockResolvedValue(conversationFor(CONVERSATION_ID, 'autonomous'));
    renderPanel();
    expect(await screen.findByTestId('autonomy-elsewhere')).toHaveTextContent(
      `Autonomous mode is on in another conversation of /${LAB}`
    );
    await waitFor(() => expect(loadAssistantConversation).toHaveBeenCalled());
    expect(screen.getByTestId('assistant-mode-autonomous')).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByTestId('assistant-new')).not.toBeDisabled();
  });
});
