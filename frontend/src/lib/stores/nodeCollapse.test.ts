// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { get } from 'svelte/store';
import { describe, expect, it } from 'vitest';
import {
  COLLAPSE_REST_RADIUS,
  COLLAPSE_SIZE,
  collapseCols,
  collapseCol,
  collapseLerp,
  flushCollapse,
  forgetCollapse,
  glyphSize,
  isFolded,
  setCollapseTarget
} from './nodeCollapse';

describe('nodeCollapse (#799)', () => {
  it('starts unknown nodes fully folded', () => {
    expect(collapseCol(424242)).toBe(1);
    expect(isFolded(424242)).toBe(true);
  });

  it('snaps to the target and emits per node id', () => {
    setCollapseTarget(1, 0, 0);
    flushCollapse();
    expect(collapseCol(1)).toBe(0);
    expect(isFolded(1)).toBe(false);
    expect(get(collapseCols).get(1)).toBe(0);
  });

  it('completes a running tween synchronously on flush', () => {
    setCollapseTarget(2, 0, 5000); // would take 5s of rAF frames
    setCollapseTarget(2, 1, 5000); // reversed mid-flight (hover in/out)
    flushCollapse();
    expect(collapseCol(2)).toBe(1);
    expect(get(collapseCols).get(2)).toBe(1);
  });

  it('forgets deleted nodes so they fall back to the folded default', () => {
    setCollapseTarget(3, 0, 0);
    flushCollapse();
    forgetCollapse(3);
    expect(collapseCol(3)).toBe(1);
    expect(get(collapseCols).has(3)).toBe(false);
  });

  it('interpolates box dimensions toward the resting squircle', () => {
    expect(collapseLerp(168, 0)).toBe(168);
    expect(collapseLerp(168, 1)).toBe(COLLAPSE_SIZE);
    expect(collapseLerp(168, 0.5)).toBeCloseTo((168 + COLLAPSE_SIZE) / 2, 5);
  });

  it('scales the glyph in proportion with the icon cell', () => {
    expect(glyphSize(44)).toBe(24); // product tile
    expect(glyphSize(COLLAPSE_SIZE)).toBeCloseTo(COLLAPSE_SIZE * (24 / 44), 5);
  });

  it('keeps the resting squircle less rounded than a circle', () => {
    expect(COLLAPSE_REST_RADIUS).toBeLessThan(COLLAPSE_SIZE / 2);
  });
});
