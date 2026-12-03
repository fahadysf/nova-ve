// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// #421 — theme accent color: validation, ramp derivation, the CSS variables
// it applies, and parity with the pre-paint boot script in app.html.
import { readFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { beforeEach, describe, expect, it } from 'vitest';
import {
  ACCENT_SWATCHES,
  CANVAS_BACKGROUND_SWATCHES,
  accentPalette,
  accentStyle,
  accentVariables,
  canvasBackgroundStyle,
  canvasBackgroundVariables,
  canvasGridColor,
  contrastRatio,
  normalizeAccentHex,
  normalizeCanvasBackground,
  type ThemeAppearance
} from '$lib/services/themeAccent';
import { APPEARANCE_STORAGE_KEY, BUILTIN_THEMES, applyThemeToDocument, parseAppearancePrefs } from '$lib/stores/appearance';

type Rgb = { r: number; g: number; b: number };
const WHITE: Rgb = { r: 255, g: 255, b: 255 };
const DARK_SURFACE: Rgb = { r: 17, g: 24, b: 39 };
const channelsToRgb = (channels: string): Rgb => {
  const [r, g, b] = channels.split(' ').map(Number);
  return { r, g, b };
};

const edgeAccents = ['#ffffff', '#000000', '#ffff00', '#808080', '#0b1220', '#1e3a8a', '#fee2e2', '#10b981', '#3b82f6'];
const swatchAccents = ACCENT_SWATCHES.map((swatch) => swatch.value);
const appearances: ThemeAppearance[] = ['dark', 'light'];

describe('accent validation (#421)', () => {
  it('accepts only hex colors and normalizes them', () => {
    expect(normalizeAccentHex('#ABC')).toBe('#aabbcc');
    expect(normalizeAccentHex(' #FF0000 ')).toBe('#ff0000');
    expect(normalizeAccentHex('#8B5CF6')).toBe('#8b5cf6');
    for (const bad of ['red', '#12345', '#1234567', 'rgb(1,2,3)', '', '   ', '#gggggg', null, undefined, 123, {}, '#ff0000; background: url(x)']) {
      expect(normalizeAccentHex(bad), String(bad)).toBeNull();
    }
    for (const swatch of ACCENT_SWATCHES) expect(normalizeAccentHex(swatch.value)).toBe(swatch.value);
    expect(new Set(swatchAccents).size).toBe(swatchAccents.length);
  });
});

describe('accent ramp derivation (#421)', () => {
  const lum = (c: Rgb) => 0.2126 * c.r + 0.7152 * c.g + 0.0722 * c.b;
  const DARK_PAGE: Rgb = { r: 17, g: 24, b: 39 };
  const LIGHT_PAGE: Rgb = { r: 243, g: 244, b: 246 };

  for (const appearance of appearances) {
    it.each([...swatchAccents, ...edgeAccents])(`keeps every shade readable on the ${appearance} base for %s`, (accent) => {
      const palette = accentPalette(accent, appearance);
      const hex = normalizeAccentHex(accent)!;
      const chosen = { r: parseInt(hex.slice(1, 3), 16), g: parseInt(hex.slice(3, 5), 16), b: parseInt(hex.slice(5, 7), 16) };
      const base = channelsToRgb(palette[500]);
      // Primary buttons (bg-600 + white text), focus ring (500 vs surface).
      expect(contrastRatio(WHITE, channelsToRgb(palette[600])), 'white on 600').toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(WHITE, channelsToRgb(palette[700])), 'white on 700').toBeGreaterThanOrEqual(4.5);
      for (const shade of [100, 200, 300] as const) {
        const tint = channelsToRgb(palette[shade]);
        if (appearance === 'dark') {
          expect(contrastRatio(tint, DARK_SURFACE), `${shade} on raised surface`).toBeGreaterThanOrEqual(4.5);
          expect(contrastRatio(tint, DARK_PAGE), `${shade} on page`).toBeGreaterThanOrEqual(4.5);
        } else {
          expect(contrastRatio(tint, WHITE), `${shade} on white`).toBeGreaterThanOrEqual(4.5);
          expect(contrastRatio(tint, LIGHT_PAGE), `${shade} on page`).toBeGreaterThanOrEqual(4.5);
        }
      }
      // The accent itself stays visible on both base surfaces…
      if (appearance === 'dark') {
        expect(contrastRatio(base, DARK_SURFACE), 'accent on raised surface').toBeGreaterThanOrEqual(3);
        expect(contrastRatio(base, DARK_PAGE), 'accent on page').toBeGreaterThanOrEqual(3);
      } else {
        expect(contrastRatio(base, LIGHT_PAGE), 'accent on page').toBeGreaterThanOrEqual(3);
        expect(contrastRatio(base, WHITE), 'accent on white').toBeGreaterThanOrEqual(3);
      }
      // …and is the chosen color verbatim whenever that choice was already visible.
      if (contrastRatio(chosen, appearance === 'dark' ? DARK_SURFACE : LIGHT_PAGE) >= 3) {
        expect(base).toEqual(chosen);
      }
      // Ordering: hover steps toward the surface, 600/700 step away from it.
      if (appearance === 'dark') {
        expect(lum(channelsToRgb(palette[400]))).toBeGreaterThanOrEqual(lum(base));
      } else {
        expect(lum(channelsToRgb(palette[400]))).toBeLessThanOrEqual(lum(base));
      }
      expect(lum(channelsToRgb(palette[600]))).toBeLessThanOrEqual(lum(base));
      expect(lum(channelsToRgb(palette[700]))).toBeLessThanOrEqual(lum(channelsToRgb(palette[600])));
      for (const shade of Object.values(palette)) expect(shade).toMatch(/^\d{1,3} \d{1,3} \d{1,3}$/);
    });
  }

  it('keeps the offered swatches exactly as picked on both bases', () => {
    for (const swatch of swatchAccents) {
      for (const appearance of appearances) {
        const hex = normalizeAccentHex(swatch)!;
        expect(accentPalette(swatch, appearance)[500], `${swatch} on ${appearance}`).toBe(
          `${parseInt(hex.slice(1, 3), 16)} ${parseInt(hex.slice(3, 5), 16)} ${parseInt(hex.slice(5, 7), 16)}`
        );
      }
    }
  });

  it.each([...swatchAccents, ...edgeAccents])(`keeps white text readable on the primary action pair for %s on both bases`, (accent) => {
    for (const appearance of appearances) {
      const palette = accentPalette(accent, appearance);
      const c600 = channelsToRgb(palette[600]);
      const c700 = channelsToRgb(palette[700]);
      expect(contrastRatio(WHITE, c600), `600 ${appearance}`).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(WHITE, c700), `700 ${appearance}`).toBeGreaterThanOrEqual(4.5);
      const variables = accentVariables(accent, appearance);
      expect(variables['--primary-action']).toBe(`rgb(${palette[600]})`);
      expect(variables['--primary-action-hover']).toBe(`rgb(${palette[700]})`);
    }
  });

  it('derives the same palette for the same input and differs between bases', () => {
    expect(accentPalette('#8b5cf6', 'dark')).toEqual(accentPalette('#8B5CF6', 'dark'));
    expect(accentPalette('#8b5cf6', 'dark')).not.toEqual(accentPalette('#8b5cf6', 'light'));
    expect(() => accentPalette('blue', 'dark')).toThrow();
  });
});

describe('accent variables (#421)', () => {
  it('emits the blue ramp plus the accent tokens, and nothing for the base palette', () => {
    expect(accentVariables(null, 'dark')).toEqual({});
    expect(accentVariables(undefined, 'light')).toEqual({});
    expect(accentStyle(null, 'dark')).toBeUndefined();

    const variables = accentVariables('#8b5cf6', 'dark');
    expect(Object.keys(variables).sort()).toEqual([
      '--accent',
      '--accent-hover',
      '--accent-press',
      '--accent-ring',
      '--accent-soft',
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
      '--border-focus',
      '--primary-action',
      '--primary-action-hover'
    ]);
    const palette = accentPalette('#8b5cf6', 'dark');
    expect(variables['--blue-500-rgb']).toBe(palette[500]);
    expect(variables['--blue-600-rgb']).toBe(palette[600]);
    expect(variables['--accent']).toBe(`rgb(${palette[500]})`);
    expect(variables['--accent-hover']).toBe(`rgb(${palette[400]})`);
    expect(variables['--accent-press']).toBe(`rgb(${palette[600]})`);
    expect(variables['--accent-soft']).toBe(`rgb(${palette[500]} / 0.1)`);
    expect(variables['--accent-ring']).toBe(`rgb(${palette[500]} / 0.4)`);
    expect(variables['--border-focus']).toBe(`rgb(${palette[500]})`);
    // The white-text primary pair is 600 → 700, never 500/400.
    expect(variables['--primary-action']).toBe(`rgb(${palette[600]})`);
    expect(variables['--primary-action-hover']).toBe(`rgb(${palette[700]})`);
    expect(accentStyle('#8b5cf6', 'dark')).toContain('--accent: rgb(139 92 246)');
    expect(accentStyle('#8b5cf6', 'dark')).not.toContain('; ;');
  });
});

describe('canvas background (#641)', () => {
  it('normalizes hex and rejects invalid values', () => {
    expect(normalizeCanvasBackground('#ABC')).toBe('#aabbcc');
    expect(normalizeCanvasBackground(' #0F172A ')).toBe('#0f172a');
    for (const bad of ['red', '#12345', '', null, undefined, 7, '#ff0000; background: url(x)']) {
      expect(normalizeCanvasBackground(bad), String(bad)).toBeNull();
    }
    for (const swatch of CANVAS_BACKGROUND_SWATCHES) expect(normalizeCanvasBackground(swatch.value)).toBe(swatch.value);
  });

  it('emits canvas variables and a subtle grid for any background', () => {
    expect(canvasBackgroundVariables(null)).toEqual({});
    expect(canvasBackgroundVariables(undefined)).toEqual({});
    expect(canvasBackgroundStyle(null)).toBeUndefined();
    for (const bg of ['#000000', '#ffffff', '#0f172a', '#f8fafc', '#123456', '#f5efe6']) {
      const vars = canvasBackgroundVariables(bg);
      expect(vars['--bg-canvas']).toBe(bg);
      expect(vars['--xy-background-color']).toBe(bg);
      const grid = vars['--canvas-grid'].match(/^rgb\((\d+) (\d+) (\d+)\)$/)!;
      const gridRgb = { r: +grid[1], g: +grid[2], b: +grid[3] };
      const bgRgb = { r: parseInt(bg.slice(1, 3), 16), g: parseInt(bg.slice(3, 5), 16), b: parseInt(bg.slice(5, 7), 16) };
      expect(contrastRatio(gridRgb, bgRgb), `${bg} grid`).toBeGreaterThanOrEqual(1.3);
      expect(contrastRatio(gridRgb, bgRgb), `${bg} grid subtle`).toBeLessThan(3);
      expect(canvasGridColor(bg)).toBe(vars['--canvas-grid']);
    }
    expect(canvasBackgroundStyle('#000000')).toContain('--bg-canvas: #000000');
  });

  it('wires --xy-background-color to --bg-canvas in app.css', () => {
    const cssText = readFileSync(join(resolve(__dirname, '..'), 'src/app.css'), 'utf8');
    expect(cssText).toContain('--xy-background-color: var(--bg-canvas)');
    expect(cssText).toContain('.svelte-flow');
  });
});

describe('boot script parity (#421)', () => {
  const html = readFileSync(resolve(__dirname, '..', 'src/app.html'), 'utf8');
  const script = html.match(/<script>([\s\S]*?)<\/script>/)?.[1] ?? '';
  const boot = new Function(script);
  const root = document.documentElement;

  const bootStyle = (prefs: unknown): Record<string, string> => {
    root.removeAttribute('style');
    delete root.dataset.theme;
    window.localStorage.setItem(APPEARANCE_STORAGE_KEY, typeof prefs === 'string' ? prefs : JSON.stringify(prefs));
    boot();
    const values: Record<string, string> = {};
    for (const name of Array.from({ length: root.style.length }, (_, i) => root.style[i])) {
      values[name] = root.style.getPropertyValue(name);
    }
    return values;
  };
  const storeStyle = (
    appearance: ThemeAppearance,
    accent: string | null,
    canvasBackground?: string | null
  ): Record<string, string> => {
    root.removeAttribute('style');
    delete root.dataset.theme;
    applyThemeToDocument(document, { appearance, accent, canvasBackground });
    const values: Record<string, string> = {};
    for (const name of Array.from({ length: root.style.length }, (_, i) => root.style[i])) {
      values[name] = root.style.getPropertyValue(name);
    }
    return values;
  };

  beforeEach(() => {
    root.removeAttribute('style');
    delete root.dataset.theme;
    window.localStorage.clear();
  });

  it.each([
    ['dark', '#8b5cf6'],
    ['light', '#eab308'],
    ['dark', '#ffffff'],
    ['light', '#000000'],
    ['light', '#EA580C'],
    ['dark', '#22C55E'],
    ['dark', '#abc']
  ] as const)('applies the same %s/%s variables as the store', (appearance, accent) => {
    const prefs = { version: 1, activeThemeId: 'theme-x', themes: [{ id: 'theme-x', name: 'X', appearance, accent }] };
    const fromBoot = bootStyle(prefs);
    const fromStore = storeStyle(appearance, normalizeAccentHex(accent));
    expect(root.dataset.theme ?? 'dark').toBe(appearance);
    expect(Object.keys(fromBoot).length).toBeGreaterThan(10);
    expect(fromBoot).toEqual(fromStore);
  });

  it.each([
    ['light', { activeThemeId: 'light', themes: [{ id: 'light', appearance: 'dark', accent: '#ff0000' }] }, 'light', ''],
    ['dark', { activeThemeId: 'dark', themes: [{ id: 'dark', appearance: 'light', accent: '#ff0000' }] }, '(dark)', ''],
    ['light', { activeThemeId: 'light', themes: ['light', null, 7, { id: 'light' }] }, 'light', ''],
    ['custom', { activeThemeId: 'theme-x', themes: ['junk', null, [], { id: 'theme-x', appearance: 'light', accent: '#FF0000' }] }, 'light', '255 0 0'],
    ['custom-invalid', { activeThemeId: 'theme-x', themes: [{ id: 'theme-x', appearance: 'beige', accent: 5 }] }, '(dark)', ''],
    ['unknown', { activeThemeId: 'theme-gone', themes: [{ id: 'theme-y', appearance: 'light', accent: '#ff0000' }] }, '(dark)', '']
  ] as const)('gives the reserved preset ids precedence over stored look-alikes (%s)', (_label, prefs, theme, accent) => {
    const fromBoot = bootStyle(prefs);
    expect(root.dataset.theme ?? '(dark)').toBe(theme);
    expect(fromBoot['--blue-500-rgb'] ?? '').toBe(accent);
    // The store, once it hydrates, lands on exactly the same theme.
    const parsed = parseAppearancePrefs(JSON.stringify(prefs));
    const active = [BUILTIN_THEMES[0], BUILTIN_THEMES[1], ...parsed.themes].find((candidate) => candidate.id === parsed.activeThemeId)!;
    const fromStore = storeStyle(active.appearance, active.accent);
    expect(root.dataset.theme ?? '(dark)').toBe(theme);
    expect(fromBoot).toEqual(fromStore);
  });

  it.each([
    ['dark', '#000000'],
    ['light', '#f8fafc'],
    ['dark', '#123456'],
    ['light', '#ABC']
  ] as const)('applies the same %s canvas %s as the store (#641)', (appearance, canvasBackground) => {
    const prefs = {
      version: 1,
      activeThemeId: 'theme-x',
      themes: [{ id: 'theme-x', name: 'X', appearance, accent: null, canvasBackground }]
    };
    const fromBoot = bootStyle(prefs);
    const fromStore = storeStyle(appearance, null, normalizeCanvasBackground(canvasBackground));
    expect(fromBoot['--bg-canvas']).toBe(normalizeCanvasBackground(canvasBackground));
    expect(fromBoot).toEqual(fromStore);
  });

  it('ignores an invalid canvas background in the boot script (#641)', () => {
    const fromBoot = bootStyle({
      version: 1,
      activeThemeId: 'theme-x',
      themes: [{ id: 'theme-x', name: 'X', appearance: 'dark', accent: null, canvasBackground: 'url(x)' }]
    });
    expect(fromBoot['--bg-canvas']).toBeUndefined();
  });

  it('applies the palette without an accent and survives broken storage', () => {
    const light = bootStyle({ version: 1, activeThemeId: 'light', themes: [] });
    expect(root.dataset.theme).toBe('light');
    expect(light).toEqual(storeStyle('light', null));

    bootStyle('{not json');
    expect(root.hasAttribute('data-theme')).toBe(false);
    expect(root.getAttribute('style')).toBeNull();

    bootStyle({ activeThemeId: 'theme-x', themes: [{ id: 'theme-x', appearance: 'light', accent: 'url(javascript:1)' }] });
    expect(root.dataset.theme).toBe('light');
    expect(root.style.length).toBe(0);
    expect(root.getAttribute('style')).toBeNull();
  });
});
