// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Console snippet runner (#429): the modal a built-in Telnet console opens.
 *
 * 1. it asks the server about the exact console attachment of its tab and
 *    shows readiness — waiting while the console attaches, a busy console,
 *    and every reason nothing can run — before the Run button unlocks;
 * 2. the variable form shows defaults and reports an invalid value at its
 *    field, and the resolved commands follow the values as they are edited;
 * 3. a run starts on the console session the server named, is followed to its
 *    end with a Cancel control in reach, and ends in an actionable result
 *    with a way to the saved run.
 */

import { act, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api';
import type {
  EligibleSnippets, SnippetPreview, SnippetRun, SnippetRunStep, SnippetSummary, SnippetVariable
} from '$lib/types';

const loadEligibleSnippets = vi.fn();
const previewSnippet = vi.fn();
const startSnippetRun = vi.fn();
const loadSnippetRun = vi.fn();
const cancelSnippetRun = vi.fn();

vi.mock('$lib/services/consoleSnippets', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/consoleSnippets')>();
  return {
    ...actual,
    // Only the network calls are doubled; validation and presentation text
    // stay real so the dialog is tested against the shared contract.
    loadEligibleSnippets: (...args: unknown[]) => loadEligibleSnippets(...args),
    previewSnippet: (...args: unknown[]) => previewSnippet(...args),
    startSnippetRun: (...args: unknown[]) => startSnippetRun(...args),
    loadSnippetRun: (...args: unknown[]) => loadSnippetRun(...args),
    cancelSnippetRun: (...args: unknown[]) => cancelSnippetRun(...args)
  };
});

import SnippetRunner from '$lib/components/canvas/SnippetRunner.svelte';

const ATTACHMENT = '0123456789abcdef0123456789abcdef';
const LAB = 'folder/lab.json';

const PLAN: SnippetRunStep[] = [
  { index: 0, kind: 'command', command: 'end', seconds: null, capture: null, when_mode: 'config' },
  { index: 1, kind: 'command', command: 'terminal length 0', seconds: null, capture: null, when_mode: null },
  { index: 2, kind: 'command', command: 'show running-config', seconds: null, capture: 'running-config', when_mode: null }
];

function variable(overrides: Partial<SnippetVariable> = {}): SnippetVariable {
  return {
    name: 'interface', type: 'string', description: null, default: null, required: true,
    min: null, max: null, min_length: null, max_length: null, pattern: null, ...overrides
  };
}

function summary(overrides: Partial<SnippetSummary> = {}): SnippetSummary {
  return {
    id: 'ios-running-config', name: 'Capture running configuration', description: null, revision: 'rev1',
    console: 'primary', images: null, captures: ['running-config'], variables: [],
    limits: { step_timeout: 30, run_timeout: 120, max_output_bytes: 1048576, settle_seconds: 0.5 }, ...overrides
  };
}

function eligible(overrides: Partial<EligibleSnippets> = {}): EligibleSnippets {
  return {
    enabled: true, running: true, console_type: 'telnet', console_session: 'sess-1', console_attached: true,
    console_busy: false, runtime_generation: 'gen-1', reason: null, snippets: [summary()], ...overrides
  };
}

function run(overrides: Partial<SnippetRun> = {}): SnippetRun {
  return {
    id: 'run1', lab_id: 'lab', node_id: 1, node_name: 'router-1', actor: 'admin',
    snippet_id: 'ios-running-config', snippet_name: 'Capture running configuration', snippet_revision: 'rev1',
    console: 'primary', status: 'running', reason: null, message: null,
    started_at: '2026-11-29T10:00:00Z', finished_at: null, current_step: 1, step_count: 3, plan: PLAN,
    sent: [], variables: {}, artifacts: [], pending_capture: null, unresolved_settings: [], ...overrides
  };
}

const done = (index: number) => ({ index, status: 'done' as const });

function preview(overrides: Partial<SnippetPreview> = {}): SnippetPreview {
  return { id: 'ios-running-config', revision: 'rev1', steps: PLAN.slice(1), restore: ['terminal length 24'], ...overrides };
}

function renderRunner(props: Record<string, unknown> = {}) {
  const onClose = vi.fn();
  const onViewRun = vi.fn();
  const view = render(SnippetRunner, {
    props: { labId: LAB, labName: 'Sample Lab', nodeId: 1, nodeName: 'router-1', consoleRole: 'primary', attachment: ATTACHMENT, onClose, onViewRun, ...props }
  });
  return { onClose, onViewRun, ...view };
}

function startButton(): HTMLButtonElement {
  return screen.getByTestId('snippet-runner-start') as HTMLButtonElement;
}

function status(): HTMLElement {
  return screen.getByTestId('snippet-runner-status');
}

async function reachStatus(tone: 'ready' | 'waiting' | 'busy' | 'blocked'): Promise<HTMLElement> {
  await waitFor(() => expect(status()).toHaveAttribute('data-tone', tone));
  return status();
}

async function fireCancelKey() {
  await act(async () => {
    screen.getByTestId('snippet-runner').dispatchEvent(new Event('cancel', { cancelable: true }));
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  // Defaults every test may override; resetAllMocks leaves them untouched otherwise.
  loadEligibleSnippets.mockResolvedValue(eligible());
  previewSnippet.mockResolvedValue(preview());
});

afterEach(() => {
  vi.useRealTimers();
});

describe('SnippetRunner readiness', () => {
  it('asks about the exact console attachment and names the console it runs on', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible());
    renderRunner();

    expect(await reachStatus('ready')).toHaveTextContent('Console attached and ready.');
    expect(loadEligibleSnippets).toHaveBeenCalledTimes(1);
    expect(loadEligibleSnippets).toHaveBeenCalledWith(LAB, 1, 'primary', {
      signal: expect.any(AbortSignal),
      attachment: ATTACHMENT
    });
    expect(screen.getByTestId('snippet-runner')).toHaveTextContent('Sample Lab · router-1 · primary console');
  });

  it('labels a secondary console and asks about that role', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible());
    renderRunner({ consoleRole: 'second' });

    await reachStatus('ready');
    expect(screen.getByTestId('snippet-runner')).toHaveTextContent('router-1 · 2nd console');
    expect(loadEligibleSnippets.mock.calls[0][2]).toBe('second');
  });

  it('waits for the console to attach and keeps checking by itself', async () => {
    loadEligibleSnippets
      .mockResolvedValueOnce(eligible({ console_attached: false, console_session: null }))
      .mockResolvedValue(eligible());
    renderRunner();

    const waiting = await reachStatus('waiting');
    expect(waiting).toHaveTextContent('Waiting for the console to attach…');
    expect(waiting).toHaveTextContent('Keep the built-in console open.');
    // The console may be chosen and previewed meanwhile, but nothing is sent.
    expect(screen.getByTestId('snippet-select')).toBeInTheDocument();
    expect(startButton()).toBeDisabled();

    await vi.advanceTimersByTimeAsync(1000);

    expect(await reachStatus('ready')).toHaveTextContent('Console attached and ready.');
    expect(loadEligibleSnippets).toHaveBeenCalledTimes(2);
    expect(startButton()).toBeEnabled();
  });

  it('stops waiting after a while and offers a manual check', async () => {
    const waiting = eligible({ console_attached: false, console_session: null });
    loadEligibleSnippets.mockResolvedValue(waiting);
    renderRunner();

    await reachStatus('waiting');
    expect(screen.queryByTestId('snippet-runner-check')).toBeNull();

    await vi.advanceTimersByTimeAsync(21_000);

    expect(status()).toHaveTextContent('The console has not attached yet.');
    expect(status()).toHaveTextContent('Open the built-in console for this node first.');
    const checks = loadEligibleSnippets.mock.calls.length;
    expect(checks).toBe(21);
    // Automatic checks are over; a click starts them again.
    await vi.advanceTimersByTimeAsync(5000);
    expect(loadEligibleSnippets.mock.calls.length).toBe(checks);

    await fireEvent.click(screen.getByTestId('snippet-runner-check'));
    await waitFor(() => expect(loadEligibleSnippets.mock.calls.length).toBe(checks + 1));
  });

  it('shows a busy console as actionable and keeps Run locked', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible({ console_busy: true }));
    renderRunner();

    const busy = await reachStatus('busy');
    expect(busy).toHaveTextContent('Another snippet is already running on this console.');
    expect(busy).toHaveTextContent('This dialog checks again by itself.');
    expect(startButton()).toBeDisabled();
  });

  it.each([
    ['no_snippets', { reason: 'no_snippets' as const, snippets: [] }, 'The library has no snippets for this console.'],
    ['feature_disabled', { enabled: false, reason: 'feature_disabled' as const, snippets: [] }, 'Console snippets are disabled on this instance.'],
    ['node_stopped', { running: false, reason: 'node_stopped' as const, snippets: [] }, 'Start the node before running a snippet.'],
    ['console_not_telnet', { console_type: 'vnc', reason: 'console_not_telnet' as const, snippets: [] }, 'This console is not a text (telnet) console.']
  ])('says why nothing can run: %s', async (_name, overrides, text) => {
    loadEligibleSnippets.mockResolvedValue(eligible(overrides));
    renderRunner();

    expect(await reachStatus('blocked')).toHaveTextContent(text);
    expect(screen.queryByTestId('snippet-select')).toBeNull();
    // Nothing can be run here: the only way out is Close.
    expect(screen.queryByTestId('snippet-runner-start')).toBeNull();
    await fireEvent.click(screen.getByTestId('snippet-runner-dismiss'));
    // Nothing can change by itself here: no automatic checks.
    await vi.advanceTimersByTimeAsync(5000);
    expect(loadEligibleSnippets).toHaveBeenCalledTimes(1);
  });

  it('offers several snippets without picking one, and one snippet without asking', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible({ snippets: [summary(), summary({ id: 'startup-config', name: 'Capture startup configuration' })] }));
    const first = renderRunner();
    await reachStatus('ready');
    expect(screen.getByTestId('snippet-select')).toHaveValue('');
    expect(startButton()).toBeDisabled();
    expect(screen.getByTestId('snippet-select').querySelectorAll('option')).toHaveLength(3);
    first.unmount();

    loadEligibleSnippets.mockResolvedValue(eligible());
    renderRunner();
    await reachStatus('ready');
    expect(screen.getByTestId('snippet-select')).toHaveValue('ios-running-config');
    expect(startButton()).toBeEnabled();
  });

  it('recovers from a failed check with Try again', async () => {
    loadEligibleSnippets
      .mockRejectedValueOnce(new Error('Unable to reach the API.'))
      .mockResolvedValue(eligible());
    renderRunner();

    expect(await screen.findByTestId('snippet-runner-error')).toHaveTextContent('Unable to reach the API.');
    expect(screen.queryByTestId('snippet-runner-start')).toBeNull();

    await fireEvent.click(screen.getByTestId('snippet-runner-retry'));

    expect(await reachStatus('ready')).toBeInTheDocument();
  });
});

describe('SnippetRunner variables and preview', () => {
  const WITH_VARIABLES = summary({
    variables: [
      variable({ name: 'interface', default: 'GigabitEthernet0/0', required: false, description: 'Interface name' }),
      variable({ name: 'count', type: 'integer', default: 5, required: false, min: 1, max: 10 })
    ],
    captures: ['interface-config']
  });

  beforeEach(() => {
    loadEligibleSnippets.mockResolvedValue(eligible({ snippets: [WITH_VARIABLES] }));
    previewSnippet.mockImplementation(async (_lab: string, _node: number, _id: string, body: { variables: Record<string, unknown> }) =>
      preview({ steps: [{ index: 0, kind: 'command', command: `show running-config interface ${body.variables.interface}`, seconds: null, capture: 'interface-config', when_mode: null }] })
    );
  });

  it('shows defaults, constraints and the resolved commands', async () => {
    renderRunner();
    await reachStatus('ready');

    const iface = screen.getByTestId('snippet-variable-interface') as HTMLInputElement;
    const count = screen.getByTestId('snippet-variable-count') as HTMLInputElement;
    expect(iface.value).toBe('GigabitEthernet0/0');
    expect(screen.getByTestId('snippet-variable-interface-help')).toHaveTextContent('Interface name');
    expect(count.value).toBe('5');
    expect(count.closest('div')).toHaveTextContent('whole number, 1 to 10');
    expect(count).toHaveAttribute('inputmode', 'numeric');
    expect(screen.getByTestId('snippet-summary')).toHaveTextContent('interface-config');

    const steps = await screen.findByTestId('snippet-preview-steps');
    expect(steps).toHaveTextContent('show running-config interface GigabitEthernet0/0');
    expect(steps).toHaveTextContent('interface-config');
    expect(screen.getByTestId('snippet-runner')).toHaveTextContent('terminal length 24');
    expect(previewSnippet).toHaveBeenCalledWith(LAB, 1, 'ios-running-config', {
      variables: { interface: 'GigabitEthernet0/0', count: 5 }, revision: 'rev1', console: 'primary'
    }, expect.any(AbortSignal));
    expect(startButton()).toBeEnabled();
  });

  it('reports an invalid value at its field and never starts with it', async () => {
    renderRunner();
    await reachStatus('ready');
    await screen.findByTestId('snippet-preview-steps');

    const count = screen.getByTestId('snippet-variable-count');
    await fireEvent.input(count, { target: { value: 'abc' } });

    expect(screen.getByTestId('snippet-variable-count-help')).toHaveTextContent('Enter a whole number.');
    expect(count).toHaveAttribute('aria-invalid', 'true');
    // The typed text is wrong: its default is not quietly used instead.
    expect(startButton()).toBeDisabled();
    expect(screen.queryByTestId('snippet-preview-steps')).toBeNull();

    await fireEvent.input(count, { target: { value: '11' } });
    expect(screen.getByTestId('snippet-variable-count-help')).toHaveTextContent('Must be at most 10.');

    await fireEvent.input(count, { target: { value: '7' } });
    expect(count).toHaveAttribute('aria-invalid', 'false');
    expect(startButton()).toBeEnabled();
    await waitFor(() => expect(previewSnippet).toHaveBeenLastCalledWith(LAB, 1, 'ios-running-config', {
      variables: { interface: 'GigabitEthernet0/0', count: 7 }, revision: 'rev1', console: 'primary'
    }, expect.any(AbortSignal)));
    await waitFor(() => expect(screen.getByTestId('snippet-preview-steps')).toHaveTextContent('GigabitEthernet0/0'));
  });

  it('keeps Run locked while a required variable is empty, Enter included', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible({ snippets: [summary({ variables: [variable()] })] }));
    renderRunner();
    await reachStatus('ready');

    expect(screen.getByTestId('snippet-variable-interface-help')).toHaveTextContent('Enter a value for interface.');
    expect(startButton()).toBeDisabled();
    await fireEvent.submit(screen.getByTestId('snippet-runner').querySelector('form') as HTMLFormElement);
    expect(startSnippetRun).not.toHaveBeenCalled();
  });

  it('marks the field the server blames on a preview refusal', async () => {
    previewSnippet.mockRejectedValue(new ApiError('interface has a problem.', { statusCode: 400, reason: 'invalid_variables', field: 'interface' }));
    renderRunner();
    await reachStatus('ready');

    expect(await screen.findByTestId('snippet-preview-error')).toHaveTextContent('interface has a problem.');
    expect(screen.getByTestId('snippet-variable-interface')).toHaveAttribute('aria-invalid', 'true');
  });
});

describe('SnippetRunner run', () => {
  const START_BODY = { variables: {}, revision: 'rev1', console: 'primary', console_session: 'sess-1', runtime_generation: 'gen-1' };

  it('starts on the console session the server named and follows the run to success', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible());
    startSnippetRun.mockResolvedValue(run());
    loadSnippetRun.mockResolvedValue(run({
      status: 'succeeded', finished_at: '2026-11-29T10:00:05Z', current_step: null,
      sent: [done(0), done(1), done(2)], variables: {},
      artifacts: [{ name: 'running-config', filename: 'running-config.txt', size: 2048 }]
    }));
    renderRunner();
    await reachStatus('ready');
    await screen.findByTestId('snippet-preview-steps');

    await fireEvent.click(startButton());

    const panel = await screen.findByTestId('snippet-runner-panel');
    expect(startSnippetRun).toHaveBeenCalledWith(LAB, 1, 'ios-running-config', START_BODY);
    expect(panel).toHaveTextContent('Step 1 of 3');
    expect(screen.getByTestId('snippet-runner-steps').querySelectorAll('[data-state="pending"]')).toHaveLength(2);

    await vi.advanceTimersByTimeAsync(1000);

    await waitFor(() => expect(panel).toHaveTextContent('Succeeded'));
    expect(screen.getByTestId('snippet-runner-steps').querySelectorAll('[data-state="done"]')).toHaveLength(3);
    const artifact = screen.getByTestId('snippet-runner-artifact');
    expect(artifact).toHaveAttribute('href', `/api/labs/folder/lab.json/snippets/runs/run1/files/running-config`);
    expect(artifact).toHaveAttribute('download', 'running-config.txt');
    expect(artifact).toHaveTextContent('running-config.txt');
    expect(panel).toHaveTextContent('2.0 KiB');
    expect(loadSnippetRun).toHaveBeenCalledWith(LAB, 'run1', expect.any(AbortSignal));
  });

  it('hands the saved run to the history and closes', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible());
    startSnippetRun.mockResolvedValue(run({ status: 'succeeded', finished_at: '2026-11-29T10:00:05Z', current_step: null, sent: [done(0)] }));
    const { onViewRun, onClose } = renderRunner();
    await reachStatus('ready');
    await fireEvent.click(startButton());
    await screen.findByText('Succeeded');

    await fireEvent.click(screen.getByTestId('snippet-runner-view'));
    expect(onViewRun).toHaveBeenCalledWith('run1');

    await fireEvent.click(screen.getByTestId('snippet-runner-done'));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('stays open while the run is going and cancels on request', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible());
    startSnippetRun.mockResolvedValue(run({ current_step: 2, sent: [done(0)] }));
    cancelSnippetRun.mockResolvedValue(run({
      status: 'cancelled', reason: 'cancelled', message: null, current_step: null, finished_at: '2026-11-29T10:00:03Z', sent: [done(0)]
    }));
    const { onClose } = renderRunner();
    await reachStatus('ready');
    await fireEvent.click(startButton());
    await screen.findByTestId('snippet-runner-panel');

    expect(screen.getByTestId('snippet-runner-close')).toBeDisabled();
    expect(screen.getByTestId('snippet-runner-close')).toHaveAttribute('title', 'Cancel the run before closing');
    await fireCancelKey();
    expect(onClose).not.toHaveBeenCalled();

    await fireEvent.click(screen.getByTestId('snippet-runner-cancel'));

    await waitFor(() => expect(screen.getByTestId('snippet-runner-panel')).toHaveTextContent('Cancelled'));
    expect(cancelSnippetRun).toHaveBeenCalledWith(LAB, 'run1');
    expect(screen.getByTestId('snippet-runner-reason')).toHaveTextContent('The run was cancelled.');
    expect(screen.getByTestId('snippet-runner-steps').querySelectorAll('[data-state="pending"]')).toHaveLength(2);
    expect(screen.getByTestId('snippet-runner-close')).toBeEnabled();
    expect(screen.queryByTestId('snippet-runner-cancel')).toBeNull();
  });

  it('reports a cancellation that failed and keeps the run in view', async () => {
    startSnippetRun.mockResolvedValue(run());
    cancelSnippetRun.mockRejectedValue(new Error('Run is already finished.'));
    renderRunner();
    await reachStatus('ready');
    await fireEvent.click(startButton());
    await screen.findByTestId('snippet-runner-panel');

    await fireEvent.click(screen.getByTestId('snippet-runner-cancel'));

    await waitFor(() => expect(screen.getByTestId('snippet-runner')).toHaveTextContent('Run is already finished.'));
    expect(screen.getByTestId('snippet-runner-panel')).toHaveTextContent('Step 1 of 3');
    expect(screen.getByTestId('snippet-runner-cancel')).toBeEnabled();
  });

  it('ends a failure with the reason, the unrestored setting and the step that failed', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible());
    startSnippetRun.mockResolvedValue(run({ variables: { interface: 'Gi0/1' } }));
    loadSnippetRun.mockResolvedValue(run({
      status: 'failed', reason: 'login_required', message: null, current_step: null,
      sent: [{ index: 0, status: 'done' }, { index: 1, status: 'failed' }],
      variables: { interface: 'Gi0/1' }, unresolved_settings: ['terminal length']
    }));
    renderRunner();
    await reachStatus('ready');
    await fireEvent.click(startButton());

    const panel = await screen.findByTestId('snippet-runner-panel');
    expect(panel).toHaveTextContent('interface');
    expect(panel).toHaveTextContent('Gi0/1');
    await vi.advanceTimersByTimeAsync(1000);

    await waitFor(() => expect(panel).toHaveTextContent('Failed'));
    expect(screen.getByTestId('snippet-runner-reason')).toHaveAttribute('role', 'alert');
    expect(screen.getByTestId('snippet-runner-reason')).toHaveTextContent('The console is waiting at a login prompt. Sign in on the console, then run the snippet again.');
    expect(screen.getByTestId('snippet-runner-unrestored')).toHaveTextContent('Could not restore: terminal length');
    const steps = [...screen.getByTestId('snippet-runner-steps').querySelectorAll('[data-state]')];
    expect(steps.map((step) => step.getAttribute('data-state'))).toEqual(['done', 'failed', 'pending']);
    expect(screen.queryByTestId('snippet-runner-artifact')).toBeNull();
  });

  it('marks a capture that was in progress and lists what was saved', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible());
    startSnippetRun.mockResolvedValue(run({ status: 'failed', reason: 'output_limit', message: null, current_step: null, sent: [done(0), done(1)], pending_capture: 'running-config' }));
    renderRunner();
    await reachStatus('ready');
    await fireEvent.click(startButton());

    const panel = await screen.findByTestId('snippet-runner-panel');
    expect(screen.getByTestId('snippet-runner-pending')).toHaveTextContent('running-config was still being captured when the run ended, so it was not saved.');
    expect(panel).toHaveTextContent('The response exceeded the output limit.');
  });

  it('keeps checking after a few failed status reads, then asks for a click', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible());
    startSnippetRun.mockResolvedValue(run());
    loadSnippetRun.mockRejectedValue(new Error('Unable to reach the API.'));
    renderRunner();
    await reachStatus('ready');
    await fireEvent.click(startButton());
    await screen.findByTestId('snippet-runner-panel');

    // 1s, then 2s apart, four retries before the dialog gives up.
    await vi.advanceTimersByTimeAsync(10_000);

    await waitFor(() => expect(screen.getByTestId('snippet-runner-panel')).toHaveTextContent('Unable to reach the API.'));
    expect(loadSnippetRun).toHaveBeenCalledTimes(5);

    loadSnippetRun.mockResolvedValue(run({ status: 'interrupted', reason: 'backend_restarted', message: null, current_step: null }));
    await fireEvent.click(screen.getByTestId('snippet-runner-poll-retry'));

    await waitFor(() => expect(screen.getByTestId('snippet-runner-panel')).toHaveTextContent('Interrupted'));
    expect(screen.getByTestId('snippet-runner-reason')).toHaveTextContent('The backend restarted during the run.');
  });

  it('takes a refusal from the server and rechecks the console', async () => {
    // The console was free when the dialog checked; another window started a
    // run first, and the server has the last word.
    loadEligibleSnippets
      .mockResolvedValueOnce(eligible())
      .mockResolvedValue(eligible({ console_busy: true }));
    startSnippetRun.mockRejectedValue(new ApiError('Console session is busy.', { statusCode: 409, reason: 'console_busy' }));
    renderRunner();
    await reachStatus('ready');

    await fireEvent.click(startButton());

    expect(await screen.findByTestId('snippet-runner-alert')).toHaveTextContent('Console session is busy.');
    expect(screen.queryByTestId('snippet-runner-panel')).toBeNull();
    // A refusal is a fresh signal: the console is read again, from the top.
    await waitFor(() => expect(status()).toHaveAttribute('data-tone', 'busy'));
    expect(loadEligibleSnippets).toHaveBeenCalledTimes(2);
    expect(startButton()).toBeDisabled();
  });

  it('keeps Run locked when the server named no runtime generation', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible({ runtime_generation: null }));
    startSnippetRun.mockResolvedValue(run());
    renderRunner();
    await reachStatus('waiting');

    expect(startButton()).toBeDisabled();
    await fireEvent.submit(screen.getByTestId('snippet-runner').querySelector('form') as HTMLFormElement);

    await vi.advanceTimersByTimeAsync(0);
    expect(startSnippetRun).not.toHaveBeenCalled();
  });

  it('shows the standard text for a stale definition and reads the new revision', async () => {
    loadEligibleSnippets
      .mockResolvedValueOnce(eligible())
      .mockResolvedValue(eligible({ snippets: [summary({ revision: 'rev2' })] }));
    previewSnippet.mockResolvedValue(preview());
    startSnippetRun
      .mockRejectedValueOnce(new ApiError('Stale revision.', { statusCode: 409, reason: 'stale_revision' }))
      .mockResolvedValue(run({ snippet_revision: 'rev2' }));
    loadSnippetRun.mockResolvedValue(run({ status: 'succeeded', snippet_revision: 'rev2', current_step: null, finished_at: '2026-11-29T10:00:05Z', sent: [done(0)] }));
    renderRunner();
    await reachStatus('ready');
    await screen.findByTestId('snippet-preview-steps');

    await fireEvent.click(startButton());

    expect(await screen.findByTestId('snippet-runner-alert')).toHaveTextContent('The snippet definition changed. Refresh the preview, then start again.');
    await waitFor(() => expect(loadEligibleSnippets).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(previewSnippet).toHaveBeenLastCalledWith(LAB, 1, 'ios-running-config', expect.objectContaining({ revision: 'rev2' }), expect.any(AbortSignal)));

    await fireEvent.click(startButton());

    await screen.findByTestId('snippet-runner-panel');
    expect(startSnippetRun).toHaveBeenLastCalledWith(LAB, 1, 'ios-running-config', { ...START_BODY, revision: 'rev2' });
  });
});

describe('SnippetRunner image matching', () => {
  const MISMATCHED = summary({
    id: 'csr-config', name: 'CSR configuration', images: ['csr1000v*'], out_of_scope: ['image']
  });
  const START_BODY = { variables: {}, revision: 'rev1', console: 'primary', console_session: 'sess-1', runtime_generation: 'gen-1' };

  const select = () => screen.getByTestId('snippet-select') as HTMLSelectElement;
  const choose = (id: string) => fireEvent.change(select(), { target: { value: id } });

  it('lists matching and other snippets together and selects the single match', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible({ snippets: [MISMATCHED, summary({ out_of_scope: [] })] }));
    renderRunner();
    await reachStatus('ready');

    const groups = [...select().querySelectorAll('optgroup')];
    expect(groups.map(({ label }) => label)).toEqual(['Matches this node’s image', 'Other snippets']);
    expect(groups.map((group) => group.querySelector('option')?.textContent?.trim()))
      .toEqual(['Capture running configuration', 'CSR configuration']);
    expect(select()).toHaveValue('ios-running-config');
    expect(screen.queryByTestId('snippet-image-mismatch')).toBeNull();
    expect(loadEligibleSnippets).toHaveBeenCalledTimes(1);
  });

  it('gives a brief image hint and previews and runs a manually chosen mismatch', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible({ snippets: [MISMATCHED] }));
    previewSnippet.mockResolvedValue(preview({ id: 'csr-config', out_of_scope: ['image'] }));
    startSnippetRun.mockResolvedValue(run({
      snippet_id: 'csr-config', status: 'succeeded', current_step: null, out_of_scope: ['image'],
      finished_at: '2026-11-29T10:00:05Z', sent: [done(0)]
    }));
    renderRunner();
    await reachStatus('ready');

    expect(select()).toHaveValue('');
    expect(startButton()).toBeDisabled();
    expect(previewSnippet).not.toHaveBeenCalled();

    await choose('csr-config');
    const hint = screen.getByTestId('snippet-image-mismatch');
    expect(hint).toHaveTextContent('This node’s image name doesn’t match the snippet’s image filters. Verify the commands before running the snippet.');
    expect(select()).toHaveAccessibleDescription(hint.textContent?.trim());
    await screen.findByTestId('snippet-preview-steps');
    expect(previewSnippet).toHaveBeenCalledWith(LAB, 1, 'csr-config', {
      variables: {}, revision: 'rev1', console: 'primary'
    }, expect.any(AbortSignal));

    await fireEvent.click(startButton());
    await screen.findByTestId('snippet-runner-panel');
    expect(startSnippetRun).toHaveBeenCalledWith(LAB, 1, 'csr-config', START_BODY);
    expect(screen.getByTestId('snippet-runner-out-of-scope')).toHaveTextContent('Image mismatch');
  });

  it('requires the current command preview before running a mismatch', async () => {
    const mismatch = { ...MISMATCHED, variables: [variable({ default: 'Gi0/0' })] };
    loadEligibleSnippets.mockResolvedValue(eligible({ snippets: [mismatch] }));
    let resolveOld!: (result: SnippetPreview) => void;
    previewSnippet.mockReturnValueOnce(new Promise((resolve) => (resolveOld = resolve)));
    previewSnippet.mockRejectedValueOnce(new Error('Preview unavailable'));
    previewSnippet.mockResolvedValue(preview({ id: mismatch.id }));
    renderRunner({ initialSnippetId: mismatch.id });
    await waitFor(() => expect(previewSnippet).toHaveBeenCalledTimes(1));
    expect(startButton()).toBeDisabled();

    await fireEvent.input(screen.getByTestId('snippet-variable-interface'), { target: { value: 'Gi0/1' } });
    await act(async () => resolveOld(preview({ id: mismatch.id })));
    expect(previewSnippet.mock.calls[0][4].aborted).toBe(true);
    expect(startButton()).toBeDisabled();
    expect(await screen.findByTestId('snippet-preview-error')).toHaveTextContent('Preview unavailable');
    expect(startButton()).toBeDisabled();

    await fireEvent.click(screen.getByTestId('snippet-preview-retry'));
    await screen.findByTestId('snippet-preview-steps');
    expect(previewSnippet.mock.calls.at(-1)?.[3].variables).toEqual({ interface: 'Gi0/1' });
    expect(startButton()).toBeEnabled();
  });

  it('honors an explicit lab picker choice even when this node does not match', async () => {
    loadEligibleSnippets.mockResolvedValue(eligible({ snippets: [summary(), MISMATCHED] }));
    renderRunner({ initialSnippetId: 'csr-config' });
    await reachStatus('ready');

    expect(select()).toHaveValue('csr-config');
    expect(screen.getByTestId('snippet-image-mismatch')).toBeInTheDocument();
    await waitFor(() => expect(previewSnippet).toHaveBeenCalledWith(
      LAB, 1, 'csr-config', expect.objectContaining({ console: 'primary' }), expect.any(AbortSignal)
    ));
  });

  it('replaces a pending preview when the selected definition is revised', async () => {
    loadEligibleSnippets.mockResolvedValueOnce(eligible())
      .mockResolvedValue(eligible({ snippets: [summary({ revision: 'rev2' })] }));
    let resolveFirst!: (result: SnippetPreview) => void;
    previewSnippet.mockReturnValueOnce(new Promise((resolve) => (resolveFirst = resolve)));
    previewSnippet.mockResolvedValue(preview({
      revision: 'rev2', steps: [{ ...PLAN[2], command: 'show clock' }]
    }));
    renderRunner();
    await waitFor(() => expect(previewSnippet).toHaveBeenCalledTimes(1));
    const firstSignal = previewSnippet.mock.calls[0][4] as AbortSignal;

    await fireEvent.click(screen.getByTestId('snippet-runner-refresh'));
    const commands = await screen.findByTestId('snippet-preview-steps');
    expect(commands).toHaveTextContent('show clock');
    expect(firstSignal.aborted).toBe(true);

    await act(async () => resolveFirst(preview()));
    expect(commands).toHaveTextContent('show clock');
  });

  it('requires a new choice when the requested lab snippet is unavailable', async () => {
    renderRunner({ initialSnippetId: 'deleted-or-other-console' });
    await reachStatus('ready');

    expect(select()).toHaveValue('');
    expect(startButton()).toBeDisabled();
    expect(previewSnippet).not.toHaveBeenCalled();
  });
});
