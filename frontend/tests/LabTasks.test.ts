// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Guided tasks panel (#564): the states the user sees, and that nothing on it can set a status.
 */

import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api';
import LabTasks from '$lib/components/labs/LabTasks.svelte';
import type { Progress, Task, TasksData } from '$lib/services/labTasks';

const loadTasks = vi.fn();
const loadProgress = vi.fn();
const checkStep = vi.fn();
const requestHint = vi.fn();
const saveTasks = vi.fn();
const resetProgress = vi.fn();

vi.mock('$lib/services/labTasks', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/labTasks')>();
  return {
    ...actual,
    loadTasks: (...args: unknown[]) => loadTasks(...args),
    loadProgress: (...args: unknown[]) => loadProgress(...args),
    checkStep: (...args: unknown[]) => checkStep(...args),
    requestHint: (...args: unknown[]) => requestHint(...args),
    saveTasks: (...args: unknown[]) => saveTasks(...args),
    resetProgress: (...args: unknown[]) => resetProgress(...args)
  };
});

const LAB = 'team/existing.json';
const NODES = [{ id: 1, name: 'R1' }, { id: 2, name: 'R2' }];

function task(): Task {
  return {
    id: 1,
    title: 'Bring up OSPF',
    body: 'Make the routers neighbors.',
    steps: [
      {
        id: 1,
        text: 'Check the neighbor table',
        checks: [{ node_id: 1, command: 'show ip ospf neighbor', expect: [{ pattern: 'FULL', present: true }], match: 'all' }],
        hints_available: { nudge: true, command: false, solution: true }
      },
      { id: 2, text: 'Write it down', checks: [], hints_available: { nudge: false, command: false, solution: false } }
    ]
  };
}

function data(overrides: Partial<TasksData> = {}): TasksData {
  return { lab_id: 'lab-1', revision: 4, editable: false, tasks: [task()], ...overrides };
}

const empty: Progress = { lab_id: 'lab-1', tasks: {} };

function renderTasks(props: Record<string, unknown> = {}) {
  return render(LabTasks, { props: { labId: LAB, nodes: NODES, consoleEnabled: true, ...props } });
}

beforeEach(() => {
  for (const mock of [loadTasks, loadProgress, checkStep, requestHint, saveTasks, resetProgress]) mock.mockReset();
  loadTasks.mockResolvedValue(data());
  loadProgress.mockResolvedValue(empty);
});

describe('the task list', () => {
  it('shows each step with a status chip in words and tells the parent the lab has tasks', async () => {
    const onAvailable = vi.fn();
    renderTasks({ onAvailable });
    expect(await screen.findByText('Bring up OSPF')).toBeTruthy();
    const steps = screen.getAllByTestId('task-step');
    expect(steps).toHaveLength(2);
    expect(within(steps[0]).getByTestId('step-status').textContent).toContain('Not checked');
    expect(screen.getByTestId('task-counts').textContent).toContain('0 of 2 steps done');
    expect(onAvailable).toHaveBeenLastCalledWith(true);
  });

  it('is hidden for a lab without tasks that the user may not edit', async () => {
    loadTasks.mockResolvedValue(data({ tasks: [] }));
    const onAvailable = vi.fn();
    renderTasks({ onAvailable });
    expect(await screen.findByTestId('tasks-empty')).toBeTruthy();
    expect(onAvailable).toHaveBeenLastCalledWith(false);
    expect(screen.queryByTestId('tasks-edit')).toBeNull();
  });

  it('stays available to an editor of a lab without tasks', async () => {
    loadTasks.mockResolvedValue(data({ tasks: [], editable: true }));
    const onAvailable = vi.fn();
    renderTasks({ onAvailable });
    expect(await screen.findByTestId('tasks-edit')).toBeTruthy();
    expect(onAvailable).toHaveBeenLastCalledWith(true);
  });

  it('shows the server reason when the tasks cannot be loaded', async () => {
    loadTasks.mockRejectedValue(new ApiError('Access denied.', { statusCode: 403 }));
    renderTasks();
    expect((await screen.findByTestId('tasks-error')).textContent).toContain('Access denied.');
  });
});

describe('check my work', () => {
  it('is disabled with its reason when the console tools are off', async () => {
    renderTasks({ consoleEnabled: false });
    await screen.findByText('Bring up OSPF');
    const buttons = screen.getAllByTestId('step-check');
    expect((buttons[0] as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByTestId('tasks-console-off').textContent).toMatch(/turned off/);
    expect(screen.getAllByTestId('step-check-blocked')[0].textContent).toMatch(/Console access/);
  });

  it('is disabled for a step without checks', async () => {
    renderTasks();
    await screen.findByText('Bring up OSPF');
    const buttons = screen.getAllByTestId('step-check') as HTMLButtonElement[];
    expect(buttons[0].disabled).toBe(false);
    expect(buttons[1].disabled).toBe(true);
    expect(screen.getByTestId('step-check-blocked').textContent).toMatch(/only its author/);
  });

  it('shows the verdict from the server with the evidence behind it', async () => {
    checkStep.mockResolvedValue({
      task_id: 1, step_id: 1, status: 'not_done', reason: null, checked_at: 1,
      evidence: [{ node_id: 1, command: 'show ip ospf neighbor', matched: [false], excerpt: '10.0.0.2 INIT/DR' }]
    });
    loadProgress
      .mockResolvedValueOnce(empty)
      .mockResolvedValue({ lab_id: 'lab-1', tasks: { '1': { '1': { status: 'not_done', hints: [] } } } });
    renderTasks();
    await screen.findByText('Bring up OSPF');
    await fireEvent.click(screen.getAllByTestId('step-check')[0]);
    await waitFor(() => expect(screen.getAllByTestId('step-status')[0].textContent).toContain('Not done'));
    expect(checkStep).toHaveBeenCalledWith(LAB, 1, 1);
    expect(screen.getByTestId('step-evidence-text').textContent).toContain('INIT/DR');
    expect(screen.getByTestId('step-evidence').textContent).toContain('no match');
    expect(screen.getByTestId('step-evidence').textContent).toContain('on R1: no match');
  });

  it('reads a step whose checks changed as not checked, and drops the evidence of the old verdict', async () => {
    checkStep.mockResolvedValue({
      task_id: 1, step_id: 1, status: 'done', reason: null, checked_at: 1,
      evidence: [{ node_id: 1, command: 'show ip ospf neighbor', matched: [true], excerpt: 'OLD-OUTPUT' }]
    });
    loadProgress
      .mockResolvedValueOnce(empty)
      .mockResolvedValueOnce({ lab_id: 'lab-1', tasks: { '1': { '1': { status: 'done', hints: [] } } } })
      // After the lab changed, the server no longer vouches for the verdict.
      .mockResolvedValue({ lab_id: 'lab-1', tasks: { '1': { '1': { hints: [] } } } });
    const view = renderTasks({ labRevision: 4 });
    await screen.findByText('Bring up OSPF');
    await fireEvent.click(screen.getAllByTestId('step-check')[0]);
    await waitFor(() => expect(screen.getAllByTestId('step-status')[0].textContent).toContain('Done'));
    await view.rerender({ labRevision: 5 });
    await waitFor(() => expect(screen.getAllByTestId('step-status')[0].textContent).toContain('Not checked'));
    expect(screen.queryByText('OLD-OUTPUT')).toBeNull();
  });

  it('reports a check that could not run with its reason', async () => {
    checkStep.mockResolvedValue({ task_id: 1, step_id: 1, status: 'error', reason: 'node_not_running', checked_at: 1, evidence: [] });
    loadProgress
      .mockResolvedValueOnce(empty)
      .mockResolvedValue({ lab_id: 'lab-1', tasks: { '1': { '1': { status: 'error', reason: 'node_not_running', hints: [] } } } });
    renderTasks();
    await screen.findByText('Bring up OSPF');
    await fireEvent.click(screen.getAllByTestId('step-check')[0]);
    await waitFor(() => expect(screen.getAllByTestId('step-status')[0].textContent).toContain('the node is not running'));
  });

  it('says so when the server refuses the check', async () => {
    checkStep.mockRejectedValue(new ApiError('Console access for the assistant is turned off.', { statusCode: 403, reason: 'console_disabled' }));
    renderTasks();
    await screen.findByText('Bring up OSPF');
    await fireEvent.click(screen.getAllByTestId('step-check')[0]);
    expect((await screen.findByTestId('step-error')).textContent).toMatch(/console access/i);
  });

  it('offers no way to mark a step done', async () => {
    renderTasks();
    await screen.findByText('Bring up OSPF');
    expect(screen.queryByRole('checkbox')).toBeNull();
    expect(screen.queryByRole('button', { name: /mark|complete|done/i })).toBeNull();
  });
});

describe('hints', () => {
  it('shows an authored nudge as written', async () => {
    requestHint.mockResolvedValue({ level: 'nudge', text: 'Look at the neighbor table.', source: 'author' });
    renderTasks();
    await screen.findByText('Bring up OSPF');
    await fireEvent.click(screen.getAllByTestId('step-hint-nudge')[0]);
    expect((await screen.findByTestId('step-hint-text')).textContent).toContain('Look at the neighbor table.');
    expect(requestHint).toHaveBeenCalledWith(LAB, 1, 1, 'nudge', false);
  });

  it('asks the assistant when the author wrote no hint at that level', async () => {
    const onAskHint = vi.fn();
    renderTasks({ onAskHint });
    await screen.findByText('Bring up OSPF');
    await fireEvent.click(screen.getAllByTestId('step-hint-command')[0]);
    expect(onAskHint).toHaveBeenCalledWith({ task_id: 1, step_id: 1, level: 'command', confirm: false });
    expect(requestHint).not.toHaveBeenCalled();
  });

  it('asks before showing the full solution, and only then sends the confirmation', async () => {
    requestHint.mockResolvedValue({ level: 'solution', text: 'Configure area 0.', source: 'author' });
    renderTasks();
    await screen.findByText('Bring up OSPF');
    await fireEvent.click(screen.getAllByTestId('step-hint-solution')[0]);
    expect(requestHint).not.toHaveBeenCalled();
    expect(screen.getByTestId('solution-confirm').textContent).toContain('Show the full solution?');
    await fireEvent.click(screen.getByTestId('solution-confirm-yes'));
    await waitFor(() => expect(requestHint).toHaveBeenCalledWith(LAB, 1, 1, 'solution', true));
    expect((await screen.findByTestId('step-hint-text')).textContent).toContain('Configure area 0.');
  });

  it('asks before an assistant-written solution too', async () => {
    const onAskHint = vi.fn();
    loadTasks.mockResolvedValue(data({ tasks: [{ ...task(), steps: [{ ...task().steps[0], hints_available: { nudge: false, command: false, solution: false } }] }] }));
    renderTasks({ onAskHint });
    await screen.findByText('Bring up OSPF');
    await fireEvent.click(screen.getByTestId('step-hint-solution'));
    expect(onAskHint).not.toHaveBeenCalled();
    await fireEvent.click(screen.getByTestId('solution-confirm-yes'));
    expect(onAskHint).toHaveBeenCalledWith({ task_id: 1, step_id: 1, level: 'solution', confirm: true });
  });
});

describe('the editor', () => {
  const editable = () => {
    const full = data({ editable: true });
    full.tasks[0].steps[0].hints = { nudge: 'Look', solution: 'Configure area 0.' };
    return full;
  };

  let editorView: ReturnType<typeof renderTasks>;

  async function openEditor() {
    loadTasks.mockImplementation(async (_lab: string, includeHints?: boolean) => (includeHints ? editable() : data({ editable: true })));
    editorView = renderTasks({ labRevision: 4 });
    await fireEvent.click(await screen.findByTestId('tasks-edit'));
    return screen.findByTestId('tasks-editor');
  }

  it('says how many entries from another format are kept but not shown', async () => {
    loadTasks.mockImplementation(async (_lab: string, includeHints?: boolean) => ({ ...(includeHints ? editable() : data({ editable: true })), unsupported: 2 }));
    renderTasks();
    await fireEvent.click(await screen.findByTestId('tasks-edit'));
    expect((await screen.findByTestId('tasks-editor-unsupported')).textContent).toContain('2 task entries from another format are kept but not shown.');
  });

  it('opens with the hints the author wrote', async () => {
    await openEditor();
    expect(loadTasks).toHaveBeenCalledWith(LAB, true);
    expect((screen.getByTestId('editor-task-title') as HTMLInputElement).value).toBe('Bring up OSPF');
    expect(screen.getByDisplayValue('Configure area 0.')).toBeTruthy();
  });

  it('lists what is wrong and saves nothing', async () => {
    await openEditor();
    await fireEvent.input(screen.getByTestId('editor-task-title'), { target: { value: '' } });
    await fireEvent.click(screen.getByTestId('editor-save'));
    expect((await screen.findByTestId('tasks-editor-problems')).textContent).toMatch(/needs a title/);
    expect(saveTasks).not.toHaveBeenCalled();
  });

  it('does not reject Python pattern syntax in the browser, and shows where the server refused', async () => {
    saveTasks.mockRejectedValue(
      new ApiError('The pattern is not valid.', { statusCode: 422, reason: 'bad_pattern', path: 'tasks[0].steps[0].checks[0].expect[0].pattern' })
    );
    await openEditor();
    await fireEvent.input(screen.getByTestId('editor-expect-pattern'), { target: { value: '(?P<state>(?i)full' } });
    await fireEvent.click(screen.getByTestId('editor-save'));
    const alert = await screen.findByTestId('tasks-editor-server-error');
    expect(alert.textContent).toBe('Task 1, step 1, check 1, pattern 1: The pattern is not valid.');
    expect(saveTasks).toHaveBeenCalled();
    expect(screen.getByTestId('editor-save-summary').textContent).toContain('Not saved');
  });

  it('moves focus to the alert and adds a summary by the save button', async () => {
    await openEditor();
    await fireEvent.input(screen.getByTestId('editor-task-title'), { target: { value: '' } });
    await fireEvent.click(screen.getByTestId('editor-save'));
    const alert = await screen.findByTestId('tasks-editor-problems');
    await waitFor(() => expect(document.activeElement).toBe(alert));
    expect(alert.getAttribute('tabindex')).toBe('-1');
    expect(screen.getByTestId('editor-save-summary').textContent).toMatch(/1 problem/);
  });

  it('saves with the revision it was opened at and reloads the list', async () => {
    saveTasks.mockResolvedValue({ revision: 5, tasks: 1 });
    await openEditor();
    await fireEvent.input(screen.getByTestId('editor-task-title'), { target: { value: 'OSPF area 0' } });
    await fireEvent.click(screen.getByTestId('editor-save'));
    await waitFor(() => expect(saveTasks).toHaveBeenCalled());
    const [lab, tasks, revision] = saveTasks.mock.calls[0];
    expect([lab, revision]).toEqual([LAB, 4]);
    expect(tasks[0].title).toBe('OSPF area 0');
    expect(tasks[0].steps[0].hints).toEqual({ nudge: 'Look', solution: 'Configure area 0.' });
    await waitFor(() => expect(screen.queryByTestId('tasks-editor')).toBeNull());
  });

  it('asks for a reload when the lab changed, and does not overwrite', async () => {
    saveTasks.mockRejectedValue(new ApiError('stale', { statusCode: 412, reason: 'stale' }));
    await openEditor();
    await fireEvent.click(screen.getByTestId('editor-save'));
    expect((await screen.findByTestId('tasks-editor-stale')).textContent).toMatch(/lab changed/);
    expect(screen.getByTestId('tasks-editor')).toBeTruthy();
  });

  it('shows the list loaded again after Reload', async () => {
    saveTasks.mockRejectedValue(new ApiError('stale', { statusCode: 412, reason: 'stale' }));
    await openEditor();
    const fresh = editable();
    fresh.revision = 9;
    fresh.tasks[0].title = 'Changed elsewhere';
    loadTasks.mockImplementation(async () => fresh);
    await fireEvent.click(screen.getByTestId('editor-save'));
    await fireEvent.click(await screen.findByTestId('tasks-editor-reload'));
    await waitFor(() => expect((screen.getByTestId('editor-task-title') as HTMLInputElement).value).toBe('Changed elsewhere'));
    expect(screen.queryByTestId('tasks-editor-stale')).toBeNull();
  });

  it('keeps unsaved edits when a background reload fails', async () => {
    await openEditor();
    await fireEvent.input(screen.getByTestId('editor-task-title'), { target: { value: 'My unsaved title' } });
    loadTasks.mockRejectedValue(new ApiError('down', { statusCode: 500 }));
    loadProgress.mockRejectedValue(new ApiError('down', { statusCode: 500 }));
    await editorView.rerender({ labRevision: 9 });
    await waitFor(() => expect(loadTasks).toHaveBeenCalledTimes(3));
    expect((screen.getByTestId('editor-task-title') as HTMLInputElement).value).toBe('My unsaved title');
  });

  it('focuses the first title when the form opens and the Edit tasks button after a save', async () => {
    saveTasks.mockResolvedValue({ revision: 5, tasks: 1 });
    await openEditor();
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('editor-task-title')));
    await fireEvent.click(screen.getByTestId('editor-save'));
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('tasks-edit')));
  });

  it('focuses the Edit tasks button when the editor is cancelled', async () => {
    await openEditor();
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('tasks-edit')));
  });

  it('adds a check with a node choice and a command', async () => {
    await openEditor();
    await fireEvent.click(screen.getAllByTestId('editor-add-check')[0]);
    expect(screen.getAllByTestId('editor-check')).toHaveLength(2);
    expect(within(screen.getAllByTestId('editor-check')[1]).getByTestId('editor-check-node')).toBeTruthy();
  });
});
