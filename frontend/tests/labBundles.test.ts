// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  bundleFilenameForLab,
  bundleNameForFile,
  describeBundleWarning,
  downloadLabBundle,
  importLabBundle,
} from '$lib/services/labBundles';

describe('labBundles (#696)', () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('derives bundle filenames from lab files and uploaded archives', () => {
    expect(bundleFilenameForLab('campus/core.json')).toBe('campus/core-bundle.tar.gz');
    expect(bundleNameForFile('core-bundle.tar.gz')).toBe('core');
    expect(bundleNameForFile('branch.tar')).toBe('branch');
  });

  it('formats mapping warnings for the import summary', () => {
    expect(describeBundleWarning('template_changed:iol->linux')).toContain('iol->linux');
    expect(describeBundleWarning('image_changed')).toBe('Image changed since export');
    expect(describeBundleWarning('template_does_not_declare_nvram_snapshot')).toContain('NVRAM snapshots');
  });

  it('downloads a lab bundle through an object URL and revokes it', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response('archive', { headers: { 'Content-Type': 'application/gzip' } })
    );
    const createUrl = vi.fn(() => 'blob:bundle');
    const revokeUrl = vi.fn();
    vi.stubGlobal('URL', Object.assign(class extends URL {}, {
      createObjectURL: createUrl,
      revokeObjectURL: revokeUrl,
    }));
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    await downloadLabBundle('/alice/core.json', 'core.json');
    await new Promise((resolve) => setTimeout(resolve, 5));

    expect(fetch).toHaveBeenCalledWith('/api/labs/alice/core.json/bundle', expect.objectContaining({ credentials: 'include' }));
    expect(click).toHaveBeenCalledTimes(1);
    expect(revokeUrl).toHaveBeenCalledWith('blob:bundle');
  });

  it('posts multipart bundle imports to /labs/import-bundle', async () => {
    const payload = {
      code: 201,
      status: 'success',
      data: {
        lab: { id: 'lab-new', filename: 'alice/core.json', path: '/alice/core.json', name: 'core', revision: 1 },
        artifact_count: 2,
        node_mapping: [],
      },
    };
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify(payload), { status: 201, headers: { 'Content-Type': 'application/json' } })
    );

    const result = await importLabBundle(new File(['tar'], 'core-bundle.tar.gz'), 'alice');
    expect(result.lab.id).toBe('lab-new');
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/labs/import-bundle');
    expect(init?.method).toBe('POST');
    expect(init?.body).toBeInstanceOf(FormData);
    const form = init?.body as FormData;
    expect(form.get('path')).toBe('alice');
    expect(form.get('name')).toBe('core');
  });
});
