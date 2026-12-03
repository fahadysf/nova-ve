// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Pure logic behind the console snippet entry points and the runner (#429):
 * when the canvas offers "Run snippet", how the typed-variable form is
 * checked field by field, what readiness an eligibility response means, and
 * how a run's steps and a request refusal are read.
 */

import { describe, expect, it } from 'vitest';
import { ApiError } from '$lib/api';
import {
  consoleRoleLabel,
  deriveSnippetForm,
  describePreviewFailure,
  describeStartFailure,
  nodeOffersSnippetRun,
  isOutOfScope,
  orderSnippetAllowlist,
  runnerStepStates,
  sameSnippetSet,
  savedSnippetsFirst,
  snippetChoiceLabel,
  snippetInputDefaults,
  snippetListOffered,
  snippetReadiness,
  snippetScopeProblems,
  templateSnippetOptions
} from '$lib/services/consoleSnippetUi';
import type {
  EligibleSnippets,
  NodeCatalogTemplate,
  NodeData,
  SnippetRun,
  SnippetRunStep,
  SnippetSummary,
  SnippetVariable
} from '$lib/types';

function variable(overrides: Partial<SnippetVariable> = {}): SnippetVariable {
  return {
    name: 'interface',
    type: 'string',
    description: null,
    default: null,
    required: true,
    min: null,
    max: null,
    min_length: null,
    max_length: null,
    pattern: null,
    ...overrides
  };
}

function summary(overrides: Partial<SnippetSummary> = {}): SnippetSummary {
  return {
    id: 'ios-running-config',
    name: 'Capture running configuration',
    description: null,
    revision: 'rev1',
    console: 'primary',
    images: null,
    captures: ['running-config'],
    variables: [],
    limits: { step_timeout: 30, run_timeout: 120, max_output_bytes: 1048576, settle_seconds: 0.5 },
    ...overrides
  };
}

function eligible(overrides: Partial<EligibleSnippets> = {}): EligibleSnippets {
  return {
    enabled: true,
    running: true,
    console_type: 'telnet',
    console_session: 'sess-1',
    console_attached: true,
    console_busy: false,
    runtime_generation: 'gen-1',
    reason: null,
    snippets: [summary()],
    ...overrides
  };
}

function node(overrides: Partial<NodeData> = {}): NodeData {
  return {
    id: 1,
    name: 'r1',
    type: 'qemu',
    template: 'iosv',
    image: 'iosv-15.6',
    console: 'telnet',
    status: 2,
    delay: 0,
    cpu: 1,
    ram: 512,
    ethernet: 1,
    left: 0,
    top: 0,
    icon: 'Router.png',
    interfaces: [],
    ...overrides
  };
}

function catalogEntry(console_snippets?: string[]): NodeCatalogTemplate {
  return {
    key: 'iosv',
    type: 'qemu',
    name: 'IOSv',
    description: '',
    defaults: {} as NodeCatalogTemplate['defaults'],
    images: [],
    icon_options: [],
    ...(console_snippets === undefined ? {} : { console_snippets })
  } as NodeCatalogTemplate;
}

describe('nodeOffersSnippetRun', () => {
  it('offers the action on a running node whose template allows snippets', () => {
    expect(nodeOffersSnippetRun(node(), 'primary', catalogEntry(['ios-running-config']))).toBe(true);
    // A catalog that has not loaded yet never hides the action.
    expect(nodeOffersSnippetRun(node(), 'primary', undefined)).toBe(true);
    expect(nodeOffersSnippetRun(node(), 'primary', catalogEntry())).toBe(true);
  });

  it('hides the action when the template allows nothing', () => {
    expect(nodeOffersSnippetRun(node(), 'primary', catalogEntry([]))).toBe(false);
  });

  it('needs a running node and a text console for that role', () => {
    expect(nodeOffersSnippetRun(node({ status: 0 }), 'primary', catalogEntry(['x']))).toBe(false);
    expect(nodeOffersSnippetRun(node({ transientStatus: 'starting' }), 'primary', catalogEntry(['x']))).toBe(false);
    expect(nodeOffersSnippetRun(node({ console: 'vnc' }), 'primary', catalogEntry(['x']))).toBe(false);
    expect(nodeOffersSnippetRun(node(), 'second', catalogEntry(['x']))).toBe(false);
    expect(nodeOffersSnippetRun(node({ secondConsole: 'vnc' }), 'second', catalogEntry(['x']))).toBe(false);
    expect(nodeOffersSnippetRun(node({ secondConsole: 'rdp' }), 'second', catalogEntry(['x']))).toBe(false);
    expect(nodeOffersSnippetRun(node({ secondConsole: 'telnet' }), 'second', catalogEntry(['x']))).toBe(true);
  });

  it('names the two console roles the way the UI shows them', () => {
    expect(consoleRoleLabel('primary')).toBe('primary console');
    expect(consoleRoleLabel('second')).toBe('2nd console');
  });
});

describe('deriveSnippetForm', () => {
  it('starts every field at its default and leaves required fields empty', () => {
    const definition = summary({
      variables: [
        variable({ name: 'interface', default: 'GigabitEthernet0/0', required: false }),
        variable({ name: 'vlan', type: 'integer' })
      ]
    });
    expect(snippetInputDefaults(definition.variables)).toEqual({ interface: 'GigabitEthernet0/0', vlan: '' });
    const state = deriveSnippetForm(definition, snippetInputDefaults(definition.variables));
    expect(state.valid).toBe(false);
    expect(state.errors).toEqual({ vlan: 'Enter a value for vlan.' });
  });

  it('returns typed values and applies a default to a field left alone', () => {
    const definition = summary({
      variables: [
        variable({ name: 'interface', default: 'GigabitEthernet0/0', required: false }),
        variable({ name: 'count', type: 'integer', default: 3, required: false })
      ]
    });
    const state = deriveSnippetForm(definition, { interface: ' Gi0/1 ', count: '' });
    expect(state.valid).toBe(true);
    expect(state.errors).toEqual({});
    expect(state.values).toEqual({ interface: 'Gi0/1', count: 3 });
  });

  it('reports a bad number at its field instead of quietly using its default', () => {
    const definition = summary({
      variables: [variable({ name: 'count', type: 'integer', default: 3, required: false, min: 1, max: 10 })]
    });
    const text = deriveSnippetForm(definition, { count: 'abc' });
    expect(text.valid).toBe(false);
    expect(text.errors).toEqual({ count: 'Enter a whole number.' });
    expect(text.fields[0].problem).toBe('Enter a whole number.');

    const tooLarge = deriveSnippetForm(definition, { count: '11' });
    expect(tooLarge.valid).toBe(false);
    expect(tooLarge.errors).toEqual({ count: 'Must be at most 10.' });

    const unsafe = deriveSnippetForm(definition, { count: '99999999999999999999' });
    expect(unsafe.valid).toBe(false);
    expect(unsafe.errors.count).toBe('Enter a smaller whole number.');

    expect(deriveSnippetForm(definition, { count: '10' }).values).toEqual({ count: 10 });
  });

  it('rejects a float that is not finite and a string that is not one token', () => {
    const definition = summary({
      variables: [
        variable({ name: 'ratio', type: 'float', required: false }),
        variable({ name: 'interface' })
      ]
    });
    expect(deriveSnippetForm(definition, { ratio: '1e999', interface: 'Gi0/0' }).errors.ratio).toBe('Enter a number.');
    expect(deriveSnippetForm(definition, { ratio: '1.5', interface: 'Gi 0/0' }).errors.interface).toBe(
      'Use only letters, digits and . _ : / -'
    );
    expect(deriveSnippetForm(definition, { ratio: '1.5', interface: 'Gi0/0\r\nreload' }).valid).toBe(false);
  });

  it('enforces the declared string pattern and length', () => {
    const pattern = summary({ variables: [variable({ name: 'vlan_name', pattern: 'v[0-9]+' })] });
    expect(deriveSnippetForm(pattern, { vlan_name: 'v10' }).valid).toBe(true);
    expect(deriveSnippetForm(pattern, { vlan_name: 'v10x' }).errors.vlan_name).toBe('Does not match the required format.');

    const length = summary({ variables: [variable({ name: 'code', min_length: 3, max_length: 4 })] });
    expect(deriveSnippetForm(length, { code: 'ab' }).errors.code).toBe('Use at least 3 characters.');
    expect(deriveSnippetForm(length, { code: 'abcde' }).errors.code).toBe('Use at most 4 characters.');
  });

  it('names the type and limits of each field and is empty without a definition', () => {
    const definition = summary({
      variables: [
        variable({ name: 'count', type: 'integer', min: 1, max: 10, required: false }),
        variable({ name: 'ratio', type: 'float', min: 0, required: false }),
        variable({ name: 'iface' })
      ]
    });
    expect(deriveSnippetForm(definition, {}).fields.map((field) => field.constraint)).toEqual([
      'whole number, 1 to 10',
      'number, at least 0',
      'One word: letters, digits and . _ : / -'
    ]);
    expect(deriveSnippetForm(null, { anything: 'x' })).toEqual({ fields: [], values: {}, errors: {}, valid: true });
  });
});

describe('snippetReadiness', () => {
  it('is ready only when the server named this console session and runtime', () => {
    expect(snippetReadiness(eligible())).toMatchObject({ tone: 'ready', ready: true, polling: false });
    expect(snippetReadiness(eligible({ console_session: null })).ready).toBe(false);
    expect(snippetReadiness(eligible({ runtime_generation: null })).ready).toBe(false);
  });

  it('waits while the console is attaching, then asks for a manual check', () => {
    const waiting = eligible({ console_attached: false, console_session: null });
    expect(snippetReadiness(waiting, { attach: true, busy: true })).toMatchObject({
      tone: 'waiting', text: 'Waiting for the console to attach…', ready: false, polling: true
    });
    expect(snippetReadiness(waiting, { attach: false, busy: true })).toMatchObject({
      tone: 'waiting', polling: false, hint: 'Open the built-in console for this node first.'
    });
  });

  it('reports a busy console and keeps checking while it may', () => {
    const busy = eligible({ console_busy: true });
    expect(snippetReadiness(busy, { attach: true, busy: true })).toMatchObject({
      tone: 'busy', text: 'Another snippet is already running on this console.', ready: false, polling: true
    });
    expect(snippetReadiness(busy, { attach: true, busy: false }).polling).toBe(false);
  });

  it.each([
    ['feature_disabled', { enabled: false, reason: 'feature_disabled' }],
    ['node_stopped', { running: false, reason: 'node_stopped' }],
    ['console_not_telnet', { console_type: 'vnc', reason: 'console_not_telnet' }],
    ['console_unavailable', { reason: 'console_unavailable' }],
    ['no_snippets', { reason: 'no_snippets', snippets: [] }],
    ['no_snippets', { snippets: [] }]
  ] as const)('blocks with the standard text for %s', (reason, overrides) => {
    const state = snippetReadiness(eligible(overrides));
    expect(state).toMatchObject({ tone: 'blocked', ready: false, polling: false });
    expect(state.text).not.toBe('');
    if (reason === 'no_snippets') expect(state.text).toBe('No snippets are enabled for this node.');
  });
});

describe('runnerStepStates', () => {
  const step = (index: number, command: string | null): SnippetRunStep =>
    ({ index, kind: command === null ? 'wait' : 'command', command, seconds: command === null ? 2 : null, capture: null, when_mode: null });

  it('marks what was sent, the step in flight and what is left', () => {
    const run = {
      status: 'running', current_step: 3,
      plan: [step(0, 'terminal length 0'), step(1, null), step(2, 'show run'), step(3, 'end')],
      sent: [{ index: 0, status: 'done' }, { index: 1, status: 'done' }]
    } as unknown as SnippetRun;
    expect(runnerStepStates(run)).toEqual(['done', 'done', 'current', 'pending']);
  });

  it('shows the failed step once the run is over', () => {
    const run = {
      status: 'failed', current_step: null,
      plan: [step(0, 'terminal length 0'), step(1, 'show run'), step(2, 'end')],
      sent: [{ index: 0, status: 'done' }, { index: 1, status: 'failed' }]
    } as unknown as SnippetRun;
    expect(runnerStepStates(run)).toEqual(['done', 'failed', 'pending']);
  });

  it('keeps the in-flight step current while running, and unconfirmed once the run has ended', () => {
    const plan = [step(0, 'terminal length 0'), step(1, 'show run'), step(2, 'end')];
    const inFlight = {
      status: 'running', current_step: 2, plan,
      sent: [{ index: 0, status: 'done' }, { index: 1, status: 'pending' }]
    } as unknown as SnippetRun;
    expect(runnerStepStates(inFlight)).toEqual(['done', 'current', 'pending']);
    // The run was cancelled while that command was in flight: nobody confirmed it.
    const cancelled = { ...inFlight, status: 'cancelled', current_step: null } as unknown as SnippetRun;
    expect(runnerStepStates(cancelled)).toEqual(['done', 'unconfirmed', 'pending']);
    const interrupted = {
      ...cancelled, status: 'interrupted',
      sent: [{ index: 0, status: 'done' }, { index: 1, status: 'unknown' }]
    } as unknown as SnippetRun;
    expect(runnerStepStates(interrupted)).toEqual(['done', 'unconfirmed', 'pending']);
  });
});

describe('template allowlist helpers', () => {
  const library = {
    snippets: [
      { id: 'ios-running-config', name: 'Capture running configuration', console: 'primary' },
      { id: 'iox-config', name: 'IOX config', console: 'second' }
    ]
  };

  it('offers one option per definition plus ids the library no longer has', () => {
    const options = templateSnippetOptions(library as never, ['ios-running-config', 'gone', 'gone']);
    expect(options).toEqual([
      { id: 'ios-running-config', label: 'Capture running configuration', detail: 'primary console', note: '', missing: false },
      { id: 'iox-config', label: 'IOX config', detail: '2nd console', note: '2nd console', missing: false },
      { id: 'gone', label: 'gone', detail: '', note: 'not in library', missing: true }
    ]);
  });

  it('falls back to the template allowlist when the library is missing or malformed', () => {
    expect(templateSnippetOptions(null, ['a'])).toEqual([{ id: 'a', label: 'a', detail: '', note: '', missing: true }]);
    expect(templateSnippetOptions({} as never, ['a']).map((option) => option.id)).toEqual(['a']);
    expect(templateSnippetOptions(library as never, [])).toHaveLength(2);
  });

  it('moves the saved selections to the front without reordering either group', () => {
    const options = templateSnippetOptions(library as never, ['iox-config', 'gone']);
    expect(savedSnippetsFirst(options, ['gone', 'iox-config']).map((option) => option.id)).toEqual([
      'iox-config', 'gone', 'ios-running-config'
    ]);
    expect(savedSnippetsFirst(options, [])).toEqual(options);
  });

  it('compares allowlists as sets and orders a payload without duplicates', () => {
    expect(sameSnippetSet(['b', 'a'], ['a', 'b'])).toBe(true);
    expect(sameSnippetSet(['a'], ['a', 'b'])).toBe(false);
    expect(sameSnippetSet([], [])).toBe(true);
    expect(orderSnippetAllowlist(['c', 'a', 'c'], ['a', 'b', 'c'])).toEqual(['a', 'c']);
    expect(orderSnippetAllowlist(['z'], ['a'])).toEqual(['z']);
  });
});

describe('request failures', () => {
  const refusal = (reason: string, message = 'Server text.', extra: { field?: string } = {}) =>
    new ApiError(message, { statusCode: 409, reason, ...extra });

  it.each([
    'console_busy', 'console_not_attached', 'console_replaced', 'runtime_changed',
    'snippet_ineligible', 'feature_disabled', 'node_stopped', 'stale_revision'
  ])('asks for a fresh eligibility check after a %s refusal', (reason) => {
    const failure = describeStartFailure(refusal(reason));
    expect(failure.refresh).toBe(true);
    expect(failure.field).toBe('');
    if (reason === 'stale_revision') {
      expect(failure.message).toBe('The snippet definition changed. Refresh the preview, then start again.');
    } else {
      expect(failure.message).toBe('Server text.');
    }
  });

  it('blames the field the server named for invalid variables', () => {
    const failure = describeStartFailure(refusal('invalid_variables', 'interface has a problem.', { field: 'interface' }));
    expect(failure).toEqual({ message: 'interface has a problem.', field: 'interface', refresh: false });
  });

  it('passes other errors through without a refresh', () => {
    expect(describeStartFailure(new Error('Boom.'))).toEqual({ message: 'Boom.', field: '', refresh: false });
    expect(describeStartFailure('nope')).toEqual({ message: 'Could not start the snippet.', field: '', refresh: false });
    expect(describePreviewFailure(new Error('Boom.'))).toEqual({ message: 'Boom.', field: '', refresh: false });
    expect(describePreviewFailure('nope').message).toBe('Could not preview the commands.');
  });
});

describe('Show all (#463)', () => {
  const elsewhere = summary({ id: 'show-clock', name: 'Clock', images: ['veos*'], out_of_scope: ['template', 'image'] });

  it('is offered only where the console itself can run snippets', () => {
    expect(snippetListOffered(eligible())).toBe(true);
    expect(snippetListOffered(eligible({ reason: 'no_snippets', snippets: [] }))).toBe(true);
    expect(snippetListOffered(eligible({ enabled: false, reason: 'feature_disabled' }))).toBe(false);
    expect(snippetListOffered(eligible({ running: false, reason: 'node_stopped' }))).toBe(false);
    expect(snippetListOffered(eligible({ console_type: 'vnc', reason: 'console_not_telnet' }))).toBe(false);
    expect(snippetListOffered(eligible({ reason: 'console_unavailable' }))).toBe(false);
  });

  it('points at the checkbox when the filtered list is empty, and says when there is nothing at all', () => {
    const empty = eligible({ reason: 'no_snippets', snippets: [] });
    expect(snippetReadiness(empty).hint).toContain('Show all');
    expect(snippetReadiness(empty, { attach: true, busy: true }, true)).toMatchObject({
      tone: 'blocked', text: 'The library has no snippets for this console.', hint: ''
    });
  });

  it('names why a definition is out of scope', () => {
    expect(isOutOfScope(summary())).toBe(false);
    expect(isOutOfScope(summary({ out_of_scope: [] }))).toBe(false);
    expect(isOutOfScope(elsewhere)).toBe(true);
    expect(snippetScopeProblems(elsewhere)).toEqual([
      "The node's template does not allow this snippet.",
      "It is written for images matching veos*, not this node's image."
    ]);
  });

  it('labels a choice with its scope, and with its id when the name is shared', () => {
    const twin = summary({ id: 'my-clock', name: 'Clock' });
    expect(snippetChoiceLabel(summary(), [summary(), elsewhere])).toBe('Capture running configuration');
    expect(snippetChoiceLabel(elsewhere, [elsewhere])).toBe('Clock (out of scope)');
    expect(snippetChoiceLabel(elsewhere, [elsewhere, twin])).toBe('Clock · show-clock (out of scope)');
  });
});
