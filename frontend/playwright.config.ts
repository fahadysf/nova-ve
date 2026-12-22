// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './tests/e2e',
  // ./bench specs are vitest-only routing benchmarks (they import from
  // 'vitest' directly); excluding them keeps Playwright's loader from
  // colliding with @vitest/expect's matcher-symbols when listing specs.
  testIgnore: ['**/bench/**'],
  use: {
    baseURL: process.env.NOVA_VE_E2E_BASE_URL ?? 'http://localhost:5173',
  },
  // The browser specs mock every API/WebSocket call, so the Vite dev
  // server below is the only thing they need; CI starts it from here.
  // The backend API test targets the backend directly via BACKEND_URL
  // env var (default http://127.0.0.1:8000) and ignores baseURL.
  webServer: {
    command: 'npm run dev',
    url: 'http://localhost:5173',
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
  },
});
