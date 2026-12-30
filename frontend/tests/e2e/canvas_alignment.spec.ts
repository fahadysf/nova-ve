// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { expect, test, type Page } from '@playwright/test';

const labPath = '/canvas-alignment.json';
const labApi = `/api/labs${labPath}`;
const frontend = process.env.FRONTEND_URL ?? 'http://127.0.0.1:5173';
const revision = 23;
const positions = {
  dragged: { id: 1, left: 120, top: 160 },
  sibling: { id: 2, left: 620, top: 380 },
  partner: { id: 3, left: 210, top: 225 },
};

type LayoutWrite = {
  ifMatch: string | undefined;
  body: { nodes?: Array<{ id: number; left: number; top: number }> };
};

test.use({ viewport: { width: 1440, height: 900 }, hasTouch: false });
test.describe.configure({ timeout: 45_000 });

function node(page: Page, id: number) {
  return page.locator(`.svelte-flow__node[data-id="node${id}"]`);
}

async function expectPosition(page: Page, id: number, left: number, top: number) {
  await expect(node(page, id)).toHaveCSS('transform', `matrix(1, 0, 0, 1, ${left}, ${top})`);
}

async function openLab(page: Page, zoom: number, grouped = false, alreadyAligned = false) {
  const dragged = alreadyAligned ? { ...positions.dragged, top: positions.sibling.top } : positions.dragged;
  const fixture = [dragged, positions.sibling, ...(grouped ? [positions.partner] : [])];
  const nodes = Object.fromEntries(fixture.map(position => [position.id, {
    ...position, name: `Node ${position.id}`, type: 'qemu', template: 'linux', image: 'linux',
    status: 0, console: 'telnet', cpu: 1, ram: 256, ethernet: 1, delay: 0,
    interfaces: [{ index: 0, name: 'eth0', network_id: 0 }],
  }]));
  const writes: LayoutWrite[] = [];
  let currentRevision = revision;

  // Mock writes as well as reads. An authored viewport avoids a startup
  // fit-view and lets the test move the pointer by exact screen pixels.
  await page.route('**/api/**', async route => {
    const request = route.request();
    const { pathname } = new URL(request.url());
    const ok = (data: unknown) => route.fulfill({ json: { code: 200, status: 'success', data } });
    if (pathname === '/api/auth') return ok({ username: 'admin', role: 'admin', html5: true });
    if (pathname === labApi) {
      return ok({
        id: 'canvas-alignment', name: 'Canvas alignment', path: labPath, revision: currentRevision,
        viewport_authored: true, viewport: { x: 0, y: 0, zoom },
      });
    }
    if (pathname === `${labApi}/layout` && request.method() === 'PUT') {
      const body = request.postDataJSON() as LayoutWrite['body'];
      writes.push({ ifMatch: request.headers()['if-match'], body });
      for (const { id, left, top } of body.nodes ?? []) Object.assign(nodes[id], { left, top });
      return route.fulfill({ json: { code: 200, status: 'success', revision: ++currentRevision } });
    }
    if (pathname === `${labApi}/nodes`) return ok(nodes);
    if (pathname === `${labApi}/networks`) return ok({});
    if (pathname === `${labApi}/node-catalog`) return ok({ templates: [], paired_templates: [] });
    return ok([]);
  });
  await page.routeWebSocket('**/ws/labs/**', () => {});
  await page.goto(`${frontend}/labs${labPath}`);
  await expect(node(page, 1)).toBeVisible({ timeout: 15_000 });
  await expect(page.locator('.svelte-flow__viewport')).toHaveCSS(
    'transform', `matrix(${zoom}, 0, 0, ${zoom}, 0, 0)`
  );
  return writes;
}

async function startDrag(page: Page, nodeId = positions.dragged.id) {
  const icon = node(page, nodeId).getByTestId('node-icon-container');
  await icon.hover();
  const bounds = await icon.boundingBox();
  if (!bounds) throw new Error('The dragged node has no bounds');
  const x = bounds.x + bounds.width / 2;
  const y = bounds.y + bounds.height / 2;
  await page.mouse.move(x, y);
  await page.mouse.down();
  // Flow begins measuring displacement after the mouse crosses its drag
  // threshold. Cross it with a small move before positioning the drop.
  await page.mouse.move(x, y + 4, { steps: 2 });
  await expect(node(page, nodeId)).toHaveClass(/\bdragging\b/);
  const groupTop = await node(page, positions.dragged.id).evaluate(element =>
    new DOMMatrixReadOnly(getComputedStyle(element).transform).m42
  );
  return { x, y: y + 4, groupTop };
}

async function expectOneGuardedWrite(writes: LayoutWrite[], expected: LayoutWrite['body']['nodes']) {
  await expect.poll(() => writes.length).toBe(1);
  // A second debounced write must not follow the first one.
  await new Promise(resolve => setTimeout(resolve, 650));
  expect(writes).toHaveLength(1);
  expect(writes[0].ifMatch).toBe(String(revision));
  expect(writes[0].body.nodes?.toSorted((a, b) => a.id - b.id)).toEqual(expected);
}

for (const zoom of [1, 0.5]) {
  test(`alignment is measured in screen pixels and the snapped drop is saved at zoom ${zoom}`, async ({ page }) => {
    if (zoom < 1) {
      await page.addInitScript(() => {
        localStorage.setItem('nova-ve.appearance', JSON.stringify({ activeThemeId: 'light', themes: [] }));
      });
    }
    const writes = await openLab(page, zoom);
    const { dragged, sibling } = positions;
    const guides = page.getByTestId('canvas-alignment-guides');
    const horizontalLine = guides.locator('[data-guide-axis="y"]');
    const pointer = await startDrag(page);
    const alignedY = pointer.y + (sibling.top - pointer.groupTop) * zoom;
    // Card heights stay at 72 flow units throughout the hover animation,
    // so center-to-center remains the closest tie at either zoom.
    const guideY = String(sibling.top + 36);

    await page.mouse.move(pointer.x, alignedY - 5, { steps: 10 });
    await expect(horizontalLine).toHaveAttribute('y1', guideY);
    await expectPosition(page, dragged.id, dragged.left, sibling.top);

    await page.mouse.move(pointer.x, alignedY - 8);
    await expect(horizontalLine).toHaveCount(0);
    await expectPosition(page, dragged.id, dragged.left, sibling.top - 8 / zoom);

    await page.mouse.move(pointer.x, alignedY + 5);
    await expect(horizontalLine).toHaveAttribute('y1', guideY);
    expect(writes).toEqual([]);
    await page.mouse.up();

    await expect(guides).toHaveCount(0);
    await expectPosition(page, dragged.id, dragged.left, sibling.top);
    await expectOneGuardedWrite(writes, [{ ...dragged, top: sibling.top }]);
  });
}

test('snaps selected nodes together, preserving their spacing in the saved layout', async ({ page }) => {
  const writes = await openLab(page, 1, true);
  const { dragged, sibling, partner } = positions;
  const partnerIcon = node(page, partner.id).getByTestId('node-icon-container');
  await partnerIcon.hover();
  await expect(node(page, partner.id)).toHaveCSS('width', '152px');
  await expect(page.getByTestId('topology-canvas')).not.toHaveClass(/canvas-morphing/);
  // Use Flow's click selection without moving away from the grab target.
  // This keeps the group drag fixture independent of the hover morph.
  await node(page, dragged.id).evaluate((element: HTMLElement) => element.click());
  await partnerIcon.click({ modifiers: ['ControlOrMeta'] });
  await expect(node(page, dragged.id)).toHaveClass(/\bselected\b/);
  await expect(node(page, partner.id)).toHaveClass(/\bselected\b/);
  const pointer = await startDrag(page, partner.id);
  const translatedY = sibling.top - dragged.top;

  await page.mouse.move(pointer.x, pointer.y + sibling.top - pointer.groupTop - 5, { steps: 10 });
  const guides = page.getByTestId('canvas-alignment-guides');
  await expect(guides.locator('[data-guide-axis="y"]')).toHaveAttribute('y1', String(sibling.top));
  await expectPosition(page, dragged.id, dragged.left, sibling.top);
  await expectPosition(page, partner.id, partner.left, partner.top + translatedY);
  await page.mouse.up();

  await expect(guides).toHaveCount(0);
  await expectPosition(page, sibling.id, sibling.left, sibling.top);
  await expect(node(page, dragged.id)).toHaveClass(/\bselected\b/);
  await expect(node(page, partner.id)).toHaveClass(/\bselected\b/);
  await expectOneGuardedWrite(writes, [
    { ...dragged, top: sibling.top },
    { ...partner, top: partner.top + translatedY },
  ]);
});


test('cancelling a pointer gesture removes the guide and does not save the preview', async ({ page }) => {
  const writes = await openLab(page, 1);
  const { dragged, sibling } = positions;
  const pointer = await startDrag(page);
  await page.mouse.move(pointer.x, pointer.y + sibling.top - pointer.groupTop - 5, { steps: 10 });
  const guides = page.getByTestId('canvas-alignment-guides');
  await expect(guides.locator('[data-guide-axis="y"]')).toHaveCount(1);

  await page.evaluate(() => window.dispatchEvent(new PointerEvent('pointercancel')));
  await expect(guides).toHaveCount(0);
  await page.mouse.up();
  await expectPosition(page, dragged.id, dragged.left, dragged.top);
  await new Promise(resolve => setTimeout(resolve, 650));
  expect(writes).toEqual([]);
});


test('a drop that snaps back to its saved position restores the preview without a write', async ({ page }) => {
  const writes = await openLab(page, 1, false, true);
  const pointer = await startDrag(page);
  await page.mouse.move(pointer.x, pointer.y + 3);
  await expect(page.getByTestId('canvas-alignment-guides').locator('[data-guide-axis="y"]')).toHaveCount(1);
  await page.mouse.up();
  await expectPosition(page, positions.dragged.id, positions.dragged.left, positions.sibling.top);
  await expect(page.getByTestId('canvas-alignment-guides')).toHaveCount(0);
  await new Promise(resolve => setTimeout(resolve, 650));
  expect(writes).toEqual([]);
});

test('viewport movement clears an outdated guide and restores the raw preview', async ({ page }) => {
  const writes = await openLab(page, 1);
  const { dragged, sibling } = positions;
  const pointer = await startDrag(page);
  await page.mouse.move(pointer.x, pointer.y + sibling.top - pointer.groupTop - 5, { steps: 10 });
  const guides = page.getByTestId('canvas-alignment-guides');
  await expect(guides.locator('[data-guide-axis="y"]')).toHaveCount(1);

  await page.mouse.wheel(0, 50);
  await expect(guides).toHaveCount(0);
  await expectPosition(page, dragged.id, dragged.left, sibling.top - 5);
  await page.mouse.up();

  await expect.poll(() => writes.filter(write => write.body.nodes?.length).length).toBe(1);
  expect(writes.find(write => write.body.nodes?.length)?.body.nodes).toEqual([
    { ...dragged, top: sibling.top - 5 },
  ]);
});
