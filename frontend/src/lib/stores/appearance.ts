/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

import { derived, get, writable } from 'svelte/store';
import { browser } from '$app/environment';
import { DEFAULT_ICON_PACK_ID, isIconRef } from '$lib/services/nodeIcons';
import { isNodeIconColors, isNodeIconStyle, type NodeIconColors, type NodeIconStyle } from '$lib/icons/library';
import {
  accentVariables,
  canvasBackgroundVariables,
  normalizeAccentHex,
  normalizeCanvasBackground,
  type ThemeAppearance
} from '$lib/services/themeAccent';

import {
  normalizeConsoleColors,
  normalizeConsoleFont,
  normalizeConsoleFontSize,
  type ConsoleColors
} from '$lib/services/consoleColors';

export type { ThemeAppearance };

/*
 * Saved appearance themes (#421). Themes are a per-browser preference like
 * canvasPrefs: the active theme and the user's custom themes live in
 * localStorage, there is no backend copy. Built-in presets (Dark, Light)
 * cannot be edited or removed; a custom theme is a named variant of one of
 * those palettes plus an optional accent color, a node icon pack and
 * optional per-template icons.
 */
export interface SavedTheme {
  id: string;
  name: string;
  appearance: ThemeAppearance;
  /** Accent color as ``#rrggbb``, or null for the base palette's accent. */
  accent: string | null;
  /** Canvas background as ``#rrggbb``, or null/omitted to follow the base appearance. */
  canvasBackground?: string | null;
  /** Guacamole terminal colors. When absent, follow the base appearance. */
  consoleColors?: ConsoleColors;
  /** Preferred Guacamole terminal font family. When absent, use system default. */
  consoleFont?: string;
  /** Preferred Guacamole terminal font size (pt, 6–72). When absent, use system default. */
  consoleFontSize?: number;
  /** Icon pack id (see ICON_PACKS); unknown ids resolve to the default pack. */
  iconPack: string;
  /** ``${type}:${template}`` → icon reference (``glyph:<name>`` | ``asset:<file>``). */
  templateIcons: Record<string, string>;
  /** Library icon rendering (#431): flat two-tone or gradient fills. */
  iconStyle: NodeIconStyle;
  /** Library icon colors (#431): theme tokens or each vendor's brand color. */
  iconColors: NodeIconColors;
  /** Present on the built-in presets only. */
  builtIn?: true;
}

export const BUILTIN_THEMES: readonly SavedTheme[] = [
  { id: 'dark', name: 'Dark', appearance: 'dark', accent: null, iconPack: DEFAULT_ICON_PACK_ID, templateIcons: {}, iconStyle: 'flat', iconColors: 'theme', builtIn: true },
  { id: 'light', name: 'Light', appearance: 'light', accent: null, iconPack: DEFAULT_ICON_PACK_ID, templateIcons: {}, iconStyle: 'flat', iconColors: 'theme', builtIn: true }
];

export const APPEARANCE_STORAGE_KEY = 'nova-ve.appearance';

const STORAGE_VERSION = 1;
const MAX_THEME_NAME = 60;
const MAX_CUSTOM_THEMES = 50;
const MAX_TEMPLATE_ICONS = 500;
const UNTITLED_THEME = 'Untitled theme';

export interface AppearancePrefs {
  activeThemeId: string;
  /** Custom themes only; the built-in presets are always present. */
  themes: SavedTheme[];
}

export interface AppearanceState {
  /** Built-in presets first, then custom themes in creation order. */
  themes: SavedTheme[];
  activeThemeId: string;
  activeTheme: SavedTheme;
  /** Non-null while the settings UI previews an unsaved theme. */
  previewTheme: SavedTheme | null;
  /** What the UI renders right now: the preview, else the active theme. */
  effectiveTheme: SavedTheme;
  /**
   * False once a write to browser storage failed: the preference still
   * applies for this session, but it will not survive a reload.
   */
  persisted: boolean;
}

export type SaveThemeFailure = 'reserved' | 'invalid' | 'capacity';

export type SaveThemeResult =
  | { ok: true; theme: SavedTheme; persisted: boolean }
  | { ok: false; reason: SaveThemeFailure; message: string };

export function isThemeAppearance(value: unknown): value is ThemeAppearance {
  return value === 'dark' || value === 'light';
}

function cleanName(value: unknown): string {
  const name = typeof value === 'string' ? value.trim().slice(0, MAX_THEME_NAME) : '';
  return name || UNTITLED_THEME;
}

function cleanTemplateIcons(value: unknown): Record<string, string> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
  const icons: Record<string, string> = {};
  for (const [key, ref] of Object.entries(value as Record<string, unknown>)) {
    if (Object.keys(icons).length >= MAX_TEMPLATE_ICONS) break;
    if (key && key.length <= 200 && isIconRef(ref)) icons[key] = ref;
  }
  return icons;
}

/** Validate one persisted or incoming theme; null when it cannot be used. */
export function sanitizeTheme(value: unknown): SavedTheme | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  const id = typeof raw.id === 'string' ? raw.id.trim() : '';
  // Built-in ids are reserved: a stored look-alike is dropped, never merged.
  if (!id || id.length > 100 || BUILTIN_THEMES.some((theme) => theme.id === id)) return null;
  const consoleColors = normalizeConsoleColors(raw.consoleColors);
  const consoleFont = normalizeConsoleFont(raw.consoleFont);
  const consoleFontSize = normalizeConsoleFontSize(raw.consoleFontSize);
  const canvasBackground = normalizeCanvasBackground(raw.canvasBackground);
  return {
    id,
    ...(canvasBackground ? { canvasBackground } : {}),
    ...(consoleColors ? { consoleColors } : {}),
    ...(consoleFont ? { consoleFont } : {}),
    ...(consoleFontSize !== null ? { consoleFontSize } : {}),
    name: cleanName(raw.name),
    appearance: isThemeAppearance(raw.appearance) ? raw.appearance : 'dark',
    accent: normalizeAccentHex(raw.accent),
    iconPack: typeof raw.iconPack === 'string' && raw.iconPack ? raw.iconPack.slice(0, 60) : DEFAULT_ICON_PACK_ID,
    templateIcons: cleanTemplateIcons(raw.templateIcons),
    iconStyle: isNodeIconStyle(raw.iconStyle) ? raw.iconStyle : 'flat',
    iconColors: isNodeIconColors(raw.iconColors) ? raw.iconColors : 'theme'
  };
}

/** Parse the stored payload; never throws and always yields a usable state. */
export function parseAppearancePrefs(raw: string | null | undefined): AppearancePrefs {
  let payload: unknown = null;
  try {
    payload = raw ? JSON.parse(raw) : null;
  } catch {
    payload = null;
  }
  const record =
    payload && typeof payload === 'object' && !Array.isArray(payload) ? (payload as Record<string, unknown>) : {};
  const themes: SavedTheme[] = [];
  if (Array.isArray(record.themes)) {
    for (const candidate of record.themes) {
      if (themes.length >= MAX_CUSTOM_THEMES) break;
      const theme = sanitizeTheme(candidate);
      if (theme && !themes.some((existing) => existing.id === theme.id)) themes.push(theme);
    }
  }
  const requested = typeof record.activeThemeId === 'string' ? record.activeThemeId : '';
  const activeThemeId =
    requested === 'dark' || requested === 'light' || themes.some((theme) => theme.id === requested)
      ? requested
      : 'dark';
  return { activeThemeId, themes };
}

function newThemeId(): string {
  const random = Math.random().toString(36).slice(2, 8);
  return `theme-${Date.now().toString(36)}-${random}`;
}

/**
 * ``window.localStorage`` or null. The property getter itself can throw
 * (sandboxed frames, storage blocked by policy), so the lookup is guarded
 * separately from the JSON parsing.
 */
export function safeLocalStorage(): Storage | null {
  if (typeof window === 'undefined') return null;
  try {
    return window.localStorage ?? null;
  } catch {
    return null;
  }
}

/** Reflect a theme's palette on a document root (``data-theme``; Dark = no attribute). */
export function applyAppearance(doc: Document, appearance: ThemeAppearance): void {
  if (appearance === 'dark') {
    delete doc.documentElement.dataset.theme;
  } else {
    doc.documentElement.dataset.theme = appearance;
  }
}

const ACCENT_VARIABLE_NAMES = [
  '--blue-100-rgb',
  '--blue-200-rgb',
  '--blue-300-rgb',
  '--blue-400-rgb',
  '--blue-500-rgb',
  '--blue-600-rgb',
  '--blue-700-rgb',
  '--blue-800-rgb',
  '--blue-900-rgb',
  '--blue-950-rgb',
  '--accent',
  '--accent-hover',
  '--accent-press',
  '--accent-soft',
  '--accent-ring',
  '--border-focus',
  '--primary-action',
  '--primary-action-hover'
];

/**
 * Apply the palette and the accent of a theme to a document root. The
 * accent is a set of inline custom properties on ``<html>``, which win over
 * both the Dark defaults and the Light block; no accent means base palette.
 */
const CANVAS_VARIABLE_NAMES = ['--bg-canvas', '--xy-background-color', '--canvas-grid'];

export function applyThemeToDocument(
  doc: Document,
  theme: Pick<SavedTheme, 'appearance' | 'accent' | 'canvasBackground'>
): void {
  applyAppearance(doc, theme.appearance);
  const root = doc.documentElement;
  const accent = theme.accent ? normalizeAccentHex(theme.accent) : null;
  if (!accent) {
    for (const name of ACCENT_VARIABLE_NAMES) root.style.removeProperty(name);
  } else {
    const variables = accentVariables(accent, theme.appearance);
    for (const [name, value] of Object.entries(variables)) {
      root.style.setProperty(name, value);
    }
  }
  const canvas = theme.canvasBackground ? normalizeCanvasBackground(theme.canvasBackground) : null;
  if (!canvas) {
    for (const name of CANVAS_VARIABLE_NAMES) root.style.removeProperty(name);
    return;
  }
  for (const [name, value] of Object.entries(canvasBackgroundVariables(canvas))) {
    root.style.setProperty(name, value);
  }
}

export interface AppearanceStoreOptions {
  /** Storage to read/write; defaults to ``window.localStorage`` in the browser. */
  storage?: Pick<Storage, 'getItem' | 'setItem'> | null;
  /** SSR guard override for tests; defaults to the SvelteKit ``browser`` flag. */
  browser?: boolean;
}

export interface AppearanceStore {
  subscribe: (run: (state: AppearanceState) => void, invalidator?: () => void) => () => void;
  /**
   * Make a saved theme (built-in or custom) the active theme. Returns false
   * when the choice could not be written to storage (session-only).
   */
  activate: (id: string) => boolean;
  /**
   * Create (no id) or update (existing custom id) a theme. A failure is
   * reported, never substituted: reserved ids, unusable input and a full
   * theme list all return `{ ok: false }` and leave storage untouched.
   */
  saveTheme: (theme: SavedTheme) => SaveThemeResult;
  /** Remove a custom theme; removing the active theme falls back to Dark. */
  removeTheme: (id: string) => void;
  /** Preview an unsaved theme without persisting; pass null to stop previewing. */
  preview: (theme: SavedTheme | null) => void;
  /** Re-read storage (another tab changed the preference). */
  reload: () => void;
}

function project(value: AppearancePrefs, preview: SavedTheme | null, persisted: boolean): AppearanceState {
  const themes = [...BUILTIN_THEMES, ...value.themes];
  const activeTheme = themes.find((theme) => theme.id === value.activeThemeId) ?? BUILTIN_THEMES[0];
  return {
    themes,
    activeThemeId: activeTheme.id,
    activeTheme,
    previewTheme: preview,
    effectiveTheme: preview ?? activeTheme,
    persisted
  };
}

export function createAppearanceStore(options: AppearanceStoreOptions = {}): AppearanceStore {
  const isBrowser = options.browser ?? browser;
  // Storage is only touched in the browser: prerendered pages render Dark
  // and the inline boot script in app.html applies the saved theme on load.
  const storage = !isBrowser
    ? null
    : options.storage === undefined
      ? safeLocalStorage()
      : options.storage;

  const readPrefs = (): AppearancePrefs => {
    if (!storage) return { activeThemeId: 'dark', themes: [] };
    try {
      return parseAppearancePrefs(storage.getItem(APPEARANCE_STORAGE_KEY));
    } catch {
      return { activeThemeId: 'dark', themes: [] };
    }
  };

  // Without storage the preference is session-only from the start.
  const persisted = writable<boolean>(storage !== null);

  /** Returns false when the write failed; the in-memory state still changes. */
  const persist = (next: AppearancePrefs): boolean => {
    if (!storage) {
      persisted.set(false);
      return false;
    }
    try {
      storage.setItem(
        APPEARANCE_STORAGE_KEY,
        JSON.stringify({ version: STORAGE_VERSION, activeThemeId: next.activeThemeId, themes: next.themes })
      );
      persisted.set(true);
      return true;
    } catch {
      // Quota, private mode or a blocked storage: keep the change for this
      // session and tell the UI it is not durable.
      persisted.set(false);
      return false;
    }
  };

  const prefs = writable<AppearancePrefs>(readPrefs());
  const previewTheme = writable<SavedTheme | null>(null);
  const state = derived([prefs, previewTheme, persisted], ([$prefs, $preview, $persisted]) =>
    project($prefs, $preview, $persisted)
  );

  const setPrefs = (next: AppearancePrefs): boolean => {
    prefs.set(next);
    return persist(next);
  };

  return {
    subscribe: state.subscribe,

    activate(id) {
      const current = get(prefs);
      const known = BUILTIN_THEMES.some((theme) => theme.id === id) || current.themes.some((theme) => theme.id === id);
      if (!known) return get(persisted);
      previewTheme.set(null);
      if (current.activeThemeId === id) return get(persisted);
      return setPrefs({ ...current, activeThemeId: id });
    },

    saveTheme(theme) {
      const current = get(prefs);
      if (BUILTIN_THEMES.some((candidate) => candidate.id === theme.id)) {
        return { ok: false, reason: 'reserved', message: 'Built-in themes cannot be changed. Duplicate the theme to customize it.' };
      }
      const sanitized = sanitizeTheme({ ...theme, id: theme.id || newThemeId() });
      if (!sanitized) {
        return { ok: false, reason: 'invalid', message: 'The theme could not be saved. Check the name and try again.' };
      }
      const existing = current.themes.some((candidate) => candidate.id === sanitized.id);
      if (!existing && current.themes.length >= MAX_CUSTOM_THEMES) {
        return { ok: false, reason: 'capacity', message: `This browser already holds ${MAX_CUSTOM_THEMES} themes. Remove one to add another.` };
      }
      const themes = existing
        ? current.themes.map((candidate) => (candidate.id === sanitized.id ? sanitized : candidate))
        : [...current.themes, sanitized];
      const durable = setPrefs({ ...current, themes });
      // An open editor preview keeps showing the stored copy of what it previews.
      const preview = get(previewTheme);
      if (preview && preview.id === sanitized.id) previewTheme.set(sanitized);
      return { ok: true, theme: sanitized, persisted: durable };
    },

    removeTheme(id) {
      const current = get(prefs);
      if (!current.themes.some((theme) => theme.id === id)) return;
      const themes = current.themes.filter((theme) => theme.id !== id);
      const preview = get(previewTheme);
      if (preview?.id === id) previewTheme.set(null);
      setPrefs({ activeThemeId: current.activeThemeId === id ? 'dark' : current.activeThemeId, themes });
    },

    preview(theme) {
      if (!theme) {
        previewTheme.set(null);
        return;
      }
      // Unsaved drafts carry no id yet; give the preview a stable placeholder.
      previewTheme.set(sanitizeTheme({ ...theme, id: theme.id || 'preview' }));
    },

    reload() {
      previewTheme.set(null);
      const reloaded = readPrefs();
      if (JSON.stringify(reloaded) !== JSON.stringify(get(prefs))) prefs.set(reloaded);
    }
  };
}

export const appearance = createAppearanceStore();
