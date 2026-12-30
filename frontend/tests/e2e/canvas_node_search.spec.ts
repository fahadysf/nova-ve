// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { expect, test, type Page } from '@playwright/test';

const frontend = process.env.FRONTEND_URL ?? 'http://127.0.0.1:5173';
const lab = '/canvas-node-search.json';
const labApi = `/api/labs${lab}`;

async function openLab(page: Page) {
  const node = (id: number, name: string, left: number, top: number, status = 0) => ({
    id, name, left, top, status, type: 'qemu', template: 'vyos', image: 'vyos',
    console: 'telnet', cpu: 1, ram: 256, ethernet: 1, delay: 0,
    interfaces: [{ index: 0, name: 'eth0' }],
  });
  await page.route('**/api/**', async route => {
    const { pathname } = new URL(route.request().url());
    const ok = (data: unknown) => route.fulfill({ json: { code: 200, status: 'success', data } });
    if (pathname === '/api/auth') return ok({ username: 'admin', role: 'admin', html5: true });
    if (pathname === labApi) return ok({
      id: 'canvas-node-search', name: 'Canvas node search', path: lab, viewport_authored: true,
      viewport: { x: 0, y: 0, zoom: 0.8 },
    });
    if (pathname === `${labApi}/nodes`) return ok({
      '1': node(1, 'Local router', 175, 175),
      '2': node(2, 'Remote branch', 2300, 920, 2),
      '3': node(3, 'Remote spare', 2800, 1120),
    });
    if (pathname === `${labApi}/networks`) return ok({});
    if (pathname === `${labApi}/node-catalog`) return ok({ templates: [], paired_templates: [] });
    return ok([]);
  });
  await page.routeWebSocket('**/ws/labs/**', () => {});
  await page.goto(`${frontend}/labs${lab}`, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.svelte-flow__node[data-id="node1"]')).toBeVisible({ timeout: 15000 });
}

test.use({ viewport: { width: 1200, height: 800 } });

test('finds and centers an offscreen node without changing zoom or canvas selection', async ({ page }) => {
  await openLab(page);
  const canvas = page.getByTestId('topology-canvas');
  const remote = page.locator('.svelte-flow__node[data-id="node2"]');
  const viewport = page.locator('.svelte-flow__viewport');
  await expect(remote).not.toBeInViewport();

  await page.locator('.svelte-flow__pane').click({ position: { x: 550, y: 240 } });
  await expect(canvas).toBeFocused();
  await page.keyboard.press('Control+f');
  const input = page.getByRole('combobox', { name: 'Find a node' });
  await expect(input).toBeFocused();
  await input.fill('REMOTE');
  await expect(page.getByRole('option', { name: /Remote branch.*vyos.*Running/ })).toBeVisible();
  await expect(page.getByRole('option')).toHaveCount(2);
  await page.keyboard.press('ArrowDown');
  await expect(page.getByRole('option', { name: /Remote spare/ })).toHaveAttribute('aria-selected', 'true');
  await page.keyboard.press('ArrowUp');
  await page.keyboard.press('Enter');

  await expect(input).toHaveCount(0);
  await expect(remote).toBeInViewport();
  await expect(remote.getByTestId('custom-node-card')).toHaveAttribute('data-node-locate-pulse', 'first');
  await expect(remote).not.toHaveClass(/(^|\s)selected(\s|$)/);
  expect(await viewport.evaluate(element => new DOMMatrix(getComputedStyle(element).transform).a)).toBeCloseTo(0.8);
  await expect(canvas).toBeFocused();
});

test('Escape closes search alone and the lock keeps search from moving the viewport', async ({ page }) => {
  await openLab(page);
  const node = page.locator('.svelte-flow__node[data-id="node1"]');
  await node.evaluate(element => element.dispatchEvent(new MouseEvent('contextmenu', {
    bubbles: true, cancelable: true, button: 2, clientX: 250, clientY: 205,
  })));
  await page.getByTestId('node-menu-focus').click();
  await expect(page.getByTestId('exit-focus')).toBeVisible();

  const toolbar = page.getByRole('button', { name: 'Find a node' });
  await toolbar.click();
  const input = page.getByRole('combobox', { name: 'Find a node' });
  await expect(input).toBeFocused();
  await input.evaluate(element => element.dispatchEvent(new KeyboardEvent('keydown', {
    key: 'Escape', isComposing: true, bubbles: true, cancelable: true,
  })));
  await expect(input).toBeFocused();
  await expect(page.getByTestId('exit-focus')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.getByTestId('canvas-node-search')).toHaveCount(0);
  await expect(page.getByTestId('exit-focus')).toBeVisible();
  await expect(toolbar).toBeFocused();

  await page.getByRole('button', { name: 'lock canvas' }).click();
  await expect(toolbar).toBeDisabled();
  await page.getByTestId('topology-canvas').focus();
  await page.keyboard.press('Control+f');
  await expect(page.getByTestId('canvas-node-search')).toHaveCount(0);
});


test('keeps the search and result controls visible on a narrow light canvas', async ({ page }) => {
  await page.setViewportSize({ width: 430, height: 760 });
  await page.addInitScript(() => {
    localStorage.setItem('nova-ve.appearance', JSON.stringify({ activeThemeId: 'light', themes: [] }));
  });
  await openLab(page);
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
  await page.getByRole('button', { name: 'Find a node' }).click();
  const search = page.getByTestId('canvas-node-search');
  const input = page.getByRole('combobox', { name: 'Find a node' });
  await input.fill('remote');
  await expect(search).toBeInViewport({ ratio: 1 });
  await expect(page.getByRole('option', { name: /Remote branch/ })).toBeVisible();
  await page.getByRole('button', { name: 'Close node search' }).click();
  await expect(search).toHaveCount(0);
});

test('locating a selected node keeps it selected and restarts its flash', async ({ page }) => {
  await openLab(page);
  const canvas = page.getByTestId('topology-canvas');
  const local = page.locator('.svelte-flow__node[data-id="node1"]');
  const card = local.getByTestId('custom-node-card');
  // Establish selection through Flow's native node click handler without
  // involving pointer hover in the selection/locate assertion.
  await local.evaluate(element => element.dispatchEvent(new MouseEvent('click', {
    bubbles: true, cancelable: true, button: 0,
  })));
  await expect(local).toHaveClass(/(^|\s)selected(\s|$)/);
  await canvas.focus();

  for (const pulse of ['first', 'again']) {
    await page.keyboard.press('Control+f');
    const input = page.getByRole('combobox', { name: 'Find a node' });
    await input.fill('local');
    await input.press('Enter');
    await expect(card).toHaveAttribute('data-node-locate-pulse', pulse);
    await expect(local).toHaveClass(/(^|\s)selected(\s|$)/);
  }
});
