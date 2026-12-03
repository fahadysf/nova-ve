// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Shared snippet run history (#429) — SnippetRunsPanel:
 *
 * 1. lab history lists every accessible run newest first with its status,
 *    node-name snapshot and actor; a node-scoped history asks the server for
 *    that node only and has no node filter;
 * 2. node, snippet and status filters narrow the list, with a count and Clear;
 * 3. a selected run shows when, by whom, on which node and console, the
 *    rendered input, the plan against what was actually sent, and every
 *    captured output as plain text with a download;
 * 4. only a finished run can be deleted, behind a confirmation; a running
 *    run offers Cancel instead and the history keeps itself current;
 * 5. initialRunId opens that run, even when it sits outside the listed scope;
 * 6. load failures, an empty history and every way to close.
 */

import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const listSnippetRuns = vi.fn();
const loadSnippetRun = vi.fn();
const loadSnippetFileContent = vi.fn();
const deleteSnippetRun = vi.fn();
const cancelSnippetRun = vi.fn();

vi.mock('$lib/services/consoleSnippets', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/consoleSnippets')>();
  return {
    ...actual,
    // Reason/status/step wording and the download URL stay real; only the
    // requests are replaced.
    listSnippetRuns: (...args: unknown[]) => listSnippetRuns(...args),
    loadSnippetRun: (...args: unknown[]) => loadSnippetRun(...args),
    loadSnippetFileContent: (...args: unknown[]) => loadSnippetFileContent(...args),
    deleteSnippetRun: (...args: unknown[]) => deleteSnippetRun(...args),
    cancelSnippetRun: (...args: unknown[]) => cancelSnippetRun(...args),
  };
});

import SnippetRunsPanel from '../src/lib/components/canvas/SnippetRunsPanel.svelte';
import type { SnippetRun, SnippetRunStep } from '$lib/types';

const LAB = '/lab.json';
const ID_A = 'a'.repeat(32);
const ID_B = 'b'.repeat(32);
const ID_C = 'c'.repeat(32);
const ID_Z = 'z'.repeat(32);

function step(index: number, patch: Partial<SnippetRunStep>): SnippetRunStep {
  return { index, kind: 'command', command: `command ${index}`, seconds: null, capture: null, when_mode: null, ...patch };
}

const PLAN: SnippetRunStep[] = [
  step(0, { command: 'end', when_mode: 'config' }),
  step(1, { command: 'terminal length 0' }),
  step(2, { command: 'show running-config', capture: 'running-config' }),
  step(3, { kind: 'wait', command: null, seconds: 2 })
];

function run(overrides: Partial<SnippetRun> = {}): SnippetRun {
  return {
    id: ID_A,
    lab_id: 'lab-identity',
    node_id: 1,
    node_name: 'r1',
    actor: 'alice',
    snippet_id: 'ios-running-config',
    snippet_name: 'Capture running configuration',
    snippet_revision: '0123456789abcdef',
    console: 'primary',
    status: 'succeeded',
    reason: null,
    message: null,
    started_at: '2026-11-29T10:00:00Z',
    finished_at: '2026-11-29T10:00:12Z',
    current_step: null,
    step_count: 4,
    plan: PLAN,
    sent: [
      { index: 1, status: 'done' },
      { index: 2, status: 'done' },
      { index: 3, status: 'done' }
    ],
    variables: { interface: 'GigabitEthernet0/0' },
    artifacts: [{ name: 'running-config', filename: 'running-config.txt', size: 2150 }],
    pending_capture: null,
    unresolved_settings: [],
    ...overrides
  };
}

const RUN_A = run();

const RUN_B = run({
  id: ID_B,
  actor: 'bob',
  snippet_id: 'ios-interface-config',
  snippet_name: 'Capture interface configuration',
  console: 'second',
  status: 'failed',
  reason: 'command_error',
  started_at: '2026-11-29T10:02:00Z',
  finished_at: '2026-11-29T10:02:03Z',
  step_count: 3,
  plan: [
    step(0, { command: 'terminal length 0' }),
    step(1, { command: 'show running-config interface GigabitEthernet0/1', capture: 'interface-config' }),
    step(2, { command: 'show startup-config', capture: 'startup-config' })
  ],
  sent: [
    { index: 0, status: 'done' },
    { index: 1, status: 'failed' }
  ],
  variables: { interface: 'GigabitEthernet0/1' },
  artifacts: [],
  pending_capture: 'interface-config',
  unresolved_settings: ['terminal length']
});

const RUN_C = run({
  id: ID_C,
  node_id: 2,
  node_name: 'sw1',
  started_at: '2026-11-29T10:05:00Z',
  finished_at: '2026-11-29T10:05:09Z',
  variables: {},
  artifacts: []
});

/** Newest first, as the API lists them. */
const HISTORY = [RUN_C, RUN_B, RUN_A];

function entryOf(id: string): HTMLElement {
  return document.querySelector(`[data-run-id="${id}"]`) as HTMLElement;
}

function entryIds(): (string | undefined)[] {
  return screen.queryAllByTestId('snippet-run-entry').map((entry) => entry.dataset.runId);
}

function deleteDialog(): HTMLElement {
  return screen.getByTestId('snippet-run-delete-dialog');
}

type Props = Partial<{ labId: string; labName: string; nodeId: number | null; nodeName: string; initialRunId: string | null }>;

function renderPanel(props: Props = {}) {
  const onClose = vi.fn();
  const view = render(SnippetRunsPanel, { props: { labId: LAB, labName: 'Lab', onClose, ...props } });
  return { ...view, onClose };
}

const OUTPUT = `!<script>alert("configuration data is plain text")</script>
interface GigabitEthernet0/0
 ip address 10.0.0.1 255.255.255.0
!`;

beforeEach(() => {
  listSnippetRuns.mockReset();
  listSnippetRuns.mockResolvedValue(HISTORY);
  loadSnippetRun.mockReset();
  loadSnippetFileContent.mockReset();
  loadSnippetFileContent.mockResolvedValue({ name: 'running-config', text: OUTPUT, truncated: false });
  deleteSnippetRun.mockReset();
  deleteSnippetRun.mockResolvedValue(undefined);
  cancelSnippetRun.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
});

describe('SnippetRunsPanel (#429)', () => {
  it('lists the lab history newest first with status, node snapshot and actor, focusing Close', async () => {
    renderPanel();
    await waitFor(() => expect(entryIds()).toEqual([ID_C, ID_B, ID_A]));

    expect(listSnippetRuns).toHaveBeenCalledWith(LAB, {}, expect.any(AbortSignal));
    expect(screen.getByTestId('snippet-runs-scope')).toHaveTextContent('Lab');

    const newest = entryOf(ID_C);
    expect(within(newest).getByText('Capture running configuration')).toBeInTheDocument();
    expect(newest).toHaveTextContent('Succeeded');
    expect(newest).toHaveTextContent('sw1 · alice');

    const failed = entryOf(ID_B);
    expect(failed).toHaveTextContent('Failed');
    // The node name is the one stored with the run, and the console role is spelled out.
    expect(failed).toHaveTextContent('r1 · 2nd console · bob');

    expect(screen.getByTestId('snippet-runs-close')).toHaveFocus();
    expect(screen.getByRole('dialog', { name: 'Snippet runs' })).toBeInTheDocument();
  });

  it('asks the server for one node only and offers no node filter', async () => {
    renderPanel({ nodeId: 1, nodeName: 'r1' });
    await waitFor(() => expect(entryIds()).toEqual([ID_B, ID_A]));

    expect(listSnippetRuns).toHaveBeenCalledWith(LAB, { node_id: 1 }, expect.any(AbortSignal));
    expect(screen.queryByTestId('snippet-runs-node-filter')).toBeNull();
    expect(screen.getByTestId('snippet-runs-scope')).toHaveTextContent('Lab · r1');
    // The node is already the scope, so entries do not repeat it.
    expect(entryOf(ID_B)).toHaveTextContent('2nd console · bob');
    expect(entryOf(ID_B)).not.toHaveTextContent('r1');
    expect(screen.queryByTestId('snippet-runs-clear-filters')).toBeNull();
  });

  it('filters by node, snippet and status, says how many are shown, and clears', async () => {
    renderPanel();
    await waitFor(() => expect(entryIds()).toEqual([ID_C, ID_B, ID_A]));

    const options = (testId: string) =>
      Array.from((screen.getByTestId(testId) as HTMLSelectElement).options).map((option) => `${option.value}=${option.textContent}`);

    expect(screen.getByTestId('snippet-runs-node-filter').textContent).toContain('r1 (#1)');
    // Each filter names itself: the layout gives the selects no visible label.
    expect(screen.getByRole('combobox', { name: 'Filter by node' })).toBe(screen.getByTestId('snippet-runs-node-filter'));
    expect(screen.getByRole('combobox', { name: 'Filter by snippet' })).toBe(screen.getByTestId('snippet-runs-snippet-filter'));
    expect(screen.getByRole('combobox', { name: 'Filter by status' })).toBe(screen.getByTestId('snippet-runs-status-filter'));
    expect(options('snippet-runs-snippet-filter')).toEqual([
      '=All snippets',
      'ios-interface-config=Capture interface configuration',
      'ios-running-config=Capture running configuration'
    ]);
    expect(screen.queryByTestId('snippet-runs-clear-filters')).toBeNull();

    await fireEvent.change(screen.getByTestId('snippet-runs-node-filter'), { target: { value: '1' } });
    expect(entryIds()).toEqual([ID_B, ID_A]);
    expect(screen.getByTestId('snippet-runs-count')).toHaveTextContent('2 of 3 runs');

    await fireEvent.change(screen.getByTestId('snippet-runs-status-filter'), { target: { value: 'failed' } });
    expect(entryIds()).toEqual([ID_B]);

    await fireEvent.change(screen.getByTestId('snippet-runs-status-filter'), { target: { value: '' } });
    await fireEvent.change(screen.getByTestId('snippet-runs-snippet-filter'), { target: { value: 'ios-running-config' } });
    expect(entryIds()).toEqual([ID_A]);

    await fireEvent.click(screen.getByTestId('snippet-runs-clear-filters'));
    expect(entryIds()).toEqual([ID_C, ID_B, ID_A]);
    expect(screen.queryByTestId('snippet-runs-count')).toBeNull();
    expect(screen.queryByTestId('snippet-runs-clear-filters')).toBeNull();
  });

  it('distinguishes "nothing matches" from an empty history', async () => {
    const first = renderPanel();
    await waitFor(() => expect(entryIds()).toEqual([ID_C, ID_B, ID_A]));
    await fireEvent.change(screen.getByTestId('snippet-runs-status-filter'), { target: { value: 'interrupted' } });
    expect(screen.getByTestId('snippet-runs-empty')).toHaveTextContent('No snippet runs match these filters.');
    first.unmount();

    listSnippetRuns.mockResolvedValue([]);
    renderPanel();
    expect(await screen.findByTestId('snippet-runs-empty')).toHaveTextContent('No snippet runs yet');
    expect(screen.queryByTestId('snippet-runs-status-filter')).toBeNull();
  });

  it('shows a run: status, who ran it where, duration, the rendered input and its output', async () => {
    renderPanel();
    await waitFor(() => expect(entryIds()).toEqual([ID_C, ID_B, ID_A]));
    await fireEvent.click(entryOf(ID_A));

    expect(screen.getByTestId('snippet-run-status')).toHaveTextContent('Succeeded');
    expect(screen.getByTestId('snippet-run-meta')).toHaveTextContent('Node r1 · primary console · by alice');
    const times = screen.getByTestId('snippet-run-times');
    expect(times).toHaveTextContent('Started');
    expect(times).toHaveTextContent('Finished');
    expect(times).toHaveTextContent('Took 0:12');
    expect(screen.queryByTestId('snippet-run-reason')).toBeNull();

    // Input as stored — plain text, one row per variable.
    const variables = screen.getByTestId('snippet-run-variables');
    expect(variables).toHaveTextContent('interface');
    expect(variables).toHaveTextContent('GigabitEthernet0/0');

    // The first capture opens on its own; its text is rendered as plain text.
    expect(loadSnippetFileContent).toHaveBeenCalledWith(LAB, ID_A, 'running-config', expect.any(AbortSignal));
    const output = await screen.findByTestId('snippet-artifact-text');
    expect(output.textContent).toBe(OUTPUT);
    // Configuration data is never markup: the <pre> holds text and nothing else.
    expect(output.querySelector('*')).toBeNull();
    expect(screen.getByTestId('snippet-artifact-download')).toHaveAttribute(
      'href',
      `/api/labs/lab.json/snippets/runs/${ID_A}/files/running-config`
    );
    expect(screen.getByTestId('snippet-artifact-tab')).toHaveTextContent('running-config');
    expect(screen.getByTestId('snippet-artifact-tab')).toHaveTextContent('2.1 KiB');
    expect(screen.queryByTestId('snippet-artifact-truncated')).toBeNull();
  });

  it('sets each planned step against what actually reached the console', async () => {
    renderPanel();
    await waitFor(() => expect(entryIds()).toEqual([ID_C, ID_B, ID_A]));

    // Successful run: the conditional step was skipped because the console was not in config mode.
    await fireEvent.click(entryOf(ID_A));
    let steps = screen.getAllByTestId('snippet-run-step');
    expect(steps.map((row) => row.dataset.state)).toEqual(['skipped', 'sent', 'sent', 'sent']);
    expect(steps[0]).toHaveTextContent('end (only in config mode)');
    expect(steps[0]).toHaveTextContent('Skipped');
    expect(steps[2]).toHaveTextContent('running-config');
    expect(steps[2]).toHaveTextContent('Sent');
    expect(steps[3]).toHaveTextContent('wait 2s');

    // Failed run: the step that failed is marked, and what came after it never ran.
    await fireEvent.click(entryOf(ID_B));
    steps = screen.getAllByTestId('snippet-run-step');
    expect(steps.map((row) => row.dataset.state)).toEqual(['sent', 'failed', 'not_sent']);
    expect(steps[1]).toHaveTextContent('Failed');
    expect(steps[1]).toHaveTextContent('show running-config interface GigabitEthernet0/1');
    expect(steps[2]).toHaveTextContent('Not sent');
  });

  it('explains a failure: its reason, the capture that was not saved and what stayed changed', async () => {
    const first = renderPanel();
    await waitFor(() => expect(entryIds()).toEqual([ID_C, ID_B, ID_A]));
    await fireEvent.click(entryOf(ID_B));

    expect(screen.getByTestId('snippet-run-status')).toHaveTextContent('Failed');
    expect(screen.getByTestId('snippet-run-reason')).toHaveTextContent('The device reported an error.');
    expect(screen.getByTestId('snippet-run-pending-capture')).toHaveTextContent('Capture “interface-config” was in progress and was not saved.');
    expect(screen.getByTestId('snippet-run-unresolved')).toHaveTextContent('Not restored: terminal length');
    expect(screen.getByTestId('snippet-run-no-output')).toHaveTextContent('No output was captured.');
    expect(loadSnippetFileContent).not.toHaveBeenCalled();
    first.unmount();

    // The server's own explanation wins over the standard wording.
    listSnippetRuns.mockResolvedValue([run({ status: 'failed', reason: 'prompt_timeout', message: 'No prompt within 30s.' })]);
    renderPanel();
    await fireEvent.click(await screen.findByTestId('snippet-run-entry'));
    expect(screen.getByTestId('snippet-run-reason')).toHaveTextContent('No prompt within 30s.');
  });

  it('switches between captures, flags a truncated preview and reports a failed load', async () => {
    listSnippetRuns.mockResolvedValue([
      run({
        artifacts: [
          { name: 'running-config', filename: 'running-config.txt', size: 512 * 1024 },
          { name: 'startup-config', filename: 'startup-config.txt', size: 300 }
        ]
      })
    ]);
    loadSnippetFileContent.mockImplementation(async (_lab: string, _id: string, name: string) => {
      if (name === 'startup-config') throw new Error('Output unavailable.');
      return { name, text: OUTPUT, truncated: true };
    });
    renderPanel();
    await fireEvent.click(await screen.findByTestId('snippet-run-entry'));

    expect(await screen.findByTestId('snippet-artifact-truncated')).toHaveTextContent('Showing the first 256 KiB');
    const tabs = screen.getAllByTestId('snippet-artifact-tab');
    expect(tabs).toHaveLength(2);
    expect(tabs[0]).toHaveAttribute('aria-pressed', 'true');
    await fireEvent.click(tabs[1]);
    expect(await screen.findByTestId('snippet-artifact-error')).toHaveTextContent('Output unavailable.');
    expect(tabs[1]).toHaveAttribute('aria-pressed', 'true');
    expect(tabs[0]).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByTestId('snippet-artifact-download')).toHaveAttribute(
      'href',
      `/api/labs/lab.json/snippets/runs/${ID_A}/files/startup-config`
    );
  });

  it('deletes a finished run only after confirmation, then drops it from the list', async () => {
    renderPanel();
    await waitFor(() => expect(entryIds()).toEqual([ID_C, ID_B, ID_A]));
    await fireEvent.click(entryOf(ID_A));
    await fireEvent.click(screen.getByTestId('snippet-run-delete'));

    expect(deleteDialog()).toHaveAttribute('open');
    expect(deleteDialog()).toHaveTextContent('Delete snippet run?');
    expect(deleteDialog()).toHaveTextContent('Capture running configuration · r1');
    expect(screen.getByTestId('snippet-run-delete-cancel')).toHaveFocus();

    // Cancel leaves everything alone.
    await fireEvent.click(screen.getByTestId('snippet-run-delete-cancel'));
    expect(deleteDialog()).not.toHaveAttribute('open');
    expect(deleteSnippetRun).not.toHaveBeenCalled();
    expect(entryIds()).toEqual([ID_C, ID_B, ID_A]);
    expect(screen.getByTestId('snippet-run-status')).toHaveTextContent('Succeeded');

    await fireEvent.click(screen.getByTestId('snippet-run-delete'));
    await fireEvent.click(screen.getByTestId('snippet-run-delete-confirm'));
    await waitFor(() => expect(deleteSnippetRun).toHaveBeenCalledWith(LAB, ID_A));
    await waitFor(() => expect(entryIds()).toEqual([ID_C, ID_B]));
    expect(deleteDialog()).not.toHaveAttribute('open');
    expect(screen.queryByTestId('snippet-run-status')).toBeNull();
    expect(screen.getByTestId('snippet-runs-notice')).toHaveTextContent('Snippet run deleted from the host.');
    await waitFor(() => expect(screen.getByTestId('snippet-runs-close')).toHaveFocus());
  });

  it('keeps the run and says why when the server refuses a delete', async () => {
    deleteSnippetRun.mockRejectedValue(new Error('Run is still in progress.'));
    renderPanel();
    await waitFor(() => expect(entryIds()).toEqual([ID_C, ID_B, ID_A]));
    await fireEvent.click(entryOf(ID_A));
    await fireEvent.click(screen.getByTestId('snippet-run-delete'));
    await fireEvent.click(screen.getByTestId('snippet-run-delete-confirm'));

    expect(await screen.findByTestId('snippet-run-delete-error')).toHaveTextContent('Run is still in progress.');
    expect(deleteDialog()).toHaveAttribute('open');
    expect(entryIds()).toEqual([ID_C, ID_B, ID_A]);
  });

  it('lets a running run be cancelled but not deleted', async () => {
    const running = run({ status: 'running', current_step: 2, finished_at: null });
    listSnippetRuns.mockResolvedValue([running]);
    cancelSnippetRun.mockResolvedValue({ ...running, status: 'cancelled', reason: 'cancelled', current_step: null });
    renderPanel();
    await fireEvent.click(await screen.findByTestId('snippet-run-entry'));

    expect(screen.getByTestId('snippet-run-progress')).toHaveTextContent('Step 2 of 4');
    expect(screen.getByTestId('snippet-run-times')).not.toHaveTextContent('Took');
    expect(entryOf(ID_A)).toHaveTextContent('step 2 of 4');
    const deleteButton = screen.getByTestId('snippet-run-delete');
    expect(deleteButton).toBeDisabled();
    expect(deleteButton).toHaveAttribute('title', 'Wait for the run to finish before deleting it');

    await fireEvent.click(screen.getByTestId('snippet-run-cancel'));
    await waitFor(() => expect(cancelSnippetRun).toHaveBeenCalledWith(LAB, ID_A));
    await waitFor(() => expect(screen.getByTestId('snippet-run-status')).toHaveTextContent('Cancelled'));
    expect(screen.queryByTestId('snippet-run-cancel')).toBeNull();
    expect(screen.queryByTestId('snippet-run-progress')).toBeNull();
    expect(screen.getByTestId('snippet-run-reason')).toHaveTextContent('The run was cancelled.');
    expect(screen.getByTestId('snippet-run-delete')).toBeEnabled();
    expect(entryOf(ID_A)).toHaveTextContent('Cancelled');
    expect(deleteSnippetRun).not.toHaveBeenCalled();
  });

  it('keeps a history with a running run current, and stops once nothing is running', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let current = run({ status: 'running', current_step: 1, finished_at: null });
    listSnippetRuns.mockImplementation(async () => [current]);
    const { unmount } = renderPanel();
    expect(listSnippetRuns).toHaveBeenCalledTimes(1);

    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(listSnippetRuns).toHaveBeenCalledTimes(2);

    current = run({ status: 'succeeded' });
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(listSnippetRuns).toHaveBeenCalledTimes(3);
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    // Finished: no further polling until someone refreshes.
    expect(listSnippetRuns).toHaveBeenCalledTimes(3);

    // Polling resumes for a running run, and ends when the panel goes away.
    current = run({ status: 'running', finished_at: null });
    await act(async () => { await fireEvent.click(screen.getByTestId('snippet-runs-refresh')); });
    expect(listSnippetRuns).toHaveBeenCalledTimes(4);
    unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(listSnippetRuns).toHaveBeenCalledTimes(4);
  });

  it('opens the run named by initialRunId', async () => {
    renderPanel({ nodeId: 1, nodeName: 'r1', initialRunId: ID_B });
    await waitFor(() => expect(screen.getByTestId('snippet-run-status')).toHaveTextContent('Failed'));
    expect(loadSnippetRun).not.toHaveBeenCalled();
  });

  it('loads the initial run on its own when it is outside the listed scope, and keeps it on refresh', async () => {
    loadSnippetRun.mockResolvedValue(run({ id: ID_Z, status: 'running', current_step: 3, finished_at: null }));
    renderPanel({ initialRunId: ID_Z });
    await waitFor(() => expect(screen.getByTestId('snippet-run-status')).toHaveTextContent('Running'));

    expect(loadSnippetRun).toHaveBeenCalledWith(LAB, ID_Z, expect.any(AbortSignal));
    expect(entryIds()).toEqual([ID_C, ID_B, ID_A]);
    expect(screen.getByTestId('snippet-run-progress')).toHaveTextContent('Step 3 of 4');

    // The run is not in the list, so a refresh reads it again rather than dropping it.
    loadSnippetRun.mockResolvedValue(
      run({ id: ID_Z, status: 'interrupted', reason: 'backend_restarted', current_step: null, finished_at: '2026-11-29T10:30:00Z' })
    );
    await fireEvent.click(screen.getByTestId('snippet-runs-refresh'));
    await waitFor(() => expect(screen.getByTestId('snippet-run-status')).toHaveTextContent('Interrupted'));
    expect(loadSnippetRun).toHaveBeenCalledTimes(2);
  });

  it('drops an initial run that cannot be loaded, and still shows the history', async () => {
    loadSnippetRun.mockRejectedValue(new Error('Run does not exist.'));
    renderPanel({ initialRunId: ID_Z });
    await waitFor(() => expect(entryIds()).toEqual([ID_C, ID_B, ID_A]));
    expect(screen.queryByTestId('snippet-run-status')).toBeNull();
    expect(screen.queryByTestId('snippet-runs-error')).toBeNull();
  });

  it('reports a failed load and recovers on Refresh', async () => {
    listSnippetRuns.mockRejectedValueOnce(new Error('Lab does not exist (60038).'));
    renderPanel();
    expect(await screen.findByTestId('snippet-runs-error')).toHaveTextContent('Lab does not exist (60038).');
    expect(screen.queryByTestId('snippet-runs-empty')).toBeNull();

    await waitFor(() => expect(screen.getByTestId('snippet-runs-refresh')).toBeEnabled());
    await fireEvent.click(screen.getByTestId('snippet-runs-refresh'));
    await waitFor(() => expect(entryIds()).toEqual([ID_C, ID_B, ID_A]));
    expect(screen.queryByTestId('snippet-runs-error')).toBeNull();
  });

  it('leaves the runs on screen when a later refresh fails', async () => {
    renderPanel();
    await waitFor(() => expect(entryIds()).toEqual([ID_C, ID_B, ID_A]));
    listSnippetRuns.mockRejectedValue(new Error('Unable to reach the API.'));

    await fireEvent.click(screen.getByTestId('snippet-runs-refresh'));
    expect(await screen.findByTestId('snippet-runs-error')).toHaveTextContent('Unable to reach the API.');
    expect(entryIds()).toEqual([ID_C, ID_B, ID_A]);
  });

  it('shows the loading state before the first list arrives', async () => {
    listSnippetRuns.mockReturnValue(new Promise(() => {}));
    renderPanel();
    expect(await screen.findByText('Loading snippet runs…')).toHaveAttribute('role', 'status');
    expect(screen.getByTestId('snippet-runs-refresh')).toBeDisabled();
  });

  it('closes through the Close button, Escape and a click on the backdrop', async () => {
    const first = renderPanel();
    await waitFor(() => expect(entryIds()).toEqual([ID_C, ID_B, ID_A]));
    await fireEvent.click(screen.getByTestId('snippet-runs-close'));
    expect(first.onClose).toHaveBeenCalledTimes(1);
    first.unmount();

    const second = renderPanel({ labId: '/second.json' });
    await fireEvent(screen.getByTestId('snippet-runs-panel'), new Event('cancel', { cancelable: true }));
    expect(second.onClose).toHaveBeenCalledTimes(1);
    second.unmount();

    // A press inside the panel is not a close; the same press on the backdrop is.
    const third = renderPanel({ labId: '/third.json' });
    await fireEvent(screen.getByRole('heading', { name: 'Snippet runs' }), new MouseEvent('pointerdown', { bubbles: true, button: 0 }));
    expect(third.onClose).not.toHaveBeenCalled();
    await fireEvent(screen.getByTestId('snippet-runs-panel'), new MouseEvent('pointerdown', { bubbles: true, button: 0 }));
    expect(third.onClose).toHaveBeenCalledTimes(1);
  });
});

describe('SnippetRunsPanel image matching', () => {
  it.each([
    [['image'], 'Image mismatch'],
    [['template'], 'Former template allowlist mismatch']
  ] as const)('marks the recorded mismatch %j', async (outOfScope, label) => {
    const overridden = run({ out_of_scope: [...outOfScope] });
    listSnippetRuns.mockResolvedValue([overridden, RUN_C]);
    loadSnippetRun.mockImplementation(async (_lab: string, id: string) => (id === overridden.id ? overridden : RUN_C));
    renderPanel();
    await waitFor(() => expect(entryIds()).toHaveLength(2));

    await fireEvent.click(entryOf(overridden.id));
    expect(await screen.findByTestId('snippet-run-out-of-scope')).toHaveTextContent(label);

    await fireEvent.click(entryOf(RUN_C.id));
    await waitFor(() => expect(screen.queryByTestId('snippet-run-out-of-scope')).toBeNull());
  });
});
