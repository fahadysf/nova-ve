// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Asking the assistant about an output or a recording (#564, 5b):
 *
 * 1. a request opens the panel with a prefilled draft and an attachment chip;
 * 2. the turn carries only ids in its context, never the label or any text;
 * 3. the chip can be removed, and then nothing is attached;
 * 4. under an answer about an attachment the panel offers to draft lab tasks
 *    (review mode) or a snippet;
 * 5. the console tab's button is disabled, with its reason, when the console
 *    tools are off, and a recording's summarize action names the recording.
 */

import { act, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import LabAssistant from '$lib/components/labs/LabAssistant.svelte';
import AskAssistantButton from '$lib/components/canvas/AskAssistantButton.svelte';
import {
  ASK_OUTPUT_TEXT,
  SUMMARIZE_RECORDING_TEXT,
  askOutputBlockedReason,
  summarizeBlockedReason,
  attachmentContext,
  stepFromEvent,
  type AssistantEventHandlers,
  type AssistantRequest
} from '$lib/services/labAssistant';
import { CONVERSATION_ID, LAB, status, turn } from './labAssistantFixtures';

const loadLabAssistantStatus = vi.fn();
const startAssistantTurn = vi.fn();
const subscribeAssistantTurn = vi.fn();
const loadTasks = vi.fn();
const loadProgress = vi.fn();

vi.mock('$lib/services/labAssistant', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/labAssistant')>();
  return {
    ...actual,
    loadLabAssistantStatus: (...args: unknown[]) => loadLabAssistantStatus(...args),
    startAssistantTurn: (...args: unknown[]) => startAssistantTurn(...args),
    subscribeAssistantTurn: (...args: unknown[]) => subscribeAssistantTurn(...args)
  };
});

vi.mock('$lib/services/labTasks', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/labTasks')>();
  return {
    ...actual,
    loadTasks: (...args: unknown[]) => loadTasks(...args),
    loadProgress: (...args: unknown[]) => loadProgress(...args)
  };
});

let stream: AssistantEventHandlers | null = null;

const consoleAsk: AssistantRequest = {
  id: 1,
  text: ASK_OUTPUT_TEXT,
  attachment: { kind: 'console_output', node_id: 7, label: 'Console: R1' }
};

beforeEach(() => {
  vi.resetAllMocks();
  window.sessionStorage.clear();
  stream = null;
  loadLabAssistantStatus.mockResolvedValue(
    status({ tools: { enabled: true, modes: ['observe', 'review'], max_tool_calls: 24, console: true } })
  );
  startAssistantTurn.mockResolvedValue(turn());
  subscribeAssistantTurn.mockImplementation((_id: string, handlers: AssistantEventHandlers) => {
    stream = handlers;
    return () => {};
  });
  loadTasks.mockResolvedValue({ lab_id: 'lab-1', revision: 4, editable: true, tasks: [] });
  loadProgress.mockResolvedValue({ lab_id: 'lab-1', tasks: {} });
});

async function open(request: AssistantRequest | null, onRequestTaken = () => {}) {
  const view = render(LabAssistant, { props: { labId: LAB, labName: 'Existing lab', request, onRequestTaken } });
  await screen.findByTestId('assistant-provider');
  return view;
}

describe('an ask about this output', () => {
  it('prefills the draft and shows the attachment chip', async () => {
    await open(consoleAsk);
    expect((screen.getByTestId('assistant-input') as HTMLTextAreaElement).value).toBe('Explain this output.');
    expect(screen.getByTestId('assistant-attachment').textContent).toContain('Console: R1');
  });

  it('sends only ids in the context: no label, no screen text', async () => {
    await open(consoleAsk);
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(startAssistantTurn).toHaveBeenCalled());
    const body = startAssistantTurn.mock.calls[0][0];
    expect(body.message).toBe('Explain this output.');
    expect(body.context).toEqual({ kind: 'console_output', node_id: 7 });
    // The chip is spent once sent.
    await waitFor(() => expect(screen.queryByTestId('assistant-attachment')).toBeNull());
  });

  it('attaches a recording by its id alone', async () => {
    await open({
      id: 2,
      text: SUMMARIZE_RECORDING_TEXT,
      attachment: { kind: 'recording', recording_id: '3--r1-20261122.cast', label: 'Recording: Lab / R1' }
    });
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(startAssistantTurn).toHaveBeenCalled());
    expect(startAssistantTurn.mock.calls[0][0].context).toEqual({ kind: 'recording', recording_id: '3--r1-20261122.cast' });
  });

  it('sends no context once the chip is removed', async () => {
    await open(consoleAsk);
    await fireEvent.click(screen.getByTestId('assistant-attachment-remove'));
    expect(screen.queryByTestId('assistant-attachment')).toBeNull();
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(startAssistantTurn).toHaveBeenCalled());
    expect(startAssistantTurn.mock.calls[0][0].context).toBeUndefined();
  });

  it('runs in observe mode even when review was chosen, and with no autonomous grant', async () => {
    await open(consoleAsk);
    await fireEvent.click(screen.getByRole('button', { name: 'Review' }));
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(startAssistantTurn).toHaveBeenCalled());
    expect(startAssistantTurn.mock.calls[0][0]).toMatchObject({ mode: 'observe', context: { kind: 'console_output', node_id: 7 } });
  });

  it('tells the page it took the request, once, so a remount cannot bring it back', async () => {
    const taken = vi.fn();
    const view = await open(consoleAsk, taken);
    expect(taken).toHaveBeenCalledTimes(1);
    await view.rerender({ request: consoleAsk });
    expect(taken).toHaveBeenCalledTimes(1);
    view.unmount();
    // The page cleared it: a fresh panel (a reopen or another lab) starts with no chip and no draft.
    await open(null);
    expect(screen.queryByTestId('assistant-attachment')).toBeNull();
    expect((screen.getByTestId('assistant-input') as HTMLTextAreaElement).value).toBe('');
  });

  it('applies a new ask to the open panel and ignores the same one twice', async () => {
    const view = await open(consoleAsk);
    await fireEvent.click(screen.getByTestId('assistant-attachment-remove'));
    await view.rerender({ request: consoleAsk });
    expect(screen.queryByTestId('assistant-attachment')).toBeNull();
    await view.rerender({ request: { ...consoleAsk, id: 2, attachment: { kind: 'console_output', node_id: 8, label: 'Console: R2' } } });
    expect(screen.getByTestId('assistant-attachment').textContent).toContain('Console: R2');
  });
});

describe('after an answer about an attachment', () => {
  async function answered() {
    await open(consoleAsk);
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(stream).not.toBeNull());
    await act(async () =>
      stream?.onEvent({ id: 1, event: 'message', data: { message: { id: 'm1', role: 'assistant', text: 'It is a route table.', at: null } } })
    );
    await act(async () => stream?.onEvent({ id: 2, event: 'done', data: { status: 'succeeded' } }));
  }

  it('offers to draft lab tasks in review mode', async () => {
    await answered();
    await fireEvent.click(await screen.findByTestId('assistant-draft-tasks'));
    await waitFor(() => expect(startAssistantTurn).toHaveBeenCalledTimes(2));
    const body = startAssistantTurn.mock.calls[1][0];
    expect(body.message).toBe('Draft lab tasks from this.');
    expect(body.mode).toBe('review');
    expect(body.context).toBeUndefined();
  });

  it('after a recording summary, drafts tasks as a plain review turn with no context', async () => {
    await open({
      id: 3,
      text: SUMMARIZE_RECORDING_TEXT,
      attachment: { kind: 'recording', recording_id: '3--r1-20261122.cast', label: 'Recording: Lab / R1' }
    });
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(stream).not.toBeNull());
    expect(startAssistantTurn.mock.calls[0][0]).toMatchObject({ mode: 'observe', context: { kind: 'recording' } });
    await act(async () =>
      stream?.onEvent({ id: 1, event: 'message', data: { message: { id: 'm1', role: 'assistant', text: 'Summary.', at: null } } })
    );
    await act(async () => stream?.onEvent({ id: 2, event: 'done', data: { status: 'succeeded' } }));
    await fireEvent.click(await screen.findByTestId('assistant-draft-tasks'));
    await waitFor(() => expect(startAssistantTurn).toHaveBeenCalledTimes(2));
    const body = startAssistantTurn.mock.calls[1][0];
    expect(body.mode).toBe('review');
    expect('context' in body).toBe(false);
    // The same conversation the summary turn started: the answer is read from there, not re-attached.
    expect(startAssistantTurn.mock.calls[0][0].conversation_id).toBeNull();
    expect(body.conversation_id).toBe(CONVERSATION_ID);
  });

  it('drafts a snippet in observe mode, whatever mode the panel is in', async () => {
    await answered();
    await fireEvent.click(screen.getByRole('button', { name: 'Review' }));
    await fireEvent.click(await screen.findByTestId('assistant-draft-snippet'));
    await waitFor(() => expect(startAssistantTurn).toHaveBeenCalledTimes(2));
    const body = startAssistantTurn.mock.calls[1][0];
    expect(body).toMatchObject({ message: 'Draft a console snippet from this.', mode: 'observe' });
    expect('context' in body).toBe(false);
  });

  it('offers drafting tasks only to a user who may write them', async () => {
    loadTasks.mockResolvedValue({ lab_id: 'lab-1', revision: 4, editable: false, tasks: [] });
    await answered();
    await screen.findByTestId('assistant-draft-snippet');
    expect(screen.queryByTestId('assistant-draft-tasks')).toBeNull();
  });

  it('keeps the other draft button after one is used', async () => {
    await answered();
    await fireEvent.click(await screen.findByTestId('assistant-draft-snippet'));
    await waitFor(() => expect(startAssistantTurn).toHaveBeenCalledTimes(2));
    await act(async () =>
      stream?.onEvent({ id: 3, event: 'message', data: { message: { id: 'm2', role: 'assistant', text: 'A draft.', at: null } } })
    );
    await act(async () => stream?.onEvent({ id: 4, event: 'done', data: { status: 'succeeded' } }));
    expect(await screen.findByTestId('assistant-draft-tasks')).toBeTruthy();
    expect(screen.getByTestId('assistant-draft-snippet')).toBeTruthy();
  });

  it('does not offer them after a plain question', async () => {
    await open(null);
    await fireEvent.input(screen.getByTestId('assistant-input'), { target: { value: 'Hello' } });
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(stream).not.toBeNull());
    await act(async () =>
      stream?.onEvent({ id: 1, event: 'message', data: { message: { id: 'm1', role: 'assistant', text: 'Hi.', at: null } } })
    );
    await act(async () => stream?.onEvent({ id: 2, event: 'done', data: { status: 'succeeded' } }));
    expect(screen.queryByTestId('assistant-follow-ups')).toBeNull();
  });
});

describe('a snippet draft on a live answer', () => {
  const draft = { yaml: 'version: 1\nid: show-clock\nname: Show clock\n', id: 'show-clock', name: 'Show clock' };

  it('keeps the draft when a step event is read', () => {
    const step = stepFromEvent({ step: { id: 's1', tool: 'draft_snippet', label: 'Draft a console snippet', status: 'ok', summary: 'Draft is valid', draft } });
    expect(step?.draft).toEqual(draft);
    expect(stepFromEvent({ step: { id: 's1', label: 'x', status: 'ok', draft: { yaml: 1 } } })?.draft).toBeUndefined();
  });

  it('shows the card as the step arrives, without a reload', async () => {
    await open(null);
    await fireEvent.input(screen.getByTestId('assistant-input'), { target: { value: 'Make a snippet' } });
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(stream).not.toBeNull());
    await act(async () =>
      stream?.onEvent({
        id: 1,
        event: 'step',
        data: { step: { id: 's1', tool: 'draft_snippet', label: 'Draft a console snippet', status: 'ok', summary: 'Draft is valid', draft } }
      })
    );
    expect((await screen.findByTestId('snippet-draft-yaml')).textContent).toBe(draft.yaml);
  });
});

describe('the console tab button', () => {
  it('asks when it can', async () => {
    const onAsk = vi.fn();
    render(AskAssistantButton, { props: { nodeName: 'R1', onAsk } });
    const button = screen.getByTestId('console-ask-assistant') as HTMLButtonElement;
    expect(button.disabled).toBe(false);
    expect(button.getAttribute('aria-label')).toBe('Ask the assistant about this output on R1');
    await fireEvent.click(button);
    expect(onAsk).toHaveBeenCalledTimes(1);
  });

  it('is disabled with a visible reason when the console tools are off', async () => {
    const onAsk = vi.fn();
    const reason = askOutputBlockedReason(status({ tools: { enabled: true, modes: ['observe'], max_tool_calls: 24, console: false } }));
    expect(reason).toContain('console tools');
    render(AskAssistantButton, { props: { nodeName: 'R1', onAsk, blockedReason: reason } });
    const button = screen.getByTestId('console-ask-assistant') as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    expect(button.getAttribute('title')).toBe(reason);
    const shown = screen.getByTestId('console-ask-assistant-reason');
    expect(shown.textContent).toBe(reason);
    // Visible at every width: not hidden below a breakpoint.
    expect(shown.className).not.toMatch(/\bhidden\b/);
    await fireEvent.click(button);
    expect(onAsk).not.toHaveBeenCalled();
  });
});

describe('helpers', () => {
  it('names why an ask is blocked', () => {
    expect(askOutputBlockedReason(status({ tools: { enabled: true, modes: ['observe'], max_tool_calls: 24, console: true } }))).toBe('');
    expect(askOutputBlockedReason(status({ tools: { enabled: true, modes: ['observe'], max_tool_calls: 24, console: false } }))).toContain('console tools');
    const toolsOff = status({ tools: { enabled: false, modes: ['observe'], max_tool_calls: 24, console: true } });
    expect(askOutputBlockedReason(toolsOff)).toContain('tools are off');
    expect(summarizeBlockedReason(toolsOff)).toContain('tools are off');
    expect(summarizeBlockedReason(status({ tools: { enabled: true, modes: ['observe'], max_tool_calls: 24, console: false } }))).toBe('');
    expect(summarizeBlockedReason(null)).toContain('off');
    expect(askOutputBlockedReason(status({ enabled: false }))).toContain('off');
    expect(askOutputBlockedReason(null)).toContain('off');
  });

  it('builds a context from ids only', () => {
    expect(attachmentContext({ kind: 'console_output', node_id: 3, label: 'Console: R1' })).toEqual({ kind: 'console_output', node_id: 3 });
    expect(attachmentContext({ kind: 'recording', recording_id: '1--a.cast', label: 'x' })).toEqual({
      kind: 'recording',
      recording_id: '1--a.cast'
    });
  });
});
