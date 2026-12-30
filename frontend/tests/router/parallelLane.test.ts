// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from 'vitest';
import { routeBezier } from '$lib/services/router/bezier';
import { routeOrthogonal } from '$lib/services/router/orthogonal';
import { routeStraight } from '$lib/services/router/straight';
import { parallelLaneShift } from '$lib/services/router/parallelLane';
import type { PortRef, RouteRequest, Style } from '$lib/services/router';

const from: PortRef = { x: 80, y: 100, side: 'right' };
const to: PortRef = { x: 400, y: 100, side: 'left' };

describe('parallel edge lanes', () => {
  const styleRouters = [
    { style: 'straight' as Style, route: routeStraight },
    { style: 'bezier' as Style, route: routeBezier },
    { style: 'orthogonal' as Style, route: routeOrthogonal },
  ];

  it.each(styleRouters)('keeps $style paths anchored while the middle moves into separate lanes', async ({ style, route }) => {
    const request: RouteRequest = { from, to, style, obstacles: [] };
    const lower = await route({ ...request, laneOffset: 6 });
    const upper = await route({ ...request, laneOffset: -6 });
    const reversed = await route({ ...request, from: to, to: from, laneOffset: 6 });

    for (const result of [lower, upper]) {
      expect(result.d).toMatch(/^M 80,100 /);
      expect(result.d).toMatch(/400,100$/);
    }
    expect(lower.d).not.toBe(upper.d);
    expect(lower.labelPosition).toEqual({ x: 240, y: 106 });
    expect(upper.labelPosition).toEqual({ x: 240, y: 94 });
    expect(reversed.labelPosition).toEqual(lower.labelPosition);
  });

  it('keeps a card-oriented normal when port positions cross the diagonal', () => {
    const mostlyHorizontal = { ...to, x: 180, y: 199 };
    const mostlyVertical = { ...to, x: 180, y: 201 };
    expect(parallelLaneShift(from, mostlyHorizontal, 6, 'y').y).toBeGreaterThan(0);
    expect(parallelLaneShift(from, mostlyVertical, 6, 'y').y).toBeGreaterThan(0);
  });

  it.each(styleRouters.slice(0, 2))('keeps the original $style geometry if spreading would add an obstacle crossing', async ({ style, route }) => {
    const request: RouteRequest = { from, to, style, obstacles: [{ x: 200, y: 104, w: 80, h: 8 }] };
    expect(await route({ ...request, laneOffset: 6 })).toEqual(await route(request));
  });

  it('leaves the orthogonal route unchanged when the requested lane enters an obstacle', async () => {
    const request: RouteRequest = {
      from, to, style: 'orthogonal', obstacles: [{ x: 150, y: 110, w: 40, h: 10 }],
    };
    expect(await routeOrthogonal({ ...request, laneOffset: 12 })).toEqual(await routeOrthogonal(request));
  });
});
