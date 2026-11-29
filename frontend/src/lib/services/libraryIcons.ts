/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Icon library (#422): shared icons that templates reference by filename.
 *
 * Browsing and previewing reuse the authenticated icon endpoint every lab
 * member already loads canvas icons from; uploading and assigning reuse the
 * administrator-only Library endpoints. Nothing here trusts a filename that
 * did not come from the server's own icon list.
 */

import { apiRequest } from '$lib/api';
import type { LibraryIcon, LibraryIconsResponse, LibraryTemplateEdit } from '$lib/types';

const ICON_NAME = /\.(png|svg)$/i;

/** Authenticated URL that serves one registered icon (PNG or SVG). */
export function iconAssetUrl(filename: string): string {
  return `/api/list/icons/${encodeURIComponent(filename)}`;
}

/** Every icon the server lists, with the limits and category defaults. */
export async function loadLibraryIcons(): Promise<LibraryIconsResponse> {
  const response = await apiRequest<LibraryIconsResponse>('/library/icons', { suppressToast: true });
  return response.data;
}

/** Upload one PNG or SVG; the server validates the content and publishes it atomically. */
export async function uploadLibraryIcon(file: File): Promise<LibraryIcon> {
  const body = new FormData();
  body.append('file', file);
  const response = await apiRequest<LibraryIcon>('/library/icons', { method: 'POST', body, suppressToast: true });
  return response.data;
}

/** Why the file cannot be submitted yet, or null when it can. */
export function iconUploadProblem(file: File, limits?: { max_bytes: number } | null): string | null {
  if (!ICON_NAME.test(file.name)) return 'Choose a PNG or SVG file.';
  if (file.size === 0) return 'Choose a non-empty icon file.';
  if (limits && file.size > limits.max_bytes) {
    return `Icons must be ${limits.max_bytes >= 1024 ? `${Math.round(limits.max_bytes / 1024)} KiB` : `${limits.max_bytes} bytes`} or smaller.`;
  }
  return null;
}

/**
 * The edit that moves a template from its current assignment to ``selected``.
 * ``null`` means the category default; unchanged assignments produce no field
 * so unrelated template edits never resend the icon.
 */
export function templateIconChange(
  current: string | null | undefined,
  selected: string | null
): Pick<LibraryTemplateEdit, 'icon'> {
  return current === selected ? {} : { icon: selected };
}

/** Short label for a media type: "SVG", "PNG", or the type itself when unusual. */
export function describeIconKind(mediaType: string): string {
  if (mediaType === 'image/svg+xml') return 'SVG';
  if (mediaType === 'image/png') return 'PNG';
  return mediaType;
}
