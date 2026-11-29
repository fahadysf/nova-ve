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
