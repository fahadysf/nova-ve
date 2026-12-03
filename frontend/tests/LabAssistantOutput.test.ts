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
  attachmentContext,
  type AssistantEventHandlers,
  type AssistantRequest
} from '$lib/services/labAssistant';
import { LAB, status, turn } from './labAssistantFixtures';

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
  loadTasks.mockResolvedValue({ lab_id: 'lab-1', revision: 4, editable: false, tasks: [] });
  loadProgress.mockResolvedValue({ lab_id: 'lab-1', tasks: {} });
});

async function open(request: AssistantRequest | null) {
  const view = render(LabAssistant, { props: { labId: LAB, labName: 'Existing lab', request } });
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

  it('offers to draft a snippet without changing the mode', async () => {
    await answered();
    await fireEvent.click(await screen.findByTestId('assistant-draft-snippet'));
    await waitFor(() => expect(startAssistantTurn).toHaveBeenCalledTimes(2));
    expect(startAssistantTurn.mock.calls[1][0]).toMatchObject({ message: 'Draft a console snippet from this.', mode: 'observe' });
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
    expect(screen.getByTestId('console-ask-assistant-reason').textContent).toBe(reason);
    await fireEvent.click(button);
    expect(onAsk).not.toHaveBeenCalled();
  });
});

describe('helpers', () => {
  it('names why an ask is blocked', () => {
    expect(askOutputBlockedReason(status({ tools: { enabled: true, modes: ['observe'], max_tool_calls: 24, console: true } }))).toBe('');
    expect(askOutputBlockedReason(status())).toContain('console tools');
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
