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
import { conversationStorageKey } from '$lib/services/labAssistant';
import {
  GRANT_ID, LAB, REVIEW_PLAN_ID, autonomyStatus, autonomySummary, grant, nodeRemovePlan, reviewEditPlan, status, turn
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
    ['console_not_in_this_release', 'console configuration is not applied automatically in this release']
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

  it('says that no device changes are tracked when nodes is empty, without promising diffs', () => {
    render(AutonomySummaryPanel, { props: { summary: autonomySummary({ nodes: [] }) } });
    const empty = screen.getByTestId('autonomy-summary-nodes-empty');
    expect(empty).toHaveTextContent('No device configuration changes are tracked in this release');
    expect(empty.textContent).not.toMatch(/diff|restore/i);
  });

  it('shows a loading state and an unavailable state', () => {
    const view = render(AutonomySummaryPanel, { props: { loading: true } });
    expect(screen.getByText('Loading the summary…')).toBeInTheDocument();
    view.unmount();
    render(AutonomySummaryPanel, { props: { error: 'The summary is no longer available.' } });
    expect(screen.getByTestId('autonomy-summary-error')).toHaveTextContent('no longer available');
  });
});
