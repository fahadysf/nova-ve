// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { expect, test } from '@playwright/test';

// Mock all APIs so this spec runs self-contained against any frontend dev server
// (FRONTEND_URL, default http://127.0.0.1:5173) across Chromium and Firefox.
const labPath = '/modal-template-sync.json';
const labApi = `/api/labs${labPath}`;
const frontend = process.env.FRONTEND_URL ?? 'http://127.0.0.1:5173';

test.describe('Add Node modal template synchronization (#535)', () => {
  test('syncs clean template fields on template switch and disables image-less templates', async ({ page }) => {
    const catalog = {
      templates: [
        {
          key: 'alpha',
          name: 'Alpha Router',
          type: 'qemu',
          description: 'Alpha',
          icon_options: ['router.png'],
          images: [],
          defaults: {
            type: 'qemu',
            template: 'alpha',
            image: '',
            icon_type: 'router',
            icon: 'router.png',
            cpu: 1,
            ram: 512,
            ethernet: 2,
            console_type: 'telnet',
            delay: 0,
            cpulimit: 0,
          },
          extras_schema: [],
        },
        {
          key: 'beta',
          name: 'Beta Router',
          type: 'qemu',
          description: 'Beta',
          icon_options: ['router.png'],
          images: [{ image: 'beta-1.0' }],
          defaults: {
            type: 'qemu',
            template: 'beta',
            image: 'beta-1.0',
            icon_type: 'router',
            icon: 'router.png',
            cpu: 2,
            ram: 1024,
            ethernet: 4,
            console_type: 'telnet',
            delay: 0,
            cpulimit: 0,
          },
          extras_schema: [],
        },
        {
          key: 'gamma',
          name: 'Gamma Switch',
          type: 'qemu',
          description: 'Gamma',
          icon_options: ['switch.png'],
          images: [{ image: 'gamma-2.0' }],
          defaults: {
            type: 'qemu',
            template: 'gamma',
            image: 'gamma-2.0',
            icon_type: 'switch',
            icon: 'switch.png',
            cpu: 1,
            ram: 2048,
            ethernet: 8,
            console_type: 'telnet',
            delay: 0,
            cpulimit: 0,
          },
          extras_schema: [],
        },
      ],
      paired_templates: [],
      icon_options: ['router.png', 'switch.png'],
      icon_assets: ['router.png', 'switch.png'],
      create_fields: ['template', 'image', 'name_prefix', 'count', 'icon', 'cpu', 'ram', 'ethernet', 'console', 'delay'],
      edit_fields: ['name', 'image', 'icon', 'cpu', 'ram', 'ethernet', 'console', 'delay'],
      runtime_editability: {
        always: ['name', 'icon'],
        stopped_only: ['image', 'cpu', 'ram', 'ethernet', 'console', 'delay'],
        immutable: ['type', 'template'],
      },
    };

    await page.route('**/api/**', async (route) => {
      const { pathname } = new URL(route.request().url());
      const ok = (data: unknown) => route.fulfill({ json: { code: 200, status: 'success', data } });
      if (pathname === '/api/auth') return ok({ username: 'admin', role: 'admin', html5: true });
      if (pathname === labApi) return ok({ id: 'modal-template-sync', name: 'Modal sync', path: labPath });
      if (pathname === `${labApi}/nodes`) return ok({});
      if (pathname === `${labApi}/networks`) return ok({});
      if (pathname === `${labApi}/links`) return ok([]);
      if (pathname === `${labApi}/node-catalog`) return ok(catalog);
      return ok([]);
    });
    await page.routeWebSocket('**/ws/labs/**', () => {});

    await page.goto(`${frontend}/labs${labPath}`);
    await page.getByRole('button', { name: 'Open add element menu' }).click();
    await page.getByRole('button', { name: /^Node\b/i }).click();

    const templateSelect = page.getByLabel('Template');
    const imageSelect = page.getByLabel('Image');
    const namePrefix = page.getByLabel('Name prefix');

    await expect(templateSelect.locator('option[value="qemu:alpha"]')).toBeDisabled();
    await expect(templateSelect).toHaveValue('qemu:beta');
    await expect(imageSelect).toHaveValue('beta-1.0');
    await expect(namePrefix).toHaveValue('Beta Router');

    await templateSelect.selectOption('qemu:gamma');
    await expect(imageSelect).toHaveValue('gamma-2.0');
    await expect(namePrefix).toHaveValue('Gamma Switch');

    await templateSelect.selectOption('qemu:beta');
    await expect(imageSelect).toHaveValue('beta-1.0');
    await expect(namePrefix).toHaveValue('Beta Router');
  });
});
