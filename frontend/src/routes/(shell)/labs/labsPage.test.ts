// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// #682 — narrow-viewport regression guards for the Labs browser. jsdom has
// no layout engine, so these assert the responsive class contract that
// keeps the list reachable at ~390px: stacked folder tree, single-column
// rows with always-visible actions, secondary columns deferred to xl.
import { render, screen, within } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import LabsPage from './+page.svelte';
import { authStore } from '$lib/stores/auth';

const apiGetDataMock = vi.fn();

vi.mock('$lib/api', () => ({
  apiGetData: (...args: unknown[]) => apiGetDataMock(...args),
  apiRequest: vi.fn(async () => ({ data: null })),
  moveLab: vi.fn(async () => {}),
  ApiError: class ApiError extends Error {}
}));

beforeEach(() => {
  apiGetDataMock.mockResolvedValue({
    folders: [{ name: 'Team', path: '/Team', owner: 'alice', mtime: '' }],
    labs: [{ file: 'demo.json', path: '/demo.json', owner: 'alice', mtime: '' }]
  });
  authStore.setUser({ username: 'alice', role: 'admin' });
});

describe('Labs browser narrow layout (#682)', () => {
  it('stacks the folder tree above the list below lg', async () => {
    render(LabsPage);
    const row = await screen.findByTestId('lab-row-demo.json');

    const tree = screen.getByRole('tree', { name: 'Folders' });
    expect(tree.className).toContain('max-h-52');
    expect(tree.className).toContain('lg:max-h-none');
    expect(tree.className).toContain('lg:border-r');

    const layout = tree.parentElement;
    expect(layout?.className).toContain('grid-cols-1');
    expect(layout?.className).toContain('lg:grid-cols-[16rem_1fr]');
    expect(row.className).toContain('grid-cols-[minmax(0,1fr)]');
    expect(row.className).toContain('xl:grid-cols-[minmax(0,1fr)_8rem_7rem_6.5rem_15rem]');
  });

  it('keeps lab actions visible (not hover-only) below xl', async () => {
    render(LabsPage);
    const row = await screen.findByTestId('lab-row-demo.json');

    for (const label of ['Open', 'Move…', 'Delete']) {
      const button = within(row).getByRole('button', { name: label });
      const actions = button.parentElement;
      expect(actions?.className).toContain('opacity-100');
      expect(actions?.className).toContain('xl:opacity-0');
      expect(actions?.className).not.toMatch(/(^|\s)opacity-0(\s|$)/);
    }
  });

  it('defers the Owner column to xl', async () => {
    render(LabsPage);
    const row = await screen.findByTestId('lab-row-demo.json');

    const ownerCell = within(row).getByText('alice');
    expect(ownerCell?.className).toContain('hidden');
    expect(ownerCell?.className).toContain('xl:block');
  });
});
