<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { getContext, onDestroy, tick } from 'svelte';
  import {
    defaultScheduler,
    type Obstacle,
    type PortRef,
    type RouteRequest,
    type RouteResult,
    type Style,
  } from '$lib/services/router';
  import {
    centerIndicatorPositions,
    indicatorPath,
    LINK_INDICATOR_GEOMETRY_CONTEXT,
    type IndicatorPath,
    type LinkIndicatorGeometry,
  } from '$lib/services/linkIndicatorGeometry';
  import type { LinkStyle } from '$lib/types';
  import { labState } from '$lib/stores/labState';
  import { captureSession } from '$lib/services/captureSession';
  import {
    edgeAccessibleName,
    edgeEndpoints,
    edgeIndicators,
    LINK_EDGE_KEYBOARD_CONTEXT,
    type EdgeEndpointRef,
    type EdgeIndicatorState,
    type LinkEdgeKeyboard,
  } from '$lib/services/linkRuntime';

  // SvelteFlow edge props (subset we use).
  export let id: string;
  export let sourceX: number;
  export let sourceY: number;
  export let targetX: number;
  export let targetY: number;
  export let sourcePosition: 'top' | 'right' | 'bottom' | 'left' = 'right';
  export let targetPosition: 'top' | 'right' | 'bottom' | 'left' = 'left';
  export let style: string | undefined = undefined;
  export let markerEnd: string | undefined = undefined;
  export let markerStart: string | undefined = undefined;
  export let label: string | undefined = undefined;
  export let labelStyle: string | undefined = undefined;
  /** Carrier for v2 link metadata. May contain `style_override` and `obstacles`. */
  export let data: {
    style_override?: LinkStyle | null;
    default_style?: LinkStyle;
    obstacles?: Obstacle[];
    lane_offset?: number;
    lane_axis?: RouteRequest['laneAxis'];
    parallel_peer?: boolean;
    divergent?: boolean;
    last_checked?: string | null;
    endpoints?: EdgeEndpointRef[];
  } & EdgeIndicatorState | undefined = undefined;

  const keyboard = getContext<LinkEdgeKeyboard | undefined>(LINK_EDGE_KEYBOARD_CONTEXT);

  const indicatorGeometry = getContext<LinkIndicatorGeometry | undefined>(LINK_INDICATOR_GEOMETRY_CONTEXT);
  let visiblePath: SVGPathElement;
  let measuredPath: IndicatorPath | undefined;
  let glyphPositions: ReturnType<typeof centerIndicatorPositions> = [];
  let pathRevision = 0;
  let releaseEndpoints: (() => void)[] = [];
  let result: RouteResult | null = null;
  let lastRoute: RouteRequest | undefined;
  const noObstacles: Obstacle[] = [];

  $: from = {
    x: sourceX,
    y: sourceY,
    side: sourcePosition,
  } satisfies PortRef;
  $: to = {
    x: targetX,
    y: targetY,
    side: targetPosition,
  } satisfies PortRef;
  $: obstacles = data?.obstacles ?? noObstacles;
  $: routeStyle = data?.style_override ?? data?.default_style ?? 'orthogonal';
  $: updateRoute(from, to, obstacles, routeStyle, data?.lane_offset ?? 0, data?.lane_axis);

  function samePort(a: PortRef, b: PortRef): boolean {
    return a.x === b.x && a.y === b.y && a.side === b.side;
  }

  function sameObstacles(a: Obstacle[], b: Obstacle[]): boolean {
    if (a === b) return true;
    if (a.length !== b.length) return false;
    for (let index = 0; index < a.length; index++) {
      const left = a[index];
      const right = b[index];
      if (left !== right &&
        (left.x !== right.x || left.y !== right.y || left.w !== right.w || left.h !== right.h)) {
        return false;
      }
    }
    return true;
  }

  function updateRoute(
    from: PortRef,
    to: PortRef,
    obstacles: Obstacle[],
    style: Style,
    laneOffset: number,
    laneAxis: RouteRequest['laneAxis'],
  ): void {
    // Projection publishes immutable geometry. Reuse references when possible
    // and compare coordinates when a lab update supplies equivalent boxes.
        if (lastRoute && style === lastRoute.style &&
      laneOffset === lastRoute.laneOffset && laneAxis === lastRoute.laneAxis &&
      samePort(from, lastRoute.from) && samePort(to, lastRoute.to) &&
      sameObstacles(obstacles, lastRoute.obstacles)) return;

    lastRoute = { from, to, obstacles, style, laneOffset, laneAxis };
    void scheduleRoute(lastRoute);
  }

  async function scheduleRoute(request: RouteRequest) {
    try {
      const r = await defaultScheduler.route(id, request);
      if (request === lastRoute) result = r;
    } catch (err) {
      if (request !== lastRoute || (err instanceof DOMException && err.name === 'AbortError')) {
        return;
      }
      // Fall back to a straight line; never throw out of the edge component.
      const { from, to } = request;
      result = {
        d: `M ${from.x},${from.y} L ${to.x},${to.y}`,
        bends: 0,
        lengthPx: Math.hypot(to.x - from.x, to.y - from.y),
      };
    }
  }

  onDestroy(() => {
    lastRoute = undefined;
    defaultScheduler.cancel(id);
    pathRevision++;
    releaseEndpoints.forEach((release) => release());
  });

  $: dAttr = result?.d ?? `M ${from.x},${from.y} L ${to.x},${to.y}`;
  $: midX = result?.labelPosition?.x ?? (from.x + to.x) / 2;
  $: midY = result?.labelPosition?.y ?? (from.y + to.y) / 2;
  // #473: a capture running on one of this edge's endpoints (same lab).
  $: capturing = (() => {
    const session = $captureSession;
    if (!session || session.status !== 'capturing') return false;
    if (session.target.labPath !== ($labState.labId ?? '')) return false;
    return (data?.endpoints ?? []).some(
      (entry) => entry.node_id === session.target.nodeId && entry.interface_index === session.target.interfaceIndex
    );
  })();
  $: indicators = edgeIndicators(data, capturing);
  $: accessibleName = (() => {
    const base = edgeAccessibleName(edgeEndpoints({ id, data: data as Record<string, unknown> | undefined }, $labState));
    const states = indicators.map((entry) => entry.text);
    return states.length ? `${base}. ${states.join('. ')}` : base;
  })();
  $: measureIndicatorPath(visiblePath, dAttr, from, to, indicators.length, data?.endpoints);
  // Keep a custom label readable beside the indicator cluster.
  function positionLabel(path: IndicatorPath | undefined, x: number, y: number) {
    if (!path) return { x, y, anchor: 'middle' };
    const center = path.pointAt(path.length / 2);
    const before = path.pointAt(Math.max(0, path.length / 2 - 7));
    const after = path.pointAt(Math.min(path.length, path.length / 2 + 7));
    return Math.abs(after.y - before.y) > Math.abs(after.x - before.x)
      ? { x: center.x + 13, y: center.y, anchor: 'start' }
      : { x: center.x, y: center.y - 14, anchor: 'middle' };
  }

  $: labelPosition = label ? positionLabel(measuredPath, midX, midY) : undefined;

  async function measureIndicatorPath(
    element: SVGPathElement | undefined,
    d: string,
    from: PortRef,
    to: PortRef,
    count: number,
    endpoints: EdgeEndpointRef[] | undefined,
  ) {
    const revision = ++pathRevision;
    if (element && count) {
      // The reactive route can change before Svelte writes the new d attribute.
      await tick();
      if (revision !== pathRevision || element.getAttribute('d') !== d) return;
    }
    releaseEndpoints.forEach((release) => release());
    releaseEndpoints = [];
    measuredPath = element && count ? indicatorPath(element, from, to) : undefined;
    glyphPositions = measuredPath ? centerIndicatorPositions(measuredPath, count) : [];
    if (!measuredPath || !indicatorGeometry || !endpoints) return;
    const path = measuredPath;
    const centerPoints = glyphPositions.map(({ point }) => point);
    endpoints.forEach(({ link_id }, index) => {
      releaseEndpoints.push(indicatorGeometry.publish(link_id, {
        path,
        atEnd: index === 1,
        port: index === 1 ? to : from,
        limit: glyphPositions[0].distance,
        centerPoints,
      }));
    });
  }

  let hovered = false;
  let focused = false;

  function handleKeyDown(event: KeyboardEvent) {
    if (!keyboard) return;
    const target = event.currentTarget as Element;
    if (event.key === 'Enter' || event.key === ' ' || event.key === 'Spacebar') {
      event.preventDefault();
      event.stopPropagation();
      keyboard.activate(id, target);
    } else if (event.key === 'ContextMenu' || (event.key === 'F10' && event.shiftKey)) {
      event.preventDefault();
      event.stopPropagation();
      keyboard.openMenu(id, target);
    }
  }

  // Append a wider stroke-width to the existing inline style on hover.
  // Inline-style declarations later in the string win, so appending
  // ``; stroke-width: Npx`` cleanly overrides whatever width
  // canvasEdges.ts set. ``Math.max(base + 2, 4)`` guarantees a
  // visible bump even on already-thick lines without shrinking them.
  function boldenStyle(baseStyle: string | undefined): string {
    const base = baseStyle ?? '';
    const match = base.match(/stroke-width:\s*([\d.]+)px/);
    const baseWidth = match ? parseFloat(match[1]) : 1;
    const boldWidth = Math.max(baseWidth + 2, 4);
    return `${base}; stroke-width: ${boldWidth}px`;
  }

  $: visibleStyle = hovered || focused ? boldenStyle(style) : (style ?? '');
</script>

<!-- Invisible 8-unit hit area: ``pointer-events: stroke`` confines
     hits to the ~±4px region around the line (roughly the 3px proximity
     requested), and ``vector-effect: non-scaling-stroke`` keeps that
     tolerance in screen pixels at any zoom level. Mouse enter/leave on
     this path drives the hover state used to bolden the visible line.
     Click events bubble up to svelte-flow's edge wrapper for selection.
     #473: it is also the edge's keyboard tab stop (see LinkEdgeKeyboard). -->
{#if keyboard}
  <path
    class="nv-link-edge-hitbox"
    d={dAttr}
    fill="none"
    stroke="transparent"
    stroke-width={data?.parallel_peer ? 10 : 8}
    vector-effect={data?.parallel_peer ? undefined : 'non-scaling-stroke'}
    pointer-events="stroke"
    role="button"
    tabindex="0"
    aria-label={accessibleName}
    aria-keyshortcuts="Enter Shift+F10"
    data-link-edge-focus={id}
    on:pointerenter={() => (hovered = true)}
    on:pointerleave={() => (hovered = false)}
    on:focus={() => (focused = true)}
    on:blur={() => (focused = false)}
    on:keydown={handleKeyDown}
  />
{:else}
  <!-- svelte-ignore a11y_no_static_element_interactions -->
  <path
    class="nv-link-edge-hitbox"
    d={dAttr}
    fill="none"
    stroke="transparent"
    stroke-width={data?.parallel_peer ? 10 : 8}
    vector-effect={data?.parallel_peer ? undefined : 'non-scaling-stroke'}
    pointer-events="stroke"
    aria-hidden="true"
    on:pointerenter={() => (hovered = true)}
    on:pointerleave={() => (hovered = false)}
  />
{/if}

{#if focused}
  <path
    class="nv-link-edge-focus-ring"
    d={dAttr}
    fill="none"
    stroke="var(--border-focus)"
    stroke-width="6"
    stroke-opacity="0.45"
    vector-effect="non-scaling-stroke"
    pointer-events="none"
    aria-hidden="true"
    data-testid="link-edge-focus-ring"
  />
{/if}

<path
  bind:this={visiblePath}
  {id}
  class="svelte-flow__edge-path"
  class:nv-link-edge-hovered={hovered}
  d={dAttr}
  style={visibleStyle}
  marker-start={markerStart}
  marker-end={markerEnd}
  fill="none"
  pointer-events="none"
/>

{#if label && labelPosition}
  <text
    x={labelPosition.x}
    y={labelPosition.y}
    text-anchor={labelPosition.anchor}
    dominant-baseline="middle"
    style={labelStyle ?? ''}
    class="svelte-flow__edge-label"
  >
    {label}
  </text>
{/if}

<!-- #473: status glyphs in canvas precedence (missing attachment alone;
     else carrier down, capturing, impaired). Each glyph has a distinct
     shape and a text equivalent (<title> + aria-label), so the state
     reads without color. -->
{#each indicators as indicator, index (indicator.kind)}
  {@const position = glyphPositions[index]?.point ?? { x: (from.x + to.x) / 2, y: (from.y + to.y) / 2 }}
  <g
    class="nv-link-edge-indicator nv-link-edge-indicator-{indicator.kind}"
    data-testid={indicator.kind === 'divergent' ? 'divergent-glyph' : `edge-indicator-${indicator.kind}`}
    data-indicator={indicator.kind}
    role="img"
    aria-label={indicator.text}
    transform={`translate(${position.x}, ${position.y})`}
  >
    <title>{indicator.text}</title>
    {#if indicator.kind !== 'divergent' && indicator.kind !== 'orphan'}
      <circle r="6.5" class="nv-link-edge-indicator-bg" />
    {/if}
    <text
      text-anchor="middle"
      dominant-baseline="central"
      class="nv-link-edge-indicator-glyph"
    >{indicator.glyph}</text>
  </g>
{/each}

<style>
  .nv-link-edge-hitbox {
    cursor: pointer;
    outline: none;
  }
  .nv-link-edge-indicator {
    pointer-events: all;
  }
  .nv-link-edge-indicator-bg {
    fill: var(--surface-2);
    stroke: var(--border-strong);
    stroke-width: 1;
  }
  .nv-link-edge-indicator-glyph {
    font-size: 10px;
    font-weight: 700;
    fill: var(--fg-1);
  }
  .nv-link-edge-indicator-divergent .nv-link-edge-indicator-glyph {
    fill: var(--edge-divergent);
    font-size: 14px;
  }
  .nv-link-edge-indicator-orphan .nv-link-edge-indicator-glyph {
    fill: var(--edge-warning);
    font-size: 14px;
  }
  .nv-link-edge-indicator-down .nv-link-edge-indicator-glyph {
    fill: var(--red-400);
  }
  .nv-link-edge-indicator-capturing .nv-link-edge-indicator-glyph {
    fill: var(--sky-500);
  }
  .nv-link-edge-indicator-impaired .nv-link-edge-indicator-glyph {
    fill: var(--amber-300);
  }
  .svelte-flow__edge-path {
    transition: stroke-width 120ms ease-out;
  }
</style>
