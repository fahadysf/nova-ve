// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { expect, test, type Page } from '@playwright/test';

const labPath = '/canvas-selection.json';
const otherLabPath = '/canvas-selection-other.json';
const frontend = process.env.FRONTEND_URL ?? 'http://127.0.0.1:5173';
const clipboardKey = 'canvas-selection-test-clipboard';

type FixtureOptions = { failStartOf?: number; holdDelete?: Promise<void> };

test.use({ viewport: { width: 1440, height: 900 }, hasTouch: false });
test.describe.configure({ timeout: 45_000 });

function node(page: Page, id: number) {
  return page.locator(`.svelte-flow__node[data-id="node${id}"]`);
}

function selectionActions(page: Page) {
  return page.getByTestId('canvas-selection-actions');
}

function makeLab() {
  const nodes = Object.fromEntries([
    [1, 120, 175], [2, 310, 315], [3, 770, 210], [4, 1080, 175],
  ].map(([id, left, top]) => [id, {
    id, name: `Node ${id}`, type: 'qemu', template: 'linux', image: 'linux',
    status: id === 3 ? 2 : 0, console: 'telnet', cpu: 2, ram: 512, ethernet: 2, delay: 0,
    left, top, icon: 'Router.png',
    interfaces: [
      { index: 0, name: 'eth0', network_id: 0 },
      { index: 1, name: 'eth1', network_id: 0 },
    ],
    extras: id === 1 ? { disk_bus: 'virtio', uuid: 'original-uuid', has_vnc_password: true } : {},
  }]));
  const links = [{
    id: 'peer', from: { node_id: 1, interface_index: 0 }, to: { node_id: 2, interface_index: 0 },
    style_override: null, label: '', color: '', width: '1',
  }];
  return { nodes, links, revision: 7 };
}

async function openLab(page: Page, options: FixtureOptions = {}) {
  const labs = new Map([
    [labPath, { ...makeLab(), id: 'selection-original', name: 'Canvas selection' }],
    [otherLabPath, { ...makeLab(), id: 'selection-other', name: 'Other canvas selection' }],
  ]);
  const requests = {
    starts: [] as number[],
    deletes: [] as number[],
    creates: [] as Array<Record<string, unknown>>,
    linkWrites: [] as string[],
  };

  // All API and WebSocket activity is mocked. Every test starts with an
  // authored identity viewport so opening a lab doesn't trigger fit-view.
  await page.route('**/api/**', async route => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    const ok = (data: unknown) => route.fulfill({ json: { code: 200, status: 'success', data } });
    if (pathname === '/api/auth') return ok({ username: 'admin', role: 'admin', html5: true });
    const labKey = [...labs.keys()].find(path => pathname === `/api/labs${path}` || pathname.startsWith(`/api/labs${path}/`));
    const lab = labKey && labs.get(labKey);
    if (!lab || !labKey) return ok([]);
    const action = pathname.slice(`/api/labs${labKey}`.length);
    const method = request.method();
    const changed = (data: unknown) => route.fulfill({
      json: { code: 200, status: 'success', data, revision: ++lab.revision },
    });

    if (!action) return ok({
      id: lab.id, name: lab.name, path: labKey, revision: lab.revision,
      viewport_authored: true, viewport: { x: 0, y: 0, zoom: 1 },
    });
    if (action === '/nodes' && method === 'POST') {
      const body = request.postDataJSON() as Record<string, unknown>;
      requests.creates.push(body);
      const id = 100 + requests.creates.length;
      const created = {
        ...body, id, status: 0,
        interfaces: Array.from({ length: Number(body.ethernet) }, (_, index) => ({
          index, name: `eth${index}`, network_id: 0,
        })),
      } as (typeof lab.nodes)[number];
      lab.nodes[id] = created;
      return changed(created);
    }
    if (action === '/nodes') return ok(lab.nodes);
    if (action === '/links' && method !== 'GET') requests.linkWrites.push(method);
    if (action === '/links') return ok(lab.links);
    if (action === '/networks') return ok({});
    if (action === '/node-catalog') return ok({ templates: [], paired_templates: [] });
    if (action === '/layout' && method === 'PUT') return changed({});

    const start = action.match(/^\/nodes\/(\d+)\/start$/);
    if (start) {
      const id = Number(start[1]);
      requests.starts.push(id);
      if (options.failStartOf === id) {
        return route.fulfill({ status: 400, json: { code: 400, message: 'The device did not start.' } });
      }
      lab.nodes[id].status = 2;
      return ok({});
    }

    const singleNode = action.match(/^\/nodes\/(\d+)$/);
    if (singleNode) {
      const id = Number(singleNode[1]);
      if (method !== 'DELETE') return ok(lab.nodes[id]);
      requests.deletes.push(id);
      await options.holdDelete;
      delete lab.nodes[id];
      lab.links = lab.links.filter(link => link.from.node_id !== id && link.to.node_id !== id);
      return changed({});
    }
    return ok([]);
  });

  await page.routeWebSocket('**/ws/labs/**', () => {});
  await page.goto(`${frontend}/labs${labPath}`);
  await expect(node(page, 1)).toBeVisible({ timeout: 15_000 });
  return requests;
}

async function selectNodes(page: Page, ids: number[]) {
  for (const [index, id] of ids.entries()) {
    await node(page, id).getByTestId('custom-node-card').click(
      index ? { modifiers: ['ControlOrMeta'] } : undefined
    );
  }
  await expect(selectionActions(page)).toContainText(`${ids.length} selected`);
  for (const id of ids) await expect(node(page, id)).toHaveClass(/\bselected\b/);
}

async function pasteShortcut(page: Page) {
  await page.getByTestId('topology-canvas').focus();
  const mac = await page.evaluate(() => navigator.platform.toLowerCase().includes('mac'));
  await page.keyboard.press(mac ? 'Meta+v' : 'Control+v');
}

test('copies only selected nodes, creates fresh nodes on paste, and refuses another lab', async ({ page }) => {
  await page.addInitScript(key => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        async writeText(text: string) { sessionStorage.setItem(key, text); },
        async readText() { return sessionStorage.getItem(key) ?? ''; },
      },
    });
  }, clipboardKey);
  const requests = await openLab(page);
  await selectNodes(page, [1, 2]);
  await selectionActions(page).getByRole('button', { name: 'Copy selected nodes' }).click();
  await expect(page.getByText('Copied 2 nodes.', { exact: true })).toBeVisible();
  const copied = await page.evaluate(key => JSON.parse(sessionStorage.getItem(key) ?? '{}'), clipboardKey);
  expect(copied.nodes.map(({ name }: { name: string }) => name)).toEqual(['Node 1', 'Node 2']);

  await pasteShortcut(page);
  await expect(page.getByText('Pasted 2 nodes.', { exact: true })).toBeVisible();
  expect(requests.creates.map(({ name }) => name)).toEqual(['Node 1 (copy)', 'Node 2 (copy)']);
  const [first, second] = requests.creates;
  expect(first).toMatchObject({ template: 'linux', image: 'linux', ram: 512, ethernet: 2, console: 'telnet' });
  expect(first.extras).toEqual({ disk_bus: 'virtio' });
  expect(Number(second.left) - Number(first.left)).toBe(190);
  expect(Number(second.top) - Number(first.top)).toBe(140);
  for (const payload of requests.creates) {
    expect(payload).not.toHaveProperty('id');
    expect(payload).not.toHaveProperty('status');
    expect(payload).not.toHaveProperty('interfaces');
    expect(payload).not.toHaveProperty('links');
  }
  expect(requests.linkWrites).toEqual([]);
  await expect(node(page, 101)).toBeVisible();
  await expect(node(page, 102)).toBeVisible();

  await page.goto(`${frontend}/labs${otherLabPath}`);
  await expect(page.getByRole('heading', { name: 'Other canvas selection' })).toBeVisible();
  await expect(node(page, 1)).toBeVisible();
  await pasteShortcut(page);
  await expect(page.getByText('The clipboard does not contain copied nodes from this lab.', { exact: true })).toBeVisible();
  expect(requests.creates).toHaveLength(2);
});

test('copies and pastes with native clipboard events when the async API is unavailable', async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: undefined });
  });
  const requests = await openLab(page);
  await selectNodes(page, [1, 2]);
  await selectionActions(page).getByRole('button', { name: 'Copy selected nodes' }).click();
  await expect(page.getByText('Copied 2 nodes.', { exact: true })).toBeVisible();
  await pasteShortcut(page);
  await expect(page.getByText('Pasted 2 nodes.', { exact: true })).toBeVisible();
  expect(requests.creates.map(({ name }) => name)).toEqual(['Node 1 (copy)', 'Node 2 (copy)']);

  // Text fields inside the canvas keep their own native paste behavior.
  await page.getByRole('button', { name: 'Find a node' }).click();
  const search = page.getByRole('combobox', { name: 'Find a node' });
  await expect(search).toBeFocused();
  const mac = await page.evaluate(() => navigator.platform.toLowerCase().includes('mac'));
  await page.keyboard.press(mac ? 'Meta+v' : 'Control+v');
  await expect(search).toHaveValue(/nova-ve\.canvas-nodes/);
  expect(requests.creates).toHaveLength(2);
});

test('rechecks the lock after a pending clipboard read', async ({ page }) => {
  await page.addInitScript(key => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        async writeText(text: string) { sessionStorage.setItem(key, text); },
        readText() {
          document.documentElement.setAttribute('data-clipboard-reading', '');
          return new Promise<string>(resolve => {
            document.addEventListener('release-test-clipboard', () => {
              resolve(sessionStorage.getItem(key) ?? '');
            }, { once: true });
          });
        },
      },
    });
  }, clipboardKey);
  const requests = await openLab(page);
  await selectNodes(page, [1, 2]);
  await selectionActions(page).getByRole('button', { name: 'Copy selected nodes' }).click();
  await expect(page.getByText('Copied 2 nodes.', { exact: true })).toBeVisible();
  await pasteShortcut(page);
  await expect(page.locator('html')).toHaveAttribute('data-clipboard-reading', '');
  await page.getByRole('button', { name: 'lock canvas', exact: true }).click();
  await page.evaluate(() => document.dispatchEvent(new Event('release-test-clipboard')));
  await page.getByRole('button', { name: 'unlock canvas', exact: true }).click();
  expect(requests.creates).toEqual([]);
});

test('keeps the minimap controls reachable with a selection at phone width', async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem('nova-ve.appearance', JSON.stringify({ activeThemeId: 'light', themes: [] }));
  });
  await openLab(page);
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
  await selectNodes(page, [1, 2]);
  await page.setViewportSize({ width: 320, height: 720 });
  const minimap = page.getByTestId('minimap-toggle');
  await minimap.click();
  const frame = page.getByTestId('minimap-frame');
  await expect(frame).toBeVisible();
  const minimapVisual = frame.locator('svg').first();
  expect(await minimapVisual.evaluate(svg => {
    const box = svg.getBoundingClientRect();
    const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
    return svg.contains(hit);
  })).toBe(true);
  await page.getByTestId('minimap-minimize').click();
  await expect(minimap).toBeVisible();
  await expect(selectionActions(page)).toContainText('2 selected');
});

test('selection controls receive pointer input instead of the canvas pan handler', async ({ page }) => {
  await openLab(page);
  await selectNodes(page, [1]);
  await page.evaluate(() => {
    const flow = document.querySelector('.svelte-flow');
    if (!flow) throw new Error('The canvas is missing');
    flow.addEventListener('pointerdown', event => {
      if ((event.target as Element).closest('[data-testid="canvas-selection-actions"]')) {
        document.documentElement.dataset.selectionPanelPointerDown = 'received';
      }
    });
  });

  const start = selectionActions(page).getByRole('button', { name: 'Start selected nodes' });
  expect(await start.evaluate(button => {
    const bounds = button.getBoundingClientRect();
    return {
      cursor: getComputedStyle(button).cursor,
      hit: button.contains(document.elementFromPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2)),
      panelZIndex: Number(getComputedStyle(button.closest('.svelte-flow__panel') as HTMLElement).zIndex),
      groupZIndex: Number(getComputedStyle(button.parentElement as HTMLElement).zIndex),
    };
  })).toEqual({ cursor: 'pointer', hit: true, panelZIndex: 60, groupZIndex: 60 });

  await start.click();
  await expect(page.getByTestId('selection-lifecycle-confirm-dialog')).toBeVisible();
  expect(await page.locator('html').getAttribute('data-selection-panel-pointer-down')).toBeNull();
});

test('confirms only eligible selected nodes and reports a partial start failure', async ({ page }) => {
  const { starts } = await openLab(page, { failStartOf: 2 });
  await selectNodes(page, [1, 2, 3]);
  await selectionActions(page).getByRole('button', { name: 'Start selected nodes' }).click();
  const confirmation = page.getByTestId('selection-lifecycle-confirm-dialog');
  await expect(confirmation).toBeVisible();
  await expect(confirmation.locator('li')).toHaveText(['Node 1', 'Node 2']);
  expect(starts).toEqual([]);

  await page.getByTestId('selection-lifecycle-confirm-confirm').click();
  const failures = page.getByTestId('lab-node-action-failures');
  await expect(failures).toContainText('Node 2');
  await expect(failures).not.toContainText('Node 1');
  await expect(failures).toContainText('The device did not start.');
  expect(starts).toEqual([1, 2]);
  await expect(node(page, 1).getByTestId('node-lifecycle-button')).toHaveAccessibleName('Stop Node 1');
  await expect(node(page, 4).getByTestId('node-lifecycle-button')).toHaveAccessibleName('Start Node 4');
});

test('shows group deletion progress and can stop before deleting the next node', async ({ page }) => {
  let releaseDelete!: () => void;
  const holdDelete = new Promise<void>(resolve => { releaseDelete = resolve; });
  const { deletes } = await openLab(page, { holdDelete });
  try {
    await selectNodes(page, [1, 2]);
    await selectionActions(page).getByRole('button', { name: 'Delete selected nodes' }).click();
    const confirmation = page.getByTestId('node-delete-confirm-dialog');
    await expect(confirmation.locator('li')).toHaveText(['Node 1', 'Node 2']);
    expect(deletes).toEqual([]);

    await page.getByTestId('node-delete-confirm-confirm').click();
    await expect.poll(() => deletes).toEqual([1]);
    await expect(confirmation.getByRole('status')).toContainText(/0.*2/);
    await confirmation.getByRole('button', { name: 'Stop remaining' }).click();
    releaseDelete();

    await expect(node(page, 1)).toHaveCount(0);
    await expect(node(page, 2)).toBeVisible();
    await expect(confirmation).toContainText('Node 2');
    await confirmation.getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(confirmation).toHaveCount(0);
    expect(deletes).toEqual([1]);
  } finally {
    releaseDelete();
  }
});

test('zooms to the selected nodes while the distant unselected node leaves the viewport', async ({ page }) => {
  await openLab(page);
  await selectNodes(page, [1, 2]);
  await selectionActions(page).getByRole('button', { name: 'Zoom to selection' }).click();
  await expect.poll(() => page.locator('.svelte-flow__viewport').evaluate(element =>
    new DOMMatrixReadOnly(getComputedStyle(element).transform).a
  )).toBeGreaterThan(1);

  const canvasBounds = await page.getByTestId('topology-canvas').boundingBox();
  if (!canvasBounds) throw new Error('The canvas bounds are missing');
  const canvasRight = canvasBounds.x + canvasBounds.width;
  for (const id of [1, 2]) {
    const box = await node(page, id).boundingBox();
    if (!box) throw new Error(`The selected node ${id} has no bounds`);
    expect(box.x).toBeGreaterThanOrEqual(canvasBounds.x);
    expect(box.x + box.width).toBeLessThanOrEqual(canvasRight);
  }
  const distant = await node(page, 4).boundingBox();
  if (!distant) throw new Error('The unselected node has no bounds');
  expect(distant.x).toBeGreaterThan(canvasRight);
});
