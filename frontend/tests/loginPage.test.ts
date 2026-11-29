// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get, readable } from 'svelte/store';
import LoginPage from '../src/routes/login/+page.svelte';
import { appearance } from '$lib/stores/appearance';

// The shared $app/stores double serves a plain-object URL without
// searchParams; the login page reads ?next= through searchParams, so this
// suite swaps in a real URL instead.
vi.mock('$app/stores', async () => {
  const { readable: makeReadable } = await import('svelte/store');
  return {
    page: makeReadable({
      url: new URL('http://localhost/login'),
      params: {},
      route: { id: null }
    })
  };
});

beforeEach(() => {
  window.localStorage.clear();
  appearance.activate('dark');
});

afterEach(() => {
  appearance.activate('dark');
  window.localStorage.clear();
});

describe('Login page theme toggle (#430)', () => {
  it('offers the appearance slider in the top-right corner before signing in', async () => {
    render(LoginPage);

    const holder = screen.getByTestId('login-theme-toggle');
    expect(holder).toContainElement(screen.getByTestId('theme-toggle'));

    await fireEvent.click(screen.getByTestId('theme-toggle'));
    expect(get(appearance).activeThemeId).toBe('light');
    expect(screen.getByTestId('theme-toggle')).toHaveAttribute('aria-checked', 'true');
  });
});
