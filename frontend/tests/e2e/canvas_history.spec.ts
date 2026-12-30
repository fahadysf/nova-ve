// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { expect, test, type Locator, type Page, type WebSocketRoute } from '@playwright/test';

const frontend = process.env.FRONTEND_URL ?? '';
const labPath = '/canvas-history.json';
const labApi = `/api/labs${labPath}`;
const labId = 'canvas-history';
const startingRevision = 21;

type Position = { left: number; top: number };
type Positioned = Position & { id: number };
type Appearance = {
  label: string | null;
  color: string | null;
  style_override: 'straight' | 'orthogonal' | 'bezier' | null;
};
type AppearanceChange = Partial<Appearance> & { link_id: string };
type HistoryWrite = {
  action: 'layout' | 'node' | 'appearance';
  revision: number;
  labId: string | undefined;
  strict?: boolean;
  body: Record<string, unknown>;
};

const startingPosition = { left: 110, top: 150 };
const startingNetworkPosition = { left: 485, top: 150 };
const undo = (page: Page) => page.getByTestId('canvas-undo');
const redo = (page: Page) => page.getByTestId('canvas-redo');
const canvas = (page: Page) => page.getByTestId('topology-canvas');
const node = (page: Page, id = 1) => page.locator(`.svelte-flow__node[data-id="node${id}"]`);

test.use({ viewport: { width: 1440, height: 900 }, hasTouch: false });
test.describe.configure({ timeout: 45_000 });

async function openLab(page: Page) {
  const nodes = {
    '1': { id: 1, name: 'Branch router', status: 0, ...startingPosition },
    '2': { id: 2, name: 'Core router', status: 0, left: 610, top: 340 },
  };
  const links = [
    { id: 'bridge-a', from: { node_id: 1, interface_index: 0 }, to: { network_id: 11 },
      style_override: null, color: '', label: 'Transit', width: '1' },
    { id: 'bridge-b', from: { node_id: 2, interface_index: 0 }, to: { network_id: 11 },
      style_override: 'bezier', color: '', label: 'Transit', width: '1' },
  ] satisfies (Appearance & { id: string; from: object; to: object; width: string })[];
  const networks = {
    '11': { id: 11, name: 'Implicit bridge', type: 'linux_bridge', implicit: true, visibility: false, left: 0, top: 0 },
    '12': { id: 12, name: 'Visible bridge', type: 'linux_bridge', implicit: false, visibility: true, ...startingNetworkPosition },
  };
  const writes: HistoryWrite[] = [];
  let activeLabId = labId;
  let revision = startingRevision;
  let ws: WebSocketRoute | undefined;
  let holdLayoutResponse: 'snapshot' | 'silent' | null = null;
  let releaseLayoutResponse: (() => void) | undefined;

  function publishSnapshot() {
    if (!ws) throw new Error('The canvas WebSocket is missing');
    ws.send(JSON.stringify({ type: 'topology_updated', payload: { revision } }));
  }

  await page.routeWebSocket('**/ws/labs/**', route => { ws = route; });
  await page.route('**/api/**', async route => {
    const request = route.request();
    const { pathname, searchParams } = new URL(request.url());
    const ok = (data: unknown, extra = {}) => route.fulfill({
      json: { code: 200, status: 'success', data, ...extra },
    });
    const stale = () => route.fulfill({
      status: 412,
      json: { code: 412, status: 'fail', revision, message: 'Lab changed elsewhere.', reason: 'stale_revision' },
    });

    if (pathname === '/api/auth') return ok({ username: 'admin', role: 'admin', html5: true });
    if (pathname === labApi) return ok({
      id: activeLabId, name: 'Canvas history', path: labPath, revision,
      viewport_authored: true, viewport: { x: 0, y: 0, zoom: 1 },
    });
    if (pathname === `${labApi}/nodes`) return ok(Object.fromEntries(
      Object.values(nodes).map(entry => [entry.id, {
        ...entry, type: 'qemu', template: 'linux', image: 'linux',
        console: 'telnet', cpu: 1, ram: 256, ethernet: 1, delay: 0,
        interfaces: [{ index: 0, name: 'eth0', network_id: 11 }], extras: {},
      }])
    ));
    if (pathname === `${labApi}/networks`) return ok(networks);
    if (pathname === `${labApi}/links`) return ok(links);
    if (pathname === `${labApi}/node-catalog`) return ok({
      templates: [{
        key: 'linux', type: 'qemu', name: 'Linux', description: '',
        defaults: {
          type: 'qemu', template: 'linux', image: 'linux', console_type: 'telnet',
          cpu: 1, ram: 256, ethernet: 1, delay: 0, icon: '', icon_type: '', cpulimit: 0,
        },
        images: [{ image: 'linux' }], icon_options: [],
      }],
      paired_templates: [],
    });

    const headers = request.headers();
    if (pathname === `${labApi}/layout` && request.method() === 'PUT') {
      const body = request.postDataJSON() as { nodes?: Positioned[]; networks?: Positioned[] };
      writes.push({
        action: 'layout', revision: Number(headers['if-match']), labId: headers['x-nova-lab-id'],
        strict: searchParams.get('strict_positions') === 'true', body,
      });
      if (Number(headers['if-match']) !== revision || headers['x-nova-lab-id'] !== activeLabId) return stale();

      const positions = [];
      for (const kind of ['node', 'network'] as const) {
        const items: Record<string, Partial<Position>> = kind === 'node' ? nodes : networks;
        for (const { id, left, top } of body[kind === 'node' ? 'nodes' : 'networks'] ?? []) {
          const item = items[String(id)];
          const before = { left: item.left ?? 0, top: item.top ?? 0 };
          Object.assign(item, { left, top });
          if (left !== before.left || top !== before.top) {
            positions.push({ kind, id, before, after: { left, top } });
          }
        }
      }
      const committed = ++revision;
      if (holdLayoutResponse) {
        const mode = holdLayoutResponse;
        holdLayoutResponse = null;
        const released = new Promise<void>(resolve => { releaseLayoutResponse = resolve; });
        if (mode === 'snapshot') {
          // The second card makes adoption of the snapshot visible while
          // the layout PUT still awaits its response.
          nodes['2'].status = 2;
          publishSnapshot();
        }
        await released;
      }
      return ok({ positions }, { revision: committed });
    }
    if (pathname === `${labApi}/nodes/1` && request.method() === 'PUT') {
      const body = request.postDataJSON() as { name: string; ram?: number };
      writes.push({ action: 'node', revision: Number(headers['if-match']), labId: headers['x-nova-lab-id'], body });
      if (Number(headers['if-match']) !== revision || headers['x-nova-lab-id'] !== activeLabId) return stale();

      const before = nodes['1'].name;
      nodes['1'].name = body.name;
      return ok({
        ...nodes['1'], type: 'qemu', template: 'linux', image: 'linux', status: 0,
        console: 'telnet', cpu: 1, ram: body.ram ?? 256, ethernet: 1, delay: 0,
        interfaces: [{ index: 0, name: 'eth0', network_id: 11 }], extras: {},
      }, { revision: ++revision, rename: { before, after: body.name } });
    }
    if (pathname === `${labApi}/edits` && request.method() === 'POST') {
      const body = request.postDataJSON() as {
        expected_revision: number;
        expected_lab_id: string;
        link_appearance: AppearanceChange[];
      };
      writes.push({ action: 'appearance', revision: body.expected_revision, labId: body.expected_lab_id, body });
      if (body.expected_revision !== revision || body.expected_lab_id !== activeLabId) return stale();

      const diff = body.link_appearance.flatMap(change => {
        const link = links.find(link => link.id === change.link_id);
        if (!link) throw new Error('The link target is missing');
        return (['style_override', 'label', 'color'] as const).flatMap(field => {
          const after = change[field];
          const before = link[field];
          if (after === undefined || before === after) return [];
          Object.assign(link, { [field]: after });
          return [{ link_id: link.id, field, before, after }];
        });
      });
      return ok({ revision: diff.length ? ++revision : revision, diff: { link_appearance: diff } });
    }
    return ok([]);
  });
  await page.goto(`${frontend}/labs${labPath}`, { waitUntil: 'domcontentloaded' });
  await expect(node(page)).toBeVisible({ timeout: 15_000 });
  await expect.poll(() => !!ws).toBe(true);

  return {
    nodes, networks, links, writes,
    holdNextLayout(mode: 'snapshot' | 'silent' = 'silent') { holdLayoutResponse = mode; },
    finishLayoutResponse() {
      const release = releaseLayoutResponse;
      releaseLayoutResponse = undefined;
      release?.();
    },
    replaceLab(position: Position) {
      // Keep the revision, path, and target node ID identical. Only the
      // durable lab identity distinguishes the replacement from the original.
      activeLabId = 'replacement-canvas-history';
      Object.assign(nodes['1'], { ...position, name: 'Replacement router' });
      publishSnapshot();
    },
    changePositionElsewhere(position: Position, notify: boolean) {
      ++revision;
      Object.assign(nodes['1'], position);
      if (notify) publishSnapshot();
    },
  };
}

async function dragCard(page: Page, wrapper: Locator, handle: Locator) {
  await handle.hover();
  const bounds = await handle.boundingBox();
  if (!bounds) throw new Error('The node icon is missing');
  const x = bounds.x + bounds.width / 2;
  const y = bounds.y + bounds.height / 2;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x, y + 4, { steps: 2 });
  await expect(wrapper).toHaveClass(/\bdragging\b/);
  await page.mouse.move(x + 113, y + 69, { steps: 8 });
  await page.mouse.up();
}

async function moveNode(page: Page) {
  const target = node(page);
  await dragCard(page, target, target.getByTestId('node-icon-container'));
  await expect(undo(page)).toHaveAccessibleName('Undo move node');
  await expect(undo(page)).toBeEnabled();
}

async function expectPosition(target: Locator, { left, top }: Position) {
  await expect(target).toHaveCSS('transform', `matrix(1, 0, 0, 1, ${left}, ${top})`);
}

async function renderedPosition(target: Locator): Promise<Position> {
  return target.evaluate(element => {
    const matrix = new DOMMatrixReadOnly(getComputedStyle(element).transform);
    return { left: matrix.m41, top: matrix.m42 };
  });
}

async function openRenameDialog(page: Page) {
  await node(page).getByTestId('node-icon-container').click({ button: 'right' });
  await page.getByRole('button', { name: 'Edit Node', exact: true }).click();
  return page.getByRole('dialog', { name: 'Edit node' });
}

test('undoes a confirmed drag from the pane menu and redoes it from the canvas keyboard', async ({ page }) => {
  const lab = await openLab(page);
  await expect(undo(page)).toBeDisabled();
  await expect(redo(page)).toBeDisabled();
  lab.holdNextLayout('snapshot');
  try {
    await dragCard(page, node(page), node(page).getByTestId('node-icon-container'));
    await expect(node(page, 2).getByTestId('node-lifecycle-button')).toHaveAccessibleName('Stop Core router');
    await expect(undo(page)).toBeDisabled();
  } finally {
    lab.finishLayoutResponse();
  }
  await expect(undo(page)).toHaveAccessibleName('Undo move node');
  await expect(undo(page)).toBeEnabled();
  const { left, top } = lab.nodes['1'];
  const moved = { left, top };
  expect(moved).not.toEqual(startingPosition);
  await expectPosition(node(page), moved);

  await page.locator('.svelte-flow__pane').click({ button: 'right', position: { x: 510, y: 120 } });
  const paneUndo = page.getByTestId('pane-menu-undo');
  await expect(paneUndo).toHaveAccessibleName('Undo move node');
  await paneUndo.click();
  await expectPosition(node(page), startingPosition);
  expect(lab.nodes['1']).toMatchObject(startingPosition);
  await expect(redo(page)).toBeEnabled();
  await expect(canvas(page)).toBeFocused();

  await page.keyboard.press('ControlOrMeta+Shift+z');
  await expectPosition(node(page), moved);
  expect(lab.nodes['1']).toMatchObject(moved);
  expect(lab.writes).toEqual([
    expect.objectContaining({ action: 'layout', labId, revision: startingRevision, strict: false }),
    expect.objectContaining({ action: 'layout', labId, revision: startingRevision + 1, strict: true,
      body: expect.objectContaining({ nodes: [{ id: 1, ...startingPosition }] }) }),
    expect.objectContaining({ action: 'layout', labId, revision: startingRevision + 2, strict: true,
      body: expect.objectContaining({ nodes: [{ id: 1, ...moved }] }) }),
  ]);
});

test('undoes and redoes one selected-group keyboard move without clearing the selection', async ({ page }) => {
  const lab = await openLab(page);
  const targets = [node(page, 1), node(page, 2)];
  const before = await Promise.all(targets.map(async (target, index) => ({
    id: index + 1, ...await renderedPosition(target),
  })));
  const after = before.map(position => ({ ...position, left: position.left + 20 }));

  await targets[0].getByTestId('node-icon-container').click();
  await targets[1].getByTestId('node-icon-container').click({ modifiers: ['ControlOrMeta'] });
  for (const target of targets) await expect(target).toHaveClass(/\bselected\b/);
  await canvas(page).focus();
  await page.keyboard.press('ArrowRight');

  await expect(undo(page)).toHaveAccessibleName('Undo move selection');
  await expect(undo(page)).toBeEnabled();
  await undo(page).click();
  await expect(undo(page)).toBeDisabled();
  await expect(redo(page)).toHaveAccessibleName('Redo move selection');
  await expect(redo(page)).toBeEnabled();
  for (const [index, target] of targets.entries()) {
    await expectPosition(target, before[index]);
    await expect(target).toHaveClass(/\bselected\b/);
    expect(lab.nodes[String(index + 1) as keyof typeof lab.nodes]).toMatchObject(before[index]);
  }

  await redo(page).click();
  await expect(redo(page)).toBeDisabled();
  await expect(undo(page)).toBeEnabled();
  for (const [index, target] of targets.entries()) {
    await expectPosition(target, after[index]);
    await expect(target).toHaveClass(/\bselected\b/);
    expect(lab.nodes[String(index + 1) as keyof typeof lab.nodes]).toMatchObject(after[index]);
  }
  expect(lab.writes).toHaveLength(3);
  for (const [index, positions] of [after, before, after].entries()) {
    expect(lab.writes[index]).toMatchObject({
      action: 'layout', labId, revision: startingRevision + index, strict: index > 0,
    });
    expect((lab.writes[index].body.nodes as Positioned[]).toSorted((a, b) => a.id - b.id)).toEqual(positions);
  }
});

test('undoes only the latest of two separate drags saved in one layout write', async ({ page }) => {
  const lab = await openLab(page);
  const targets = [node(page, 1), node(page, 2)];
  const secondStart = await renderedPosition(targets[1]);
  const handles = await Promise.all(targets.map(target => target.getByTestId('node-icon-container').boundingBox()));

  // Run two pointer gestures without locator retries in between, so both
  // drops reach the layout debouncer's same quiescence window.
  for (const bounds of handles) {
    if (!bounds) throw new Error('A node icon is missing');
    const x = bounds.x + bounds.width / 2;
    const y = bounds.y + bounds.height / 2;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x, y + 4);
    await page.mouse.move(x + 59, y + 54);
    await page.mouse.up();
  }

  await expect(undo(page)).toBeEnabled();
  const firstMove = await renderedPosition(targets[0]);
  const secondMove = await renderedPosition(targets[1]);
  expect(firstMove).not.toEqual(startingPosition);
  expect(secondMove).not.toEqual(secondStart);
  expect(lab.writes).toEqual([
    expect.objectContaining({ action: 'layout', strict: false, body: expect.objectContaining({
      nodes: expect.arrayContaining([{ id: 1, ...firstMove }, { id: 2, ...secondMove }]),
    }) }),
  ]);
  await undo(page).click();
  await expectPosition(targets[0], firstMove);
  await expectPosition(targets[1], secondStart);
  expect(lab.nodes['1']).toMatchObject(firstMove);
  expect(lab.nodes['2']).toMatchObject(secondStart);
  expect(lab.writes[1]).toMatchObject({
    strict: true, body: { nodes: [{ id: 2, ...secondStart }] },
  });
});

test('keeps a newer drag visible when an in-flight undo of that node completes', async ({ page }) => {
  const lab = await openLab(page);
  await moveNode(page);
  const target = node(page);
  const firstMove = await renderedPosition(target);

  lab.holdNextLayout();
  await undo(page).click();
  let latest: Position;
  try {
    await expect.poll(() => lab.writes.length).toBe(2);
    expect(lab.writes[1]).toMatchObject({ strict: true, revision: startingRevision + 1 });
    expect(lab.nodes['1']).toMatchObject(startingPosition);
    await expectPosition(target, firstMove);

    await dragCard(page, target, target.getByTestId('node-icon-container'));
    latest = await renderedPosition(target);
    expect(latest).not.toEqual(firstMove);
    expect(latest).not.toEqual(startingPosition);
    expect(lab.writes).toHaveLength(2);
    lab.holdNextLayout();
  } finally {
    lab.finishLayoutResponse();
  }

  try {
    await expect.poll(() => lab.writes.length).toBe(3);
    await expectPosition(target, latest);
    expect(lab.nodes['1']).toMatchObject(latest);
    expect(lab.writes[2]).toMatchObject({
      action: 'layout', labId, revision: startingRevision + 2, strict: false,
      body: { nodes: [{ id: 1, ...latest }] },
    });
  } finally {
    lab.finishLayoutResponse();
  }
  await expect(undo(page)).toBeEnabled();
  await expectPosition(target, latest);
});

test('refuses a queued rename after the same path is replaced by a different lab', async ({ page }) => {
  const lab = await openLab(page);
  await moveNode(page);
  lab.holdNextLayout();
  const target = node(page);
  const replacement = { left: 345, top: 227 };
  try {
    await dragCard(page, target, target.getByTestId('node-icon-container'));
    await expect.poll(() => lab.writes.length).toBe(2);
    const dialog = await openRenameDialog(page);
    await dialog.getByRole('textbox', { name: 'Name', exact: true }).fill('Old lab rename');
    await dialog.getByRole('button', { name: 'Save node' }).click();
    await expect(dialog.getByRole('button', { name: 'Saving…' })).toBeDisabled();

    lab.replaceLab(replacement);
    await expect(target).toContainText('Replacement router');
    await expect(dialog).toHaveCount(0);
    await expect(undo(page)).toBeDisabled();
  } finally {
    lab.finishLayoutResponse();
  }

  await expect(page.getByText(/Lab changed in another session/)).toBeVisible();
  await expectPosition(target, replacement);
  expect(lab.nodes['1']).toMatchObject({ ...replacement, name: 'Replacement router' });
  expect(lab.writes).toHaveLength(2);
});

test('undoes a network drag in the same network record', async ({ page }) => {
  const lab = await openLab(page);
  const network = page.locator('.svelte-flow__node[data-id="network12"]');
  await expectPosition(network, startingNetworkPosition);
  await dragCard(page, network, network.getByText('Visible bridge', { exact: true }));
  await expect(undo(page)).toHaveAccessibleName('Undo move network');
  expect(lab.networks['12']).not.toMatchObject(startingNetworkPosition);
  await undo(page).click();
  await expectPosition(network, startingNetworkPosition);
  expect(lab.networks['12']).toMatchObject(startingNetworkPosition);
  expect(lab.writes[1]).toMatchObject({
    action: 'layout', labId, revision: startingRevision + 1, strict: true,
    body: { networks: [{ id: 12, ...startingNetworkPosition }] },
  });
});

test('preserves text undo inside the node editor and replays the committed name only', async ({ page }) => {
  const lab = await openLab(page);
  await moveNode(page);
  const dialog = await openRenameDialog(page);
  const name = dialog.getByRole('textbox', { name: 'Name', exact: true });
  await name.focus();
  await page.keyboard.press('End');
  await page.keyboard.type('X');
  await expect(name).toHaveValue('Branch routerX');
  await page.keyboard.press('ControlOrMeta+z');
  await expect(name).toHaveValue('Branch router');
  expect(lab.writes).toHaveLength(1);

  await name.fill('Renamed branch');
  await dialog.getByRole('button', { name: 'Save node' }).click();
  await expect(dialog).toHaveCount(0);
  await expect(node(page)).toContainText('Renamed branch');
  await expect(undo(page)).toHaveAccessibleName('Undo rename node');
  await canvas(page).focus();
  await page.keyboard.press('ControlOrMeta+z');
  await expect(node(page)).toContainText('Branch router');
  expect(lab.nodes['1'].name).toBe('Branch router');
  await redo(page).click();
  await expect(node(page)).toContainText('Renamed branch');
  expect(lab.nodes['1'].name).toBe('Renamed branch');
  expect(lab.writes.slice(1)).toEqual([
    expect.objectContaining({ action: 'node', labId, revision: startingRevision + 1 }),
    expect.objectContaining({ action: 'node', labId, revision: startingRevision + 2, body: { name: 'Branch router' } }),
    expect.objectContaining({ action: 'node', labId, revision: startingRevision + 3, body: { name: 'Renamed branch' } }),
  ]);
});

test('restores the exact routing styles on both halves of an implicit link', async ({ page }) => {
  const lab = await openLab(page);
  const edge = page.locator('[data-link-edge-focus="pair:net11"]');
  await edge.focus();
  await page.keyboard.press('Shift+F10');
  await expect(page.getByTestId('edge-menu-link-settings')).toBeVisible();
  await page.getByRole('button', { name: 'Straight', exact: true }).click();

  await expect(undo(page)).toHaveAccessibleName('Undo change link style');
  expect(lab.links.map(link => link.style_override)).toEqual(['straight', 'straight']);
  await undo(page).click();
  await expect(redo(page)).toBeEnabled();
  expect(lab.links.map(link => link.style_override)).toEqual([null, 'bezier']);
  await redo(page).click();
  await expect(undo(page)).toBeEnabled();
  expect(lab.links.map(link => link.style_override)).toEqual(['straight', 'straight']);
  expect(lab.links.map(link => link.label)).toEqual(['Transit', 'Transit']);

  expect(lab.writes).toHaveLength(3);
  expect(lab.writes.every(({ action, labId: id, body }, index) =>
    action === 'appearance' && id === labId && body.expected_revision === startingRevision + index
  )).toBe(true);
  const inverse = lab.writes[1].body.link_appearance as AppearanceChange[];
  expect(inverse.toSorted((a, b) => a.link_id.localeCompare(b.link_id))).toEqual([
    { link_id: 'bridge-a', style_override: null },
    { link_id: 'bridge-b', style_override: 'bezier' },
  ]);
});

test('drops history when a WebSocket snapshot contains an external revision', async ({ page }) => {
  const lab = await openLab(page);
  await moveNode(page);

  const remote = { left: 329, top: 219 };
  lab.changePositionElsewhere(remote, true);
  await expectPosition(node(page), remote);
  await expect(undo(page)).toBeDisabled();
  await expect(redo(page)).toBeDisabled();
  expect(lab.writes).toHaveLength(1);
});

test('a stale undo reloads remote state without retrying the inverse', async ({ page }) => {
  const lab = await openLab(page);
  await moveNode(page);

  const remote = { left: 329, top: 219 };
  lab.changePositionElsewhere(remote, false);
  await undo(page).click();
  await expect(page.getByText(/Lab changed in another session/)).toBeVisible();
  await expectPosition(node(page), remote);
  await expect(undo(page)).toBeDisabled();
  await expect(redo(page)).toBeDisabled();
  expect(lab.nodes['1']).toMatchObject(remote);
  expect(lab.writes).toHaveLength(2);
  expect(lab.writes[1]).toMatchObject({ strict: true, revision: startingRevision + 1 });
});

test('keeps history controls reachable on a narrow light canvas', async ({ page }) => {
  await page.setViewportSize({ width: 430, height: 760 });
  await page.addInitScript(() => {
    localStorage.setItem('nova-ve.appearance', JSON.stringify({ activeThemeId: 'light', themes: [] }));
  });
  await openLab(page);
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
  await expect(undo(page)).toBeInViewport({ ratio: 1 });
  await expect(redo(page)).toBeInViewport({ ratio: 1 });
  await expect(undo(page)).toBeDisabled();
  await expect(redo(page)).toBeDisabled();

  await moveNode(page);
  await page.getByRole('button', { name: 'lock canvas', exact: true }).click();
  await expect(undo(page)).toBeDisabled();
  await page.getByRole('button', { name: 'unlock canvas', exact: true }).click();
  await undo(page).click();
  await expectPosition(node(page), startingPosition);
});
