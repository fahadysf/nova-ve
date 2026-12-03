// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { render, screen, fireEvent, waitFor, within } from '@testing-library/svelte';
import { describe, expect, it, vi, beforeEach } from 'vitest';

import NodesPage from '../../src/routes/(shell)/manage/nodes/+page.svelte';
import { ApiError } from '$lib/api';
import { externalConsoleStore } from '$lib/stores/externalConsole';
import { toastStore } from '$lib/stores/toasts';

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
  };
});

// The shared snippet run history (#429) has its own suite; here only the
// scope the page opens it with matters.
vi.mock('$lib/components/canvas/SnippetRunsPanel.svelte', async () => {
  const Stub = (await import('../mocks/SnippetRunsPanelStub.svelte')).default;
  return { default: Stub };
});

const RUNNING_NODES = {
  nodes: [
    {
      lab_path: '/arc-lab.json',
      lab_name: 'arc-lab',
      node_id: 1,
      name: 'veos-leaf1',
      type: 'qemu',
      template: 'veos',
      image: 'veos',
      status: 2,
      state: 'running',
      console: 'telnet',
      url: 'telnet://host:5001',
      cpu_allocated: 2,
      ram_allocated_mb: 2048,
      cpu_usage: 21.4,
      ram_usage: 512,
      disk_usage: 1073741824,
    },
    {
      lab_path: '/st-demo/ST-Demo.json',
      lab_name: 'ST-Demo',
      node_id: 2,
      name: 'iol-rtr',
      type: 'iol',
      template: 'iol',
      image: 'iol-image',
      status: 2,
      state: 'running',
      console: 'telnet',
      url: null,
      cpu_allocated: 1,
      ram_allocated_mb: 512,
      cpu_usage: 11,
      ram_usage: 128,
      disk_usage: 0,
    },
  ],
  totals: { nodes: 2, running: 2, cpu_allocated: 3, ram_allocated_mb: 2560 },
};

describe('Running nodes page (#263, live)', () => {
  beforeEach(() => {
    window.localStorage.clear();
    apiRequest.mockReset();
    apiRequest.mockImplementation(async (path: string) => {
      if (String(path).startsWith('/manage/nodes')) {
        return { code: 200, status: 'success', message: '', data: RUNNING_NODES };
      }
      return { code: 200, status: 'success', message: '', data: {} };
    });
  });

  it('lists running nodes with lab, usage, and totals', async () => {
    render(NodesPage);

    await waitFor(() => screen.getByTestId('node-row-veos-leaf1'));

    expect(screen.getByText('iol-rtr')).toBeInTheDocument();
    expect(screen.getByText('arc-lab')).toBeInTheDocument();
    expect(screen.getByText('2.5 GB')).toBeInTheDocument(); // RAM allocated KPI
    expect(screen.getByText('21%')).toBeInTheDocument(); // CPU usage cell
    expect(screen.getByText('1.0 GB')).toBeInTheDocument(); // Disk usage auto-formatted
  });

  it('stop action calls the labs stop endpoint after confirm', async () => {
    render(NodesPage);

    await waitFor(() => screen.getByTestId('node-stop-veos-leaf1'));
    await fireEvent.click(screen.getByTestId('node-stop-veos-leaf1'));
    expect(screen.getByTestId('node-stop-confirm')).toBeInTheDocument();

    await fireEvent.click(screen.getByTestId('node-stop-confirm-button'));

    await waitFor(() => {
      const stopCall = apiRequest.mock.calls.find(
        ([path]) => String(path) === '/labs/arc-lab.json/nodes/1/stop'
      );
      expect(stopCall).toBeTruthy();
    });
  });

  it('sends filters as query params on refresh', async () => {
    render(NodesPage);

    await waitFor(() => screen.getByTestId('nodes-state-filter'));
    await fireEvent.change(screen.getByTestId('nodes-state-filter'), {
      target: { value: 'all' },
    });

    await waitFor(() => {
      const call = apiRequest.mock.calls.find(([path]) => String(path).includes('state=all'));
      expect(call).toBeTruthy();
    });
  });

  it('opens the snippet run history scoped to that node (#429)', async () => {
    render(NodesPage);
    await waitFor(() => screen.getByTestId('node-snippets-veos-leaf1'));
    expect(screen.queryByTestId('snippet-runs-panel-stub')).toBeNull();

    await fireEvent.click(screen.getByTestId('node-snippets-veos-leaf1'));

    const history = screen.getByTestId('snippet-runs-panel-stub');
    expect(history).toHaveAttribute('data-lab-id', '/arc-lab.json');
    expect(history).toHaveAttribute('data-lab-name', 'arc-lab');
    expect(history).toHaveAttribute('data-node-id', '1');
    expect(history).toHaveAttribute('data-node-name', 'veos-leaf1');
    // A node entry point opens the filtered history: no single run is preselected.
    expect(history).toHaveAttribute('data-run-id', '');

    await fireEvent.click(screen.getByTestId('snippet-runs-panel-stub-close'));
    expect(screen.queryByTestId('snippet-runs-panel-stub')).toBeNull();
  });

  it('names the snippet history button for each node', async () => {
    render(NodesPage);
    await waitFor(() => screen.getByTestId('node-snippets-iol-rtr'));

    expect(screen.getByRole('button', { name: 'Snippet runs for iol-rtr' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Recordings for iol-rtr' })).toBeInTheDocument();
  });

  it('opens running http/https consoles via /external-console in a pre-opened browser tab', async () => {
    externalConsoleStore.setMode('off');
    const replace = vi.fn();
    const close = vi.fn();
    const popup = { opener: window, closed: false, location: { replace }, close } as unknown as Window;
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(popup);
    const webNodes = {
      nodes: [
        {
          ...RUNNING_NODES.nodes[0],
          lab_path: '/team a/web lab.json',
          lab_name: 'web lab',
          node_id: 7,
          name: 'fmg-1',
          console: 'https',
          url: null,
        },
        {
          ...RUNNING_NODES.nodes[0],
          node_id: 8,
          name: 'fmg-stopped',
          status: 0,
          state: 'stopped',
          console: 'https',
          url: null,
        },
      ],
      totals: { nodes: 2, running: 1, cpu_allocated: 4, ram_allocated_mb: 4096 },
    };
    const pendingOff = Promise.withResolvers<unknown>();
    apiRequest.mockImplementation(async (path: string) => {
      if (String(path).startsWith('/manage/nodes')) {
        return { code: 200, status: 'success', message: '', data: webNodes };
      }
      if (String(path) === '/api/labs/team%20a/web%20lab.json/nodes/7/external-console?prefer_request_host=true') {
        return await pendingOff.promise;
      }
      if (String(path) === '/api/labs/team%20a/web%20lab.json/nodes/7/external-console') {
        return {
          code: 200,
          status: 'success',
          message: '',
          data: { mode: 'primary', scheme: 'https', host: 'console.example.test', port: 30443, console: 'https' },
        };
      }
      return { code: 200, status: 'success', message: '', data: {} };
    });

    try {
      render(NodesPage);
      await waitFor(() => screen.getByTestId('node-row-fmg-1'));

      const runningRow = screen.getByTestId('node-row-fmg-1');
      const stoppedRow = screen.getByTestId('node-row-fmg-stopped');
      const consoleBtn = within(runningRow).getByRole('button', { name: 'Open console for fmg-1' });
      expect(within(stoppedRow).queryByRole('button', { name: /Open console/i })).toBeNull();
      expect(within(stoppedRow).queryByRole('link', { name: /Console/i })).toBeNull();

      fireEvent.click(consoleBtn);
      // Pre-open happens synchronously before the API resolves.
      expect(openSpy).toHaveBeenCalledWith('about:blank', '_blank');
      expect(popup.opener).toBeNull();
      expect(replace).not.toHaveBeenCalled();

      pendingOff.resolve({
        code: 200,
        status: 'success',
        message: '',
        data: { mode: 'primary', scheme: 'https', host: '10.0.0.5', port: 30443, console: 'https' },
      });
      await waitFor(() => expect(replace).toHaveBeenCalledWith('https://10.0.0.5:30443'));

      externalConsoleStore.setMode('on');
      await fireEvent.click(consoleBtn);
      await waitFor(() => expect(replace).toHaveBeenCalledWith('https://console.example.test:30443'));
      expect(close).not.toHaveBeenCalled();
    } finally {
      externalConsoleStore.setMode('off');
      openSpy.mockRestore();
    }
  });

  it('pre-opens a blank tab synchronously and closes it with an error toast when launching a web console fails', async () => {
    const messages: string[] = [];
    const unsubscribe = toastStore.subscribe((items) => {
      messages.splice(0, messages.length, ...items.map((item) => item.message));
    });
    const replace = vi.fn();
    const close = vi.fn();
    const popup = { opener: window, closed: false, location: { replace }, close } as unknown as Window;
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(popup);
    const webNodes = {
      nodes: [
        {
          ...RUNNING_NODES.nodes[0],
          node_id: 9,
          name: 'fwb-1',
          console: 'http',
          url: null,
        },
      ],
      totals: { nodes: 1, running: 1, cpu_allocated: 2, ram_allocated_mb: 2048 },
    };
    apiRequest.mockImplementation(async (path: string) => {
      if (String(path).startsWith('/manage/nodes')) {
        return { code: 200, status: 'success', message: '', data: webNodes };
      }
      throw new ApiError('No externally reachable console host.', { statusCode: 400 });
    });

    try {
      render(NodesPage);
      await waitFor(() => screen.getByTestId('node-row-fwb-1'));
      fireEvent.click(within(screen.getByTestId('node-row-fwb-1')).getByRole('button', { name: 'Open console for fwb-1' }));
      expect(openSpy).toHaveBeenCalledWith('about:blank', '_blank');
      expect(popup.opener).toBeNull();
      await waitFor(() =>
        expect(messages.some((message) => message.includes('No externally reachable console host.'))).toBe(true)
      );
      expect(close).toHaveBeenCalledTimes(1);
      expect(replace).not.toHaveBeenCalled();
    } finally {
      unsubscribe();
      openSpy.mockRestore();
    }
  });

  it('toasts immediately and skips API request when pop-up pre-open is blocked', async () => {
    const messages: string[] = [];
    const unsubscribe = toastStore.subscribe((items) => {
      messages.splice(0, messages.length, ...items.map((item) => item.message));
    });
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(null);
    const webNodes = {
      nodes: [
        {
          ...RUNNING_NODES.nodes[0],
          node_id: 10,
          name: 'fwb-blocked',
          console: 'https',
          url: null,
        },
      ],
      totals: { nodes: 1, running: 1, cpu_allocated: 2, ram_allocated_mb: 2048 },
    };
    apiRequest.mockImplementation(async (path: string) => {
      if (String(path).startsWith('/manage/nodes')) {
        return { code: 200, status: 'success', message: '', data: webNodes };
      }
      return { code: 200, status: 'success', message: '', data: {} };
    });

    try {
      render(NodesPage);
      await waitFor(() => screen.getByTestId('node-row-fwb-blocked'));
      fireEvent.click(within(screen.getByTestId('node-row-fwb-blocked')).getByRole('button', { name: 'Open console for fwb-blocked' }));
      await waitFor(() =>
        expect(messages.some((message) => message.toLowerCase().includes('pop-up blocked'))).toBe(true)
      );
      const calledPaths = apiRequest.mock.calls.map(([path]) => String(path));
      expect(calledPaths.some((path) => path.includes('external-console'))).toBe(false);
      expect(openSpy).toHaveBeenCalledTimes(1);
      expect(openSpy).toHaveBeenCalledWith('about:blank', '_blank');
    } finally {
      unsubscribe();
      openSpy.mockRestore();
    }
  });
});
