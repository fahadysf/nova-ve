// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

type Point = { x: number; y: number };

export interface IndicatorPath {
  length: number;
  pointAt: (distance: number) => Point;
}

export function indicatorPath(path: SVGPathElement, from: Point, to: Point): IndicatorPath | undefined {
  if (typeof path.getTotalLength === 'function' && typeof path.getPointAtLength === 'function') {
    try {
      const length = path.getTotalLength();
      if (Number.isFinite(length)) return { length, pointAt: (distance) => path.getPointAtLength(distance) };
    } catch {
      // A hidden SVG path can be temporarily unmeasurable.
    }
    return undefined;
  }

  // The browser provides the rendered geometry. DOM-only environments can
  // still position the glyphs on the straight fallback.
  const dx = to.x - from.x;
  const dy = to.y - from.y;
  const length = Math.hypot(dx, dy);
  return {
    length,
    pointAt(distance) {
      const fraction = length ? distance / length : 0;
      return { x: from.x + dx * fraction, y: from.y + dy * fraction };
    },
  };
}

const GLYPH_SEPARATION = 14;

export function centerIndicatorPositions(path: IndicatorPath, count: number) {
  const maxSpacing = Math.min(GLYPH_SEPARATION * 2, path.length / Math.max(count, 1));
  let spacing = Math.min(GLYPH_SEPARATION, maxSpacing);

  for (;;) {
    const positions = Array.from({ length: count }, (_, index) => {
      const distance = path.length / 2 + (index - (count - 1) / 2) * spacing;
      return { distance, point: path.pointAt(distance) };
    });
    // Arc distance alone does not separate circles across a tight bend.
    const overlaps = positions.some(({ point }, index) => positions.slice(0, index).some(
      (other) => Math.hypot(point.x - other.point.x, point.y - other.point.y) < GLYPH_SEPARATION - 0.05,
    ));
    if (!overlaps || spacing === maxSpacing) return positions;
    spacing = Math.min(spacing + 2, maxSpacing);
  }
}

export interface EndpointPath {
  path: IndicatorPath;
  atEnd: boolean;
  port: Point;
  limit: number;
  centerPoints: Point[];
}

export const LINK_INDICATOR_GEOMETRY_CONTEXT = 'nova-ve:link-indicator-geometry';

type Listener = (geometry: EndpointPath | undefined) => void;

/** Share path geometry only with ports that subscribe to that link ID. */
export function createLinkIndicatorGeometry() {
  const paths = new Map<string, EndpointPath>();
  const listeners = new Map<string, Set<Listener>>();
  return {
    publish(linkId: string, geometry: EndpointPath) {
      paths.set(linkId, geometry);
      listeners.get(linkId)?.forEach((notify) => notify(geometry));
      return () => {
        if (paths.get(linkId) !== geometry) return;
        paths.delete(linkId);
        listeners.get(linkId)?.forEach((notify) => notify(undefined));
      };
    },
    subscribe(linkId: string, notify: Listener) {
      const group = listeners.get(linkId) ?? new Set<Listener>();
      group.add(notify);
      listeners.set(linkId, group);
      notify(paths.get(linkId));
      return () => {
        group.delete(notify);
        if (group.size === 0) listeners.delete(linkId);
      };
    },
  };
}

export type LinkIndicatorGeometry = ReturnType<typeof createLinkIndicatorGeometry>;

export function endpointIndicatorOffset(
  { path, atEnd, port, limit, centerPoints }: EndpointPath,
  side: 'top' | 'right' | 'bottom' | 'left',
  pillStart: number,
  pillLength: number,
  pillThickness: number,
): Point | undefined {
  const vertical = side === 'top' || side === 'bottom';
  const direction = side === 'left' || side === 'top' ? -1 : 1;
  const pillEnd = pillStart + pillLength;
  function findPosition(clearance: number) {
    const minimum = pillEnd + clearance;
    // A bend or diagonal can keep the badge beside the pill at the usual
    // distance. Follow the line until the badge clears the pill and glyphs.
    for (let distance = minimum; distance <= limit; distance += 1) {
      const point = path.pointAt(atEnd ? path.length - distance : distance);
      const offset = { x: point.x - port.x, y: point.y - port.y };
      const along = direction * (vertical ? offset.y : offset.x);
      const across = Math.abs(vertical ? offset.x : offset.y);
      const clearOfPill = along >= minimum || across >= pillThickness / 2 + clearance;
      if (clearOfPill && centerPoints.every(
        (center) => Math.hypot(point.x - center.x, point.y - center.y) >= GLYPH_SEPARATION,
      )) return offset;
    }
  }

  // Use a 4px gap when possible. Keep the port badge just clear of its
  // pill on constrained routes that still have room for both indicators.
  return findPosition(10) ?? findPosition(6);
}
