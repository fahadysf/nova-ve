// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { get } from 'svelte/store';
import ThemeToggle from '$lib/components/ThemeToggle.svelte';
import { appearance, type SavedTheme } from '$lib/stores/appearance';

const CUSTOM_LIGHT: SavedTheme = {
  id: '',
  name: 'Paper',
  appearance: 'light',
  accent: '#22c55e',
  iconPack: 'classic',
  templateIcons: {},
  iconStyle: 'flat',
  iconColors: 'theme'
};

beforeEach(() => {
  window.localStorage.clear();
  appearance.activate('dark');
});

afterEach(() => {
  appearance.activate('dark');
  window.localStorage.clear();
});

describe('ThemeToggle (#430)', () => {
  it('renders a slider switch reflecting the active Dark preset', () => {
    render(ThemeToggle);
    const toggle = screen.getByTestId('theme-toggle');
    expect(toggle).toHaveAttribute('role', 'switch');
    expect(toggle).toHaveAttribute('aria-checked', 'false');
    expect(toggle).toHaveAttribute('aria-label', 'Switch to light theme');
    expect(toggle).toHaveAttribute('title', 'Switch to light theme');
  });

  it('activates the built-in Light preset on click', async () => {
    render(ThemeToggle);
    const toggle = screen.getByTestId('theme-toggle');
    await fireEvent.click(toggle);
    const state = get(appearance);
    expect(state.activeThemeId).toBe('light');
    expect(state.activeTheme.builtIn).toBe(true);
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    expect(toggle).toHaveAttribute('aria-label', 'Switch to dark theme');
  });

  it('flips back to Dark on a second click', async () => {
    render(ThemeToggle);
    const toggle = screen.getByTestId('theme-toggle');
    await fireEvent.click(toggle);
    await fireEvent.click(toggle);
    expect(get(appearance).activeThemeId).toBe('dark');
    expect(screen.getByTestId('theme-toggle')).toHaveAttribute('aria-checked', 'false');
  });

  it('switching presets leaves saved custom themes untouched', async () => {
    const saved = appearance.saveTheme(CUSTOM_LIGHT);
    expect(saved.ok).toBe(true);
    const custom = get(appearance).themes.find((theme) => theme.name === 'Paper');
    expect(custom).toBeDefined();
    appearance.activate(custom!.id);
    expect(get(appearance).activeTheme.appearance).toBe('light');

    render(ThemeToggle);
    await fireEvent.click(screen.getByTestId('theme-toggle'));

    const state = get(appearance);
    // The toggle flips to the Dark preset, not to a custom theme, and the
    // saved "Paper" theme survives for the profile editor.
    expect(state.activeThemeId).toBe('dark');
    expect(state.themes.some((theme) => theme.name === 'Paper')).toBe(true);
  });
});
