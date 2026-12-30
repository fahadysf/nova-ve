// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { readonly, writable } from 'svelte/store';

/**
 * #799 — collapsing node presentation.
 *
 * Nodes rest as icon squircles and unfold into the full card on hover. The
 * morph progress (`col`: 0 = expanded card, 1 = idle squircle) lives here so
 * the whole canvas can react per frame: TopologyCanvas's geometry pipeline
 * (nodeBox, port placement, edge obstacles) and CustomNode's inline styles
 * all subscribe to this one store, and the tween emits **once per frame**
 * while any node is animating.
 */

/** Side of the resting icon squircle (the card's product height). */
export const COLLAPSE_SIZE = 72;
/** Corner radius of the resting icon squircle — a squircle, not a circle. */
export const COLLAPSE_REST_RADIUS = 16;
/** Expanded icon tile side (the product's h-11 cell). */
export const ICON_TILE_SIZE = 44;
/** Glyph-to-cell ratio: 24px glyph in the product's 44px tile. */
const GLYPH_RATIO = 24 / ICON_TILE_SIZE;

const clamp01 = (v: number): number => Math.min(Math.max(v, 0), 1);

/** nodeId -> morph progress. Mutated in place; emissions carry a copy. */
const cols = new Map<number, number>();
const tweens = new Map<number, { from: number; to: number; start: number; dur: number }>();
let rafId: number | null = null;

export const collapseCols = writable<Map<number, number>>(new Map(cols));
const morphing = writable(false);
export const isMorphing = readonly(morphing);

/** Current morph progress for one node (1 = folded, unknown nodes start folded). */
export function collapseCol(nodeId: number, snapshot: ReadonlyMap<number, number> = cols): number {
  return clamp01(snapshot.get(nodeId) ?? 1);
}

export function isFolded(nodeId: number): boolean {
  return collapseCol(nodeId) > 0.5;
}

/** Glyph size for a cell of `cellPx` — proportional, 24px at the 44px tile. */
export function glyphSize(cellPx: number): number {
  return cellPx * GLYPH_RATIO;
}

/** Interpolate a full-size box dimension down to the resting squircle. */
export function collapseLerp(full: number, col: number): number {
  return full + (COLLAPSE_SIZE - full) * clamp01(col);
}

/**
 * Start (or replace) the tween for one node. `dur` 0 snaps on the next frame;
 * tests call {@link flushCollapse} to complete everything synchronously.
 */
export function setCollapseTarget(nodeId: number, to: number, dur = 300): void {
  const target = clamp01(to);
  if (typeof window === 'undefined') {
    cols.set(nodeId, target);
    collapseCols.set(new Map(cols));
    return;
  }
  if (tweens.has(nodeId)) {
    const running = tweens.get(nodeId)!;
    // Already heading to this target: let the running timeline finish instead
    // of restarting it on every hover tick.
    if (Math.abs(running.to - target) < 0.0005) return;
    // Reverse: a fresh timeline from the *current* value. Reusing the old
    // start would apply the old eased position to the new range and snap.
    tweens.set(nodeId, { from: collapseCol(nodeId), to: target, start: performance.now(), dur });
    if (rafId === null) rafId = requestAnimationFrame(step);
    return;
  }
  // Already at rest at the target: no tween, no per-frame churn.
  if (Math.abs(target - collapseCol(nodeId)) < 0.0005) return;
  tweens.set(nodeId, { from: collapseCol(nodeId), to: target, start: performance.now(), dur });
  morphing.set(true);
  if (rafId === null) rafId = requestAnimationFrame(step);
}

function step(now: number): void {
  rafId = null;
  let active = false;
  for (const [id, tw] of tweens) {
    const t = tw.dur <= 0 ? 1 : Math.min(1, (now - tw.start) / tw.dur);
    const eased = t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
    cols.set(id, tw.from + (tw.to - tw.from) * eased);
    if (t >= 1) tweens.delete(id);
    else active = true;
  }
  collapseCols.set(new Map(cols));
  if (active) rafId = requestAnimationFrame(step);
  else morphing.set(false);
}

/** Tests / SSR: complete every running tween synchronously and emit once. */
export function flushCollapse(): void {
  if (rafId !== null) {
    cancelAnimationFrame(rafId);
    rafId = null;
  }
  for (const [id, tw] of tweens) cols.set(id, tw.to);
  tweens.clear();
  collapseCols.set(new Map(cols));
  morphing.set(false);
}

/** Snap nodes back to the folded rest state (lab open / node added). */
export function foldNodes(nodeIds: number[]): void {
  for (const id of nodeIds) {
    tweens.delete(id);
    cols.set(id, 1);
  }
  collapseCols.set(new Map(cols));
  morphing.set(tweens.size > 0);
}

/** Forget a node entirely (deleted from the lab). */
export function forgetCollapse(nodeId: number): void {
  tweens.delete(nodeId);
  cols.delete(nodeId);
  collapseCols.set(new Map(cols));
  morphing.set(tweens.size > 0);
}
