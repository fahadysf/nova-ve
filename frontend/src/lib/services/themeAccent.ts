/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Theme accent (#421). A custom theme may replace the base palette's accent
 * (the Tailwind ``blue`` ramp that the shell uses for primary buttons,
 * focus borders/rings and the active-nav tint, and the ``--accent*`` semantic
 * tokens). The user picks one color; this module derives a readable ramp
 * from it — primary buttons keep white text at ≥ 4.5:1 and the text tints
 * stay readable on the base palette's surfaces — and emits CSS variables.
 *
 * app.html carries a copy of ``accentPalette`` so the choice applies before
 * the first paint; tests/themeTokens.test.ts keeps both in step.
 */
export type ThemeAppearance = 'dark' | 'light';

export interface Rgb {
  r: number;
  g: number;
  b: number;
}

export interface AccentPalette {
  /** Tailwind-style shades as space-separated RGB channels. */
  100: string;
  200: string;
  300: string;
  400: string;
  500: string;
  600: string;
  700: string;
  800: string;
  900: string;
  950: string;
}

const clamp = (value: number) => Math.min(255, Math.max(0, Math.round(value)));

function hexToRgb(hex: string): Rgb {
  return {
    r: parseInt(hex.slice(1, 3), 16),
    g: parseInt(hex.slice(3, 5), 16),
    b: parseInt(hex.slice(5, 7), 16)
  };
}

function mix(color: Rgb, target: Rgb, amount: number): Rgb {
  const t = Math.min(1, Math.max(0, amount));
  return {
    r: color.r + (target.r - color.r) * t,
    g: color.g + (target.g - color.g) * t,
    b: color.b + (target.b - color.b) * t
  };
}

const BLACK: Rgb = { r: 0, g: 0, b: 0 };
const WHITE: Rgb = { r: 255, g: 255, b: 255 };
/** Dark base raised surface (gray-800): what dark-base accent text sits on. */
const DARK_SURFACE: Rgb = { r: 31, g: 41, b: 55 };
/** Light base page surface: slightly darker than white, so tints derived against it also read on white. */
const LIGHT_SURFACE: Rgb = { r: 243, g: 244, b: 246 };

function luminance({ r, g, b }: Rgb): number {
  const f = (c: number) => {
    const s = clamp(c) / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
}

export function contrastRatio(a: Rgb, b: Rgb): number {
  const [l1, l2] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (l1 + 0.05) / (l2 + 0.05);
}

const channels = ({ r, g, b }: Rgb) => `${clamp(r)} ${clamp(g)} ${clamp(b)}`;

/**
 * Mix `color` toward `target` in steps until it reads at `minContrast`
 * against `surface`. A color that already reads is returned unchanged.
 */
function mixUntilReadable(color: Rgb, target: Rgb, surface: Rgb, start: number, minContrast: number, limit: number): Rgb {
  let amount = start;
  let result = mix(color, target, amount);
  while (contrastRatio(result, surface) < minContrast && amount < limit) {
    amount = Math.min(limit, amount + 0.05);
    result = mix(color, target, amount);
  }
  return result;
}

/** Validate a user-supplied accent; returns a lowercase ``#rrggbb`` or null. */
export function normalizeAccentHex(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim().toLowerCase();
  if (/^#[0-9a-f]{3}$/.test(trimmed)) {
    return `#${[...trimmed.slice(1)].map((c) => c + c).join('')}`;
  }
  return /^#[0-9a-f]{6}$/.test(trimmed) ? trimmed : null;
}

/** The accent as used for 500: the chosen color, pulled toward the base surface's opposite only as far as needed to stay visible (≥ 3:1) on the base surfaces. */
function visibleAccent(chosen: Rgb, appearance: ThemeAppearance): Rgb {
  return appearance === 'dark'
    ? mixUntilReadable(chosen, WHITE, DARK_SURFACE, 0, 3, 0.9)
    : mixUntilReadable(chosen, BLACK, LIGHT_SURFACE, 0, 3, 0.85);
}

/** Derive the accent ramp for one accent color on one base palette. */
export function accentPalette(accent: string, appearance: ThemeAppearance): AccentPalette {
  const normalized = normalizeAccentHex(accent);
  if (!normalized) throw new Error(`invalid accent: ${accent}`);
  const dark = appearance === 'dark';
  const baseRgb = visibleAccent(hexToRgb(normalized), appearance);
  // Primary buttons carry white text on the 600 shade.
  const c600 = mixUntilReadable(baseRgb, BLACK, WHITE, 0.12, 4.5, 0.6);
  // Hover steps toward the surface: lighter on Dark, darker on Light.
  const c400 = mix(baseRgb, dark ? WHITE : BLACK, 0.12);
  const c700 = mix(c600, BLACK, 0.12);
  const c800 = mix(c700, BLACK, 0.15);
  const c900 = mix(c800, BLACK, 0.15);
  const c950 = mix(c900, BLACK, 0.3);
  // Text tints (active nav, links, icons) must read on the base palette.
  const c300 = dark
    ? mixUntilReadable(baseRgb, WHITE, DARK_SURFACE, 0.3, 4.5, 0.9)
    : mixUntilReadable(baseRgb, BLACK, LIGHT_SURFACE, 0.15, 4.5, 0.85);
  const c200 = dark ? mix(c300, WHITE, 0.35) : mix(c300, BLACK, 0.2);
  const c100 = dark ? mix(c300, WHITE, 0.55) : mix(c300, BLACK, 0.35);
  return {
    100: channels(c100),
    200: channels(c200),
    300: channels(c300),
    400: channels(c400),
    500: channels(baseRgb),
    600: channels(c600),
    700: channels(c700),
    800: channels(c800),
    900: channels(c900),
    950: channels(c950)
  };
}

/** Inline CSS variables that apply an accent; empty for the base palette. */
export function accentVariables(accent: string | null | undefined, appearance: ThemeAppearance): Record<string, string> {
  if (!accent) return {};
  const palette = accentPalette(accent, appearance);
  const variables: Record<string, string> = {};
  for (const shade of [100, 200, 300, 400, 500, 600, 700, 800, 900, 950] as const) {
    variables[`--blue-${shade}-rgb`] = palette[shade];
  }
  variables['--accent'] = `rgb(${palette[500]})`;
  variables['--accent-hover'] = `rgb(${palette[400]})`;
  variables['--accent-press'] = `rgb(${palette[600]})`;
  variables['--accent-soft'] = `rgb(${palette[500]} / 0.1)`;
  variables['--accent-ring'] = `rgb(${palette[500]} / 0.4)`;
  variables['--border-focus'] = `rgb(${palette[500]})`;
  // White-text primary actions: both shades are guaranteed to carry white.
  variables['--primary-action'] = `rgb(${palette[600]})`;
  variables['--primary-action-hover'] = `rgb(${palette[700]})`;
  return variables;
}

/** ``style`` attribute value for an element-scoped accent (preview panels). */
export function accentStyle(accent: string | null | undefined, appearance: ThemeAppearance): string | undefined {
  const variables = accentVariables(accent, appearance);
  const entries = Object.entries(variables);
  if (entries.length === 0) return undefined;
  return entries.map(([name, value]) => `${name}: ${value}`).join('; ');
}

/** Validate a user-supplied canvas background; returns a lowercase ``#rrggbb`` or null. */
export function normalizeCanvasBackground(value: unknown): string | null {
  return normalizeAccentHex(value);
}

/** Grid-dot color derived from a canvas background so dots stay subtle on any backdrop. */
export function canvasGridColor(canvasBackground: string): string {
  const normalized = normalizeCanvasBackground(canvasBackground);
  if (!normalized) throw new Error(`invalid canvas background: ${canvasBackground}`);
  const bg = hexToRgb(normalized);
  const target = luminance(bg) > 0.35 ? BLACK : WHITE;
  let amount = 0.22;
  let result = mix(bg, target, amount);
  while (contrastRatio(result, bg) < 1.3 && amount < 0.55) {
    amount = Math.min(0.55, amount + 0.05);
    result = mix(bg, target, amount);
  }
  return `rgb(${channels(result)})`;
}

/** Inline CSS variables that apply a custom canvas background; empty to follow the base appearance. */
export function canvasBackgroundVariables(
  canvasBackground: string | null | undefined
): Record<string, string> {
  const normalized = canvasBackground ? normalizeCanvasBackground(canvasBackground) : null;
  if (!normalized) return {};
  return {
    '--bg-canvas': normalized,
    '--xy-background-color': normalized,
    '--canvas-grid': canvasGridColor(normalized)
  };
}

/** ``style`` attribute value for an element-scoped canvas background (preview panels). */
export function canvasBackgroundStyle(canvasBackground: string | null | undefined): string | undefined {
  const variables = canvasBackgroundVariables(canvasBackground);
  const entries = Object.entries(variables);
  if (entries.length === 0) return undefined;
  return entries.map(([name, value]) => `${name}: ${value}`).join('; ');
}

/** Canvas background presets offered by the editor (after Follow appearance). */
export const CANVAS_BACKGROUND_SWATCHES: readonly { label: string; value: string }[] = [
  { label: 'Pure black', value: '#000000' },
  { label: 'Slate', value: '#0f172a' },
  { label: 'Charcoal', value: '#374151' },
  { label: 'Deep teal', value: '#042f2e' },
  { label: 'Paper', value: '#f8fafc' },
  { label: 'Warm paper', value: '#f5efe6' }
];

/** Accent swatches offered by the editor (base palette first). */
export const ACCENT_SWATCHES: readonly { label: string; value: string }[] = [
  { label: 'Indigo', value: '#6366f1' },
  { label: 'Violet', value: '#8b5cf6' },
  { label: 'Teal', value: '#0d9488' },
  { label: 'Emerald', value: '#059669' },
  { label: 'Amber', value: '#bd600c' },
  { label: 'Orange', value: '#ea580c' },
  { label: 'Rose', value: '#e11d48' }
];
