<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import { Handle, Position, useUpdateNodeInternals } from '@xyflow/svelte';
  import { Info, Play, Server, Square } from 'lucide-svelte';
  import { consoleIconFor, consoleLabelFor } from '$lib/services/consoleIcons';
  import PortLayer from './PortLayer.svelte';
  import NodeGlyphIcon from '$lib/components/NodeGlyphIcon.svelte';
  import { isNodeGlyph, packGlyph } from '$lib/services/nodeIcons';
  import type { NodeIconColors, NodeIconStyle } from '$lib/icons/library';
  import { infoPanels } from '$lib/stores/infoPanels';
  import { dragLinkStore } from '$lib/stores/dragLink';
  import {
    COLLAPSE_REST_RADIUS,
    COLLAPSE_SIZE,
    ICON_TILE_SIZE,
    glyphSize,
    setCollapseTarget
  } from '$lib/stores/nodeCollapse';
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
    /** #799 morph progress: 0 = expanded card, 1 = idle icon squircle. */
    collapse?: number;
    /** Expanded card width the canvas geometry uses (nodeCardWidth). */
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

  let failedIconSources = new Set<string>();
  let loadedIconSource: string | undefined;
  $: iconSource = data.iconSources?.find((source) => !failedIconSources.has(source));

  function onIconError(event: Event) {
    const image = event.currentTarget as HTMLImageElement;
    const source = image.getAttribute('src');
    if (source) failedIconSources = new Set([...failedIconSources, source]);
  }

  $: running = data.status === 2;
  $: transitioning = data.transientStatus === 'starting' || data.transientStatus === 'stopping';
  $: canOpenConsole = running && !transitioning;
  $: interfaces = data.interfaces ?? [];
  $: nodeId = data.nodeId ?? 0;

  // #274: run-state outline on the icon container. The ring is the only
  // status signal — the in-card status dot is gone (#799: the squircle's
  // ring carries the state in both presentations). Colors track the
  // palette variables so they follow the active theme.
  $: iconStateRing = transitioning
    ? 'shadow-[0_0_0_2px_rgb(var(--amber-300-rgb))]'
    : running
      ? 'shadow-[0_0_0_2px_rgb(var(--emerald-400-rgb))]'
      : 'shadow-[0_0_0_2px_rgb(var(--gray-500-rgb))]';

  $: secondConsoleValue = data.secondConsole?.trim() || null;
  $: primaryConsoleLabel = consoleLabelFor(data.console);
  $: primaryConsoleIcon = consoleIconFor(data.console);
  $: secondConsoleLabel = secondConsoleValue ? consoleLabelFor(secondConsoleValue) : null;
  $: secondConsoleIcon = secondConsoleValue ? consoleIconFor(secondConsoleValue) : null;

  // --- #799 collapsing presentation ----------------------------------------
  // col: 0 = expanded card, 1 = idle icon squircle. The canvas publishes the
  // per-node progress (topology tween) and this component writes the
  // interpolated geometry onto its DOM per frame, re-marking the node so
  // Svelte Flow re-measures the handles → edges glide with the fold.
  $: col = typeof data.collapse === 'number' ? Math.min(Math.max(data.collapse, 0), 1) : 1;
  $: fullWidth = typeof data.cardWidth === 'number' && data.cardWidth > 0 ? data.cardWidth : 168;
  $: foldW = Math.round(fullWidth + (COLLAPSE_SIZE - fullWidth) * col);
  $: foldRadius = 8 + (COLLAPSE_REST_RADIUS - 8) * col;
  $: cellSize = ICON_TILE_SIZE + (COLLAPSE_SIZE - ICON_TILE_SIZE) * col;
  $: glyphPx = glyphSize(cellSize);
  $: idleOpacity = Math.min(1, col * 1.8);
  $: reveal = Math.max(0, Math.min(1, 1 - col * 1.8));
  $: folded = col > 0.5;
  $: linkDragging = ['port_pressed', 'dragging', 'near_target'].includes($dragLinkStore.state);

  let updateNodeInternals: ((id: string | string[]) => void) | null = null;
  try {
    updateNodeInternals = useUpdateNodeInternals();
  } catch {
    // Outside a Svelte Flow tree (component tests) the store call throws.
    updateNodeInternals = null;
  }

  let cardEl: HTMLDivElement | null = null;
  let iconWrapEl: HTMLDivElement | null = null;
  let bodyEl: HTMLDivElement | null = null;
  let buttonsEl: HTMLDivElement | null = null;
  let infoEl: HTMLButtonElement | null = null;
  let idleNameEl: HTMLDivElement | null = null;

  let hoverInside = false;

  function unfoldOnHover(): void {
    hoverInside = true;
    if (transitioning) return;
    if ($dragLinkStore.state !== 'idle' && $dragLinkStore.state !== 'confirming') return;
    if (typeof nodeId === 'number' && nodeId > 0) setCollapseTarget(nodeId, 0, 320);
  }

  function foldOnLeave(): void {
    hoverInside = false;
    if ($dragLinkStore.state === 'port_pressed' || $dragLinkStore.state === 'dragging' || $dragLinkStore.state === 'near_target') {
      return;
    }
    if (typeof nodeId === 'number' && nodeId > 0) setCollapseTarget(nodeId, 1, 280);
  }

  // #799 keyboard path: mouseenter/leave never fire from keyboard focus, and
  // the folded card hides its controls — tabbing into the card must unfold it
  // (focusin bubbles from the inner buttons) and leaving it must re-fold.
  function unfoldOnFocusIn(): void {
    unfoldOnHover();
  }

  function foldOnFocusOut(event: FocusEvent): void {
    if (cardEl && event.relatedTarget instanceof Node && cardEl.contains(event.relatedTarget)) return;
    foldOnLeave();
  }

  // #799: foldOnLeave stays out of the way during a link drag, so when the
  // drag ends (confirm modal or cancel) the source card would stay expanded
  // — fold it here unless the pointer is genuinely back over the card.
  $: if ($dragLinkStore.state === 'idle' || $dragLinkStore.state === 'confirming') {
    if (!hoverInside && col < 0.5 && typeof nodeId === 'number' && nodeId > 0) {
      setCollapseTarget(nodeId, 1, 280);
    }
  }

  // Per-frame morph application: interpolated geometry + reveal opacities,
  // then re-mark the node so Flow re-measures handles and edges glide.
  // The gate tracks every input that changes the output — a rename changes
  // fullWidth at constant col, and that must still reapply (and re-measure).
  let appliedCol = -1;
  let appliedFullWidth = -1;
  $: if (cardEl && (Math.abs(col - appliedCol) > 0.0001 || fullWidth !== appliedFullWidth)) {
    appliedCol = col;
    appliedFullWidth = fullWidth;
    cardEl.style.width = `${foldW}px`;
    cardEl.style.height = `${COLLAPSE_SIZE}px`;
    cardEl.style.borderRadius = `${foldRadius.toFixed(2)}px`;
    cardEl.classList.toggle('is-folded', folded);
    if (iconWrapEl) {
      const inset = (14 * (1 - col)).toFixed(2);
      iconWrapEl.style.left = `${inset}px`;
      iconWrapEl.style.top = `${inset}px`;
      iconWrapEl.style.width = `${cellSize.toFixed(2)}px`;
      iconWrapEl.style.height = `${cellSize.toFixed(2)}px`;
      iconWrapEl.style.borderRadius = `${foldRadius.toFixed(2)}px`;
      iconWrapEl.style.setProperty('--nv-glyph', `${glyphPx.toFixed(2)}px`);
    }
    if (bodyEl) {
      bodyEl.style.opacity = reveal.toFixed(2);
      bodyEl.style.pointerEvents = reveal > 0.5 ? '' : 'none';
    }
    if (buttonsEl) {
      buttonsEl.style.opacity = reveal.toFixed(2);
      buttonsEl.style.pointerEvents = reveal > 0.5 ? '' : 'none';
    }
    if (infoEl) {
      infoEl.style.opacity = reveal.toFixed(2);
      infoEl.style.pointerEvents = reveal > 0.5 ? '' : 'none';
    }
    if (idleNameEl) idleNameEl.style.opacity = idleOpacity.toFixed(2);
    updateNodeInternals?.(`node${nodeId}`);
  }
</script>

<!-- svelte-ignore a11y_no_static_element_interactions, a11y_mouse_events_have_key_events -->
<div
  bind:this={cardEl}
  class="nb-card group relative rounded-lg border border-[var(--card-canvas-border)] bg-[var(--card-canvas-bg)] pt-2 pb-2 pr-3.5 transition-colors hover:border-[var(--card-canvas-border-hover)] hover:bg-[var(--card-canvas-bg-hover)]"
  class:is-folded={folded}
  style="height: {COLLAPSE_SIZE}px"
  data-testid="custom-node-card"
  data-link-dragging={linkDragging}
  on:dblclick={handleCardDblClick}
  on:mouseenter={unfoldOnHover}
  on:mouseleave={foldOnLeave}
  on:focusin={unfoldOnFocusIn}
  on:focusout={foldOnFocusOut}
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

  <!-- Icon cell: absolute so the morph can grow it into the resting
       squircle; the glyph scales in proportion with the cell. -->
  <div
    bind:this={iconWrapEl}
    data-testid="node-icon-container"
    class={`nb-icon-wrap absolute flex items-center justify-center overflow-hidden bg-[var(--card-canvas-icon-bg)] text-[var(--card-canvas-sub-fg)] transition-colors group-hover:bg-[var(--card-canvas-icon-bg-hover)] group-hover:text-[var(--card-canvas-name-fg)] ${iconStateRing}`}
  >
    {#if iconSource}
      {#key iconSource}
        <img
          src={iconSource}
          alt=""
          draggable="false"
          class="select-none object-contain"
          class:hidden={loadedIconSource !== iconSource}
          on:load={() => (loadedIconSource = iconSource)}
          on:error={onIconError}
        />
      {/key}
    {/if}
    {#if !iconSource || loadedIconSource !== iconSource}
      <NodeGlyphIcon
        glyph={fallbackGlyph}
        class="shrink-0"
        libraryClass="shrink-0"
        iconStyle={data.iconStyle}
        iconColors={data.iconColors}
      />
    {/if}
  </div>

  <!-- In-card title block: hidden while folded (the idle name under the
       squircle takes over). No status dot — the icon ring is the signal. -->
  <div bind:this={bodyEl} class="nb-body ml-[68px] min-h-[56px] overflow-hidden rounded-lg">
    <div class="flex min-w-0 flex-col justify-end pt-1.5 pb-[6px] min-h-[56px] leading-tight">
      <div class="flex items-center" title={data.label}>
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

  <PortLayer
    {nodeId}
    nodeName={data.label}
    {interfaces}
    collapse={col}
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

  <!-- Idle-state name: sits just under the squircle with no border; its
       background is the canvas color — invisible, but opaque so links
       passing underneath are masked (z-order above the port markers). -->
  <div bind:this={idleNameEl} class="nv-idle-name" aria-hidden="true">{data.label}</div>

  {#if canOpenConsole || data.onLifecycleAction}
    <div bind:this={buttonsEl} class="absolute right-1 top-1 flex items-center gap-1">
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
    bind:this={infoEl}
    type="button"
    class="nodrag absolute bottom-1 right-1 inline-flex h-3 w-3 items-center justify-center rounded-full border border-[var(--card-canvas-border)] bg-[var(--card-canvas-bg-hover)] text-[var(--card-canvas-sub-fg)] transition-colors hover:border-[var(--card-canvas-border-hover)] hover:text-[var(--card-canvas-name-fg)]"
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

<style>
  /* Icon cell (#799): absolute so the morph can grow it into the resting
     squircle; the glyph scales in proportion with the cell (--nv-glyph is
     written per frame by the morph). */
  .nb-icon-wrap {
    position: absolute;
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
  }
  .nb-icon-wrap :global(svg),
  .nb-icon-wrap :global(img) {
    width: var(--nv-glyph, 24px);
    height: var(--nv-glyph, 24px);
    object-fit: contain;
  }

  /* In-card title block: sits at the card's left margin (clearing the icon
     cell); hidden while folded via the morph's inline reveal opacity. */
  .nb-body {
    margin-left: 68px; /* 14px card pad + 44px icon + 10px gap */
    min-height: 56px;
    overflow: hidden;
    border-radius: 8px;
  }

  /* Idle-state name (#799): no border, canvas-colored band — invisible, but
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

  /* Keep the connection points mounted: Svelte Flow measures these anchors. */
  @media (hover: hover) and (pointer: fine) {
    .nb-card:not(:hover):not(:focus-within) .node-lifecycle:not(.node-lifecycle-pending) {
      opacity: 0;
    }
    :global(.svelte-flow__node:not(.selected)) .nb-card:not(:hover):not(:focus-within) .node-console-shortcuts {
      opacity: 0;
    }
    .nb-card:where(:not(:hover):not(:focus-within):not([data-link-dragging='true'])) :global(.port-affordance) {
      opacity: 0;
    }
    :global(.svelte-flow__node:focus-within) .nb-card :global(.port-affordance) {
      opacity: 1;
    }
    /* Folded nodes always show their connection points and markers — the
       squircle's whole point is ports + status at a glance (#799). The
       higher-specificity folded rule overrides the hover reveal above. */
    .nb-card.is-folded :global(.port-affordance) {
      opacity: 1;
    }
  }
  /* Selection halo (#254) — Svelte Flow marks the wrapping element with
     .selected; ring the card itself so the halo hugs the rounded box. */
  :global(.svelte-flow__node.selected) .nb-card {
    box-shadow: 0 0 0 2px var(--card-canvas-halo);
  }
</style>
