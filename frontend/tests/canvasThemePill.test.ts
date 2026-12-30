// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// Lab canvas theme toggle (#515): a vertically stacked light/dark control
// mounted in the bottom-left canvas rail directly above the zoom/autocenter/
// lock controls, flipping the theme exactly like the shell's horizontal slider.

import { render, screen, fireEvent } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get, writable } from 'svelte/store';
import type { NodeCatalog } from '$lib/types';

vi.mock('@xyflow/svelte', async () => {
  const SvelteFlow = (await import('./mocks/SvelteFlowMock.svelte')).default;
  const SlotStub = (await import('./mocks/SlotStub.svelte')).default;
  const LeafStub = (await import('./mocks/LeafStub.svelte')).default;

  return {
    SvelteFlow,
    Background: LeafStub,
    MiniMap: LeafStub,
    Panel: SlotStub,
    useStore: () => ({ viewport: writable({ x: 0, y: 0, zoom: 1 }) }),
    useSvelteFlow: () => ({
      fitView: vi.fn(async () => {}),
      screenToFlowPosition: vi.fn(() => ({ x: 200, y: 200 })),
      zoomIn: vi.fn(async () => {}),
      zoomOut: vi.fn(async () => {}),
    }),
  };
});

vi.mock('$lib/api', async (importOriginal) => {
  const original = await importOriginal<typeof import('$lib/api')>();
  const emptyCatalog: NodeCatalog = {
    templates: [],
    icon_options: [],
    create_fields: [],
    edit_fields: [],
    runtime_editability: { always: [], stopped_only: [], immutable: [] },
  };
  return {
    ...original,
    ApiError: class ApiError extends Error {},
    apiRequest: vi.fn(async (path: string) => {
      if (path.endsWith('/node-catalog')) return { data: emptyCatalog };
      return { data: {} };
    }),
  };
});

vi.mock('$lib/services/wsClient', () => ({
  createWsClient: () => ({
    on: vi.fn(() => vi.fn()),
    connect: vi.fn(),
    close: vi.fn(),
  }),
}));

vi.mock('$lib/stores/labWs', () => ({
  createLabWsStores: () => ({
    liveMacs: writable({}),
    linkStates: writable({}),
    nodeStates: writable({}),
    linkReconciliation: writable({}),
    connected: writable(false),
    onLinkChange: vi.fn(() => vi.fn()),
    nodeRuntime: writable({}),
    onNodeRuntime: vi.fn(() => vi.fn()),
  }),
}));

import TopologyCanvas from '$lib/components/canvas/TopologyCanvas.svelte';
import { labState } from '$lib/stores/labState';
import { appearance } from '$lib/stores/appearance';

beforeEach(() => {
  window.localStorage.clear();
  appearance.activate('dark');
  labState.reset();
  labState.applySnapshot({
    labId: 'sample.json',
    meta: { id: 'sample.json', name: 'Sample Lab', path: 'sample.json' } as never,
    nodes: {},
    networks: {},
    topology: [],
    links: [],
  });
});

afterEach(() => {
  appearance.activate('dark');
  window.localStorage.clear();
});

describe('canvas theme pill (#515)', () => {
  it('mounts the vertical canvas toggle right above the zoom controls and flips the theme', async () => {
    render(TopologyCanvas, { props: { labId: 'sample.json' } });

    const pill = await screen.findByTestId('canvas-theme-toggle');
    const toggle = screen.getByTestId('theme-toggle');
    const zoomIn = screen.getByRole('button', { name: 'zoom in' });

    expect(pill).toContainElement(toggle);
    expect(toggle).toHaveAttribute('data-orientation', 'vertical');
    expect(toggle).toHaveAttribute('data-variant', 'canvas');
    expect(toggle).toHaveAttribute('aria-checked', 'false'); // dark active

    // Sits in the same vertical control stack immediately above the zoom pill.
    const zoomGroup = zoomIn.parentElement;
    expect(zoomGroup).not.toBeNull();
    expect(pill.parentElement).toBe(zoomGroup!.parentElement);
    expect(pill.nextElementSibling).toBe(zoomGroup);

    await fireEvent.click(toggle);

    expect(get(appearance).activeThemeId).toBe('light');
    expect(toggle).toHaveAttribute('aria-checked', 'true');
  });
});
