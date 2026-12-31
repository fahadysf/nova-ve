<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import { Handle, Position } from '@xyflow/svelte';
  import { Info, Play, Server, Square } from 'lucide-svelte';
  import { consoleIconFor, consoleLabelFor } from '$lib/services/consoleIcons';
  import { NODE_SQUIRCLE_RADIUS, NODE_STATUS_RING_WIDTH } from '$lib/services/canvasPlacement';
  import PortLayer from './PortLayer.svelte';
  import NodeIconArt from './NodeIconArt.svelte';
  import { isNodeGlyph, packGlyph } from '$lib/services/nodeIcons';
  import type { NodeIconColors, NodeIconStyle } from '$lib/icons/library';
  import { infoPanels } from '$lib/stores/infoPanels';
  import { dragLinkStore } from '$lib/stores/dragLink';
  import type { NodeInterface, PortPosition } from '$lib/types';

  type NodeConnectionPointRef = {
    linkId: string;
    endpointKey: 'from' | 'to';
    /** Resolved edge stroke for the link — idle port dots fuse into it (#799). */
    stroke?: string;
  };

  export let data: {
    label: string;
    iconSources?: string[];
    /** Theme fallback glyph (#421); absent → the type glyph as before. */
    fallbackGlyph?: string;
    /** Library icon rendering of the active theme (#431). */
    iconStyle?: NodeIconStyle;
    iconColors?: NodeIconColors;
    status?: number;
    transientStatus?: 'starting' | 'stopping';
    /**
     * #436 — assigned compute host display name, resolved by the canvas
     * from the node read model (`assigned_host_id`/`assigned_host_name`).
     * Only present when the user opted into host badges AND the node is
     * cluster-placed; standalone nodes never carry it.
     */
    hostLabel?: string | null;
    onLifecycleAction?: (nodeId: number, action: 'start' | 'stop') => void;
    type?: string;
    template?: string;
    console?: string;
    secondConsole?: string | null;
    onOpenConsole?: (nodeId: number, mode: 'primary' | 'second') => void;
    nodeId?: number;
    interfaces?: NodeInterface[];
    connectedInterfaceIndexes?: number[];
    /** Interface index the management NIC occupies; it is drawn but takes no link. */
    reservedMgmtInterfaceIndex?: number | null;
    portPositionsByInterfaceIndex?: Record<string, PortPosition>;
    portRefsByInterfaceIndex?: Record<string, NodeConnectionPointRef>;
    /** Canvas-computed position for the dotted new-connection slot (#258). */
    newConnectionPortPosition?: PortPosition | null;
    highlightedInterfaceIndex?: number | null;
    highlightedNewConnection?: boolean;
    /** Width of the hover details card (nodeCardWidth). */
    cardWidth?: number;
  };

  const dispatch = createEventDispatcher<{
    'port:mousedown': { nodeId: number; interfaceIndex: number; port: PortPosition; event: MouseEvent };
    'port:mouseup': { nodeId: number; interfaceIndex: number; port: PortPosition; event: MouseEvent };
    'port:mouseenter': { nodeId: number; interfaceIndex: number; port: PortPosition; event: MouseEvent };
    'port:mouseleave': { nodeId: number; interfaceIndex: number; port: PortPosition; event: MouseEvent };
  }>();

  function openInfo(event: MouseEvent) {
    event.stopPropagation();
    if (typeof nodeId === 'number') {
      infoPanels.open('node', nodeId);
    }
  }

  function runLifecycle(event: MouseEvent) {
    event.stopPropagation();
    if (!transitioning && typeof nodeId === 'number') {
      data.onLifecycleAction?.(nodeId, running ? 'stop' : 'start');
    }
  }

  const INTERACTIVE_DBLCLICK_SELECTOR =
    'button, a, input, select, textarea, .nodrag, [data-port-node-id], [data-port-interface-index], [data-port-new-connection], [data-testid="port-new-connection-handle"]';

  function openConsoleShortcut(event: MouseEvent, mode: 'primary' | 'second') {
    event.stopPropagation();
    if (canOpenConsole && typeof nodeId === 'number') {
      data.onOpenConsole?.(nodeId, mode);
    }
  }

  function handleCardDblClick(event: MouseEvent) {
    if (!canOpenConsole) {
      return;
    }
    const target = event.target as HTMLElement | null;
    if (target?.closest(INTERACTIVE_DBLCLICK_SELECTOR)) {
      return;
    }
    event.stopPropagation();
    if (typeof nodeId === 'number') {
      data.onOpenConsole?.(nodeId, 'primary');
    }
  }

  // Flat neutral card face (#254): type is carried by the icon glyph only —
  // no type/template text on the node face.
  // #421: the active theme resolves one fallback glyph per node (pack or
  // template choice); it replaces only the artwork inside the icon box.
  // #431: the glyph may be a library icon; absent → the classic type glyph.
  $: fallbackGlyph = isNodeGlyph(data.fallbackGlyph) ? data.fallbackGlyph : packGlyph('default', data.type);

  $: running = data.status === 2;
  $: transitioning = data.transientStatus === 'starting' || data.transientStatus === 'stopping';
  $: canOpenConsole = running && !transitioning;
  $: interfaces = data.interfaces ?? [];
  $: nodeId = data.nodeId ?? 0;

  // #274: run-state outline on the icon container. The ring is the only
  // status signal — the in-card status dot is gone (#799: the squircle's
  // ring carries the state in both presentations). Colors track the
  // palette variables so they follow the active theme.
  $: iconStateColor = transitioning
    ? 'var(--amber-300-rgb)'
    : running
      ? 'var(--emerald-400-rgb)'
      : 'var(--gray-500-rgb)';

  $: secondConsoleValue = data.secondConsole?.trim() || null;
  $: primaryConsoleLabel = consoleLabelFor(data.console);
  $: primaryConsoleIcon = consoleIconFor(data.console);
  $: secondConsoleLabel = secondConsoleValue ? consoleLabelFor(secondConsoleValue) : null;
  $: secondConsoleIcon = secondConsoleValue ? consoleIconFor(secondConsoleValue) : null;

  // --- Hover details (#831) ------------------------------------------------
  // The resting squircle is the node's only canvas geometry: Flow dimensions,
  // ports and edge routing never change. Details are a separate card layered
  // on top, so opening them is local component state and nothing else.
  $: fullWidth = typeof data.cardWidth === 'number' && data.cardWidth > 0 ? data.cardWidth : 168;
  $: linkDragging = ['port_pressed', 'dragging', 'near_target'].includes($dragLinkStore.state);

  let cardEl: HTMLDivElement | null = null;
  let detailsOpen = false;
  let hoverInside = false;

  // A wire in motion must see the ports and nodes underneath. A press alone
  // keeps the card, so a click does not flash it. The card comes back if the
  // gesture ends with the pointer still on this node.
  let closedByDrag = false;
  $: followLinkDrag($dragLinkStore.state);

  function followLinkDrag(state: string): void {
    if (state === 'dragging' || state === 'near_target') {
      closedByDrag ||= detailsOpen;
      detailsOpen = false;
    } else if (closedByDrag && (state === 'idle' || state === 'confirming')) {
      closedByDrag = false;
      if (hoverInside) openDetails();
    }
  }

  function openDetails(): void {
    if (transitioning) return;
    if ($dragLinkStore.state !== 'idle' && $dragLinkStore.state !== 'confirming') return;
    detailsOpen = true;
  }

  // Reaching for a port must not cover it, so ports never open the card.
  function handleMouseOver(event: MouseEvent): void {
    hoverInside = true;
    if ((event.target as Element).closest('[data-port-node-id]')) return;
    openDetails();
  }

  function handleMouseLeave(): void {
    hoverInside = false;
    if ($dragLinkStore.state === 'port_pressed') return;
    detailsOpen = false;
  }

  // Keyboard path: tabbing into a control opens the card; a focused port stays
  // uncovered. A right-edge slot is also under the open details card.
  function handleFocusIn(event: FocusEvent): void {
    const port = (event.target as Element).closest('[data-port-node-id]');
    if (!port) openDetails();
    else if (port.getAttribute('data-port-new-connection') !== 'true' || port.getAttribute('data-port-side') === 'right') {
      detailsOpen = false;
    }
  }

  function handleFocusOut(event: FocusEvent): void {
    if (cardEl && event.relatedTarget instanceof Node && cardEl.contains(event.relatedTarget)) return;
    if (!hoverInside) detailsOpen = false;
  }
</script>

<!-- svelte-ignore a11y_no_static_element_interactions, a11y_mouse_events_have_key_events -->
<div
  bind:this={cardEl}
  class="nb-card group relative bg-[var(--card-canvas-bg)]"
  data-testid="custom-node-card"
  data-link-dragging={linkDragging}
  on:dblclick={handleCardDblClick}
  on:mouseover={handleMouseOver}
  on:mouseleave={handleMouseLeave}
  on:focusin={handleFocusIn}
  on:focusout={handleFocusOut}
>
  <Handle
    type="source"
    position={Position.Right}
    id="default"
    class="!h-1 !w-1 !border-0 !bg-transparent !opacity-0 !pointer-events-none"
  />
  <Handle
    type="target"
    position={Position.Left}
    id="default"
    class="!h-1 !w-1 !border-0 !bg-transparent !opacity-0 !pointer-events-none"
  />

  <div
    data-testid="node-icon-container"
    class:covered={detailsOpen}
    style:--nv-node-state-rgb={iconStateColor}
    style:--nv-node-ring-width={`${NODE_STATUS_RING_WIDTH}px`}
    style:border-radius={`${NODE_SQUIRCLE_RADIUS}px`}
    class={`nb-icon-wrap nb-rest-icon bg-[var(--card-canvas-icon-bg)] text-[var(--card-canvas-sub-fg)] transition-colors group-hover:bg-[var(--card-canvas-icon-bg-hover)] group-hover:text-[var(--card-canvas-name-fg)]`}
  >
    <NodeIconArt
      sources={data.iconSources}
      glyph={fallbackGlyph}
      iconStyle={data.iconStyle}
      iconColors={data.iconColors}
    />
  </div>

  <PortLayer
    {nodeId}
    nodeName={data.label}
    {interfaces}
    connectedInterfaceIndexes={data.connectedInterfaceIndexes ?? []}
    reservedMgmtInterfaceIndex={data.reservedMgmtInterfaceIndex ?? null}
    portPositionsByInterfaceIndex={data.portPositionsByInterfaceIndex ?? {}}
    portRefsByInterfaceIndex={data.portRefsByInterfaceIndex ?? {}}
    newConnectionPortPosition={data.newConnectionPortPosition ?? null}
    highlightedInterfaceIndex={data.highlightedInterfaceIndex ?? null}
    highlightedNewConnection={data.highlightedNewConnection ?? false}
    on:port:mousedown={(e) => dispatch('port:mousedown', e.detail)}
    on:port:mouseup={(e) => dispatch('port:mouseup', e.detail)}
    on:port:mouseenter={(e) => dispatch('port:mouseenter', e.detail)}
    on:port:mouseleave={(e) => dispatch('port:mouseleave', e.detail)}
  />

  <!-- Resting name: just under the squircle, on a canvas-colored band that
       masks links passing underneath. -->
  <div class="nv-idle-name" aria-hidden="true">{data.label}</div>

  <!-- Details card: opaque, over the squircle. It stays focusable while closed
       so the keyboard can open it, and takes no pointer events. -->
  <div
    class="nb-details border border-[var(--card-canvas-border)] bg-[var(--card-canvas-bg)] group-hover:border-[var(--card-canvas-border-hover)] group-hover:bg-[var(--card-canvas-bg-hover)]"
    class:open={detailsOpen}
    style="--nb-card-width: {fullWidth}px"
    data-testid="node-details"
  >
    <div
      data-testid="node-details-icon"
      aria-hidden="true"
      style:--nv-node-state-rgb={iconStateColor}
      class={`nb-icon-wrap nb-tile-copy bg-[var(--card-canvas-icon-bg)] text-[var(--card-canvas-sub-fg)] group-hover:bg-[var(--card-canvas-icon-bg-hover)] group-hover:text-[var(--card-canvas-name-fg)]`}
    >
      <NodeIconArt
        sources={data.iconSources}
        glyph={fallbackGlyph}
        iconStyle={data.iconStyle}
        iconColors={data.iconColors}
      />
    </div>

    <div class="nb-body">
      <div class="flex min-w-0 flex-col justify-end pt-1.5 pb-[6px] min-h-[56px] leading-tight">
        <div class="flex items-center pr-[5px]" title={data.label}>
          <span class="truncate text-[13px] font-normal text-[var(--card-canvas-name-fg)]">
            {data.label}
          </span>
        </div>
        <div class="mt-0.5 overflow-hidden whitespace-nowrap text-[11px] font-normal text-[var(--card-canvas-sub-fg)]">
          {interfaces.length} NIC{interfaces.length === 1 ? '' : 's'} · {data.console ?? 'telnet'}
          {#if data.hostLabel}
            <!-- #436 — opt-in host badge: which compute host runs this device.
                 Text label (not color-only) so it stays readable in every
                 theme and for color-blind users; tooltip carries the full
                 "Compute host" wording. -->
            <span
              class="ml-1 inline-flex max-w-[5.5rem] items-center gap-1 truncate rounded border border-[var(--card-canvas-border)] px-1 align-middle text-[10px] text-sky-300"
              title={`Compute host: ${data.hostLabel}`}
              data-testid="node-host-badge"
            >
              <Server class="h-2.5 w-2.5 shrink-0" aria-hidden="true" />
              <span class="truncate">{data.hostLabel}</span>
            </span>
          {/if}
        </div>
      </div>
    </div>

    {#if canOpenConsole || data.onLifecycleAction}
      <div class="nb-controls absolute right-1 top-1 flex items-center gap-1">
        {#if canOpenConsole}
          <div class="node-console-shortcuts flex items-center gap-1 transition-opacity duration-75">
            <button
              type="button"
              class="nodrag inline-flex h-[17px] w-[17px] items-center justify-center rounded border border-[var(--card-canvas-border)] bg-[var(--card-canvas-bg)] text-[var(--card-canvas-sub-fg)] transition-colors hover:border-[var(--card-canvas-border-hover)] hover:text-[var(--card-canvas-name-fg)]"
              aria-label={`Open primary ${primaryConsoleLabel} console for ${data.label}`}
              title={`Open primary ${primaryConsoleLabel} console`}
              data-testid="node-console-primary-button"
              on:click={(event) => openConsoleShortcut(event, 'primary')}
              on:pointerdown|stopPropagation
              on:mousedown|stopPropagation
              on:mouseup|stopPropagation
              on:dblclick|stopPropagation
            >
              <svelte:component this={primaryConsoleIcon} class="h-2.5 w-2.5" aria-hidden="true" />
            </button>
            {#if secondConsoleLabel && secondConsoleIcon}
              <button
                type="button"
                class="nodrag inline-flex h-[17px] w-[17px] items-center justify-center rounded border border-[var(--card-canvas-border)] bg-[var(--card-canvas-bg)] text-[var(--card-canvas-sub-fg)] transition-colors hover:border-[var(--card-canvas-border-hover)] hover:text-[var(--card-canvas-name-fg)]"
                aria-label={`Open second ${secondConsoleLabel} console for ${data.label}`}
                title={`Open second ${secondConsoleLabel} console`}
                data-testid="node-console-second-button"
                on:click={(event) => openConsoleShortcut(event, 'second')}
                on:pointerdown|stopPropagation
                on:mousedown|stopPropagation
                on:mouseup|stopPropagation
                on:dblclick|stopPropagation
              >
                <svelte:component this={secondConsoleIcon} class="h-2.5 w-2.5" aria-hidden="true" />
              </button>
            {/if}
          </div>
        {/if}

        {#if data.onLifecycleAction}
          <button
            type="button"
            class="node-lifecycle nodrag inline-flex h-[17px] w-[17px] items-center justify-center rounded border border-[var(--card-canvas-border)] bg-[var(--card-canvas-bg)] text-[var(--card-canvas-sub-fg)] transition-opacity duration-75 hover:text-[var(--card-canvas-name-fg)] disabled:cursor-wait"
            class:node-lifecycle-pending={transitioning}
            disabled={transitioning}
            aria-label={`${transitioning ? (data.transientStatus === 'starting' ? 'Starting' : 'Stopping') : (running ? 'Stop' : 'Start')} ${data.label}`}
            title={transitioning ? (data.transientStatus === 'starting' ? 'Starting' : 'Stopping') : (running ? 'Stop node' : 'Start node')}
            data-testid="node-lifecycle-button"
            on:click={runLifecycle}
            on:pointerdown|stopPropagation
            on:mousedown|stopPropagation
            on:mouseup|stopPropagation
            on:dblclick|stopPropagation
          >
            {#if transitioning}
              <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-amber-300" aria-hidden="true"></span>
            {:else if running}
              <Square class="h-[9px] w-[9px]" aria-hidden="true" />
            {:else}
              <Play class="h-[9px] w-[9px]" aria-hidden="true" />
            {/if}
          </button>
        {/if}
      </div>
    {/if}

    <button
      type="button"
      class="nb-info nodrag absolute bottom-1 right-1 inline-flex h-3 w-3 items-center justify-center rounded-full border border-[var(--card-canvas-border)] bg-[var(--card-canvas-bg-hover)] text-[var(--card-canvas-sub-fg)] transition-colors hover:border-[var(--card-canvas-border-hover)] hover:text-[var(--card-canvas-name-fg)]"
      aria-label="Open node info panel"
      title="Open info panel"
      data-testid="node-info-button"
      on:click={openInfo}
      on:pointerdown|stopPropagation
      on:dblclick|stopPropagation
    >
      <Info class="h-2 w-2" />
    </button>
  </div>
</div>

<style>
  /* The resting squircle is the node's permanent footprint (#831). */
  .nb-card {
    width: 72px;
    height: 72px;
    border-radius: 16px;
  }
  .nb-icon-wrap {
    position: absolute;
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
    box-shadow: 0 0 0 var(--nv-node-ring-width, 2px) rgb(var(--nv-node-state-rgb));
  }
  .nb-icon-wrap :global(svg),
  .nb-icon-wrap :global(img) {
    width: var(--nv-glyph);
    height: var(--nv-glyph);
    object-fit: contain;
  }
  /* 24px glyph in the 44px tile, in proportion at the 72px rest size. */
  .nb-rest-icon {
    --nv-glyph: 39.27px;
    left: 0;
    top: 0;
    width: 72px;
    height: 72px;
    transition: opacity 0s linear 240ms;
  }
  /* The copy takes over the moment the card opens, so only its ring shows.
     The squircle paints again once the card has folded back. */
  .nb-rest-icon.covered {
    opacity: 0;
    transition-delay: 0s;
  }

  /* Layered over the squircle and its ports.
     Closed, the clip is the squircle's own outline; the 2px outset leaves
     room for the selection halo. */
  .nb-details {
    --nb-ease: cubic-bezier(0.22, 0.7, 0.25, 1);
    position: absolute;
    left: 0;
    top: 0;
    z-index: 30;
    width: var(--nb-card-width);
    height: 72px;
    border-radius: 8px;
    opacity: 0;
    pointer-events: none;
    clip-path: inset(-2px calc(var(--nb-card-width) - 74px) -2px -2px round 18px);
    transition:
      clip-path 240ms var(--nb-ease),
      opacity 0s linear 240ms;
  }
  .nb-details.open {
    opacity: 1;
    pointer-events: auto;
    clip-path: inset(-2px -2px -2px -2px round 10px);
    transition:
      clip-path 240ms var(--nb-ease),
      opacity 0s;
  }

  /* The copy starts on the resting squircle and lands in the icon tile. */
  .nb-tile-copy {
    --nv-glyph: 24px;
    left: 14px;
    top: 14px;
    width: 44px;
    height: 44px;
    border-radius: 9.78px;
    transform-origin: top left;
    transform: translate(-14px, -14px) scale(1.63636);
    transition:
      transform 240ms var(--nb-ease),
      border-radius 240ms var(--nb-ease);
  }
  .nb-details.open .nb-tile-copy {
    border-radius: 8px;
    transform: none;
  }

  .nb-body {
    position: absolute;
    left: 68px; /* 14px card pad + 44px icon + 10px gap */
    right: 3px;
    top: 8px;
    overflow: hidden;
    opacity: 0;
    transform: translateX(-6px);
    transition:
      opacity 120ms ease,
      transform 200ms var(--nb-ease);
  }
  .nb-details.open .nb-body {
    opacity: 1;
    transform: none;
    transition-delay: 75ms, 45ms;
  }
  .nb-controls,
  .nb-info {
    opacity: 0;
    transition: opacity 75ms ease;
  }
  .nb-details.open .nb-controls,
  .nb-details.open .nb-info {
    opacity: 1;
    transition-delay: 75ms;
  }

  /* Resting name (#799): no border, canvas-colored band — invisible, but
     opaque so links passing underneath are masked. Above the port markers
     so a bottom pill's badge group never fights the text. */
  .nv-idle-name {
    position: absolute;
    top: calc(100% + 5px);
    left: 50%;
    transform: translateX(-50%);
    white-space: nowrap;
    font-size: 13px;
    color: var(--card-canvas-name-fg);
    background: var(--bg-canvas);
    padding: 2px 8px;
    border-radius: 4px;
    pointer-events: none;
    z-index: 11;
  }

  /* Selection halo (#254) — Svelte Flow marks the wrapping element with
     .selected; ring the card itself so the halo hugs the rounded box. */
  :global(.svelte-flow__node.selected) .nb-card:not(:has(.nb-details.open)) {
    box-shadow: 0 0 0 4px var(--card-canvas-halo);
  }
  :global(.svelte-flow__node.selected) .nb-details {
    box-shadow: 0 0 0 2px var(--card-canvas-halo);
  }

  /* An open card paints over neighbouring nodes. While it closes it stays
     above resting ones but below a card that is opening. */
  :global(.svelte-flow__node-device) {
    transition: z-index 240ms linear;
  }
  :global(.svelte-flow__node-device:has(.nb-details.open)) {
    z-index: 1001 !important;
    transition: none;
  }

  @media (prefers-reduced-motion: reduce) {
    :global(.svelte-flow__node-device),
    .nb-rest-icon,
    .nb-details,
    .nb-details.open,
    .nb-tile-copy,
    .nb-body,
    .nb-controls,
    .nb-info {
      transition: none;
    }
  }
</style>
