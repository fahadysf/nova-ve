// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { NodeCatalogTemplate, NodeData } from '$lib/types';
import { findNodeTemplate } from './nodeCatalogLoader';
import type { NodeBox } from './portLayout';

export interface CanvasNodeSearchResult {
  id: number;
  name: string;
  template: string;
  status: 'Running' | 'Stopped' | 'Starting' | 'Stopping';
}

export function searchCanvasNodes(
  nodes: readonly NodeData[],
  templates: readonly NodeCatalogTemplate[],
  query: string
): CanvasNodeSearchResult[] {
  const term = query.trim().toLowerCase();
  const results: CanvasNodeSearchResult[] = [];
  for (const node of nodes) {
    const template = findNodeTemplate(templates, node)?.name ?? node.template;
    if (
      !node.name.toLowerCase().includes(term) &&
      !node.template.toLowerCase().includes(term) &&
      !template.toLowerCase().includes(term)
    ) continue;

    const status = node.transientStatus === 'starting' ? 'Starting'
      : node.transientStatus === 'stopping' ? 'Stopping'
      : node.status === 2 ? 'Running' : 'Stopped';
    results.push({ id: node.id, name: node.name, template, status });
  }
  return results.sort((left, right) => {
    const startsFirst = Number(right.name.toLowerCase().startsWith(term)) -
      Number(left.name.toLowerCase().startsWith(term));
    return startsFirst || left.name.localeCompare(right.name, undefined, { numeric: true }) || left.id - right.id;
  });
}

export function canvasNodeCenter(box: NodeBox): { x: number; y: number } {
  return { x: box.x + box.w / 2, y: box.y + box.h / 2 };
}

export function canvasHasOpenModal(document: Document): boolean {
  return document.querySelector('dialog[open], [role="dialog"][aria-modal="true"], [role="alertdialog"][aria-modal="true"]') !== null;
}

/** Claim Ctrl/Cmd+F only from the focused pane. Toolbar and form keys stay local. */
export function isCanvasFindShortcut(event: KeyboardEvent, canvas: HTMLElement): boolean {
  if (
    event.key.toLowerCase() !== 'f' || (!event.ctrlKey && !event.metaKey) ||
    event.shiftKey || event.altKey || event.repeat || event.isComposing || event.defaultPrevented
  ) return false;

  const target = event.composedPath()[0] ?? event.target;
  const pane = target === canvas ||
    (target instanceof Element && target.matches('.svelte-flow__pane') && canvas.contains(target));
  const active = canvas.ownerDocument.activeElement;
  return pane && (active === canvas || active === target) && !canvasHasOpenModal(canvas.ownerDocument);
}
