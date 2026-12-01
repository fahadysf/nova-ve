// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { render, screen } from '@testing-library/svelte';
import { get } from 'svelte/store';
import { describe, expect, it } from 'vitest';
import ConsoleLeaseBanner, {
  leaseMessage
} from '$lib/components/labs/ConsoleLeaseBanner.svelte';
import type { WsClient, WsHandler, WsMessage } from '$lib/services/wsClient';
import {
  consoleLeaseKey,
  consoleLeases,
  createLabWsStores,
  reduceConsoleLease,
  resetConsoleLeases
} from './labWs';

function fakeClient() {
  const handlers = new Map<string, WsHandler[]>();
  const client = {
    on(type: string, handler: WsHandler) {
      handlers.set(type, [...(handlers.get(type) ?? []), handler]);
      return () => undefined;
    },
    connect() {},
    close() {},
    lastSeq: 0,
    abortController: new AbortController(),
    isOpen: false
  } as unknown as WsClient;
  const emit = (type: string, payload?: unknown) => {
    const msg: WsMessage = { type, payload };
    for (const handler of handlers.get(type) ?? []) handler(msg);
  };
  return { client, emit };
}

describe('reduceConsoleLease', () => {
  it('marks a console leased and releases it', () => {
    const leased = reduceConsoleLease(
      {},
      { node_id: 3, console: 'primary', owner: 'assistant', active: true }
    );
    expect(leased).toEqual({ '3:primary': 'assistant' });
    expect(
      reduceConsoleLease(leased, { node_id: 3, console: 'primary', owner: 'assistant', active: false })
    ).toEqual({});
  });

  it('keeps primary and second consoles of one node apart', () => {
    let state = reduceConsoleLease({}, { node_id: 1, console: 'second', owner: 'snippet', active: true });
    state = reduceConsoleLease(state, { node_id: 1, console: 'primary', owner: 'assistant', active: true });
    expect(state).toEqual({ '1:second': 'snippet', '1:primary': 'assistant' });
    state = reduceConsoleLease(state, { node_id: 1, console: 'second', active: false });
    expect(state).toEqual({ '1:primary': 'assistant' });
  });

  it('ignores malformed payloads and unknown fields, and returns the same object when nothing changes', () => {
    const current = { '2:primary': 'assistant' as const };
    for (const bad of [
      null,
      'x',
      {},
      { node_id: '2', console: 'primary', active: true },
      { node_id: 2, console: 'aux', active: true },
      { node_id: 2, console: 'primary', active: 'yes' }
    ]) {
      expect(reduceConsoleLease(current, bad)).toBe(current);
    }
    expect(reduceConsoleLease(current, { node_id: 9, console: 'primary', active: false })).toBe(current);
    expect(
      reduceConsoleLease(current, { node_id: 2, console: 'primary', owner: 'assistant', active: true, extra: 1 })
    ).toBe(current);
  });

  it('treats an unknown owner as the assistant so typing stays ignored', () => {
    expect(reduceConsoleLease({}, { node_id: 4, console: 'primary', owner: 'robot', active: true })).toEqual({
      '4:primary': 'assistant'
    });
  });
});

describe('console_lease over the lab WebSocket', () => {
  it('updates the store from events and clears it on disconnect and on a new client', () => {
    resetConsoleLeases();
    const { client, emit } = fakeClient();
    createLabWsStores(client);

    emit('console_lease', { node_id: 5, console: 'primary', owner: 'assistant', active: true });
    expect(get(consoleLeases)[consoleLeaseKey(5, 'primary')]).toBe('assistant');

    emit('console_lease', { node_id: 5, console: 'primary', owner: 'assistant', active: false });
    expect(get(consoleLeases)).toEqual({});

    emit('console_lease', { node_id: 6, console: 'second', owner: 'snippet', active: true });
    emit('__close');
    expect(get(consoleLeases)).toEqual({});

    emit('console_lease', { node_id: 6, console: 'second', owner: 'snippet', active: true });
    createLabWsStores(fakeClient().client);
    expect(get(consoleLeases)).toEqual({});
  });
});

describe('ConsoleLeaseBanner', () => {
  it('words the pause per owner', () => {
    expect(leaseMessage('assistant')).toBe('The assistant is running a command on this console. Keys you type are ignored until it finishes.');
    expect(leaseMessage('snippet')).toBe('A snippet is running on this console. Keys you type are ignored until it finishes.');
    expect(leaseMessage(null)).toBe('');
  });

  it('renders an accessible polite status while leased and empties when released', async () => {
    const { rerender } = render(ConsoleLeaseBanner, { props: { owner: 'assistant', label: 'Console lease for r1' } });
    const region = screen.getByRole('status');
    expect(region.getAttribute('aria-live')).toBe('polite');
    expect(region.textContent).toContain('The assistant is running a command on this console. Keys you type are ignored until it finishes.');

    await rerender({ owner: 'snippet' });
    expect(region.textContent).toContain('A snippet is running on this console. Keys you type are ignored until it finishes.');

    await rerender({ owner: null });
    expect(region.textContent?.trim()).toBe('');
    expect(screen.getByRole('status')).toBe(region);
  });
});
