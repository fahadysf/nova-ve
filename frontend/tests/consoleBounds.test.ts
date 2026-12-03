// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from 'vitest';
import { clampToViewport, effectiveMin } from '$lib/services/consoleBounds';

const MIN = { width: 760, height: 504 };

describe('consoleBounds (#597)', () => {
  it('shrinks the minimum width on a narrow viewport', () => {
    expect(effectiveMin(760, 390)).toBe(374);
    expect(effectiveMin(760, 1440)).toBe(760);
  });

  it('clamps a 758px window to a 390px viewport', () => {
    const r = clampToViewport({ x: 40, y: 80, width: 758, height: 560 }, { width: 390, height: 844 }, MIN);
    expect(r.width).toBe(374);
    expect(r.x).toBe(8);
    expect(r.x + r.width).toBeLessThanOrEqual(390 - 8);
  });

  it('keeps a dragged window on-screen', () => {
    const r = clampToViewport({ x: 900, y: -50, width: 400, height: 520 }, { width: 1440, height: 900 }, MIN);
    expect(r.x).toBe(1440 - 760 - 8);
    expect(r.y).toBe(8);
  });

  it('leaves wide-screen bounds untouched', () => {
    const b = { x: 100, y: 100, width: 820, height: 560 };
    expect(clampToViewport(b, { width: 1440, height: 900 }, MIN)).toEqual(b);
  });

  it('clamps height on a short viewport', () => {
    const r = clampToViewport({ x: 8, y: 8, width: 800, height: 560 }, { width: 1440, height: 400 }, MIN);
    expect(r.height).toBe(384);
  });
});
