// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Practice faults (#564 part 5c): the card that asks for one keeps its lines out of
 * sight until the user asks, the fault shows as a task of its own, and the Faults
 * list reveals (after asking) and restores (through the usual confirmation card).
 */

import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api';
import AssistantApprovalCard from '$lib/components/labs/AssistantApprovalCard.svelte';
import AutonomySummaryPanel from '$lib/components/labs/AutonomySummaryPanel.svelte';
import LabTasks from '$lib/components/labs/LabTasks.svelte';
import type { AssistantConsoleConfigPlan } from '$lib/services/labAssistant';
import type { Fault, Progress, TasksData } from '$lib/services/labTasks';
import { autonomySummary, consoleConfigPlan, consoleConfigRunResult, consoleRestorePlan, summaryNode } from './labAssistantFixtures';

const loadTasks = vi.fn();
const loadProgress = vi.fn();
const checkStep = vi.fn();
const requestHint = vi.fn();
const loadFaults = vi.fn();
const revealFault = vi.fn();
const restoreFault = vi.fn();
const applyAssistantPlan = vi.fn();
const loadAssistantPlan = vi.fn();

vi.mock('$lib/services/labTasks', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/labTasks')>();
  return {
    ...actual,
    loadTasks: (...args: unknown[]) => loadTasks(...args),
    loadProgress: (...args: unknown[]) => loadProgress(...args),
    checkStep: (...args: unknown[]) => checkStep(...args),
    requestHint: (...args: unknown[]) => requestHint(...args),
    loadFaults: (...args: unknown[]) => loadFaults(...args),
    revealFault: (...args: unknown[]) => revealFault(...args),
    restoreFault: (...args: unknown[]) => restoreFault(...args)
  };
});

vi.mock('$lib/services/labAssistant', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/labAssistant')>();
  return {
    ...actual,
    applyAssistantPlan: (...args: unknown[]) => applyAssistantPlan(...args),
    loadAssistantPlan: (...args: unknown[]) => loadAssistantPlan(...args)
  };
});

const LAB = 'team/existing.json';
const FAULT_ID = 'a'.repeat(32);
const TASK_ID = `fault:${FAULT_ID}`;
const LINES = ['interface Ethernet0/1', 'ip ospf cost 777', 'shutdown'];
const TITLE = 'OSPF neighbor R1-R2 is down';

function faultPlan(overrides: Record<string, unknown> = {}): AssistantConsoleConfigPlan {
  const plan = consoleConfigPlan(overrides, LINES, false);
  plan.preview = {
    ...plan.preview,
    fault: true,
    summary: `Inject a practice fault on R1: ${TITLE}`,
    diff: {
      ...plan.preview.diff,
      fault: {
        title: TITLE, checks: 1,
        check_list: [{ node_id: 1, node: 'R1', command: 'show ip ospf neighbor', match: 'all', expect: [{ pattern: 'FULL', present: true }] }]
      }
    }
  };
  return plan;
}

function fault(overrides: Partial<Fault> = {}): Fault {
  return {
    fault_id: FAULT_ID, task_id: TASK_ID, title: TITLE, node_id: 1, node_name: 'R1', state: 'active', lines: 3, checks: 1,
    created_by: 'alice', created_at: '2026-12-03T10:00:00Z', snapshot_taken_at: '2026-12-03T10:00:00Z',
    revealed_at: null, restored_at: null, ...overrides
  };
}

function tasksData(): TasksData {
  return {
    lab_id: 'lab-1', revision: 4, editable: false,
    tasks: [{
      id: TASK_ID, title: `Practice fault: ${TITLE}`, body: 'A practice fault was put on R1.',
      fault: { fault_id: FAULT_ID, node_id: 1, node_name: 'R1', state: 'active' },
      steps: [{
        id: 1, text: 'Find and fix the fault on R1.', checks: [{ node_id: 1, command: 'show ip ospf neighbor', match: 'all' }],
        hints_available: { nudge: false, command: false, solution: false }
      }]
    }]
  } as unknown as TasksData;
}

const empty: Progress = { lab_id: 'lab-1', tasks: {} };

/** Wait past the moment after which a confirmation counts as a fresh press. */
const pastConfirmGuard = () => new Promise((resolve) => setTimeout(resolve, 450));

function renderTasks(props: Record<string, unknown> = {}) {
  return render(LabTasks, { props: { labId: LAB, nodes: [{ id: 1, name: 'R1' }], consoleEnabled: true, ...props } });
}

beforeEach(() => {
  for (const mock of [loadTasks, loadProgress, checkStep, requestHint, loadFaults, revealFault, restoreFault, applyAssistantPlan, loadAssistantPlan]) {
    mock.mockReset();
  }
  loadTasks.mockResolvedValue(tasksData());
  loadProgress.mockResolvedValue(empty);
  loadFaults.mockResolvedValue([fault()]);
});

describe('the card that asks for a fault', () => {
  it('names the exercise and keeps the lines hidden until the user asks', async () => {
    render(AssistantApprovalCard, { props: { plan: faultPlan() } });
    expect(screen.getByTestId('approval-title').textContent).toBe('Practice fault on R1');
    expect(screen.getByTestId('approval-summary').textContent).toBe(`Inject a practice fault on R1: ${TITLE}`);
    const card = screen.getByTestId('approval-card');
    expect(card.textContent).not.toContain('ospf cost');
    expect(screen.queryByTestId('approval-config-lines')).toBeNull();
    expect(screen.queryByTestId('approval-fault-checks')).toBeNull();
    expect(card.textContent).not.toContain('show ip ospf neighbor');
    const toggle = screen.getByTestId('approval-fault-toggle');
    expect(toggle.textContent).toContain('Show the change (spoils the exercise)');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');

    await fireEvent.click(toggle);

    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getAllByTestId('approval-config-line')).toHaveLength(3);
    expect(card.textContent).toContain('ospf');
    const check = screen.getByTestId('approval-fault-check');
    expect(check.textContent).toContain('R1 runs show ip ospf neighbor');
    expect(check.textContent).toContain('must appear: FULL');
    await fireEvent.click(toggle);
    expect(screen.queryByTestId('approval-fault-checks')).toBeNull();
    expect(screen.queryByTestId('approval-config-lines')).toBeNull();
  });

  it('still approves exactly the reviewed plan with the lines hidden', async () => {
    applyAssistantPlan.mockResolvedValue({
      plan_id: faultPlan().id, kind: 'console_config', replayed: false,
      console_config: consoleConfigRunResult({ saved: null, fault: { fault_id: FAULT_ID, recorded: true } })
    });
    render(AssistantApprovalCard, { props: { plan: faultPlan() } });
    await fireEvent.click(screen.getByTestId('approval-approve'));
    await waitFor(() => expect(applyAssistantPlan).toHaveBeenCalledTimes(1));
    expect(applyAssistantPlan.mock.calls[0][0]).toBe(faultPlan().id);
  });

  it('hides the run\'s lines too once the fault was typed', () => {
    render(AssistantApprovalCard, {
      props: { plan: faultPlan({ status: 'applied', result: consoleConfigRunResult({ saved: null }) }) }
    });
    expect(screen.queryByTestId('approval-run-lines')).toBeNull();
    expect(screen.getByTestId('approval-fault-toggle')).toBeTruthy();
  });

  it.each([
    [{ fault_id: FAULT_ID, recorded: true }, 'Find it under Tasks'],
    [{ fault_id: null, recorded: false }, 'its record could not be saved']
  ])('says where the typed fault can be found, or that it has no record (%o)', (fault, text) => {
    render(AssistantApprovalCard, {
      props: { plan: faultPlan({ status: 'applied', result: consoleConfigRunResult({ saved: null, fault }) }) }
    });
    const outcome = screen.getByTestId('approval-outcome').textContent ?? '';
    expect(outcome).toContain(text);
    if (!fault.recorded) expect(outcome).not.toContain('Find it under Tasks');
  });

  it('leaves an ordinary configuration request as it was', () => {
    render(AssistantApprovalCard, { props: { plan: consoleConfigPlan() } });
    expect(screen.queryByTestId('approval-fault-toggle')).toBeNull();
    expect(screen.getAllByTestId('approval-config-line')).toHaveLength(3);
  });
});

describe('the fault as a task', () => {
  it('shows a practice fault badge, no hints, and checks it by its fault id', async () => {
    checkStep.mockResolvedValue({ task_id: TASK_ID, step_id: 1, status: 'not_done', reason: null, checked_at: 1, evidence: [] });
    renderTasks();
    const article = await screen.findByText(`Practice fault: ${TITLE}`);
    const task = article.closest('[data-testid="task"]') as HTMLElement;
    expect(within(task).getByTestId('task-fault-badge').textContent).toContain('Practice fault');
    expect(within(task).queryByTestId('step-hint-nudge')).toBeNull();
    await fireEvent.click(within(task).getByTestId('step-check'));
    await waitFor(() => expect(checkStep).toHaveBeenCalledWith(LAB, TASK_ID, 1));
  });

  it('keeps the Tasks tab while only faults are listed', async () => {
    loadTasks.mockResolvedValue({ lab_id: 'lab-1', revision: 4, editable: false, tasks: [] });
    loadFaults.mockResolvedValue([fault({ state: 'restored' })]);
    const onAvailable = vi.fn();
    renderTasks({ onAvailable });
    await screen.findByTestId('lab-faults');
    await waitFor(() => expect(onAvailable).toHaveBeenLastCalledWith(true));
  });
});

describe('the Faults list', () => {
  it('lists each fault with its state in words and never its lines', async () => {
    renderTasks();
    const entry = await screen.findByTestId('fault');
    expect(within(entry).getByTestId('fault-title').textContent).toBe(TITLE);
    expect(within(entry).getByTestId('fault-state').textContent).toContain('On the device');
    expect(entry.textContent).not.toContain('ospf cost');
  });

  it('asks before revealing, then shows the lines as text', async () => {
    revealFault.mockResolvedValue({ ...fault({ state: 'revealed', revealed_at: '2026-12-03T10:05:00Z' }), lines: LINES,
                                    node: { node_id: 1, name: 'R1' } });
    renderTasks();
    const entry = await screen.findByTestId('fault');
    await fireEvent.click(within(entry).getByTestId('fault-reveal'));
    expect(revealFault).not.toHaveBeenCalled();
    expect(within(entry).getByTestId('fault-reveal-confirm').textContent).toContain('gives the exercise away');

    await fireEvent.click(within(entry).getByTestId('fault-reveal-yes'));

    await waitFor(() => expect(revealFault).toHaveBeenCalledWith(LAB, FAULT_ID));
    const shown = await within(entry).findByTestId('fault-lines');
    expect(shown.textContent).toBe(LINES.join('\n'));
    expect(shown.innerHTML).not.toContain('<b');
    expect(within(entry).getByTestId('fault-state').textContent).toContain('Revealed');
  });

  it('renders revealed lines as text, never markup', async () => {
    revealFault.mockResolvedValue({ ...fault({ state: 'revealed' }), lines: ['description <img src=x onerror=alert(1)>'],
                                    node: { node_id: 1, name: 'R1' } });
    renderTasks();
    const entry = await screen.findByTestId('fault');
    await fireEvent.click(within(entry).getByTestId('fault-reveal'));
    await fireEvent.click(within(entry).getByTestId('fault-reveal-yes'));
    const shown = await within(entry).findByTestId('fault-lines');
    expect(shown.querySelector('img')).toBeNull();
    expect(shown.textContent).toContain('<img src=x onerror=alert(1)>');
  });

  it('asks the server for a restore plan and shows it on the usual confirmation card', async () => {
    const plan = consoleRestorePlan();
    plan.preview.diff.fault = { fault_id: FAULT_ID, title: TITLE };
    restoreFault.mockResolvedValue(plan);
    renderTasks();
    const entry = await screen.findByTestId('fault');
    await fireEvent.click(within(entry).getByTestId('fault-restore'));
    await waitFor(() => expect(restoreFault).toHaveBeenCalledWith(LAB, FAULT_ID));
    const card = await within(entry).findByTestId('approval-card');
    expect(card.getAttribute('data-kind')).toBe('console_restore');
    expect(within(card).getByTestId('approval-title').textContent).toBe('Restore R1 from before the practice fault');
    // Nothing was applied: the card still asks.
    expect(applyAssistantPlan).not.toHaveBeenCalled();
  });

  it('says why a restore cannot be prepared', async () => {
    restoreFault.mockRejectedValue(new ApiError('gone', { statusCode: 409, reason: 'fault_gone' }));
    renderTasks();
    const entry = await screen.findByTestId('fault');
    await fireEvent.click(within(entry).getByTestId('fault-restore'));
    expect((await within(entry).findByTestId('fault-error')).textContent).toContain('replaced or removed');
  });

  it('offers no restore for a fault that is restored or gone', async () => {
    loadFaults.mockResolvedValue([fault({ state: 'restored' }), fault({ fault_id: 'b'.repeat(32), state: 'gone' })]);
    renderTasks();
    const entries = await screen.findAllByTestId('fault');
    expect(entries).toHaveLength(2);
    for (const entry of entries) expect(within(entry).queryByTestId('fault-restore')).toBeNull();
    expect(within(entries[1]).getByTestId('fault-state').textContent).toContain('Gone');
  });
});

describe('a partial fault', () => {
  it('is marked partly typed, and its reveal says which lines reached the device', async () => {
    loadFaults.mockResolvedValue([fault({ partial: true })]);
    revealFault.mockResolvedValue({ ...fault({ partial: true, state: 'revealed' }), lines: LINES, sent_lines: [0, 1],
                                    node: { node_id: 1, name: 'R1' } });
    renderTasks();
    const entry = await screen.findByTestId('fault');
    expect(within(entry).getByTestId('fault-partial').textContent).toContain('Only partly typed');
    await fireEvent.click(within(entry).getByTestId('fault-reveal'));
    await fireEvent.click(within(entry).getByTestId('fault-reveal-yes'));
    const rows = await within(entry).findAllByTestId('fault-sent-line');
    expect(rows.map((row) => row.getAttribute('data-sent'))).toEqual(['true', 'true', 'false']);
    expect(rows[2].textContent).toContain('shutdown');
    expect(rows[2].textContent).toContain('Not sent');
    expect(within(entry).queryByTestId('fault-lines')).toBeNull();
    // Restore is still offered.
    expect(within(entry).getByTestId('fault-restore')).toBeTruthy();
  });

  it('says when it is not known which lines were sent', async () => {
    loadFaults.mockResolvedValue([fault({ partial: true })]);
    revealFault.mockResolvedValue({ ...fault({ partial: true }), lines: LINES, sent_lines: null, node: { node_id: 1, name: 'R1' } });
    renderTasks();
    const entry = await screen.findByTestId('fault');
    await fireEvent.click(within(entry).getByTestId('fault-reveal'));
    await fireEvent.click(within(entry).getByTestId('fault-reveal-yes'));
    expect(await within(entry).findByTestId('fault-sent-unknown')).toBeTruthy();
    expect(within(entry).getByTestId('fault-lines').textContent).toBe(LINES.join('\n'));
  });
});

describe('the Autonomous summary of a node with an active fault', () => {
  it('says the diff is hidden and offers no changes to show', () => {
    const hidden = summaryNode({
      diff: { status: 'hidden', reason: 'practice_fault', as_of: null, unified: '', added: 0, removed: 0, truncated: false }
    });
    render(AutonomySummaryPanel, { props: { summary: autonomySummary({ nodes: [hidden] }) } });
    expect(screen.getByTestId('autonomy-diff-note').textContent).toBe(
      'Hidden: a practice fault is active on this node. Reveal or restore it to see the changes.'
    );
    expect(screen.queryByTestId('autonomy-diff-toggle')).toBeNull();
  });
});

describe('a restore that ends without restoring', () => {
  it.each([
    ['failed', { status: 'failed', valid: false, result: { status: 'failed', message: 'The restore reported an error.' } },
     'The restore failed: The restore reported an error.'],
    ['expired', { status: 'expired', valid: false }, 'The restore request expired'],
    ['stale', { stale: true, valid: false }, 'The node changed since the restore was prepared']
  ])('%s: the card goes and Restore can be asked for again', async (_name, change, text) => {
    const plan = consoleRestorePlan();
    plan.preview.diff.fault = { fault_id: FAULT_ID, title: TITLE };
    restoreFault.mockResolvedValue(plan);
    renderTasks();
    const entry = await screen.findByTestId('fault');
    await fireEvent.click(within(entry).getByTestId('fault-restore'));
    await within(entry).findByTestId('approval-card');
    expect((within(entry).getByTestId('fault-restore') as HTMLButtonElement).disabled).toBe(true);

    // The approval is refused, and the server's plan has ended: the card hands that plan to the list.
    applyAssistantPlan.mockRejectedValue(new ApiError('no', { statusCode: 409, reason: 'restore_failed' }));
    loadAssistantPlan.mockResolvedValue({ ...plan, ...change });
    await fireEvent.click(within(entry).getByTestId('approval-approve'));
    await pastConfirmGuard();
    await fireEvent.click(within(entry).getByTestId('approval-confirm-apply'));

    await waitFor(() => expect(within(entry).queryByTestId('approval-card')).toBeNull());
    expect(within(entry).getByTestId('fault-error').textContent).toContain(text);
    expect((within(entry).getByTestId('fault-restore') as HTMLButtonElement).disabled).toBe(false);
  });
});
