// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { NodeBox, PointLike } from './portLayout';

export interface AlignmentBox extends NodeBox {
  id: string;
}

export interface AlignmentLine {
  coordinate: number;
  start: number;
  end: number;
}

export interface AlignmentGuides {
  /** Vertical lines, measured along Y. */
  xLines: AlignmentLine[];
  /** Horizontal lines, measured along X. */
  yLines: AlignmentLine[];
  snapDelta: PointLike;
}

interface AxisMatch {
  coordinate: number;
  delta: number;
  distance: number;
  priority: number;
  crossStart: number;
  crossEnd: number;
  crossGap: number;
  id: string;
}

function nearestAxisGuide(
  axis: 'x' | 'y',
  dragged: AlignmentBox,
  siblings: readonly AlignmentBox[],
  threshold: number,
  canvasCenter: PointLike | undefined
): AxisMatch | undefined {
  const crossAxis = axis === 'x' ? 'y' : 'x';
  const dimension = axis === 'x' ? 'w' : 'h';
  const crossDimension = axis === 'x' ? 'h' : 'w';
  const fromStart = Math.min(dragged[axis], dragged[axis] + dragged[dimension]);
  const fromEnd = Math.max(dragged[axis], dragged[axis] + dragged[dimension]);
  const fromCenter = dragged[axis] + dragged[dimension] / 2;
  const crossStart = Math.min(dragged[crossAxis], dragged[crossAxis] + dragged[crossDimension]);
  const crossEnd = Math.max(dragged[crossAxis], dragged[crossAxis] + dragged[crossDimension]);
  let best: AxisMatch | undefined;

  function consider(
    coordinate: number,
    origin: number,
    priority: number,
    spanStart: number,
    spanEnd: number,
    id: string
  ): void {
    const delta = coordinate - origin;
    const distance = Math.abs(delta);
    if (!(distance <= threshold) || (best && distance > best.distance)) return;
    const crossGap = Math.max(0, spanStart - crossEnd, crossStart - spanEnd);
    // Prefer centers, then matching edges, then touching edges at the
    // same distance. Use the perpendicular gap and stable keys for ties.
    if (best) {
      const order = distance - best.distance ||
        priority - best.priority ||
        crossGap - best.crossGap ||
        coordinate - best.coordinate ||
        (id < best.id ? -1 : id > best.id ? 1 : 0);
      if (order >= 0) return;
    }
    best = { coordinate, delta, distance, priority, crossStart: spanStart, crossEnd: spanEnd, crossGap, id };
  }

  if (canvasCenter) consider(canvasCenter[axis], fromCenter, 0, canvasCenter[crossAxis], canvasCenter[crossAxis], '');

  for (const sibling of siblings) {
    if (sibling.id === dragged.id) continue;
    const start = Math.min(sibling[axis], sibling[axis] + sibling[dimension]);
    const end = Math.max(sibling[axis], sibling[axis] + sibling[dimension]);
    const spanStart = Math.min(sibling[crossAxis], sibling[crossAxis] + sibling[crossDimension]);
    const spanEnd = Math.max(sibling[crossAxis], sibling[crossAxis] + sibling[crossDimension]);
    consider(sibling[axis] + sibling[dimension] / 2, fromCenter, 0, spanStart, spanEnd, sibling.id);
    consider(start, fromStart, 1, spanStart, spanEnd, sibling.id);
    consider(end, fromEnd, 1, spanStart, spanEnd, sibling.id);
    consider(start, fromEnd, 2, spanStart, spanEnd, sibling.id);
    consider(end, fromStart, 2, spanStart, spanEnd, sibling.id);
  }
  return best;
}

function guideLine(match: AxisMatch, dragStart: number, dragSize: number, crossDelta: number): AlignmentLine {
  const start = dragStart + crossDelta;
  const end = start + dragSize;
  return {
    coordinate: match.coordinate,
    start: Math.min(start, end, match.crossStart),
    end: Math.max(start, end, match.crossEnd),
  };
}

/** Find at most one guide per axis. The threshold is in screen pixels; coordinates are in flow units. */
export function computeGuides(
  draggedBox: AlignmentBox,
  siblingBoxes: readonly AlignmentBox[],
  zoom: number,
  thresholdPx = 6,
  canvasCenter?: PointLike
): AlignmentGuides {
  if (!Number.isFinite(zoom) || zoom <= 0 || !Number.isFinite(thresholdPx) || thresholdPx < 0) {
    return { xLines: [], yLines: [], snapDelta: { x: 0, y: 0 } };
  }

  const threshold = thresholdPx / zoom;
  const x = nearestAxisGuide('x', draggedBox, siblingBoxes, threshold, canvasCenter);
  const y = nearestAxisGuide('y', draggedBox, siblingBoxes, threshold, canvasCenter);
  const snapDelta = { x: x?.delta ?? 0, y: y?.delta ?? 0 };
  return {
    xLines: x ? [guideLine(x, draggedBox.y, draggedBox.h, snapDelta.y)] : [],
    yLines: y ? [guideLine(y, draggedBox.x, draggedBox.w, snapDelta.x)] : [],
    snapDelta,
  };
}

/** A guide takes precedence over an optional grid snap only on the axis it matched. */
export function resolveSnapDelta(guides: AlignmentGuides, gridDelta: PointLike = { x: 0, y: 0 }): PointLike {
  return {
    x: guides.xLines.length ? guides.snapDelta.x : gridDelta.x,
    y: guides.yLines.length ? guides.snapDelta.y : gridDelta.y,
  };
}
