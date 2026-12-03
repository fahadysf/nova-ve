// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Lab editor page wiring for console snippets (#429):
 *
 * 1. every built-in console launch carries a fresh attachment nonce on its
 *    HTML5 URL, rotated on reload, so a run can name that exact console;
 * 2. docked and floating text consoles offer "Run snippet", which opens the
 *    runner on that console's attachment; other consoles offer nothing;
 * 3. the canvas' "Run snippet" opens — or brings forward — the built-in
 *    console of that node and console role, whatever the external-console
 *    preference is, and the runner shows whether it has attached;
 * 4. the lab picker groups by image, hands the selection to the runner and
 *    refreshes after editing a definition;
 * 5. run history remains reachable lab-wide, per node and on a specific run.
 */

import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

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

// The history panel has its own suite; here only its wiring matters.
vi.mock('$lib/components/canvas/SnippetRunsPanel.svelte', async () => {
  const Stub = (await import('./mocks/SnippetRunsPanelStub.svelte')).default;
  return { default: Stub };
});

const loadEligibleSnippets = vi.fn();
const previewSnippet = vi.fn();
const startSnippetRun = vi.fn();
const loadSnippetRun = vi.fn();
const cancelSnippetRun = vi.fn();

vi.mock('$lib/services/consoleSnippets', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/consoleSnippets')>();
  return {
    ...actual,
    loadEligibleSnippets: (...args: unknown[]) => loadEligibleSnippets(...args),
    previewSnippet: (...args: unknown[]) => previewSnippet(...args),
    startSnippetRun: (...args: unknown[]) => startSnippetRun(...args),
    loadSnippetRun: (...args: unknown[]) => loadSnippetRun(...args),
    cancelSnippetRun: (...args: unknown[]) => cancelSnippetRun(...args)
  };
});

import LabEditorPage from '../src/routes/labs/[...id]/+page.svelte';
import { authStore } from '$lib/stores/session';
import { toastStore } from '$lib/stores/toasts';
import { externalConsoleStore } from '$lib/stores/externalConsole';
import { infoPanels } from '$lib/stores/infoPanels';
import { ATTACHMENT_NONCE_RE } from '$lib/services/consoleSnippets';
import { setPagePathname, setPageParams } from './mocks/appStores';
import type { EligibleSnippets, LabSnippetSummary, SnippetLibraryEntry, SnippetRun, SnippetRunStep } from '$lib/types';

const META = { id: 'sample.json', name: 'Sample Lab', path: 'sample.json' };
const NODES = {
  '1': { id: 1, name: 'router-1', type: 'qemu', image: 'iosv-1', status: 2, cpu: 1, ram: 512, console: 'telnet', interfaces: [] }
};

type Payload = { code: number; status: string; message?: string; data?: unknown };

/** Nodes the page loads from the API: what the console toolbars are built from. */
let servedNodes: Record<string, unknown> = NODES;

function labLoadPayloads(): Record<string, Payload> {
  return {
    '/labs/sample.json': { code: 200, status: 'success', data: META },
    '/labs/sample.json/nodes': { code: 200, status: 'success', data: servedNodes },
    '/labs/sample.json/networks?include_hidden=true': { code: 200, status: 'success', data: {} },
    '/labs/sample.json/topology': { code: 200, status: 'success', data: [] },
    '/labs/sample.json/links': { code: 200, status: 'success', data: [] },
    '/labs/sample.json/snippet-catalog': { code: 200, status: 'success', data: { snippets: [], reason: null } },
    '/library/snippets': { code: 200, status: 'success', data: { snippets: [], invalid: [], limits: { max_file_bytes: 65536 } } }
  };
}

function plantNode(node: Record<string, unknown> | undefined) {
  (globalThis as unknown as { __externalConsoleTestNode?: unknown }).__externalConsoleTestNode = node;
}

function setSnippetTestMode(mode: 'primary' | 'second') {
  (globalThis as unknown as { __snippetTestMode?: 'primary' | 'second' }).__snippetTestMode = mode;
}

function captureToasts() {
  const messages: string[] = [];
  const unsubscribe = toastStore.subscribe((items) => {
    messages.splice(0, messages.length, ...items.map((item) => item.message));
  });
  return { messages, unsubscribe };
}

const PLAN: SnippetRunStep[] = [
  { index: 0, kind: 'command', command: 'terminal length 0', seconds: null, capture: null, when_mode: null },
  { index: 1, kind: 'command', command: 'show running-config', seconds: null, capture: 'running-config', when_mode: null }
];

function eligible(overrides: Partial<EligibleSnippets> = {}): EligibleSnippets {
  return {
    enabled: true, running: true, console_type: 'telnet', console_session: 'sess-1', console_attached: true,
    console_busy: false, runtime_generation: 'gen-1', reason: null,
    snippets: [{
      id: 'ios-running-config', name: 'Capture running configuration', description: null, revision: 'rev1',
      console: 'primary', images: null, captures: ['running-config'], variables: [],
      limits: { step_timeout: 30, run_timeout: 120, max_output_bytes: 1048576, settle_seconds: 0.5 }
    }],
    ...overrides
  };
}

function run(overrides: Partial<SnippetRun> = {}): SnippetRun {
  return {
    id: 'run1', lab_id: 'sample.json', node_id: 1, node_name: 'router-1', actor: 'admin',
    snippet_id: 'ios-running-config', snippet_name: 'Capture running configuration', snippet_revision: 'rev1',
    console: 'primary', status: 'running', reason: null, message: null,
    started_at: '2026-11-29T10:00:00Z', finished_at: null, current_step: 1, step_count: 2, plan: PLAN,
    sent: [], variables: {}, artifacts: [], pending_capture: null, unresolved_settings: [], ...overrides
  };
}

async function renderPage() {
  render(LabEditorPage);
  await screen.findByTestId('canvas-console-button');
}

async function openConsole(nodeId: keyof typeof NODES = '1') {
  plantNode(NODES[nodeId]);
  await fireEvent.click(screen.getByTestId('canvas-console-button'));
  await screen.findByTitle(`Guacamole console for ${NODES[nodeId].name}`);
}

/** The HTML5 URL of a console iframe, as the browser resolves it. */
function consoleSrc(name = 'router-1'): URL {
  const iframe = screen.getByTitle(`Guacamole console for ${name}`);
  return new URL(iframe.getAttribute('src')!, 'http://nova.test');
}

let clickedHrefs: string[] = [];
let clickSpy: ReturnType<typeof vi.spyOn> | null = null;

describe('lab page console snippet wiring (#429)', () => {
  beforeEach(() => {
    // Optional chaining: on Node >= 25 a built-in `localStorage` global
    // shadows jsdom's and is undefined without --localstorage-file.
    window.localStorage?.clear();
    window.document.cookie = 'novaVeConsoleMode=tabbed; path=/';
    servedNodes = NODES;
    authStore.setUser({ username: 'admin', role: 'admin', email: '', name: '' } as never);
    setPagePathname('/labs/sample.json');
    setPageParams({ id: 'sample.json' });
    apiRequest.mockReset();
    apiRequest.mockImplementation(async (path: string) => labLoadPayloads()[path] ?? { code: 200, status: 'success', data: {} });
    // Defaults each test may override.
    loadEligibleSnippets.mockReset();
    loadEligibleSnippets.mockResolvedValue(eligible());
    previewSnippet.mockReset();
    previewSnippet.mockResolvedValue({ id: 'ios-running-config', revision: 'rev1', steps: PLAN, restore: [] });
    startSnippetRun.mockReset();
    loadSnippetRun.mockReset();
    loadSnippetRun.mockResolvedValue(run({ status: 'succeeded', finished_at: '2026-11-29T10:00:05Z', current_step: null }));
    cancelSnippetRun.mockReset();
    clickedHrefs = [];
    clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      clickedHrefs.push(this.href);
    });
  });

  afterEach(() => {
    clickSpy?.mockRestore();
    clickSpy = null;
    plantNode(undefined);
    (globalThis as unknown as { __snippetTestMode?: string }).__snippetTestMode = undefined;
    externalConsoleStore.setMode('off');
    infoPanels.reset();
  });

  it('launches the built-in console with a fresh attachment nonce and rotates it on reload', async () => {
    await renderPage();
    await openConsole();

    const first = consoleSrc();
    expect(first.pathname).toBe('/api/labs/sample.json/nodes/1/html5');
    expect(first.searchParams.get('console')).toBeNull();
    expect(first.searchParams.get('attachment')).toMatch(ATTACHMENT_NONCE_RE);

    await fireEvent.click(screen.getByRole('button', { name: 'Reload console' }));

    await waitFor(() => expect(consoleSrc().searchParams.get('attachment')).not.toBe(first.searchParams.get('attachment')));
    const second = consoleSrc();
    expect(second.pathname).toBe(first.pathname);
    expect(second.searchParams.get('attachment')).toMatch(ATTACHMENT_NONCE_RE);
  });

  it('offers Run snippet on a docked text console and opens the runner on that attachment', async () => {
    await renderPage();
    await openConsole();

    const attachment = consoleSrc().searchParams.get('attachment');
    const button = within(screen.getByRole('dialog', { name: 'Console workspace' })).getByTestId('console-run-snippet');
    expect(button).toHaveAttribute('aria-label', 'Run snippet on router-1');

    await fireEvent.click(button);

    expect(await screen.findByTestId('snippet-runner')).toHaveTextContent('Sample Lab · router-1 · primary console');
    expect(loadEligibleSnippets).toHaveBeenCalledWith('sample.json', 1, 'primary', expect.objectContaining({ attachment }));
    await waitFor(() => expect(screen.getByTestId('snippet-runner-status')).toHaveAttribute('data-tone', 'ready'));

    await fireEvent.click(screen.getByTestId('snippet-runner-close'));

    await waitFor(() => expect(screen.queryByTestId('snippet-runner')).toBeNull());
    // The console itself is untouched.
    expect(consoleSrc().searchParams.get('attachment')).toBe(attachment);
    expect(screen.getByRole('dialog', { name: 'Console workspace' })).toBeVisible();
  });

  it('offers Run snippet in a floating console window too', async () => {
    window.document.cookie = 'novaVeConsoleMode=floating; path=/';
    await renderPage();
    await openConsole();

    const consoleWindow = screen.getByRole('dialog', { name: 'Console window for router-1' });
    await fireEvent.click(within(consoleWindow).getByTestId('console-run-snippet'));

    expect(await screen.findByTestId('snippet-runner')).toHaveTextContent('router-1 · primary console');
    expect(loadEligibleSnippets).toHaveBeenCalledWith(
      'sample.json', 1, 'primary',
      expect.objectContaining({ attachment: consoleSrc().searchParams.get('attachment') })
    );
  });

  it('offers nothing on a console that is not a text console', async () => {
    servedNodes = { '1': { ...NODES['1'], console: 'vnc' } };
    await renderPage();
    plantNode(servedNodes['1']);
    await fireEvent.click(screen.getByTestId('canvas-console-button'));
    await screen.findByTitle('Guacamole console for router-1');

    expect(screen.queryByTestId('console-run-snippet')).toBeNull();
    expect(loadEligibleSnippets).not.toHaveBeenCalled();
  });

  it('reloads a floating console with a new attachment nonce', async () => {
    window.document.cookie = 'novaVeConsoleMode=floating; path=/';
    await renderPage();
    await openConsole();
    const first = consoleSrc().searchParams.get('attachment');

    await fireEvent.click(screen.getByRole('button', { name: 'Reload router-1 console' }));

    await waitFor(() => expect(consoleSrc().searchParams.get('attachment')).not.toBe(first));
    expect(consoleSrc().searchParams.get('attachment')).toMatch(ATTACHMENT_NONCE_RE);
  });

  it('opens the exact built-in console for a canvas Run snippet, even with external consoles on, then shows readiness', async () => {
    externalConsoleStore.setMode('on');
    // The console has just been opened: the server sees it attach a moment later.
    loadEligibleSnippets
      .mockResolvedValueOnce(eligible({ console_attached: false, console_session: null }))
      .mockResolvedValue(eligible());
    await renderPage();
    plantNode({ ...NODES['1'], secondConsole: 'telnet' });
    setSnippetTestMode('second');

    await fireEvent.click(screen.getByTestId('canvas-run-snippet-button'));

    const src = await waitFor(() => consoleSrc('router-1 (second)'));
    expect(src.pathname).toBe('/api/labs/sample.json/nodes/1/html5');
    expect(src.searchParams.get('console')).toBe('second');
    expect(src.searchParams.get('attachment')).toMatch(ATTACHMENT_NONCE_RE);
    // A snippet needs the built-in relay: the console is never handed to an external client.
    expect(apiRequest.mock.calls.some(([path]) => String(path).includes('external-console'))).toBe(false);
    expect(clickedHrefs).toEqual([]);

    const runner = await screen.findByTestId('snippet-runner');
    expect(runner).toHaveTextContent('router-1 (second) · 2nd console');
    expect(loadEligibleSnippets).toHaveBeenCalledWith('sample.json', 1, 'second', expect.objectContaining({ attachment: src.searchParams.get('attachment') }));
    await waitFor(() => expect(screen.getByTestId('snippet-runner-status')).toHaveAttribute('data-tone', 'waiting'));
    expect(screen.getByTestId('snippet-runner-start')).toBeDisabled();

    await waitFor(() => expect(screen.getByTestId('snippet-runner-status')).toHaveAttribute('data-tone', 'ready'), { timeout: 4000 });
    expect(screen.getByTestId('snippet-runner-start')).toBeEnabled();
  });

  it('brings an open console forward for a canvas Run snippet instead of opening another', async () => {
    await renderPage();
    await openConsole();
    const before = consoleSrc().toString();
    expect(screen.getByRole('dialog', { name: 'Console workspace' })).toHaveStyle({ display: 'flex' });

    await fireEvent.click(screen.getByTestId('canvas-run-snippet-button'));

    await screen.findByTestId('snippet-runner');
    expect(document.querySelectorAll('iframe')).toHaveLength(1);
    // Same tab, same launch: the attachment did not change.
    expect(consoleSrc().toString()).toBe(before);
    expect(loadEligibleSnippets).toHaveBeenCalledWith(
      'sample.json', 1, 'primary',
      expect.objectContaining({ attachment: new URL(before, 'http://nova.test').searchParams.get('attachment') })
    );
  });

  it('restores a minimized floating console before its runner opens', async () => {
    window.document.cookie = 'novaVeConsoleMode=floating; path=/';
    await renderPage();
    await openConsole();
    const consoleWindow = screen.getByRole('dialog', { name: 'Console window for router-1' });
    await fireEvent.click(within(consoleWindow).getByRole('button', { name: 'Minimize router-1 console' }));
    expect(consoleWindow).not.toBeVisible();

    await fireEvent.click(screen.getByTestId('canvas-run-snippet-button'));

    await screen.findByTestId('snippet-runner');
    expect(consoleWindow).toBeVisible();
  });

  it('refuses a stopped node with a toast and opens no runner', async () => {
    const { messages, unsubscribe } = captureToasts();
    await renderPage();
    plantNode({ ...NODES['1'], status: 0 });

    await fireEvent.click(screen.getByTestId('canvas-run-snippet-button'));

    await waitFor(() => expect(messages.some((message) => message.includes('Start the node'))).toBe(true));
    expect(screen.queryByTestId('snippet-runner')).toBeNull();
    expect(loadEligibleSnippets).not.toHaveBeenCalled();
    unsubscribe();
  });

  it('groups snippets by any lab image and previews the selected entry for a different target', async () => {
    const summary = eligible().snippets[0];
    const match: LabSnippetSummary = { ...summary, matching_node_ids: [1] };
    const secondMatch: LabSnippetSummary = { ...summary, id: 'vyos', name: 'VyOS clock', matching_node_ids: [2] };
    const other: LabSnippetSummary = { ...summary, id: 'other', name: 'Other clock', matching_node_ids: [] };
    servedNodes = { ...NODES, '2': { ...NODES['1'], id: 2, name: 'router-2', image: 'vyos' } };
    apiRequest.mockImplementation(async (path: string) => path === '/labs/sample.json/snippet-catalog'
      ? { data: { snippets: [other, match, secondMatch], reason: null } } : labLoadPayloads()[path]);
    loadEligibleSnippets.mockResolvedValue(eligible({ snippets: [{ ...summary, out_of_scope: ['image'] }] }));
    await renderPage();
    await fireEvent.click(screen.getByTestId('open-lab-snippets'));

    const matching = await screen.findByRole('region', { name: 'Matches images in this lab' });
    const remaining = screen.getByRole('region', { name: 'Other snippets' });
    expect(matching.compareDocumentPosition(remaining)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(within(matching).getAllByRole('listitem')).toHaveLength(2);
    expect(within(matching).getByText('VyOS clock')).toBeInTheDocument();
    expect(within(remaining).getByText('Other clock')).toBeInTheDocument();
    await fireEvent.click(within(matching).getByText(match.name));
    const target = screen.getByLabelText('Target node');
    expect(target).toHaveDisplayValue('router-1 · iosv-1');
    await fireEvent.change(target, { target: { value: '2' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Open console and preview' }));

    await screen.findByTestId('snippet-runner');
    expect(consoleSrc('router-2').pathname).toBe('/api/labs/sample.json/nodes/2/html5');
    await waitFor(() => expect(previewSnippet).toHaveBeenCalledWith(
      'sample.json', 2, match.id, expect.objectContaining({ revision: 'rev1' }), expect.any(AbortSignal)
    ));
    expect(screen.queryByTestId('lab-snippets-panel')).toBeNull();
  });

  it('edits a custom definition in the lab and refreshes its group after save', async () => {
    const summary = eligible().snippets[0];
    const entry: SnippetLibraryEntry = {
      ...summary, source: 'custom', read_only: false, step_count: 2, updated_iso: null
    };
    const yaml = 'id: ios-running-config';
    let changed = false;
    apiRequest.mockImplementation(async (path: string, options?: { method?: string }) => {
      if (path === '/labs/sample.json/snippet-catalog') {
        return { data: { snippets: [{ ...summary, matching_node_ids: changed ? [] : [1] }], reason: null } };
      }
      if (path === '/library/snippets') {
        return { data: { snippets: [entry], invalid: [], limits: { max_file_bytes: 65536 } } };
      }
      if (path === '/library/snippets/ios-running-config') {
        if (options?.method === 'PUT') changed = true;
        return { data: { ...entry, yaml } };
      }
      return labLoadPayloads()[path];
    });
    await renderPage();
    await fireEvent.click(screen.getByTestId('open-lab-snippets'));
    await fireEvent.click(await screen.findByRole('button', { name: `Edit ${entry.name}` }));
    const textarea = await screen.findByTestId('snippet-dialog-yaml');
    await fireEvent.input(textarea, { target: { value: yaml + '\nimages: [other*]' } });
    await fireEvent.click(screen.getByTestId('snippet-dialog-save'));

    const remaining = await screen.findByRole('region', { name: 'Other snippets' });
    expect(within(remaining).getByText(entry.name)).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Matches images in this lab' })).toBeNull();
    await waitFor(() => expect(screen.queryByTestId('snippet-dialog')).toBeNull());
    expect(screen.getByTestId('lab-snippets-panel')).toBeInTheDocument();
    expect(apiRequest).toHaveBeenCalledWith('/library/snippets/ios-running-config', expect.objectContaining({ method: 'PUT' }));
  });

  it('keeps a newly created definition editable when the original library request completes late', async () => {
    const summary = eligible().snippets[0];
    const entry: SnippetLibraryEntry = {
      ...summary, source: 'custom', read_only: false, step_count: 2, updated_iso: null
    };
    const empty = { snippets: [], invalid: [], limits: { max_file_bytes: 65536 } };
    let finishFirstList!: (response: Payload) => void;
    let created = false;
    const firstList = new Promise<Payload>((resolve) => (finishFirstList = resolve));
    apiRequest.mockImplementation(async (path: string, options?: { method?: string }) => {
      if (path === '/labs/sample.json/snippet-catalog') {
        return { data: { snippets: created ? [{ ...summary, matching_node_ids: [1] }] : [], reason: null } };
      }
      if (path === '/library/snippets') {
        if (options?.method === 'POST') {
          created = true;
          return { data: entry };
        }
        return created ? { data: { ...empty, snippets: [entry] } } : firstList;
      }
      return labLoadPayloads()[path];
    });
    await renderPage();
    await fireEvent.click(screen.getByTestId('open-lab-snippets'));
    await fireEvent.click(screen.getByRole('button', { name: 'New snippet' }));
    await fireEvent.click(screen.getByTestId('snippet-dialog-save'));
    const edit = await screen.findByRole('button', { name: `Edit ${entry.name}` });
    await act(async () => finishFirstList({ code: 200, status: 'success', data: empty }));
    expect(edit).toBeInTheDocument();
  });

  it('lets an operator browse snippets without requesting definition management', async () => {
    authStore.setUser({ username: 'operator', role: 'user', html5: true });
    await renderPage();
    await fireEvent.click(screen.getByTestId('open-lab-snippets'));
    expect(await screen.findByText('No snippet definitions yet.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'New snippet' })).toBeNull();
    expect(apiRequest.mock.calls.some(([path]) => String(path).startsWith('/library/snippets'))).toBe(false);
  });

  it('opens the run history lab-wide, per node, and on the run the console saved', async () => {
    startSnippetRun.mockResolvedValue(run());
    await renderPage();

    // Header: every run of the lab.
    await fireEvent.click(screen.getByTestId('open-lab-snippets'));
    await fireEvent.click(screen.getByTestId('open-snippet-runs'));
    const panel = await screen.findByTestId('snippet-runs-panel-stub');
    expect(panel).toHaveAttribute('data-lab-id', 'sample.json');
    expect(panel).toHaveAttribute('data-lab-name', 'Sample Lab');
    expect(panel).toHaveAttribute('data-node-id', '');
    expect(panel).toHaveAttribute('data-node-name', '');
    expect(panel).toHaveAttribute('data-run-id', '');
    await fireEvent.click(screen.getByTestId('snippet-runs-panel-stub-close'));
    await waitFor(() => expect(screen.queryByTestId('snippet-runs-panel-stub')).toBeNull());

    // Canvas node menu: that node's runs.
    plantNode(NODES['1']);
    await fireEvent.click(screen.getByTestId('canvas-snippets-button'));
    expect(await screen.findByTestId('snippet-runs-panel-stub')).toHaveAttribute('data-node-id', '1');
    expect(screen.getByTestId('snippet-runs-panel-stub')).toHaveAttribute('data-node-name', 'router-1');
    await fireEvent.click(screen.getByTestId('snippet-runs-panel-stub-close'));
    await waitFor(() => expect(screen.queryByTestId('snippet-runs-panel-stub')).toBeNull());

    // Canvas without a node: the whole lab again.
    plantNode(undefined);
    await fireEvent.click(screen.getByTestId('canvas-snippets-button'));
    expect(await screen.findByTestId('snippet-runs-panel-stub')).toHaveAttribute('data-node-id', '');
    await fireEvent.click(screen.getByTestId('snippet-runs-panel-stub-close'));
    await waitFor(() => expect(screen.queryByTestId('snippet-runs-panel-stub')).toBeNull());

    // A run from the console: "View run" opens the history on that run.
    plantNode(NODES['1']);
    await openConsole();
    await fireEvent.click(screen.getByTestId('console-run-snippet'));
    await waitFor(() => expect(screen.getByTestId('snippet-runner-start')).toBeEnabled());
    await fireEvent.click(screen.getByTestId('snippet-runner-start'));
    await screen.findByTestId('snippet-runner-panel');
    await waitFor(() => expect(screen.getByTestId('snippet-runner-panel')).toHaveTextContent('Succeeded'), { timeout: 4000 });

    await fireEvent.click(screen.getByTestId('snippet-runner-view'));

    const history = await screen.findByTestId('snippet-runs-panel-stub');
    expect(history).toHaveAttribute('data-run-id', 'run1');
    expect(history).toHaveAttribute('data-node-id', '1');
    expect(history).toHaveAttribute('data-node-name', 'router-1');
    expect(screen.queryByTestId('snippet-runner')).toBeNull();
  });

  it('closes the runner together with its console', async () => {
    await renderPage();
    await openConsole();
    await fireEvent.click(screen.getByTestId('console-run-snippet'));
    await screen.findByTestId('snippet-runner');

    await fireEvent.click(screen.getByRole('button', { name: 'Close router-1' }));

    await waitFor(() => expect(screen.queryByTestId('snippet-runner')).toBeNull());
  });
});
