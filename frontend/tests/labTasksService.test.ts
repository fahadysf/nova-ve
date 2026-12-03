// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/** Guided tasks (#564): the pure helpers of the task panel and its editor, and the shape of the requests. */

import { beforeEach, describe, expect, it, vi } from 'vitest';

const apiRequest = vi.fn();
vi.mock('$lib/api', () => ({ apiRequest: (...args: unknown[]) => apiRequest(...args), ApiError: class extends Error {} }));

import {
  blankTask,
  checkBlockedReason,
  checkStep,
  describePath,
  describeReason,
  draftProblems,
  loadTasks,
  requestHint,
  saveTasks,
  stepStatus,
  taskCounts,
  tidyTasks,
  type Progress,
  type Task
} from '$lib/services/labTasks';

function task(overrides: Partial<Task> = {}): Task {
  return {
    id: 1,
    title: 'Bring up OSPF',
    body: '',
    steps: [
      {
        id: 1,
        text: 'Check neighbors',
        checks: [{ node_id: 1, command: 'show ip ospf neighbor', expect: [{ pattern: 'FULL', present: true }], match: 'all' }],
        hints: { nudge: 'Look' }
      },
      { id: 2, text: 'Write it down', checks: [], hints: {} }
    ],
    ...overrides
  };
}

const progress: Progress = { lab_id: 'x', tasks: { '1': { '1': { status: 'done', hints: [] } } } };

beforeEach(() => apiRequest.mockReset().mockResolvedValue({ data: {} }));

describe('requests', () => {
  it('builds lab paths and sends only what the server accepts', async () => {
    await loadTasks('/team/a b.json', true);
    expect(apiRequest.mock.calls[0][0]).toBe('/labs/team/a%20b.json/tasks?include_hints=1');
    await saveTasks('team/a.json', [task()], 7);
    expect(apiRequest.mock.calls[1][1]).toMatchObject({ method: 'PUT', body: { tasks: [task()], revision: 7 } });
    await checkStep('team/a.json', 1, 2);
    expect(apiRequest.mock.calls[2][0]).toBe('/labs/team/a.json/tasks/1/steps/2/check');
    expect(apiRequest.mock.calls[2][1]).toEqual({ method: 'POST', suppressToast: true });
    await requestHint('team/a.json', 1, 2, 'nudge');
    expect(apiRequest.mock.calls[3][1].body).toEqual({ level: 'nudge' });
    await requestHint('team/a.json', 1, 2, 'solution', true);
    expect(apiRequest.mock.calls[4][1].body).toEqual({ level: 'solution', confirm: true });
  });
});

describe('presentation', () => {
  it('reads a step status from progress, never from the task', () => {
    expect(stepStatus(progress, 1, 1)).toBe('done');
    expect(stepStatus(progress, 1, 2)).toBe('not_checked');
    expect(stepStatus(null, 1, 1)).toBe('not_checked');
    expect(taskCounts(task(), progress)).toEqual({ done: 1, total: 2 });
  });

  it('names a reason in words and passes an unknown one through', () => {
    expect(describeReason('node_not_running')).toBe('the node is not running');
    expect(describeReason('something_new')).toBe('something new');
    expect(describeReason(null)).toBe('');
  });

  it('says why a check cannot be pressed', () => {
    expect(checkBlockedReason({ consoleEnabled: true, assistantEnabled: true, hasChecks: true })).toBe('');
    expect(checkBlockedReason({ consoleEnabled: false, assistantEnabled: true, hasChecks: true })).toMatch(/Console access/);
    expect(checkBlockedReason({ consoleEnabled: true, assistantEnabled: true, hasChecks: false })).toMatch(/no checks/);
  });
});

describe('the editor form', () => {
  it('accepts a complete task', () => {
    expect(draftProblems([task()], [1, 2])).toEqual([]);
  });

  it('names every problem it can see before saving', () => {
    const broken = task({ title: ' ' });
    broken.steps[0].text = '';
    broken.steps[0].checks[0] = { node_id: 9, command: '', expect: [{ pattern: '(?i)full', present: true }], match: 'all' };
    const messages = draftProblems([broken], [1]).map((problem) => problem.message);
    expect(messages).toEqual(
      expect.arrayContaining([
        expect.stringMatching(/needs a title/),
        expect.stringMatching(/step 1 needs text/),
        expect.stringMatching(/choose a node/),
        expect.stringMatching(/needs a command/)
      ])
    );
  });

  it('leaves the compiling of a pattern to the server (Python syntax is not a browser error)', () => {
    const python = task();
    python.steps[0].checks[0].expect = [{ pattern: '(?i)(?P<state>full)', present: true }];
    expect(draftProblems([python], [1])).toEqual([]);
  });

  it('enforces the counts the server enforces', () => {
    const many = Array.from({ length: 51 }, (_, index) => task({ id: index + 1 }));
    expect(draftProblems(many, [1]).map((problem) => problem.path)).toContain('tasks');
    const empty = task();
    empty.steps = [];
    expect(draftProblems([empty], [1])[0].path).toBe('tasks[0].steps');
    const long = task();
    long.steps[0].checks[0].expect = [{ pattern: 'x'.repeat(301), present: true }];
    expect(draftProblems([long], [1])[0].message).toMatch(/limited to 300/);
  });

  it('starts new tasks and steps with fresh ids, and saves hints without empty strings', () => {
    expect(blankTask([task({ id: 4 })]).id).toBe(5);
    const form = task();
    form.steps[0].hints = { nudge: 'Look', command: '', solution: '' };
    expect(tidyTasks([form])[0].steps[0].hints).toEqual({ nudge: 'Look' });
  });
});

describe('where a refusal points', () => {
  it('turns a server path into words', () => {
    expect(describePath('tasks[0].steps[1].checks[0].expect[0].pattern')).toBe('Task 1, step 2, check 1, pattern 1');
    expect(describePath('tasks[2].steps[0].checks[1].command')).toBe('Task 3, step 1, check 2, command');
    expect(describePath('tasks[0].title')).toBe('Task 1, title');
    expect(describePath('tasks')).toBe('');
    expect(describePath(undefined)).toBe('');
  });
});
