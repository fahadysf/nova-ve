// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from '@testing-library/svelte';
import { describe, expect, it, vi } from 'vitest';
import NodeConsolePassword from './NodeConsolePassword.svelte';

function renderFields(protocol: 'vnc' | 'rdp', extras: Record<string, unknown> = {}) {
  const change = vi.fn();
  render(NodeConsolePassword, {
    props: { protocol, extras },
    events: { change: (event: CustomEvent) => change(event.detail) },
  });
  return change;
}

describe('NodeConsolePassword', () => {
  it('marks a saved password as saved and clears it on request', async () => {
    const change = renderFields('vnc', { has_vnc_password: true });

    expect((screen.getByLabelText('Password') as HTMLInputElement).placeholder).toBe('Saved');
    await fireEvent.click(screen.getByTestId('clear-vnc-password'));

    expect(change).toHaveBeenLastCalledWith({ clear_vnc_password: true, vnc_password: '' });
  });

  it('sends a typed password from an input the browser must not autofill', async () => {
    const change = renderFields('rdp');

    const password = screen.getByLabelText('Password') as HTMLInputElement;
    expect(password.autocomplete).toBe('new-password');
    await fireEvent.input(password, { target: { value: 'secret-1' } });

    expect(change).toHaveBeenLastCalledWith({ rdp_password: 'secret-1', clear_rdp_password: false });
  });

  it('shows the RDP login options and reports a changed one', async () => {
    const change = renderFields('rdp', { rdp_security: 'nla', rdp_ignore_cert: 'false' });

    expect((screen.getByLabelText('Security') as HTMLSelectElement).value).toBe('nla');
    expect((screen.getByLabelText('Ignore RDP certificate') as HTMLInputElement).checked).toBe(false);
    await fireEvent.input(screen.getByLabelText('Username'), { target: { value: 'admin' } });

    expect(change).toHaveBeenLastCalledWith({ rdp_username: 'admin' });
  });
});
