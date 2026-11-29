// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { get } from 'svelte/store';
import AppShell from '$lib/components/shell/AppShell.svelte';
import { isNavActive } from '$lib/components/shell/nav';
import { authStore } from '$lib/stores/session';
import { appearance } from '$lib/stores/appearance';
import type { UserRead } from '$lib/types';


function setUser(role: string): void {
  authStore.setUser({
    username: role === 'admin' ? 'admin' : 'uicheck',
    name: role === 'admin' ? 'Administrator' : 'UI Check',
    role,
    email: `${role}@nova-ve.local`,
  } as unknown as UserRead);
}

afterEach(() => {
  authStore.clear();
});

describe('AppShell (#260)', () => {
  it('renders the compact top bar with user + role and the labs nav', () => {
    setUser('admin');
    render(AppShell, { props: { pathname: '/labs' } });

    expect(screen.getByTestId('app-topbar')).toBeInTheDocument();
    expect(screen.getByTestId('app-brand')).toBeInTheDocument();
    expect(screen.getByTestId('app-logout')).toBeInTheDocument();
    expect(screen.getByText('admin')).toBeInTheDocument();
    expect(screen.getByTestId('nav-labs')).toBeInTheDocument();
  });

  it('shows management, library, and system sections to admins', () => {
    setUser('admin');
    render(AppShell, { props: { pathname: '/labs' } });

    expect(screen.getByTestId('nav-users')).toBeInTheDocument();
    expect(screen.getByTestId('nav-lab-management')).toBeInTheDocument();
    expect(screen.getByTestId('nav-running-nodes')).toBeInTheDocument();
    expect(screen.getByTestId('nav-images-templates')).toBeInTheDocument();
    expect(screen.getByTestId('nav-snippets')).toBeInTheDocument();
    expect(screen.getByTestId('nav-status')).toBeInTheDocument();
    expect(screen.getByTestId('nav-logs')).toBeInTheDocument();
    expect(screen.getByTestId('nav-settings')).toBeInTheDocument();
  });

  it('hides admin-only sections from regular users', () => {
    setUser('user');
    render(AppShell, { props: { pathname: '/labs' } });

    expect(screen.getByTestId('nav-labs')).toBeInTheDocument();
    expect(screen.getByTestId('nav-lab-management')).toBeInTheDocument();
    expect(screen.queryByTestId('nav-users')).toBeNull();
    expect(screen.queryByTestId('nav-images-templates')).toBeNull();
    // The snippet library is administrator-only too (#429).
    expect(screen.queryByTestId('nav-snippets')).toBeNull();
    expect(screen.queryByTestId('nav-status')).toBeNull();
  });

  it('marks the current route active with no stale preview badges', () => {
    setUser('admin');
    render(AppShell, { props: { pathname: '/manage/users' } });

    const active = screen.getByTestId('nav-users');
    expect(active).toHaveAttribute('aria-current', 'page');
    expect(screen.getByTestId('nav-labs')).not.toHaveAttribute('aria-current');
    // Every nav entry is a live view now — the preview-badge era is over.
    expect(screen.queryAllByText('planned')).toHaveLength(0);
  });
});

describe('isNavActive (#260)', () => {
  it('keeps Labs lit for editor-deep routes', () => {
    expect(isNavActive('/labs/st-demo/ST-Demo.json', '/labs')).toBe(true);
    expect(isNavActive('/labs', '/labs')).toBe(true);
  });

  it('matches exact and nested paths, not partial prefixes', () => {
    expect(isNavActive('/manage/users', '/manage/users')).toBe(true);
    expect(isNavActive('/manage/users/x', '/manage/users')).toBe(true);
    expect(isNavActive('/manage/users-x', '/manage/users')).toBe(false);
    expect(isNavActive('/system/logs', '/system/status')).toBe(false);
    // The snippet library lights only its own entry, not its sibling pages.
    expect(isNavActive('/library/snippets', '/library/snippets')).toBe(true);
    expect(isNavActive('/library/snippets', '/library/images')).toBe(false);
    expect(isNavActive('/library/images', '/library/snippets')).toBe(false);
  });
});

describe('AppShell theme toggle (#430)', () => {
  beforeEach(() => {
    window.localStorage.clear();
    appearance.activate('dark');
  });

  afterEach(() => {
    appearance.activate('dark');
    window.localStorage.clear();
  });

  it('mounts the slider in the nav footer at the bottom of the menu', () => {
    setUser('admin');
    render(AppShell, { props: { pathname: '/labs' } });

    const nav = screen.getByTestId('app-nav');
    const footer = screen.getByTestId('app-nav-footer');
    expect(nav).toContainElement(footer);
    expect(footer).toContainElement(screen.getByTestId('theme-toggle'));
  });

  it('flips the active preset when the slider is clicked', async () => {
    setUser('user');
    render(AppShell, { props: { pathname: '/labs' } });

    await fireEvent.click(screen.getByTestId('theme-toggle'));
    expect(get(appearance).activeThemeId).toBe('light');

    await fireEvent.click(screen.getByTestId('theme-toggle'));
    expect(get(appearance).activeThemeId).toBe('dark');
  });
});
