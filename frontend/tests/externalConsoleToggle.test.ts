// Copyright (c) 2026 Fahad Yousuf <fahadysuf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// Lab editor page tests for the external-console toggle (#269) and Zen mode (#280).

import { act, render, screen, fireEvent, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import LabEditorPage from '../src/routes/labs/[...id]/+page.svelte';
import { ApiError } from '$lib/api';
import { authStore } from '$lib/stores/session';
import { toastStore } from '$lib/stores/toasts';
import { externalConsoleStore } from '$lib/stores/externalConsole';
import { infoPanels } from '$lib/stores/infoPanels';
import { setPagePathname, setPageParams } from './mocks/appStores';
import { status, turn } from './labAssistantFixtures';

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

const META = { id: 'eaef2c65-4ac7-4e2c-bd3d-848e4f470bb1', name: 'Sample Lab', path: 'sample.json' };
const NODES = {
  '1': {
    id: 1,
    name: 'router-1',
    type: 'qemu',
    status: 2,
    cpu: 1,
    ram: 512,
    console: 'telnet',
    interfaces: [],
  },
};

type Payload = { code: number; status: string; message?: string; data?: unknown };

// Per-test path handler; defaults to the happy lab-load payloads.
let servePath: (path: string) => Payload = () => ({ code: 200, status: 'success', data: {} });

function labLoadPayloads(): Record<string, Payload> {
  return {
    '/labs/sample.json': { code: 200, status: 'success', data: META },
    '/labs/sample.json/nodes': { code: 200, status: 'success', data: NODES },
    '/labs/sample.json/networks?include_hidden=true': { code: 200, status: 'success', data: {} },
    '/labs/sample.json/topology': { code: 200, status: 'success', data: [] },
    '/labs/sample.json/links': { code: 200, status: 'success', data: [] },
  };
}

type ExternalConsoleTestGlobals = {
  __externalConsoleTestNode?: unknown;
  __externalConsoleTestMode?: 'primary' | 'second';
};
const testGlobals = globalThis as unknown as ExternalConsoleTestGlobals;

function plantNode(node: Record<string, unknown> | undefined) {
  testGlobals.__externalConsoleTestNode = node;
}

function captureToasts() {
  const messages: string[] = [];
  const unsubscribe = toastStore.subscribe((items) => {
    messages.splice(0, messages.length, ...items.map((item) => item.message));
  });
  return { messages, unsubscribe };
}

function preopenedTab(replace: (url: string) => void, close: () => void = vi.fn()) {
  const tabDocument = document.implementation.createHTMLDocument('');
  const tab = {
    opener: window,
    closed: false,
    location: { replace },
    close,
    document: tabDocument,
  } as unknown as Window;
  return { tab, tabDocument };
}

describe('lab editor controls', () => {
  let clickedHrefs: string[];
  let clickSpy: ReturnType<typeof vi.spyOn> | null = null;

  beforeEach(() => {
    window.localStorage.clear();
    window.document.cookie = 'novaVeConsoleMode=tabbed; path=/';
    authStore.setUser({ username: 'admin', role: 'admin', email: '', name: '' } as never);
    setPagePathname('/labs/sample.json');
    setPageParams({ id: 'sample.json' });
    clickedHrefs = [];
    servePath = (path) =>
      labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} };
    // Mirror the real apiRequest semantics: fail payloads reject with ApiError.
    apiRequest.mockReset();
    apiRequest.mockImplementation(async (path: string) => {
      const payload = servePath(path);
      if (payload.code >= 400 || payload.status === 'fail') {
        throw new ApiError(payload.message || 'Request failed.', { statusCode: payload.code });
      }
      return payload;
    });
    clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
      this: HTMLAnchorElement
    ) {
      clickedHrefs.push(this.href);
    });
  });

  afterEach(() => {
    clickSpy?.mockRestore();
    clickSpy = null;
    plantNode(undefined);
    externalConsoleStore.setMode('off');
    infoPanels.reset();
    vi.unstubAllGlobals();
  });

  it('warns about legacy nodes returned by lab reconciliation', async () => {
    servePath = (path) => path.endsWith('/runtime/reconcile')
      ? { code: 200, status: 'success', data: { legacy_nodes: [{ node_id: 1, name: 'router-1', container_name: 'private-container', network_mode: 'bridge', ownership: 'unverified' }] } }
      : labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} };
    render(LabEditorPage);

    const warning = await screen.findByRole('alert');
    expect(warning).toHaveTextContent('Potential legacy networked nodes: router-1');
    expect(warning).toHaveTextContent('verify the container belongs to this lab');
    expect(warning).toHaveTextContent('stop and remove it on the host');
    expect(warning).toHaveTextContent('Start the node again before creating links');
    expect(warning).not.toHaveTextContent('private-container');
  });

  it('does not show a legacy warning when reconciliation returns no legacy nodes', async () => {
    render(LabEditorPage);
    await screen.findByTestId('topology-canvas-stub');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('warns when Docker networking could not be inspected', async () => {
    servePath = (path) => path.endsWith('/runtime/reconcile')
      ? { code: 200, status: 'success', data: { legacy_nodes: [], legacy_inspection_unavailable: [{ node_id: 1, name: 'router-1' }] } }
      : labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} };
    render(LabEditorPage);

    const warning = await screen.findByRole('alert');
    expect(warning).toHaveTextContent('Could not inspect Docker networking: router-1');
    expect(warning).toHaveTextContent('check Docker connectivity, then retry');
  });

  it.each(['tabbed', 'floating'])(
    // #513 — open consoles stay visible in zen mode; only the chrome hides.
    'Zen mode hides the chrome and preserves the canvas and %s console',
    async (consoleMode) => {
      document.cookie = `novaVeConsoleMode=${consoleMode}; path=/`;
      const { container } = render(LabEditorPage);
      const canvas = await screen.findByTestId('topology-canvas-stub');
      infoPanels.open('node', 1);
      const panel = await screen.findByTestId('info-panel');
      plantNode(NODES['1']);
      await fireEvent.click(screen.getByTestId('canvas-console-button'));
      const iframe = await screen.findByTitle('Guacamole console for router-1');
      const dialog = iframe.closest<HTMLElement>('[role="dialog"]');
      const toggle = screen.getByRole('button', { name: 'Enter Zen mode' });
      const header = container.querySelector('header');
      const originalSrc = iframe.getAttribute('src');

      expect(header).toBeVisible();
      expect(dialog).toBeVisible();
      expect(dialog).toHaveAccessibleName(
        consoleMode === 'tabbed' ? 'Console workspace' : 'Console window for router-1'
      );
      expect(panel).toBeVisible();
      expect(canvas).toHaveAttribute('data-zen-mode', 'false');
      apiRequest.mockClear();

      await fireEvent.click(toggle);

      expect(toggle).toHaveFocus();
      expect(screen.getByRole('button', { name: 'Exit Zen mode' })).toBe(toggle);
      expect(toggle).toHaveAttribute('aria-expanded', 'false');
      expect(header).not.toBeVisible();
      expect(panel).not.toBeVisible();
      // #513 — the console stays open and interactive while zen hides the bar.
      expect(dialog).toBeVisible();
      expect(dialog).not.toHaveAttribute('inert');
      expect(iframe).toBeInTheDocument();
      expect(screen.getByTestId('topology-canvas-stub')).toBe(canvas);
      expect(canvas).toHaveAttribute('data-zen-mode', 'true');

      await fireEvent.click(screen.getByTestId('canvas-console-button'));
      expect(dialog).toBeVisible();
      expect(dialog).not.toHaveAttribute('inert');
      expect(screen.getByTitle('Guacamole console for router-1')).toBe(iframe);
      expect(header).not.toBeVisible();

      await fireEvent.click(toggle);

      expect(toggle).toHaveFocus();
      expect(screen.getByRole('button', { name: 'Enter Zen mode' })).toBe(toggle);
      expect(toggle).toHaveAttribute('aria-expanded', 'true');
      expect(header).toBeVisible();
      expect(panel).toBeVisible();
      expect(dialog).toBeVisible();
      expect(dialog).not.toHaveAttribute('inert');
      expect(screen.getByTitle('Guacamole console for router-1')).toBe(iframe);
      expect(iframe).toHaveAttribute('src', originalSrc);
      expect(screen.getByTestId('topology-canvas-stub')).toBe(canvas);
      expect(canvas).toHaveAttribute('data-zen-mode', 'false');
      expect(apiRequest).not.toHaveBeenCalled();
    }
  );

  it('toggle lives in the top bar, presses, and persists the choice', async () => {
    render(LabEditorPage);

    const toggle = await waitFor(() => screen.getByTestId('external-console-toggle'));
    expect(toggle).toHaveAttribute('aria-pressed', 'false');
    expect(toggle.getAttribute('title')).toMatch(/client registered/i);

    fireEvent.click(toggle);

    await waitFor(() => expect(toggle).toHaveAttribute('aria-pressed', 'true'));
    expect(window.localStorage.getItem('nova-ve.external-console')).toBe('on');

    fireEvent.click(toggle);
    await waitFor(() => expect(toggle).toHaveAttribute('aria-pressed', 'false'));
    expect(window.localStorage.getItem('nova-ve.external-console')).toBe('off');
  });

  it('resizes only the selected floating window and preserves its maximized state when minimized', async () => {
    document.cookie = 'novaVeConsoleMode=floating; path=/';
    render(LabEditorPage);
    const openConsole = await screen.findByTestId('canvas-console-button');
    plantNode(NODES['1']);
    await fireEvent.click(openConsole);
    const first = await screen.findByRole('dialog', { name: 'Console window for router-1' });
    const firstIframe = within(first).getByTitle('Guacamole console for router-1');
    const openingWidth = first.style.width;

    plantNode({ ...NODES['1'], id: 2, name: 'router-2' });
    await fireEvent.click(openConsole);
    const second = await screen.findByRole('dialog', { name: 'Console window for router-2' });
    const secondBounds = [second.style.left, second.style.top, second.style.width, second.style.height];

    const firstLeft = first.style.left;
    await fireEvent.keyDown(within(first).getByRole('button', { name: 'Resize router-1 console from bottom right' }), {
      key: 'ArrowLeft'
    });
    expect(parseFloat(first.style.width)).toBeLessThan(parseFloat(openingWidth));
    expect(first.style.left).toBe(firstLeft);
    expect([second.style.left, second.style.top, second.style.width, second.style.height]).toEqual(secondBounds);

    await fireEvent.click(within(first).getByRole('button', { name: 'Maximize router-1 console' }));
    const maximizedWidth = first.style.width;
    expect(parseFloat(maximizedWidth)).toBeGreaterThan(parseFloat(openingWidth));
    await fireEvent.click(within(first).getByRole('button', { name: 'Minimize router-1 console' }));
    expect(first).not.toBeVisible();
    plantNode(NODES['1']);
    await fireEvent.click(openConsole);
    expect(first).toBeVisible();
    expect(first.style.width).toBe(maximizedWidth);

    await fireEvent.click(within(first).getByRole('button', { name: 'Restore router-1 console' }));
    expect(first.style.width).toBe(openingWidth);
    expect(within(first).getByTitle('Guacamole console for router-1')).toBe(firstIframe);
  });

  it('external mode: console action emits telnet:// without opening the workspace', async () => {
    externalConsoleStore.setMode('on');
    const { container } = render(LabEditorPage);
    await waitFor(() => screen.getByTestId('canvas-console-button'));

    plantNode({ id: 1, name: 'router-1', type: 'qemu', status: 2, console: 'telnet' });
    servePath = (path) => {
      if (path === '/api/labs/sample.json/nodes/1/external-console') {
        return {
          code: 200,
          status: 'success',
          data: { mode: 'primary', scheme: 'telnet', host: '192.168.7.9', port: 47501, console: 'telnet' },
        };
      }
      return labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} };
    };

    fireEvent.click(screen.getByTestId('canvas-console-button'));

    await waitFor(() => expect(clickedHrefs).toContain('telnet://192.168.7.9:47501'));
    expect(apiRequest).toHaveBeenCalledWith(
      '/api/labs/sample.json/nodes/1/external-console',
      expect.objectContaining({ suppressToast: true })
    );
    // The embedded workspace must not open in external mode.
    expect(container.querySelector('iframe')).toBeNull();
  });

  it('external mode: failure toasts and falls back to the in-browser console', async () => {
    externalConsoleStore.setMode('on');
    const { messages, unsubscribe } = captureToasts();
    const { container } = render(LabEditorPage);
    await waitFor(() => screen.getByTestId('canvas-console-button'));

    plantNode({ id: 1, name: 'router-1', type: 'qemu', status: 2, console: 'telnet' });
    servePath = (path) => {
      if (path === '/api/labs/sample.json/nodes/1/external-console') {
        return { code: 400, status: 'fail', message: 'Node is not running: 1.' };
      }
      return labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} };
    };

    fireEvent.click(screen.getByTestId('canvas-console-button'));

    await waitFor(() =>
      expect(messages.some((message) => message.includes('Node is not running'))).toBe(true)
    );
    await waitFor(() => expect(container.querySelector('iframe')).not.toBeNull());
    expect((container.querySelector('iframe') as HTMLIFrameElement).getAttribute('src')).toContain(
      '/nodes/1/html5'
    );
    unsubscribe();
  });

  it('toggle off: console action opens the embedded workspace and never calls the endpoint', async () => {
    const { container } = render(LabEditorPage);
    await waitFor(() => screen.getByTestId('canvas-console-button'));

    plantNode({ id: 1, name: 'router-1', type: 'qemu', status: 2, console: 'telnet' });

    fireEvent.click(screen.getByTestId('canvas-console-button'));

    await waitFor(() => expect(container.querySelector('iframe')).not.toBeNull());
    const calledPaths = apiRequest.mock.calls.map((call) => String(call[0]));
    expect(calledPaths.some((path) => path.includes('external-console'))).toBe(false);
  });

  async function startAssistantConsoleLab(layout: 'tabbed' | 'floating') {
    document.cookie = `novaVeConsoleMode=${layout}; path=/`;
    window.sessionStorage.clear();
    const stream = Object.assign(new EventTarget(), { close: vi.fn(), lastEventId: '1' });
    const connect = vi.fn(function () { return stream; });
    vi.stubGlobal('EventSource', connect);
    servePath = (path) => {
      if (path.startsWith('/api/lab-assistant/status')) {
        return { code: 200, status: 'success', data: status() };
      }
      if (path === '/api/lab-assistant/turns') {
        return { code: 200, status: 'success', data: turn() };
      }
      if (path === '/labs/sample.json/faults') {
        return { code: 200, status: 'success', data: { lab_id: META.id, faults: [] } };
      }
      if (path === '/labs/sample.json/tasks') {
        return { code: 200, status: 'success', data: { lab_id: META.id, revision: 1, tasks: [] } };
      }
      if (path === '/labs/sample.json/tasks/progress') {
        return { code: 200, status: 'success', data: { lab_id: META.id, tasks: {} } };
      }
      return labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} };
    };
    render(LabEditorPage);
    await fireEvent.click(await screen.findByTestId('toggle-lab-assistant'));
    await screen.findByTestId('assistant-provider');
    const input = screen.getByTestId('assistant-input');
    await fireEvent.input(input, { target: { value: 'Open the console' } });
    await fireEvent.click(screen.getByTestId('assistant-send'));
    await waitFor(() => expect(connect).toHaveBeenCalledOnce());
    input.focus();

    return {
      input,
      requestConsole: (mode: 'primary' | 'second') => act(() => {
        stream.dispatchEvent(new MessageEvent('open_console', {
          data: JSON.stringify({ lab_id: META.id, node_id: 1, console: mode })
        }));
      })
    };
  }

  async function openPrimaryConsole() {
    plantNode(NODES['1']);
    await fireEvent.click(await screen.findByTestId('canvas-console-button'));
    return screen.findByTitle<HTMLIFrameElement>('Guacamole console for router-1');
  }

  // jsdom emits parent document events for iframe.focus() that Chrome can omit.
  function focusFrameWithoutParentEvents(iframe: HTMLIFrameElement) {
    for (const type of ['focus', 'focusin']) {
      window.addEventListener(type, (event) => event.stopPropagation(), { capture: true, once: true });
    }
    iframe.focus();
  }

  function appendConsoleInput(frameDocument: Document) {
    if (!frameDocument.body) {
      const root = frameDocument.documentElement ?? frameDocument.appendChild(frameDocument.createElement('html'));
      root.appendChild(frameDocument.createElement('body'));
    }
    return frameDocument.body.appendChild(frameDocument.createElement('input'));
  }

  it.each([
    ['open', 'tabbed'],
    ['open', 'floating'],
    ['reconnect', 'tabbed'],
    ['reconnect', 'floating'],
  ] as const)('keeps page focus on assistant %s in the %s console', async (action, layout) => {
    const { input, requestConsole } = await startAssistantConsoleLab(layout);
    const mode = action === 'reconnect' ? 'primary' : 'second';
    const title = mode === 'second' ? 'Guacamole console for router-1 (second)' : 'Guacamole console for router-1';
    const existing = action === 'reconnect' ? await openPrimaryConsole() : undefined;
    const originalSrc = existing?.getAttribute('src');
    externalConsoleStore.setMode('on');
    if (existing) {
      expect(existing).toHaveFocus();
      await fireEvent.mouseEnter(existing.parentElement!);
      expect(existing).toHaveFocus();
      input.focus();
    }

    const windowListeners = vi.spyOn(window, 'addEventListener');
    await requestConsole(mode);

    const iframe = await screen.findByTitle<HTMLIFrameElement>(title);
    const url = new URL(iframe.getAttribute('src')!, window.location.origin);
    expect(url.pathname).toBe('/api/labs/sample.json/nodes/1/html5');
    expect(url.searchParams.get('console')).toBe(mode === 'second' ? 'second' : null);
    if (existing && originalSrc) {
      const previousUrl = new URL(originalSrc, window.location.origin);
      expect(iframe).toBe(existing);
      expect(url.searchParams.get('attachment')).not.toBe(previousUrl.searchParams.get('attachment'));
    }
    expect(input).toHaveFocus();
    const frameDocument = iframe.contentDocument!;
    const frameListeners = vi.spyOn(frameDocument, 'addEventListener');
    const frameWindowListeners = vi.spyOn(iframe.contentWindow!, 'addEventListener');
    const blurOptions = windowListeners.mock.calls.find(([type]) => type === 'blur')?.[2];
    expect(blurOptions).toHaveProperty('signal.aborted', false);
    await fireEvent.load(iframe);
    // Manual reconnects also schedule a focus callback after the DOM updates.
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
    expect(input).toHaveFocus();
    // Opening under a stationary pointer can trigger mouseenter as well.
    await fireEvent.mouseEnter(iframe.parentElement!);
    expect(input).toHaveFocus();

    await act(() => iframe.focus());
    expect(input).toHaveFocus();

    const consoleInput = appendConsoleInput(frameDocument);
    await act(() => consoleInput.focus());
    expect(input).toHaveFocus();

    const toggle = screen.getByTestId('external-console-toggle');
    toggle.focus();
    await act(() => {
      // Exercise window blur without the iframe's own focus handler.
      document.addEventListener('focus', (event) => event.stopPropagation(), { capture: true, once: true });
      iframe.focus();
      window.dispatchEvent(new Event('blur'));
    });
    expect(toggle).toHaveFocus();

    const temporaryInput = document.createElement('input');
    input.after(temporaryInput);
    temporaryInput.focus();
    temporaryInput.remove();
    await act(() => iframe.focus());
    expect(document.body).toHaveFocus();

    const focusInOptions = () => frameListeners.mock.calls.filter(([type]) => type === 'focusin').at(-1)?.[2];
    const firstLoadOptions = focusInOptions();
    const pointerListener = frameWindowListeners.mock.calls.find(([type]) => type === 'pointerdown');
    expect(firstLoadOptions).toHaveProperty('signal.aborted', false);
    expect(pointerListener?.[2]).toHaveProperty('signal.aborted', false);
    await fireEvent.load(iframe);
    expect(firstLoadOptions).toHaveProperty('signal.aborted', true);
    const secondLoadOptions = focusInOptions();
    expect(secondLoadOptions).toHaveProperty('signal.aborted', false);
    expect(frameWindowListeners.mock.calls.filter(([type]) => type === 'pointerdown').at(-1)).toEqual(pointerListener);

    const dialog = iframe.closest<HTMLElement>('[role="dialog"]')!;
    if (action === 'open') {
      await fireEvent.pointerDown(dialog);
      await waitFor(() => expect(iframe).toHaveFocus());
    } else {
      const close = layout === 'tabbed' ? 'Close console workspace' : 'Close router-1 console';
      await fireEvent.click(within(dialog).getByRole('button', { name: close }));
      expect(iframe).not.toBeInTheDocument();
    }
    expect(secondLoadOptions).toHaveProperty('signal.aborted', true);
    expect(pointerListener?.[2]).toHaveProperty('signal.aborted', true);
    expect(blurOptions).toHaveProperty('signal.aborted', true);
    frameWindowListeners.mockRestore();
    frameListeners.mockRestore();
    windowListeners.mockRestore();
    expect(apiRequest.mock.calls.some(([path]) => String(path).includes('/external-console'))).toBe(false);
    expect(clickedHrefs).toEqual([]);
  });

  it.each(['tabbed', 'floating'] as const)('lets the user take focus in the loading %s frame', async (layout) => {
    const { requestConsole } = await startAssistantConsoleLab(layout);
    await requestConsole('primary');
    const iframe = await screen.findByTitle<HTMLIFrameElement>('Guacamole console for router-1');
    const consoleInput = appendConsoleInput(iframe.contentDocument!);
    await fireEvent.pointerDown(consoleInput);
    expect(iframe).toHaveFocus();
    await act(() => consoleInput.focus());
    expect(consoleInput).toHaveFocus();
  });

  it.each(['tab button', 'canvas'] as const)('allows focus when the user opens a guarded console from the %s', async (entry) => {
    const { requestConsole } = await startAssistantConsoleLab('tabbed');
    await requestConsole('primary');
    const iframe = await screen.findByTitle('Guacamole console for router-1');
    if (entry === 'tab button') {
      // A keyboard-activated click has no preceding pointerdown.
      await fireEvent.click(screen.getByRole('button', { name: 'router-1', exact: true }));
    } else {
      expect(await openPrimaryConsole()).toBe(iframe);
    }
    expect(iframe).toHaveFocus();
  });

  it('does not programmatically focus a guarded tab when another tab closes', async () => {
    const { input, requestConsole } = await startAssistantConsoleLab('tabbed');
    await openPrimaryConsole();
    input.focus();
    await requestConsole('second');
    const iframe = await screen.findByTitle<HTMLIFrameElement>('Guacamole console for router-1 (second)');
    const focus = vi.spyOn(iframe, 'focus');
    input.blur();
    await fireEvent.click(screen.getByRole('button', { name: 'Close router-1', exact: true }));
    expect(screen.queryByTitle('Guacamole console for router-1')).not.toBeInTheDocument();
    expect(focus).not.toHaveBeenCalled();
    expect(document.body).toHaveFocus();
    focus.mockRestore();
  });

  it('restores page focus on load when the guarded frame already has focus', async () => {
    const { input, requestConsole } = await startAssistantConsoleLab('tabbed');
    await requestConsole('primary');
    const iframe = await screen.findByTitle<HTMLIFrameElement>('Guacamole console for router-1');
    await act(() => focusFrameWithoutParentEvents(iframe));
    expect(iframe).toHaveFocus();
    await fireEvent.load(iframe);
    expect(input).toHaveFocus();
  });

  it('restores the previous console when only the guarded frame window emits focus', async () => {
    const { requestConsole } = await startAssistantConsoleLab('floating');
    const previous = await openPrimaryConsole();
    expect(previous).toHaveFocus();
    await requestConsole('second');
    const iframe = await screen.findByTitle<HTMLIFrameElement>('Guacamole console for router-1 (second)');
    await act(() => focusFrameWithoutParentEvents(iframe));
    expect(iframe).toHaveFocus();
    await act(() => iframe.contentWindow!.dispatchEvent(new FocusEvent('focus')));
    expect(previous).toHaveFocus();
  });

  it('remembers the console entered through parent blur without parent focusin', async () => {
    const { input, requestConsole } = await startAssistantConsoleLab('floating');
    const previous = await openPrimaryConsole();
    input.focus();
    await requestConsole('second');
    const iframe = await screen.findByTitle<HTMLIFrameElement>('Guacamole console for router-1 (second)');
    await act(() => {
      window.dispatchEvent(new Event('blur'));
      focusFrameWithoutParentEvents(previous);
    });
    expect(previous).toHaveFocus();
    await act(() => iframe.focus());
    expect(previous).toHaveFocus();
  });

  it('excludes the focused console itself when the assistant reconnects it', async () => {
    const { requestConsole } = await startAssistantConsoleLab('floating');
    const iframe = await openPrimaryConsole();
    expect(iframe).toHaveFocus();
    const focus = vi.spyOn(iframe, 'focus');
    await requestConsole('primary');
    expect(focus).not.toHaveBeenCalled();
    expect(document.body).toHaveFocus();
    focus.mockRestore();
  });

  it('ssh console: off opens HTML5 workspace, on launches ssh:// via external handler', async () => {
    const { container } = render(LabEditorPage);
    await waitFor(() => screen.getByTestId('canvas-console-button'));

    plantNode({ id: 1, name: 'router-1', type: 'qemu', status: 2, console: 'ssh' });
    fireEvent.click(screen.getByTestId('canvas-console-button'));

    await waitFor(() => expect(container.querySelector('iframe')).not.toBeNull());
    expect(apiRequest.mock.calls.some(([path]) => String(path).includes('external-console'))).toBe(false);

    externalConsoleStore.setMode('on');
    servePath = (path) => {
      if (path === '/api/labs/sample.json/nodes/1/external-console') {
        return {
          code: 200,
          status: 'success',
          data: { mode: 'primary', scheme: 'ssh', host: '192.168.7.9', port: 22001, console: 'ssh' },
        };
      }
      return labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} };
    };

    fireEvent.click(screen.getByTestId('canvas-console-button'));
    await waitFor(() => expect(clickedHrefs).toContain('ssh://192.168.7.9:22001'));
  });

  it('http/https console: pre-opens tab synchronously before awaiting API and navigates it on resolve', async () => {
    const replace = vi.fn();
    const close = vi.fn();
    const { tab: popup } = preopenedTab(replace, close);
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(popup);
    const pending = Promise.withResolvers<Payload>();
    try {
      const { container } = render(LabEditorPage);
      await waitFor(() => screen.getByTestId('canvas-console-button'));

      plantNode({ id: 1, name: 'web-1', type: 'qemu', status: 2, console: 'https' });
      apiRequest.mockImplementation(async (path: string) => {
        if (path === '/api/labs/sample.json/nodes/1/external-console') {
          return await pending.promise;
        }
        return labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} };
      });

      fireEvent.click(screen.getByTestId('canvas-console-button'));
      // Pre-open happens synchronously inside the click handler before the API resolves.
      expect(openSpy).toHaveBeenCalledWith('about:blank', '_blank');
      expect(popup.opener).toBeNull();
      expect(replace).not.toHaveBeenCalled();

      pending.resolve({
        code: 200,
        status: 'success',
        data: { mode: 'primary', scheme: 'https', host: '10.0.0.5', port: 30443, console: 'https' },
      });
      await waitFor(() => expect(replace).toHaveBeenCalledWith('https://10.0.0.5:30443'));
      expect(close).not.toHaveBeenCalled();
      expect(container.querySelector('iframe')).toBeNull();
    } finally {
      openSpy.mockRestore();
    }
  });

  it('http/https console: the pre-opened tab hides the lab page address from the node', async () => {
    const { tab: popup, tabDocument } = preopenedTab(vi.fn());
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(popup);
    try {
      render(LabEditorPage);
      await waitFor(() => screen.getByTestId('canvas-console-button'));
      plantNode({ id: 1, name: 'web-1', type: 'qemu', status: 2, console: 'https' });

      fireEvent.click(screen.getByTestId('canvas-console-button'));

      expect(tabDocument.querySelector('meta[name="referrer"]')?.content).toBe('no-referrer');
    } finally {
      openSpy.mockRestore();
    }
  });

  it('http/https console: external mode on and a failed launch closes the pre-opened tab and toasts without HTML5 fallback', async () => {
    externalConsoleStore.setMode('on');
    const replace = vi.fn();
    const close = vi.fn();
    const { tab: popup } = preopenedTab(replace, close);
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(popup);
    const { messages, unsubscribe } = captureToasts();
    try {
      const { container } = render(LabEditorPage);
      await waitFor(() => screen.getByTestId('canvas-console-button'));

      plantNode({ id: 1, name: 'web-1', type: 'qemu', status: 2, console: 'http', secondConsole: 'https' });
      servePath = (path) => {
        if (path === '/api/labs/sample.json/nodes/1/external-console') {
          return { code: 400, status: 'fail', message: 'External console launching is disabled.' };
        }
        return labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} };
      };

      fireEvent.click(screen.getByTestId('canvas-console-button'));
      expect(openSpy).toHaveBeenCalledWith('about:blank', '_blank');
      await waitFor(() =>
        expect(messages.some((message) => message.includes('External console launching is disabled.'))).toBe(true)
      );
      expect(close).toHaveBeenCalledTimes(1);
      expect(replace).not.toHaveBeenCalled();
      expect(container.querySelector('iframe')).toBeNull();
    } finally {
      unsubscribe();
      openSpy.mockRestore();
    }
  });
  it('http/https console: toasts immediately and skips API request when browser blocks the pop-up', async () => {
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(null);
    const { messages, unsubscribe } = captureToasts();
    try {
      render(LabEditorPage);
      await waitFor(() => screen.getByTestId('canvas-console-button'));
      plantNode({ id: 1, name: 'web-1', type: 'qemu', status: 2, console: 'https' });

      await fireEvent.click(screen.getByTestId('canvas-console-button'));
      await waitFor(() =>
        expect(messages.some((message) => message.toLowerCase().includes('pop-up blocked'))).toBe(true)
      );
      const calledPaths = apiRequest.mock.calls.map((call) => String(call[0]));
      expect(calledPaths.some((path) => path.includes('external-console'))).toBe(false);
      expect(openSpy).toHaveBeenCalledTimes(1);
      expect(openSpy).toHaveBeenCalledWith('about:blank', '_blank');
    } finally {
      unsubscribe();
      openSpy.mockRestore();
    }
  });

  it('secondary https console normalizes casing and whitespace', async () => {
    const replace = vi.fn();
    const close = vi.fn();
    const { tab: popup } = preopenedTab(replace, close);
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(popup);
    try {
      const { container } = render(LabEditorPage);
      await waitFor(() => screen.getByTestId('canvas-console-button'));

      plantNode({ id: 1, name: 'web-2', type: 'qemu', status: 2, console: 'ssh', secondConsole: ' HTTPS ' });
      servePath = (path) => {
        if (path === '/api/labs/sample.json/nodes/1/external-console?mode=second') {
          return {
            code: 200,
            status: 'success',
            data: { mode: 'second', scheme: 'https', host: '10.0.0.8', port: 30444, console: 'https' },
          };
        }
        return labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} };
      };

      testGlobals.__externalConsoleTestMode = 'second';
      await fireEvent.click(screen.getByTestId('canvas-console-button'));
      await waitFor(() => expect(replace).toHaveBeenCalledWith('https://10.0.0.8:30444'));
      expect(close).not.toHaveBeenCalled();
      expect(container.querySelector('iframe')).toBeNull();
    } finally {
      delete testGlobals.__externalConsoleTestMode;
      openSpy.mockRestore();
    }
  });

  it('console node switcher resets selection after launching an http/https browser console', async () => {
    const replace = vi.fn();
    const close = vi.fn();
    const { tab: popup } = preopenedTab(replace, close);
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(popup);
    const twoNodes = {
      ...NODES,
      '2': {
        id: 2,
        name: 'web-2',
        type: 'qemu',
        status: 2,
        cpu: 1,
        ram: 512,
        console: 'https',
        interfaces: [],
      },
    };
    servePath = (path) => {
      if (path === '/labs/sample.json/nodes') {
        return { code: 200, status: 'success', data: twoNodes };
      }
      if (path === '/api/labs/sample.json/nodes/2/external-console') {
        return {
          code: 200,
          status: 'success',
          data: { mode: 'primary', scheme: 'https', host: '10.0.0.5', port: 30443, console: 'https' },
        };
      }
      return labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} };
    };

    try {
      render(LabEditorPage);
      await waitFor(() => screen.getByTestId('canvas-console-button'));
      plantNode(twoNodes['1']);
      await fireEvent.click(screen.getByTestId('canvas-console-button'));

      const selector = (await screen.findByLabelText('Console target')) as HTMLSelectElement;
      expect(selector.value).toBe('1');

      await fireEvent.change(selector, { target: { value: '2' } });
      await waitFor(() => expect(replace).toHaveBeenCalledWith('https://10.0.0.5:30443'));
      expect(selector.value).toBe('1');
    } finally {
      openSpy.mockRestore();
    }
  });

  it('console node switcher keeps the active console selected after an external launch', async () => {
    externalConsoleStore.setMode('on');
    const twoNodes = {
      ...NODES,
      '2': { id: 2, name: 'router-2', type: 'qemu', status: 2, cpu: 1, ram: 512, console: 'telnet', interfaces: [] },
    };
    servePath = (path) => {
      if (path === '/labs/sample.json/nodes') {
        return { code: 200, status: 'success', data: twoNodes };
      }
      if (path === '/api/labs/sample.json/nodes/1/external-console') {
        return { code: 400, status: 'fail', message: 'Node is not running: 1.' };
      }
      if (path === '/api/labs/sample.json/nodes/2/external-console') {
        return {
          code: 200,
          status: 'success',
          data: { mode: 'primary', scheme: 'telnet', host: '10.0.0.5', port: 15000, console: 'telnet' },
        };
      }
      return labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} };
    };

    render(LabEditorPage);
    await waitFor(() => screen.getByTestId('canvas-console-button'));
    plantNode(twoNodes['1']);
    await fireEvent.click(screen.getByTestId('canvas-console-button'));

    const selector = (await screen.findByLabelText('Console target')) as HTMLSelectElement;
    expect(selector.value).toBe('1');

    await fireEvent.change(selector, { target: { value: '2' } });
    await waitFor(() => expect(clickedHrefs).toContain('telnet://10.0.0.5:15000'));
    expect(selector.value).toBe('1');
  });
});
