// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { get } from 'svelte/store';
import { beforeEach, describe, expect, it, vi } from 'vitest';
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

const apiRequestMock = vi.fn();

vi.mock('$lib/api', () => ({
  apiRequest: (...args: unknown[]) => apiRequestMock(...args)
}));

const ASSISTANT = 'AI agent is controlling this console. Your keys are ignored until it finishes or you stop it.';
const SNIPPET = 'A snippet is running on this console. Keys you type are ignored until it finishes.';
const STOP_PATH = '/labs/folder/demo.json/nodes/3/console/stop?console=primary';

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
  beforeEach(() => {
    apiRequestMock.mockReset();
  });

  const props = { labId: 'folder/demo.json', nodeId: 3, consoleRole: 'primary' as const, label: 'Console lease for r1' };

  it('words the pause per owner', () => {
    expect(leaseMessage('assistant')).toBe(ASSISTANT);
    expect(leaseMessage('snippet')).toBe(SNIPPET);
    expect(leaseMessage(null)).toBe('');
  });

  it('renders an accessible polite status while leased and empties when released', async () => {
    const { rerender } = render(ConsoleLeaseBanner, { props: { ...props, owner: 'assistant' } });
    const region = screen.getByRole('status');
    expect(region.getAttribute('aria-live')).toBe('polite');
    expect(region.textContent).toContain(ASSISTANT);

    await rerender({ owner: 'snippet' });
    expect(region.textContent).toContain(SNIPPET);

    await rerender({ owner: null });
    expect(region.textContent?.trim()).toBe('');
    expect(screen.getByRole('status')).toBe(region);
  });

  it('marks the assistant unmistakably: pulsing dot, amber ring and a Stop assistant button', () => {
    render(ConsoleLeaseBanner, { props: { ...props, owner: 'assistant' } });
    const banner = screen.getByTestId('console-lease-banner');
    expect(banner.dataset.state).toBe('assistant');
    expect(banner.className).toContain('ring-amber-500');
    expect(banner.className).toContain('pointer-events-none');
    // The pulse is off under prefers-reduced-motion (motion-safe only).
    const pulse = screen.getByTestId('console-lease-pulse');
    expect(pulse.innerHTML).toContain('motion-safe:animate-ping');
    expect(pulse.getAttribute('aria-hidden')).toBe('true');
    const button = screen.getByRole('button', { name: 'Stop assistant' }) as HTMLButtonElement;
    expect(button.disabled).toBe(false);
    expect(button.className).toContain('pointer-events-auto');
  });

  it('shows no Stop button and no ring for a snippet, and nothing when released', async () => {
    const { rerender } = render(ConsoleLeaseBanner, { props: { ...props, owner: 'snippet' } });
    expect(screen.queryByRole('button')).toBeNull();
    expect(screen.getByTestId('console-lease-banner').className).not.toContain('ring-amber-500');
    await rerender({ owner: null });
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('calls the stop route and stays disabled as Stopping… until the console is released', async () => {
    let answer!: (value: unknown) => void;
    apiRequestMock.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const { rerender } = render(ConsoleLeaseBanner, { props: { ...props, owner: 'assistant' } });

    await fireEvent.click(screen.getByRole('button', { name: 'Stop assistant' }));

    expect(apiRequestMock).toHaveBeenCalledWith(STOP_PATH, { method: 'POST', suppressToast: true });
    const stopping = screen.getByRole('button', { name: 'Stopping…' }) as HTMLButtonElement;
    expect(stopping.disabled).toBe(true);
    expect(screen.getByTestId('console-lease-banner').dataset.state).toBe('stopping');
    await fireEvent.click(stopping);
    expect(apiRequestMock).toHaveBeenCalledTimes(1);

    answer({ code: 200, status: 'success', data: { stopped: true, released: false } });
    await waitFor(() => expect(apiRequestMock).toHaveBeenCalledTimes(1));
    expect((screen.getByRole('button', { name: 'Stopping…' }) as HTMLButtonElement).disabled).toBe(true);

    // The lease event releases the console: the banner empties and the next lease starts afresh.
    await rerender({ owner: null });
    expect(screen.queryByRole('button')).toBeNull();
    await rerender({ owner: 'assistant' });
    expect((screen.getByRole('button', { name: 'Stop assistant' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('ignores the old stop refusal after a lease is released and reacquired', async () => {
    let reject!: (reason: Error) => void;
    apiRequestMock.mockReturnValueOnce(new Promise((_resolve, refuse) => { reject = refuse; }));
    const { rerender } = render(ConsoleLeaseBanner, { props: { ...props, owner: 'assistant' } });

    await fireEvent.click(screen.getByRole('button', { name: 'Stop assistant' }));
    await rerender({ owner: null });
    await rerender({ owner: 'assistant' });
    reject(new Error('No assistant run holds this console.'));

    await waitFor(() => expect(screen.getByTestId('console-lease-banner').dataset.state).toBe('assistant'));
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows the refusal inline and lets the user try again', async () => {
    apiRequestMock.mockRejectedValueOnce(
      Object.assign(new Error("Another user's assistant run holds this console."), { reason: 'not_your_run' })
    );
    render(ConsoleLeaseBanner, { props: { ...props, owner: 'assistant', consoleRole: 'second' } });

    await fireEvent.click(screen.getByRole('button', { name: 'Stop assistant' }));

    const error = await screen.findByTestId('console-lease-error');
    expect(error.textContent).toBe("Another user's assistant run holds this console.");
    expect(error.getAttribute('role')).toBe('alert');
    expect(screen.getByTestId('console-lease-banner').dataset.state).toBe('error');
    expect(apiRequestMock).toHaveBeenCalledWith(
      '/labs/folder/demo.json/nodes/3/console/stop?console=second',
      expect.objectContaining({ method: 'POST' })
    );

    apiRequestMock.mockResolvedValueOnce({ code: 200, status: 'success', data: { stopped: true } });
    const button = screen.getByRole('button', { name: 'Stop assistant' }) as HTMLButtonElement;
    expect(button.disabled).toBe(false);
    await fireEvent.click(button);
    expect(apiRequestMock).toHaveBeenCalledTimes(2);
    expect(screen.queryByTestId('console-lease-error')).toBeNull();
  });
});
