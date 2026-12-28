// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { join } from 'node:path';
import { expect, test, type Locator, type Page, type WebSocketRoute } from '@playwright/test';

const labPath = '/floating-console-fixture.json';
const labApi = `/api/labs${labPath}`;
const nodeName = 'Router 1';

test.use({ viewport: { width: 1440, height: 900 } });

async function setUpConsoleLab(
  page: Page,
  secondNode = false,
  onWebSocket?: (socket: WebSocketRoute) => void,
  onNodes?: (nodes: Record<string, { id: number; name: string; left: number }>) => void,
  assistantToolsOff = false,
  assistantOn = false
) {
  const router = {
    id: 1, name: nodeName, type: 'qemu', template: 'linux', image: 'linux',
    status: 2, console: 'telnet', second_console: 'vnc', cpu: 1, ram: 256, ethernet: 0, delay: 0,
    left: 400, top: 160, interfaces: []
  };
  await page.route('**/api/**', async (route) => {
    const { pathname } = new URL(route.request().url());
    const ok = (data: unknown) => route.fulfill({ json: { code: 200, status: 'success', data } });
    if ((assistantToolsOff || assistantOn) && pathname === '/api/lab-assistant/status') return ok({
      enabled: true, configured: true, provider: { url: 'http://llm.test', model: 'm' }, usage: null,
      active_requests: 0, limits: {}, can_send: true, blocked_reason: null, target: null,
      tools: assistantOn
        ? { enabled: true, modes: ['observe'], max_tool_calls: 24, console: true }
        : { enabled: false, modes: [], max_tool_calls: 0 }
    });
    if (pathname === '/api/auth') return ok({ username: 'admin', role: 'admin', html5: true });
    if (pathname === labApi) return ok({ id: 'lab-id', name: 'Console fixture lab', path: labPath, revision: 1 });
    if (pathname === `${labApi}/nodes`) {
      const nodes = {
        '1': router,
        ...(secondNode ? { '2': { ...router, id: 2, name: 'Router 2', left: 1080 } } : {})
      };
      onNodes?.(nodes);
      return ok(nodes);
    }
    if (pathname === `${labApi}/node-catalog`) return ok({ templates: [], icon_assets: [] });
    if (pathname === `${labApi}/networks`) return ok({});
    if (pathname.startsWith(`${labApi}/nodes/`) && pathname.endsWith('/recording')) return ok({ recording: false });
    if (pathname.startsWith(`${labApi}/nodes/`) && pathname.endsWith('/html5')) return route.fulfill({
      contentType: 'text/html',
      body: '<!doctype html><input aria-label="Console input">'
    });
    return ok([]);
  });
  await page.routeWebSocket('**/ws/labs/**', (socket) => {
    if (onWebSocket) onWebSocket(socket);
    else socket.send(JSON.stringify({ type: 'hello', seq: 1 }));
  });
  await page.goto(`/labs${labPath}`);
}

async function openFloatingConsole(page: Page, secondNode = false) {
  await setUpConsoleLab(page, secondNode);
  await page.getByRole('button', { name: 'Floating', exact: true }).click();
  const window = await openNodeConsole(page, 1, nodeName);
  const input = window.frameLocator(`iframe[title="Guacamole console for ${nodeName}"]`)
    .getByRole('textbox', { name: 'Console input' });
  await input.fill('show version');
  return { window, input };
}

async function clickNodeConsole(page: Page, nodeId: number, mode: 'primary' | 'second' = 'primary') {
  const icon = page.locator(`.svelte-flow__node[data-id="node${nodeId}"]`).getByTestId('node-icon-container');
  await expect(icon).toBeVisible();
  await icon.evaluate((element) => {
    const rect = element.getBoundingClientRect();
    element.dispatchEvent(new MouseEvent('contextmenu', {
      bubbles: true, cancelable: true, button: 2,
      clientX: rect.x + rect.width / 2, clientY: rect.y + rect.height / 2,
    }));
  });
  await page.getByTestId(`node-menu-console-${mode === 'second' ? 'secondary' : 'primary'}`).click();
}

for (const [mode, scheme] of [['primary', 'http'], ['second', 'https']] as const) {
  test(`${scheme} console opens without sending the lab referrer`, async ({ page, context }) => {
    await setUpConsoleLab(page, false, undefined, (nodes) => {
      Object.assign(nodes['1'], { console: 'http', second_console: 'https' });
    });
    const host = 'console.test';
    const port = 30003;
    const url = `${scheme}://${host}:${port}/`;
    await page.route('**/nodes/1/external-console*', (route) => route.fulfill({
      json: { code: 200, status: 'success', data: { host, port, scheme, mode } }
    }));
    await context.route(url, (route) => route.fulfill({ contentType: 'text/html', body: 'Console' }));

    const [request, tab] = await Promise.all([
      context.waitForEvent('request', (req) => req.url() === url && req.isNavigationRequest()),
      page.waitForEvent('popup'),
      clickNodeConsole(page, 1, mode)
    ]);
    await tab.waitForURL(url);
    expect(await request.headerValue('referer')).toBeNull();
    expect(await tab.evaluate(() => document.referrer)).toBe('');
    expect(await tab.evaluate(() => window.opener === null)).toBe(true);
  });
}

async function openNodeConsole(page: Page, nodeId: number, name: string) {
  await clickNodeConsole(page, nodeId);
  const window = page.getByRole('dialog', { name: `Console window for ${name}` });
  await expect(window).toBeVisible();
  return window;
}

async function visibleBounds(locator: Locator) {
  const bounds = await locator.boundingBox();
  if (!bounds) throw new Error('Expected a visible element with a bounding box');
  return bounds;
}

async function dragCorner(
  page: Page,
  window: Locator,
  corner: 'left' | 'right',
  decreaseWidth: number,
  decreaseHeight: number
) {
  const handle = window.getByRole('button', { name: `Resize ${nodeName} console from bottom ${corner}` });
  const bounds = await visibleBounds(handle);
  const x = Math.round(bounds.x + bounds.width / 2);
  const y = Math.round(bounds.y + bounds.height / 2);
  const direction = corner === 'left' ? 1 : -1;
  const iframePoint = { x: x + 32 * direction, y: y - 32 };
  await expect.poll(() => page.evaluate(({ x, y }) =>
    document.elementFromPoint(x, y)?.tagName, iframePoint)).toBe('IFRAME');

  await page.mouse.move(x, y);
  await page.mouse.down();
  // The first move immediately enters the iframe, outside the handle's original hit area.
  await page.mouse.move(iframePoint.x, iframePoint.y);
  await page.mouse.move(x + decreaseWidth * direction, y - decreaseHeight, { steps: 3 });
  await page.mouse.up();
}

const maximize = (window: Locator, name = nodeName) => window.getByRole('button', { name: `Maximize ${name} console` });
const restore = (window: Locator, name = nodeName) => window.getByRole('button', { name: `Restore ${name} console` });

test('the green button repeatedly restores the standard opening size after a drag resize', async ({ page }) => {
  const { window, input } = await openFloatingConsole(page);
  const opening = await visibleBounds(window);
  await dragCorner(page, window, 'right', 96, 64);
  expect((await visibleBounds(window)).width).toBeLessThan(opening.width);

  for (let cycle = 0; cycle < 2; cycle++) {
    await maximize(window).click();
    const maximized = await visibleBounds(window);
    expect(maximized.width).toBeGreaterThan(opening.width);
    expect(maximized.height).toBeGreaterThan(opening.height);
    await restore(window).click();
    await expect.poll(() => visibleBounds(window)).toEqual(opening);
  }

  await expect(input).toHaveValue('show version');
});

for (const corner of ['left', 'right'] as const) {
  test(`dragging the bottom ${corner} corner shrinks normal and maximized windows`, async ({ page }) => {
    const { window, input } = await openFloatingConsole(page);

    for (const startMaximized of [false, true]) {
      if (startMaximized) await maximize(window).click();
      const before = await visibleBounds(window);
      const decreaseWidth = 104;
      const decreaseHeight = 66;
      await dragCorner(page, window, corner, decreaseWidth, decreaseHeight);

      await expect.poll(() => visibleBounds(window)).toEqual({
        x: corner === 'left' ? before.x + decreaseWidth : before.x,
        y: before.y,
        width: before.width - decreaseWidth,
        height: before.height - decreaseHeight
      });
      await expect(maximize(window)).toBeVisible();
      await expect(restore(window)).toHaveCount(0);
      await expect(input).toHaveValue('show version');
    }
  });
}

test('the floating window stays inside the viewport when the browser shrinks', async ({ page }) => {
  const { window, input } = await openFloatingConsole(page);
  await maximize(window).click();
  await page.setViewportSize({ width: 600, height: 440 });
  await expect.poll(async () => {
    const bounds = await visibleBounds(window);
    return bounds.x >= 0 && bounds.y >= 0 && bounds.x + bounds.width <= 600 &&
      bounds.y + bounds.height <= 440;
  }).toBe(true);
  const maximized = await visibleBounds(window);
  await restore(window).click();
  const restored = await visibleBounds(window);
  expect(restored.width).toBeLessThan(maximized.width);
  expect(restored.height).toBeLessThan(maximized.height);
  await expect(window.getByRole('button', { name: `Resize ${nodeName} console from bottom right` })).toBeInViewport();
  await expect(input).toHaveValue('show version');
});

test('restoring a second console preserves its own opening position and the first window', async ({ page }) => {
  const { window: first, input } = await openFloatingConsole(page, true);
  await dragCorner(page, first, 'right', 96, 64);
  const resizedFirst = await visibleBounds(first);
  const second = await openNodeConsole(page, 2, 'Router 2');
  const openingSecond = await visibleBounds(second);
  expect(openingSecond.x).not.toBe(resizedFirst.x);

  await maximize(second, 'Router 2').click();
  await restore(second, 'Router 2').click();
  await expect.poll(() => visibleBounds(second)).toEqual(openingSecond);
  await second.getByRole('button', { name: 'Close Router 2 console' }).click();
  await expect.poll(() => visibleBounds(first)).toEqual(resizedFirst);
  await expect(input).toHaveValue('show version');
});

for (const layout of ['Tabbed', 'Floating'] as const) {
  for (const mode of ['primary', 'second'] as const) {
    const modeLabel = mode === 'second' ? 'secondary' : 'primary';
    test(`reloading the ${modeLabel} console in ${layout} mode preserves its target and starts a fresh session`, async ({ page }) => {
      const activeThemeId = layout === 'Tabbed' ? 'light' : 'custom';
      const customColors = { foreground: '#fcd34d', background: '#171717' };
      const expectedColors = activeThemeId === 'light'
        ? { foreground: '#000000', background: '#f5f5f5' }
        : customColors;
      await page.addInitScript(({ activeThemeId, customColors }) => {
        localStorage.setItem('nova-ve.appearance', JSON.stringify({
          activeThemeId,
          themes: [{ id: 'custom', name: 'Amber', appearance: 'dark', consoleColors: customColors }]
        }));
      }, { activeThemeId, customColors });
      await setUpConsoleLab(page);
      await page.getByRole('button', { name: layout, exact: true }).click();
      await clickNodeConsole(page, 1, mode);
      const consoleName = mode === 'second' ? `${nodeName} (second)` : nodeName;
      const container = layout === 'Tabbed'
        ? page.getByRole('dialog', { name: 'Console workspace' })
        : page.getByRole('dialog', { name: `Console window for ${consoleName}` });
      const iframe = container.locator(`iframe[title="Guacamole console for ${consoleName}"]`);
      await expect(iframe).toBeVisible();
      const openingSrc = (await iframe.getAttribute('src'))!;
      const openingUrl = new URL(openingSrc, 'http://nova.test');
      expect(openingUrl.pathname).toBe(`${labApi}/nodes/1/html5`);
      expect(openingUrl.searchParams.get('console')).toBe(mode === 'second' ? 'second' : null);
      expect(Number(openingUrl.searchParams.get('ts'))).toBeGreaterThan(0);

      const reloadName = layout === 'Tabbed' ? 'Reload console' : `Reload ${consoleName} console`;
      await container.getByRole('button', { name: reloadName, exact: true }).click();
      await expect(iframe).not.toHaveAttribute('src', openingSrc);
      const reloadedUrl = new URL((await iframe.getAttribute('src'))!, 'http://nova.test');
      expect(reloadedUrl.pathname).toBe(openingUrl.pathname);
      expect(reloadedUrl.searchParams.get('console')).toBe(mode === 'second' ? 'second' : null);
      expect(Number(reloadedUrl.searchParams.get('ts'))).toBeGreaterThan(Number(openingUrl.searchParams.get('ts')));
      expect(openingUrl.searchParams.get('attachment')).toBeTruthy();
      expect(reloadedUrl.searchParams.get('attachment')).toBeTruthy();
      expect(reloadedUrl.searchParams.get('attachment')).not.toBe(openingUrl.searchParams.get('attachment'));
      for (const [key, color] of Object.entries(expectedColors)) {
        expect(openingUrl.searchParams.get(key)).toBe(color);
        expect(reloadedUrl.searchParams.get(key)).toBe(color);
      }
      await expect(container).toBeVisible();
    });
  }
}

for (const closing of ['active', 'inactive'] as const) {
  test(`closing the ${closing} tab returns keyboard input to the remaining console`, async ({ page }) => {
    await setUpConsoleLab(page, true);
    await page.getByRole('button', { name: 'Tabbed', exact: true }).click();
    await clickNodeConsole(page, 1);
    const workspace = page.getByRole('dialog', { name: 'Console workspace' });
    const iframeSelector = (node: number) => `iframe[title="Guacamole console for Router ${node}"]`;
    const input = (node: number) => workspace.frameLocator(iframeSelector(node))
      .locator('input[aria-label="Console input"]');
    await input(1).fill('show version');
    await workspace.getByLabel('Console target').selectOption('2');
    await input(2).fill('show interfaces');

    const closedNode = closing === 'active' ? 2 : 1;
    const remainingNode = closing === 'active' ? 1 : 2;
    const remainingInput = input(remainingNode);
    await remainingInput.evaluate((element) => {
      element.ownerDocument.addEventListener('keydown', (event) => {
        element.setAttribute('data-last-key', event.key);
      });
    });
    const close = workspace.getByRole('button', { name: `Close Router ${closedNode}` });
    if (closing === 'active') {
      await close.click();
    } else {
      await close.focus();
      await page.keyboard.press('Enter');
    }
    await expect(workspace.locator(iframeSelector(remainingNode))).toBeFocused();
    await expect(remainingInput).toHaveValue(closing === 'active' ? 'show version' : 'show interfaces');
    await page.keyboard.press('x');
    await expect(remainingInput).toHaveAttribute('data-last-key', 'x');
  });
}

for (const activation of ['pointer', 'keyboard'] as const) {
  test(`switching loaded tabs by ${activation} preserves sessions and routes immediate typing only to the selected console`, async ({ page }) => {
    await setUpConsoleLab(page, true);
    await page.getByRole('button', { name: 'Tabbed', exact: true }).click();
    await clickNodeConsole(page, 1);
    const workspace = page.getByRole('dialog', { name: 'Console workspace' });
    const iframe = (node: number) => workspace.locator(`iframe[title="Guacamole console for Router ${node}"]`);
    const input = (node: number) => workspace.frameLocator(`iframe[title="Guacamole console for Router ${node}"]`)
      .locator('input[aria-label="Console input"]');
    const tab = (node: number) => workspace.getByRole('button', { name: `Router ${node}`, exact: true });
    await input(1).fill('first');
    await clickNodeConsole(page, 2);
    await input(2).fill('second');

    const firstIdentity = await iframe(1).evaluateHandle((element) => element);
    const secondIdentity = await iframe(2).evaluateHandle((element) => element);
    const firstSrc = await iframe(1).getAttribute('src');
    const secondSrc = await iframe(2).getAttribute('src');
    const expected = { 1: 'first', 2: 'second' };

    for (const selected of [1, 2] as const) {
      if (activation === 'pointer') {
        await tab(selected).click();
      } else {
        await tab(selected).focus();
        await page.keyboard.press('Enter');
      }
      const typed = selected === 1 ? '-one' : '-two';
      await page.keyboard.type(typed);
      expected[selected] += typed;
      await expect(iframe(selected)).toBeFocused();
      await expect(input(selected)).toHaveValue(expected[selected]);
      await expect(input(selected === 1 ? 2 : 1)).toHaveValue(expected[selected === 1 ? 2 : 1]);
    }

    expect(await iframe(1).evaluate((element, previous) => element === previous, firstIdentity)).toBe(true);
    expect(await iframe(2).evaluate((element, previous) => element === previous, secondIdentity)).toBe(true);
    await expect(iframe(1)).toHaveAttribute('src', firstSrc!);
    await expect(iframe(2)).toHaveAttribute('src', secondSrc!);
    await firstIdentity.dispose();
    await secondIdentity.dispose();
  });
}

test('a topology reconnect and resnapshot preserve two tabbed consoles and keyboard focus', async ({ page }) => {
  let socket: WebSocketRoute | undefined;
  let reconnect = false;
  let socketConnections = 0;
  const closeReports: string[] = [];
  page.on('request', (request) => {
    const url = new URL(request.url());
    if (request.method() === 'POST' && url.pathname.endsWith('/console/close')) {
      closeReports.push(`${url.pathname}${url.search}`);
    }
  });

  await setUpConsoleLab(page, true, (connection) => {
    socket = connection;
    socketConnections += 1;
    connection.send(JSON.stringify({ type: 'hello', seq: 1 }));
    if (reconnect) {
      connection.send(JSON.stringify({ type: 'force_resnapshot' }));
      connection.send(JSON.stringify({ type: 'lab_topology', seq: 2, payload: { id: 'lab-id' } }));
    }
  }, (nodes) => {
    if (reconnect) nodes['3'] = { ...nodes['1'], id: 3, name: 'Resnapshot applied', left: 720 };
  });
  await page.getByRole('button', { name: 'Tabbed', exact: true }).click();
  await clickNodeConsole(page, 1);
  const workspace = page.getByRole('dialog', { name: 'Console workspace' });
  const iframe = (node: number) => workspace.locator(`iframe[title="Guacamole console for Router ${node}"]`);
  const input = (node: number) => workspace.frameLocator(`iframe[title="Guacamole console for Router ${node}"]`)
    .locator('input[aria-label="Console input"]');
  await input(1).fill('show version');
  await workspace.getByLabel('Console target').selectOption('2');
  await input(2).fill('show interfaces');
  await input(2).evaluate((element) => {
    element.ownerDocument.addEventListener('keydown', (event) => {
      element.setAttribute('data-last-key', event.key);
    });
  });

  const firstIdentity = await iframe(1).evaluateHandle((element) => element);
  const secondIdentity = await iframe(2).evaluateHandle((element) => element);
  const firstSrc = await iframe(1).getAttribute('src');
  const secondSrc = await iframe(2).getAttribute('src');
  reconnect = true;
  socket?.close();
  await expect.poll(() => socketConnections).toBe(2);
  await expect(page.locator('.svelte-flow__node').filter({ hasText: 'Resnapshot applied' })).toBeVisible();

  expect(await iframe(1).evaluate((element, previous) => element === previous, firstIdentity)).toBe(true);
  expect(await iframe(2).evaluate((element, previous) => element === previous, secondIdentity)).toBe(true);
  await expect(iframe(1)).toHaveAttribute('src', firstSrc!);
  await expect(iframe(2)).toHaveAttribute('src', secondSrc!);
  await expect(workspace.getByLabel('Console target')).toHaveValue('2');
  await expect(input(1)).toHaveValue('show version');
  await expect(input(2)).toHaveValue('show interfaces');
  await expect(iframe(2)).toBeFocused();
  await page.keyboard.press('x');
  await expect(input(2)).toHaveAttribute('data-last-key', 'x');
  await expect(input(2)).toHaveValue('show interfacesx');
  expect(closeReports).toEqual([]);
  await firstIdentity.dispose();
  await secondIdentity.dispose();
  await workspace.getByRole('button', { name: 'Close console workspace' }).click();
  await expect.poll(() => closeReports.length).toBe(2);
});

// #597 — at phone width every toolbar action stays inside the window and
// clickable, with the assistant on (tools off) so the toolbar is widest.
for (const layout of ['Tabbed', 'Floating'] as const) {
  test(`every ${layout} console toolbar control is reachable at 390px`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    // The layout toggle is not shown at phone width; the mode is a cookie.
    await page.context().addCookies([{
      name: 'novaVeConsoleMode', value: layout.toLowerCase(), url: test.info().project.use.baseURL!
    }]);
    await setUpConsoleLab(page, false, undefined, undefined, true);
    await clickNodeConsole(page, 1);
    const dialog = layout === 'Tabbed'
      ? page.getByRole('dialog', { name: 'Console workspace' })
      : page.getByRole('dialog', { name: `Console window for ${nodeName}` });
    await expect(dialog).toBeVisible();
    const ask = dialog.getByRole('button', { name: /Ask the assistant about this output/ });
    await expect(ask).toBeVisible();

    const box = await visibleBounds(dialog);
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(390);

    const toolbar = dialog.getByRole('toolbar');
    const controls = toolbar.locator('button:visible, select:visible');
    const count = await controls.count();
    expect(count).toBeGreaterThanOrEqual(8);
    for (let i = 0; i < count; i++) {
      const control = controls.nth(i);
      const label = await control.evaluate((el) => el.getAttribute('aria-label') ?? el.id ?? el.tagName);
      const hit = await control.evaluate((el) => {
        const r = el.getBoundingClientRect();
        const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
        return {
          inside: r.left >= 0 && r.right <= window.innerWidth && r.top >= 0 && r.bottom <= window.innerHeight,
          reachable: !!top && (top === el || el.contains(top))
        };
      });
      expect(hit, `toolbar control "${label}" is on-screen and hit-testable`).toEqual({ inside: true, reachable: true });
    }
  });
}

// #611 — while the AI agent holds a console, the banner says so unmistakably
// and Stop assistant stops the run. Leases arrive on the lab WebSocket.
async function captureLeaseBanner(page: Page, name: string) {
  const directory = process.env.NOVA_VE_E2E_SCREENSHOTS;
  if (directory) await page.screenshot({ path: join(directory, `nova611-${name}.png`) });
}

async function openLeasedConsole(page: Page, layout: 'Tabbed' | 'Floating', theme: 'dark' | 'light') {
  const baseURL = test.info().project.use.baseURL!;
  await page.context().addCookies([{
    name: 'novaVeConsoleMode', value: layout.toLowerCase(), url: baseURL
  }]);
  if (theme === 'light') {
    await page.addInitScript(() => {
      localStorage.setItem('nova-ve.appearance', JSON.stringify({ activeThemeId: 'light', themes: [] }));
    });
  }
  let socket: WebSocketRoute | undefined;
  await setUpConsoleLab(page, false, (connection) => {
    socket = connection;
    connection.send(JSON.stringify({ type: 'hello', seq: 1 }));
  });
  const stops: string[] = [];
  let stopAnswer: { status: number; json: unknown } = {
    status: 200,
    json: { code: 200, status: 'success', message: 'The assistant run was stopped.', data: {
      node_id: 1, console: 'primary', run_id: 'r1', stopped: true, turn_cancelled: true, released: false
    } }
  };
  await page.route('**/api/labs/**/console/stop**', (route) => {
    const { pathname, search } = new URL(route.request().url());
    stops.push(`${route.request().method()} ${pathname}${search}`);
    return route.fulfill(stopAnswer);
  });
  await clickNodeConsole(page, 1);
  const dialog = layout === 'Tabbed'
    ? page.getByRole('dialog', { name: 'Console workspace' })
    : page.getByRole('dialog', { name: `Console window for ${nodeName}` });
  await expect(dialog.frameLocator('iframe').getByRole('textbox', { name: 'Console input' })).toBeVisible();
  if (theme === 'light') {
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
  } else {
    await expect(page.locator('html')).not.toHaveAttribute('data-theme', /.+/);
  }
  await expect.poll(() => socket !== undefined).toBe(true);
  let seq = 1;
  const lease = (owner: 'assistant' | 'snippet', active: boolean) => socket!.send(JSON.stringify({
    type: 'console_lease', seq: ++seq,
    payload: { node_id: 1, console: 'primary', owner, active, lease_id: owner === 'assistant' ? 'lease-1' : undefined }
  }));
  return {
    dialog, stops, lease,
    answerStop: (answer: { status: number; json: unknown }) => { stopAnswer = answer; }
  };
}

for (const theme of ['dark', 'light'] as const) {
  for (const [layout, width] of [['Floating', 1440], ['Floating', 390], ['Tabbed', 390]] as const) {
    test(`the AI agent banner stops the run (${theme}, ${layout}, ${width}px)`, async ({ page }) => {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      const { dialog, stops, lease } = await openLeasedConsole(page, layout, theme);
      lease('assistant', true);

      const banner = dialog.getByTestId('console-lease-banner');
      await expect(banner).toHaveAttribute('data-state', 'assistant');
      await expect(dialog.getByRole('status', { name: `Console lease for ${nodeName}` })).toHaveText(
        'AI agent is controlling this console. Your keys are ignored until it finishes or you stop it.'
      );
      if (layout === 'Tabbed') {
        await expect(dialog.getByTestId('console-lease-tab-dot')).toHaveAttribute(
          'title', 'Keys are ignored while the AI agent or a snippet uses this console'
        );
      }
      const stop = dialog.getByRole('button', { name: 'Stop assistant' });
      await expect(stop).toBeVisible();
      // The button is on screen and on top, inside the window clamped to the viewport.
      const hit = await stop.evaluate((el) => {
        const r = el.getBoundingClientRect();
        const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
        return {
          inside: r.left >= 0 && r.right <= window.innerWidth && r.top >= 0 && r.bottom <= window.innerHeight,
          reachable: !!top && (top === el || el.contains(top))
        };
      });
      expect(hit).toEqual({ inside: true, reachable: true });
      // Everything else in the overlay lets the pointer through to the terminal.
      expect(await banner.evaluate((el) => getComputedStyle(el).pointerEvents)).toBe('none');
      expect(await banner.evaluate((el) => getComputedStyle(el).boxShadow)).not.toBe('none');
      await captureLeaseBanner(page, `${theme}-${layout.toLowerCase()}-${width}`);

      // Keyboard: focus the button and press Enter.
      await stop.focus();
      await page.keyboard.press('Enter');
      await expect(dialog.getByRole('button', { name: 'Stopping…' })).toBeDisabled();
      await expect.poll(() => stops).toEqual(['POST /api/labs/floating-console-fixture.json/nodes/1/console/stop?console=primary&lease_id=lease-1']);
      await expect(banner).toHaveAttribute('data-state', 'stopping');
      if (width === 390) await captureLeaseBanner(page, `${theme}-${layout.toLowerCase()}-${width}-stopping`);

      lease('assistant', false);
      await expect(banner).toHaveAttribute('data-state', '');
      await expect(dialog.getByRole('button', { name: /Stop assistant|Stopping/ })).toHaveCount(0);
    });
  }
}

test('a snippet lease has no Stop button, and a refused stop shows its reason', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const { dialog, stops, lease, answerStop } = await openLeasedConsole(page, 'Floating', 'dark');
  const banner = dialog.getByTestId('console-lease-banner');

  lease('snippet', true);
  await expect(dialog.getByRole('status')).toHaveText(
    'A snippet is running on this console. Keys you type are ignored until it finishes.'
  );
  await expect(banner).toHaveAttribute('data-state', 'snippet');
  await expect(dialog.getByRole('button', { name: 'Stop assistant' })).toHaveCount(0);
  lease('snippet', false);

  answerStop({ status: 403, json: {
    code: 403, status: 'fail', reason: 'not_your_run',
    message: "Another user's assistant run holds this console. Only they or an administrator can stop it."
  } });
  lease('assistant', true);
  const stop = dialog.getByRole('button', { name: 'Stop assistant' });
  await stop.focus();
  await page.keyboard.press('Enter');
  await expect(dialog.getByRole('alert')).toHaveText(
    "Another user's assistant run holds this console. Only they or an administrator can stop it."
  );
  await expect(banner).toHaveAttribute('data-state', 'error');
  await expect(stop).toBeEnabled();
  await expect(stop).toBeFocused();
  await captureLeaseBanner(page, 'dark-floating-390-error');
  expect(stops).toHaveLength(1);
});

// #790 — the assistant reads the node's telnet console, first or second.
for (const [theme, layout, width] of [
  ['dark', 'Floating', 1440], ['light', 'Floating', 1440], ['dark', 'Floating', 390], ['light', 'Tabbed', 390]
] as const) {
  test(`a second telnet console offers Ask about this output (${theme}, ${layout}, ${width}px)`, async ({ page }) => {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.context().addCookies([{
      name: 'novaVeConsoleMode', value: layout.toLowerCase(), url: test.info().project.use.baseURL!
    }]);
    if (theme === 'light') {
      await page.addInitScript(() => {
        localStorage.setItem('nova-ve.appearance', JSON.stringify({ activeThemeId: 'light', themes: [] }));
      });
    }
    await setUpConsoleLab(page, false, undefined, (nodes) => {
      Object.assign(nodes['1'], { console: 'vnc', second_console: 'telnet' });
    }, false, true);
    await clickNodeConsole(page, 1, 'second');
    const dialog = layout === 'Tabbed'
      ? page.getByRole('dialog', { name: 'Console workspace' })
      : page.getByRole('dialog', { name: `Console window for ${nodeName} (second)` });
    await expect(dialog.frameLocator('iframe').getByRole('textbox', { name: 'Console input' })).toBeVisible();
    const ask = dialog.getByTestId('console-ask-assistant');
    await expect(ask).toBeVisible();
    await expect(ask).toBeEnabled();
    const box = (await ask.boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(width);
    const directory = process.env.NOVA_VE_E2E_SCREENSHOTS;
    if (directory) await page.screenshot({ path: join(directory, `nova790-${theme}-${layout.toLowerCase()}-${width}.png`) });
  });
}

test('the agent banner dot pulses only without reduced motion', async ({ page }) => {
  const { dialog, lease } = await openLeasedConsole(page, 'Floating', 'dark');
  lease('assistant', true);
  const ping = dialog.getByTestId('console-lease-pulse').locator('span').first();
  await expect(ping).toBeVisible();
  expect(await ping.evaluate((el) => getComputedStyle(el).animationName)).toBe('ping');
  await page.emulateMedia({ reducedMotion: 'reduce' });
  expect(await ping.evaluate((el) => getComputedStyle(el).animationName)).toBe('none');
});
