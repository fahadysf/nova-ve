// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { render } from '@testing-library/svelte';
import { describe, expect, it, vi } from 'vitest';
import { defaultScheduler, type RouteResult } from '$lib/services/router';
import LinkEdge from './LinkEdge.svelte';

describe('LinkEdge routing', () => {
  it('deduplicates equal inputs and reroutes on endpoint, obstacle, style, and lane changes', async () => {
    const route = vi.spyOn(defaultScheduler, 'route');
    const obstacle = { x: 30, y: 10, w: 20, h: 10 };
    try {
      const { container, rerender } = render(LinkEdge, {
        id: 'route-test',
        sourceX: 15,
        sourceY: 30,
        targetX: 90,
        targetY: 75,
        data: { obstacles: [obstacle] }
      });
      expect(route).toHaveBeenCalledTimes(1);

      await rerender({ data: { obstacles: [{ ...obstacle }], divergent: true } });
      expect(route).toHaveBeenCalledTimes(1);

      await rerender({ sourceX: 16 });
      expect(route).toHaveBeenCalledTimes(2);
      expect(route.mock.lastCall?.[1].from.x).toBe(16);

      await rerender({ targetPosition: 'top' });
      expect(route).toHaveBeenCalledTimes(3);
      expect(route.mock.lastCall?.[1].to.side).toBe('top');

      const widened = { ...obstacle, w: 21 };
      await rerender({ data: { obstacles: [widened] } });
      expect(route).toHaveBeenCalledTimes(4);
      expect(route.mock.lastCall?.[1].obstacles).toEqual([widened]);

      await rerender({ data: { obstacles: [widened], style_override: 'bezier' } });
      expect(route).toHaveBeenCalledTimes(5);
      expect(route.mock.lastCall?.[1].style).toBe('bezier');

      await rerender({ data: { obstacles: [widened], style_override: 'bezier', lane_offset: 6, lane_axis: 'y', parallel_peer: true } });
      expect(route).toHaveBeenCalledTimes(6);
      expect(route.mock.lastCall?.[1]).toMatchObject({ laneOffset: 6, laneAxis: 'y' });
      expect(container.querySelector('.nv-link-edge-hitbox')?.getAttribute('stroke-width')).toBe('10');
      expect(container.querySelector('.nv-link-edge-hitbox')?.hasAttribute('vector-effect')).toBe(false);
    } finally {
      route.mockRestore();
    }
  });

  it.each(['resolve', 'reject'] as const)('ignores an older route that settles after a lane update (%s)', async (outcome) => {
    let settleOld!: () => void;
    const latest = { d: 'M 15,30 L 42,51 L 90,75', bends: 1, lengthPx: 90 };
    const route = vi.spyOn(defaultScheduler, 'route')
      .mockImplementationOnce(() => new Promise<RouteResult>((resolve, reject) => {
        settleOld = outcome === 'resolve'
          ? () => resolve({ d: 'M 15,30 L 90,75', bends: 0, lengthPx: 85 })
          : () => reject(new Error('Outdated route'));
      }))
      .mockResolvedValueOnce(latest);

    try {
      const { container, rerender } = render(LinkEdge, {
        id: 'superseded-route',
        sourceX: 15, sourceY: 30, targetX: 90, targetY: 75,
      });
      await rerender({ data: { lane_offset: 6, parallel_peer: true } });
      settleOld();
      await Promise.resolve();
      await Promise.resolve();
      expect(container.querySelector('.svelte-flow__edge-path')?.getAttribute('d')).toBe(latest.d);
    } finally {
      route.mockRestore();
    }
  });
});
