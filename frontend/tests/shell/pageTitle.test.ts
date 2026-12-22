// SPDX-License-Identifier: Apache-2.0

import { render } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  APP_TITLE,
  formatTitle,
  isLabEditorPath,
  labEditorTitle,
  labNameFromPath,
  titleForPath,
} from '$lib/components/shell/pageTitle';
import { DESKTOP_MIN_WIDTH_PX, NAV_SECTIONS } from '$lib/components/shell/nav';
import resolveConfig from 'tailwindcss/resolveConfig';
import tailwindConfig from '../../tailwind.config.js';
import { setPagePathname } from '../mocks/appStores';

// The root layout checks the session on mount; keep that off the network.
vi.mock('$lib/stores/auth', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/stores/auth')>();
  return { ...actual, checkAuth: vi.fn(async () => undefined) };
});

describe('titleForPath (#774)', () => {
  it('names every left-navigation page after its nav label', () => {
    for (const section of NAV_SECTIONS) {
      for (const item of section.items) {
        expect(titleForPath(item.href)).toBe(`${item.label} · nova-ve`);
      }
    }
  });

  it('names the pages that are not in the navigation', () => {
    expect(titleForPath('/login')).toBe('Sign in · nova-ve');
    expect(titleForPath('/profile')).toBe('Profile · nova-ve');
    expect(titleForPath('/admin/docker-images')).toBe('Docker Images · nova-ve');
  });

  it('keeps the section name on nested routes and ignores a trailing slash', () => {
    expect(titleForPath('/manage/users/42')).toBe('Users · nova-ve');
    expect(titleForPath('/system/logs/')).toBe('Logs · nova-ve');
    // Longest href wins: /manage/labs is not swallowed by a shorter prefix.
    expect(titleForPath('/manage/labs')).toBe('Lab Management · nova-ve');
  });

  it('falls back to the app name, never an empty title', () => {
    expect(titleForPath('/')).toBe(APP_TITLE);
    expect(titleForPath('/no-such-page')).toBe(APP_TITLE);
    expect(titleForPath('/manage/users-x')).toBe(APP_TITLE);
  });

  it('leaves the lab editor to name itself', () => {
    expect(isLabEditorPath('/labs/folder/demo.json')).toBe(true);
    expect(isLabEditorPath('/labs')).toBe(false);
    expect(isLabEditorPath('/labs/')).toBe(false);
    expect(titleForPath('/labs/folder/demo.json')).toBeNull();
    expect(titleForPath('/labs')).toBe('Labs · nova-ve');
  });
});

describe('labEditorTitle / formatTitle (#774)', () => {
  it('uses the lab name, then a name from the path, then "Lab"', () => {
    expect(labEditorTitle('Core OSPF', 'x/other.json')).toBe('Core OSPF · nova-ve');
    expect(labEditorTitle('  spaced  ')).toBe('spaced · nova-ve');
    expect(labEditorTitle(null, 'campus/Core OSPF.json')).toBe('Core OSPF · nova-ve');
    expect(labEditorTitle('   ', 'edge.json')).toBe('edge · nova-ve');
    expect(labEditorTitle(null)).toBe('Lab · nova-ve');
    expect(labEditorTitle(null, '')).toBe('Lab · nova-ve');
  });

  it('derives a readable name from a lab path', () => {
    expect(labNameFromPath('folder/sub/My Lab.JSON')).toBe('My Lab');
    expect(labNameFromPath('/top.json/')).toBe('top');
    // Route params arrive decoded; a literal % in a file name stays as is.
    expect(labNameFromPath('100%25.json')).toBe('100%25');
    expect(labNameFromPath(undefined)).toBe('');
  });

  it('formats a blank page name as the bare app name', () => {
    expect(formatTitle('')).toBe('nova-ve');
    expect(formatTitle(undefined)).toBe('nova-ve');
  });
});

describe('drawer breakpoint (#775)', () => {
  it('matches the Tailwind md screen the shell classes use', () => {
    const screens = resolveConfig(tailwindConfig).theme.screens as Record<string, string>;
    expect(screens.md).toBe(`${DESKTOP_MIN_WIDTH_PX}px`);
  });
});

describe('root layout sets the document title (#774)', () => {
  afterEach(() => {
    setPagePathname('/');
  });

  it('titles the current route and follows navigation', async () => {
    setPagePathname('/labs');
    const { default: RootLayout } = await import('../../src/routes/+layout.svelte');
    render(RootLayout);
    await tick();
    expect(document.title).toBe('Labs · nova-ve');

    setPagePathname('/system/settings');
    await tick();
    expect(document.title).toBe('Settings · nova-ve');

    setPagePathname('/login');
    await tick();
    expect(document.title).toBe('Sign in · nova-ve');
  });
});
