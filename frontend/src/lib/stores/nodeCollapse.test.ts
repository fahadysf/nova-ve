// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { get } from 'svelte/store';
import { describe, expect, it, vi } from 'vitest';
import {
  COLLAPSE_REST_RADIUS,
  COLLAPSE_SIZE,
  collapseCols,
  collapseCol,
  collapseLerp,
  flushCollapse,
  foldNodes,
  forgetCollapse,
  glyphSize,
  isFolded,
  isMorphing,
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

  it('keeps the canvas morphing until the final tween settles or is removed', () => {
    try {
      setCollapseTarget(21, 0);
      setCollapseTarget(22, 0);
      expect(get(isMorphing)).toBe(true);

      foldNodes([21]);
      expect(get(isMorphing)).toBe(true);
      forgetCollapse(22);
      expect(get(isMorphing)).toBe(false);

      setCollapseTarget(23, 0);
      expect(get(isMorphing)).toBe(true);
      flushCollapse();
      expect(get(isMorphing)).toBe(false);
    } finally {
      flushCollapse();
      forgetCollapse(21);
      forgetCollapse(23);
    }
  });

  // Regression: the reversal used to keep the old timeline (start/dur), so
  // late in the unfold the eased position was applied to the new range and
  // the card teleported from nearly-unfolded to folded in one frame.
  it('reverses mid-flight continuously on a fresh timeline', () => {
    let now = 1000;
    const nowSpy = vi.spyOn(performance, 'now').mockImplementation(() => now);
    const rafQueue: FrameRequestCallback[] = [];
    const rafSpy = vi.spyOn(window, 'requestAnimationFrame').mockImplementation((cb) => {
      rafQueue.push(cb);
      return rafQueue.length;
    });
    const cancelSpy = vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => {});
    try {
      setCollapseTarget(11, 0, 320); // unfold starts at t=1000
      now = 1288; // t = 0.9 → eased ≈ 0.996 → nearly unfolded
      rafQueue.splice(0).forEach((cb) => cb(now));
      const mid = collapseCol(11);
      expect(mid).toBeLessThan(0.1);

      setCollapseTarget(11, 1, 280); // hover-out reverses mid-flight
      now = 1344; // 56ms into the reversal (~20% of the fresh timeline)
      rafQueue.splice(0).forEach((cb) => cb(now));
      const reversed = collapseCol(11);
      expect(reversed).toBeGreaterThan(mid); // moving back toward folded…
      expect(reversed).toBeLessThan(0.2); // …continuously, not snapped to 1
    } finally {
      nowSpy.mockRestore();
      rafSpy.mockRestore();
      cancelSpy.mockRestore();
      flushCollapse();
    }
  });

  // Regression: the store was initialized with the live internal map, so a
  // subscriber holding the first snapshot saw in-place mutations with no
  // notification.
  it('emits copies — an early snapshot never mutates in place', () => {
    const initial = get(collapseCols);
    setCollapseTarget(12, 0, 0);
    flushCollapse();
    expect(initial.has(12)).toBe(false);
    expect(get(collapseCols).get(12)).toBe(0);
    forgetCollapse(12);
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
