// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from 'vitest';
import { computeGuides, resolveSnapDelta, type AlignmentBox } from '$lib/services/alignmentGuides';

function box(id: string, x: number, y: number, w = 20, h = 10): AlignmentBox {
  return { id, x, y, w, h };
}

describe('canvas alignment guides', () => {
  it('selects the nearest edge and center independently and spans the snapped boxes', () => {
    const guides = computeGuides(box('dragged', 100, 100), [
      box('x match', 102, 180, 24, 20),
      box('y match', 200, 96, 12, 24),
    ], 1);

    expect(guides).toEqual({
      xLines: [{ coordinate: 102, start: 103, end: 200 }],
      yLines: [{ coordinate: 108, start: 102, end: 212 }],
      snapDelta: { x: 2, y: 3 },
    });
  });

  it('converts the screen threshold to flow units and includes the boundary', () => {
    const dragged = box('dragged', 100, 100);
    expect(computeGuides(dragged, [box('sibling', 104, 180)], 2).xLines).toEqual([]);
    expect(computeGuides(dragged, [box('sibling', 103, 180)], 2).snapDelta).toEqual({ x: 3, y: 0 });
    expect(computeGuides(dragged, [box('sibling', 110, 180)], 0.5).snapDelta).toEqual({ x: 10, y: 0 });
    expect(computeGuides(dragged, [box('sibling', 104, 180)], 1, 3).xLines).toEqual([]);
    expect(computeGuides(dragged, [box('sibling', 104, 180)], 0).xLines).toEqual([]);
  });

  it('can align touching edges and the canvas center at the same time', () => {
    const guides = computeGuides(box('dragged', 0, 50), [box('sibling', 24, 80)], 1, 6, { x: 500, y: 55 });
    expect(guides).toEqual({
      xLines: [{ coordinate: 24, start: 50, end: 90 }],
      yLines: [{ coordinate: 55, start: 4, end: 500 }],
      snapDelta: { x: 4, y: 0 },
    });
  });

  it('excludes the dragged id and breaks ties independently of sibling order', () => {
    const dragged = box('dragged', 100, 100);
    const siblings = [
      { ...dragged },
      box('below', 102, 125),
      box('above', 98, 75),
      box('farther at the same coordinate', 98, 350),
    ];
    const result = computeGuides(dragged, siblings, 1);
    expect(result).toEqual({
      xLines: [{ coordinate: 108, start: 75, end: 110 }],
      yLines: [],
      snapDelta: { x: -2, y: 0 },
    });
    expect(computeGuides(dragged, siblings.toReversed(), 1)).toEqual(result);
    expect(computeGuides(dragged, [{ ...dragged }], 1))
      .toEqual({ xLines: [], yLines: [], snapDelta: { x: 0, y: 0 } });
  });

  it('uses a zero-delta guide over grid snap without overriding the other axis', () => {
    const dragged = box('dragged', 100, 100);
    const xGuide = computeGuides(dragged, [box('x match', 100, 180)], 1);
    expect(resolveSnapDelta(xGuide, { x: -4, y: 3 })).toEqual({ x: 0, y: 3 });
    const yGuide = computeGuides(dragged, [box('y match', 180, 102)], 1);
    expect(resolveSnapDelta(yGuide, { x: -4, y: 3 })).toEqual({ x: -4, y: 2 });
    expect(resolveSnapDelta(yGuide)).toEqual({ x: 0, y: 2 });
  });

  it('stays within one millisecond per warm computation with 200 siblings', () => {
    const siblings = Array.from({ length: 200 }, (_, i) => box(
      String(i), 96 + i % 12, 88 + i % 20, 16 + i % 9, 10 + i % 5
    ));
    const dragged = box('dragged', 102, 95);
    const run = () => computeGuides(dragged, siblings, 1);
    expect(run().xLines).toHaveLength(1);
    for (let i = 0; i < 60; i++) run();

    // Batch timing keeps the test insensitive to a single scheduler pause.
    const samples = Array.from({ length: 9 }, () => {
      const start = performance.now();
      for (let i = 0; i < 40; i++) run();
      return (performance.now() - start) / 40;
    }).sort((left, right) => left - right);
    expect(samples[4]).toBeLessThan(1);
  });
});
