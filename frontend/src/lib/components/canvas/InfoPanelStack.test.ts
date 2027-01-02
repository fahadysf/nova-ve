// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { cleanup, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { infoPanels } from '$lib/stores/infoPanels';
import type { NodeData } from '$lib/types';
import InfoPanelStack from './InfoPanelStack.svelte';

const readNode = vi.hoisted(() => vi.fn());
vi.mock('$lib/api', () => ({
  apiGetData: (path: string) => path === '/labs/edge/nodes/7' ? readNode() : Promise.resolve({ hosts: [] }),
  ApiError: class ApiError extends Error {},
}));

const node: NodeData = {
  id: 7, name: 'edge', type: 'qemu', status: 2, console: 'telnet',
  template: 'edge', image: 'edge', delay: 0, cpu: 1, ram: 512, ethernet: 0,
  left: 0, top: 0, icon: '', interfaces: [],
};
const badge = 'QEMU guest agent responding';

describe('guest agent badge in extended node info', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    readNode.mockReset();
    infoPanels.open('node', node.id);
  });
  afterEach(() => {
    cleanup();
    infoPanels.reset();
    vi.useRealTimers();
  });

  it('follows runtime health updates for a running QEMU node', async () => {
    readNode.mockResolvedValueOnce({ qemu_guest_agent_running: false });
    readNode.mockResolvedValueOnce({ qemu_guest_agent_running: true });
    readNode.mockRejectedValueOnce(new Error('Probe unavailable'));
    render(InfoPanelStack, { props: { labId: 'edge', nodesById: { [node.id]: node } } });
    await vi.advanceTimersByTimeAsync(0);
    expect(screen.queryByText(badge)).toBeNull();

    await vi.advanceTimersByTimeAsync(10_000);
    expect(screen.getByText(badge)).toBeTruthy();

    await vi.advanceTimersByTimeAsync(10_000);
    expect(screen.queryByText(badge)).toBeNull();

    infoPanels.close(`node:${node.id}`);
    await tick();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(readNode).toHaveBeenCalledTimes(3);
  });

  it('skips refreshes while Zen mode hides the panel', async () => {
    readNode.mockResolvedValue({ qemu_guest_agent_running: true });
    const { rerender } = render(InfoPanelStack, {
      props: { labId: 'edge', nodesById: { [node.id]: node } },
    });
    await vi.advanceTimersByTimeAsync(0);
    expect(screen.getByText(badge)).toBeTruthy();

    await rerender({ zenMode: true });
    await vi.advanceTimersByTimeAsync(10_000);
    expect(readNode).toHaveBeenCalledTimes(1);

    await rerender({ zenMode: false });
    await vi.advanceTimersByTimeAsync(10_000);
    expect(readNode).toHaveBeenCalledTimes(2);
    expect(screen.getByText(badge)).toBeTruthy();
  });

  it.each([
    { type: 'docker' },
    { status: 0 },
    { runtime_state: 'unknown' },
  ] satisfies Partial<NodeData>[])('does not probe when runtime data is %j', async (runtime) => {
    render(InfoPanelStack, {
      props: { labId: 'edge', nodesById: { [node.id]: { ...node, ...runtime } } },
    });

    await vi.advanceTimersByTimeAsync(0);
    expect(readNode).not.toHaveBeenCalled();
    expect(screen.queryByText(badge)).toBeNull();
  });
});
