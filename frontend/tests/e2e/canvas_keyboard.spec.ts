// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { expect, test, type Page } from '@playwright/test';

const labPath = '/canvas-keyboard.json';
const labApi = `/api/labs${labPath}`;
const frontend = process.env.FRONTEND_URL ?? 'http://127.0.0.1:5173';
const revision = 17;

type LayoutWrite = {
  ifMatch: string | undefined;
  body: { nodes?: Array<{ id: number; left: number; top: number }> };
};

test.use({ viewport: { width: 1440, height: 900 } });
test.describe.configure({ timeout: 45_000 });

function node(page: Page, id: number) {
  return page.locator(`.svelte-flow__node[data-id="node${id}"]`);
}

// All requests are intercepted. An authored viewport removes startup fit-view
// writes and makes the node transforms match their saved flow positions.
async function openLab(page: Page) {
  const nodes = Object.fromEntries([
    [1, 120, 165], [2, 435, 310], [3, 750, 165],
  ].map(([id, left, top]) => [id, {
    id, name: `Node ${id}`, type: 'qemu', template: 'linux', image: 'linux',
    status: 0, console: 'telnet', cpu: 1, ram: 256, ethernet: 2, delay: 0,
    left, top, interfaces: [{ index: 0, name: 'eth0' }, { index: 1, name: 'eth1' }],
  }]));
  let links = [{
    id: 'peer', from: { node_id: 1, interface_index: 0 }, to: { node_id: 3, interface_index: 0 },
    style_override: null, label: '', color: '', width: '1',
  }];
  const layoutWrites: LayoutWrite[] = [];
  const deletes: string[] = [];
  let currentRevision = revision;
  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    const ok = (data: unknown) => route.fulfill({ json: { code: 200, status: 'success', data } });
    const mutation = () => route.fulfill({ json: { code: 200, status: 'success', revision: ++currentRevision } });
    if (pathname === '/api/auth') return ok({ username: 'admin', role: 'admin', html5: true });
    if (pathname === labApi) {
      return ok({
        id: 'canvas-keyboard', name: 'Canvas keyboard', path: labPath, revision: currentRevision,
        viewport_authored: true, viewport: { x: 0, y: 0, zoom: 1 },
      });
    }
    if (pathname === `${labApi}/layout` && request.method() === 'PUT') {
      const body = request.postDataJSON() as LayoutWrite['body'];
      layoutWrites.push({ ifMatch: request.headers()['if-match'], body });
      for (const { id, left, top } of body.nodes ?? []) Object.assign(nodes[id], { left, top });
      return mutation();
    }
    if (request.method() === 'DELETE') {
      const target = pathname.slice(labApi.length);
      deletes.push(target);
      if (target.startsWith('/nodes/')) {
        const id = Number(target.slice('/nodes/'.length));
        delete nodes[id];
        links = links.filter(link => link.from.node_id !== id && link.to.node_id !== id);
      } else if (target.startsWith('/links/')) {
        const id = decodeURIComponent(target.slice('/links/'.length));
        links = links.filter(link => link.id !== id);
      }
      return mutation();
    }
    if (pathname === `${labApi}/nodes`) return ok(nodes);
    if (pathname === `${labApi}/networks`) return ok({});
    if (pathname === `${labApi}/links`) return ok(links);
    if (pathname === `${labApi}/node-catalog`) return ok({ templates: [], paired_templates: [] });
    return ok([]);
  });
  await page.routeWebSocket('**/ws/labs/**', () => {});
  await page.goto(`${frontend}/labs${labPath}`);
  await expect(node(page, 1)).toBeVisible({ timeout: 15_000 });
  return { layoutWrites, deletes };
}

async function selectTwoNodes(page: Page) {
  await node(page, 1).getByTestId('node-icon-container').click();
  await node(page, 2).getByTestId('node-icon-container').click({ modifiers: ['ControlOrMeta'] });
  await expect(node(page, 1)).toHaveClass(/\bselected\b/);
  await expect(node(page, 2)).toHaveClass(/\bselected\b/);
}

test('nudges both selected nodes and writes their final positions in one revision-guarded PUT', async ({ page }) => {
  const { layoutWrites } = await openLab(page);
  await selectTwoNodes(page);
  await page.getByTestId('topology-canvas').focus();

  await page.keyboard.press('ArrowRight');
  await page.keyboard.press('Shift+ArrowDown');

  await expect(node(page, 1)).toHaveCSS('transform', 'matrix(1, 0, 0, 1, 140, 170)');
  await expect(node(page, 2)).toHaveCSS('transform', 'matrix(1, 0, 0, 1, 455, 315)');
  await expect(node(page, 3)).toHaveCSS('transform', 'matrix(1, 0, 0, 1, 750, 165)');
  await expect.poll(() => layoutWrites.length).toBe(1);
  // Wait past the layout debouncer to also rule out a second queued write.
  await page.waitForTimeout(650);
  expect(layoutWrites).toEqual([{
    ifMatch: String(revision),
    body: { nodes: [{ id: 1, left: 140, top: 170 }, { id: 2, left: 455, top: 315 }] },
  }]);
});

test('leaves editing keys local and confirms a selected group before deleting nodes', async ({ page }) => {
  const { deletes } = await openLab(page);
  await selectTwoNodes(page);
  const canvas = page.getByTestId('topology-canvas');
  // Focus a descendant of an editable element, as text widgets commonly do.
  await canvas.evaluate(element => {
    const editor = document.createElement('div');
    editor.setAttribute('contenteditable', 'true');
    const child = document.createElement('span');
    child.tabIndex = 0;
    child.textContent = 'A locally edited value';
    editor.append(child);
    element.append(editor);
    child.focus();
  });
  const confirm = page.getByTestId('node-delete-confirm-dialog');
  await page.keyboard.press('ArrowRight');
  await page.keyboard.press('Delete');
  await page.keyboard.press('Backspace');
  await expect(confirm).toHaveCount(0);
  await expect(node(page, 1)).toHaveCSS('transform', 'matrix(1, 0, 0, 1, 120, 165)');
  expect(deletes).toEqual([]);

  await canvas.focus();
  await page.keyboard.press('Delete');
  await expect(confirm).toBeVisible();
  await expect(page.getByTestId('node-delete-confirm-items').locator('li')).toHaveText(['Node 1', 'Node 2']);
  expect(deletes).toEqual([]);
  await page.getByTestId('node-delete-confirm-confirm').click();
  await expect.poll(() => deletes).toEqual(['/nodes/1', '/nodes/2']);
  await expect(node(page, 1)).toHaveCount(0);
  await expect(node(page, 2)).toHaveCount(0);
  await expect(node(page, 3)).toBeVisible();
});

test('Backspace confirms deleting the selected link without deleting either endpoint', async ({ page }) => {
  const { deletes } = await openLab(page);
  const edge = page.locator('.svelte-flow__edge[data-id="link:peer"]');
  const hitbox = edge.locator('path.nv-link-edge-hitbox');
  const point = await hitbox.evaluate((element: SVGPathElement) => {
    const midpoint = element.getPointAtLength(element.getTotalLength() / 2);
    const matrix = element.getScreenCTM();
    if (!matrix) throw new Error('The link is missing its screen transform');
    const { x, y } = midpoint.matrixTransform(matrix);
    return { x, y };
  });
  await page.mouse.click(point.x, point.y);
  await expect(edge).toHaveClass(/\bselected\b/);

  await page.keyboard.press('Backspace');
  await expect(page.getByTestId('link-delete-confirm-dialog')).toBeVisible();
  expect(deletes).toEqual([]);
  await page.getByTestId('link-delete-confirm-confirm').click();
  await expect.poll(() => deletes).toEqual(['/links/peer']);
  await expect(edge).toHaveCount(0);
  await expect(node(page, 1)).toBeVisible();
  await expect(node(page, 3)).toBeVisible();
});

test('Escape dismisses a context menu before clearing the canvas selection', async ({ page }) => {
  await openLab(page);
  const card = node(page, 1);
  await card.getByTestId('node-icon-container').click();
  await expect(card).toHaveClass(/\bselected\b/);
  await card.getByTestId('node-icon-container').click({ button: 'right' });
  const menu = page.getByRole('menu').filter({ hasText: 'Node actions' });
  await expect(menu).toBeVisible();

  await page.keyboard.press('Escape');
  await expect(menu).toHaveCount(0);
  await expect(card).toHaveClass(/\bselected\b/);
  await page.keyboard.press('Escape');
  await expect(card).not.toHaveClass(/\bselected\b/);
});

test('Escape cancels an active port drag without opening link confirmation', async ({ page }) => {
  await openLab(page);
  const first = node(page, 1);
  const source = first.getByTestId('port-new-connection-handle');
  const preview = page.getByTestId('topology-canvas').locator('path[stroke-dasharray="6 4"][stroke-width="2"]');
  await first.getByTestId('node-icon-container').hover();
  await expect(preview).toHaveCount(0);
  const box = await source.boundingBox();
  if (!box) throw new Error('The source port is missing');
  const x = box.x + box.width / 2;
  const y = box.y + box.height / 2;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x + 35, y + 30, { steps: 4 });
  await expect(preview).toBeVisible();

  await page.keyboard.press('Escape');
  await expect(preview).toHaveCount(0);
  await page.mouse.up();
  await expect(page.getByTestId('link-confirm-modal')).toHaveCount(0);
});

test('Delete confirms the keyboard-focused link even before it is selected', async ({ page }) => {
  const { deletes } = await openLab(page);
  const link = page.locator('[data-link-edge-focus]').first();
  await expect(link).toBeAttached();
  await expect(page.locator('.svelte-flow__edge.selected')).toHaveCount(0);
  await link.focus();
  await page.keyboard.press('Delete');
  await expect(page.getByTestId('link-delete-confirm-dialog')).toBeVisible();
  expect(deletes).toEqual([]);
});


test('a held arrow waits for release even if the first repeat is slower than the write debounce', async ({ page }) => {
  const { layoutWrites } = await openLab(page);
  await selectTwoNodes(page);
  await page.getByTestId('topology-canvas').focus();

  await page.keyboard.down('ArrowRight');
  await page.waitForTimeout(650);
  expect(layoutWrites).toEqual([]);
  await page.keyboard.down('ArrowRight');
  await page.keyboard.up('ArrowRight');

  await expect.poll(() => layoutWrites.length).toBe(1);
  expect(layoutWrites).toEqual([{
    ifMatch: String(revision),
    body: { nodes: [{ id: 1, left: 160, top: 165 }, { id: 2, left: 475, top: 310 }] },
  }]);
});

test('Tab and Shift+Tab stay inside deletion confirmation until Escape closes it', async ({ page }) => {
  const { deletes } = await openLab(page);
  await selectTwoNodes(page);
  await page.keyboard.press('Delete');
  const cancel = page.getByTestId('node-delete-confirm-cancel');
  const confirm = page.getByTestId('node-delete-confirm-confirm');
  await expect(cancel).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(confirm).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(cancel).toBeFocused();
  await page.keyboard.press('Shift+Tab');
  await expect(confirm).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(page.getByTestId('node-delete-confirm-dialog')).toHaveCount(0);
  expect(deletes).toEqual([]);
});
