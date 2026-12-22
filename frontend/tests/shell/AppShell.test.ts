// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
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

// Svelte sets `inert` as a DOM property; browsers reflect it to the attribute,
// jsdom (no inert support) keeps it as a plain property.
function isInert(element: Element | null): boolean {
  return (
    !!element &&
    (element.hasAttribute('inert') || (element as HTMLElement & { inert?: boolean }).inert === true)
  );
}

function insideInert(element: Element): boolean {
  for (let node: Element | null = element; node; node = node.parentElement) {
    if (isInert(node)) return true;
  }
  return false;
}

describe('AppShell narrow-viewport drawer (#775)', () => {
  // jsdom has no inert: model the browser rule that an element inside an
  // inert subtree cannot take focus, so focus-restore bugs show up here.
  const nativeFocus = HTMLElement.prototype.focus;
  beforeEach(() => {
    vi.spyOn(HTMLElement.prototype, 'focus').mockImplementation(function (
      this: HTMLElement,
      options?: FocusOptions
    ) {
      if (insideInert(this)) return;
      nativeFocus.call(this, options);
    });
  });
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('starts closed with the menu button collapsed and the content interactive', () => {
    setUser('admin');
    render(AppShell, { props: { pathname: '/labs' } });

    const toggle = screen.getByTestId('app-nav-toggle');
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(toggle).toHaveAttribute('aria-controls', 'app-nav');
    expect(screen.getByTestId('app-nav')).toHaveAttribute('data-open', 'false');
    // Closed below md: hidden; md:flex restores the desktop sidebar.
    expect(screen.getByTestId('app-nav').className).toMatch(/(^|\s)hidden(\s|$)/);
    expect(screen.getByTestId('app-nav').className).toContain('md:flex');
    expect(screen.queryByTestId('app-nav-backdrop')).toBeNull();
    expect(isInert(screen.getByTestId('app-content'))).toBe(false);
  });

  it('opens as an overlay drawer, moves focus in, and makes the page inert', async () => {
    setUser('admin');
    render(AppShell, { props: { pathname: '/labs' } });

    await fireEvent.click(screen.getByTestId('app-nav-toggle'));

    const nav = screen.getByTestId('app-nav');
    expect(nav).toHaveAttribute('data-open', 'true');
    expect(nav.className).toContain('fixed');
    expect(screen.getByTestId('app-nav-toggle')).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByTestId('app-nav-backdrop')).toBeInTheDocument();
    expect(isInert(screen.getByTestId('app-content'))).toBe(true);
    expect(document.activeElement).toBe(screen.getByTestId('app-nav-close'));
  });

  it('closes with Escape and returns focus to the menu button', async () => {
    setUser('admin');
    render(AppShell, { props: { pathname: '/labs' } });
    await fireEvent.click(screen.getByTestId('app-nav-toggle'));

    await fireEvent.keyDown(window, { key: 'Escape' });

    expect(screen.getByTestId('app-nav')).toHaveAttribute('data-open', 'false');
    expect(isInert(screen.getByTestId('app-content'))).toBe(false);
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('app-nav-toggle')));
  });

  it('closes from the close button and from the backdrop', async () => {
    setUser('admin');
    render(AppShell, { props: { pathname: '/labs' } });

    await fireEvent.click(screen.getByTestId('app-nav-toggle'));
    await fireEvent.click(screen.getByTestId('app-nav-close'));
    expect(screen.getByTestId('app-nav')).toHaveAttribute('data-open', 'false');
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('app-nav-toggle')));

    await fireEvent.click(screen.getByTestId('app-nav-toggle'));
    await fireEvent.click(screen.getByTestId('app-nav-backdrop'));
    expect(screen.getByTestId('app-nav')).toHaveAttribute('data-open', 'false');
    expect(screen.queryByTestId('app-nav-backdrop')).toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('app-nav-toggle')));
  });

  it('cannot focus anything behind the open drawer (inert model sanity check)', async () => {
    setUser('admin');
    render(AppShell, { props: { pathname: '/labs' } });
    await fireEvent.click(screen.getByTestId('app-nav-toggle'));

    screen.getByTestId('app-logout').focus();

    expect(document.activeElement).not.toBe(screen.getByTestId('app-logout'));
  });

  it('closes when a nav link is followed, even to the current page', async () => {
    setUser('admin');
    render(AppShell, { props: { pathname: '/labs' } });

    await fireEvent.click(screen.getByTestId('app-nav-toggle'));
    const link = screen.getByTestId('nav-labs');
    link.addEventListener('click', (event) => event.preventDefault(), { once: true });
    await fireEvent.click(link);

    expect(screen.getByTestId('app-nav')).toHaveAttribute('data-open', 'false');
    // Same page, so no navigation takes focus: it returns to the menu button.
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('app-nav-toggle')));
  });

  it('leaves focus to the new page when a link goes elsewhere', async () => {
    setUser('admin');
    render(AppShell, { props: { pathname: '/labs' } });

    await fireEvent.click(screen.getByTestId('app-nav-toggle'));
    const link = screen.getByTestId('nav-users');
    link.addEventListener('click', (event) => event.preventDefault(), { once: true });
    await fireEvent.click(link);

    expect(screen.getByTestId('app-nav')).toHaveAttribute('data-open', 'false');
    await tick();
    expect(document.activeElement).not.toBe(screen.getByTestId('app-nav-toggle'));
  });

  it('closes when the route changes (back/forward)', async () => {
    setUser('admin');
    const { rerender } = render(AppShell, { props: { pathname: '/labs' } });

    await fireEvent.click(screen.getByTestId('app-nav-toggle'));
    expect(screen.getByTestId('app-nav')).toHaveAttribute('data-open', 'true');

    await rerender({ pathname: '/manage/users' });
    expect(screen.getByTestId('app-nav')).toHaveAttribute('data-open', 'false');
  });

  it('leaves Escape alone while closed', async () => {
    setUser('admin');
    render(AppShell, { props: { pathname: '/labs' } });
    const logout = screen.getByTestId('app-logout');
    logout.focus();

    const event = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
    window.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(false);
    expect(screen.getByTestId('app-nav')).toHaveAttribute('data-open', 'false');
    expect(document.activeElement).toBe(logout);
  });

  it('keeps an accessible name on the sign-out button when its label is hidden', () => {
    setUser('admin');
    render(AppShell, { props: { pathname: '/labs' } });
    expect(screen.getByRole('button', { name: 'Sign out' })).toBe(screen.getByTestId('app-logout'));
  });
});
