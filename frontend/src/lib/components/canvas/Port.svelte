<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { createEventDispatcher, getContext, onDestroy } from 'svelte';
  import type { Readable } from 'svelte/store';
  import { Handle, Position, useNodesData, useStore, useUpdateNodeInternals } from '@xyflow/svelte';
  import { nodePortRingInset } from '$lib/services/canvasPlacement';
  import { formatInterfaceName } from '$lib/services/interfaceNaming';
  import type { LiveMacState, NodeInterface, PortPosition } from '$lib/types';
  import { dragLinkStore, getDragLinkSnapshot } from '$lib/stores/dragLink';
  import { togglePortInfo } from '$lib/stores/portInfo';
  import { labState } from '$lib/stores/labState';
  import { captureSession } from '$lib/services/captureSession';
  import {
    endpointIndicatorOffset,
    LINK_INDICATOR_GEOMETRY_CONTEXT,
    type EndpointPath,
    type LinkIndicatorGeometry,
  } from '$lib/services/linkIndicatorGeometry';
  import { linkForInterface, portIndicators } from '$lib/services/linkRuntime';
  import PortTooltip from './PortTooltip.svelte';

  // US-079: a click is a mousedown+mouseup pair within this time/distance
  // window. Anything longer or further is a drag and falls through to the
  // dragLinkStore flow.
  const CLICK_MAX_MS = 200;
  const CLICK_MAX_DIST_PX = 4;

  export let interfaceData: NodeInterface;
  export let position: PortPosition;
  export let nodeId: number;
  export let interfaceIndex = interfaceData.index ?? 0;
  export let isSource = false;
  export let highlighted = false;
  export let liveMac: LiveMacState | undefined = undefined;
  export let interfaceNamingScheme: string | null | undefined = undefined;
  export let nodeName: string | undefined = undefined;
  export let connectionPointRef:
    | { linkId: string; endpointKey: 'from' | 'to'; stroke?: string }
    | undefined = undefined;
  // When true, an inline label with the interface name is rendered next to the
  // port handle without requiring hover. Used to surface link attachments at a
  // glance (US-214: pinned labels on connected ports).
  export let connected = false;
  export let newConnectionSlot = false;

  const dispatch = createEventDispatcher<{
    'port:mousedown': { event: MouseEvent; nodeId: number; interfaceIndex: number; port: PortPosition };
    'port:mouseup': { event: MouseEvent; nodeId: number; interfaceIndex: number; port: PortPosition };
    'port:mouseenter': { event: MouseEvent; nodeId: number; interfaceIndex: number; port: PortPosition };
    'port:mouseleave': { event: MouseEvent; nodeId: number; interfaceIndex: number; port: PortPosition };
    'port:dragstart': { event: MouseEvent; nodeId: number; interfaceIndex: number };
    'port:click': { nodeId: number; interfaceIndex: number; anchorRect: DOMRect | null };
  }>();

  type ConnectionPointContextMenu = (
    target: {
      kind: 'node';
      nodeId: number;
      interfaceIndex: number;
      linkId?: string;
      endpointKey?: 'from' | 'to';
    },
    event: MouseEvent
  ) => void;
  const openConnectionPointMenu = getContext<ConnectionPointContextMenu | undefined>(
    'nova-ve:connection-point-context-menu'
  );

  const indicatorGeometry = getContext<LinkIndicatorGeometry | undefined>(LINK_INDICATOR_GEOMETRY_CONTEXT);
  let endpointPath: EndpointPath | undefined;
  let unsubscribeEndpointPath: (() => void) | undefined;
  let pillWidth = 0;
  let pillHeight = 0;

  let hoverTimer: ReturnType<typeof setTimeout> | null = null;
  let showTooltip = false;
  let portHandle: HTMLSpanElement | null = null;
  let anchorRect: DOMRect | null = null;
  // US-079: track hover for the 50% scale-up. The transform lives on the inner
  // <span> so the wrapper's hit-test geometry stays the same.
  let isHovered = false;
  // US-079: click-vs-drag detection state. Captured on mousedown, consulted on
  // mouseup. ``clickStartCoords`` doubles as a "did we receive mousedown" flag.
  let clickStartTs = 0;
  let clickStartCoords: { x: number; y: number } | null = null;
  let currentNodeData: { interface_naming_scheme?: string | null } | null = null;
  let unsubscribeCurrentNode: (() => void) | null = null;

  $: stylePosition = (() => {
    const offsetPct = `${(position.offset * 100).toFixed(2)}%`;
    // The visible dot and both measured Flow handles share this center.
    const inset = connected ? nodePortRingInset(position.offset) : 0;
    switch (position.side) {
      case 'top':
        return `top: ${inset}px; left: ${offsetPct}; transform: translate(-50%, -50%);`;
      case 'right':
        return `right: ${inset}px; top: ${offsetPct}; transform: translate(50%, -50%);`;
      case 'bottom':
        return `bottom: ${inset}px; left: ${offsetPct}; transform: translate(-50%, 50%);`;
      case 'left':
      default:
        return `left: ${inset}px; top: ${offsetPct}; transform: translate(-50%, -50%);`;
    }
  })();

  $: tooltipPlacement = (() => {
    switch (position.side) {
      case 'top':
        return 'top' as const;
      case 'bottom':
        return 'bottom' as const;
      case 'right':
        return 'right' as const;
      case 'left':
      default:
        return 'left' as const;
    }
  })();

  $: labelVertical = position.side === 'top' || position.side === 'bottom';
  // #799: the resting name band hugs the node's lower edge — a bottom pill
  // would land inside it, so it sits further down its own link line.
  $: pillRelocated = position.side === 'bottom';
  $: pillGap = pillRelocated ? 28 : 6;
  $: pinnedLabelStyle = (() => {
    // North/south ports get a vertical pill (text reads top→bottom), east/
    // west ports a horizontal one (#254) — the pill hugs the link tangent.
    const writingMode = labelVertical ? 'writing-mode: vertical-rl;' : '';
    switch (position.side) {
      case 'top':
        return `${writingMode} bottom: calc(100% + ${pillGap}px); left: 50%; transform: translate(-50%, 0);`;
      case 'right':
        return `${writingMode} left: calc(100% + ${pillGap}px); top: 50%; transform: translate(0, -50%);`;
      case 'bottom':
        return `${writingMode} top: calc(100% + ${pillGap}px); left: 50%; transform: translate(-50%, 0);`;
      case 'left':
      default:
        return `${writingMode} right: calc(100% + ${pillGap}px); top: 50%; transform: translate(0, -50%);`;
    }
  })();

  $: hasMismatch = liveMac?.state === 'mismatch';
  $: portLink = newConnectionSlot ? null : linkForInterface($labState.links, nodeId, interfaceIndex);

  // #799: the idle dot is fused into its link line — same stroke, no ring.
  // The canvas resolves the stroke (link color, divergent/orphan overlay)
  // onto the connection-point ref; the link record is the local fallback.
  $: dotColor = newConnectionSlot
    ? 'transparent'
    : connectionPointRef?.stroke ||
      portLink?.color ||
      'var(--edge-default)';

  // #473: the receiving port holds its link's runtime control, so carrier
  // down / impaired / capturing show here as one small badge (the highest
  // precedence glyph) with every state in its text equivalent.
  $: portCapturing = !newConnectionSlot
    && $captureSession?.status === 'capturing'
    && $captureSession.target.labPath === ($labState.labId ?? '')
    && $captureSession.target.nodeId === nodeId
    && $captureSession.target.interfaceIndex === interfaceIndex;
  $: portBadges = portIndicators(portLink?.control, portCapturing);
  $: portBadgeText = portBadges.map((entry) => entry.text).join('. ');
  $: attachImpairmentToPill = connected && portBadges[0]?.kind === 'impaired';
  const pillBadgePosition = {
    top: 'bottom: 100%; left: 50%; transform: translateX(-50%);',
    bottom: 'top: 100%; left: 50%; transform: translateX(-50%);',
    left: 'right: 100%; top: 50%; transform: translateY(-50%);',
    right: 'left: 100%; top: 50%; transform: translateY(-50%);',
  };
  $: badgeLinkId = connected && portBadges.length && !attachImpairmentToPill
    ? portLink?.id
    : undefined;

  function watchEndpointPath(linkId: string | undefined) {
    unsubscribeEndpointPath?.();
    endpointPath = undefined;
    unsubscribeEndpointPath = linkId
      ? indicatorGeometry?.subscribe(linkId, (geometry) => { endpointPath = geometry; })
      : undefined;
  }

  $: watchEndpointPath(badgeLinkId);
  onDestroy(() => unsubscribeEndpointPath?.());

  function measureBadgePill(element: HTMLSpanElement, enabled: boolean) {
    let observer: ResizeObserver | undefined;

    function measure() {
      pillWidth = element.offsetWidth;
      pillHeight = element.offsetHeight;
    }

    function update(active: boolean) {
      observer?.disconnect();
      observer = undefined;
      if (!active) return;
      measure();
      if (typeof ResizeObserver !== 'undefined') {
        observer = new ResizeObserver(measure);
        observer.observe(element, { box: 'border-box' });
      }
    }

    update(enabled);
    return { update, destroy: () => observer?.disconnect() };
  }

  $: badgeOffset = endpointPath && pillWidth && pillHeight
    ? endpointIndicatorOffset(
        endpointPath,
        position.side,
        pillGap + 2.5, // the port's 5px dot is centered at the path endpoint
        labelVertical ? pillHeight : pillWidth,
        labelVertical ? pillWidth : pillHeight,
      )
    : undefined;
  $: badgeStyle = badgeOffset
    ? `left: calc(50% + ${badgeOffset.x}px); top: calc(50% + ${badgeOffset.y}px); transform: translate(-50%, -50%);`
    // Keep the directional badge at its port if the link is too short
    // to fit both sets of glyphs beyond the pill.
    : pillRelocated ? 'left: -15px; top: calc(100% + 30px); bottom: auto;' : '';

  // Only render the XYFlow Handle when we are actually inside a SvelteFlow
  // component tree. Outside that context (e.g. unit tests) the Handle calls
  // useStore() and throws; the guard makes Port test-safe in isolation.
  let insideFlow = false;
  const flowNodeId = getContext<string | undefined>('svelteflow__node_id');
  let currentNodeStore: Readable<{ data: { interface_naming_scheme?: string | null } } | null> | null = null;
  let updateNodeInternals: ((id: string | string[]) => void) | null = null;
  try {
    useStore();
    insideFlow = true;
    updateNodeInternals = useUpdateNodeInternals();
    if (flowNodeId) {
      currentNodeStore = useNodesData(flowNodeId) as Readable<{
        data: { interface_naming_scheme?: string | null };
      } | null>;
    }
  } catch {
    insideFlow = false;
  }

  // Edge endpoints anchor at Svelte Flow's MEASURED handle center; re-measure
  // whenever the port moves so paths track relocations exactly (#258).
  // #801: gate on the port's VALUES, not the prop's identity — a re-projection
  // hands every port a fresh object each frame, and the
  // identity chase made every port of every node re-measure its handles per
  // frame (forced layout).
  let internalsPositionKey = '';
  $: if (insideFlow && updateNodeInternals && flowNodeId) {
    const key = `${position.side}:${position.offset}`;
    if (key !== internalsPositionKey) {
      internalsPositionKey = key;
      updateNodeInternals(flowNodeId);
    }
  }
  if (currentNodeStore) {
    unsubscribeCurrentNode = currentNodeStore.subscribe((value) => {
      currentNodeData = value?.data ?? null;
    });
  }

  $: resolvedInterfaceNamingScheme =
    interfaceNamingScheme !== undefined
      ? interfaceNamingScheme
      : currentNodeData?.interface_naming_scheme;
  $: renderedInterfaceName =
    formatInterfaceName(resolvedInterfaceNamingScheme, interfaceIndex) || interfaceData.name;

  $: xyPosition = (() => {
    switch (position.side) {
      case 'top': return Position.Top;
      case 'right': return Position.Right;
      case 'bottom': return Position.Bottom;
      case 'left':
      default: return Position.Left;
    }
  })();

  function clearHoverTimer() {
    if (hoverTimer !== null) {
      clearTimeout(hoverTimer);
      hoverTimer = null;
    }
  }

  function captureAnchorRect() {
    anchorRect = portHandle ? portHandle.getBoundingClientRect() : null;
  }

  function handleMouseEnter(event: MouseEvent) {
    clearHoverTimer();
    isHovered = true;
    hoverTimer = setTimeout(() => {
      captureAnchorRect();
      showTooltip = true;
    }, 250);
    dispatch('port:mouseenter', { event, nodeId, interfaceIndex, port: position });

    const snap = getDragLinkSnapshot();
    if (snap.state === 'idle' || snap.state === 'confirming') return;
    if (
      snap.source &&
      (snap.source.kind === 'interface' || snap.source.kind === 'node-slot') &&
      snap.source.nodeId === nodeId
    ) return;
    dragLinkStore.move({
      pointer: snap.pointer ?? { x: event.clientX, y: event.clientY },
      target: newConnectionSlot
        ? {
            kind: 'node-slot',
            nodeId,
            port: position,
            nodeName,
          }
        : {
            kind: 'interface',
            nodeId,
            interfaceIndex,
            port: position,
            interfaceName: renderedInterfaceName,
            plannedMac: interfaceData.planned_mac ?? null,
          },
      nearTarget: true,
    });
  }

  function handleMouseLeave(event: MouseEvent) {
    clearHoverTimer();
    isHovered = false;
    showTooltip = false;
    dispatch('port:mouseleave', { event, nodeId, interfaceIndex, port: position });

    const snap = getDragLinkSnapshot();
    if (snap.state === 'near_target') {
      dragLinkStore.leaveTargetZone();
    }
  }

  function handleMouseDown(event: MouseEvent) {
    if (event.button !== 0) return;

    event.stopPropagation();
    event.preventDefault();

    clearHoverTimer();
    showTooltip = false;

    clickStartTs = Date.now();
    clickStartCoords = { x: event.clientX, y: event.clientY };
    dragLinkStore.start({
      source: newConnectionSlot
        ? {
            kind: 'node-slot',
            nodeId,
            port: position,
            nodeName,
          }
        : {
            kind: 'interface',
            nodeId,
            interfaceIndex,
            port: position,
            interfaceName: renderedInterfaceName,
            plannedMac: interfaceData.planned_mac ?? null,
          },
      pointer: { x: event.clientX, y: event.clientY },
    });

    dispatch('port:mousedown', { event, nodeId, interfaceIndex, port: position });
  }

  function handleContextMenu(event: MouseEvent) {
    event.preventDefault();
    event.stopPropagation();
    if (event.ctrlKey || event.button !== 2 || newConnectionSlot) return;
    openConnectionPointMenu?.(
      {
        kind: 'node',
        nodeId,
        interfaceIndex,
        linkId: connectionPointRef?.linkId,
        endpointKey: connectionPointRef?.endpointKey,
      },
      event
    );
  }

  function handleMouseUp(event: MouseEvent) {
    dispatch('port:mouseup', { event, nodeId, interfaceIndex, port: position });

    const startCoords = clickStartCoords;
    const startTs = clickStartTs;
    clickStartCoords = null;
    clickStartTs = 0;
    if (startCoords) {
      const elapsed = Date.now() - startTs;
      const dist = Math.hypot(event.clientX - startCoords.x, event.clientY - startCoords.y);
      if (elapsed <= CLICK_MAX_MS && dist <= CLICK_MAX_DIST_PX) {
        const snapBeforeCancel = getDragLinkSnapshot();
        if (snapBeforeCancel.state === 'port_pressed') {
          dragLinkStore.cancel();
        }
        if (newConnectionSlot) {
          return;
        }
        captureAnchorRect();
        const rect = anchorRect;
        dispatch('port:click', { nodeId, interfaceIndex, anchorRect: rect });
        togglePortInfo({
          kind: 'interface',
          nodeId,
          interfaceIndex,
          anchorRect: rect,
          interfaceName: renderedInterfaceName,
          plannedMac: interfaceData.planned_mac ?? null,
        });
        return;
      }
    }

    const snap = getDragLinkSnapshot();
    if (snap.state !== 'dragging' && snap.state !== 'near_target' && snap.state !== 'port_pressed') {
      return;
    }
    if (!snap.source) {
      dragLinkStore.cancel();
      return;
    }
    if (
      (snap.source.kind === 'interface' || snap.source.kind === 'node-slot') &&
      snap.source.nodeId === nodeId
    ) {
      dragLinkStore.cancel();
      return;
    }
    dragLinkStore.move({
      pointer: { x: event.clientX, y: event.clientY },
      target: newConnectionSlot
        ? {
            kind: 'node-slot',
            nodeId,
            port: position,
            nodeName,
          }
        : {
            kind: 'interface',
            nodeId,
            interfaceIndex,
            port: position,
            interfaceName: renderedInterfaceName,
            plannedMac: interfaceData.planned_mac ?? null,
          },
      nearTarget: true,
    });
    dragLinkStore.release({
      pointer: { x: event.clientX, y: event.clientY },
      targetReachable: true,
    });
  }

  onDestroy(() => {
    unsubscribeCurrentNode?.();
  });

  // #436 F14: keyboard entry to the port info popover (and from there to
  // packet capture) — the port is a real tab stop and Enter/Space toggles
  // the same popover a click does.
  function handleKeyDown(event: KeyboardEvent) {
    if (event.key !== 'Enter' && event.key !== ' ' && event.key !== 'Spacebar') return;
    event.preventDefault();
    if (newConnectionSlot) return;
    captureAnchorRect();
    const rect = anchorRect;
    dispatch('port:click', { nodeId, interfaceIndex, anchorRect: rect });
    togglePortInfo({
      kind: 'interface',
      nodeId,
      interfaceIndex,
      anchorRect: rect,
      interfaceName: renderedInterfaceName,
      plannedMac: interfaceData.planned_mac ?? null,
    });
  }
</script>

{#snippet statusBadge(placement: string, placementStyle: string)}
  <span
    class={`port-affordance port-indicator pointer-events-none absolute flex h-3 w-3 items-center justify-center rounded-full border bg-gray-950 font-mono text-[8px] font-bold leading-none ${placement} ${
      portBadges[0].kind === 'down'
        ? 'border-red-400 text-red-400'
        : portBadges[0].kind === 'capturing'
          ? 'border-sky-400 text-sky-400'
          : 'border-amber-300 text-amber-300'
    }`}
    style={placementStyle}
    data-testid="port-indicator"
    data-indicators={portBadges.map((entry) => entry.kind).join(' ')}
    title={portBadgeText}
    aria-hidden="true"
  >{portBadges[0].glyph}</span>
{/snippet}

<div
  class="pointer-events-auto absolute z-10"
  style={stylePosition}
  data-port-node-id={nodeId}
  data-port-interface-index={interfaceIndex}
  data-port-link-id={connectionPointRef?.linkId ?? ''}
  data-port-endpoint-key={connectionPointRef?.endpointKey ?? ''}
  data-port-new-connection={newConnectionSlot ? 'true' : 'false'}
  data-port-side={position.side}
  data-port-offset={position.offset.toFixed(4)}
  data-port-live-state={liveMac?.state ?? ''}
  role="button"
  tabindex="0"
  aria-label={newConnectionSlot
    ? `New connection for ${nodeName ?? `node ${nodeId}`}`
    : portBadgeText
      ? `Port ${renderedInterfaceName}. ${portBadgeText}`
      : `Port ${renderedInterfaceName}`}
  on:mousedown={handleMouseDown}
  on:mouseup={handleMouseUp}
  on:keydown={handleKeyDown}
  on:contextmenu={handleContextMenu}
  on:mouseenter={handleMouseEnter}
  on:mouseleave={handleMouseLeave}
>
  {#if insideFlow}
    <!--
      Pair source + target handles at the same id/position so peer-to-peer
      links (where this iface is the target end) also resolve. Svelte Flow
      connects to a handle's outward edge, so collapse the invisible handles
      to points at the center of the visible dot.
    -->
    <Handle
      type="source"
      position={xyPosition}
      id={`iface-${interfaceIndex}`}
      style="left: 50%; top: 50%; transform: translate(-50%, -50%);"
      class="!h-0 !w-0 !min-h-0 !min-w-0 !border-0 !bg-transparent !opacity-0 !pointer-events-none"
    />
    <Handle
      type="target"
      position={xyPosition}
      id={`iface-${interfaceIndex}`}
      style="left: 50%; top: 50%; transform: translate(-50%, -50%);"
      class="!h-0 !w-0 !min-h-0 !min-w-0 !border-0 !bg-transparent !opacity-0 !pointer-events-none"
    />
  {/if}
  <span
    bind:this={portHandle}
    class={`port-affordance port-handle block h-[5px] w-[5px] rounded-full ${
      newConnectionSlot
        ? // #802: the slot is a grab target, not a fused dot — keep the
          // pre-#800 10px dashed ring with its dark fill (the transparent
          // hairline vanished on expanded cards, light theme worst).
          '!h-2.5 !w-2.5 border border-dashed border-blue-300/80 bg-gray-950/60 hover:bg-blue-700/70'
        : ''
    } ${
      isHovered ? 'port-handle-hover' : ''
    } ${
      highlighted ? 'port-handle-highlight' : ''
    }`}
    style={
      highlighted
        ? `background: rgb(var(--emerald-300-rgb));`
        : newConnectionSlot
          ? '' // classes above carry the fill; an inline background would override them
          : `background: ${dotColor};`
    }
    data-testid={newConnectionSlot ? 'port-new-connection-handle' : 'port-handle'}
  ></span>
  {#if hasMismatch}
    <span
      class="port-mismatch-dot port-affordance pointer-events-none absolute -right-0.5 -top-0.5 h-1.5 w-1.5 rounded-full bg-amber-300 ring-1 ring-amber-100/80 shadow-[0_0_4px_rgba(252,211,77,0.7)]"
      style={pillRelocated ? 'right: -15px; top: calc(100% + 30px);' : ''}
      data-testid="port-mismatch-dot"
      aria-hidden="true"
    ></span>
  {/if}
  {#if portBadges.length > 0 && !attachImpairmentToPill}
    {@render statusBadge(badgeOffset ? '' : '-bottom-2 -left-2', badgeStyle)}
  {/if}
  {#if connected && !newConnectionSlot}
    <!-- Vertical pills swap the padding utilities: writing-mode vertical-rl
         turns the physical px/py axes around, so keeping them would pad the
         caps wide and the text sides thin — an ovular blob instead of the
         same pill shape as the horizontal labels, just rotated (#254). -->
    <span
      class={`port-pinned-label pointer-events-none absolute whitespace-nowrap rounded-full border border-gray-700/70 bg-gray-950/85 ${
        labelVertical ? 'py-1.5 px-px' : 'px-1.5 py-px'
      } font-mono text-[7.5px] leading-none text-gray-200 shadow-sm shadow-black/30 backdrop-blur-sm`}
      style={pinnedLabelStyle}
      use:measureBadgePill={!!indicatorGeometry && !!badgeLinkId}
      data-testid="port-pinned-label"
      aria-hidden="true"
    >
      {renderedInterfaceName}
      {#if attachImpairmentToPill}
        {@render statusBadge('', `${pillBadgePosition[position.side]} writing-mode: horizontal-tb;`)}
      {/if}
    </span>
  {/if}
  {#if showTooltip}
    <PortTooltip
      interfaceName={renderedInterfaceName}
      plannedMac={interfaceData.planned_mac ?? undefined}
      liveMac={liveMac}
      placement={tooltipPlacement}
      anchorRect={anchorRect}
    />
  {/if}
</div>

<style>
  .port-handle {
    transition:
      transform 90ms ease-out,
      background-color 150ms ease-out,
      box-shadow 150ms ease-out;
    transform-origin: center center;
    transform: scale(1);
  }
  .port-handle.port-handle-hover {
    transform: scale(1.5);
  }
  /* #799 near-target feedback: the inline stroke is swapped to emerald by
     the parent; the class carries the ring/glow so it reads over links. */
  .port-handle.port-handle-highlight {
    box-shadow:
      0 0 0 2px rgb(var(--emerald-300-rgb) / 0.6),
      0 0 8px rgba(110, 231, 183, 0.55);
  }
</style>
