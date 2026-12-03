/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Guided lab tasks (#564): the typed client of `/api/labs/{lab}/tasks`, and the
 * pure helpers the task panel and its editor share.
 *
 * A step's status is whatever the server last found on the devices. Nothing
 * here sends a status: the panel can only ask the server to check a step.
 */

import { apiRequest } from '$lib/api';
import type { AssistantConsoleRestorePlan } from '$lib/services/labAssistant';

export type HintLevel = 'nudge' | 'command' | 'solution';
export const HINT_LEVELS: HintLevel[] = ['nudge', 'command', 'solution'];
export const HINT_LABELS: Record<HintLevel, string> = { nudge: 'Nudge', command: 'Command', solution: 'Solution' };

export type StepStatus = 'done' | 'not_done' | 'error' | 'not_checked';

export type TaskExpect = { pattern: string; present: boolean };
export type TaskCheck = { node_id: number; command: string; expect: TaskExpect[]; match: 'all' | 'any' };
export type TaskHints = { nudge?: string; command?: string; solution?: string };
export type TaskStep = {
  id: number;
  text: string;
  checks: TaskCheck[];
  /** Only with `include_hints` (editors). */
  hints?: TaskHints;
  hints_available?: Record<HintLevel, boolean>;
};
export type Task = { id: number; title: string; body: string; steps: TaskStep[] };
/** A practice fault listed as a task (#564): its id is `fault:<fault_id>`, it has one step and no hints. */
export type TaskFault = { fault_id: string; node_id: number; node_name: string; state: FaultState };
/** A task as the student's list shows it: an authored task, or a practice fault's (never in the editor's list). */
export type ListedTask = Omit<Task, 'id'> & { id: number | string; fault?: TaskFault };
/** `unsupported` counts entries in another format: kept in the lab, never shown. Without `include_hints`, checks carry no `expect`. */
export type TasksData = { lab_id: string; revision: number; editable: boolean; unsupported?: number; tasks: Task[] };

export type Evidence = { node_id: number; command: string; matched: boolean[]; excerpt: string; reason?: string };
export type StepProgress = {
  status?: Exclude<StepStatus, 'not_checked'>;
  checked_at?: number;
  reason?: string;
  evidence?: Evidence[];
  hints: HintLevel[];
};
export type Progress = { lab_id: string; tasks: Record<string, Record<string, StepProgress>> };
export type CheckResult = {
  task_id: number | string;
  step_id: number;
  status: 'done' | 'not_done' | 'error';
  reason: string | null;
  checked_at: number;
  evidence: Evidence[];
};
export type HintResult = { level: HintLevel; text: string; source: 'author' };

export const MAX_TASKS = 50;
export const MAX_STEPS = 20;
export const MAX_CHECKS = 8;
export const MAX_EXPECT = 8;

// ---------------------------------------------------------------------------
// API
// ---------------------------------------------------------------------------

function tasksPath(lab: string): string {
  const path = lab
    .replace(/^\/+/, '')
    .split('/')
    .map(encodeURIComponent)
    .join('/');
  return `/labs/${path}/tasks`;
}

export async function loadTasks(lab: string, includeHints = false, signal?: AbortSignal): Promise<TasksData> {
  const response = await apiRequest<TasksData>(`${tasksPath(lab)}${includeHints ? '?include_hints=1' : ''}`, {
    signal,
    retry: 0,
    suppressToast: true
  });
  return response.data;
}

export async function saveTasks(lab: string, tasks: Task[], revision: number): Promise<{ revision: number; tasks: number }> {
  const response = await apiRequest<{ revision: number; tasks: number }>(tasksPath(lab), {
    method: 'PUT',
    body: { tasks, revision },
    suppressToast: true
  });
  return response.data;
}

export async function loadProgress(lab: string, signal?: AbortSignal): Promise<Progress> {
  const response = await apiRequest<Progress>(`${tasksPath(lab)}/progress`, { signal, retry: 0, suppressToast: true });
  return response.data;
}

export async function resetProgress(lab: string): Promise<Progress> {
  const response = await apiRequest<Progress>(`${tasksPath(lab)}/progress/reset`, { method: 'POST', suppressToast: true });
  return response.data;
}

export async function checkStep(lab: string, taskId: number | string, stepId: number): Promise<CheckResult> {
  const response = await apiRequest<CheckResult>(`${tasksPath(lab)}/${taskId}/steps/${stepId}/check`, {
    method: 'POST',
    suppressToast: true
  });
  return response.data;
}

export async function requestHint(
  lab: string,
  taskId: number,
  stepId: number,
  level: HintLevel,
  confirm = false
): Promise<HintResult> {
  const response = await apiRequest<HintResult>(`${tasksPath(lab)}/${taskId}/steps/${stepId}/hint`, {
    method: 'POST',
    body: { level, ...(confirm ? { confirm: true } : {}) },
    suppressToast: true
  });
  return response.data;
}

// ---------------------------------------------------------------------------
// Practice faults (#564)
// ---------------------------------------------------------------------------

export type FaultState = 'active' | 'revealed' | 'restored' | 'gone';

/** A practice fault as the list shows it: never what it changed. */
export type Fault = {
  fault_id: string;
  task_id: string;
  title: string;
  node_id: number;
  node_name: string;
  state: FaultState;
  /** How many lines it typed and how many checks tell it is fixed. */
  lines: number;
  checks: number;
  /** The run failed after typing some of its lines: only part of the fault may be on the device. */
  partial?: boolean;
  created_by: string;
  created_at: string | null;
  snapshot_taken_at: string | null;
  revealed_at: string | null;
  restored_at: string | null;
};
export type RevealedFault = Omit<Fault, 'lines'> & {
  lines: string[];
  /** A partial fault: the indexes of the lines that reached the device, or null when unknown. */
  sent_lines?: number[] | null;
  node: { node_id: number; name: string };
};

function faultsPath(lab: string): string {
  return tasksPath(lab).replace(/\/tasks$/, '/faults');
}

export async function loadFaults(lab: string, signal?: AbortSignal): Promise<Fault[]> {
  const response = await apiRequest<{ lab_id: string; faults: Fault[] }>(faultsPath(lab), {
    signal,
    retry: 0,
    suppressToast: true
  });
  return response.data.faults;
}

/** The lines the fault typed. The server needs `confirm: true`: the panel asks first. */
export async function revealFault(lab: string, faultId: string): Promise<RevealedFault> {
  const response = await apiRequest<RevealedFault>(`${faultsPath(lab)}/${encodeURIComponent(faultId)}/reveal`, {
    method: 'POST',
    body: { confirm: true },
    suppressToast: true
  });
  return response.data;
}

/** Ask for a restore plan back to the checkpoint saved before the fault; it still needs the usual confirmation. */
export async function restoreFault(lab: string, faultId: string): Promise<AssistantConsoleRestorePlan> {
  const response = await apiRequest<{ plan: AssistantConsoleRestorePlan }>(
    `${faultsPath(lab)}/${encodeURIComponent(faultId)}/restore`,
    { method: 'POST', suppressToast: true }
  );
  return response.data.plan;
}

export const FAULT_STATE_TEXT: Record<FaultState, string> = {
  active: 'On the device',
  revealed: 'Revealed',
  restored: 'Restored',
  gone: 'Gone'
};

const FAULT_REASON_TEXT: Record<string, string> = {
  fault_gone: 'The lab or the node this fault was put on was replaced or removed, so it cannot be restored.',
  fault_restored: 'This fault was already restored.',
  node_not_running: 'The node is not running: start it before restoring it.',
  console_disabled: 'Console access for the assistant is turned off, so the node cannot be restored here.',
  mode_not_allowed: 'Restoring a node needs Review mode, which your account cannot use.',
  snapshot_unrestorable: 'The node’s console can no longer restore its checkpoint.',
  unavailable_in_sandbox: 'Node consoles are not reachable on this instance.',
  not_found: 'That practice fault no longer exists.'
};

/** Why a fault request failed, in words. */
export function describeFaultError(failure: unknown, fallback: string): string {
  const reason = (failure as { reason?: string } | null)?.reason;
  if (reason && FAULT_REASON_TEXT[reason]) return FAULT_REASON_TEXT[reason];
  return failure instanceof Error && failure.message ? failure.message : fallback;
}

/** Whether a task is a practice fault's (it has no hints and cannot be edited). */
export function isFaultTask(task: ListedTask): boolean {
  return typeof task.id === 'string' && task.id.startsWith('fault:');
}

// ---------------------------------------------------------------------------
// Presentation
// ---------------------------------------------------------------------------

export const STATUS_TEXT: Record<StepStatus, string> = {
  done: 'Done',
  not_done: 'Not done',
  error: 'Could not check',
  not_checked: 'Not checked'
};

const REASON_TEXT: Record<string, string> = {
  node_not_running: 'the node is not running',
  no_profile: 'the node has no supported console',
  console_disabled: 'console access is turned off for the assistant',
  command_not_read_only: 'the check command is not a read-only command',
  busy: 'the console is busy or in use',
  timeout: 'the check took too long',
  login_required: 'the console needs a saved sign-in',
  nested_session: 'the console is inside a session to another device',
  console_unavailable: 'the console is not available',
  output_truncated: 'the command output was cut off, so a pattern that must not appear cannot be confirmed'
};

/** A refusal reason in words; an unknown reason is shown as it is. */
export function describeReason(reason: string | null | undefined): string {
  if (!reason) return '';
  return REASON_TEXT[reason] ?? reason.replace(/_/g, ' ');
}

/** The status of a step from the caller's progress; `not_checked` when never checked. */
export function stepStatus(progress: Progress | null, taskId: number | string, stepId: number): StepStatus {
  return progress?.tasks?.[String(taskId)]?.[String(stepId)]?.status ?? 'not_checked';
}

export function stepProgress(progress: Progress | null, taskId: number | string, stepId: number): StepProgress | null {
  return progress?.tasks?.[String(taskId)]?.[String(stepId)] ?? null;
}

/** Steps with a status of `done`, and all steps, for a task's summary. */
export function taskCounts(task: ListedTask, progress: Progress | null): { done: number; total: number } {
  return {
    done: task.steps.filter((step) => stepStatus(progress, task.id, step.id) === 'done').length,
    total: task.steps.length
  };
}

/** Why "Check my work" cannot be pressed, or an empty string. */
export function checkBlockedReason(options: { consoleEnabled: boolean; assistantEnabled: boolean; hasChecks: boolean }): string {
  if (!options.hasChecks) return 'This step has no checks: only its author can confirm it.';
  if (!options.assistantEnabled) return 'The lab assistant is turned off.';
  if (!options.consoleEnabled) return 'Console access for the assistant is turned off, so a step cannot be checked.';
  return '';
}

// ---------------------------------------------------------------------------
// Editor
// ---------------------------------------------------------------------------

export function blankCheck(nodeId: number): TaskCheck {
  return { node_id: nodeId, command: '', expect: [{ pattern: '', present: true }], match: 'all' };
}

export function blankStep(tasks: Task[], task: Task | null): TaskStep {
  const used = (task?.steps ?? []).map((step) => step.id);
  return { id: Math.max(0, ...used) + 1, text: '', checks: [], hints: {} };
}

export function blankTask(tasks: Task[]): Task {
  const id = Math.max(0, ...tasks.map((task) => task.id)) + 1;
  return { id, title: '', body: '', steps: [{ id: 1, text: '', checks: [], hints: {} }] };
}

/** A deep copy the editor can change without touching the loaded list. */
export function cloneTasks(tasks: Task[]): Task[] {
  return JSON.parse(JSON.stringify(tasks)) as Task[];
}

export type DraftProblem = { path: string; message: string };

/**
 * The problems the form can see before it saves: required text, sizes and patterns that do not compile.
 * The server checks all of this again, and more (read-only commands, the nodes of the lab).
 */
export function draftProblems(tasks: Task[], nodeIds: number[]): DraftProblem[] {
  const problems: DraftProblem[] = [];
  const add = (path: string, message: string) => problems.push({ path, message });
  if (tasks.length > MAX_TASKS) add('tasks', `A lab holds at most ${MAX_TASKS} tasks.`);
  tasks.forEach((task, ti) => {
    const where = `Task ${ti + 1}`;
    if (!task.title.trim()) add(`tasks[${ti}].title`, `${where} needs a title.`);
    if (task.title.length > 200) add(`tasks[${ti}].title`, `${where}: the title is limited to 200 characters.`);
    if (task.body.length > 4000) add(`tasks[${ti}].body`, `${where}: the instructions are limited to 4000 characters.`);
    if (!task.steps.length) add(`tasks[${ti}].steps`, `${where} needs at least one step.`);
    if (task.steps.length > MAX_STEPS) add(`tasks[${ti}].steps`, `${where} holds at most ${MAX_STEPS} steps.`);
    task.steps.forEach((step, si) => {
      const at = `${where}, step ${si + 1}`;
      if (!step.text.trim()) add(`tasks[${ti}].steps[${si}].text`, `${at} needs text.`);
      if (step.text.length > 1000) add(`tasks[${ti}].steps[${si}].text`, `${at}: the text is limited to 1000 characters.`);
      if (step.checks.length > MAX_CHECKS) add(`tasks[${ti}].steps[${si}].checks`, `${at} holds at most ${MAX_CHECKS} checks.`);
      const hints = step.hints ?? {};
      if ((hints.nudge ?? '').length > 1000 || (hints.command ?? '').length > 1000) {
        add(`tasks[${ti}].steps[${si}].hints`, `${at}: a nudge or command hint is limited to 1000 characters.`);
      }
      if ((hints.solution ?? '').length > 4000) {
        add(`tasks[${ti}].steps[${si}].hints`, `${at}: a solution is limited to 4000 characters.`);
      }
      step.checks.forEach((check, ci) => {
        const here = `${at}, check ${ci + 1}`;
        const path = `tasks[${ti}].steps[${si}].checks[${ci}]`;
        if (!nodeIds.includes(check.node_id)) add(`${path}.node_id`, `${here}: choose a node of this lab.`);
        if (!check.command.trim()) add(`${path}.command`, `${here} needs a command.`);
        if (check.command.length > 200) add(`${path}.command`, `${here}: the command is limited to 200 characters.`);
        if (!check.expect.length) add(`${path}.expect`, `${here} needs at least one pattern.`);
        if (check.expect.length > MAX_EXPECT) add(`${path}.expect`, `${here} holds at most ${MAX_EXPECT} patterns.`);
        check.expect.forEach((expect, ei) => {
          const pattern = `${path}.expect[${ei}].pattern`;
          // Whether a pattern compiles is the server's call: it is a Python expression, and `(?i)` or
          // `(?P<name>…)` are valid there but not in the browser.
          if (!expect.pattern) {
            add(pattern, `${here}, pattern ${ei + 1} is empty.`);
          } else if (expect.pattern.length > 300) {
            add(pattern, `${here}, pattern ${ei + 1} is limited to 300 characters.`);
          }
        });
      });
    });
  });
  return problems;
}

/** Strip empty hint strings, as the server does, so an unchanged form saves an unchanged list. */
export function tidyTasks(tasks: Task[]): Task[] {
  return tasks.map((task) => ({
    ...task,
    steps: task.steps.map((step) => {
      const hints: TaskHints = {};
      for (const level of HINT_LEVELS) {
        const text = step.hints?.[level];
        if (text) hints[level] = text;
      }
      const { hints_available: _ignored, ...rest } = step;
      return { ...rest, hints };
    })
  }));
}

/**
 * Where a server refusal points, in words: `tasks[0].steps[1].checks[0].expect[0].pattern` becomes
 * "Task 1, step 2, check 1, pattern 1". An empty string when the path names nothing the form shows.
 */
export function describePath(path: string | null | undefined): string {
  if (!path) return '';
  const names: Record<string, string> = { tasks: 'Task', steps: 'step', checks: 'check', expect: 'pattern' };
  const parts: string[] = [];
  for (const match of path.matchAll(/(\w+)\[(\d+)\]/g)) {
    const name = names[match[1]];
    if (name) parts.push(`${name} ${Number(match[2]) + 1}`);
  }
  const field = path.split('.').pop() ?? '';
  const known: Record<string, string> = {
    title: 'title', body: 'instructions', text: 'text', node_id: 'node', command: 'command', pattern: '', hints: 'hints', match: 'match rule',
    id: 'id'
  };
  const last = known[field.replace(/\[\d+\]/g, '')] ?? '';
  return [parts.join(', '), last && !parts.at(-1)?.startsWith('pattern') ? last : ''].filter(Boolean).join(', ');
}
