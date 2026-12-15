// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import NodeConsoleLogin from './NodeConsoleLogin.svelte';

const apiRequestMock = vi.fn();
const toastPushMock = vi.fn();

vi.mock('$lib/api', () => ({
  apiRequest: (...args: unknown[]) => apiRequestMock(...args)
}));

vi.mock('$lib/stores/toasts', () => ({
  toastStore: { push: (...args: unknown[]) => toastPushMock(...args) }
}));

const PATH = '/labs/folder/demo.json/nodes/3/console-login';

function flagsResponse(flags: Record<string, boolean>) {
  return { code: 200, status: 'success', data: flags };
}

describe('NodeConsoleLogin', () => {
  beforeEach(() => {
    apiRequestMock.mockReset();
    toastPushMock.mockReset();
  });

  it('explains the storage and renders password inputs with Saved badges from the flags', async () => {
    apiRequestMock.mockResolvedValue(
      flagsResponse({ username: true, password: true, enable_secret: false })
    );
    render(NodeConsoleLogin, { props: { labId: 'folder/demo.json', nodeId: 3 } });

    expect(screen.getByTestId('node-console-login').textContent?.replace(/\s+/g, ' ')).toContain(
      "The assistant signs in to this node's console with it, and an HTML5 telnet console opens signed in. Values are stored encrypted and never shown again."
    );
    await waitFor(() => {
      expect(screen.getByTestId('node-console-login-saved-username')).toBeTruthy();
    });
    expect(screen.getByTestId('node-console-login-saved-password')).toBeTruthy();
    expect(screen.queryByTestId('node-console-login-saved-enable_secret')).toBeNull();
    for (const key of ['username', 'password', 'enable_secret']) {
      const input = screen.getByTestId(`node-console-login-${key}`) as HTMLInputElement;
      expect(input.type).toBe('password');
      expect(input.value).toBe('');
    }
    expect(apiRequestMock).toHaveBeenCalledWith(PATH, expect.objectContaining({ suppressToast: true }));
  });

  it('saves only the typed fields and then empties the inputs', async () => {
    apiRequestMock
      .mockResolvedValueOnce(flagsResponse({ username: false, password: false, enable_secret: false }))
      .mockResolvedValueOnce(flagsResponse({ username: true, password: false, enable_secret: true }));
    render(NodeConsoleLogin, { props: { labId: 'folder/demo.json', nodeId: 3 } });

    const save = screen.getByTestId('node-console-login-save') as HTMLButtonElement;
    await waitFor(() => {
      expect((screen.getByTestId('node-console-login-username') as HTMLInputElement).disabled).toBe(false);
    });
    expect(save.disabled).toBe(true);

    await fireEvent.input(screen.getByTestId('node-console-login-username'), { target: { value: 'admin' } });
    await fireEvent.input(screen.getByTestId('node-console-login-enable_secret'), { target: { value: 's3cret' } });
    await fireEvent.click(save);

    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenLastCalledWith(PATH, {
        method: 'PUT',
        body: { username: 'admin', enable_secret: 's3cret' }
      });
    });
    await waitFor(() => {
      expect(screen.getByTestId('node-console-login-saved-enable_secret')).toBeTruthy();
    });
    expect((screen.getByTestId('node-console-login-username') as HTMLInputElement).value).toBe('');
    expect((screen.getByTestId('node-console-login-enable_secret') as HTMLInputElement).value).toBe('');
    expect(screen.queryByTestId('node-console-login-saved-password')).toBeNull();
  });

  it('clears all saved sign-in with DELETE', async () => {
    apiRequestMock
      .mockResolvedValueOnce(flagsResponse({ username: true, password: true, enable_secret: true }))
      .mockResolvedValueOnce({ code: 200, status: 'success', data: null });
    render(NodeConsoleLogin, { props: { labId: 'folder/demo.json', nodeId: 3 } });

    const clear = screen.getByTestId('node-console-login-clear') as HTMLButtonElement;
    await waitFor(() => expect(clear.disabled).toBe(false));
    await fireEvent.click(clear);

    await waitFor(() => {
      expect(apiRequestMock).toHaveBeenLastCalledWith(PATH, { method: 'DELETE' });
    });
    await waitFor(() => {
      expect(screen.queryByTestId('node-console-login-saved-username')).toBeNull();
    });
    expect(clear.disabled).toBe(true);
  });

  it('tolerates a failed status read', async () => {
    apiRequestMock.mockRejectedValue(new Error('nope'));
    render(NodeConsoleLogin, { props: { labId: 'demo.json', nodeId: 1 } });
    expect(await screen.findByTestId('node-console-login-error')).toBeTruthy();
    expect(screen.queryByTestId('node-console-login-saved-username')).toBeNull();
  });
});
