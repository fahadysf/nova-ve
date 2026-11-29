// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// Pure helpers behind the snippet surfaces (#429): the run-history filters
// and step states, and the definition editor's starting YAML and local checks.

import { describe, expect, it } from 'vitest';

import {
  filterSnippetRuns,
  hasRunFilter,
  NO_RUN_FILTERS,
  planStepLabel,
  planStepStates,
  snippetNodeOptions,
  snippetOptions,
  snippetRunSeconds,
  snippetRunTime
} from '../src/lib/services/snippetRunHistory';
import {
  describeSnippetConsole,
  kibLabel,
  NEW_SNIPPET_YAML,
  snippetImportProblem,
  snippetLimitsLine,
  snippetYamlProblem
} from '../src/lib/services/snippetLibrary';
import type { SnippetRun, SnippetRunStep } from '../src/lib/types';

function step(index: number, patch: Partial<SnippetRunStep> = {}): SnippetRunStep {
  return { index, kind: 'command', command: `command ${index}`, seconds: null, capture: null, when_mode: null, ...patch };
}

function run(overrides: Partial<SnippetRun> = {}): SnippetRun {
  return {
    id: 'a'.repeat(32),
    lab_id: 'lab',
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
    finished_at: '2026-11-29T10:00:42Z',
    current_step: null,
    step_count: 1,
    plan: [step(0)],
    sent: [{ index: 0, status: 'done' }],
    variables: {},
    artifacts: [],
    pending_capture: null,
    unresolved_settings: [],
    ...overrides
  };
}

describe('run history filters (#429)', () => {
  // Newest first, as the API lists them.
  const HISTORY = [
    run({ id: 'a', node_id: 1, node_name: 'r1', snippet_id: 'a', snippet_name: 'Alpha renamed', status: 'running' }),
    run({ id: 'b', node_id: 1, node_name: 'r1-old', snippet_id: 'a', snippet_name: 'Alpha', status: 'succeeded' }),
    run({ id: 'c', node_id: 2, node_name: 'sw1', snippet_id: 'b', snippet_name: 'Beta', status: 'failed' })
  ];

  it('pass everything through when no filter is set', () => {
    expect(NO_RUN_FILTERS).toEqual({ node: '', snippet: '', status: '' });
    expect(hasRunFilter(NO_RUN_FILTERS)).toBe(false);
    expect(filterSnippetRuns(HISTORY, NO_RUN_FILTERS)).toEqual(HISTORY);
  });

  it('narrow by node, snippet and status together, keeping the listed order', () => {
    expect(hasRunFilter({ node: '', snippet: '', status: 'failed' })).toBe(true);
    expect(filterSnippetRuns(HISTORY, { node: '1', snippet: '', status: '' }).map((entry) => entry.id)).toEqual(['a', 'b']);
    expect(filterSnippetRuns(HISTORY, { node: '1', snippet: 'a', status: 'running' }).map((entry) => entry.id)).toEqual(['a']);
    expect(filterSnippetRuns(HISTORY, { node: '2', snippet: 'a', status: '' })).toEqual([]);
    expect(filterSnippetRuns(HISTORY, { node: '3', snippet: '', status: '' })).toEqual([]);
  });

  it('offer one option per id, labelled with the most recent name and sorted by it', () => {
    // Runs arrive newest first: the first occurrence of a node or snippet id wins.
    expect(snippetNodeOptions(HISTORY)).toEqual([
      ['1', 'r1'],
      ['2', 'sw1']
    ]);
    expect(snippetOptions(HISTORY)).toEqual([
      ['a', 'Alpha renamed'],
      ['b', 'Beta']
    ]);
    expect(snippetNodeOptions([run({ node_id: 7, node_name: '' })])).toEqual([['7', 'Node 7']]);
    expect(snippetOptions([run({ snippet_id: 'x', snippet_name: '' })])).toEqual([['x', 'x']]);
    expect(snippetOptions([])).toEqual([]);
  });
});

describe('planned steps against sent steps (#429)', () => {
  const plan = [
    step(0, { command: 'end', when_mode: 'config' }),
    step(1, { command: 'terminal length 0' }),
    step(2, { command: 'show running-config', capture: 'running-config' }),
    step(3, { kind: 'wait', command: null, seconds: 2 })
  ];

  it('maps by the step index, not by position in the array', () => {
    expect(planStepStates({ plan, sent: [{ index: 1, status: 'done' }], status: 'running' })).toEqual([
      'not_sent',
      'sent',
      'not_sent',
      'not_sent'
    ]);
    expect(planStepStates({ plan, sent: [{ index: 2, status: 'failed' }], status: 'failed' })).toEqual([
      'not_sent',
      'not_sent',
      'failed',
      'not_sent'
    ]);
  });

  it('calls a conditional step left out of a successful run skipped, but only then', () => {
    const sent = [
      { index: 1, status: 'done' as const },
      { index: 2, status: 'done' as const },
      { index: 3, status: 'done' as const }
    ];
    expect(planStepStates({ plan, sent, status: 'succeeded' })).toEqual(['skipped', 'sent', 'sent', 'sent']);
    // The same un-sent step in a failed or still-running run was simply never reached.
    expect(planStepStates({ plan, sent: sent.slice(0, 1), status: 'failed' })).toEqual(['not_sent', 'sent', 'not_sent', 'not_sent']);
    expect(planStepStates({ plan, sent: [], status: 'running' })).toEqual(['not_sent', 'not_sent', 'not_sent', 'not_sent']);
  });

  it('names each state', () => {
    expect(['sent', 'failed', 'skipped', 'not_sent'].map(planStepLabel)).toEqual(['Sent', 'Failed', 'Skipped', 'Not sent']);
  });

  it('reports a dispatched command the run never confirmed as unconfirmed, not "not sent"', () => {
    // A cancel, disconnect or restart while the step was in flight: the backend
    // leaves it `unknown` (or, on an older record, `pending`).
    expect(
      planStepStates({ plan, sent: [{ index: 1, status: 'done' }, { index: 2, status: 'unknown' }], status: 'cancelled' })
    ).toEqual(['not_sent', 'sent', 'unconfirmed', 'not_sent']);
    expect(
      planStepStates({ plan, sent: [{ index: 2, status: 'pending' }], status: 'interrupted' })
    ).toEqual(['not_sent', 'not_sent', 'unconfirmed', 'not_sent']);
    // While the run is going, `pending` is simply the step in flight.
    expect(planStepStates({ plan, sent: [{ index: 2, status: 'pending' }], status: 'running' })).toEqual([
      'not_sent', 'not_sent', 'not_sent', 'not_sent'
    ]);
    expect(planStepLabel('unconfirmed')).toBe('Unconfirmed');
  });
});

describe('run times (#429)', () => {
  it('give the whole seconds a finished run took, and nothing while it runs', () => {
    expect(snippetRunSeconds(run())).toBe(42);
    expect(snippetRunSeconds(run({ finished_at: null }))).toBeNull();
    expect(snippetRunSeconds(run({ finished_at: 'not a date' }))).toBeNull();
    // Clock skew never produces a negative duration.
    expect(snippetRunSeconds(run({ finished_at: '2026-11-29T09:59:00Z' }))).toBe(0);
  });

  it('format a timestamp locally, or show the raw value when it does not parse', () => {
    expect(snippetRunTime('2026-11-29T10:00:00Z')).toBe(new Date('2026-11-29T10:00:00Z').toLocaleString());
    expect(snippetRunTime('yesterday')).toBe('yesterday');
  });
});

describe('definition editor checks (#429)', () => {
  it('starts a new definition from a complete, documented example', () => {
    expect(NEW_SNIPPET_YAML).toMatch(/^version: 1\n/);
    for (const key of ['id:', 'name:', 'console:', 'variables:', 'prompt:', 'errors:', 'steps:', 'capture:', 'restore:']) {
      expect(NEW_SNIPPET_YAML, key).toContain(key);
    }
    // A typed variable with a default, used by a command — never a credential.
    expect(NEW_SNIPPET_YAML).toContain('{{interface}}');
    expect(NEW_SNIPPET_YAML).toContain('default: GigabitEthernet0/0');
    expect(NEW_SNIPPET_YAML).not.toMatch(/password|enable secret|login/i);
    // The prompt keeps its regex escapes literally for the YAML single-quoted scalar.
    expect(NEW_SNIPPET_YAML).toContain(String.raw`prompt: '(?m)^[A-Za-z0-9_.-]+#[ \t]*$'`);
    // A tab inside a character class stays one character, not an escaped pair of glyphs.
    expect(NEW_SNIPPET_YAML).not.toContain('\t');
  });

  it('refuse an empty or oversized definition before the server is asked', () => {
    expect(snippetYamlProblem('', 65536)).toBe('Paste a snippet definition in YAML.');
    expect(snippetYamlProblem(' \n\t', 65536)).toBe('Paste a snippet definition in YAML.');
    expect(snippetYamlProblem('version: 1', 65536)).toBe('');
    expect(snippetYamlProblem('version: 1', null)).toBe('');
    expect(snippetYamlProblem('é'.repeat(32769), 65536)).toBe('The definition is larger than the 64 KiB limit.');
    // The limit counts bytes, not characters.
    expect(snippetYamlProblem('é'.repeat(32768), 65536)).toBe('');
  });

  it('describe the console role and the limits in one line', () => {
    expect(describeSnippetConsole('primary')).toBe('Primary console');
    expect(describeSnippetConsole('second')).toBe('Second console');
    expect(kibLabel(65536)).toBe('64 KiB');
    expect(kibLabel(1536)).toBe('2 KiB');
    expect(snippetLimitsLine({ max_file_bytes: 65536, max_definitions: 256, max_import_documents: 64 })).toBe(
      'up to 256 custom definitions, 64 KiB per file, 64 documents per import'
    );
    expect(snippetLimitsLine(null)).toBe('');
  });

  it('refuse an empty or oversized import before it is uploaded', () => {
    expect(snippetImportProblem(undefined, 65536)).toBe('');
    expect(snippetImportProblem(new File(['version: 1'], 'one.yml'), 65536)).toBe('');
    expect(snippetImportProblem(new File([''], 'empty.yml'), 65536)).toBe('Choose a non-empty YAML file.');
    expect(snippetImportProblem(new File([new Uint8Array(65537)], 'big.yml'), 65536)).toBe(
      'Imports must be 64 KiB or smaller.'
    );
    // Exactly at the limit is fine, and without a known limit the server decides.
    expect(snippetImportProblem(new File([new Uint8Array(65536)], 'edge.yml'), 65536)).toBe('');
    expect(snippetImportProblem(new File([new Uint8Array(999999)], 'big.yml'), null)).toBe('');
  });
});
