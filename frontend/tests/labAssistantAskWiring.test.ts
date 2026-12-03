// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Lab page wiring for "Ask about this output" (#564):
 *
 * 1. a text console's toolbar asks the assistant about that console, and the
 *    page hands the panel one request (the chip and the draft);
 * 2. once the panel has taken the request the page forgets it, so reopening
 *    the panel does not bring it back;
 * 3. closing the panel, and changing lab, both drop a request nobody took.
 */

import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiRequest = vi.fn();
const loadLabAssistantStatus = vi.fn();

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
    }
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

vi.mock('$lib/components/labs/LabAssistant.svelte', async () => {
  const Stub = (await import('./mocks/LabAssistantStub.svelte')).default;
  return { default: Stub };
});

vi.mock('$lib/services/labAssistant', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/labAssistant')>();
  return { ...actual, loadLabAssistantStatus: (...args: unknown[]) => loadLabAssistantStatus(...args) };
});

import LabEditorPage from '../src/routes/labs/[...id]/+page.svelte';
import { authStore } from '$lib/stores/session';
import { externalConsoleStore } from '$lib/stores/externalConsole';
import { infoPanels } from '$lib/stores/infoPanels';
import { setPagePathname, setPageParams } from './mocks/appStores';
import { status } from './labAssistantFixtures';

const NODES = {
  '1': { id: 1, name: 'router-1', type: 'qemu', status: 2, cpu: 1, ram: 512, console: 'telnet', interfaces: [] }
};

function labPayloads(id: string): Record<string, unknown> {
  const ok = (data: unknown) => ({ code: 200, status: 'success', data });
  return {
    [`/labs/${id}`]: ok({ id, name: id, path: id }),
    [`/labs/${id}/nodes`]: ok(NODES),
    [`/labs/${id}/networks?include_hidden=true`]: ok({}),
    [`/labs/${id}/topology`]: ok([]),
    [`/labs/${id}/links`]: ok([])
  };
}

async function renderPage() {
  render(LabEditorPage);
  await screen.findByTestId('canvas-console-button');
}

async function openConsole() {
  (globalThis as unknown as { __externalConsoleTestNode?: unknown }).__externalConsoleTestNode = NODES['1'];
  await fireEvent.click(screen.getByTestId('canvas-console-button'));
  await screen.findByTitle('Guacamole console for router-1');
}

async function ask() {
  const workspace = screen.getByRole('dialog', { name: 'Console workspace' });
  await fireEvent.click(await within(workspace).findByTestId('console-ask-assistant'));
}

const requested = () => screen.getByTestId('assistant-stub-request').textContent;

describe('lab page wiring for asking the assistant about an output (#564)', () => {
  beforeEach(() => {
    window.localStorage?.clear();
    window.document.cookie = 'novaVeConsoleMode=tabbed; path=/';
    authStore.setUser({ username: 'admin', role: 'admin', email: '', name: '' } as never);
    setPagePathname('/labs/sample.json');
    setPageParams({ id: 'sample.json' });
    apiRequest.mockReset();
    apiRequest.mockImplementation(async (path: string) => {
      const id = /^\/labs\/([^/?]+)/.exec(path)?.[1] ?? 'sample.json';
      return (labPayloads(id)[path] as object) ?? { code: 200, status: 'success', data: {} };
    });
    loadLabAssistantStatus.mockReset();
    loadLabAssistantStatus.mockResolvedValue(
      status({ tools: { enabled: true, modes: ['observe'], max_tool_calls: 24, console: true } })
    );
  });

  afterEach(() => {
    (globalThis as unknown as { __externalConsoleTestNode?: unknown }).__externalConsoleTestNode = undefined;
    externalConsoleStore.setMode('off');
    infoPanels.reset();
  });

  it('opens the panel with one request naming the console', async () => {
    await renderPage();
    await openConsole();
    await ask();
    expect(await screen.findByTestId('assistant-stub')).toBeTruthy();
    expect(requested()).toBe('Console: router-1|Explain this output.');
  });

  it('forgets the request once the panel took it, so reopening does not bring it back', async () => {
    await renderPage();
    await openConsole();
    await ask();
    await screen.findByTestId('assistant-stub');
    await fireEvent.click(screen.getByTestId('assistant-stub-take'));
    await waitFor(() => expect(requested()).toBe(''));
  });

  it('drops a request nobody took when the panel is closed', async () => {
    await renderPage();
    await openConsole();
    await ask();
    await screen.findByTestId('assistant-stub');
    await fireEvent.click(screen.getByTestId('assistant-stub-close'));
    await waitFor(() => expect(screen.queryByTestId('assistant-stub')).toBeNull());
    // Reopened from the page's own toggle: nothing is waiting for it.
    const toggle = screen.getAllByTestId('toggle-lab-assistant')[0];
    await fireEvent.click(toggle);
    expect((await screen.findByTestId('assistant-stub-request')).textContent).toBe('');
  });

  it('drops a request nobody took when the lab changes', async () => {
    await renderPage();
    await openConsole();
    await ask();
    await screen.findByTestId('assistant-stub');
    expect(requested()).not.toBe('');
    setPageParams({ id: 'other.json' });
    setPagePathname('/labs/other.json');
    // The page reloads for the other lab; the panel comes back there, with nothing waiting for it.
    await waitFor(() => {
      expect(screen.getByTestId('assistant-stub').getAttribute('data-lab-id')).toBe('other.json');
      expect(requested()).toBe('');
    });
  });
});
