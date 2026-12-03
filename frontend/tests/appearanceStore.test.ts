// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// #421 — saved appearance themes: browser-local persistence of the active
// theme and the user's custom themes, with defensive handling of missing or
// malformed stored preferences.
import { get } from 'svelte/store';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  APPEARANCE_STORAGE_KEY,
  BUILTIN_THEMES,
  applyAppearance,
  applyThemeToDocument,
  createAppearanceStore,
  parseAppearancePrefs,
  safeLocalStorage,
  type SavedTheme
} from '$lib/stores/appearance';

interface MemoryStorage extends Storage {
  dump(): Record<string, string>;
}

function memoryStorage(initial: Record<string, string> = {}): MemoryStorage {
  const map = new Map<string, string>(Object.entries(initial));
  return {
    get length() {
      return map.size;
    },
    clear: () => map.clear(),
    getItem: (key) => (map.has(key) ? map.get(key)! : null),
    key: (index) => [...map.keys()][index] ?? null,
    removeItem: (key) => {
      map.delete(key);
    },
    setItem: (key, value) => {
      map.set(key, String(value));
    },
    dump: () => Object.fromEntries(map)
  };
}

function customTheme(overrides: Partial<SavedTheme> = {}): SavedTheme {
  return {
    id: '',
    name: 'Teaching',
    appearance: 'light',
    accent: null,
    iconPack: 'network',
    templateIcons: { 'iol:iol': 'glyph:router' },
    ...overrides
  };
}

describe('parseAppearancePrefs (#421)', () => {
  it('returns the built-in Dark theme when nothing is stored', () => {
    expect(parseAppearancePrefs(null)).toEqual({ activeThemeId: 'dark', themes: [] });
    expect(parseAppearancePrefs('')).toEqual({ activeThemeId: 'dark', themes: [] });
  });

  it('recovers the active theme and the saved custom themes', () => {
    const stored = JSON.stringify({
      version: 1,
      activeThemeId: 'theme-abc',
      themes: [
        {
          id: 'theme-abc',
          name: 'Teaching',
          appearance: 'light',
          accent: '#8B5CF6',
          iconPack: 'network',
          templateIcons: { 'iol:iol': 'asset:Router.svg', 'qemu:vyos': 'glyph:router' }
        }
      ]
    });
    const prefs = parseAppearancePrefs(stored);
    expect(prefs.activeThemeId).toBe('theme-abc');
    expect(prefs.themes).toHaveLength(1);
    expect(prefs.themes[0]).toEqual({
      id: 'theme-abc',
      name: 'Teaching',
      appearance: 'light',
      accent: '#8b5cf6',
      iconPack: 'network',
      templateIcons: { 'iol:iol': 'asset:Router.svg', 'qemu:vyos': 'glyph:router' },
      // #431: themes saved before the icon library get its defaults.
      iconStyle: 'flat',
      iconColors: 'theme'
    });
  });

  it('falls back to Dark when the stored payload is not JSON or not an object', () => {
    for (const raw of ['{not json', 'null', '[]', '"light"', '42', 'true', 'undefined']) {
      expect(parseAppearancePrefs(raw)).toEqual({ activeThemeId: 'dark', themes: [] });
    }
  });

  it('preserves valid console font preferences and drops invalid values', () => {
    const stored = JSON.stringify({
      version: 1,
      activeThemeId: 'theme-font',
      themes: [
        {
          id: 'theme-font',
          name: 'Console',
          appearance: 'dark',
          accent: null,
          consoleFont: '  FiraCode Nerd Font Mono  ',
          consoleFontSize: 13,
          iconPack: 'library',
          templateIcons: {}
        },
        {
          id: 'theme-bad-font',
          name: 'Bad Console',
          appearance: 'dark',
          accent: null,
          consoleFont: 'Bad\nFont',
          consoleFontSize: 99,
          iconPack: 'library',
          templateIcons: {}
        }
      ]
    });
    const prefs = parseAppearancePrefs(stored);
    expect(prefs.themes[0]).toMatchObject({
      consoleFont: 'FiraCode Nerd Font Mono',
      consoleFontSize: 13
    });
    expect(prefs.themes[1].consoleFont).toBeUndefined();
    expect(prefs.themes[1].consoleFontSize).toBeUndefined();
  });

  it('repairs malformed themes instead of throwing', () => {
    const stored = JSON.stringify({
      activeThemeId: 7,
      themes: [
        'nope',
        null,
        { id: 'theme-ok', name: 12, appearance: 'beige', iconPack: {}, templateIcons: 'x', accent: 'not-a-color' },
        { id: 'theme-refs', name: 'Refs', appearance: 'light', accent: '#ABC', templateIcons: { ok: 'glyph:router', bad: 'glyph:nope', worse: 'Router.png', num: 5, svg: 'asset:Router.svg' } },
        { id: 'dark', name: 'Impersonator', appearance: 'dark' },
        { id: '', name: 'No id', appearance: 'dark' },
        { id: 'theme-dup', name: 'First', appearance: 'dark' },
        { id: 'theme-dup', name: 'Second', appearance: 'light' },
        { id: 'theme-active', name: 'Active', appearance: 'dark' }
      ]
    });
    const prefs = parseAppearancePrefs(stored);
    expect(prefs.activeThemeId).toBe('dark');
    expect(prefs.themes.map((theme) => [theme.id, theme.name, theme.appearance, theme.iconPack, theme.accent])).toEqual([
      ['theme-ok', 'Untitled theme', 'dark', 'library', null],
      ['theme-refs', 'Refs', 'light', 'library', '#aabbcc'],
      ['theme-dup', 'First', 'dark', 'library', null],
      ['theme-active', 'Active', 'dark', 'library', null]
    ]);
    expect(prefs.themes[0].templateIcons).toEqual({});
    expect(prefs.themes[1].templateIcons).toEqual({ ok: 'glyph:router', svg: 'asset:Router.svg' });
  });

  it('normalizes a valid canvasBackground and drops invalid values (#641)', () => {
    const stored = JSON.stringify({
      version: 1,
      activeThemeId: 'theme-canvas',
      themes: [
        { id: 'theme-canvas', name: 'Canvas', appearance: 'dark', accent: null, canvasBackground: '#ABC', iconPack: 'library', templateIcons: {} },
        { id: 'theme-bad-canvas', name: 'Bad', appearance: 'light', accent: null, canvasBackground: 'red; background: url(x)', iconPack: 'library', templateIcons: {} },
        { id: 'theme-null-canvas', name: 'Null', appearance: 'light', accent: null, canvasBackground: null, iconPack: 'library', templateIcons: {} }
      ]
    });
    const prefs = parseAppearancePrefs(stored);
    expect(prefs.themes[0].canvasBackground).toBe('#aabbcc');
    expect(prefs.themes[1].canvasBackground).toBeUndefined();
    expect(prefs.themes[2].canvasBackground).toBeUndefined();
  });

  it('accepts a built-in active id and ignores an unknown one', () => {
    expect(parseAppearancePrefs(JSON.stringify({ activeThemeId: 'light' })).activeThemeId).toBe('light');
    expect(parseAppearancePrefs(JSON.stringify({ activeThemeId: 'theme-gone' })).activeThemeId).toBe('dark');
  });
});

describe('appearance store (#421)', () => {
  let storage: MemoryStorage;
  let originalLocalStorage: PropertyDescriptor | undefined;

  beforeEach(() => {
    storage = memoryStorage();
    delete document.documentElement.dataset.theme;
    document.documentElement.removeAttribute('style');
  });

  afterEach(() => {
    if (originalLocalStorage) {
      Object.defineProperty(window, 'localStorage', originalLocalStorage);
      originalLocalStorage = undefined;
    }
  });

  it('starts on the built-in Dark theme without touching storage', () => {
    const store = createAppearanceStore({ storage });
    const state = get(store);
    expect(state.activeTheme).toMatchObject({ id: 'dark', appearance: 'dark', accent: null });
    expect(state.effectiveTheme).toBe(state.activeTheme);
    expect(state.previewTheme).toBeNull();
    expect(state.themes.map((theme) => theme.id)).toEqual(['dark', 'light']);
    expect(storage.getItem(APPEARANCE_STORAGE_KEY)).toBeNull();
  });

  it('persists the active theme and restores it across reloads', () => {
    const first = createAppearanceStore({ storage });
    expect(first.activate('light')).toBe(true);
    expect(JSON.parse(storage.getItem(APPEARANCE_STORAGE_KEY)!)).toMatchObject({
      version: 1,
      activeThemeId: 'light',
      themes: []
    });

    const reloaded = createAppearanceStore({ storage });
    expect(get(reloaded).activeTheme.id).toBe('light');
    expect(get(reloaded).activeTheme.appearance).toBe('light');
  });

  it('saves a custom theme, activates it and restores both after a reload', () => {
    const first = createAppearanceStore({ storage });
    const result = first.saveTheme(customTheme({ accent: '#8B5CF6' }));
    expect(result).toEqual({ ok: true, theme: expect.any(Object), persisted: true });
    const saved = (result as { theme: SavedTheme }).theme;
    expect(get(first).persisted).toBe(true);
    expect(saved.id).toBeTruthy();
    expect(saved.builtIn).toBeUndefined();
    expect(saved.accent).toBe('#8b5cf6');
    expect(get(first).themes.map((theme) => theme.id)).toEqual(['dark', 'light', saved.id]);

    first.activate(saved.id);
    const reloaded = createAppearanceStore({ storage });
    const state = get(reloaded);
    expect(state.themes).toHaveLength(3);
    expect(state.activeTheme).toEqual(saved);
  });

  it('edits an existing custom theme in place by id', () => {
    const store = createAppearanceStore({ storage });
    const saved = store.saveTheme(customTheme());
    expect(saved.ok).toBe(true);
    const id = (saved as { theme: SavedTheme }).theme.id;
    store.saveTheme({ ...(saved as { theme: SavedTheme }).theme, name: 'Lab evening', appearance: 'dark', accent: '#EA580C', iconPack: 'hardware' });
    const state = get(store);
    expect(state.themes).toHaveLength(3);
    expect(state.themes[2]).toMatchObject({ id, name: 'Lab evening', appearance: 'dark', accent: '#ea580c', iconPack: 'hardware' });
  });

  it('signals failure instead of substituting when a save is not allowed', () => {
    const store = createAppearanceStore({ storage });
    const before = JSON.stringify(get(store));

    const reserved = store.saveTheme(customTheme({ id: 'light', name: 'Hijacked' }));
    expect(reserved).toEqual({ ok: false, reason: 'reserved', message: expect.stringContaining('Built-in') });
    expect(get(store).themes.map((theme) => [theme.id, theme.name])).toEqual([
      ['dark', 'Dark'],
      ['light', 'Light']
    ]);
    expect(JSON.stringify(get(store))).toBe(before);
    expect(storage.getItem(APPEARANCE_STORAGE_KEY)).toBeNull();

    const full = createAppearanceStore({ storage });
    for (let index = 0; index < 50; index += 1) {
      expect(full.saveTheme(customTheme({ name: `Theme ${index}` })).ok).toBe(true);
    }
    const overflow = full.saveTheme(customTheme({ name: 'One too many' }));
    expect(overflow).toEqual({ ok: false, reason: 'capacity', message: expect.stringContaining('50') });
    expect(get(full).themes).toHaveLength(52);
    expect(JSON.parse(storage.getItem(APPEARANCE_STORAGE_KEY)!).themes).toHaveLength(50);
    // Updating an existing theme is still possible at capacity.
    const existing = get(full).themes[2];
    expect(full.saveTheme({ ...existing, name: 'Renamed' }).ok).toBe(true);
    expect(get(full).themes).toHaveLength(52);
  });

  it('never lets a custom theme shadow, edit or remove a built-in preset', () => {
    const store = createAppearanceStore({ storage });
    expect(store.saveTheme(customTheme({ id: 'light', name: 'Hijacked' })).ok).toBe(false);
    expect(store.saveTheme(customTheme({ id: 'dark', name: 'Hijacked' })).ok).toBe(false);
    store.removeTheme('dark');
    store.removeTheme('missing');
    expect(get(store).themes).toHaveLength(2);
    expect(get(store).activeThemeId).toBe('dark');
  });

  it('falls back to Dark when the active custom theme is removed', () => {
    const store = createAppearanceStore({ storage });
    const saved = store.saveTheme(customTheme({ appearance: 'light' }));
    const id = (saved as { theme: SavedTheme }).theme.id;
    store.activate(id);
    expect(get(store).activeThemeId).toBe(id);
    store.removeTheme(id);
    const state = get(store);
    expect(state.themes.map((theme) => theme.id)).toEqual(['dark', 'light']);
    expect(state.activeTheme).toMatchObject({ id: 'dark', appearance: 'dark' });
  });

  it('ignores activation of unknown themes', () => {
    const store = createAppearanceStore({ storage });
    store.activate('does-not-exist');
    expect(get(store).activeThemeId).toBe('dark');
    expect(storage.getItem(APPEARANCE_STORAGE_KEY)).toBeNull();
  });

  it('previews a theme without persisting it and returns to the active theme afterwards', () => {
    const store = createAppearanceStore({ storage });
    const before = storage.getItem(APPEARANCE_STORAGE_KEY);
    store.preview(customTheme({ name: 'Scratch', appearance: 'light', accent: '#22C55E' }));
    expect(get(store).previewTheme).toMatchObject({ name: 'Scratch', accent: '#22c55e' });
    expect(get(store).effectiveTheme.appearance).toBe('light');
    expect(get(store).activeTheme.id).toBe('dark');
    expect(storage.getItem(APPEARANCE_STORAGE_KEY)).toBe(before);
    store.preview(null);
    expect(get(store).previewTheme).toBeNull();
    expect(get(store).effectiveTheme).toBe(get(store).activeTheme);
  });

  it('clears the preview when another theme is activated', () => {
    const store = createAppearanceStore({ storage });
    store.preview(customTheme({ appearance: 'light' }));
    store.activate('light');
    expect(get(store).previewTheme).toBeNull();
    expect(get(store).effectiveTheme.id).toBe('light');
  });

  it('keeps working for the session when storage is unavailable, without claiming a durable save', () => {
    const broken = memoryStorage();
    broken.setItem = vi.fn(() => {
      throw new Error('QuotaExceededError');
    });
    const store = createAppearanceStore({ storage: broken });
    expect(get(store).persisted).toBe(true);
    expect(() => store.activate('light')).not.toThrow();
    expect(store.activate('light')).toBe(false);
    expect(get(store).activeTheme.id).toBe('light');
    const saved = store.saveTheme(customTheme());
    expect(saved).toEqual({ ok: true, theme: expect.any(Object), persisted: false });
    expect(get(store).themes.map((theme) => theme.id)).toEqual(['dark', 'light', (saved as { theme: SavedTheme }).theme.id]);
    // The UI can tell the user: this session only.
    expect(get(store).persisted).toBe(false);
  });

  it('reports a write that starts failing mid-session and recovers on the next good write', () => {
    const flaky = memoryStorage();
    const store = createAppearanceStore({ storage: flaky });
    const original = flaky.setItem.bind(flaky);
    let fail = false;
    flaky.setItem = vi.fn((key: string, value: string) => {
      if (fail) throw new DOMException('QuotaExceededError');
      original(key, value);
    });
    expect(store.activate('light')).toBe(true);
    fail = true;
    expect(store.saveTheme(customTheme({ name: 'Half saved' }))).toMatchObject({ ok: true, persisted: false });
    expect(get(store).persisted).toBe(false);
    expect(JSON.parse(flaky.getItem(APPEARANCE_STORAGE_KEY)!).activeThemeId).toBe('light');
    fail = false;
    expect(store.activate('dark')).toBe(true);
    expect(get(store).persisted).toBe(true);
  });

  it('treats a missing storage as session-only from the start', () => {
    const store = createAppearanceStore({ storage: null });
    expect(get(store).persisted).toBe(false);
    expect(store.activate('light')).toBe(false);
    expect(store.saveTheme(customTheme())).toMatchObject({ ok: true, persisted: false });
    expect(store.activate('nope')).toBe(false);
  });

  it('reads nothing from storage while prerendering', () => {
    const store = createAppearanceStore({ storage, browser: false });
    store.activate('light');
    expect(get(store).activeTheme.id).toBe('light');
    expect(storage.getItem(APPEARANCE_STORAGE_KEY)).toBeNull();
    expect(storage.length).toBe(0);
  });

  it('works in memory when the localStorage getter itself throws', () => {
    originalLocalStorage = Object.getOwnPropertyDescriptor(window, 'localStorage');
    const throwing = vi.fn(() => {
      throw new DOMException('The operation is insecure.', 'SecurityError');
    });
    Object.defineProperty(window, 'localStorage', { configurable: true, get: throwing });

    expect(safeLocalStorage()).toBeNull();
    expect(throwing).toHaveBeenCalledTimes(1);
    let store: ReturnType<typeof createAppearanceStore> | undefined;
    expect(() => {
      store = createAppearanceStore();
    }).not.toThrow();
    expect(get(store!)).toMatchObject({ activeThemeId: 'dark' });
    expect(() => store!.activate('light')).not.toThrow();
    expect(get(store!).activeTheme.id).toBe('light');
    expect(store!.saveTheme(customTheme()).ok).toBe(true);
    // A reload with no storage falls back to the defaults instead of throwing.
    expect(() => store!.reload()).not.toThrow();
    expect(get(store!).activeTheme.id).toBe('dark');
    expect(throwing).toHaveBeenCalledTimes(2);
  });

  it('reloads preferences when another tab changes them', () => {
    const store = createAppearanceStore({ storage });
    storage.setItem(
      APPEARANCE_STORAGE_KEY,
      JSON.stringify({ version: 1, activeThemeId: 'light', themes: [customTheme({ id: 'theme-x', name: 'X', appearance: 'dark' })] })
    );
    expect(get(store).activeTheme.id).toBe('dark');
    store.reload();
    const state = get(store);
    expect(state.activeTheme.id).toBe('light');
    expect(state.themes.map((theme) => theme.id)).toEqual(['dark', 'light', 'theme-x']);
    // A reload with unchanged storage does not republish to subscribers.
    const published: unknown[] = [];
    const unsubscribe = store.subscribe((next) => published.push(next));
    store.reload();
    expect(published).toHaveLength(1);
    unsubscribe();
  });
});

describe('applying a theme to the document (#421)', () => {
  beforeEach(() => {
    delete document.documentElement.dataset.theme;
    document.documentElement.removeAttribute('style');
  });

  it('marks the document for light and clears the mark for dark', () => {
    applyAppearance(document, 'light');
    expect(document.documentElement.dataset.theme).toBe('light');
    applyAppearance(document, 'dark');
    expect(document.documentElement.hasAttribute('data-theme')).toBe(false);
    expect(BUILTIN_THEMES.map((theme) => [theme.appearance, theme.accent])).toEqual([
      ['dark', null],
      ['light', null]
    ]);
  });

  it('applies the palette and the accent variables together, and resets to the base palette', () => {
    const root = document.documentElement;
    applyThemeToDocument(document, { appearance: 'light', accent: '#8B5CF6' });
    expect(root.dataset.theme).toBe('light');
    expect(root.style.getPropertyValue('--blue-500-rgb')).toBe('139 92 246');
    expect(root.style.getPropertyValue('--accent')).toBe('rgb(139 92 246)');
    expect(root.style.getPropertyValue('--border-focus')).toBe('rgb(139 92 246)');
    expect(root.style.getPropertyValue('--accent-soft')).toMatch(/^rgb\(139 92 246 \/ 0\.1\)$/);

    applyThemeToDocument(document, { appearance: 'dark', accent: null });
    expect(root.hasAttribute('data-theme')).toBe(false);
    expect(root.style.getPropertyValue('--blue-500-rgb')).toBe('');
    expect(root.style.getPropertyValue('--accent')).toBe('');
    expect(root.getAttribute('style')).toBe('');
  });

  it('sets and clears the canvas background variables (#641)', () => {
    const root = document.documentElement;
    applyThemeToDocument(document, { appearance: 'dark', accent: null, canvasBackground: '#123456' });
    expect(root.style.getPropertyValue('--bg-canvas')).toBe('#123456');
    expect(root.style.getPropertyValue('--xy-background-color')).toBe('#123456');
    expect(root.style.getPropertyValue('--canvas-grid')).toMatch(/^rgb\(/);
    applyThemeToDocument(document, { appearance: 'light', accent: null, canvasBackground: '#F8FAFC' });
    expect(root.dataset.theme).toBe('light');
    expect(root.style.getPropertyValue('--bg-canvas')).toBe('#f8fafc');
    applyThemeToDocument(document, { appearance: 'dark', accent: null });
    expect(root.style.getPropertyValue('--bg-canvas')).toBe('');
    expect(root.style.getPropertyValue('--xy-background-color')).toBe('');
    expect(root.style.getPropertyValue('--canvas-grid')).toBe('');
    expect(root.getAttribute('style')).toBe('');
  });

  it('persists canvasBackground across reloads (#641)', () => {
    const storage = memoryStorage();
    const first = createAppearanceStore({ storage });
    const result = first.saveTheme(customTheme({ canvasBackground: '#0F172A' }));
    expect(result.ok).toBe(true);
    const saved = (result as { theme: SavedTheme }).theme;
    expect(saved.canvasBackground).toBe('#0f172a');
    first.activate(saved.id);
    const reloaded = createAppearanceStore({ storage });
    expect(get(reloaded).activeTheme.canvasBackground).toBe('#0f172a');
  });

  it('ignores an invalid accent and keeps the base palette', () => {
    applyThemeToDocument(document, { appearance: 'dark', accent: 'red; background: url(x)' });
    expect(document.documentElement.style.getPropertyValue('--accent')).toBe('');
  });
});
