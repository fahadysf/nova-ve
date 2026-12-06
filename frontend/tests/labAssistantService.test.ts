// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Lab assistant service (#438): the typed client of `/api/lab-assistant`, its
 * event stream, and the presentation helpers the panel and the canvas
 * overlay share.
 *
 * 1. every call is same-origin and quiet, an apply sends only the plan id, and
 *    no function accepts a model endpoint;
 * 2. the stream hands parsed events to the panel, reports a refused stream
 *    once and stops cleanly;
 * 3. a plan is applicable only while proposed, fresh and not stale; the
 *    overlay geometry places a new lab beside the one on screen and draws a
 *    layout plan's moves where they land.
 */

import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api';
import { consoleConfigPlan, consoleConfigRunResult, REVIEW_PLAN_ID, editPlan, layoutPlan, linkPlan, plan, reviewEditPlan, status, turn, usage } from './labAssistantFixtures';

const apiRequest = vi.fn();

vi.mock('$lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/api')>();
  return { ...actual, apiRequest: (...args: unknown[]) => apiRequest(...args) };
});

import {
  ASSISTANT_NODE_HEIGHT,
  ASSISTANT_NODE_WIDTH,
  ASSISTANT_PREVIEW_GAP,
  applyAssistantPlan,
  cancelAssistantTurn,
  describeApplyError,
  describeBlockedReason,
  describeDesignErrors,
  describePlanEffects,
  describeTurnFailure,
  describeUsage,
  discardAssistantPlan,
  formatCountdown,
  consoleConfigRun,
  formatSettingValue,
  redactedConfigLine,
  displayStepArgs,
  displayStepResult,
  configLineParts,
  isReviewPlan,
  linkSettingChanges,
  loadAssistantConversation,
  loadLabAssistantStatus,
  loadAssistantPlan,
  planIsApplicable,
  planIsExpired,
  planLabName,
  planOutlivedRevision,
  planSecondsLeft,
  planOverlayGeometry,
  planOverlayOrigin,
  planTargetPath,
  readStoredConversation,
  refreshAssistantPlan,
  startAssistantTurn,
  noticeFromEvent,
  replyText,
  stepFromEvent,
  STEP_STATUS_TEXT,
  usableMode,
  storeConversation,
  subscribeAssistantTurn,
  upsertStep,
  type AssistantEventHandlers,
  type EventSourceLike
} from '$lib/services/labAssistant';

function reply<T>(data: T) {
  return { code: 200, status: 'success', message: 'ok', data };
}

class FakeEventSource implements EventSourceLike {
  readyState = 0;
  lastEventId = '';
  closed = false;
  onerror: ((this: unknown, event: Event) => void) | null = null;
  private listeners = new Map<string, Array<(event: MessageEvent) => void>>();

  constructor(public url: string) {}

  addEventListener(type: string, listener: (event: MessageEvent) => void): void {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  close(): void {
    this.closed = true;
    this.readyState = 2;
  }

  emit(type: string, data: unknown, id = '1'): void {
    this.lastEventId = id;
    for (const listener of this.listeners.get(type) ?? []) {
      listener({ data: JSON.stringify(data) } as MessageEvent);
    }
  }

  listenerCount(type: string): number {
    return (this.listeners.get(type) ?? []).length;
  }
}

beforeEach(() => {
  apiRequest.mockReset();
  apiRequest.mockResolvedValue(reply({}));
});

describe('labAssistant client', () => {
  it('reads the status for the selected lab quietly', async () => {
    apiRequest.mockResolvedValue(reply(status()));
    const controller = new AbortController();
    const data = await loadLabAssistantStatus('team/existing.json', controller.signal);
    expect(data.enabled).toBe(true);
    expect(apiRequest).toHaveBeenCalledWith(
      '/api/lab-assistant/status?lab=team%2Fexisting.json',
      expect.objectContaining({ signal: controller.signal, retry: 0, suppressToast: true })
    );
  });

  it('starts a turn with the message, the conversation and the lab', async () => {
    apiRequest.mockResolvedValue(reply(turn()));
    const started = await startAssistantTurn({ message: 'Build a lab', conversation_id: 'c', lab: 'team/existing.json' });
    expect(started.id).toBe(turn().id);
    expect(apiRequest).toHaveBeenCalledWith('/api/lab-assistant/turns', {
      method: 'POST',
      body: { message: 'Build a lab', conversation_id: 'c', lab: 'team/existing.json' },
      suppressToast: true
    });
  });

  it('applies a plan by id only and sends no content', async () => {
    const build = {
      plan_id: 'a'.repeat(32),
      replayed: false,
      build: {
        mode: 'apply', lab: { id: 'x', filename: 'f', path: '/f' }, revision: 1, refs: {}, resources: { cpu: 1, ram_mb: 1 },
        provisioning: 'deferred', replayed: false
      }
    };
    apiRequest.mockResolvedValue(reply({ ...build, kind: 'build' }));
    const result = await applyAssistantPlan('a'.repeat(32));
    expect(result).toEqual({ ...build, kind: 'build' });
    const [path, options] = apiRequest.mock.calls[0];
    expect(path).toBe(`/api/lab-assistant/plans/${'a'.repeat(32)}/apply`);
    expect(options).toEqual({ method: 'POST', suppressToast: true });
    expect('body' in options).toBe(false);
  });

  it('refuses malformed identifiers before any request', async () => {
    await expect(applyAssistantPlan('../evil')).rejects.toThrow('Invalid assistant identifier');
    await expect(loadAssistantPlan('')).rejects.toThrow('Invalid assistant identifier');
    expect(apiRequest).not.toHaveBeenCalled();
  });

  it('reaches every plan and turn route on the same origin', async () => {
    const id = 'a'.repeat(32);
    await cancelAssistantTurn('ab');
    await loadAssistantConversation('cd');
    await loadAssistantPlan(id);
    await refreshAssistantPlan(id);
    await discardAssistantPlan(id);
    expect(apiRequest.mock.calls.map(([path]) => path)).toEqual([
      '/api/lab-assistant/turns/ab/cancel',
      '/api/lab-assistant/conversations/cd',
      `/api/lab-assistant/plans/${id}`,
      `/api/lab-assistant/plans/${id}/refresh`,
      `/api/lab-assistant/plans/${id}`
    ]);
    expect(apiRequest.mock.calls[0][1].method).toBe('POST');
    expect(apiRequest.mock.calls[4][1].method).toBe('DELETE');
    expect(apiRequest.mock.calls.every(([, options]) => options.suppressToast)).toBe(true);
  });

  it('surfaces the stable refusal reason of a failed apply', async () => {
    apiRequest.mockRejectedValue(new ApiError('This plan expired.', { statusCode: 410, reason: 'plan_expired' }));
    await expect(applyAssistantPlan('a'.repeat(32))).rejects.toMatchObject({ reason: 'plan_expired' });
  });
});

describe('labAssistant event stream', () => {
  function setup(handlers: Partial<AssistantEventHandlers> = {}) {
    const sources: FakeEventSource[] = [];
    const onEvent = vi.fn();
    const onClosed = vi.fn();
    const stop = subscribeAssistantTurn(
      'abc',
      { onEvent, onClosed, ...handlers },
      (url) => {
        const source = new FakeEventSource(url);
        sources.push(source);
        return source;
      }
    );
    return { source: sources[0], onEvent, onClosed, stop };
  }

  it('subscribes same-origin with cookies and no credential in the URL', () => {
    const { source } = setup();
    expect(source.url).toBe('/api/lab-assistant/turns/abc/events');
    expect(source.url).not.toContain('token');
    for (const name of ['accepted', 'reset', 'progress', 'message', 'plan', 'design_error', 'usage', 'step', 'notice', 'open_console', 'done']) {
      expect(source.listenerCount(name)).toBe(1);
    }
  });

  it('hands each named event to the panel with its id and parsed data', () => {
    const { source, onEvent } = setup();
    source.emit('progress', { received_chars: 12, elapsed_ms: 300 }, '4');
    source.emit('plan', { plan: plan() }, '5');
    const data = { lab_id: 'lab-id', node_id: 3, console: 'second' };
    source.emit('open_console', data, '6');
    expect(onEvent).toHaveBeenCalledTimes(3);
    expect(onEvent.mock.calls[0][0]).toEqual({ id: 4, event: 'progress', data: { received_chars: 12, elapsed_ms: 300 } });
    expect(onEvent.mock.calls[1][0]).toMatchObject({ id: 5, event: 'plan', data: { plan: { kind: 'build' } } });
    expect(onEvent.mock.calls[2][0]).toEqual({ id: 6, event: 'open_console', data });
  });

  it('reports a refused stream once and ignores a reconnecting one', () => {
    const { source, onClosed } = setup();
    source.readyState = 0;
    source.onerror?.(new Event('error'));
    expect(onClosed).not.toHaveBeenCalled();
    source.readyState = 2;
    source.onerror?.(new Event('error'));
    source.onerror?.(new Event('error'));
    expect(onClosed).toHaveBeenCalledTimes(1);
  });

  it('stops delivering and closes the stream on unsubscribe', () => {
    const { source, onEvent, stop } = setup();
    stop();
    expect(source.closed).toBe(true);
    source.emit('done', { status: 'succeeded' }, '9');
    expect(onEvent).not.toHaveBeenCalled();
  });
});

describe('labAssistant presentation', () => {
  it('names the exact target and effects of a plan', () => {
    expect(describePlanEffects(plan())).toBe(
      'Creates lab “Routing exercise” at /team/Routing-exercise.json with 2 nodes, 1 network and 2 links (4 vCPU, 512 MB). Nodes are created stopped.'
    );
  });

  it('lists design errors with their location', () => {
    expect(describeDesignErrors([{ loc: ['nodes', '0', 'image'], message: 'not installed' }, { message: 'bare' }])).toBe(
      'nodes.0.image: not installed\nbare'
    );
  });

  it('allows a plan only while proposed, fresh and not stale', () => {
    const now = Date.parse('2026-11-29T12:00:00Z');
    const live = plan({ expires_at: '2026-11-29T12:05:00Z' });
    expect(planIsApplicable(live, now)).toBe(true);
    expect(planSecondsLeft(live, now)).toBe(300);
    expect(formatCountdown(300)).toBe('5:00');
    expect(planIsApplicable(plan({ expires_at: '2026-11-29T11:59:00Z' }), now)).toBe(false);
    expect(planIsExpired(plan({ expires_at: '2026-11-29T11:59:00Z' }), now)).toBe(true);
    expect(planIsApplicable(plan({ stale: true }), now)).toBe(false);
    expect(planIsApplicable(plan({ status: 'applied' }), now)).toBe(false);
    expect(planIsApplicable(null, now)).toBe(false);
  });

  it('describes usage, blocked reasons, turn failures and apply refusals in words', () => {
    expect(describeUsage(usage())).toBe('1,234 of 100,000 tokens used today');
    expect(describeUsage(usage({ reserved: 700 }))).toBe('1,234 (+700 reserved) of 100,000 tokens used today');
    expect(describeUsage(usage({ unlimited: true, limit: -1, remaining: null }))).toBe('1,234 tokens used today · no daily limit');
    expect(describeUsage(null)).toBe('');
    expect(describeBlockedReason('usage_limit')).toBe('You reached today’s assistant usage limit.');
    expect(describeBlockedReason('something_else')).toBe('something else');
    expect(describeTurnFailure({ reason: 'provider_unreachable', message: null })).toContain('could not be reached');
    expect(describeTurnFailure({ reason: 'x', message: 'Server words' })).toBe('Server words');
    expect(describeApplyError(new ApiError('x', { reason: 'plan_stale' }))).toContain('Check it again');
    expect(describeApplyError(new Error('boom'))).toBe('boom');
    expect(describeApplyError(null)).toBe('The plan could not be applied.');
  });

  it('places a proposed lab beside the lab on screen and at the origin on an empty canvas', () => {
    expect(planOverlayOrigin(plan(), [], [])).toEqual({ x: 0, y: 0 });
    // Positions of the open lab are already in the canvas' coordinates.
    expect(planOverlayOrigin(layoutPlan(), [{ left: 600, top: 40 }], [])).toEqual({ x: 0, y: 0 });
    const origin = planOverlayOrigin(
      plan(),
      [{ left: 100, top: 50, width: '0' }, { left: 400, top: 300, width: '180' }],
      [{ left: 50, top: 20, width: 130 }]
    );
    expect(origin).toEqual({ x: 400 + 180 + ASSISTANT_PREVIEW_GAP, y: 0 });
  });

  it('builds overlay geometry in flow coordinates around node and network centres', () => {
    const geometry = planOverlayGeometry(plan(), { x: 0, y: 0 });
    expect(geometry.title).toBe('Proposed new lab: Routing exercise');
    expect(geometry.items.map((item) => [item.kind, item.title, item.x, item.y])).toEqual([
      ['node', 'Router A', 48, 96],
      ['node', 'Router B', 240, 96],
      // The hidden bridge is not drawn; the visible network is.
      ['network', 'Student LAN', 180, 220]
    ]);
    expect(geometry.links).toEqual([
      {
        id: 'lnk_001',
        label: 'Router A eth0 ↔ Router B eth0',
        x1: 48 + ASSISTANT_NODE_WIDTH / 2,
        y1: 96 + ASSISTANT_NODE_HEIGHT / 2,
        x2: 240 + ASSISTANT_NODE_WIDTH / 2,
        y2: 96 + ASSISTANT_NODE_HEIGHT / 2
      },
      {
        id: 'lnk_003',
        label: 'Router A eth1 ↔ "Student LAN"',
        x1: 48 + ASSISTANT_NODE_WIDTH / 2,
        y1: 96 + ASSISTANT_NODE_HEIGHT / 2,
        x2: 180 + 28,
        y2: 220 + 28
      }
    ]);
    expect(geometry.trails).toEqual([]);
    expect(geometry.bounds).toEqual({ x: 48, y: 96, width: 240 + ASSISTANT_NODE_WIDTH - 48, height: 220 + 56 - 96 });

    const shifted = planOverlayGeometry(plan(), { x: 1000, y: 500 });
    expect(shifted.items[0]).toMatchObject({ x: 1048, y: 596 });
    expect(shifted.bounds.x).toBe(1000 + 48);
  });

  it('draws a layout plan where each moved object goes, with a trail from where it is', () => {
    const geometry = planOverlayGeometry(layoutPlan(), { x: 0, y: 0 });
    expect(geometry.title).toBe('Proposed layout changes: Existing');
    expect(geometry.items.map((item) => [item.kind, item.title, item.x, item.y, item.detail])).toEqual([
      ['node', 'R1', 240, 120, 'from 10,10'],
      ['network', 'LAN', 400, 400, 'from 150,200']
    ]);
    expect(geometry.links).toEqual([]);
    expect(geometry.trails).toEqual([
      {
        id: 'node-1',
        label: 'R1: 10,10 → 240,120',
        x1: 10 + ASSISTANT_NODE_WIDTH / 2,
        y1: 10 + ASSISTANT_NODE_HEIGHT / 2,
        x2: 240 + ASSISTANT_NODE_WIDTH / 2,
        y2: 120 + ASSISTANT_NODE_HEIGHT / 2
      },
      { id: 'network-3', label: 'LAN: 150,200 → 400,400', x1: 150 + 28, y1: 200 + 28, x2: 400 + 28, y2: 400 + 28 }
    ]);
    // The bounds cover where the objects are and where they go.
    expect(geometry.bounds).toEqual({ x: 10, y: 10, width: 400 + 56 - 10, height: 400 + 56 - 10 });
  });

  it('names the target and effects of a layout plan and notices when the lab moved on', () => {
    expect(planTargetPath(layoutPlan())).toBe('/team/existing.json');
    expect(planLabName(layoutPlan())).toBe('Existing');
    expect(describePlanEffects(layoutPlan())).toBe(
      'Moves 1 node and 1 network in lab “Existing” (/team/existing.json, revision 4): R1 10,10 → 240,120; “LAN” 150,200 → 400,400.'
      + ' Nothing is added, removed, renamed or connected.'
    );
    expect(planOutlivedRevision(layoutPlan(), 4)).toBe(false);
    expect(planOutlivedRevision(layoutPlan(), 5)).toBe(true);
    expect(planOutlivedRevision(layoutPlan(), null)).toBe(false);
    expect(planOutlivedRevision(plan(), 5)).toBe(false);
    expect(planOutlivedRevision(null, 5)).toBe(false);
  });

  it('remembers one conversation per lab in session storage', () => {
    const store = new Map<string, string>();
    const storage = {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => void store.set(key, value),
      removeItem: (key: string) => void store.delete(key)
    } as unknown as Storage;
    expect(readStoredConversation(storage, null)).toBeNull();
    storeConversation(storage, null, 'c1');
    storeConversation(storage, 'team/x.json', 'c2');
    expect(readStoredConversation(storage, null)).toBe('c1');
    expect(readStoredConversation(storage, 'team/x.json')).toBe('c2');
    storeConversation(storage, null, null);
    expect(readStoredConversation(storage, null)).toBeNull();
    // A storage that throws (private mode) never breaks the panel.
    const refusing = { getItem: () => { throw new Error('no'); } } as unknown as Storage;
    expect(readStoredConversation(refusing, null)).toBeNull();
    expect(() => storeConversation({ setItem: () => { throw new Error('no'); } } as unknown as Storage, null, 'c')).not.toThrow();
  });
});

describe('edit plans', () => {
  it('states every addition, rename and removal before confirmation', () => {
    const text = describePlanEffects(editPlan());
    expect(text).toContain('In lab “Existing” (/team/existing.json, revision 4)');
    expect(text).toContain('Removes 1 node (R4), 2 links');
    expect(text).toContain('Removal cannot be undone here.');
    expect(text).toContain('Adds 1 node (R3), 1 link (R3 eth0 ↔ "LAN") (1 vCPU, 128 MB).');
    expect(text).toContain('Renames “R2” to “Edge”.');
    expect(text).toContain('New nodes are saved stopped.');
  });

  it('goes stale when the lab moves on, unless its own save may have moved it', () => {
    expect(planOutlivedRevision(editPlan(), 4)).toBe(false);
    expect(planOutlivedRevision(editPlan(), 5)).toBe(true);
    expect(planOutlivedRevision(editPlan({ recovery: true }), 5)).toBe(false);
  });

  it('draws changes in place and a removed node-to-node connection once', () => {
    const current = editPlan();
    expect(planOverlayOrigin(current, [{ left: 600, top: 10 }], [])).toEqual({ x: 0, y: 0 });
    const geometry = planOverlayGeometry(current, { x: 0, y: 0 });
    expect(geometry.title).toBe('Proposed lab changes: Existing');
    expect(geometry.items.map((item) => [item.key, item.tone, item.x, item.y])).toEqual([
      ['remove-node-4', 'remove', 600, 10],
      ['add-node-6', 'add', 240, 300],
      ['rename-node-2', 'rename', 300, 10]
    ]);
    // The hidden bridge is neither a ghost nor an end of a drawn line.
    expect(geometry.links.map((link) => [link.tone, link.label])).toEqual([
      ['remove', 'Remove R1 eth0 ↔ R4 eth0'],
      ['add', 'Add R3 eth0 ↔ "LAN"']
    ]);
    expect([geometry.links[0].x1, geometry.links[0].x2]).toEqual([95, 685]);
  });

  it('keeps finite bounds when only connections change', () => {
    const current = editPlan();
    current.preview.diff.added = { nodes: [], networks: [], links: [] };
    current.preview.diff.removed = { ...current.preview.diff.removed, nodes: [], networks: [] };
    current.preview.diff.renamed = [];
    const { bounds } = planOverlayGeometry(current, { x: 0, y: 0 });
    expect(bounds.x).toBe(10);
    expect(Number.isFinite(bounds.width) && bounds.width > 0).toBe(true);
  });
});

describe('assistant tool activity', () => {
  const base = {
    id: 's1', tool: 'get_node', label: 'Read node R1', status: 'running' as const, summary: null,
    detail: { args: { node_id: 1 }, result_preview: null }
  };

  it('starts a turn in observe mode when asked', async () => {
    apiRequest.mockResolvedValue(reply(turn()));
    await startAssistantTurn({ message: 'Hi', conversation_id: null, lab: null, mode: 'observe' });
    expect(apiRequest).toHaveBeenCalledWith('/api/lab-assistant/turns', {
      method: 'POST',
      body: { message: 'Hi', conversation_id: null, lab: null, mode: 'observe' },
      suppressToast: true
    });
  });

  it('hands step and notice events to the panel', () => {
    const sources: FakeEventSource[] = [];
    const onEvent = vi.fn();
    subscribeAssistantTurn('abc', { onEvent, onClosed: vi.fn() }, (url) => {
      sources.push(new FakeEventSource(url));
      return sources[0];
    });
    sources[0].emit('step', { step: base }, '6');
    sources[0].emit('notice', { reason: 'tools_unsupported', message: 'No tools.' }, '7');
    expect(onEvent.mock.calls.map((call) => call[0].event)).toEqual(['step', 'notice']);
  });

  it('replaces a step by id where it stands and appends a new one', () => {
    const second = { ...base, id: 's2', label: 'Read node R2' };
    const done = { ...base, status: 'ok' as const, summary: 'stopped' };
    const steps = upsertStep(upsertStep([], base), second);
    const updated = upsertStep(steps, done);
    expect(updated.map((entry) => entry.id)).toEqual(['s1', 's2']);
    expect(updated[0]).toEqual(done);
    expect(steps[0].status).toBe('running');
    expect(upsertStep(updated, { ...base, id: 's3' }).map((entry) => entry.id)).toEqual(['s1', 's2', 's3']);
  });

  it('reads a step event defensively', () => {
    expect(stepFromEvent({ step: base })).toEqual(base);
    expect(stepFromEvent({ step: { id: 's1', label: 'Read', status: 'ok' } })).toEqual({
      id: 's1', tool: '', label: 'Read', status: 'ok', summary: null, detail: null
    });
    expect(stepFromEvent({ step: { ...base, status: 'cancelled' } })?.status).toBe('cancelled');
    expect(STEP_STATUS_TEXT.cancelled).toBe('Stopped');
    expect(stepFromEvent({ step: { ...base, status: 'weird' } })).toBeNull();
    expect(stepFromEvent({})).toBeNull();
    expect(stepFromEvent(null)).toBeNull();
  });

  it('reads a notice event defensively', () => {
    expect(noticeFromEvent({ reason: 'tools_unsupported', message: 'No tools.' })).toEqual({
      reason: 'tools_unsupported', message: 'No tools.'
    });
    expect(noticeFromEvent({ reason: 'x' })).toBeNull();
    expect(noticeFromEvent(null)).toBeNull();
  });

  it('takes the appended lines off the reply text', () => {
    const line = { reason: 'no_request_created', message: 'No change request was created by this reply.' };
    const warning = { reason: 'unverified_claim', message: 'This answer names a request ID that is not one of this conversation\'s requests.' };
    expect(replyText({ text: `Done.\n\n${line.message}`, notices: [line] })).toBe('Done.');
    expect(replyText({ text: `Done.\n\n${line.message}\n\n${warning.message}`, notices: [line, warning] })).toBe('Done.');
    expect(replyText({ text: 'Done.', notices: [line] })).toBe('Done.');
    expect(replyText({ text: `Done.\n\n${line.message}` })).toBe(`Done.\n\n${line.message}`);
  });
});


describe('review mode client (#562)', () => {
  it('sends the chosen mode with a turn', async () => {
    apiRequest.mockResolvedValue(reply(turn()));
    await startAssistantTurn({ message: 'Give R1 2 GB', conversation_id: null, lab: 'a.json', mode: 'review' });
    expect(apiRequest.mock.calls[0][1].body).toMatchObject({ mode: 'review' });
  });

  it('sends the second confirmation only when asked, and nothing else', async () => {
    apiRequest.mockResolvedValue(reply({ plan_id: REVIEW_PLAN_ID, kind: 'node_remove', replayed: false, node_remove: {} }));
    await applyAssistantPlan(REVIEW_PLAN_ID, { confirm: true });
    expect(apiRequest).toHaveBeenLastCalledWith(`/api/lab-assistant/plans/${REVIEW_PLAN_ID}/apply`, {
      method: 'POST', body: { confirm: true }, suppressToast: true
    });
    await applyAssistantPlan(REVIEW_PLAN_ID, { confirm: false });
    await applyAssistantPlan(REVIEW_PLAN_ID);
    expect(apiRequest.mock.calls[1][1]).toEqual({ method: 'POST', suppressToast: true });
    expect(apiRequest.mock.calls[2][1]).toEqual({ method: 'POST', suppressToast: true });
  });

  it('sends the reviewed revision, with the confirmation when there is one', async () => {
    apiRequest.mockResolvedValue(reply({ plan_id: REVIEW_PLAN_ID, kind: 'edit', replayed: false, edit: {} }));
    await applyAssistantPlan(REVIEW_PLAN_ID, { revision: 4 });
    await applyAssistantPlan(REVIEW_PLAN_ID, { confirm: true, revision: 0 });
    expect(apiRequest.mock.calls[0][1].body).toEqual({ revision: 4 });
    expect(apiRequest.mock.calls[1][1].body).toEqual({ confirm: true, revision: 0 });
  });

  it('keeps the plan id and kind a step stored, and nothing when it stored none', () => {
    const step = { id: 's1', tool: 'update_node', label: 'Change R1: awaiting approval', status: 'ok', summary: 'Waiting for your approval' };
    expect(stepFromEvent({ step: { ...step, plan_id: REVIEW_PLAN_ID, plan_kind: 'edit' } })).toMatchObject({
      plan_id: REVIEW_PLAN_ID, plan_kind: 'edit'
    });
    expect('plan_id' in (stepFromEvent({ step }) ?? {})).toBe(false);
  });

  it('tells a request awaiting approval from a proposal', () => {
    expect(isReviewPlan(reviewEditPlan())).toBe(true);
    expect(isReviewPlan(linkPlan())).toBe(true);
    expect(isReviewPlan(editPlan())).toBe(false);
    expect(isReviewPlan(plan())).toBe(false);
    expect(isReviewPlan(null)).toBe(false);
  });

  it('falls back to observe when the wanted mode is not allowed', () => {
    expect(usableMode('review', ['observe', 'review'])).toBe('review');
    expect(usableMode('review', ['observe'])).toBe('observe');
    expect(usableMode(undefined, ['observe', 'review'])).toBe('observe');
  });

  it('words setting values and lists only the link settings that change', () => {
    expect(formatSettingValue('ram', 2048)).toBe('2048 MB');
    expect(formatSettingValue('cpu', 2)).toBe('2');
    expect(formatSettingValue('planned_mac', null)).toBe('not set');
    expect(linkSettingChanges(linkPlan().preview.diff)).toEqual([
      { field: 'state', before: 'up', after: 'down' },
      { field: 'delay (ms)', before: '0', after: '80' }
    ]);
  });

  it('explains a busy apply in words', () => {
    expect(describeApplyError(new ApiError('', { statusCode: 409, reason: 'busy' }))).toBe('This plan is already being applied.');
  });
});


describe('console configuration helpers (#562)', () => {
  it('keeps only the first word of a line', () => {
    expect(redactedConfigLine('interface Ethernet0/1')).toBe('interface [redacted]');
    expect(redactedConfigLine('  ip address 10.0.0.1 255.255.255.0')).toBe('ip [redacted]');
    expect(redactedConfigLine('interface [redacted]')).toBe('interface [redacted]');
    // A one-word line holds nothing to hide and stays as it is, as on the server.
    expect(redactedConfigLine('exit')).toBe('exit');
    expect(redactedConfigLine('  shutdown ')).toBe('shutdown');
    expect(redactedConfigLine('')).toBe('');
  });

  it('reads the stored run only once one ran', () => {
    expect(consoleConfigRun(consoleConfigPlan())).toBeNull();
    const ran = consoleConfigPlan({ status: 'applied', result: consoleConfigRunResult() });
    expect(consoleConfigRun(ran)?.lines).toHaveLength(3);
    expect(consoleConfigRun(consoleConfigPlan({ status: 'failed', result: { status: 'failed', message: 'x' } }))).toBeNull();
  });

  it('splits a line at every space, so each can be marked, and shows a tab as an arrow', () => {
    expect(configLineParts('ip route 0.0.0.0/0')).toEqual(['ip', 'route', '0.0.0.0/0']);
    expect(configLineParts(' a  b ')).toEqual(['', 'a', '', 'b', '']);
    expect(configLineParts('a\tb')).toEqual(['a→b']);
    expect(configLineParts('exit')).toEqual(['exit']);
  });

  it('shows a console configuration step by its line count and save choice, never its lines', () => {
    const args = { node_id: 1, lines: ['username admin secret hunter2', 'exit'], save: true };
    const step = { tool: 'apply_console_config', plan_kind: 'console_config' as const };
    expect(displayStepArgs(step, args)).toEqual({ node_id: 1, save: true, line_count: 2 });
    expect(displayStepArgs(step, { node_id: 1, line_count: 2, save: true })).toEqual({ node_id: 1, line_count: 2, save: true });
    expect(displayStepArgs({ tool: 'x', plan_kind: 'console_config' }, args)).toEqual({ node_id: 1, save: true, line_count: 2 });
    expect(displayStepArgs({ tool: 'get_node', plan_kind: null }, { node_id: 1 })).toEqual({ node_id: 1 });
    // The server's own shape: the lines are already a count in words, so the arguments stay as sent.
    const served = { node_id: 1, lines: '3 lines', save: true };
    expect(displayStepArgs(step, served)).toEqual(served);
    expect(displayStepArgs(step, { node_id: 1, lines: 'not a list' })).toEqual({ node_id: 1, lines: 'not a list' });
    expect(displayStepArgs(step, null)).toBeNull();
    expect(displayStepResult(step, '+ 1 hunter2')).toBeNull();
    expect(displayStepResult({ tool: 'get_node' }, 'R1')).toBe('R1');
  });

  it('sends the binding version only when the plan has one', async () => {
    apiRequest.mockResolvedValue(reply({ plan_id: REVIEW_PLAN_ID, kind: 'console_config', replayed: false, console_config: {} }));
    await applyAssistantPlan(REVIEW_PLAN_ID, { revision: 4, binding_version: 7 });
    await applyAssistantPlan(REVIEW_PLAN_ID, { revision: 4, binding_version: 1 });
    await applyAssistantPlan(REVIEW_PLAN_ID, { revision: 4 });
    expect(apiRequest.mock.calls[0][1].body).toEqual({ revision: 4, binding_version: 7 });
    expect(apiRequest.mock.calls[1][1].body).toEqual({ revision: 4, binding_version: 1 });
    expect(apiRequest.mock.calls[2][1].body).toEqual({ revision: 4 });
  });

  it('tells a console request from a proposal', () => {
    expect(isReviewPlan(consoleConfigPlan())).toBe(true);
  });
});

describe('Autonomous mode service (#563)', () => {
  it('opts in with confirm: true on the session-only route', async () => {
    const { createAutonomyGrant } = await import('$lib/services/labAssistant');
    const { grant } = await import('./labAssistantFixtures');
    apiRequest.mockResolvedValue({ data: { grant: grant(), conversation_id: 'c'.repeat(32) } });
    await createAutonomyGrant({ lab: 'team/existing.json', minutes: 10, max_plans: 5 });
    expect(apiRequest).toHaveBeenLastCalledWith('/api/lab-assistant/autonomy', {
      method: 'POST',
      body: { lab: 'team/existing.json', minutes: 10, max_plans: 5, confirm: true },
      suppressToast: true
    });
  });

  it('loads, stops and summarises a grant by id, and refuses a malformed id', async () => {
    const { loadAutonomyGrant, stopAutonomy, loadAutonomySummary } = await import('$lib/services/labAssistant');
    apiRequest.mockResolvedValue({ data: {} });
    await loadAutonomyGrant('ab12');
    expect(apiRequest.mock.calls.at(-1)?.[0]).toBe('/api/lab-assistant/autonomy/ab12');
    await stopAutonomy('ab12');
    expect(apiRequest.mock.calls.at(-1)?.[0]).toBe('/api/lab-assistant/autonomy/ab12/stop');
    expect(apiRequest.mock.calls.at(-1)?.[1]).toMatchObject({ method: 'POST' });
    await loadAutonomySummary('ab12');
    expect(apiRequest.mock.calls.at(-1)?.[0]).toBe('/api/lab-assistant/autonomy/ab12/summary');
    await expect(stopAutonomy('../x')).rejects.toThrow('Invalid assistant identifier.');
  });

  it('refreshes a summary and asks for a restore plan by grant and node, refusing malformed ids (#563)', async () => {
    const { refreshAutonomySummary, requestNodeRestore } = await import('$lib/services/labAssistant');
    apiRequest.mockResolvedValue({ data: { plan: { id: 'p1', kind: 'console_restore' } } });
    await refreshAutonomySummary('ab12');
    expect(apiRequest.mock.calls.at(-1)?.[0]).toBe('/api/lab-assistant/autonomy/ab12/summary/refresh');
    expect(apiRequest.mock.calls.at(-1)?.[1]).toMatchObject({ method: 'POST' });
    expect(await requestNodeRestore('ab12', 3)).toEqual({ id: 'p1', kind: 'console_restore' });
    expect(apiRequest.mock.calls.at(-1)?.[0]).toBe('/api/lab-assistant/autonomy/ab12/nodes/3/restore');
    expect(apiRequest.mock.calls.at(-1)?.[1]).toMatchObject({ method: 'POST' });
    const calls = apiRequest.mock.calls.length;
    await expect(requestNodeRestore('ab12', 0)).rejects.toThrow('Invalid node.');
    await expect(requestNodeRestore('ab12', 1.5)).rejects.toThrow('Invalid node.');
    await expect(refreshAutonomySummary('../x')).rejects.toThrow('Invalid assistant identifier.');
    expect(apiRequest.mock.calls.length).toBe(calls);
  });

  it('hands the autonomy_summary event to the panel (#563)', () => {
    const sources: FakeEventSource[] = [];
    const onEvent = vi.fn();
    subscribeAssistantTurn('abc', { onEvent, onClosed: vi.fn() }, (url) => {
      sources.push(new FakeEventSource(url));
      return sources[0];
    });
    sources[0].emit('autonomy_summary', { grant_id: 'g', counts: {}, nodes: [{ node_id: 1, diff_available: true }] }, '9');
    expect(onEvent.mock.calls.map((call) => call[0].event)).toEqual(['autonomy_summary']);
  });

  it('words why a plan stayed a card and why a grant ended', async () => {
    const { describeAutonomyReason, describeAutonomyEnd, formatMmSs, MODE_LABELS } = await import('$lib/services/labAssistant');
    expect(MODE_LABELS.autonomous).toBe('Autonomous');
    expect(describeAutonomyReason('external_attach', [{ name: 'Uplink' }])).toBe('Needs your confirmation: connects to external network Uplink');
    expect(describeAutonomyEnd(null)).toContain('server restarted');
    expect(describeAutonomyEnd({ state: 'revoked', end_reason: 'lab_changed' })).toContain('lab changed');
    expect(formatMmSs(125)).toBe('02:05');
    expect(formatMmSs(-4)).toBe('00:00');
  });
});
