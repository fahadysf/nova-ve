// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Library Icons page (#422) — /library/icons:
 *
 * 1. lists every registered icon with a safe <img> preview, kind, dimensions,
 *    size, and "Used by" reference chips, plus the derived limits line and the
 *    read-only category defaults reference;
 * 2. search filters by filename;
 * 3. uploading pre-flights locally, shows pre-flight and server failures
 *    inline (role=alert, no toast), and on success toasts and refreshes;
 * 4. load failures expose a Retry, the empty library explains how to upload,
 *    and broken previews degrade to a placeholder.
 */

import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const loadLibraryIcons = vi.fn();
const uploadLibraryIcon = vi.fn();

vi.mock('$lib/services/libraryIcons', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/libraryIcons')>();
  return {
    ...actual,
    // Pure helpers (iconAssetUrl, iconUploadProblem, describeIconKind) stay
    // real so the page is exercised against actual service semantics.
    loadLibraryIcons: (...args: unknown[]) => loadLibraryIcons(...args),
    uploadLibraryIcon: (...args: unknown[]) => uploadLibraryIcon(...args),
  };
});

import IconsPage from '../src/routes/(shell)/library/icons/+page.svelte';
import { NAV_SECTIONS } from '$lib/components/shell/nav';
import { toastStore } from '$lib/stores/toasts';
import { authStore } from '$lib/stores/session';
import type { LibraryIcon, LibraryIconsResponse } from '$lib/types';

const CLOUD_ROUTER: LibraryIcon = {
  filename: 'cloud router.svg',
  media_type: 'image/svg+xml',
  size: 412,
  width: 24,
  height: 24,
  mtime_iso: '2026-11-29 06:53',
  used_by: [{ type: 'qemu', key: 'csr', name: 'CSR 1000v' }],
};

const SWITCH_PNG: LibraryIcon = {
  filename: 'Switch.png',
  media_type: 'image/png',
  size: 1180,
  width: 64,
  height: null,
  mtime_iso: null,
  used_by: [],
};

const ICONS: LibraryIcon[] = [CLOUD_ROUTER, SWITCH_PNG];

function catalog(icons: LibraryIcon[] = ICONS): LibraryIconsResponse {
  return {
    icons,
    categories: [
      { icon_type: 'router', filename: 'Router.png' },
      { icon_type: 'switch', filename: 'Switch.png' },
    ],
    limits: { max_bytes: 262144, max_dimension: 1024, formats: ['image/png', 'image/svg+xml'] },
  };
}

let toast: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  // Uploading is administrator-only, like the rest of the Library management pages.
  authStore.setUser({ username: 'admin', role: 'admin', email: '', name: '' } as never);
  loadLibraryIcons.mockReset();
  loadLibraryIcons.mockResolvedValue(catalog());
  uploadLibraryIcon.mockReset();
  toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
});

afterEach(() => {
  toast.mockRestore();
});

describe('Library Icons page (#422)', () => {
  it('lists icons with previews, metadata, references, and the derived limits line', async () => {
    render(IconsPage);

    const row = within(await screen.findByTestId('icon-row-cloud router.svg'));
    const preview = row.getByTestId('icon-preview-cloud router.svg');
    expect(preview.querySelector('img')).toHaveAttribute('src', '/api/list/icons/cloud%20router.svg');
    expect(preview.querySelector('img')).toHaveAttribute('alt', '');
    expect(row.getByText('cloud router.svg')).toBeInTheDocument();
    expect(row.getByText('SVG')).toBeInTheDocument();
    expect(row.getByText('24×24')).toBeInTheDocument();
    expect(row.getByText('412 B')).toBeInTheDocument();

    // Used-by chips carry the template name; the type/key live in the title.
    const chip = row.getByText('CSR 1000v');
    expect(chip).toHaveAttribute('title', 'template csr (qemu)');

    const unreferenced = within(screen.getByTestId('icon-row-Switch.png'));
    expect(unreferenced.getByText('unreferenced')).toBeInTheDocument();
    expect(unreferenced.getByText('PNG')).toBeInTheDocument();
    expect(unreferenced.getByText('—')).toBeInTheDocument();

    expect(screen.getByTestId('icons-limits')).toHaveTextContent('PNG or SVG, up to 256 KiB, 1024×1024 px');
    expect(screen.getByTestId('icons-help')).toHaveTextContent(/click Edit, and choose it next to Icon category/);
  });

  it('shows the category defaults as read-only reference', async () => {
    render(IconsPage);

    const reference = await screen.findByTestId('icon-categories');
    expect(reference).toHaveTextContent('router → Router.png');
    expect(reference).toHaveTextContent('switch → Switch.png');
    // Read-only reference: no delete or upload affordances inside it.
    expect(within(reference).queryByRole('button')).toBeNull();
  });

  it('filters the list by filename search', async () => {
    render(IconsPage);
    await screen.findByTestId('icon-row-cloud router.svg');

    await fireEvent.input(screen.getByTestId('icons-search'), { target: { value: 'switch' } });
    expect(screen.getByTestId('icon-row-Switch.png')).toBeInTheDocument();
    expect(screen.queryByTestId('icon-row-cloud router.svg')).toBeNull();

    await fireEvent.input(screen.getByTestId('icons-search'), { target: { value: 'nothing-matches' } });
    expect(screen.getByTestId('icons-empty')).toBeInTheDocument();

    await fireEvent.input(screen.getByTestId('icons-search'), { target: { value: 'CLOUD ' } });
    expect(screen.getByTestId('icon-row-cloud router.svg')).toBeInTheDocument();
  });

  it('pre-flights rejected files inline without calling the service', async () => {
    render(IconsPage);
    await screen.findByTestId('icon-row-cloud router.svg');

    await fireEvent.click(screen.getByTestId('icons-upload'));
    await fireEvent.change(screen.getByTestId('icon-file-input'), {
      target: { files: [new File(['x'], 'logo.jpg', { type: 'image/jpeg' })] },
    });
    expect(await screen.findByRole('alert')).toHaveTextContent('Choose a PNG or SVG file.');

    await fireEvent.change(screen.getByTestId('icon-file-input'), {
      target: { files: [new File([new Uint8Array(262145)], 'big.png', { type: 'image/png' })] },
    });
    expect(await screen.findByRole('alert')).toHaveTextContent('256 KiB or smaller');
    expect(uploadLibraryIcon).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  it('uploads a chosen file, toasts, and refreshes the list', async () => {
    const icons = [...ICONS];
    const fresh: LibraryIcon = {
      filename: 'new.png',
      media_type: 'image/png',
      size: 64,
      width: 16,
      height: 16,
      mtime_iso: '2026-11-29 09:00',
      used_by: [],
    };
    loadLibraryIcons.mockImplementation(async () => catalog(icons));
    uploadLibraryIcon.mockImplementation(async (file: File) => {
      expect(file.name).toBe('new.png');
      icons.push(fresh);
      return fresh;
    });

    render(IconsPage);
    await screen.findByTestId('icon-row-cloud router.svg');
    expect(loadLibraryIcons).toHaveBeenCalledTimes(1);

    await fireEvent.click(screen.getByTestId('icons-upload'));
    await fireEvent.change(screen.getByTestId('icon-file-input'), {
      target: { files: [new File(['png!'], 'new.png', { type: 'image/png' })] },
    });

    await waitFor(() => expect(loadLibraryIcons).toHaveBeenCalledTimes(2));
    expect(screen.getByTestId('icon-row-new.png')).toBeInTheDocument();
    expect(toast).toHaveBeenCalledWith('Icon new.png uploaded.', 'success');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('accepts a file dropped on the list area', async () => {
    render(IconsPage);
    await screen.findByTestId('icon-row-cloud router.svg');

    uploadLibraryIcon.mockResolvedValueOnce(CLOUD_ROUTER);
    await fireEvent.drop(screen.getByTestId('icons-panel'), {
      dataTransfer: { files: [new File(['<svg/>'], 'dropped.svg', { type: 'image/svg+xml' })] },
    });

    await waitFor(() =>
      expect(uploadLibraryIcon).toHaveBeenCalledWith(expect.objectContaining({ name: 'dropped.svg' }))
    );
  });

  it('shows the server rejection inline and keeps the file retryable', async () => {
    render(IconsPage);
    await screen.findByTestId('icon-row-cloud router.svg');

    uploadLibraryIcon.mockRejectedValueOnce(new Error('An icon named cloud router.svg already exists.'));
    await fireEvent.change(screen.getByTestId('icon-file-input'), {
      target: { files: [new File(['<svg/>'], 'cloud router.svg', { type: 'image/svg+xml' })] },
    });
    expect(await screen.findByRole('alert')).toHaveTextContent('An icon named cloud router.svg already exists.');
    expect(toast).not.toHaveBeenCalled();

    // A corrected retry succeeds — the inline error clears.
    uploadLibraryIcon.mockResolvedValueOnce(CLOUD_ROUTER);
    await fireEvent.change(screen.getByTestId('icon-file-input'), {
      target: { files: [new File(['<svg/>'], 'cloud router.svg', { type: 'image/svg+xml' })] },
    });
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
  });

  it('exposes a load error with Retry', async () => {
    loadLibraryIcons.mockRejectedValueOnce(new Error('Unable to reach the API.'));
    render(IconsPage);

    expect(await screen.findByRole('alert')).toHaveTextContent('Unable to reach the API.');
    expect(screen.queryByTestId('icon-row-cloud router.svg')).toBeNull();

    await fireEvent.click(screen.getByTestId('icons-retry'));
    expect(await screen.findByTestId('icon-row-cloud router.svg')).toBeInTheDocument();
  });

  it('reports the loading state before the first list arrives', async () => {
    loadLibraryIcons.mockReturnValue(new Promise(() => {}));
    render(IconsPage);

    expect(await screen.findByTestId('icons-loading')).toBeInTheDocument();
  });

  it('explains how to upload when the library is empty', async () => {
    loadLibraryIcons.mockResolvedValue(catalog([]));
    render(IconsPage);

    const empty = await screen.findByTestId('icons-empty');
    expect(empty).toHaveTextContent(/No icons uploaded yet/);
    expect(empty).toHaveTextContent(/Upload icon/);
  });

  it('falls back to a placeholder when a preview fails to load', async () => {
    render(IconsPage);

    const preview = await screen.findByTestId('icon-preview-cloud router.svg');
    await fireEvent.error(preview.querySelector('img')!);
    expect(preview.querySelector('img')).toBeNull();
    expect(preview.querySelector('svg')).toBeTruthy();
    expect(screen.getByText('Preview unavailable')).toBeInTheDocument();
  });

  it('adds an admin-only Icons entry to the Library nav section', () => {
    const library = NAV_SECTIONS.find((section) => section.title === 'Library');
    expect(library?.adminOnly).toBe(true);
    const entry = library?.items.find((item) => item.href === '/library/icons');
    expect(entry?.label).toBe('Icons');
  });

  it('lets a signed-in non-administrator browse but offers no upload', async () => {
    authStore.setUser({ username: 'trainee', role: 'user', email: '', name: '' } as never);
    loadLibraryIcons.mockResolvedValue(catalog([]));
    render(IconsPage);

    const empty = await screen.findByTestId('icons-empty');
    expect(empty).toHaveTextContent(/No icons uploaded yet/);
    expect(empty).not.toHaveTextContent(/Upload icon/);
    expect(screen.queryByTestId('icons-upload')).toBeNull();
    expect(screen.queryByTestId('icon-file-input')).toBeNull();

    // A dropped file is ignored rather than sent to the admin-only endpoint.
    await fireEvent.drop(screen.getByTestId('icons-panel'), {
      dataTransfer: { files: [new File(['<svg/>'], 'dropped.svg', { type: 'image/svg+xml' })] },
    });
    expect(uploadLibraryIcon).not.toHaveBeenCalled();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
