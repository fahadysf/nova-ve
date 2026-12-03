// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/** The task tab of the assistant panel (#564): when it shows, and how a hint is asked for. */

import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import LabAssistant from '$lib/components/labs/LabAssistant.svelte';
import type { AssistantEventHandlers } from '$lib/services/labAssistant';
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

const withTasks = {
  lab_id: 'lab-1', revision: 4, editable: false,
  tasks: [{
    id: 1, title: 'Bring up OSPF', body: '',
    steps: [{ id: 1, text: 'Check neighbors', checks: [], hints_available: { nudge: false, command: false, solution: false } }]
  }]
};

beforeEach(() => {
  vi.resetAllMocks();
  window.sessionStorage.clear();
  loadLabAssistantStatus.mockResolvedValue(status({ tools: { enabled: true, modes: ['observe'], max_tool_calls: 24, console: true } }));
  startAssistantTurn.mockResolvedValue(turn());
  subscribeAssistantTurn.mockImplementation((_id: string, _handlers: AssistantEventHandlers) => () => {});
  loadProgress.mockResolvedValue({ lab_id: 'lab-1', tasks: {} });
});

describe('the Tasks tab', () => {
  it('appears when the lab has tasks and shows them on selection', async () => {
    loadTasks.mockResolvedValue(withTasks);
    render(LabAssistant, { props: { labId: LAB, labName: 'Existing lab' } });
    const tab = await screen.findByTestId('assistant-tab-tasks');
    expect(screen.getByTestId('assistant-tab-chat').getAttribute('aria-selected')).toBe('true');
    await fireEvent.click(tab);
    expect(tab.getAttribute('aria-selected')).toBe('true');
    expect(screen.getByText('Bring up OSPF')).toBeTruthy();
  });

  it('does not appear for a lab without tasks that the user may not edit', async () => {
    loadTasks.mockResolvedValue({ ...withTasks, tasks: [] });
    render(LabAssistant, { props: { labId: LAB, labName: 'Existing lab' } });
    await screen.findByTestId('assistant-provider');
    await waitFor(() => expect(loadTasks).toHaveBeenCalled());
    expect(screen.queryByTestId('assistant-tabs')).toBeNull();
  });

  it('asks the assistant for a hint with only the ids and level, never the step text', async () => {
    loadTasks.mockResolvedValue(withTasks);
    loadLabAssistantStatus.mockResolvedValue(status({ tools: { enabled: true, modes: ['observe', 'review'], max_tool_calls: 24, console: true } }));
    render(LabAssistant, { props: { labId: LAB, labName: 'Existing lab' } });
    // The user picked Review for ordinary requests; a hint must still go out as observe.
    await fireEvent.click(await screen.findByTestId('assistant-mode-review'));
    expect(screen.getByTestId('assistant-mode-review').getAttribute('aria-pressed')).toBe('true');
    await fireEvent.click(await screen.findByTestId('assistant-tab-tasks'));
    await fireEvent.click(await screen.findByTestId('step-hint-nudge'));
    await waitFor(() => expect(startAssistantTurn).toHaveBeenCalled());
    const body = startAssistantTurn.mock.calls[0][0];
    expect(body.context).toEqual({ kind: 'hint', task_id: 1, step_id: 1, level: 'nudge', confirm: false });
    expect(body.lab).toBe(LAB);
    expect(body.mode).toBe('observe');
    expect(JSON.stringify(body.context)).not.toContain('Check neighbors');
    expect(screen.getByTestId('assistant-tab-chat').getAttribute('aria-selected')).toBe('true');
  });

  it('sends a hint turn in observe mode and keeps focus visible when nothing can be sent', async () => {
    loadTasks.mockResolvedValue(withTasks);
    loadLabAssistantStatus.mockResolvedValue(status({ can_send: false, blocked_reason: 'usage_limit', tools: { enabled: true, modes: ['observe'], max_tool_calls: 24, console: true } }));
    render(LabAssistant, { props: { labId: LAB, labName: 'Existing lab' } });
    await fireEvent.click(await screen.findByTestId('assistant-tab-tasks'));
    await fireEvent.click(await screen.findByTestId('step-hint-nudge'));
    expect(startAssistantTurn).not.toHaveBeenCalled();
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('assistant-tab-chat')));
  });
});
