// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Lab assistant panel (#438).
 *
 * 1. before anything is sent it says where the request goes and what is left
 *    of today's usage, and it stays silent when the server blocks the user;
 * 2. it follows one turn over the event stream, can cancel it, and reports a
 *    failure in words;
 * 3. a plan is reviewed from the keyboard: the exact target and effects, the
 *    server's text diff, then an explicit confirmation that applies the plan
 *    by id only — never by content and never through the model.
 */

import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api';
import {
  ASSISTANT_ENTER_TO_SEND_KEY,
  readEnterToSendPreference,
  storeEnterToSendPreference,
  type AssistantEventHandlers,
  type AssistantTurnEventName
} from '$lib/services/labAssistant';
import LabAssistant from '$lib/components/labs/LabAssistant.svelte';
import {
  CONVERSATION_ID, EDIT_PLAN_ID, LAB, LAYOUT_PLAN_ID, PLAN_ID, REVIEW_PLAN_ID, TURN_ID, buildResult, editPlan, editResult,
  layoutPlan, layoutResult, nodeRemovePlan, plan, reviewEditPlan, status, step, turn, usage
} from './labAssistantFixtures';

const loadLabAssistantStatus = vi.fn();
const startAssistantTurn = vi.fn();
const subscribeAssistantTurn = vi.fn();
const cancelAssistantTurn = vi.fn();
const applyAssistantPlan = vi.fn();
const discardAssistantPlan = vi.fn();
const refreshAssistantPlan = vi.fn();
const loadAssistantConversation = vi.fn();
const loadAssistantTurn = vi.fn();
const loadAssistantPlan = vi.fn();

vi.mock('$lib/services/labAssistant', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/labAssistant')>();
  return {
    ...actual,
    // Only the network calls and the stream are doubled; the review text stays
    // the real helper so the panel is tested against the shared contract.
    loadLabAssistantStatus: (...args: unknown[]) => loadLabAssistantStatus(...args),
    startAssistantTurn: (...args: unknown[]) => startAssistantTurn(...args),
    subscribeAssistantTurn: (...args: unknown[]) => subscribeAssistantTurn(...args),
    cancelAssistantTurn: (...args: unknown[]) => cancelAssistantTurn(...args),
    applyAssistantPlan: (...args: unknown[]) => applyAssistantPlan(...args),
    discardAssistantPlan: (...args: unknown[]) => discardAssistantPlan(...args),
    refreshAssistantPlan: (...args: unknown[]) => refreshAssistantPlan(...args),
    loadAssistantConversation: (...args: unknown[]) => loadAssistantConversation(...args),
    loadAssistantTurn: (...args: unknown[]) => loadAssistantTurn(...args),
    loadAssistantPlan: (...args: unknown[]) => loadAssistantPlan(...args)
  };
});

let stream: AssistantEventHandlers | null = null;

async function emit(event: AssistantTurnEventName, data: unknown): Promise<void> {
  await act(async () => stream?.onEvent({ id: 1, event, data }));
}

function typeRequest(text: string): void {
  const input = screen.getByTestId('assistant-input');
  fireEvent.input(input, { target: { value: text } });
}

async function send(text = 'Build a two-router lab'): Promise<void> {
  await screen.findByTestId('assistant-provider');
  typeRequest(text);
  await fireEvent.click(screen.getByTestId('assistant-send'));
}

/** Drive a turn to the point where a plan is on review. */
async function reachPlan(): Promise<void> {
  await send();
  await emit('progress', { received_chars: 120, elapsed_ms: 400 });
  await emit('message', { message: { id: 'm1', role: 'assistant', text: 'Two routers on a LAN.', at: null } });
  await emit('plan', { plan: plan() });
  await emit('done', { status: 'succeeded' });
  await screen.findByTestId('assistant-plan');
}

/** Spies of the most recently rendered panel, for assertions inside helpers. */
let panelSpies = { onClose: vi.fn(), onPlan: vi.fn(), onApplied: vi.fn() };

function renderPanel(props: Record<string, unknown> = {}) {
  panelSpies = { onClose: vi.fn(), onPlan: vi.fn(), onApplied: vi.fn() };
  const view = render(LabAssistant, {
    props: { labId: LAB, labName: 'Existing lab', onClose: panelSpies.onClose, onPlan: panelSpies.onPlan, onApplied: panelSpies.onApplied, ...props }
  });
  return { ...panelSpies, ...view };
}

beforeEach(() => {
  vi.resetAllMocks();
  window.sessionStorage.clear();
  window.localStorage?.clear();
  stream = null;
  loadLabAssistantStatus.mockResolvedValue(status());
  startAssistantTurn.mockResolvedValue(turn());
  applyAssistantPlan.mockResolvedValue({ plan_id: PLAN_ID, kind: 'build', replayed: false, build: buildResult() });
  discardAssistantPlan.mockResolvedValue(undefined);
  subscribeAssistantTurn.mockImplementation((_id: string, handlers: AssistantEventHandlers) => {
    stream = handlers;
    return () => {
      stream = null;
    };
  });
});

afterEach(() => {
  vi.useRealTimers();
});

describe('LabAssistant opening a console', () => {
  const labRecordId = 'eaef2c65-4ac7-4e2c-bd3d-848e4f470bb1';
  const request = { lab_id: labRecordId, node_id: 2, console: 'second' };

  function renderConsolePanel() {
    const onOpenConsole = vi.fn();
    renderPanel({
      labRecordId,
      labNodes: [{ id: 2, name: 'Running' }, { id: 3, name: 'Stopped' }],
      consoleNodeIds: [2],
      onOpenConsole
    });
    return onOpenConsole;
  }

  it('passes the running node and console mode to the lab page', async () => {
    const onOpenConsole = renderConsolePanel();
    await send('Open the second console');
    await emit('open_console', request);
    expect(onOpenConsole).toHaveBeenCalledOnce();
    expect(onOpenConsole).toHaveBeenCalledWith(2, 'second');
  });

  it.each([
    ['another lab', { lab_id: 'other-lab' }],
    ['an unknown node', { node_id: 99 }],
    ['a stopped node', { node_id: 3 }],
    ['an invalid console mode', { console: 'external' }]
  ])('ignores a request for %s', async (_description, change) => {
    const onOpenConsole = renderConsolePanel();
    await send('Open a console');
    await emit('open_console', { ...request, ...change });
    expect(onOpenConsole).not.toHaveBeenCalled();
  });
});

describe('LabAssistant before sending', () => {
  it('says where requests go and what is left of today’s usage, and names the lab it is about', async () => {
    renderPanel();
    expect(await screen.findByTestId('assistant-provider')).toHaveTextContent(
      'Requests go to http://model.test:11434/v1 · model test-model'
    );
    expect(screen.getByTestId('assistant-usage')).toHaveTextContent('1,234 of 100,000 tokens used today');
    expect(screen.getByTestId('assistant-context')).toHaveTextContent('Existing lab');
    expect(screen.getByTestId('assistant-send')).toBeDisabled();
    expect(startAssistantTurn).not.toHaveBeenCalled();
  });

  it('shows only the generic provider label without an endpoint or model (#625)', async () => {
    loadLabAssistantStatus.mockResolvedValue(status({ provider: { label: 'the configured model provider' } }));
    renderPanel();
    const provider = await screen.findByTestId('assistant-provider');
    expect(provider).toHaveTextContent('Requests go to the configured model provider.');
    expect(provider).not.toHaveTextContent('model.test');
    expect(provider).not.toHaveTextContent('test-model');
  });

  it('stays silent when the server blocks the user', async () => {
    loadLabAssistantStatus.mockResolvedValue(status({ can_send: false, blocked_reason: 'usage_limit' }));
    renderPanel();
    expect(await screen.findByTestId('assistant-blocked')).toHaveTextContent('You reached today’s assistant usage limit.');
    expect(screen.getByTestId('assistant-input')).toBeDisabled();
    expect(screen.getByTestId('assistant-send')).toBeDisabled();
    expect(screen.getByTestId('assistant-input')).toHaveAttribute(
      'placeholder', 'You reached today’s assistant usage limit.'
    );
  });

  it('shows a status failure and a way to retry instead of a form', async () => {
    loadLabAssistantStatus.mockRejectedValueOnce(new Error('Unable to reach the API.'));
    renderPanel();
    expect(await screen.findByTestId('assistant-status-error')).toHaveTextContent('Unable to reach the API.');
    expect(screen.queryByTestId('assistant-form')).toBeNull();
    loadLabAssistantStatus.mockResolvedValue(status());
    await fireEvent.click(screen.getByText('Try again'));
    expect(await screen.findByTestId('assistant-form')).toBeTruthy();
  });
});

const TOOLS_MESSAGE =
  'This provider rejected tool calls, so the assistant answers without tools and cannot inspect or change the lab right now. ' +
  'If you need tool calling, an administrator can choose a provider and model that support it in System → Settings → MCP & AI Lab Assistant.';

const TOOLS_UNAVAILABLE_MESSAGE =
  'The assistant could not use tools for this answer and replied without them. ' +
  'Try again. If it keeps happening, check that your provider supports tool calling.';

function rejectingStatus() {
  const base = status();
  return status({
    tools: { enabled: true, modes: ['observe'], max_tool_calls: 24, provider_rejects_tools: true, provider_rejects_tools_message: TOOLS_MESSAGE },
    provider: base.provider
  });
}

describe('LabAssistant when the provider rejects tools', () => {
  it('shows the server message as a banner before anything is asked, without provider detail', async () => {
    loadLabAssistantStatus.mockResolvedValue(rejectingStatus());
    renderPanel();
    const banner = await screen.findByTestId('assistant-tools-banner');
    expect(banner).toHaveTextContent(TOOLS_MESSAGE);
    expect(banner).not.toHaveTextContent('model.test');
    expect(banner).not.toHaveTextContent('test-model');
    expect(startAssistantTurn).not.toHaveBeenCalled();
  });

  it('shows no banner before or after a normal answer', async () => {
    loadLabAssistantStatus.mockResolvedValue(
      status({ tools: { enabled: true, modes: ['observe'], max_tool_calls: 24, provider_rejects_tools: false, provider_rejects_tools_message: null } })
    );
    renderPanel();
    await send();
    expect(screen.queryByTestId('assistant-tools-banner')).toBeNull();
    await emit('message', { message: { id: 'm1', role: 'assistant', text: 'The lab is empty.', at: null } });
    await emit('done', { status: 'succeeded' });
    expect(screen.queryByTestId('assistant-tools-banner')).toBeNull();
  });

  it('shows the confirmed notice once as the status banner after the turn ends', async () => {
    loadLabAssistantStatus.mockResolvedValueOnce(status()).mockResolvedValue(rejectingStatus());
    renderPanel();
    await send();
    expect(screen.queryByTestId('assistant-tools-banner')).toBeNull();
    await emit('notice', { reason: 'tools_unsupported', message: TOOLS_MESSAGE });
    expect(screen.getByTestId('assistant-notice')).toHaveTextContent(TOOLS_MESSAGE);
    // The status is read when the turn ends, not while it still counts as running.
    expect(loadLabAssistantStatus).toHaveBeenCalledTimes(1);
    await emit('done', { status: 'succeeded' });
    expect(await screen.findByTestId('assistant-tools-banner')).toHaveTextContent(TOOLS_MESSAGE);
    expect(screen.queryByTestId('assistant-notice')).toBeNull();
  });

  it('shows the softer banner for one answer and clears it when the user tries again', async () => {
    renderPanel();
    await send();
    await emit('notice', { reason: 'tools_unavailable_for_answer', message: TOOLS_UNAVAILABLE_MESSAGE });
    await emit('done', { status: 'succeeded' });
    expect(await screen.findByTestId('assistant-tools-banner')).toHaveTextContent(TOOLS_UNAVAILABLE_MESSAGE);
    expect(loadLabAssistantStatus).toHaveBeenCalledTimes(1);
    await send('Try again');
    expect(screen.queryByTestId('assistant-tools-banner')).toBeNull();
  });

  it('keeps the reply and previous status when the turn-end refresh fails', async () => {
    loadLabAssistantStatus.mockResolvedValueOnce(rejectingStatus()).mockRejectedValue(new Error('Could not reach the lab assistant.'));
    renderPanel();
    await send();
    await emit('message', { message: { id: 'm1', role: 'assistant', text: 'Answer from the lab summary.', at: null } });
    await emit('done', { status: 'succeeded' });

    expect(loadLabAssistantStatus).toHaveBeenCalledTimes(2);
    expect(screen.queryByTestId('assistant-status-error')).toBeNull();
    expect(screen.getByTestId('assistant-log')).toHaveTextContent('Answer from the lab summary.');
    expect(screen.getByTestId('assistant-tools-banner')).toHaveTextContent(TOOLS_MESSAGE);
    expect(screen.getByTestId('assistant-form')).toBeInTheDocument();
  });

  it('hides a stale rejection banner as soon as a tool step arrives', async () => {
    loadLabAssistantStatus.mockResolvedValue(rejectingStatus());
    renderPanel();
    await screen.findByTestId('assistant-tools-banner');
    await send();
    expect(screen.getByTestId('assistant-tools-banner')).toHaveTextContent(TOOLS_MESSAGE);
    await emit('step', { step: step({ tool: 'get_lab', label: 'Read lab' }) });

    expect(screen.getByTestId('assistant-log')).toHaveTextContent('Read lab');
    expect(screen.queryByTestId('assistant-tools-banner')).toBeNull();
  });

  it('clears the banner when the status stops reporting the rejection', async () => {
    loadLabAssistantStatus.mockResolvedValueOnce(rejectingStatus()).mockResolvedValue(status());
    renderPanel();
    await screen.findByTestId('assistant-tools-banner');
    await send();
    await emit('done', { status: 'succeeded' });
    await waitFor(() => expect(screen.queryByTestId('assistant-tools-banner')).toBeNull());
  });
});

describe('LabAssistant turn', () => {
  it('sends the request for the selected lab and follows the turn', async () => {
    renderPanel();
    await send();
    expect(startAssistantTurn).toHaveBeenCalledTimes(1);
    expect(startAssistantTurn).toHaveBeenCalledWith({ message: 'Build a two-router lab', conversation_id: null, lab: LAB, mode: 'observe' });
    expect(subscribeAssistantTurn).toHaveBeenCalledWith(TURN_ID, expect.objectContaining({ onEvent: expect.any(Function) }));

    await screen.findByTestId('assistant-progress');
    expect(screen.getByTestId('assistant-progress')).toHaveTextContent('Waiting for the model');
    expect(screen.queryByTestId('assistant-send')).toBeNull();
    expect(screen.getByTestId('assistant-cancel')).toBeTruthy();

    await emit('progress', { received_chars: 120, elapsed_ms: 400 });
    expect(screen.getByTestId('assistant-progress')).toHaveTextContent('120 characters received');
    await emit('message', { message: { id: 'm1', role: 'assistant', text: 'Thinking about it.', at: null } });
    expect(screen.getByTestId('assistant-log')).toHaveTextContent('Thinking about it.');
    expect(loadLabAssistantStatus).toHaveBeenCalledTimes(1);
  });

  it('cancels a running turn on request and frees the form', async () => {
    cancelAssistantTurn.mockResolvedValue(turn({ status: 'cancelled', reason: 'cancelled', message: 'The request was cancelled.' }));
    renderPanel();
    await send();
    await screen.findByTestId('assistant-cancel');
    await fireEvent.click(screen.getByTestId('assistant-cancel'));
    expect(cancelAssistantTurn).toHaveBeenCalledWith(TURN_ID);
    await waitFor(() => expect(screen.queryByTestId('assistant-progress')).toBeNull());
    expect(screen.getByTestId('assistant-send')).toBeDisabled(); // nothing typed yet
  });

  it('reports a failed turn in words and lets the user try again', async () => {
    renderPanel();
    await send();
    await emit('done', { status: 'failed', reason: 'provider_unreachable', message: null });
    expect(await screen.findByTestId('assistant-error')).toHaveTextContent('The model endpoint could not be reached');
    expect(screen.getByTestId('assistant-send')).toBeDisabled();
    typeRequest('Try again');
    expect(screen.getByTestId('assistant-send')).toBeEnabled();
  });

  it('shows design errors under the answer and keeps the earlier plan on review', async () => {
    renderPanel();
    await reachPlan();
    typeRequest('Add a third router');
    startAssistantTurn.mockResolvedValue(turn({ id: 'ab'.repeat(16) }));
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await emit('message', { message: { id: 'm3', role: 'assistant', text: 'Done.', at: null } });
    await emit('design_error', { errors: [{ loc: ['nodes', '2', 'image'], message: 'not installed' }], message: 'The proposed design is not valid' });
    await emit('done', { status: 'succeeded' });
    const notes = await screen.findAllByTestId('assistant-design-error');
    expect(notes).toHaveLength(1);
    expect(notes[0]).toHaveTextContent('nodes.2.image: not installed');
    expect(screen.getByTestId('assistant-plan')).toHaveAttribute('data-status', 'proposed');
    expect(panelSpies.onPlan).toHaveBeenCalledTimes(1);
  });

  it('falls back to the conversation when the stream is refused', async () => {
    loadAssistantConversation.mockResolvedValue({
      id: CONVERSATION_ID, target: { kind: 'lab', path: '/' + LAB }, messages: [
        { id: 'm1', role: 'user', text: 'Build a two-router lab', at: null },
        { id: 'm2', role: 'assistant', text: 'Recovered from the server.', at: null }
      ],
      plan: plan(), active_turn_id: null, turns_used: 1, max_turns: 20, usage: usage(), limits: status().limits
    });
    loadAssistantTurn.mockResolvedValue(turn({ status: 'succeeded' }));
    renderPanel();
    await send();
    await act(async () => stream?.onClosed());
    expect(await screen.findByText('Recovered from the server.')).toBeTruthy();
    expect(screen.getByTestId('assistant-plan')).toBeTruthy();
    expect(screen.queryByTestId('assistant-progress')).toBeNull();
  });

  it('restores the conversation of this lab on open and follows a turn still running', async () => {
    window.sessionStorage.setItem(`lab-assistant:conversation:${LAB}`, CONVERSATION_ID);
    loadAssistantConversation.mockResolvedValue({
      id: CONVERSATION_ID, target: { kind: 'lab', path: '/' + LAB }, messages: [
        { id: 'm1', role: 'user', text: 'Earlier request', at: null }
      ],
      plan: plan(), active_turn_id: TURN_ID, turns_used: 2, max_turns: 20, usage: usage(), limits: status().limits
    });
    renderPanel();
    expect(await screen.findByText('Earlier request')).toBeTruthy();
    expect(loadAssistantConversation).toHaveBeenCalledWith(CONVERSATION_ID, expect.any(AbortSignal));
    expect(subscribeAssistantTurn).toHaveBeenCalledWith(TURN_ID, expect.objectContaining({ onEvent: expect.any(Function) }));
    expect(screen.getByTestId('assistant-plan')).toHaveTextContent('Proposed lab: Routing exercise');
    await emit('done', { status: 'succeeded' });
    await waitFor(() => expect(screen.queryByTestId('assistant-cancel')).toBeNull());
  });
});

describe('LabAssistant plan review', () => {
  it('shows the reviewed plan with its text diff and moves focus to it', async () => {
    const panel = renderPanel();
    await reachPlan();
    const section = screen.getByTestId('assistant-plan');
    expect(section).toHaveTextContent('/team/Routing-exercise.json');
    expect(screen.getByTestId('assistant-plan-text')).toHaveTextContent('+ node Router A (qemu router / router-1.0, 2 vCPU, 256 MB, 2 interfaces) at 48,96');
    expect(screen.getByTestId('assistant-plan-text')).toHaveAttribute('tabindex', '0');
    expect(screen.getByTestId('assistant-plan-text')).toHaveAttribute('role', 'region');
    expect(document.activeElement).toBe(section);
    expect(panel.onPlan).toHaveBeenCalledWith(expect.objectContaining({ id: PLAN_ID }));
    expect(screen.getByTestId('assistant-plan-expiry')).toHaveTextContent(/Expires in \d+:\d\d/);
  });

  it('applies by id only after an explicit confirmation, without another model call', async () => {
    const panel = renderPanel();
    await reachPlan();
    const applyButton = screen.getByTestId('assistant-apply');
    applyButton.focus();
    await fireEvent.click(applyButton);

    const confirm = screen.getByTestId('assistant-confirm');
    expect(confirm).toHaveTextContent(
      'Creates lab “Routing exercise” at /team/Routing-exercise.json with 2 nodes, 1 network and 2 links (4 vCPU, 512 MB). Nodes are created stopped.'
    );
    expect(applyAssistantPlan).not.toHaveBeenCalled();

    await fireEvent.click(screen.getByTestId('assistant-confirm-apply'));
    expect(applyAssistantPlan).toHaveBeenCalledTimes(1);
    expect(applyAssistantPlan).toHaveBeenCalledWith(PLAN_ID);
    // One model call for the whole exchange: the turn. Apply made none.
    expect(startAssistantTurn).toHaveBeenCalledTimes(1);
    expect(await screen.findByTestId('assistant-applied')).toHaveTextContent('Lab created at /team/Routing-exercise.json');

    expect(screen.getByTestId('assistant-finish')).toHaveTextContent('Open the new lab');
    await fireEvent.click(screen.getByTestId('assistant-finish'));
    expect(panel.onApplied).toHaveBeenCalledWith({ plan_id: PLAN_ID, kind: 'build', replayed: false, build: buildResult() });
    expect(screen.getByTestId('assistant-plan')).toHaveAttribute('data-status', 'applied');
    expect(screen.queryByTestId('assistant-apply')).toBeNull();
  });

  it('steps back from the confirmation without applying', async () => {
    renderPanel();
    await reachPlan();
    await fireEvent.click(screen.getByTestId('assistant-apply'));
    await fireEvent.click(screen.getByTestId('assistant-confirm-back'));
    expect(screen.queryByTestId('assistant-confirm')).toBeNull();
    expect(applyAssistantPlan).not.toHaveBeenCalled();
    expect(screen.getByTestId('assistant-apply')).toBeEnabled();
  });

  it('reloads a build plan after an uncertain apply so it can use its recovery window', async () => {
    applyAssistantPlan.mockRejectedValueOnce(
      new ApiError('The build ended without an answer.', { statusCode: 503, reason: 'apply_uncertain' })
    );
    loadAssistantPlan.mockResolvedValue(
      plan({ recovery: true, errors: [{ message: 'Confirm the same build again to get its result.' }] })
    );
    renderPanel();
    await reachPlan();
    await confirmApply();
    expect(await screen.findByTestId('assistant-plan-errors')).toHaveTextContent('Confirm the same build again');
    expect(loadAssistantPlan).toHaveBeenCalledWith(PLAN_ID);
    expect(screen.getByTestId('assistant-apply')).toBeEnabled();
    expect(applyAssistantPlan).toHaveBeenCalledTimes(1);
  });

  it('does not apply an expired plan and says why', async () => {
    renderPanel();
    await send();
    await emit('plan', { plan: plan({ expires_at: new Date(Date.now() - 1000).toISOString(), expires_in: 0 }) });
    await emit('done', { status: 'succeeded' });
    await screen.findByTestId('assistant-plan');
    expect(screen.getByTestId('assistant-plan-expiry')).toHaveTextContent('Expired');
    expect(screen.getByTestId('assistant-apply')).toBeDisabled();
  });

  it('counts the plan down and locks it when the time is up', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderPanel();
    await send();
    await emit('plan', { plan: plan({ expires_at: new Date(Date.now() + 1300).toISOString(), expires_in: 1 }) });
    await emit('done', { status: 'succeeded' });
    const applyButton = await screen.findByTestId('assistant-apply');
    expect(applyButton).toBeEnabled();
    await waitFor(() => expect(screen.getByTestId('assistant-plan-expiry')).toHaveTextContent('Expired'), { timeout: 4000 });
    expect(screen.getByTestId('assistant-apply')).toBeDisabled();
  });

  it('marks the plan stale after a check and refuses to apply it', async () => {
    renderPanel();
    await reachPlan();
    refreshAssistantPlan.mockResolvedValue(plan({ stale: true, valid: false, errors: [{ message: 'A lab already exists at the requested path.' }] }));
    await fireEvent.click(screen.getByTestId('assistant-refresh'));
    await waitFor(() => expect(screen.getByTestId('assistant-plan-expiry')).toHaveTextContent('Stale'));
    expect(screen.getByTestId('assistant-plan-errors')).toHaveTextContent('A lab already exists at the requested path.');
    expect(screen.getByTestId('assistant-apply')).toBeDisabled();
    expect(refreshAssistantPlan).toHaveBeenCalledWith(PLAN_ID);
  });

  it('shows a refusal from apply and reloads the plan the server now has', async () => {
    renderPanel();
    await reachPlan();
    applyAssistantPlan.mockRejectedValue(new ApiError('The server changed since this plan was reviewed.', { statusCode: 409, reason: 'plan_stale' }));
    loadAssistantPlan.mockResolvedValue(plan({ stale: true, valid: false, errors: [] }));
    await fireEvent.click(screen.getByTestId('assistant-apply'));
    await fireEvent.click(screen.getByTestId('assistant-confirm-apply'));
    expect(await screen.findByTestId('assistant-apply-error')).toHaveTextContent('Check it again before applying');
    expect(loadAssistantPlan).toHaveBeenCalledWith(PLAN_ID);
    await waitFor(() => expect(screen.getByTestId('assistant-apply')).toBeDisabled());
  });

  it('discards the plan on request and returns focus to the request field', async () => {
    const panel = renderPanel();
    await reachPlan();
    await fireEvent.click(screen.getByTestId('assistant-discard'));
    expect(discardAssistantPlan).toHaveBeenCalledWith(PLAN_ID);
    await waitFor(() => expect(screen.queryByTestId('assistant-plan')).toBeNull());
    expect(panel.onPlan).toHaveBeenLastCalledWith(null);
    expect(document.activeElement).toBe(screen.getByTestId('assistant-input'));
  });

  it('asks the canvas to show the plan', async () => {
    const onShowPlan = vi.fn();
    renderPanel({ onShowPlan });
    await reachPlan();
    await fireEvent.click(screen.getByTestId('assistant-show-plan'));
    expect(onShowPlan).toHaveBeenCalledTimes(1);
  });

  it('starts a new conversation that forgets the old plan', async () => {
    const panel = renderPanel();
    await reachPlan();
    await fireEvent.click(screen.getByTestId('assistant-new'));
    expect(screen.queryByTestId('assistant-plan')).toBeNull();
    expect(panel.onPlan).toHaveBeenLastCalledWith(null);
    expect(window.sessionStorage.getItem(`lab-assistant:conversation:${LAB}`)).toBeNull();
    typeRequest('Another lab');
    await fireEvent.click(screen.getByTestId('assistant-send'));
    expect(startAssistantTurn).toHaveBeenLastCalledWith({ message: 'Another lab', conversation_id: null, lab: LAB, mode: 'observe' });
  });

  it('refuses to send an empty request or one the form cannot submit', async () => {
    renderPanel();
    await screen.findByTestId('assistant-provider');
    typeRequest('   ');
    expect(screen.getByTestId('assistant-send')).toBeDisabled();
  });
});

/** Drive a turn to the point where a layout plan is on review. */
async function reachLayoutPlan(): Promise<void> {
  await send('Put R1 at 240,120 and the LAN at 400,400');
  await emit('message', { message: { id: 'm2', role: 'assistant', text: 'Moved R1 and the LAN.', at: null } });
  await emit('plan', { plan: layoutPlan() });
  await emit('done', { status: 'succeeded' });
  await screen.findByTestId('assistant-plan');
}

describe('LabAssistant layout plan', () => {
  it('reviews the moves against the open lab and the revision they were pinned to', async () => {
    const panel = renderPanel({ labRevision: 4 });
    await reachLayoutPlan();
    const section = screen.getByTestId('assistant-plan');
    expect(section).toHaveAttribute('data-kind', 'layout');
    expect(section).toHaveTextContent('Proposed layout changes: Existing');
    expect(screen.getByTestId('assistant-plan-target')).toHaveTextContent('/team/existing.json · reviewed at revision 4');
    expect(screen.getByTestId('assistant-plan-text')).toHaveTextContent('+ node R1 (id 1) at 240,120');
    expect(screen.getByTestId('assistant-plan-text')).toHaveAttribute(
      'aria-label', 'Text diff of the proposed layout changes'
    );
    expect(panel.onPlan).toHaveBeenLastCalledWith(expect.objectContaining({ kind: 'layout', id: LAYOUT_PLAN_ID }));
    expect(screen.getByTestId('assistant-apply')).toBeEnabled();
  });

  it('confirms the exact moves, then applies the stored positions by id without another model call', async () => {
    applyAssistantPlan.mockResolvedValue(layoutResult(5));
    const panel = renderPanel({ labRevision: 4 });
    await reachLayoutPlan();
    await fireEvent.click(screen.getByTestId('assistant-apply'));
    expect(screen.getByTestId('assistant-confirm')).toHaveTextContent(
      'Moves 1 node and 1 network in lab “Existing” (/team/existing.json, revision 4): R1 10,10 → 240,120; “LAN” 150,200 → 400,400.'
    );
    expect(applyAssistantPlan).not.toHaveBeenCalled();
    const confirm = screen.getByTestId('assistant-confirm-apply');
    expect(confirm).toHaveTextContent('Confirm and move the objects');
    await fireEvent.click(confirm);
    expect(applyAssistantPlan).toHaveBeenCalledTimes(1);
    expect(applyAssistantPlan).toHaveBeenCalledWith(LAYOUT_PLAN_ID);
    expect(startAssistantTurn).toHaveBeenCalledTimes(1);
    expect(await screen.findByTestId('assistant-applied')).toHaveTextContent('Layout updated: revision 4 → 5.');
    expect(screen.getByTestId('assistant-finish')).toHaveTextContent('Done');
    await fireEvent.click(screen.getByTestId('assistant-finish'));
    expect(panel.onApplied).toHaveBeenCalledWith(layoutResult(5));
  });

  it('marks the preview stale as soon as the open lab moves on, until it is checked again', async () => {
    refreshAssistantPlan.mockResolvedValue(layoutPlan({ lab: { path: '/team/existing.json', name: 'Existing', lab_id: 'x', revision: 5 } }));
    const view = renderPanel({ labRevision: 4 });
    await reachLayoutPlan();
    expect(screen.getByTestId('assistant-apply')).toBeEnabled();
    expect(screen.queryByTestId('assistant-plan-stale-revision')).toBeNull();

    // Another canvas saves a change: the page reports the lab's new revision.
    await view.rerender({ props: { labRevision: 5 } });
    await waitFor(() => expect(screen.getByTestId('assistant-plan-expiry')).toHaveTextContent('Stale'));
    expect(screen.getByTestId('assistant-plan-stale-revision')).toHaveTextContent('now at revision 5');
    expect(screen.getByTestId('assistant-apply')).toBeDisabled();

    await fireEvent.click(screen.getByTestId('assistant-refresh'));
    await waitFor(() => expect(screen.getByTestId('assistant-apply')).toBeEnabled());
    expect(refreshAssistantPlan).toHaveBeenCalledWith(LAYOUT_PLAN_ID);
    expect(screen.queryByTestId('assistant-plan-stale-revision')).toBeNull();
  });

  it('explains a refusal from apply when the lab changed unseen, and keeps the plan for another check', async () => {
    // The page has not reported a new revision (say, the event stream was
    // down), so only the server knows the lab moved on.
    applyAssistantPlan.mockRejectedValue(
      new ApiError('The lab changed since this plan was reviewed (revision 4 → 6). Check it again before applying.', { statusCode: 409, reason: 'plan_stale' })
    );
    loadAssistantPlan.mockResolvedValue(layoutPlan({ stale: true, valid: false }));
    renderPanel();
    await reachLayoutPlan();
    await fireEvent.click(screen.getByTestId('assistant-apply'));
    await fireEvent.click(screen.getByTestId('assistant-confirm-apply'));
    expect(await screen.findByTestId('assistant-apply-error')).toHaveTextContent('Check it again before applying');
    await waitFor(() => expect(screen.getByTestId('assistant-apply')).toBeDisabled());
    expect(screen.queryByTestId('assistant-applied')).toBeNull();
  });
});

async function reachEditPlan(overrides: Parameters<typeof editPlan>[0] = {}): Promise<void> {
  await send('Add a router and remove R4');
  await emit('plan', { plan: editPlan(overrides) });
  await emit('done', { status: 'succeeded' });
  await screen.findByTestId('assistant-plan');
}

async function confirmApply(): Promise<void> {
  await fireEvent.click(screen.getByTestId('assistant-apply'));
  await fireEvent.click(await screen.findByTestId('assistant-confirm-apply'));
}

describe('LabAssistant edit plan', () => {
  it('warns about removals, shows the text diff and applies by id after confirmation', async () => {
    applyAssistantPlan.mockResolvedValue(editResult());
    const panel = renderPanel({ labRevision: 4 });
    await reachEditPlan();
    const section = screen.getByTestId('assistant-plan');
    expect(section).toHaveAttribute('data-kind', 'edit');
    expect(section).toHaveTextContent('Proposed lab changes: Existing');
    expect(section).toHaveTextContent('reviewed at revision 4');
    expect(screen.getByTestId('assistant-plan-destructive')).toHaveTextContent('removes objects');
    expect(screen.getByRole('region', { name: 'Text diff of the proposed lab changes' })).toHaveTextContent(
      '- node R4'
    );

    await fireEvent.click(screen.getByTestId('assistant-apply'));
    expect(await screen.findByTestId('assistant-confirm')).toHaveTextContent('Removes 1 node (R4)');
    expect(screen.getByTestId('assistant-confirm-apply')).toHaveTextContent('Confirm removal and save changes');
    expect(applyAssistantPlan).not.toHaveBeenCalled();
    await fireEvent.click(screen.getByTestId('assistant-confirm-apply'));
    await waitFor(() => expect(screen.getByTestId('assistant-applied')).toHaveTextContent('Lab updated: revision 4 → 5.'));
    expect(applyAssistantPlan).toHaveBeenCalledWith(EDIT_PLAN_ID);
    await fireEvent.click(screen.getByTestId('assistant-finish'));
    expect(panel.onApplied).toHaveBeenCalledWith(editResult());
  });

  it('keeps a plan with an unknown outcome confirmable after the lab revision moved', async () => {
    applyAssistantPlan.mockRejectedValueOnce(new ApiError('The save ended without an answer.', { statusCode: 503, reason: 'apply_uncertain' }));
    applyAssistantPlan.mockResolvedValueOnce(editResult(true));
    loadAssistantPlan.mockResolvedValue(
      editPlan({ recovery: true, errors: [{ message: 'Apply the same plan again to get its result.' }] })
    );
    const view = renderPanel({ labRevision: 4 });
    await reachEditPlan();
    await confirmApply();
    expect(await screen.findByTestId('assistant-plan-errors')).toHaveTextContent('Apply the same plan again');
    await view.rerender({ labRevision: 5 });
    expect(screen.queryByTestId('assistant-plan-stale-revision')).toBeNull();
    expect(screen.getByTestId('assistant-apply')).toBeEnabled();
    await confirmApply();
    await waitFor(() =>
      expect(screen.getByTestId('assistant-applied')).toHaveTextContent('already saved by an earlier confirmation')
    );
  });

  it('reads the stored result when the reply to a saved edit was lost', async () => {
    applyAssistantPlan.mockRejectedValueOnce(new Error('Unable to reach the API.'));
    applyAssistantPlan.mockResolvedValueOnce(editResult(true));
    loadAssistantPlan.mockResolvedValue(editPlan({ status: 'applied', valid: false }));
    renderPanel({ labRevision: 4 });
    await reachEditPlan();
    await confirmApply();
    await waitFor(() => expect(screen.getByTestId('assistant-applied')).toHaveTextContent('revision 4 → 5'));
    expect(screen.queryByTestId('assistant-apply-error')).toBeNull();
    expect(applyAssistantPlan).toHaveBeenCalledTimes(2);
  });

  it('keeps the plan on screen when the server cannot be reached at all', async () => {
    applyAssistantPlan.mockRejectedValue(new Error('Unable to reach the API.'));
    loadAssistantPlan.mockRejectedValue(new Error('Unable to reach the API.'));
    renderPanel({ labRevision: 4 });
    await reachEditPlan();
    await confirmApply();
    expect(await screen.findByTestId('assistant-apply-error')).toHaveTextContent('Unable to reach the API.');
    expect(screen.getByTestId('assistant-apply')).toBeEnabled();
  });
});

describe('LabAssistant tool activity', () => {
  const READ_ONLY = 'The assistant can read this lab, its nodes and logs. It cannot change anything without your review.';

  it('shows a Read-only chip with its explanation only while tools are enabled', async () => {
    loadLabAssistantStatus.mockResolvedValue(status({ tools: { enabled: true, modes: ['observe'], max_tool_calls: 24 } }));
    const first = renderPanel();
    const chip = await screen.findByTestId('assistant-mode-chip');
    expect(chip).toHaveTextContent('Read-only');
    expect(chip).toHaveAttribute('title', READ_ONLY);
    expect(chip).toHaveAttribute('aria-label', expect.stringContaining(READ_ONLY));
    first.unmount();

    loadLabAssistantStatus.mockResolvedValue(status({ tools: { enabled: false, modes: ['observe'], max_tool_calls: 24 } }));
    renderPanel();
    await screen.findByTestId('assistant-provider');
    expect(screen.queryByTestId('assistant-mode-chip')).toBeNull();
  });

  it('shows no chip for a server that does not report tools', async () => {
    renderPanel();
    await screen.findByTestId('assistant-provider');
    expect(screen.queryByTestId('assistant-mode-chip')).toBeNull();
  });

  it('updates a step in place by id and keeps the order of first appearance', async () => {
    renderPanel();
    await send();
    await emit('step', { step: step({ id: 's1', label: 'Read node R1' }) });
    await emit('step', { step: step({ id: 's2', label: 'Read the lab topology', tool: 'get_lab' }) });
    let rows = screen.getAllByTestId('assistant-step');
    expect(rows.map((row) => row.getAttribute('data-step-id'))).toEqual(['s1', 's2']);
    expect(rows[0]).toHaveAttribute('data-status', 'running');

    await emit('step', { step: step({ id: 's1', label: 'Read node R1', status: 'ok', summary: 'R1 is stopped' }) });
    rows = screen.getAllByTestId('assistant-step');
    expect(rows).toHaveLength(2);
    expect(rows.map((row) => row.getAttribute('data-step-id'))).toEqual(['s1', 's2']);
    expect(rows[0]).toHaveAttribute('data-status', 'ok');
    expect(rows[0]).toHaveTextContent('R1 is stopped');
    expect(rows[1]).toHaveAttribute('data-status', 'running');
    expect(screen.getByTestId('assistant-activity')).toHaveTextContent('2 steps');
  });

  it('says each outcome in words, not by colour alone', async () => {
    renderPanel();
    await send();
    await emit('step', { step: step({ id: 'a', status: 'ok' }) });
    await emit('step', { step: step({ id: 'b', status: 'error', label: 'Read node R9' }) });
    await emit('step', { step: step({ id: 'c', status: 'refused', label: 'Change node R1' }) });
    const [ok, failed, refused] = screen.getAllByTestId('assistant-step');
    expect(ok).toHaveTextContent('Done');
    expect(failed).toHaveTextContent('Failed');
    expect(refused).toHaveTextContent('Not allowed');
  });

  it('opens a row from the keyboard to the arguments and the result preview', async () => {
    renderPanel();
    await send();
    await emit('step', {
      step: step({ id: 's1', status: 'ok', detail: { args: { node_id: 1 }, result_preview: 'status: stopped' } })
    });
    const button = within(screen.getByTestId('assistant-step')).getByRole('button', { name: /Read node R1/ });
    expect(button).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByTestId('assistant-step-detail')).toBeNull();

    await fireEvent.click(button);
    expect(button).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByTestId('assistant-step-args').textContent).toBe(JSON.stringify({ node_id: 1 }, null, 2));
    expect(screen.getByTestId('assistant-step-result')).toHaveTextContent('status: stopped');

    await fireEvent.click(button);
    expect(screen.queryByTestId('assistant-step-detail')).toBeNull();
  });

  it('opens every row with Show raw details', async () => {
    renderPanel();
    await send();
    await emit('step', { step: step({ id: 's1', status: 'ok' }) });
    await emit('step', { step: step({ id: 's2', status: 'ok', label: 'Read node R2' }) });
    const toggle = screen.getByTestId('assistant-raw-toggle');
    expect(toggle).toHaveTextContent('Show raw details');
    await fireEvent.click(toggle);
    expect(screen.getAllByTestId('assistant-step-detail')).toHaveLength(2);
    expect(toggle).toHaveAttribute('aria-pressed', 'true');
    expect(toggle).toHaveTextContent('Hide raw details');
    await fireEvent.click(toggle);
    expect(screen.queryByTestId('assistant-step-detail')).toBeNull();
  });

  it('rebuilds the timeline from a turn snapshot', async () => {
    renderPanel();
    await send();
    await emit('step', { step: step({ id: 'stale', label: 'Old step' }) });
    await emit('reset', turn({
      steps: [step({ id: 's1', status: 'ok', summary: 'done' }), step({ id: 's2', label: 'Read node R2', status: 'error' })]
    }));
    const rows = screen.getAllByTestId('assistant-step');
    expect(rows.map((row) => row.getAttribute('data-step-id'))).toEqual(['s1', 's2']);
    expect(screen.queryByText('Old step')).toBeNull();
  });

  it('rebuilds the timeline from the finished turn when the stream is lost', async () => {
    loadAssistantConversation.mockResolvedValue({
      id: CONVERSATION_ID, target: { kind: 'lab', path: '/' + LAB }, messages: [
        { id: 'm1', role: 'user', text: 'Build a two-router lab', at: null },
        { id: 'm2', role: 'assistant', text: 'R1 is stopped.', at: null }
      ],
      plan: null, active_turn_id: null, turns_used: 1, max_turns: 20, usage: usage(), limits: status().limits
    });
    loadAssistantTurn.mockResolvedValue(turn({ status: 'succeeded', steps: [step({ id: 's1', status: 'ok' })] }));
    renderPanel();
    await send();
    await act(async () => stream?.onClosed());
    expect(await screen.findByTestId('assistant-step')).toHaveAttribute('data-status', 'ok');
  });

  it('shows the activity under the request it answers, before the reply', async () => {
    renderPanel();
    await send();
    await emit('step', { step: step({ id: 's1', status: 'ok' }) });
    await emit('message', { message: { id: 'm1', role: 'assistant', text: 'R1 is stopped.', at: null } });
    const log = screen.getByTestId('assistant-log');
    const activity = screen.getByTestId('assistant-activity');
    const reply = screen.getByText('R1 is stopped.');
    expect(activity.compareDocumentPosition(reply) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(log).toContainElement(activity);
  });

  it('marks a step still running after the turn ended as stopped', async () => {
    renderPanel();
    await send();
    await emit('step', { step: step({ id: 's1' }) });
    await emit('done', { status: 'cancelled', reason: 'cancelled', message: null });
    const row = screen.getByTestId('assistant-step');
    expect(row).toHaveAttribute('data-status', 'interrupted');
    expect(row).toHaveTextContent('Stopped');
  });

  it('shows a notice from the server', async () => {
    renderPanel();
    await send();
    await emit('notice', { reason: 'tools_unsupported', message: 'This model cannot use tools; answering from lab data only.' });
    await emit('notice', { reason: 'tools_unsupported', message: 'This model cannot use tools; answering from lab data only.' });
    const notices = screen.getAllByTestId('assistant-notice');
    expect(notices).toHaveLength(1);
    expect(notices[0]).toHaveTextContent('answering from lab data only');
    expect(notices[0]).toHaveAttribute('data-reason', 'tools_unsupported');
  });

  it('shows the no-request line as plain secondary text apart from the reply, once', async () => {
    renderPanel();
    await send();
    const line = 'No change request was created by this reply.';
    const notice = { reason: 'no_request_created', message: line };
    await emit('notice', notice);
    await emit('message', { message: { id: 'm9', role: 'assistant', text: `I requested it.\n\n${line}`, at: null, notices: [notice] } });
    await emit('done', { status: 'succeeded' });
    const note = screen.getByTestId('assistant-claim-note');
    expect(note).toHaveTextContent(line);
    expect(note).toHaveAttribute('data-reason', 'no_request_created');
    // No warning look: no alert box, no warning colour, no icon.
    expect(screen.queryByTestId('assistant-notice')).toBeNull();
    expect(note.className).toContain('text-gray-400');
    expect(note.className).not.toMatch(/amber|red|border/);
    expect(note.querySelector('svg')).toBeNull();
    const reply = screen.getAllByTestId('assistant-message').find((entry) => entry.getAttribute('data-role') === 'assistant');
    expect(reply).toHaveTextContent('I requested it.');
    // The bubble carries the model's words only: the line shows once, under it.
    expect(screen.getByTestId('assistant-log').textContent?.split(line).length).toBe(2);
  });

  it('shows the unknown-id warning in the warning style, after the plain line', async () => {
    renderPanel();
    await send();
    const line = 'No change request was created by this reply.';
    const warning = "This answer names a request ID that is not one of this conversation's requests.";
    await emit('message', {
      message: {
        id: 'm9', role: 'assistant', text: `Plan abc is awaiting approval.\n\n${line}\n\n${warning}`, at: null,
        notices: [{ reason: 'no_request_created', message: line }, { reason: 'unverified_claim', message: warning }]
      }
    });
    const alert = screen.getByTestId('assistant-notice');
    expect(alert).toHaveAttribute('data-reason', 'unverified_claim');
    expect(alert).toHaveTextContent(warning);
    expect(alert.className).toContain('amber');
    expect(screen.getByTestId('assistant-claim-note')).toHaveTextContent(line);
    const reply = screen.getAllByTestId('assistant-message').find((entry) => entry.getAttribute('data-role') === 'assistant');
    expect(reply?.querySelector('.whitespace-pre-wrap')?.textContent).toBe('Plan abc is awaiting approval.');
  });

  it('keeps each reply\'s own line across turns', async () => {
    renderPanel();
    await send();
    const first = 'No change request was created by this reply.';
    const second = 'No new change request was created by this reply. 1 earlier request still waits for your approval.';
    await emit('message', {
      message: { id: 'a1', role: 'assistant', text: `I requested it.\n\n${first}`, at: null, notices: [{ reason: 'no_request_created', message: first }] }
    });
    await emit('done', { status: 'succeeded' });
    typeRequest('Again');
    startAssistantTurn.mockResolvedValue(turn({ id: 'cd'.repeat(16) }));
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await emit('notice', { reason: 'no_request_created', message: second });
    await emit('message', {
      message: { id: 'a2', role: 'assistant', text: `I created a change request.\n\n${second}`, at: null, notices: [{ reason: 'no_request_created', message: second }] }
    });
    await emit('done', { status: 'succeeded' });
    const notes = screen.getAllByTestId('assistant-claim-note');
    expect(notes.map((entry) => entry.textContent?.trim())).toEqual([first, second]);
    expect(screen.queryByTestId('assistant-notice')).toBeNull();
  });

  it('escapes the text of a line instead of rendering it', async () => {
    renderPanel();
    await send();
    const line = '<img src=x onerror=alert(1)>';
    await emit('message', {
      message: { id: 'a1', role: 'assistant', text: `Hi\n\n${line}`, at: null, notices: [{ reason: 'no_request_created', message: line }] }
    });
    const note = screen.getByTestId('assistant-claim-note');
    expect(note.textContent).toBe(line);
    expect(note.querySelector('img')).toBeNull();
  });

  it('shows stored lines under the reply of a reloaded conversation', async () => {
    const line = 'No change request was created by this reply.';
    window.sessionStorage.setItem(`lab-assistant:conversation:${LAB}`, CONVERSATION_ID);
    loadAssistantConversation.mockResolvedValue({
      id: CONVERSATION_ID, target: { kind: 'lab', path: '/' + LAB }, messages: [
        { id: 'm1', role: 'user', text: 'Start vyos-2', at: null },
        {
          id: 'm2', role: 'assistant', text: `I requested it.\n\n${line}`, at: null,
          notices: [{ reason: 'no_request_created', message: line }]
        }
      ],
      plan: null, active_turn_id: null, turns_used: 1, max_turns: 20, usage: usage(), limits: status().limits
    });
    renderPanel();
    expect(await screen.findByText('I requested it.')).toBeTruthy();
    const note = screen.getByTestId('assistant-claim-note');
    expect(note).toHaveTextContent(line);
    expect(screen.getByTestId('assistant-log').textContent?.split(line).length).toBe(2);
  });

  it('keeps a visible Stop button while the turn runs and cancels through it', async () => {
    cancelAssistantTurn.mockResolvedValue(turn({ status: 'cancelled', reason: 'cancelled', message: 'The request was cancelled.' }));
    renderPanel();
    await send();
    const stop = await screen.findByRole('button', { name: 'Stop the assistant' });
    expect(stop).toHaveTextContent('Stop');
    expect(stop).toBeVisible();
    await emit('step', { step: step({ id: 's1' }) });
    expect(screen.getByRole('button', { name: 'Stop the assistant' })).toBeEnabled();

    await fireEvent.click(stop);
    expect(cancelAssistantTurn).toHaveBeenCalledWith(TURN_ID);
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Stop the assistant' })).toBeNull());
    expect(screen.getByTestId('assistant-send')).toBeTruthy();
  });

  it('starts the next turn with a clean timeline', async () => {
    renderPanel();
    await send();
    await emit('step', { step: step({ id: 's1', status: 'ok' }) });
    await emit('done', { status: 'succeeded' });
    expect(screen.getAllByTestId('assistant-step')).toHaveLength(1);
    startAssistantTurn.mockResolvedValue(turn({ id: 'ab'.repeat(16) }));
    typeRequest('And R2?');
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(screen.queryByTestId('assistant-step')).toBeNull());
  });

  it('keeps live step updates that arrive after a reset through to the end of the turn', async () => {
    renderPanel();
    await send();
    await emit('reset', turn({ steps: [step({ id: 's1', status: 'running' })] }));
    await emit('step', { step: step({ id: 's1', status: 'ok', summary: 'R1 is stopped' }) });
    await emit('step', { step: step({ id: 's2', label: 'Read node R2', status: 'ok' }) });
    await emit('done', { status: 'succeeded' });
    const rows = screen.getAllByTestId('assistant-step');
    expect(rows.map((row) => row.getAttribute('data-step-id'))).toEqual(['s1', 's2']);
    expect(rows[0]).toHaveAttribute('data-status', 'ok');
    expect(rows[1]).toHaveAttribute('data-status', 'ok');
  });

  it('shows the Stopped step after Stop is clicked while a tool step runs', async () => {
    cancelAssistantTurn.mockResolvedValue(turn({ status: 'cancelled', reason: 'cancelled', message: 'The request was cancelled.' }));
    renderPanel();
    await send();
    await emit('step', { step: step({ id: 's1' }) });
    expect(screen.getByTestId('assistant-step')).toHaveAttribute('data-status', 'running');
    await fireEvent.click(screen.getByRole('button', { name: 'Stop the assistant' }));
    expect(cancelAssistantTurn).toHaveBeenCalledWith(TURN_ID);
    await emit('done', { status: 'cancelled', reason: 'cancelled', message: null });
    const row = screen.getByTestId('assistant-step');
    expect(row).toHaveAttribute('data-status', 'interrupted');
    expect(row).toHaveTextContent('Stopped');
  });
});

describe('LabAssistant activity of earlier replies', () => {
  const compact = (overrides: Record<string, unknown> = {}) => {
    const { detail: _detail, ...rest } = step({ id: 's1', status: 'ok', summary: 'R1 is stopped', ...overrides });
    return rest;
  };

  function conversationWithSteps(activeTurn: string | null = null) {
    return {
      id: CONVERSATION_ID, target: { kind: 'lab', path: '/' + LAB }, plan: null, active_turn_id: activeTurn,
      turns_used: 1, max_turns: 20, usage: usage(), limits: status().limits,
      messages: [
        { id: 'm1', role: 'user', text: 'Is R1 up?', at: null },
        { id: 'm2', role: 'assistant', text: 'R1 is stopped.', at: null, steps: [compact()] }
      ]
    };
  }

  it('shows the stored steps of a reloaded reply, without details to open', async () => {
    window.sessionStorage.setItem(`lab-assistant:conversation:${LAB}`, CONVERSATION_ID);
    loadAssistantConversation.mockResolvedValue(conversationWithSteps());
    renderPanel();
    const row = await screen.findByTestId('assistant-step');
    expect(row).toHaveTextContent('Read node R1');
    expect(row).toHaveTextContent('R1 is stopped');
    expect(row).toHaveAttribute('data-status', 'ok');
    expect(within(row).queryByRole('button')).toBeNull();
    expect(row.querySelector('[aria-expanded]')).toBeNull();
    expect(screen.queryByTestId('assistant-raw-toggle')).toBeNull();
    expect(screen.queryByTestId('assistant-step-detail')).toBeNull();
  });

  it('shows a compact step still marked running as Stopped, not running', async () => {
    window.sessionStorage.setItem(`lab-assistant:conversation:${LAB}`, CONVERSATION_ID);
    const data = conversationWithSteps();
    data.messages[1].steps = [compact({ status: 'running', summary: null })];
    loadAssistantConversation.mockResolvedValue(data);
    renderPanel();
    expect(await screen.findByTestId('assistant-step')).toHaveAttribute('data-status', 'interrupted');
  });

  it('keeps the previous reply’s steps visible when a new turn starts', async () => {
    window.sessionStorage.setItem(`lab-assistant:conversation:${LAB}`, CONVERSATION_ID);
    loadAssistantConversation.mockResolvedValue(conversationWithSteps());
    renderPanel();
    await screen.findByTestId('assistant-step');
    startAssistantTurn.mockResolvedValue(turn({ id: 'ab'.repeat(16) }));
    typeRequest('And R2?');
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(subscribeAssistantTurn).toHaveBeenCalled());
    expect(screen.getAllByTestId('assistant-step')).toHaveLength(1);

    await emit('step', { step: step({ id: 'live', label: 'Read node R2' }) });
    const rows = screen.getAllByTestId('assistant-step');
    expect(rows.map((row) => row.getAttribute('data-step-id'))).toEqual(['s1', 'live']);
    expect(within(rows[0]).queryByRole('button')).toBeNull();
    expect(within(rows[1]).getByRole('button')).toHaveAttribute('aria-expanded', 'false');
  });

  it('adopts the steps carried by the reply message of the live turn', async () => {
    renderPanel();
    await send();
    await emit('message', { message: { id: 'm9', role: 'assistant', text: 'R1 is stopped.', at: null, steps: [compact()] } });
    expect(screen.getByTestId('assistant-step')).toHaveAttribute('data-status', 'ok');
  });
});


describe('LabAssistant review mode (#562)', () => {
  const both = () =>
    status({ tools: { enabled: true, modes: ['observe', 'review'], max_tool_calls: 24 } });

  /** A step that stored a request awaiting approval, as the stream delivers it: the plan first, then the step. */
  async function requestChange(review = reviewEditPlan()): Promise<void> {
    await emit('plan', { plan: review });
    await emit('step', {
      step: {
        id: 'update-1', tool: 'update_node', label: 'Change R1: awaiting approval', status: 'ok',
        summary: 'Waiting for your approval', detail: null, plan_id: review.id, plan_kind: review.kind
      }
    });
  }

  it('offers only the modes the server allows, observe first and chosen by default', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    renderPanel();
    const selector = await screen.findByTestId('assistant-mode-selector');
    expect(within(selector).getAllByRole('button').map((button) => button.textContent)).toEqual(['Observe', 'Review']);
    expect(screen.getByTestId('assistant-mode-observe')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('assistant-mode-review')).toHaveAttribute('aria-pressed', 'false');
    expect(screen.queryByTestId('assistant-mode-chip')).toBeNull();
    expect(screen.queryByTestId('assistant-review-hint')).toBeNull();
  });

  it('keeps the small Read-only label and no control when only observe is allowed', async () => {
    loadLabAssistantStatus.mockResolvedValue(status({ tools: { enabled: true, modes: ['observe'], max_tool_calls: 24 } }));
    renderPanel();
    expect(await screen.findByTestId('assistant-mode-chip')).toHaveTextContent('Read-only');
    expect(screen.queryByTestId('assistant-mode-selector')).toBeNull();
  });

  it('sends the chosen mode with each turn and says changes need approval', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    renderPanel();
    await screen.findByTestId('assistant-mode-selector');
    await fireEvent.click(screen.getByTestId('assistant-mode-review'));
    expect(screen.getByTestId('assistant-mode-review')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('assistant-review-hint')).toHaveTextContent('Changes need your approval');

    await send('Give R1 2 GB of memory and four interfaces');
    expect(startAssistantTurn).toHaveBeenLastCalledWith({
      message: 'Give R1 2 GB of memory and four interfaces', conversation_id: null, lab: LAB, mode: 'review'
    });
    // Mode is per turn: the control waits while a turn runs, and the choice survives into the next one.
    expect(screen.getByTestId('assistant-mode-observe')).toBeDisabled();
    await emit('done', { status: 'succeeded' });
    expect(screen.getByTestId('assistant-mode-review')).toHaveAttribute('aria-pressed', 'true');
    await fireEvent.click(screen.getByTestId('assistant-mode-observe'));
    await send('Just look');
    expect(startAssistantTurn).toHaveBeenLastCalledWith(expect.objectContaining({ mode: 'observe' }));
  });

  it('restores the mode of the conversation it loads, when that mode is still allowed', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    window.sessionStorage.setItem(`lab-assistant:conversation:${LAB}`, CONVERSATION_ID);
    loadAssistantConversation.mockResolvedValue({
      id: CONVERSATION_ID, target: { kind: 'none' }, messages: [], plan: null, plans: [], mode: 'review', active_turn_id: null,
      turns_used: 1, max_turns: 20, usage: usage(), limits: status().limits
    });
    renderPanel();
    await waitFor(() => expect(screen.getByTestId('assistant-mode-review')).toHaveAttribute('aria-pressed', 'true'));
  });

  it('falls back to observe when the stored mode is no longer allowed', async () => {
    loadLabAssistantStatus.mockResolvedValue(status({ tools: { enabled: true, modes: ['observe'], max_tool_calls: 24 } }));
    window.sessionStorage.setItem(`lab-assistant:conversation:${LAB}`, CONVERSATION_ID);
    loadAssistantConversation.mockResolvedValue({
      id: CONVERSATION_ID, target: { kind: 'none' }, messages: [], plan: null, mode: 'review', active_turn_id: null,
      turns_used: 1, max_turns: 20, usage: usage(), limits: status().limits
    });
    renderPanel();
    await screen.findByTestId('assistant-mode-chip');
    await send('Look');
    expect(startAssistantTurn).toHaveBeenLastCalledWith(expect.objectContaining({ mode: 'observe' }));
  });

  it('explains a refused mode, returns to observe and reads the allowed modes again', async () => {
    loadLabAssistantStatus.mockResolvedValueOnce(both());
    renderPanel();
    await screen.findByTestId('assistant-mode-selector');
    loadLabAssistantStatus.mockResolvedValue(status({ tools: { enabled: true, modes: ['observe'], max_tool_calls: 24 } }));
    startAssistantTurn.mockRejectedValue(new ApiError('Review mode is not available to your role.', { statusCode: 403, reason: 'mode_not_allowed' }));
    await fireEvent.click(screen.getByTestId('assistant-mode-review'));
    await send('Change R1');
    expect(await screen.findByTestId('assistant-error')).toHaveTextContent('Review mode is not available to your role.');
    await screen.findByTestId('assistant-mode-chip');
    expect(screen.queryByTestId('assistant-mode-selector')).toBeNull();
    expect(screen.queryByTestId('assistant-progress')).toBeNull();
  });

  it('shows the approval card under the step that requested it, not in the proposal section', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    const { onPlan } = renderPanel();
    await screen.findByTestId('assistant-mode-selector');
    await fireEvent.click(screen.getByTestId('assistant-mode-review'));
    await send('Give R1 2 GB of memory');
    await emit('step', {
      step: { id: 'update-1', tool: 'update_node', label: 'Change R1', status: 'running', summary: null, detail: null }
    });
    expect(screen.queryByTestId('approval-card')).toBeNull();
    await requestChange();

    const row = screen.getByTestId('assistant-step');
    expect(within(row).getByTestId('approval-card')).toHaveAttribute('data-plan-id', REVIEW_PLAN_ID);
    expect(within(row).getByTestId('approval-summary')).toHaveTextContent('Change R1: 2 settings');
    expect(screen.queryByTestId('assistant-plan')).toBeNull();
    expect(onPlan).not.toHaveBeenCalled();
  });

  it('keeps a proposal in the plan section while a review request has its card', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    renderPanel();
    await send('Add R3 and give R1 more memory');
    await requestChange();
    await emit('plan', { plan: plan() });
    await emit('done', { status: 'succeeded' });
    expect(await screen.findByTestId('assistant-plan')).toHaveAttribute('data-kind', 'build');
    expect(screen.getByTestId('approval-card')).toBeTruthy();
  });

  it('approves in place, tells the page the lab changed, and keeps the outcome on the card', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    const result = { plan_id: REVIEW_PLAN_ID, kind: 'edit', replayed: false, edit: { base_revision: 4, revision: 5 } };
    applyAssistantPlan.mockResolvedValue(result);
    const { onApplied } = renderPanel();
    await send('Give R1 2 GB of memory');
    await requestChange();
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applied'));
    expect(applyAssistantPlan).toHaveBeenCalledWith(REVIEW_PLAN_ID, { revision: 4 });
    expect(onApplied).toHaveBeenCalledWith(result);
    expect(startAssistantTurn).toHaveBeenCalledTimes(1);
  });

  it('keeps an approval that is running when the reply arrives and the card is rebuilt', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    let finish: (value: unknown) => void = () => {};
    applyAssistantPlan.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    const { onApplied } = renderPanel();
    await send('Give R1 2 GB of memory');
    await requestChange();
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applying'));

    // The reply lands: the activity moves above it and the card is built again.
    await emit('message', { message: { id: 'm1', role: 'assistant', text: 'Waiting for your approval.', at: null } });
    await emit('done', { status: 'succeeded' });
    const rebuilt = screen.getByTestId('approval-card');
    expect(rebuilt).toHaveAttribute('data-status', 'applying');
    expect(screen.queryByTestId('approval-approve')).toBeNull();

    const result = { plan_id: REVIEW_PLAN_ID, kind: 'edit', replayed: false, edit: { base_revision: 4, revision: 5 } };
    finish(result);
    await waitFor(() => expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applied'));
    expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Applied: lab is now at revision 5.');
    expect(screen.queryByTestId('approval-approve')).toBeNull();
    expect(onApplied).toHaveBeenCalledTimes(1);
    expect(onApplied).toHaveBeenCalledWith(result);
  });

  it('is not put back to waiting by a replayed plan event or an older conversation snapshot', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    applyAssistantPlan.mockResolvedValue({
      plan_id: REVIEW_PLAN_ID, kind: 'edit', replayed: false, edit: { base_revision: 4, revision: 5 }
    });
    renderPanel();
    await send('Give R1 2 GB of memory');
    await requestChange();
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applied'));

    // A panel reopened while the turn runs gets the stream from its start: the plan as created.
    await emit('plan', { plan: reviewEditPlan() });
    expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applied');
    expect(screen.queryByTestId('approval-approve')).toBeNull();
    expect(screen.queryByTestId('approval-expiry')).toBeNull();
  });

  it('does not let a snapshot taken before the server saw the apply undo it while it runs', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    applyAssistantPlan.mockReturnValue(new Promise(() => {}));
    renderPanel();
    await send('Give R1 2 GB of memory');
    await requestChange();
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applying'));
    // The stream is lost and the conversation is read again: the server has not registered the apply yet.
    loadAssistantConversation.mockResolvedValue({
      id: CONVERSATION_ID, target: { kind: 'none' }, plan: null, plans: [reviewEditPlan()], mode: 'review', active_turn_id: TURN_ID,
      turns_used: 1, max_turns: 20, usage: usage(), limits: status().limits, messages: []
    });
    await act(async () => stream?.onClosed());
    await waitFor(() => expect(loadAssistantConversation).toHaveBeenCalled());
    expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applying');
  });

  it('does not put a finished request back to waiting when a conversation read that predates it arrives', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    applyAssistantPlan.mockResolvedValue({
      plan_id: REVIEW_PLAN_ID, kind: 'edit', replayed: false, edit: { base_revision: 4, revision: 5 }
    });
    renderPanel();
    await send('Give R1 2 GB of memory');
    await requestChange();
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applied'));

    loadAssistantConversation.mockResolvedValue({
      id: CONVERSATION_ID, target: { kind: 'none' }, plan: null, plans: [reviewEditPlan()], mode: 'review', active_turn_id: TURN_ID,
      turns_used: 1, max_turns: 20, usage: usage(), limits: status().limits, messages: []
    });
    await act(async () => stream?.onClosed());
    await waitFor(() => expect(loadAssistantConversation).toHaveBeenCalled());
    expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applied');
    expect(screen.queryByTestId('approval-approve')).toBeNull();
  });

  it('tells a rebuilt card why the request changed, as the card it replaced would have', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    let refuse: (failure: unknown) => void = () => {};
    applyAssistantPlan.mockReturnValue(new Promise((_resolve, reject) => (refuse = reject)));
    const moved = reviewEditPlan({ lab: { ...reviewEditPlan().lab, revision: 6 } });
    moved.preview.text = '~ R1 ram: 4096 -> 2048';
    loadAssistantPlan.mockResolvedValue(moved);
    renderPanel();
    await send('Give R1 2 GB of memory');
    await requestChange();
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(screen.getByTestId('approval-card')).toHaveAttribute('data-status', 'applying'));

    // The reply lands and the card is built again before the server answers.
    await emit('message', { message: { id: 'm1', role: 'assistant', text: 'Waiting for your approval.', at: null } });
    await emit('done', { status: 'succeeded' });
    refuse(new ApiError('This request changed since you reviewed it; review it again', { statusCode: 409, reason: 'plan_changed' }));

    await waitFor(() => expect(screen.getByTestId('approval-text')).toHaveTextContent('4096 -> 2048'));
    expect(screen.getByTestId('approval-error')).toHaveTextContent('This request changed since you reviewed it');
    expect(screen.getByTestId('approval-rechecked')).toBeTruthy();
    expect(screen.getByTestId('approval-approve')).not.toBeDisabled();
  });

  it('offers only Observe when no lab is open, whatever the server allows', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    renderPanel({ labId: null, labName: '' });
    expect(await screen.findByTestId('assistant-mode-chip')).toHaveTextContent('Read-only');
    expect(screen.queryByTestId('assistant-mode-selector')).toBeNull();
    await send('Build a lab');
    expect(startAssistantTurn).toHaveBeenLastCalledWith(expect.objectContaining({ mode: 'observe' }));
  });

  it('shows the cards of earlier turns from the conversation, in their last state', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    window.sessionStorage.setItem(`lab-assistant:conversation:${LAB}`, CONVERSATION_ID);
    const removed = nodeRemovePlan({ status: 'applied', valid: false, result: { node_id: 2, revision: 5, message: 'Removed R2.' } });
    loadAssistantConversation.mockResolvedValue({
      id: CONVERSATION_ID, target: { kind: 'none' }, plan: null, plans: [removed], mode: 'review', active_turn_id: null,
      turns_used: 1, max_turns: 20, usage: usage(), limits: status().limits,
      messages: [
        { id: 'u1', role: 'user', text: 'Remove R2', at: null },
        {
          id: 'a1', role: 'assistant', text: 'Waiting for your approval.', at: null,
          steps: [{
            id: 'remove-1', tool: 'remove_node', label: 'Remove R2: awaiting approval', status: 'ok',
            summary: 'Waiting for your approval', plan_id: removed.id, plan_kind: 'node_remove'
          }]
        }
      ]
    });
    renderPanel();
    const card = await screen.findByTestId('approval-card');
    expect(card).toHaveAttribute('data-kind', 'node_remove');
    expect(card).toHaveAttribute('data-status', 'applied');
    expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Applied: Removed R2.');
  });

  it('reads back a request the stream dropped once the turn is over', async () => {
    loadLabAssistantStatus.mockResolvedValue(both());
    loadAssistantPlan.mockResolvedValue(reviewEditPlan());
    renderPanel();
    await send('Give R1 2 GB of memory');
    await emit('step', {
      step: {
        id: 'update-1', tool: 'update_node', label: 'Change R1: awaiting approval', status: 'ok', summary: null, detail: null,
        plan_id: REVIEW_PLAN_ID, plan_kind: 'edit'
      }
    });
    expect(screen.queryByTestId('approval-card')).toBeNull();
    await emit('reset', turn({ status: 'succeeded', plan_ids: [REVIEW_PLAN_ID], mode: 'review' }));
    await screen.findByTestId('approval-card');
    expect(loadAssistantPlan).toHaveBeenCalledWith(REVIEW_PLAN_ID);
  });
});

describe('LabAssistant Enter-to-send (#671)', () => {
  it('defaults to unchecked: Enter and Shift+Enter allow newline, Send button and Ctrl+Enter send', async () => {
    renderPanel();
    await screen.findByTestId('assistant-provider');
    const toggle = screen.getByTestId('assistant-enter-to-send') as HTMLInputElement;
    const input = screen.getByTestId('assistant-input');

    expect(toggle.checked).toBe(false);
    expect(screen.queryByTestId('assistant-enter-hint')).toBeNull();
    expect(input).not.toHaveAttribute('aria-describedby');

    typeRequest('First line');
    const enterAllowed = await fireEvent.keyDown(input, { key: 'Enter' });
    expect(enterAllowed).toBe(true);
    expect(startAssistantTurn).not.toHaveBeenCalled();

    const shiftEnterAllowed = await fireEvent.keyDown(input, { key: 'Enter', shiftKey: true });
    expect(shiftEnterAllowed).toBe(true);
    expect(startAssistantTurn).not.toHaveBeenCalled();

    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(startAssistantTurn).toHaveBeenCalledWith(expect.objectContaining({ message: 'First line' })));
    await emit('done', { status: 'succeeded' });

    typeRequest('Second line');
    const ctrlEnterAllowed = await fireEvent.keyDown(input, { key: 'Enter', ctrlKey: true });
    expect(ctrlEnterAllowed).toBe(false);
    await waitFor(() => expect(startAssistantTurn).toHaveBeenCalledWith(expect.objectContaining({ message: 'Second line' })));
  });

  it('persists the toggle in localStorage and restores it on remount', async () => {
    const first = renderPanel();
    await screen.findByTestId('assistant-provider');
    const toggle = screen.getByTestId('assistant-enter-to-send') as HTMLInputElement;

    await fireEvent.click(toggle);
    expect(toggle.checked).toBe(true);
    expect(window.localStorage.getItem(ASSISTANT_ENTER_TO_SEND_KEY)).toBe('1');
    expect(screen.getByTestId('assistant-enter-hint')).toHaveTextContent('Enter to send, Shift+Enter for newline');
    expect(screen.getByTestId('assistant-input')).toHaveAttribute('aria-describedby', 'assistant-enter-hint');

    first.unmount();
    renderPanel();
    await screen.findByTestId('assistant-provider');
    const restoredToggle = screen.getByTestId('assistant-enter-to-send') as HTMLInputElement;
    expect(restoredToggle.checked).toBe(true);
    expect(screen.getByTestId('assistant-enter-hint')).toBeTruthy();

    await fireEvent.click(restoredToggle);
    expect(restoredToggle.checked).toBe(false);
    expect(window.localStorage.getItem(ASSISTANT_ENTER_TO_SEND_KEY)).toBeNull();
    expect(screen.queryByTestId('assistant-enter-hint')).toBeNull();
  });

  it('sends on Enter when checked, keeps Shift+Enter as newline, and respects IME and canSend', async () => {
    window.localStorage.setItem(ASSISTANT_ENTER_TO_SEND_KEY, '1');
    renderPanel();
    await screen.findByTestId('assistant-provider');
    const input = screen.getByTestId('assistant-input');

    // Empty or whitespace draft: canSend is false, so Enter does not send.
    typeRequest('   ');
    expect(await fireEvent.keyDown(input, { key: 'Enter' })).toBe(false);
    expect(startAssistantTurn).not.toHaveBeenCalled();

    // Shift+Enter inserts newline without sending.
    typeRequest('Build two routers');
    expect(await fireEvent.keyDown(input, { key: 'Enter', shiftKey: true })).toBe(true);
    expect(startAssistantTurn).not.toHaveBeenCalled();

    // IME composition must not send or swallow Enter.
    expect(await fireEvent.keyDown(input, { key: 'Enter', isComposing: true })).toBe(true);
    expect(startAssistantTurn).not.toHaveBeenCalled();

    // Plain Enter sends when canSend is true.
    expect(await fireEvent.keyDown(input, { key: 'Enter' })).toBe(false);
    await waitFor(() =>
      expect(startAssistantTurn).toHaveBeenCalledWith(expect.objectContaining({ message: 'Build two routers' }))
    );

    // While a turn is running, canSend is false so Enter does not start another turn.
    typeRequest('Another message');
    expect(await fireEvent.keyDown(input, { key: 'Enter' })).toBe(false);
    expect(startAssistantTurn).toHaveBeenCalledTimes(1);

    // Finish the turn and verify Meta+Enter sends while Alt+Enter and key repeat do not.
    await emit('done', { status: 'succeeded' });
    expect(await fireEvent.keyDown(input, { key: 'Enter', altKey: true })).toBe(true);
    expect(await fireEvent.keyDown(input, { key: 'Enter', repeat: true })).toBe(false);
    expect(startAssistantTurn).toHaveBeenCalledTimes(1);

    expect(await fireEvent.keyDown(input, { key: 'Enter', metaKey: true })).toBe(false);
    await waitFor(() =>
      expect(startAssistantTurn).toHaveBeenLastCalledWith(expect.objectContaining({ message: 'Another message' }))
    );
  });

  it('handles unavailable or throwing storage safely in preference helpers', () => {
    expect(readEnterToSendPreference(null)).toBe(false);
    expect(() => storeEnterToSendPreference(null, true)).not.toThrow();

    const brokenStorage = {
      getItem: () => { throw new Error('denied'); },
      setItem: () => { throw new Error('denied'); },
      removeItem: () => { throw new Error('denied'); }
    } as unknown as Storage;
    expect(readEnterToSendPreference(brokenStorage)).toBe(false);
    expect(() => storeEnterToSendPreference(brokenStorage, true)).not.toThrow();
    expect(() => storeEnterToSendPreference(brokenStorage, false)).not.toThrow();
  });
});
