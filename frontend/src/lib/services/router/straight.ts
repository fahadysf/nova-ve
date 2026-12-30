// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { RouteRequest, RouteResult } from './index';
import { lineLaneIsClear, parallelLaneShift } from './parallelLane';

/** Keep the middle run straight and join it to the actual port centers. */
export function routeStraight(req: RouteRequest): RouteResult {
  const { from, to, laneOffset } = req;
  const lengthPx = Math.hypot(to.x - from.x, to.y - from.y);
  const direct = { d: `M ${from.x},${from.y} L ${to.x},${to.y}`, bends: 0, lengthPx };
  if (!laneOffset || lengthPx === 0) return direct;

  const shift = parallelLaneShift(from, to, laneOffset, req.laneAxis);
  const inset = Math.min(0.25, 24 / lengthPx);
  const dx = (to.x - from.x) * inset;
  const dy = (to.y - from.y) * inset;
  const start = { x: from.x + dx + shift.x, y: from.y + dy + shift.y };
  const end = { x: to.x - dx + shift.x, y: to.y - dy + shift.y };
  if (!lineLaneIsClear([from, start, end, to], req.obstacles)) return direct;
  return {
    d: `M ${from.x},${from.y} L ${start.x},${start.y} L ${end.x},${end.y} L ${to.x},${to.y}`,
    bends: 2,
    lengthPx: 2 * Math.hypot(dx, dy, laneOffset) + lengthPx * (1 - 2 * inset),
    labelPosition: { x: (start.x + end.x) / 2, y: (start.y + end.y) / 2 },
  };
}
