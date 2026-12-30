// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { render } from '@testing-library/svelte';
import { describe, expect, it, vi } from 'vitest';
import { defaultScheduler } from '$lib/services/router';
import LinkEdge from './LinkEdge.svelte';

describe('LinkEdge routing', () => {
  it('deduplicates equal inputs and reroutes on endpoint, obstacle, and style changes', async () => {
    const route = vi.spyOn(defaultScheduler, 'route');
    const obstacle = { x: 30, y: 10, w: 20, h: 10 };
    try {
      const { rerender } = render(LinkEdge, {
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
    } finally {
      route.mockRestore();
    }
  });
});
