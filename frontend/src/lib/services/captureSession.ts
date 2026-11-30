// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Interface capture session (#436) — the owner of a running capture.
 *
 * F6: the capture used to live inside the port info popover, so any click
 * on the canvas (the popover's outside-mousedown close), Escape, or Zen
 * mode unmounted it and aborted a capture of up to 60 s. The session is
 * module-level state instead: the popover only *starts* it, and a
 * persistent control (CaptureStatusBar) renders progress, explicit
 * Cancel, and the final outcome for as long as the operator needs it.
 *
 * Lifecycle rules (review #436 F6):
 * - abort on explicit cancel (Cancel button);
 * - abort when the active lab changes (labState labId switch);
 * - abort on logout (authStore clears);
 * - terminal outcomes (saved / failed / cancelled) stay visible until
 *   dismissed — never auto-hidden.
 */

import { get, writable } from 'svelte/store';
import type { Readable } from 'svelte/store';
import { labState } from '$lib/stores/labState';
import { authStore } from '$lib/stores/auth';
import { toastStore } from '$lib/stores/toasts';
import {
  captureInterface,
  describeCaptureOutcome,
  downloadPcap,
  isCaptureCancelled,
  type InterfaceCaptureResult,
  type InterfaceCaptureTarget,
} from '$lib/services/interfaceCapture';

export type CaptureSessionStatus = 'capturing' | 'saved' | 'cancelled' | 'failed';

export interface CaptureSession {
  /** What is (or was) being captured, for labels and re-issue. */
  target: InterfaceCaptureTarget;
  /** Display labels captured at start; the popover may be long gone. */
  interfaceName: string;
  nodeName: string | null;
  /**
   * Where the packets are observed (#473), e.g. "host TAP of R1 eth0" —
   * shown with the outcome so the artifact names its real capture point.
   */
  capturePoint: string | null;
  durationS: number;
  startedAtMs: number;
  status: CaptureSessionStatus;
  /** Human outcome/error line for the persistent control. */
  message: string;
  /**
   * The finished PCAP of a `saved` session (#473), kept so it can be
   * downloaded again from the link inspector after the automatic download.
   * Dropped on dismiss, the next capture, a lab switch and logout.
   */
  result: InterfaceCaptureResult | null;
}

interface CaptureSessionState {
  session: CaptureSession | null;
}

const { subscribe, update } = writable<CaptureSessionState>({ session: null });

/** Live capture session; null when idle. */
export const captureSession: Readable<CaptureSession | null> = {
  subscribe(run) {
    return subscribe((state) => run(state.session));
  }
};

let controller: AbortController | null = null;
let sessionToken = 0;
/** Why the running capture is being aborted; set before `abort()`. */
let abortMessage: string | null = null;

/**
 * Start one bounded capture. A capture is already running → no-op (the
 * backend refuses a second one with `capture_busy` anyway); the persistent
 * control keeps the first visible.
 */
export function startCapture(
  target: InterfaceCaptureTarget,
  options: {
    durationS?: number | string;
    interfaceName?: string;
    nodeName?: string | null;
    capturePoint?: string | null;
  } = {}
): void {
  if (controller) return;
  const token = ++sessionToken;
  controller = new AbortController();
  const session: CaptureSession = {
    target,
    interfaceName: options.interfaceName ?? `node ${target.nodeId} if${target.interfaceIndex}`,
    nodeName: options.nodeName ?? null,
    capturePoint: options.capturePoint ?? null,
    durationS: Number(options.durationS) || 10,
    startedAtMs: Date.now(),
    status: 'capturing',
    message: 'Capturing…',
    result: null
  };
  update((state) => ({ ...state, session }));
  void runCapture(session, token, controller.signal);
}

async function runCapture(session: CaptureSession, token: number, signal: AbortSignal): Promise<void> {
  try {
    const result = await captureInterface(session.target, {
      durationS: session.durationS,
      signal
    });
    downloadPcap(result.blob, result.filename);
    const outcome = describeCaptureOutcome(result);
    finish(token, 'saved', outcome, result);
    toastStore.push(`Packet capture saved: ${result.filename}`, 'success');
  } catch (error) {
    if (isCaptureCancelled(error)) {
      finish(token, 'cancelled', abortMessage ?? 'Capture cancelled.');
      abortMessage = null;
      return;
    }
    const message = error instanceof Error ? error.message : 'The packet capture failed.';
    finish(token, 'failed', message);
    toastStore.push(message, 'error');
  }
}

function finish(
  token: number,
  status: CaptureSessionStatus,
  message: string,
  result: InterfaceCaptureResult | null = null
): void {
  if (token !== sessionToken) return;
  controller = null;
  update((state) => ({
    session: state.session ? { ...state.session, status, message, result } : state.session
  }));
}

/**
 * Download the last saved PCAP again (#473). Returns false when there is
 * nothing to download (no session, not saved, or already dismissed).
 */
export function downloadLastCapture(): boolean {
  const session = get(captureSession);
  const result = session?.status === 'saved' ? session.result : null;
  if (!result) return false;
  downloadPcap(result.blob, result.filename);
  return true;
}

/** Explicit cancel: aborts the in-flight request (the host stops capturing). */
export function cancelCapture(): void {
  abortMessage = null;
  controller?.abort();
}

/** Clear a terminal outcome; no-op while a capture is running. */
export function dismissCaptureResult(): void {
  if (controller) return;
  sessionToken += 1;
  update(() => ({ session: null }));
}

/** Test hook: reset module state between cases. */
export function resetCaptureSession(): void {
  abortMessage = null;
  controller?.abort();
  controller = null;
  sessionToken += 1;
  update(() => ({ session: null }));
}

// ── lifecycle guards ────────────────────────────────────────────────────────
// Lab switch and logout abort a running capture: the route enforces lab
// access, so a capture must never outlive the lab it belongs to, and a
// logged-out tab has no business holding a request open.
let lastLabId: string | null | undefined;
labState.subscribe((state) => {
  if (lastLabId === undefined) {
    lastLabId = state.labId;
    return;
  }
  if (state.labId !== lastLabId) {
    lastLabId = state.labId;
    if (controller) {
      abortMessage = 'Capture stopped: lab changed.';
      controller.abort();
    } else {
      // A finished capture of the previous lab (and its PCAP) goes with it.
      sessionToken += 1;
      update(() => ({ session: null }));
    }
  }
});

authStore.subscribe((state) => {
  if (!state.authenticated) {
    // Nothing of the signed-out user's session (interface and node names)
    // may stay on screen, least of all on the login page.
    resetCaptureSession();
  }
});
