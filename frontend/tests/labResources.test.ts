// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Labs folder view (#477): each lab row carries a Resources cell with the
 * CPU / Memory / Disk totals summed over its running nodes by the backend
 * poller; labs with nothing running render an em-dash instead.
 */
import { cleanup, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));

vi.mock('$lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/api')>()),
  apiGetData: vi.fn(),
  apiRequest: vi.fn()
}));

vi.mock('$lib/stores/auth', async () => {
  const { writable } = await import('svelte/store');
  return {
    authStore: writable({ authenticated: true, user: { username: 'admin', role: 'admin' } })
  };
});

import LabsPage from '../src/routes/(shell)/labs/+page.svelte';
import { apiGetData } from '$lib/api';

const GB = 1024 ** 3;

function listing() {
  return {
    folders: [],
    labs: [
      {
        file: 'busy.json',
        path: '/busy.json',
        mtime: '30 Nov 2026 08:00',
        umtime: 1764502740,
        owner: 'admin',
        nodes_running: 2,
        resources: { cpu_usage: 275, ram_usage: 6 * GB, disk_usage: 11.5 * GB }
      },
      {
        file: 'small.json',
        path: '/small.json',
        mtime: '30 Nov 2026 07:30',
        owner: 'admin',
        nodes_running: 1,
        resources: { cpu_usage: 5, ram_usage: 128 * 1024 ** 2, disk_usage: 256 * 1024 }
      },
      {
        file: 'idle.json',
        path: '/idle.json',
        mtime: '30 Nov 2026 07:00',
        owner: 'admin',
        nodes_running: 0,
        resources: { cpu_usage: 0, ram_usage: 0, disk_usage: 0 }
      },
      {
        file: 'legacy.json',
        path: '/legacy.json',
        mtime: '30 Nov 2026 06:00',
        owner: 'admin',
        nodes_running: 1
        // resources absent: the backend predates #477 — must not crash.
      }
    ]
  };
}

beforeEach(() => {
  vi.mocked(apiGetData).mockReset();
  vi.mocked(apiGetData).mockResolvedValue(listing());
});

afterEach(() => cleanup());

describe('labs folder view resources column (#477)', () => {
  it('shows cumulative CPU/memory/disk per lab', async () => {
    render(LabsPage);

    const busy = await screen.findByTestId('lab-row-busy.json');
    expect(busy).toHaveTextContent('275%');
    expect(busy).toHaveTextContent('6.0 GB');
    expect(busy).toHaveTextContent('11.5 GB');

    const small = await screen.findByTestId('lab-row-small.json');
    expect(small).toHaveTextContent('256.0 KB');
  });

  it('renders an em-dash for labs without running nodes', async () => {
    render(LabsPage);

    const idle = await screen.findByTestId('lab-row-idle.json');
    const resources = idle.querySelector('[data-testid="lab-resources"]');
    expect(resources?.textContent?.trim()).toBe('—');
  });

  it('stays calm when the backend predates the resources field', async () => {
    render(LabsPage);

    const legacy = await screen.findByTestId('lab-row-legacy.json');
    expect(legacy).toBeTruthy();
    // Running count present but no totals: em-dash, no NaN.
    expect(legacy.querySelector('[data-testid="lab-resources"]')?.textContent).not.toContain('NaN');
  });

  it('renders the compact local-time stamp (#479)', async () => {
    render(LabsPage);

    // umtime present: YYYY-mm-dd HH:MM in the viewer's timezone.
    const busy = await screen.findByTestId('lab-row-busy.json');
    expect(busy.textContent).toMatch(/\d{4}-\d{2}-\d{2} \d{2}:\d{2}/);

    // No umtime: falls back to the server-rendered mtime string.
    const idle = await screen.findByTestId('lab-row-idle.json');
    expect(idle).toHaveTextContent('30 Nov 2026 07:00');
  });
});
