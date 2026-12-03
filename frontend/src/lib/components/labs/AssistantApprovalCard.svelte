<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  An approval request of review mode (#562), shown under the step that made it.

  The assistant never changes the lab in review mode: it stores a request and
  the user approves it here. The card shows exactly what the server stored
  (its own one-line summary and text diff, then the same facts as a table), and
  approving applies that stored request as the signed-in user, once. A request
  that deletes data asks a second time. A request the lab has moved on from is
  "stale": it must be checked again, and then approved again.

  The outcome is never colour alone: each state has its own icon and words.
-->
<script lang="ts">
  import { onDestroy, tick } from 'svelte';
  import { Ban, ChevronRight, CircleCheck, CircleHelp, CircleMinus, CircleX, Clock, RefreshCw, Trash2, TriangleAlert } from 'lucide-svelte';
  import {
    autoApplied,
    describeAutonomyReason,
    applyAssistantPlan,
    consoleConfigRun,
    describeApplyError,
    discardAssistantPlan,
    formatCountdown,
    formatSettingValue,
    isTerminalPlanStatus,
    linkSettingChanges,
    loadAssistantPlan,
    planSecondsLeft,
    redactedConfigLine,
    configLineParts,
    refreshAssistantPlan,
    type AssistantAnyApplyResult,
    type AssistantConsoleLineStatus,
    type AssistantReviewPlan,
    type AssistantTasksPlan,
    type AutonomyConfigDiff
  } from '$lib/services/labAssistant';

  export let plan: AssistantReviewPlan;
  /**
   * The parent owns the plan and what became of it, so a result still reaches
   * it when this card was replaced meanwhile (the callbacks are the parent's,
   * not the card's).
   */
  export let onUpdate: (plan: AssistantReviewPlan) => void = () => {};
  export let onApplied: (result: AssistantAnyApplyResult) => void = () => {};
  /** An apply of this plan is in flight, started by this card or by the one it replaced. */
  export let inFlight = false;
  export let onApplyStart: (planId: string) => void = () => {};
  export let onApplyEnd: (planId: string) => void = () => {};
  /**
   * What the card last told the user (an error, "checked again"). The parent keeps it by plan id,
   * so a card rebuilt meanwhile says the same.
   */
  export let note: { error: string; rechecked: boolean } = { error: '', rechecked: false };
  export let onNote: (planId: string, note: { error?: string; rechecked?: boolean }) => void = () => {};
  /**
   * The assistant's turn that proposed the plan is still running. The server
   * refuses a console configuration apply until it ends (409 turn_running).
   */
  export let turnRunning = false;

  const TICK_MS = 1000;
  const POLL_MS = 1500;
  // Start, stop and wipe may run for 120 s: follow an apply for 180 s before asking the user to look again.
  const POLL_LIMIT = 120;
  // A held Enter repeats on the focused button: a confirmation needs a fresh press.
  const CONFIRM_GUARD_MS = 400;

  const buttonClass =
    'inline-flex items-center gap-1 rounded-md border border-gray-700 px-2 py-1 text-[11px] text-gray-300 hover:border-blue-500 hover:text-white focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400 disabled:cursor-not-allowed disabled:opacity-40';
  const primaryClass =
    'rounded-md bg-[var(--primary-action)] px-2.5 py-1 text-[11px] font-medium text-white transition hover:bg-[var(--primary-action-hover)] focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400 disabled:cursor-not-allowed disabled:opacity-40';
  const dangerClass =
    'rounded-md border border-red-500/60 bg-red-500/15 px-2.5 py-1 text-[11px] font-medium text-red-100 hover:bg-red-500/25 focus-visible:outline focus-visible:outline-1 focus-visible:outline-red-400 disabled:cursor-not-allowed disabled:opacity-40';

  let working = false;
  let discarding = false;
  let refreshing = false;
  let confirming = false;
  let confirmShownAt = 0;
  let confirmRevision = 0;
  let sectionElement: HTMLElement | undefined;
  // Which lines of a finished console run show the device's answer.
  let openOutputs: Record<number, boolean> = {};
  // A practice fault's lines are the exercise's answer: shown only when asked for.
  let showChange = false;
  let rechecked = false;
  let pollsExhausted = false;
  let error = '';
  let now = Date.now();
  let headingElement: HTMLElement | undefined;
  let approveButton: HTMLButtonElement | undefined;
  let keepButton: HTMLButtonElement | undefined;
  let tickTimer: ReturnType<typeof setInterval> | null = null;
  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let polls = 0;
  let destroyed = false;

  $: expiresLeft = planSecondsLeft(plan, now);
  $: expired = plan.status === 'expired' || (plan.status === 'proposed' && expiresLeft === 0);
  $: open = plan.status === 'proposed' && !expired;
  $: stale = open && plan.stale;
  $: busy = plan.status === 'applying';
  $: shown = expired ? 'expired' : plan.status;
  $: idle = !working && !discarding && !refreshing;
  $: destructive = !!plan.preview.destructive;
  $: waitTurn = plan.kind === 'console_config' && turnRunning;
  // A console run whose outcome the server could not learn: neither done nor failed.
  $: pending = plan.kind === 'console_config' && plan.result?.status === 'pending';
  $: restart = plan.kind === 'edit' ? (plan.preview.diff.restart_required ?? []) : [];
  $: fault = plan.kind === 'console_config' && plan.preview.fault ? (plan.preview.diff.fault ?? null) : null;
  $: changeShown = !fault || showChange;
  // The clock only matters while the request waits for approval.
  $: syncTick(plan.status === 'proposed');
  $: if (busy && !working) schedulePoll();
  // A question about the preview the user is looking at: when it moves on, the question goes.
  $: if (plan.status !== 'proposed' || plan.stale || plan.lab.revision !== confirmRevision) confirming = false;
  $: adoptNote(note);

  function syncTick(wanted: boolean) {
    if (wanted && tickTimer === null && !destroyed) {
      now = Date.now();
      tickTimer = setInterval(() => (now = Date.now()), TICK_MS);
    } else if (!wanted && tickTimer !== null) {
      clearInterval(tickTimer);
      tickTimer = null;
    }
  }

  onDestroy(() => {
    destroyed = true;
    if (tickTimer !== null) clearInterval(tickTimer);
    if (pollTimer !== null) clearTimeout(pollTimer);
    tickTimer = pollTimer = null;
  });

  /** Hand the plan to the parent, and show it here while this card is still the one on screen. */
  function publish(next: AssistantReviewPlan) {
    if (!destroyed) plan = next;
    onUpdate(next);
  }

  /** Take what the parent says was told last (only a change of `note` runs this). */
  function adoptNote(told: { error: string; rechecked: boolean }) {
    error = told.error;
    rechecked = told.rechecked;
  }

  /** Say something to the user: here while this card is on screen, and to the parent for whichever card is. */
  function say(patch: { error?: string; rechecked?: boolean }) {
    if (!destroyed) {
      if (patch.error !== undefined) error = patch.error;
      if (patch.rechecked !== undefined) rechecked = patch.rechecked;
    }
    onNote(plan.id, patch);
  }

  function reasonOf(failure: unknown): string {
    return (failure as { reason?: string } | null)?.reason ?? '';
  }

  /** The apply answer a finished plan would have given, for a plan another request applied. */
  function replayOf(done: AssistantReviewPlan): AssistantAnyApplyResult {
    return { plan_id: done.id, kind: done.kind, replayed: true, [done.kind]: done.result ?? {} } as unknown as AssistantAnyApplyResult;
  }

  /** The plan as the server has it now, or null when it cannot be read. */
  async function readPlan(id: string): Promise<AssistantReviewPlan | null> {
    try {
      return await loadAssistantPlan<AssistantReviewPlan>(id);
    } catch {
      return null;
    }
  }

  /** Follow a plan another request is applying (or this one, after the card was replaced). */
  async function reload() {
    const id = plan.id;
    const wasApplying = plan.status === 'applying';
    let latest: AssistantReviewPlan | null;
    try {
      latest = await loadAssistantPlan<AssistantReviewPlan>(id);
    } catch (failure) {
      if (reasonOf(failure) === 'plan_expired') publish({ ...plan, status: 'expired' });
      return;
    }
    // The server may not have registered an apply that is still on its way, and an answer that
    // predates the apply's end must not undo it.
    if (inFlight && latest.status === 'proposed') return;
    if (isTerminalPlanStatus(plan.status) && !isTerminalPlanStatus(latest.status)) return;
    publish(latest);
    if (wasApplying && latest.status === 'applied') onApplied(replayOf(latest));
  }

  function schedulePoll() {
    if (destroyed || pollTimer !== null) return;
    if (polls >= POLL_LIMIT) {
      pollsExhausted = true;
      return;
    }
    pollTimer = setTimeout(async () => {
      pollTimer = null;
      polls += 1;
      await reload();
      if (!destroyed && plan.status === 'applying') schedulePoll();
    }, POLL_MS);
  }

  async function lookAgain() {
    polls = 0;
    pollsExhausted = false;
    await reload();
    if (!destroyed && plan.status === 'applying') schedulePoll();
  }

  /** Move the focus to what is left of the card, but never away from where the user went (the message box). */
  async function focusAfterChange() {
    await tick();
    if (destroyed) return;
    const active = document.activeElement;
    if (active && active !== document.body && !sectionElement?.contains(active)) return;
    (approveButton ?? headingElement)?.focus();
  }

  async function askApprove() {
    if (!open || stale || !idle || inFlight || waitTurn) return;
    say({ error: '' });
    if (!plan.confirm_required) {
      await approve(false);
      return;
    }
    confirmRevision = plan.lab.revision;
    confirming = true;
    confirmShownAt = Date.now();
    await tick();
    // Not the destructive button: a held Enter must not reach it.
    keepButton?.focus();
  }

  function closeConfirm() {
    confirming = false;
    void focusAfterChange();
  }

  function confirmKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      event.preventDefault();
      closeConfirm();
    }
  }

  function confirmApplyKeydown(event: KeyboardEvent) {
    // A held key repeats: refuse the repeats so only a fresh press confirms.
    if (event.repeat && (event.key === 'Enter' || event.key === ' ')) event.preventDefault();
  }

  function confirmApply() {
    if (Date.now() - confirmShownAt < CONFIRM_GUARD_MS) return;
    void approve(true);
  }

  async function approve(confirm: boolean) {
    if (!open || stale || working || inFlight) return;
    const target = plan;
    working = true;
    say({ error: '', rechecked: false });
    // Marked before the request: a card rebuilt meanwhile shows it in progress, not waiting.
    onApplyStart(target.id);
    publish({ ...target, status: 'applying' });
    try {
      // The revision of the preview on screen rides along: a plan that moved on is refused, not applied.
      const result = await applyAssistantPlan<AssistantAnyApplyResult>(target.id, {
        revision: target.lab.revision,
        ...(target.binding_version !== undefined && target.binding_version !== null
          ? { binding_version: target.binding_version }
          : {}),
        ...(confirm ? { confirm: true } : {})
      });
      const stored = (result as unknown as Record<string, unknown>)[target.kind] as AssistantReviewPlan['result'];
      const applied = { ...target, status: 'applied' as const, stale: false, valid: false, result: stored ?? target.result ?? null };
      if (result.replayed) {
        // Another approval did the work: show the plan as the server stored it, not the preview we had.
        const latest = await readPlan(target.id);
        publish(latest ?? applied);
        if (!latest || latest.status === 'applied') onApplied(result);
      } else {
        publish(applied);
        onApplied(result);
      }
      if (!destroyed) {
        confirming = false;
        void focusAfterChange();
      }
    } catch (failure) {
      const reason = reasonOf(failure);
      if (!destroyed) {
        confirming = false;
      }
      say({ error: describeApplyError(failure) });
      if (reason === 'plan_expired') {
        publish({ ...target, status: 'expired' });
      } else if (reason === 'confirm_required') {
        publish(target);
        if (!destroyed) {
          confirmRevision = target.lab.revision;
          confirming = true;
          confirmShownAt = Date.now();
        }
      } else {
        const latest = await readPlan(target.id);
        // Without the server's word the plan goes back to what it was, unless it is known to be running.
        publish(latest ?? (reason === 'busy' ? { ...target, status: 'applying' } : target));
        if (reason === 'plan_changed') say({ rechecked: true });
        if (latest && (latest.status === 'failed' || latest.status === 'applying')) say({ error: '' });
        if (reason === 'plan_stale' && (!latest || (latest.status === 'proposed' && !latest.stale))) {
          publish({ ...(latest ?? target), stale: true });
        }
      }
    } finally {
      onApplyEnd(target.id);
      if (!destroyed) working = false;
    }
  }

  async function checkAgain() {
    if (!idle || plan.status !== 'proposed') return;
    refreshing = true;
    say({ error: '' });
    try {
      publish(await refreshAssistantPlan<AssistantReviewPlan>(plan.id));
      say({ rechecked: true });
      if (destroyed) return;
      confirming = false;
    } catch (failure) {
      if (destroyed) return;
      say({ error: describeApplyError(failure) });
      if (reasonOf(failure) === 'plan_expired') publish({ ...plan, status: 'expired' });
      else if (reasonOf(failure) === 'busy') await reload();
    } finally {
      if (!destroyed) refreshing = false;
    }
  }

  async function discard() {
    if (!idle || plan.status !== 'proposed') return;
    discarding = true;
    say({ error: '' });
    try {
      await discardAssistantPlan(plan.id);
      publish({ ...plan, status: 'discarded', valid: false });
      void focusAfterChange();
    } catch (failure) {
      if (destroyed) return;
      say({ error: failure instanceof Error && failure.message ? failure.message : 'The request could not be discarded.' });
      await reload();
    } finally {
      if (!destroyed) discarding = false;
    }
  }

  function title(current: AssistantReviewPlan): string {
    if (current.kind === 'console_config' && current.preview.fault) return `Practice fault on ${current.preview.diff.node.name}`;
    if (current.kind === 'console_config') {
      const { node, profile, lines } = current.preview.diff;
      return lines.length ? `Type on ${node.name} console (${profile.name})` : `Save the running configuration on ${node.name}`;
    }
    if (current.kind === 'lifecycle') {
      return { start: 'Start nodes', stop: 'Stop nodes', wipe: 'Wipe nodes' }[current.preview.operation];
    }
    if (current.kind === 'console_restore' && current.preview.diff.fault) {
      return `Restore ${current.preview.diff.node.name} from before the practice fault`;
    }
    if (current.kind === 'console_restore') return `Restore ${current.preview.diff.node.name}'s configuration`;
    return { edit: 'Change a node', link: 'Change a link', node_remove: 'Remove a node', tasks: 'Change the lab’s tasks' }[current.kind];
  }

  function confirmQuestion(current: AssistantReviewPlan): string {
    if (current.kind === 'node_remove') return `Remove ${current.preview.diff.node.name} and delete its disk?`;
    if (current.kind === 'console_restore') {
      return `Replace ${current.preview.diff.node.name}'s running configuration with its snapshot?`;
    }
    if (current.kind === 'lifecycle') {
      const names = current.preview.diff.map((entry) => entry.node).join(', ');
      return `Wipe ${names} and delete ${current.preview.diff.length === 1 ? 'its' : 'their'} disk state?`;
    }
    return 'This request deletes data. Apply it?';
  }

  function confirmLabel(current: AssistantReviewPlan): string {
    if (current.kind === 'node_remove') return `Remove ${current.preview.diff.node.name}`;
    if (current.kind === 'console_restore') return 'Restore';
    return current.kind === 'lifecycle' ? 'Wipe' : 'Apply';
  }

  function appliedText(current: AssistantReviewPlan): string {
    const result = current.result;
    if (current.kind === 'console_restore') {
      const remaining = restoreRemaining(current);
      if (!remaining) return 'Restored. The configuration could not be exported afterwards to compare it.';
      return remaining.added || remaining.removed
        ? `Restored. ${remaining.added + remaining.removed} lines still differ from the snapshot.`
        : 'Restored: the configuration matches the snapshot.';
    }
    if (current.kind === 'console_config' && current.preview.fault) {
      const recorded = (result?.fault as { recorded?: boolean } | undefined)?.recorded;
      if (recorded === false) {
        return 'The practice fault is on the device, but its record could not be saved: it is not listed under Tasks and cannot be revealed or restored there.';
      }
      return 'The practice fault is on the device. Find it under Tasks; reveal or restore it from the Faults list there.';
    }
    if (result && typeof result.message === 'string' && result.message) return `Applied: ${result.message}`;
    if (result && typeof result.revision === 'number') return `Applied: lab is now at revision ${result.revision}.`;
    return 'Applied.';
  }

  function failedText(current: AssistantReviewPlan): string {
    const message = current.result && typeof current.result.message === 'string' ? current.result.message : '';
    return `Failed: ${message || 'The change could not be applied.'}`;
  }

  /** What still differs from the snapshot after a restore, when the device could be exported again. */
  function restoreRemaining(current: AssistantReviewPlan): AutonomyConfigDiff | null {
    const remaining = current.result?.remaining_diff;
    return remaining && typeof remaining === 'object' ? (remaining as AutonomyConfigDiff) : null;
  }

  /** A refused configuration line names its number: errors carry `loc: ["lines", i]`. */
  function errorText(entry: { message: string; loc?: (string | number)[] }): string {
    const [field, index] = entry.loc ?? [];
    return field === 'lines' && typeof index === 'number' ? `Line ${index + 1}: ${entry.message}` : entry.message;
  }

  /** A line as its words (a marker is drawn between them) and what to say aloud for it: the line itself. */
  function lineView(text: string): { parts: string[]; raw: string | null } {
    const parts = configLineParts(text);
    return { parts, raw: parts.length > 1 || text.includes('\t') ? text : null };
  }

  // Every space between words of a configuration line, so none is lost at a wrap or mistaken for a hyphen break.
  const spaceMarker = 'mx-px select-none rounded-sm bg-gray-800/60 px-px text-gray-400';

  const LINE_STATUS_TEXT: Record<AssistantConsoleLineStatus, string> = {
    ok: 'ok',
    error: 'error',
    unknown: 'unknown',
    not_sent: 'not sent'
  };

  /** A finished plan keeps only each line's first word, whatever this card still holds in memory. */
  function lineText(line: string, finished: boolean): string {
    return finished ? redactedConfigLine(line) : line;
  }

  function toggleOutput(index: number) {
    openOutputs = { ...openOutputs, [index]: !openOutputs[index] };
  }

  function nodeFacts(node: { type: string; template: string; image: string; cpu: number; ram: number; interface_count: number }): string {
    return [
      `${node.type} ${node.template}`.trim(),
      node.image,
      `${node.cpu} vCPU`,
      `${node.ram} MB`,
      `${node.interface_count} ${node.interface_count === 1 ? 'interface' : 'interfaces'}`
    ]
      .filter(Boolean)
      .join(' · ');
  }

  type TaskLike = AssistantTasksPlan['preview']['diff']['after'][number];
  /** The counts a column shows, so two columns that read the same can be told apart by what changed. */
  const summarize = (list: TaskLike[]) =>
    list.map((task) => `${task.id}:${task.title}:${task.steps.length}:${task.steps.reduce((sum, step) => sum + step.checks.length, 0)}:${task.steps.reduce((sum, step) => sum + Object.keys(step.hints ?? {}).length, 0)}`).join('|');
  /** Which parts of each kept task differ: title, instructions, steps, checks, patterns, hints. */
  function changedTasks(before: TaskLike[], after: TaskLike[]): { id: number; parts: string[] }[] {
    const out: { id: number; parts: string[] }[] = [];
    for (const task of after) {
      const old = before.find((entry) => entry.id === task.id);
      if (!old || JSON.stringify(old) === JSON.stringify(task)) continue;
      const parts: string[] = [];
      const steps = (list: TaskLike[]) => list.flatMap((entry) => entry.steps);
      if (old.title !== task.title) parts.push('title');
      if (old.body !== task.body) parts.push('instructions');
      const was = steps([old]);
      const now = steps([task]);
      if (JSON.stringify(was.map((step) => [step.id, step.text])) !== JSON.stringify(now.map((step) => [step.id, step.text]))) parts.push('steps');
      const commands = (list: typeof was) => JSON.stringify(list.map((step) => step.checks.map((check) => [check.node_id, check.command, check.match])));
      if (commands(was) !== commands(now)) parts.push('checks');
      const patterns = (list: typeof was) => JSON.stringify(list.map((step) => step.checks.map((check) => check.expect)));
      if (patterns(was) !== patterns(now)) parts.push('patterns');
      const hints = (list: typeof was) => JSON.stringify(list.map((step) => step.hints ?? {}));
      if (hints(was) !== hints(now)) parts.push('hints');
      out.push({ id: task.id, parts: parts.length ? parts : ['content'] });
    }
    return out;
  }
  const plural = (count: number, noun: string) => `${count} ${noun}${count === 1 ? '' : 's'}`;
  const cell = 'break-words border-t border-gray-800 px-1.5 py-1 align-top [overflow-wrap:anywhere]';
  const head = 'px-1.5 py-1 text-left font-medium text-gray-400';
</script>

<section
  bind:this={sectionElement}
  aria-label={`Approval request: ${plan.preview.summary}`}
  class={`mt-1 min-w-0 max-w-full space-y-1.5 rounded-md border px-2 py-1.5 text-[11px] text-gray-200 ${
    destructive ? 'border-red-500/40 bg-red-500/5' : 'border-blue-500/40 bg-blue-500/10'
  }`}
  data-testid="approval-card"
  data-plan-id={plan.id}
  data-kind={plan.kind}
  data-status={shown}
>
  <div class="flex flex-wrap items-start justify-between gap-x-2 gap-y-0.5">
    <h4 bind:this={headingElement} tabindex="-1" class="min-w-0 break-words font-semibold text-gray-100 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400" data-testid="approval-title">{title(plan)}</h4>
    {#if open}
      <span class={`shrink-0 text-[10px] ${stale ? 'text-amber-300' : 'text-gray-400'}`} data-testid="approval-expiry">
        {#if stale}Stale{:else}Expires in {formatCountdown(expiresLeft)}{/if}
      </span>
    {/if}
  </div>
  <p class="break-words text-gray-100" data-testid="approval-summary">{plan.preview.summary}</p>
  {#if autoApplied(plan)}
    <p class="text-[10px] font-medium text-amber-200" data-testid="approval-auto-badge">Applied automatically</p>
  {:else if plan.autonomy_reason && plan.status === 'proposed'}
    <p role="note" class="break-words text-[11px] text-amber-200" data-testid="approval-autonomy-reason">
      {describeAutonomyReason(plan.autonomy_reason, plan.attaches_external ?? [])}
    </p>
  {/if}

  {#if plan.kind === 'edit'}
    {@const changed = plan.preview.diff.changed ?? []}
    {@const interfaces = plan.preview.diff.interfaces_changed ?? []}
    {@const renamed = plan.preview.diff.renamed ?? []}
    {#if changed.length || interfaces.length || renamed.length}
      <table class="w-full table-fixed border-collapse text-[10px]" data-testid="approval-diff">
        <caption class="sr-only">Settings this request changes, before and after</caption>
        <thead>
          <tr>
            <th scope="col" class={`${head} w-[34%]`}>Setting</th>
            <th scope="col" class={head}>Before</th>
            <th scope="col" class={head}>After</th>
          </tr>
        </thead>
        <tbody>
          {#each renamed as change (`rename-${change.kind}-${change.id}`)}
            <tr data-testid="approval-diff-row">
              <th scope="row" class={`${cell} text-left font-normal text-gray-300`}>{change.from ?? ''} name</th>
              <td class={cell}>{change.from ?? 'not set'}</td>
              <td class={`${cell} text-emerald-300`}>{change.to}</td>
            </tr>
          {/each}
          {#each changed as change (`${change.node_id}-${change.field}`)}
            <tr data-testid="approval-diff-row">
              <th scope="row" class={`${cell} text-left font-normal text-gray-300`}>{change.node} {change.field}</th>
              <td class={cell}>{formatSettingValue(change.field, change.before)}</td>
              <td class={`${cell} text-emerald-300`}>{formatSettingValue(change.field, change.after)}</td>
            </tr>
          {/each}
          {#each interfaces as change (`${change.node_id}-${change.index}-${change.field}`)}
            <tr data-testid="approval-diff-row">
              <th scope="row" class={`${cell} text-left font-normal text-gray-300`}>
                {change.node} interface {change.index} {change.field.replace(/_/g, ' ')}
              </th>
              <td class={cell}>{formatSettingValue(change.field, change.before)}</td>
              <td class={`${cell} text-emerald-300`}>{formatSettingValue(change.field, change.after)}</td>
            </tr>
          {/each}
        </tbody>
      </table>
    {/if}
    {#if restart.length}
      <p role="note" class="flex items-start gap-1.5 rounded border border-amber-500/40 bg-amber-500/10 px-1.5 py-1 text-amber-100" data-testid="approval-restart">
        <TriangleAlert class="mt-0.5 h-3 w-3 shrink-0" aria-hidden="true" />
        <span class="min-w-0 break-words">
          <span class="font-medium">Restart required</span> for the change to take effect:
          {restart.map((entry) => `${entry.node} (${entry.fields.join(', ')})`).join('; ')}.
        </span>
      </p>
    {/if}
  {:else if plan.kind === 'lifecycle'}
    <ul class="space-y-0.5" data-testid="approval-lifecycle">
      {#each plan.preview.diff as entry (entry.node_id)}
        <li class="break-words [overflow-wrap:anywhere]" data-testid="approval-lifecycle-row">
          <span class="font-medium text-gray-100">{entry.node}</span>:
          <span class="text-gray-400">{entry.from_state}</span> → <span class="text-emerald-300">{entry.to_state}</span>
        </li>
      {/each}
    </ul>
  {:else if plan.kind === 'link'}
    {@const diff = plan.preview.diff}
    {@const changes = linkSettingChanges(diff)}
    <p class="break-words text-gray-300" data-testid="approval-link-target">Link {diff.link_id} · {diff.interface.label}</p>
    {#if changes.length}
      <table class="w-full table-fixed border-collapse text-[10px]" data-testid="approval-diff">
        <caption class="sr-only">Link settings this request changes, before and after</caption>
        <thead>
          <tr>
            <th scope="col" class={`${head} w-[34%]`}>Setting</th>
            <th scope="col" class={head}>Before</th>
            <th scope="col" class={head}>After</th>
          </tr>
        </thead>
        <tbody>
          {#each changes as change (change.field)}
            <tr data-testid="approval-diff-row">
              <th scope="row" class={`${cell} text-left font-normal text-gray-300`}>{change.field}</th>
              <td class={cell}>{change.before}</td>
              <td class={`${cell} text-emerald-300`}>{change.after}</td>
            </tr>
          {/each}
        </tbody>
      </table>
    {/if}
  {:else if plan.kind === 'tasks'}
    {@const before = plan.preview.diff.before}
    {@const after = plan.preview.diff.after}
    {@const changes = changedTasks(before, after)}
    {@const sameSummary = summarize(before) === summarize(after) && changes.length > 0}
    <div class="grid min-w-0 grid-cols-1 gap-1.5" data-testid="approval-tasks">
      {#each [{ label: 'Before', list: before, tone: 'text-gray-300' }, { label: 'After', list: after, tone: 'text-emerald-300' }] as column (column.label)}
        <section aria-label={`Tasks ${column.label.toLowerCase()}`} class="min-w-0" data-testid={`approval-tasks-${column.label.toLowerCase()}`}>
          <p class="text-gray-400">{column.label}: {column.list.length} {column.list.length === 1 ? 'task' : 'tasks'}</p>
          <ul class="list-disc space-y-0.5 pl-4">
            {#each column.list as task (task.id)}
              <li class={`break-words [overflow-wrap:anywhere] ${column.tone}`}>
                <span class="font-medium">{task.title}</span>
                {#if column.label === 'After' && changes.find((entry) => entry.id === task.id)}
                  <span class="rounded border border-amber-500/50 px-1 text-[10px] text-amber-200" data-testid="approval-task-changed">changed: {changes.find((entry) => entry.id === task.id)?.parts.join(', ')}</span>
                {/if}
                <span class="text-gray-400"> · {plural(task.steps.length, 'step')}, {plural(task.steps.reduce((sum, step) => sum + step.checks.length, 0), 'check')}, {plural(task.steps.reduce((sum, step) => sum + Object.keys(step.hints ?? {}).length, 0), 'hint')}</span>
              </li>
            {/each}
          </ul>
        </section>
      {/each}
    </div>
    <!-- The whole change as text: every step, check, pattern and hint, line by line. -->
    <details class="min-w-0" open={sameSummary} data-testid="approval-tasks-details">
      <summary class="cursor-pointer text-gray-300 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400">Show every change, as text</summary>
      <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
      <div role="group" aria-label={`Exact changes, as text: ${plan.preview.summary}`} tabindex="0" class="mt-1 max-h-48 overflow-auto rounded border border-gray-800 bg-gray-950 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400">
        <pre class="whitespace-pre-wrap break-words p-1.5 font-mono text-[10px] leading-relaxed text-gray-200" data-testid="approval-text">{plan.preview.text}</pre>
      </div>
    </details>
  {:else if plan.kind === 'node_remove'}
    {@const removal = plan.preview.diff}
    <p class="break-words [overflow-wrap:anywhere]" data-testid="approval-node-facts">
      <span class="font-medium text-gray-100">{removal.node.name}</span> · {nodeFacts(removal.node)}
    </p>
    {#if removal.links.length}
      <div data-testid="approval-links-removed">
        <p class="text-gray-400">Links removed with it</p>
        <ul class="list-disc pl-4">
          {#each removal.links as link (link.id)}
            <li class="break-words [overflow-wrap:anywhere]">{link.label}</li>
          {/each}
        </ul>
      </div>
    {/if}
    {#if removal.disk_state_deleted}
      <p role="note" class="flex items-start gap-1.5 rounded border border-red-500/40 bg-red-500/10 px-1.5 py-1 text-red-200" data-testid="approval-disk-warning">
        <TriangleAlert class="mt-0.5 h-3 w-3 shrink-0" aria-hidden="true" />
        <span class="min-w-0 break-words">Deletes the node’s disk state.</span>
      </p>
    {/if}
  {/if}

  {#if plan.kind === 'console_restore'}
    {@const restore = plan.preview.diff}
    <p class="break-words [overflow-wrap:anywhere]" data-testid="approval-restore-facts">
      <span class="font-medium text-gray-100">{restore.node.name}</span> · {restore.profile.name} · checkpoint file
      <span class="font-mono">{restore.checkpoint_file}</span>
    </p>
    <p role="note" class="flex items-start gap-1.5 rounded border border-red-500/40 bg-red-500/10 px-1.5 py-1 text-red-200" data-testid="approval-restore-warning">
      <TriangleAlert class="mt-0.5 h-3 w-3 shrink-0" aria-hidden="true" />
      <span class="min-w-0 break-words">Replaces the running configuration. Nothing is saved, and lab changes are not reverted.</span>
    </p>
    {#if restore.startup_note}
      <p class="break-words text-gray-300" data-testid="approval-restore-startup">{restore.startup_note}</p>
    {/if}
    {#if plan.status === 'applied' && restoreRemaining(plan)?.unified}
      <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
      <div role="group" tabindex="0" aria-label="What still differs from the snapshot"
        class="max-h-28 overflow-auto rounded border border-gray-800 bg-gray-950 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
      ><pre class="w-max min-w-full p-1.5 font-mono text-[10px] leading-relaxed text-gray-200" data-testid="approval-restore-remaining">{restoreRemaining(plan)?.unified}</pre></div>
    {/if}
  {/if}

  {#if plan.kind === 'console_config'}
    {@const config = plan.preview.diff}
    {@const run = consoleConfigRun(plan)}
    {@const finished = !open && !busy}
    {#if open && plan.preview.changes_device}
      <p role="note" class="flex items-start gap-1.5 rounded border border-amber-500/40 bg-amber-500/10 px-1.5 py-1 text-amber-100" data-testid="approval-device-warning">
        <TriangleAlert class="mt-0.5 h-3 w-3 shrink-0" aria-hidden="true" />
        <span class="min-w-0 break-words">Changes the device configuration.</span>
      </p>
    {/if}
    <p class="break-words text-gray-300" data-testid="approval-config-note">{config.note}</p>
    {#if fault}
      <p class="break-words text-gray-300" data-testid="approval-fault-note">
        The node’s configuration is saved to a checkpoint file on the device first, so the fault can be restored.
        {fault.checks === 1 ? 'One check tells' : `${fault.checks} checks tell`} when it is fixed.
      </p>
      <button
        type="button"
        class={buttonClass}
        aria-expanded={showChange}
        aria-controls={`approval-fault-change-${plan.id}`}
        on:click={() => (showChange = !showChange)}
        data-testid="approval-fault-toggle"
      >
        <ChevronRight class={`h-3 w-3 transition-transform ${showChange ? 'rotate-90' : ''}`} aria-hidden="true" />
        {showChange ? 'Hide the change' : 'Show the change (spoils the exercise)'}
      </button>
    {/if}
    <div id={fault ? `approval-fault-change-${plan.id}` : undefined} class="contents">
    {#if fault && showChange && fault.check_list?.length}
      <div class="min-w-0 space-y-0.5" data-testid="approval-fault-checks">
        <p class="text-gray-300">Fixed when {fault.check_list.length === 1 ? 'this check passes' : 'these checks pass'}:</p>
        <ul class="min-w-0 space-y-1 rounded border border-gray-800 bg-gray-950 p-1.5 text-[10px]">
          {#each fault.check_list as check, index (index)}
            <li class="min-w-0 break-words [overflow-wrap:anywhere]" data-testid="approval-fault-check">
              <span class="text-gray-100">{check.node}</span> runs <span class="font-mono text-gray-100">{check.command}</span>
              ({check.match === 'all' ? 'every pattern must agree' : 'any pattern may agree'}):
              <ul class="ml-3">
                {#each check.expect as expect, position (position)}
                  <li class="text-gray-300">{expect.present ? 'must appear' : 'must not appear'}: <span class="font-mono text-gray-100">{expect.pattern}</span></li>
                {/each}
              </ul>
            </li>
          {/each}
        </ul>
      </div>
    {/if}
    {#if !changeShown}
      <!-- The lines stay out of the page until asked for: the approval still covers exactly these lines. -->
    {:else if run && run.lines.length}
      <ol role="list" class="min-w-0 space-y-0.5" aria-label="Result of each configuration line" data-testid="approval-run-lines">
        {#each run.lines as entry (entry.index)}
          {@const view = lineView(lineText(entry.line, true))}
          {@const hasOutput = !!entry.output}
          {@const opened = hasOutput && !!openOutputs[entry.index]}
          <li class="min-w-0" data-testid="approval-run-line" data-line-status={entry.status}>
            <!-- A real button when there is an answer to open; inert otherwise. -->
            <!-- svelte-ignore a11y_no_static_element_interactions -->
            <svelte:element
              this={hasOutput ? 'button' : 'div'}
              type={hasOutput ? 'button' : undefined}
              class={`flex w-full min-w-0 items-start gap-1.5 rounded px-1 py-0.5 text-left ${hasOutput ? 'hover:bg-gray-800/60 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400' : ''}`}
              aria-expanded={hasOutput ? opened : undefined}
              aria-controls={opened ? `approval-output-${plan.id}-${entry.index}` : undefined}
              on:click={() => hasOutput && toggleOutput(entry.index)}
            >
              {#if hasOutput}
                <ChevronRight class={`mt-0.5 h-3 w-3 shrink-0 text-gray-400 transition-transform ${opened ? 'rotate-90' : ''}`} aria-hidden="true" />
              {:else}
                <span class="h-3 w-3 shrink-0" aria-hidden="true"></span>
              {/if}
              {#if entry.status === 'ok'}
                <CircleCheck class="mt-0.5 h-3 w-3 shrink-0 text-emerald-300" aria-hidden="true" />
              {:else if entry.status === 'error'}
                <CircleX class="mt-0.5 h-3 w-3 shrink-0 text-red-300" aria-hidden="true" />
              {:else if entry.status === 'unknown'}
                <CircleHelp class="mt-0.5 h-3 w-3 shrink-0 text-amber-300" aria-hidden="true" />
              {:else}
                <CircleMinus class="mt-0.5 h-3 w-3 shrink-0 text-gray-400" aria-hidden="true" />
              {/if}
              <span class="min-w-0 flex-1 whitespace-pre-wrap font-mono text-[10px] leading-relaxed [overflow-wrap:anywhere]">
                <span class="inline-block w-[2ch] text-right tabular-nums text-gray-400">{entry.index + 1}</span>
                {#if view.raw !== null}<span role="img" aria-label={view.raw}>{#each view.parts as part, i}{#if i > 0}<span class={spaceMarker} aria-hidden="true" data-testid="approval-space">·</span><wbr />{/if}{part}{/each}</span>{:else}{view.parts[0]}{/if}
                <span class="ml-1 shrink-0 whitespace-nowrap rounded border border-gray-700 px-1 font-sans text-[10px] text-gray-300">{LINE_STATUS_TEXT[entry.status]}</span>
              </span>
            </svelte:element>
            {#if opened}
              <!-- A scrollable region must be focusable so keyboard users can scroll it. -->
              <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
              <pre
                id={`approval-output-${plan.id}-${entry.index}`}
                tabindex="0"
                aria-label={`Device answer to line ${entry.index + 1}`}
                class="ml-8 mt-0.5 max-h-28 overflow-auto whitespace-pre-wrap break-words rounded border border-gray-800 bg-gray-950 p-1.5 font-mono text-[10px] leading-relaxed text-gray-200 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
                data-testid="approval-run-output">{entry.output}</pre>
            {/if}
          </li>
        {/each}
      </ol>
    {:else if config.lines.length}
      <ol role="list" class="min-w-0 space-y-0.5 rounded border border-gray-800 bg-gray-950 p-1.5" aria-label="Lines to type, in order" data-testid="approval-config-lines">
        {#each config.lines as entry (entry.index)}
          {@const view = lineView(lineText(entry.line, finished))}
          <li class="flex min-w-0 gap-1.5 font-mono text-[10px] leading-relaxed text-gray-200" data-testid="approval-config-line">
            <span class="w-[2ch] shrink-0 text-right tabular-nums text-gray-400">{entry.index + 1}</span>
            <span class="min-w-0 flex-1 whitespace-pre-wrap [overflow-wrap:anywhere]">{#if view.raw !== null}<span role="img" aria-label={view.raw}>{#each view.parts as part, i}{#if i > 0}<span class={spaceMarker} aria-hidden="true" data-testid="approval-space">·</span><wbr />{/if}{part}{/each}</span>{:else}{view.parts[0]}{/if}</span>
          </li>
        {/each}
      </ol>
    {/if}
    {#if changeShown && finished && (config.lines.length || run?.lines.length)}
      <p class="text-[10px] text-gray-400" data-testid="approval-redacted-note">Lines are stored redacted.</p>
    {/if}
    </div>
    <p class="text-gray-300" data-testid="approval-config-save">Save to startup: {config.save ? (run?.saved === true ? 'yes' : 'requested') : 'no'}</p>
    {#if open && config.device_confirmed === false}
      <p role="note" class="flex items-start gap-1.5 rounded border border-amber-500/40 bg-amber-500/10 px-1.5 py-1 text-amber-100" data-testid="approval-device-unconfirmed">
        <TriangleAlert class="mt-0.5 h-3 w-3 shrink-0" aria-hidden="true" />
        <span class="min-w-0 break-words">The device on this console was not confirmed; check it before approving.</span>
      </p>
    {/if}
    {#if config.host}
      <p class="break-words text-gray-300" data-testid="approval-config-device">
        Device: <span class="font-mono text-gray-100">{config.host}</span>{#if config.device_source}{' '}({config.device_source}){/if}
      </p>
    {/if}
    {#if run && run.prompt}
      <p class="break-words text-[10px] text-gray-400" data-testid="approval-run-prompt">
        Prompt after the run <span class="font-mono text-gray-300">{run.prompt}</span>
      </p>
    {:else if config.prompt}
      <p class="break-words text-[10px] text-gray-400" data-testid="approval-config-prompt">
        Checked against the prompt <span class="font-mono text-gray-300">{config.prompt}</span>
      </p>
    {/if}
    {#if run}
      <ul class="flex flex-wrap gap-1" aria-label="What the run did" data-testid="approval-run-badges">
        {#if run.committed !== null && run.committed !== undefined}
          <li class="shrink-0 whitespace-nowrap rounded border border-gray-700 px-1.5 py-0.5 text-[10px] text-gray-200">{run.committed ? 'Committed' : 'Not committed'}</li>
        {/if}
        {#if run.saved !== null && run.saved !== undefined}
          <li class="shrink-0 whitespace-nowrap rounded border border-gray-700 px-1.5 py-0.5 text-[10px] text-gray-200">{run.saved ? 'Saved' : 'Not saved'}</li>
        {/if}
        {#if run.rolled_back}
          <li class="shrink-0 whitespace-nowrap rounded border border-amber-500/50 px-1.5 py-0.5 text-[10px] text-amber-200">Rolled back</li>
        {/if}
        {#if run.discarded}
          <li class="shrink-0 whitespace-nowrap rounded border border-amber-500/50 px-1.5 py-0.5 text-[10px] text-amber-200">Changes discarded</li>
        {/if}
      </ul>
      {@const failing = run.lines.find((entry) => entry.status === 'error')}
      {#if run.status !== 'applied' && failing && changeShown}
        <p role="note" class="flex items-start gap-1.5 text-red-300" data-testid="approval-failed-line">
          <Ban class="mt-0.5 h-3 w-3 shrink-0" aria-hidden="true" />
          <span class="min-w-0 break-words">
            Stopped at line {failing.index + 1} ({redactedConfigLine(failing.line)}){run.reason ? `: ${run.reason.replace(/_/g, ' ')}` : ''}.
          </span>
        </p>
      {/if}
    {/if}
  {/if}

  {#if plan.kind === 'lifecycle' && destructive}
    <p role="note" class="flex items-start gap-1.5 rounded border border-red-500/40 bg-red-500/10 px-1.5 py-1 text-red-200" data-testid="approval-disk-warning">
      <TriangleAlert class="mt-0.5 h-3 w-3 shrink-0" aria-hidden="true" />
      <span class="min-w-0 break-words">Wiping deletes the nodes’ disk state.</span>
    </p>
  {/if}

  <!-- A scrollable region must be focusable so keyboard users can scroll it. -->
  {#if plan.kind !== 'console_config' && plan.kind !== 'tasks'}
  <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
  <div
    role="group"
    aria-label={`Exact changes, as text: ${plan.preview.summary}`}
    tabindex="0"
    class="max-h-28 overflow-auto rounded border border-gray-800 bg-gray-950 focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue-400"
  ><pre class="whitespace-pre-wrap break-words p-1.5 font-mono text-[10px] leading-relaxed text-gray-200" data-testid="approval-text">{plan.preview.text}</pre></div>
  {/if}

  {#if plan.errors.length && open}
    <ul class="list-disc pl-4 text-amber-200" data-testid="approval-errors">
      {#each plan.errors as entry, index (index)}
        <li class="break-words">{errorText(entry)}</li>
      {/each}
    </ul>
  {/if}

  {#if stale}
    <p role="status" class="flex items-start gap-1.5 text-amber-200" data-testid="approval-stale">
      <TriangleAlert class="mt-0.5 h-3 w-3 shrink-0" aria-hidden="true" />
      <span class="min-w-0 break-words">The lab changed since this was proposed. Check it again, then approve the new preview.</span>
    </p>
  {:else if rechecked && open}
    <p role="status" class="text-gray-300" data-testid="approval-rechecked">
      Checked against the lab as it is now. Review the preview, then approve.
    </p>
  {/if}

  {#if plan.status === 'applied'}
    <p role="status" class="flex items-start gap-1.5 text-emerald-300" data-testid="approval-outcome">
      <CircleCheck class="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      <span class="min-w-0 break-words">{appliedText(plan)}</span>
    </p>
  {:else if plan.status === 'failed' && pending}
    <div role="alert" class="space-y-0.5 text-amber-200" data-testid="approval-outcome" data-pending="true">
      <p class="flex items-start gap-1.5">
        <Clock class="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        <span class="min-w-0 break-words">Outcome not known yet.</span>
      </p>
      <p class="break-words pl-5 text-[10px] text-gray-300" data-testid="approval-pending-hint">
        The device may have received some of the lines. Check its configuration before asking again.
      </p>
    </div>
  {:else if plan.status === 'failed'}
    <p role="alert" class="flex items-start gap-1.5 text-red-300" data-testid="approval-outcome">
      <CircleX class="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      <span class="min-w-0 break-words">{failedText(plan)}</span>
    </p>
  {:else if shown === 'expired'}
    <p role="status" class="flex items-start gap-1.5 text-amber-300" data-testid="approval-outcome">
      <Clock class="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      <span class="min-w-0 break-words">Expired. Ask again to review a fresh request.</span>
    </p>
  {:else if plan.status === 'discarded' || plan.status === 'superseded'}
    <p role="status" class="text-gray-400" data-testid="approval-outcome">
      {plan.status === 'discarded' ? 'Discarded. Nothing was changed.' : 'Replaced by a newer request.'}
    </p>
  {:else if busy}
    <p role="status" class="text-blue-300" data-testid="approval-outcome">
      {working ? 'Applying…' : 'Already being applied. Waiting for the result.'}
    </p>
    {#if pollsExhausted && !working}
      <p class="flex flex-wrap items-center gap-1.5 text-amber-200" data-testid="approval-still-running">
        <span>Still running.</span>
        <button type="button" class={buttonClass} on:click={lookAgain} data-testid="approval-look-again">
          <RefreshCw class="h-3 w-3" aria-hidden="true" />Check again
        </button>
      </p>
    {/if}
  {/if}

  {#if error}
    <p role="alert" class="break-words text-red-300" data-testid="approval-error">{error}</p>
  {/if}

  {#if open}
    {#if confirming}
      <!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
      <div role="group" aria-label="Confirm deleting data" on:keydown={confirmKeydown} class="space-y-1.5 rounded border border-red-500/40 bg-red-500/10 p-1.5" data-testid="approval-confirm">
        <p class="break-words font-medium text-red-100">{confirmQuestion(plan)}</p>
        <div class="flex flex-wrap justify-end gap-1.5">
          <button type="button" bind:this={keepButton} class={buttonClass} on:click={closeConfirm} disabled={working} data-testid="approval-confirm-back">Keep it</button>
          <button type="button" class={dangerClass} on:click={confirmApply} on:keydown={confirmApplyKeydown} disabled={working} data-testid="approval-confirm-apply">
            {working ? 'Applying…' : confirmLabel(plan)}
          </button>
        </div>
      </div>
    {:else}
      {#if waitTurn}
        <p class="text-right text-[11px] text-gray-400" data-testid="approval-wait-turn">Approve once the assistant has finished its reply.</p>
      {/if}
      <div class="flex flex-wrap justify-end gap-1.5">
        {#if stale}
          <button type="button" class={buttonClass} on:click={checkAgain} disabled={!idle} data-testid="approval-refresh">
            <RefreshCw class={`h-3 w-3 ${refreshing ? 'animate-spin' : ''}`} aria-hidden="true" />Check again
          </button>
        {/if}
        <button type="button" class={buttonClass} aria-label={`Discard: ${plan.preview.summary}`} on:click={discard} disabled={!idle} data-testid="approval-discard">
          <Trash2 class="h-3 w-3" aria-hidden="true" />Discard
        </button>
        <button type="button" bind:this={approveButton} class={primaryClass} aria-label={`Approve: ${plan.preview.summary}`} on:click={askApprove} disabled={!idle || stale || inFlight || waitTurn} data-testid="approval-approve">
          {working ? 'Applying…' : 'Approve'}
        </button>
      </div>
    {/if}
  {/if}
</section>
