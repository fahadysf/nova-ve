// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { Obstacle, PortRef } from './index';

type Point = { x: number; y: number };
type Cubic = [Point, Point, Point, Point];

/** Match port ordering on screen, regardless of which end is the source. */
export function parallelLaneShift(from: PortRef, to: PortRef, offset: number, axis?: 'x' | 'y') {
  const dx = to.x - from.x;
  const dy = to.y - from.y;
  const length = Math.hypot(dx, dy);
  if (length === 0) return { x: 0, y: 0 };
  const horizontal = axis ? axis === 'y' : Math.abs(dx) >= Math.abs(dy);
  const sign = Math.sign(horizontal ? dx : -dy) || Math.sign(horizontal ? -dy : dx);
  return { x: -dy * sign * offset / length, y: dx * sign * offset / length };
}

function touchesBox(start: Point, end: Point, box: Obstacle): boolean {
  let enter = 0;
  let exit = 1;
  const dimensions = [['x', 'w'], ['y', 'h']] as const;
  for (const [axis, size] of dimensions) {
    const min = Math.min(box[axis], box[axis] + box[size]);
    const max = Math.max(box[axis], box[axis] + box[size]);
    const delta = end[axis] - start[axis];
    if (delta === 0) {
      if (start[axis] < min || start[axis] > max) return false;
      continue;
    }
    const a = (min - start[axis]) / delta;
    const b = (max - start[axis]) / delta;
    enter = Math.max(enter, Math.min(a, b));
    exit = Math.min(exit, Math.max(a, b));
    if (enter > exit) return false;
  }
  return true;
}

export function lineLaneIsClear(points: readonly Point[], obstacles: readonly Obstacle[]): boolean {
  return obstacles.every(box => points.every((point, i) => i === 0 || !touchesBox(points[i - 1], point, box)));
}

function middle(a: Point, b: Point): Point {
  return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
}

/** Each subdivided control hull contains its curve. Inconclusive lanes fall back to the original path. */
export function cubicLaneIsClear(curve: Cubic, obstacles: readonly Obstacle[], depth = 5): boolean {
  if (obstacles.length === 0) return true;
  const [a, b, c, d] = curve;
  const left = Math.min(a.x, b.x, c.x, d.x);
  const right = Math.max(a.x, b.x, c.x, d.x);
  const top = Math.min(a.y, b.y, c.y, d.y);
  const bottom = Math.max(a.y, b.y, c.y, d.y);
  const near = obstacles.filter(box =>
    Math.min(box.x, box.x + box.w) <= right && Math.max(box.x, box.x + box.w) >= left &&
    Math.min(box.y, box.y + box.h) <= bottom && Math.max(box.y, box.y + box.h) >= top
  );
  if (near.length === 0) return true;
  if (depth === 0) return false;

  const ab = middle(a, b);
  const bc = middle(b, c);
  const cd = middle(c, d);
  const abc = middle(ab, bc);
  const bcd = middle(bc, cd);
  const center = middle(abc, bcd);
  return cubicLaneIsClear([a, ab, abc, center], near, depth - 1) &&
    cubicLaneIsClear([center, bcd, cd, d], near, depth - 1);
}
