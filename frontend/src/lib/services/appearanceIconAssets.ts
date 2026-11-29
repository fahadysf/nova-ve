/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

import { ApiError, apiRequest } from '$lib/api';
import { parseIconRef } from '$lib/services/nodeIcons';

/*
 * Uploaded icon artwork for the Appearance editor (#421, read-only). This
 * module is deliberately separate from ``services/libraryIcons`` so the
 * upload/template helpers of #422 cannot collide with it; both consume the
 * same HTTP contract:
 *
 *   GET /api/library/icons → { code, status, message,
 *                             data: { icons: [{ filename, media_type, … }],
 *                                     categories, limits } }
 *
 * Icons are served through the existing authenticated route
 * /api/list/icons/{filename}, the same URL the canvas uses.
 *
 * Only a missing endpoint (404 before #422 ships) is a silent "nothing
 * offered" fallback. Real failures — 403, 5xx, no connectivity — are
 * reported so the picker can say so instead of hiding uploaded artwork.
 */
export interface AppearanceIconAsset {
  filename: string;
  mediaType: string;
}

export type AppearanceIconAssetsResult =
  | { status: 'ok'; icons: AppearanceIconAsset[] }
  /** The library endpoint does not exist yet (pre-#422): no artwork offered. */
  | { status: 'missing' }
  /** The endpoint answered with an error or could not be reached. */
  | { status: 'error' };

/** Validate a library payload; malformed entries are dropped, never thrown. */
export function parseAppearanceIconAssets(data: unknown): AppearanceIconAsset[] {
  const icons = (data as { icons?: unknown } | null)?.icons;
  if (!Array.isArray(icons)) return [];
  const byFilename = new Map<string, AppearanceIconAsset>();
  for (const entry of icons) {
    if (!entry || typeof entry !== 'object') continue;
    const { filename, media_type: mediaType } = entry as { filename?: unknown; media_type?: unknown };
    if (typeof filename !== 'string') continue;
    // Same strict filename rule and extensions as every other asset
    // reference, so only servable artwork is ever offered.
    if (!parseIconRef(`asset:${filename}`)) continue;
    if (!byFilename.has(filename)) {
      byFilename.set(filename, { filename, mediaType: typeof mediaType === 'string' ? mediaType : '' });
    }
  }
  return [...byFilename.values()].sort((a, b) => a.filename.localeCompare(b.filename));
}

/** Read-only list of registered artwork; never throws. */
export async function fetchAppearanceIconAssets(): Promise<AppearanceIconAssetsResult> {
  try {
    const response = await apiRequest<unknown>('/library/icons', { suppressToast: true });
    return { status: 'ok', icons: parseAppearanceIconAssets(response.data) };
  } catch (error) {
    return error instanceof ApiError && error.statusCode === 404 ? { status: 'missing' } : { status: 'error' };
  }
}
