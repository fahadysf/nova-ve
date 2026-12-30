// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { Link, LinkStyle } from '$lib/types';

export const CANVAS_APPEARANCE_FIELDS = ['label', 'color', 'style_override'] as const;
type CanvasAppearanceField = (typeof CANVAS_APPEARANCE_FIELDS)[number];
export type CanvasLinkAppearance = Pick<Link, CanvasAppearanceField>;

// A local spread preserves preview provenance. Fresh API and WebSocket
// records cannot carry the symbol, even if their values match the draft.
export const canvasAppearancePreview = Symbol();
export type CanvasPreviewLink = Link & {
  [canvasAppearancePreview]?: { before: CanvasLinkAppearance; draft: CanvasLinkAppearance };
};

export function applySavedLinkAppearance(link: CanvasPreviewLink, patch: CanvasLinkAppearance): Link {
  const next = { ...link, ...patch };
  const preview = next[canvasAppearancePreview];
  if (!preview) return next;
  const before = { ...preview.before };
  const draft = { ...preview.draft };
  for (const field of CANVAS_APPEARANCE_FIELDS) {
    if (!(field in patch)) continue;
    delete before[field];
    delete draft[field];
  }
  if (Object.keys(before).length) next[canvasAppearancePreview] = { before, draft };
  else delete next[canvasAppearancePreview];
  return next;
}

export interface CanvasRevision {
  labId: string;
  revision: number;
}

export interface CanvasLinkAppearanceChange {
  link_id: string;
  style_override?: LinkStyle | null;
  label?: string | null;
  color?: string | null;
}

type Position = { left: number; top: number };
export type CanvasMoveChange = {
  id: number;
  kind: 'node' | 'network';
  before: Position;
  after: Position;
};

export type CanvasHistoryPatch =
  | { kind: 'move'; positions: Array<Position & Pick<CanvasMoveChange, 'kind' | 'id'>> }
  | { kind: 'rename'; id: number; name: string }
  | { kind: 'style'; changes: CanvasLinkAppearanceChange[] };

export interface CanvasAppearanceReceipt {
  revision: number;
  diff: {
    link_appearance: Array<{
      link_id: string;
      field: CanvasAppearanceField;
      before: unknown;
      after: unknown;
    }>;
  };
}

export function canvasHistoryHeaders(guard: CanvasRevision): Record<string, string> {
  return { 'If-Match': String(guard.revision), 'X-Nova-Lab-Id': guard.labId };
}

export function canvasLinkStyle(value: unknown): LinkStyle | null {
  return value === 'orthogonal' || value === 'straight' || value === 'bezier' ? value : null;
}
