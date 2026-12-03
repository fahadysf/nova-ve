// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/** #597 — viewport clamping for the tabbed console workspace window. */

export type ConsoleBounds = { x: number; y: number; width: number; height: number };

export const CONSOLE_VIEWPORT_MARGIN = 8;

/** The configured minimum, shrunk so the window always fits the viewport. */
export function effectiveMin(min: number, viewport: number, margin = CONSOLE_VIEWPORT_MARGIN): number {
  return Math.max(1, Math.min(min, viewport - margin * 2));
}

export function clampToViewport(
  bounds: ConsoleBounds,
  viewport: { width: number; height: number },
  min: { width: number; height: number },
  margin = CONSOLE_VIEWPORT_MARGIN
): ConsoleBounds {
  const minWidth = effectiveMin(min.width, viewport.width, margin);
  const minHeight = effectiveMin(min.height, viewport.height, margin);
  const width = Math.min(Math.max(minWidth, bounds.width), Math.max(minWidth, viewport.width - margin * 2));
  const height = Math.min(Math.max(minHeight, bounds.height), Math.max(minHeight, viewport.height - margin * 2));
  return {
    width,
    height,
    x: Math.min(Math.max(margin, bounds.x), Math.max(margin, viewport.width - width - margin)),
    y: Math.min(Math.max(margin, bounds.y), Math.max(margin, viewport.height - height - margin))
  };
}
