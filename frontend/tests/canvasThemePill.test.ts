// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// Lab canvas theme pill (#515): a vertically stacked light/dark toggle
// docked to the canvas edge, flipping the theme exactly like the shell's
// horizontal slider.

import { render, screen, fireEvent } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';

import LabEditorPage from '../src/routes/labs/[...id]/+page.svelte';
import { ApiError } from '$lib/api';
import { authStore } from '$lib/stores/session';
import { appearance } from '$lib/stores/appearance';
import { setPagePathname, setPageParams } from './mocks/appStores';

const apiRequest = vi.fn();

vi.mock('$lib/api', () => {
  class ApiError extends Error {
    statusCode: number;
    constructor(message: string, options?: { statusCode?: number }) {
      super(message);
      this.name = 'ApiError';
      this.statusCode = options?.statusCode ?? 0;
    }
  }
  return {
    ApiError,
    apiRequest: (...args: unknown[]) => apiRequest(...args),
    apiGetData: async (...args: unknown[]) => {
      const response = await (apiRequest as (...a: unknown[]) => unknown)(...args);
      return (response as { data: unknown }).data;
    },
  };
});

vi.mock('@xyflow/svelte', async () => {
  const SlotStub = (await import('./mocks/SlotStub.svelte')).default;
  return { SvelteFlowProvider: SlotStub };
});

vi.mock('../src/lib/components/canvas/TopologyCanvas.svelte', async () => {
  const Stub = (await import('./mocks/TopologyCanvasStub.svelte')).default;
  return { default: Stub };
});

const META = { id: 'sample.json', name: 'Sample Lab', path: 'sample.json' };

beforeEach(() => {
  window.localStorage.clear();
  appearance.activate('dark');
  authStore.setUser({ username: 'admin', role: 'admin', email: '', name: '' } as never);
  setPagePathname('/labs/sample.json');
  setPageParams({ id: 'sample.json' });
  apiRequest.mockReset();
  apiRequest.mockImplementation(async (path: string) => {
    const payloads: Record<string, unknown> = {
      '/labs/sample.json': { code: 200, status: 'success', data: META },
      '/labs/sample.json/nodes': { code: 200, status: 'success', data: {} },
      '/labs/sample.json/networks?include_hidden=true': { code: 200, status: 'success', data: {} },
      '/labs/sample.json/topology': { code: 200, status: 'success', data: [] },
      '/labs/sample.json/links': { code: 200, status: 'success', data: [] }
    };
    return (
      (payloads as Record<string, unknown>)[String(path)] ?? { code: 200, status: 'success', data: {} }
    );
  });
});

afterEach(() => {
  appearance.activate('dark');
  window.localStorage.clear();
});

describe('canvas theme pill (#515)', () => {
  it('docks a vertical toggle to the canvas that flips the theme', async () => {
    render(LabEditorPage);

    const pill = await screen.findByTestId('canvas-theme-toggle');
    const toggle = screen.getByTestId('theme-toggle');
    expect(pill).toContainElement(toggle);
    expect(toggle).toHaveAttribute('data-orientation', 'vertical');
    expect(toggle).toHaveAttribute('aria-checked', 'false'); // dark active

    await fireEvent.click(toggle);

    expect(get(appearance).activeThemeId).toBe('light');
    expect(toggle).toHaveAttribute('aria-checked', 'true');
  });
});
