import { afterEach, describe, expect, it, vi } from 'vitest';
import { apiRequest } from '$lib/api';
import {
  describeIconKind,
  iconAssetUrl,
  iconUploadProblem,
  loadLibraryIcons,
  templateIconChange,
  uploadLibraryIcon
} from '$lib/services/libraryIcons';
import { toastStore } from '$lib/stores/toasts';
import type { LibraryIcon, LibraryIconsResponse } from '$lib/types';

vi.mock('$lib/api', () => ({ apiRequest: vi.fn() }));
vi.mock('$lib/stores/toasts', () => ({ toastStore: { push: vi.fn() } }));

const catalog: LibraryIconsResponse = {
  icons: [
    {
      filename: 'cloud router.svg',
      media_type: 'image/svg+xml',
      size: 412,
      width: 24,
      height: 24,
      mtime_iso: '2026-11-29 06:53',
      used_by: [{ type: 'qemu', key: 'csr', name: 'CSR 1000v' }]
    }
  ],
  categories: [{ icon_type: 'router', filename: 'Router.png' }],
  limits: { max_bytes: 262144, max_dimension: 1024, formats: ['image/png', 'image/svg+xml'] }
};

function png(name: string, size = 32): File {
  return new File([new Uint8Array(size)], name, { type: 'image/png' });
}

afterEach(() => vi.clearAllMocks());

describe('library icon service (#422)', () => {
  it('builds the authenticated icon URL for any safe filename', () => {
    expect(iconAssetUrl('cloud router.svg')).toBe('/api/list/icons/cloud%20router.svg');
    expect(iconAssetUrl('Switch.png')).toBe('/api/list/icons/Switch.png');
  });

  it('lists icons without toasting so the page can show its own error', async () => {
    vi.mocked(apiRequest).mockResolvedValue({ code: 200, status: 'success', message: '', data: catalog });
    await expect(loadLibraryIcons()).resolves.toEqual(catalog);
    expect(apiRequest).toHaveBeenCalledWith('/library/icons', expect.objectContaining({ suppressToast: true }));
    expect(toastStore.push).not.toHaveBeenCalled();
  });

  it('uploads the file as multipart under the icon field', async () => {
    const uploaded: LibraryIcon = { ...catalog.icons[0], filename: 'new.png', media_type: 'image/png' };
    vi.mocked(apiRequest).mockResolvedValue({ code: 200, status: 'success', message: '', data: uploaded });
    const file = png('new.png');
    await expect(uploadLibraryIcon(file)).resolves.toEqual(uploaded);
    const [path, options] = vi.mocked(apiRequest).mock.calls[0];
    expect(path).toBe('/library/icons');
    expect(options?.method).toBe('POST');
    expect(options?.suppressToast).toBe(true);
    expect((options?.body as FormData).get('file')).toBe(file);
  });

  it('explains unsupported and oversized files before they are submitted', () => {
    const limits = { max_bytes: 262144 };
    expect(iconUploadProblem(png('fine.png'), limits)).toBeNull();
    expect(iconUploadProblem(new File(['<svg/>'], 'fine.svg', { type: 'image/svg+xml' }), limits)).toBeNull();
    expect(iconUploadProblem(new File(['x'], 'photo.JPG'), limits)).toMatch(/PNG or SVG/);
    expect(iconUploadProblem(png('no-extension'), limits)).toMatch(/PNG or SVG/);
    expect(iconUploadProblem(png('big.png', 262145), limits)).toMatch(/256 KiB or smaller/);
    expect(iconUploadProblem(png('empty.png', 0), limits)).toMatch(/non-empty/);
    // Without server limits the size is left to the server's own error.
    expect(iconUploadProblem(png('big.png', 262145))).toBeNull();
  });

  it('submits an icon change only when the assignment differs', () => {
    expect(templateIconChange(null, null)).toEqual({});
    expect(templateIconChange('cloud router.svg', 'cloud router.svg')).toEqual({});
    expect(templateIconChange(null, 'cloud router.svg')).toEqual({ icon: 'cloud router.svg' });
    expect(templateIconChange('cloud router.svg', null)).toEqual({ icon: null });
    // An unresolved template icon is not an assignment: choosing it is a change.
    expect(templateIconChange(undefined, 'a.png')).toEqual({ icon: 'a.png' });
  });

  it('labels icon kinds for people, not MIME types', () => {
    expect(describeIconKind('image/svg+xml')).toBe('SVG');
    expect(describeIconKind('image/png')).toBe('PNG');
    expect(describeIconKind('image/webp')).toBe('image/webp');
  });
});
