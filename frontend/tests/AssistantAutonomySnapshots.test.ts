// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Autonomous mode of the lab assistant (#563), console snapshots:
 *
 * 1. the opt-in dialog explains snapshots only when console configuration is on;
 * 2. the summary shows each node's diff collapsed, as +/− text, with the
 *    truncated, no-snapshot and redaction notes, and the checkpoint file left on
 *    the device;
 * 3. Restore asks the server for a restore plan, which shows as an approval card
 *    that needs a second confirmation before it is applied;
 * 4. Refresh diffs calls the server and shows its answer.
 */

import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api';
import AssistantApprovalCard from '$lib/components/labs/AssistantApprovalCard.svelte';
import AutonomySummaryPanel from '$lib/components/labs/AutonomySummaryPanel.svelte';
import LabAssistant from '$lib/components/labs/LabAssistant.svelte';
import {
  CHECKPOINT_FILE, GRANT_ID, LAB, RESTORE_PLAN_ID, RESTORE_STARTUP_NOTE, autonomyStatus, autonomySummary, consoleRestorePlan, grant, summaryNode
} from './labAssistantFixtures';

const loadLabAssistantStatus = vi.fn();
const subscribeAssistantTurn = vi.fn();
const createAutonomyGrant = vi.fn();
const loadAutonomyGrant = vi.fn();
const loadAutonomySummary = vi.fn();
const refreshAutonomySummary = vi.fn();
const requestNodeRestore = vi.fn();
const applyAssistantPlan = vi.fn();

vi.mock('$lib/services/labAssistant', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/labAssistant')>();
  return {
    ...actual,
    loadLabAssistantStatus: (...args: unknown[]) => loadLabAssistantStatus(...args),
    subscribeAssistantTurn: (...args: unknown[]) => subscribeAssistantTurn(...args),
    createAutonomyGrant: (...args: unknown[]) => createAutonomyGrant(...args),
    loadAutonomyGrant: (...args: unknown[]) => loadAutonomyGrant(...args),
    loadAutonomySummary: (...args: unknown[]) => loadAutonomySummary(...args),
    refreshAutonomySummary: (...args: unknown[]) => refreshAutonomySummary(...args),
    requestNodeRestore: (...args: unknown[]) => requestNodeRestore(...args),
    applyAssistantPlan: (...args: unknown[]) => applyAssistantPlan(...args)
  };
});

const pastConfirmGuard = () => new Promise((resolve) => setTimeout(resolve, 450));

function withNodes(...nodes: ReturnType<typeof summaryNode>[]) {
  return autonomySummary({ nodes, counts: { plans_applied: 2, lines_used: 2, fallbacks: 0 } });
}

beforeEach(() => {
  vi.resetAllMocks();
  window.sessionStorage.clear();
  loadLabAssistantStatus.mockResolvedValue(autonomyStatus({ console_config: true }));
  subscribeAssistantTurn.mockReturnValue(() => {});
  createAutonomyGrant.mockResolvedValue({ grant: grant({ console_config: true }), conversation_id: 'c'.repeat(32) });
  loadAutonomyGrant.mockResolvedValue(grant({ console_config: true }));
  loadAutonomySummary.mockResolvedValue(withNodes(summaryNode()));
});

describe('the opt-in dialog', () => {
  async function openDialog() {
    render(LabAssistant, { props: { labId: LAB, labName: 'Existing lab' } });
    await screen.findByTestId('assistant-provider');
    await fireEvent.click(screen.getByTestId('assistant-mode-autonomous'));
    return screen.findByTestId('autonomy-dialog');
  }

  it('explains snapshots and checkpoint files when console configuration is on', async () => {
    await openDialog();
    const console = screen.getByTestId('autonomy-dialog-console');
    expect(console).toHaveTextContent('checkpoint file on the device');
    expect(console).toHaveTextContent('If that snapshot fails, the change waits for you');
    expect(screen.getByTestId('autonomy-dialog-asks')).not.toHaveTextContent('console configuration');
  });

  it('says console configuration still asks when it is off, and explains no snapshots', async () => {
    loadLabAssistantStatus.mockResolvedValue(autonomyStatus({ console_config: false }));
    await openDialog();
    expect(screen.queryByTestId('autonomy-dialog-console')).toBeNull();
    expect(screen.getByTestId('autonomy-dialog-asks')).toHaveTextContent('console configuration');
  });
});

describe('the summary of each node', () => {
  it('shows the diff collapsed, then as +/− lines that scroll sideways', async () => {
    render(AutonomySummaryPanel, { props: { summary: withNodes(summaryNode({ saved_during_run: true })) } });
    const toggle = screen.getByTestId('autonomy-diff-toggle');
    expect(toggle).toHaveTextContent('Show changes (+2 −1)');
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByTestId('autonomy-diff')).toBeNull();

    await fireEvent.click(toggle);

    const diff = screen.getByTestId('autonomy-diff');
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(diff.className).toContain('overflow-auto');
    const added = diff.querySelectorAll('[data-kind="add"]');
    const removed = diff.querySelectorAll('[data-kind="remove"]');
    expect(Array.from(added).map((line) => line.textContent)).toEqual([
      '+interface Loopback9', '+ ip address 10.9.9.9 255.255.255.255'
    ]);
    expect(Array.from(removed).map((line) => line.textContent)).toEqual(['-description old']);
    expect(screen.queryByTestId('autonomy-diff-truncated')).toBeNull();
    expect(screen.getByTestId('autonomy-summary-secret-note')).toHaveTextContent('a change to a password or key alone does not show');
    expect(screen.getByTestId('autonomy-node-checkpoint')).toHaveTextContent(CHECKPOINT_FILE);
    expect(screen.getByTestId('autonomy-node-saved')).toHaveTextContent('saved to the startup configuration');
  });

  it('says when a diff was cut, and when nothing differs', async () => {
    const long = summaryNode({ diff: { ...summaryNode().diff, truncated: true } });
    const same = summaryNode({
      node_id: 2, name: 'R2', diff: { ...summaryNode().diff, unified: '', added: 0, removed: 0 }
    });
    render(AutonomySummaryPanel, { props: { summary: withNodes(long, same) } });
    const [first] = screen.getAllByTestId('autonomy-diff-toggle');
    await fireEvent.click(first);
    expect(screen.getByTestId('autonomy-diff-truncated')).toHaveTextContent('only its start is shown');
    expect(screen.getByTestId('autonomy-diff-same')).toHaveTextContent('Same as the snapshot.');
  });

  it.each([
    [summaryNode({ snapshot: 'none', reason: 'no_snapshot_in_profile', checkpoint: false, checkpoint_file: null,
      diff: { ...summaryNode().diff, status: 'unavailable', reason: 'no_snapshot' }, restore: { available: false, reason: 'no_snapshot' } }),
     'No snapshot: this console profile cannot export.'],
    [summaryNode({ snapshot: 'failed', reason: 'checkpoint_failed', checkpoint: false, checkpoint_file: null,
      diff: { ...summaryNode().diff, status: 'unavailable', reason: 'no_snapshot' }, restore: { available: false, reason: 'no_snapshot' } }),
     'No snapshot: it failed (checkpoint failed), so nothing was typed.'],
    [summaryNode({ diff: { ...summaryNode().diff, status: 'not_refreshed' } }), 'Not compared yet: refresh the diffs.'],
    [summaryNode({ diff: { ...summaryNode().diff, status: 'unavailable', reason: 'node_not_running' } }),
     'The node is not running, so it could not be exported.']
  ])('explains a node without a diff', (node, text) => {
    render(AutonomySummaryPanel, { props: { summary: withNodes(node) } });
    expect(screen.getByTestId('autonomy-diff-note')).toHaveTextContent(text);
    expect(screen.queryByTestId('autonomy-diff-toggle')).toBeNull();
  });

  it('offers Restore only where a checkpoint exists, and says why not otherwise', async () => {
    const onRestore = vi.fn();
    const without = summaryNode({ node_id: 2, name: 'R2', checkpoint: false, checkpoint_file: null,
      restore: { available: false, reason: 'no_checkpoint' } });
    render(AutonomySummaryPanel, { props: { summary: withNodes(summaryNode(), without), onRestore } });
    const buttons = screen.getAllByTestId('autonomy-restore');
    expect(buttons).toHaveLength(1);
    expect(buttons[0]).toHaveTextContent('Restore R1…');
    expect(screen.getByTestId('autonomy-restore-unavailable')).toHaveTextContent('No checkpoint file on the device');
    await fireEvent.click(buttons[0]);
    expect(onRestore).toHaveBeenCalledWith(1);
  });

  it('refreshes diffs on request and shows that it is working', async () => {
    const onRefresh = vi.fn();
    const view = render(AutonomySummaryPanel, { props: { summary: withNodes(summaryNode()), onRefresh } });
    await fireEvent.click(screen.getByTestId('autonomy-summary-refresh'));
    expect(onRefresh).toHaveBeenCalledTimes(1);
    await view.rerender({ summary: withNodes(summaryNode()), onRefresh, refreshing: true });
    expect(screen.getByTestId('autonomy-summary-refresh')).toBeDisabled();
    expect(screen.getByTestId('autonomy-summary-refresh')).toHaveTextContent('Refreshing…');
  });

  it('shows device text as text, never as markup', async () => {
    const node = summaryNode({ name: 'R<b>1</b>', diff: { ...summaryNode().diff, unified: '+description <img src=x>' } });
    render(AutonomySummaryPanel, { props: { summary: withNodes(node) } });
    await fireEvent.click(screen.getByTestId('autonomy-diff-toggle'));
    expect(screen.getByTestId('autonomy-diff')).toHaveTextContent('+description <img src=x>');
    expect(screen.getByTestId('autonomy-diff').querySelector('img')).toBeNull();
    expect(screen.getByTestId('autonomy-summary-node').querySelector('b')).toBeNull();
  });
});

describe('a restore', () => {
  it('is a card that asks a second time before it is applied, with the confirmation', async () => {
    applyAssistantPlan.mockResolvedValue({
      plan_id: RESTORE_PLAN_ID, kind: 'console_restore', replayed: false,
      console_restore: { status: 'restored', remaining_diff: { unified: '', added: 0, removed: 0, truncated: false } }
    });
    render(AssistantApprovalCard, { props: { plan: consoleRestorePlan() } });
    expect(screen.getByTestId('approval-title')).toHaveTextContent("Restore R1's configuration");
    expect(screen.getByTestId('approval-restore-facts')).toHaveTextContent(CHECKPOINT_FILE);
    expect(screen.getByTestId('approval-restore-warning')).toHaveTextContent('Nothing is saved');
    expect(screen.getByTestId('approval-restore-startup')).toHaveTextContent(RESTORE_STARTUP_NOTE);

    await fireEvent.click(screen.getByTestId('approval-approve'));

    const confirm = screen.getByTestId('approval-confirm');
    expect(within(confirm).getByText("Replace R1's running configuration with its snapshot?")).toBeTruthy();
    expect(applyAssistantPlan).not.toHaveBeenCalled();
    await pastConfirmGuard();
    await fireEvent.click(screen.getByTestId('approval-confirm-apply'));
    await waitFor(() => expect(screen.getByTestId('approval-outcome')).toHaveTextContent(
      'Restored: the configuration matches the snapshot.'
    ));
    expect(applyAssistantPlan).toHaveBeenCalledWith(RESTORE_PLAN_ID, { revision: 4, confirm: true });
  });

  it('says what happens to the startup configuration, in the words the server sent', () => {
    const note = 'A restore does not touch the startup configuration. If this session saved R1, a reload brings back the last saved configuration.';
    const base = consoleRestorePlan();
    const plan = { ...base, preview: { ...base.preview, diff: { ...base.preview.diff, startup_note: note } } };
    render(AssistantApprovalCard, { props: { plan } });
    expect(screen.getByTestId('approval-restore-startup')).toHaveTextContent(note);
  });

  it('omits the startup note paragraph when a restore plan has no note', () => {
    const plan = consoleRestorePlan();
    delete plan.preview.diff.startup_note;
    render(AssistantApprovalCard, { props: { plan } });

    expect(screen.queryByTestId('approval-restore-startup')).toBeNull();
    expect(screen.getByTestId('approval-restore-warning')).toHaveTextContent('Nothing is saved');
  });

  it('shows what still differs after a restore', () => {
    render(AssistantApprovalCard, { props: { plan: consoleRestorePlan({
      status: 'applied',
      result: { status: 'restored', remaining_diff: { unified: '+interface Loopback9', added: 1, removed: 0, truncated: false } }
    }) } });
    expect(screen.getByTestId('approval-outcome')).toHaveTextContent('Restored. 1 lines still differ from the snapshot.');
    expect(screen.getByTestId('approval-restore-remaining')).toHaveTextContent('+interface Loopback9');
  });

  it('is asked for from the summary and appears there as a card; Refresh diffs reloads it', async () => {
    requestNodeRestore.mockResolvedValue(consoleRestorePlan());
    refreshAutonomySummary.mockResolvedValue(withNodes(summaryNode({ diff: { ...summaryNode().diff, added: 5 } })));
    render(LabAssistant, { props: { labId: LAB, labName: 'Existing lab' } });
    await screen.findByTestId('assistant-provider');
    await fireEvent.click(screen.getByTestId('assistant-mode-autonomous'));
    await fireEvent.click(await screen.findByTestId('autonomy-understand'));
    await fireEvent.click(screen.getByTestId('autonomy-confirm'));
    await fireEvent.click(await screen.findByTestId('autonomy-summary-open'));
    await fireEvent.click(await screen.findByTestId('autonomy-restore'));

    await waitFor(() => expect(requestNodeRestore).toHaveBeenCalledWith(GRANT_ID, 1));
    const card = await screen.findByTestId('approval-card');
    expect(card).toHaveAttribute('data-kind', 'console_restore');
    expect(applyAssistantPlan).not.toHaveBeenCalled();

    await fireEvent.click(screen.getByTestId('autonomy-summary-refresh'));
    await waitFor(() => expect(refreshAutonomySummary).toHaveBeenCalledWith(GRANT_ID));
    await waitFor(() => expect(screen.getByTestId('autonomy-diff-toggle')).toHaveTextContent('+5'));
  });

  it('says why the server refused a restore', async () => {
    requestNodeRestore.mockRejectedValue(new ApiError('R1 is stopped: start it before restoring it.', {
      statusCode: 409, reason: 'node_not_running'
    }));
    render(LabAssistant, { props: { labId: LAB, labName: 'Existing lab' } });
    await screen.findByTestId('assistant-provider');
    await fireEvent.click(screen.getByTestId('assistant-mode-autonomous'));
    await fireEvent.click(await screen.findByTestId('autonomy-understand'));
    await fireEvent.click(screen.getByTestId('autonomy-confirm'));
    await fireEvent.click(await screen.findByTestId('autonomy-summary-open'));
    await fireEvent.click(await screen.findByTestId('autonomy-restore'));
    expect(await screen.findByTestId('autonomy-restore-error')).toHaveTextContent('R1 is stopped');
    expect(screen.queryByTestId('approval-card')).toBeNull();
  });
});
