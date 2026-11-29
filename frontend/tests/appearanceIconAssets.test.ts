// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// #421 — optional read of uploaded icon artwork for the Appearance editor.
// A missing endpoint (pre-#422) is silent; real failures are reported.
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$lib/api', () => ({
  ApiError: class ApiError extends Error {
    statusCode: number;
    constructor(message: string, statusCode = 0) {
      super(message);
      this.statusCode = statusCode;
    }
  },
  apiRequest: vi.fn(),
}));

import { ApiError, apiRequest } from '$lib/api';
import { fetchAppearanceIconAssets, parseAppearanceIconAssets } from '$lib/services/appearanceIconAssets';

const mockApi = vi.mocked(apiRequest);
const library = {
  icons: [
    { filename: 'Router.svg', media_type: 'image/svg+xml' },
    { filename: 'custom node.png', media_type: 'image/png' },
    { filename: 'Router.svg', media_type: 'image/svg+xml' },
    { filename: 'cam.jpg', media_type: 'image/jpeg' },
    { filename: '../escape.png' },
    { filename: 'slash/x.png' },
    { filename: '.hidden.svg' },
    { filename: 'notes.txt' },
    { filename: '' },
    { filename: 7 },
    'junk',
    null
  ],
  categories: [],
  limits: {}
};

beforeEach(() => {
  mockApi.mockReset();
});

describe('parseAppearanceIconAssets (#421)', () => {
  it('keeps only strictly valid, servable filenames and sorts them', () => {
    expect(parseAppearanceIconAssets(library)).toEqual([
      { filename: 'cam.jpg', mediaType: 'image/jpeg' },
      { filename: 'custom node.png', mediaType: 'image/png' },
      { filename: 'Router.svg', mediaType: 'image/svg+xml' }
    ]);
    expect(parseAppearanceIconAssets({ icons: [] })).toEqual([]);
    for (const bad of [null, undefined, {}, { icons: 'x' }, { icons: {} }, [], 'junk']) {
      expect(parseAppearanceIconAssets(bad), JSON.stringify(bad)).toEqual([]);
    }
  });
});

describe('fetchAppearanceIconAssets (#421)', () => {
  it('reads the library through the shared contract without toasting', async () => {
    mockApi.mockResolvedValue({ code: 200, status: 'success', message: 'ok', data: library });
    await expect(fetchAppearanceIconAssets()).resolves.toEqual({
      status: 'ok',
      icons: [{ filename: 'cam.jpg', mediaType: 'image/jpeg' }, { filename: 'custom node.png', mediaType: 'image/png' }, { filename: 'Router.svg', mediaType: 'image/svg+xml' }]
    });
    expect(mockApi).toHaveBeenCalledWith('/library/icons', { suppressToast: true });
  });

  it('treats only a missing endpoint as the silent pre-#422 fallback', async () => {
    mockApi.mockRejectedValue(new ApiError('Request failed.', 404));
    await expect(fetchAppearanceIconAssets()).resolves.toEqual({ status: 'missing' });
  });

  it.each([
    [403, 'forbidden'],
    [500, 'server error'],
    [503, 'unavailable'],
    [0, 'offline']
  ])('reports a %s (%s) instead of hiding it', async (statusCode) => {
    mockApi.mockRejectedValue(new ApiError('boom', statusCode));
    await expect(fetchAppearanceIconAssets()).resolves.toEqual({ status: 'error' });
  });

  it('reports connectivity failures that are not API errors', async () => {
    mockApi.mockRejectedValue(new TypeError('Failed to fetch'));
    await expect(fetchAppearanceIconAssets()).resolves.toEqual({ status: 'error' });
  });

  it('tolerates a malformed success payload', async () => {
    mockApi.mockResolvedValue({ code: 200, status: 'success', message: 'ok', data: { icons: 'nope' } });
    await expect(fetchAppearanceIconAssets()).resolves.toEqual({ status: 'ok', icons: [] });
  });
});
