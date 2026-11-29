<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts">
  import { onMount, tick } from 'svelte';
  import type { LiveMacState } from '$lib/types';
  import { labState } from '$lib/stores/labState';
  import { selectedPortInfoStore } from '$lib/stores/portInfo';
  import {
    CAPTURE_DURATION_CHOICES_S,
    CAPTURE_DURATION_DEFAULT_S,
    type InterfaceCaptureTarget,
  } from '$lib/services/interfaceCapture';
  import { captureSession, startCapture, cancelCapture } from '$lib/services/captureSession';
  import { hostCaptureStore } from '$lib/services/cluster';

  export let kind: 'interface' | 'network' = 'interface';
  export let interfaceName: string;
  export let plannedMac: string | null = null;
  export let liveMac: LiveMacState | null = null;
  export let peerLabel: string | null = null;
  export let status: 'up' | 'down' | 'unknown' = 'unknown';
  export let speed: string | null = null;
  export let mtu: string | null = null;
  export let duplex: string | null = null;
  export let anchorRect: DOMRect | null = null;
  export let placement: 'top' | 'right' | 'bottom' | 'left' = 'right';
  export let onClose: () => void = () => {};

  const GAP = 8;

  let popoverEl: HTMLElement | null = null;

  function portal(node: HTMLElement) {
    if (typeof document !== 'undefined') {
      document.body.appendChild(node);
    }
    return {
      destroy() {
        if (node.parentNode) {
          node.parentNode.removeChild(node);
        }
      },
    };
  }

  $: popoverPosition = (() => {
    if (!anchorRect) {
      return { left: 0, top: 0, transform: 'translate(0, 0)' };
    }
    switch (placement) {
      case 'top':
        return {
          left: anchorRect.left + anchorRect.width / 2,
          top: anchorRect.top - GAP,
          transform: 'translate(-50%, -100%)',
        };
      case 'bottom':
        return {
          left: anchorRect.left + anchorRect.width / 2,
          top: anchorRect.bottom + GAP,
          transform: 'translate(-50%, 0)',
        };
      case 'left':
        return {
          left: anchorRect.left - GAP,
          top: anchorRect.top + anchorRect.height / 2,
          transform: 'translate(-100%, -50%)',
        };
      case 'right':
      default:
        return {
          left: anchorRect.right + GAP,
          top: anchorRect.top + anchorRect.height / 2,
          transform: 'translate(0, -50%)',
        };
    }
  })();

  $: statusDotClass = (() => {
    switch (status) {
      case 'up':
        return 'bg-emerald-400';
      case 'down':
        return 'bg-red-400';
      case 'unknown':
      default:
        return 'bg-gray-500';
    }
  })();

  function handleWindowMouseDown(event: MouseEvent) {
    if (!popoverEl) return;
    const target = event.target as Node | null;
    if (target && popoverEl.contains(target)) return;
    onClose();
  }

  function handleWindowKeyDown(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      onClose();
    }
  }

  onMount(() => {
    if (typeof window === 'undefined') return;
    const timer = setTimeout(() => {
      window.addEventListener('mousedown', handleWindowMouseDown);
    }, 0);
    window.addEventListener('keydown', handleWindowKeyDown);
    // F14: the popover takes focus on open and returns it on close.
    returnFocusEl = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    popoverEl?.focus();
    return () => {
      clearTimeout(timer);
      window.removeEventListener('mousedown', handleWindowMouseDown);
      window.removeEventListener('keydown', handleWindowKeyDown);
      if (returnFocusEl && document.contains(returnFocusEl)) {
        returnFocusEl.focus();
      }
    };
  });

  $: liveMacRow = (() => {
    if (!liveMac || liveMac.state === 'unavailable') {
      return { text: '—', className: 'text-gray-500', mismatch: false };
    }
    if (liveMac.state === 'mismatch') {
      return {
        text: `${liveMac.live_mac ?? ''} !`,
        className: 'text-amber-300 font-semibold',
        mismatch: true,
      };
    }
    return {
      text: liveMac.live_mac ?? '—',
      className: 'text-gray-100',
      mismatch: false,
    };
  })();

  // --- Packet capture (#436) ---------------------------------------------------
  // The canvas renders this popover from `selectedPortInfoStore`, so the
  // capture context (node, interface, lab) is read from the stores instead
  // of threading new props through the runtime canvas.
  //
  // F6: the capture itself is owned by the captureSession service — closing
  // this popover (outside mousedown, Escape, Zen mode) no longer aborts a
  // running capture; only an explicit Cancel, a lab switch, or logout does.
  // The persistent progress/Cancel control lives in CaptureStatusBar.

  $: captureTarget = (() => {
    if (kind !== 'interface') return null;
    const info = $selectedPortInfoStore;
    const labPath = $labState?.labId?.trim();
    if (!info || info.kind !== 'interface' || info.nodeId == null || info.interfaceIndex == null) return null;
    if (!labPath) return null;
    return { labPath, nodeId: info.nodeId, interfaceIndex: info.interfaceIndex } satisfies InterfaceCaptureTarget;
  })();

  let captureDurationS: number = CAPTURE_DURATION_DEFAULT_S;

  $: session = $captureSession;
  /** The running (or finished) session for THIS interface, if any. */
  $: ownSession = session && session.target.nodeId === captureTarget?.nodeId
      && session.target.interfaceIndex === captureTarget?.interfaceIndex
    ? session
    : null;
  $: captureBusy = session?.status === 'capturing';
  $: captureBlockedElsewhere = captureBusy && !ownSession;

  // The canvas primes the host list (names and capabilities) on mount.
  // Capture needs a running device on a host that can capture. Anything the
  // read model does not prove (stopped, unknown/reserved, a host reporting
  // `capture: false`) is explained up front instead of failing after Start.
  $: captureNode = captureTarget ? $labState?.nodes?.[String(captureTarget.nodeId)] : null;
  $: captureUnavailable = (() => {
    if (!captureNode) return '';
    if (captureNode.status !== 2) return 'Start the device to capture packets.';
    const state = captureNode.runtime_state;
    if (state && state !== 'running') return `The device is ${state}; capture needs it running.`;
    const hostId = captureNode.assigned_host_id;
    if (hostId && $hostCaptureStore.get(hostId) === false) {
      return 'Packet capture is not available on the host running this device.';
    }
    return '';
  })();

  function startPopoverCapture() {
    const target = captureTarget;
    if (!target || captureBusy) return;
    startCapture(target, {
      durationS: captureDurationS,
      interfaceName,
      nodeName: $labState?.nodes?.[String(target.nodeId)]?.name ?? null
    });
  }

  function clamp(): number {
    // Select bindings can hand back strings; the service clamps for the wire.
    const value = Number(captureDurationS);
    return Number.isFinite(value) ? value : CAPTURE_DURATION_DEFAULT_S;
  }

  // --- Focus management (#436 F14) ---------------------------------------------
  // The popover takes focus on open, keeps it through the Start/Cancel swap
  // while a capture runs, and returns it to the port when it closes.
  let returnFocusEl: HTMLElement | null = null;
  let startButton: HTMLButtonElement | null = null;
  let cancelButton: HTMLButtonElement | null = null;

  function focusActiveControl() {
    const active = document.activeElement;
    const inside = popoverEl && active instanceof Node && popoverEl.contains(active);
    if (!inside) return;
    (captureBusy ? cancelButton : startButton)?.focus();
  }

  // Re-runs when the popover mounts and whenever the Start/Cancel control
  // swaps, so focus never lands on a removed button (F14).
  $: captureControlSwap = `${popoverEl ? 'el' : 'none'}:${captureBusy}`;
  $: if (captureControlSwap) {
    void tick().then(() => focusActiveControl());
  }
</script>

<div
  bind:this={popoverEl}
  use:portal
  class="fixed z-[2147483646] min-w-[220px] rounded-lg border border-gray-700 bg-gray-900/95 px-3 py-2 text-[11px] text-gray-100 shadow-xl shadow-black/40 backdrop-blur"
  style:left={`${popoverPosition.left}px`}
  style:top={`${popoverPosition.top}px`}
  style:transform={popoverPosition.transform}
  data-testid="port-info-popover"
  role="dialog"
  aria-label={`Port info for ${interfaceName}`}
  tabindex="-1"
>
  <div class="space-y-1.5">
    <div class="font-mono text-[12px] font-semibold text-gray-100" data-testid="popover-interface-name">
      {interfaceName}
    </div>

    {#if kind === 'interface'}
      <div class="flex items-baseline justify-between gap-3" data-testid="popover-planned-mac">
        <span class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Planned</span>
        <span class="font-mono text-gray-300">{plannedMac ?? '—'}</span>
      </div>

      <div class="flex items-baseline justify-between gap-3">
        <span class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Live</span>
        <span class={`font-mono ${liveMacRow.className}`} data-testid="popover-live-mac">
          {liveMacRow.text}
        </span>
      </div>
    {/if}

    <div class="flex items-baseline justify-between gap-3" data-testid="popover-peer">
      <span class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Connected to</span>
      <span class="text-gray-200">{peerLabel ?? '—'}</span>
    </div>

    <div class="flex items-center justify-between gap-3" data-testid="popover-status">
      <span class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Status</span>
      <span class="inline-flex items-center gap-1.5 text-gray-200">
        <span
          class={`inline-block h-2 w-2 rounded-full ${statusDotClass}`}
          data-testid="popover-status-dot"
          aria-hidden="true"
        ></span>
        <span>{status}</span>
      </span>
    </div>

    <div class="flex items-baseline justify-between gap-3" data-testid="popover-speed">
      <span class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Speed</span>
      <span class="text-gray-200">{speed ?? '—'}</span>
    </div>

    <div class="flex items-baseline justify-between gap-3" data-testid="popover-mtu">
      <span class="text-[10px] uppercase tracking-[0.05em] text-gray-500">MTU</span>
      <span class="text-gray-200">{mtu ?? '—'}</span>
    </div>

    <div class="flex items-baseline justify-between gap-3" data-testid="popover-duplex">
      <span class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Duplex</span>
      <span class="text-gray-200">{duplex ?? '—'}</span>
    </div>

    {#if kind === 'interface' && captureTarget}
      <div class="mt-1.5 space-y-1 border-t border-gray-700 pt-1.5" data-testid="popover-capture">
        <div class="flex items-center justify-between gap-3">
          <span class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Packet capture</span>
          {#if ownSession?.status === 'capturing'}
            <button
              type="button"
              bind:this={cancelButton}
              class="rounded border border-gray-600 px-1.5 py-0.5 text-[11px] text-gray-200 transition-colors hover:border-red-400 hover:text-red-300"
              data-testid="popover-capture-cancel"
              on:click={cancelCapture}
            >
              Cancel
            </button>
          {:else}
            <span class="inline-flex items-center gap-1.5">
              <select
                bind:value={captureDurationS}
                data-testid="popover-capture-duration"
                aria-label="Capture duration in seconds"
                class="rounded border border-gray-600 bg-gray-800 px-1 py-0.5 font-mono text-[11px] text-gray-200"
              >
                {#each CAPTURE_DURATION_CHOICES_S as choice (choice)}
                  <option value={choice}>{choice}s</option>
                {/each}
              </select>
              <button
                type="button"
                bind:this={startButton}
                class="rounded border border-gray-600 px-1.5 py-0.5 text-[11px] text-gray-100 transition-colors hover:border-emerald-400 hover:text-emerald-300 disabled:cursor-not-allowed disabled:opacity-50"
                disabled={captureBlockedElsewhere || captureUnavailable !== ''}
                title={captureBlockedElsewhere ? 'Another packet capture is already running.' : captureUnavailable || undefined}
                data-testid="popover-capture-start"
                on:click={startPopoverCapture}
              >
                Start
              </button>
            </span>
          {/if}
        </div>
        {#if ownSession}
          <div
            class={ownSession.status === 'failed' ? 'text-red-300' : 'text-gray-300'}
            data-testid="popover-capture-status"
            role="status"
          >
            {#if ownSession.status === 'capturing'}
              Capturing for {clamp()}s… (keeps running if this closes)
            {:else}
              {ownSession.message}
            {/if}
          </div>
        {:else if captureUnavailable}
          <div class="text-gray-400" data-testid="popover-capture-unavailable" role="status">
            {captureUnavailable}
          </div>
        {:else if captureBlockedElsewhere}
          <div class="text-gray-400" data-testid="popover-capture-status" role="status">
            Another capture is running — cancel it first.
          </div>
        {/if}
      </div>
    {/if}
  </div>
</div>
