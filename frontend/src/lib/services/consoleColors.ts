// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { normalizeAccentHex, type ThemeAppearance } from './themeAccent';

export type ConsoleColors = { foreground: string; background: string };

const DARK = { foreground: '#f5f5f5', background: '#000000' };
const LIGHT = { foreground: DARK.background, background: DARK.foreground };

export const CONSOLE_COLOR_PRESETS = [
  { label: 'White on black', colors: DARK },
  { label: 'Black on soft white', colors: LIGHT },
  { label: 'Green on black', colors: { foreground: '#86efac', background: '#000000' } },
  { label: 'Amber on charcoal', colors: { foreground: '#fcd34d', background: '#171717' } }
];

export const CONSOLE_FONT_OPTIONS = [
  'Roboto Mono',
  'JetBrainsMono Nerd Font Mono',
  'FiraCode Nerd Font Mono',
  'MesloLGS Nerd Font Mono'
] as const;

export const DEFAULT_CONSOLE_FONT_SIZE = 10;
export const MIN_CONSOLE_FONT_SIZE = 6;
export const MAX_CONSOLE_FONT_SIZE = 72;

export function resolveConsoleColors(theme: {
  appearance: ThemeAppearance;
  consoleColors?: ConsoleColors | null;
}): ConsoleColors {
  return theme.consoleColors ?? (theme.appearance === 'light' ? LIGHT : DARK);
}

export function normalizeConsoleColors(value: unknown): ConsoleColors | null {
  if (!value || typeof value !== 'object') return null;
  const colors = value as Partial<ConsoleColors>;
  const foreground = normalizeAccentHex(colors.foreground);
  const background = normalizeAccentHex(colors.background);
  return foreground && background ? { foreground, background } : null;
}

export function normalizeConsoleFont(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > 64 || /[\x00-\x1f\x7f]/.test(trimmed)) return null;
  return trimmed;
}

export function normalizeConsoleFontSize(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isInteger(value)) return null;
  if (value < MIN_CONSOLE_FONT_SIZE || value > MAX_CONSOLE_FONT_SIZE) return null;
  return value;
}
