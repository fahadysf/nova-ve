// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Interface packet capture (#436) — download/cancel helper for
 * `POST /api/labs/{lab_path}/nodes/{node_id}/interfaces/{interface_index}/capture`.
 *
 * The controller holds the capture open for `duration_s` — bounded 1..60 on
 * the backend (`CAPTURE_LIMITS`) and clamped to the same window here — and
 * cancels it on the host when the client disconnects, so the caller's
 * AbortController is a real cancel, not a UI hint. Refusals arrive as
 * structured envelopes `{code, status, "fail", reason, message}` and surface
 * as `ApiError` with the machine `reason` attached; success is the PCAP
 * bytes plus `Content-Disposition` / `X-Capture-*` headers.
 */

import { ApiError, apiPostDownload } from '$lib/api';
import type { NodeData } from '$lib/types';

/** Mirror of the backend `CAPTURE_LIMITS['duration_s']` (default, min, max). */
export const CAPTURE_DURATION_DEFAULT_S = 10;
export const CAPTURE_DURATION_MIN_S = 1;
export const CAPTURE_DURATION_MAX_S = 60;

/** Duration choices offered by the popover; every value is in bounds. */
export const CAPTURE_DURATION_CHOICES_S = [5, 10, 30, 60] as const;

export const PCAP_MEDIA_TYPE = 'application/vnd.tcpdump.pcap';

export interface InterfaceCaptureTarget {
  labPath: string;
  nodeId: number;
  interfaceIndex: number;
}

export interface InterfaceCaptureResult {
  blob: Blob;
  filename: string;
  /** Why the capture ended: `duration`, `packet_limit`, or `byte_limit`. */
  stopReason: string | null;
  packets: number | null;
}

/**
 * Clamp a requested duration into the backend's 1..60 window. Tolerates the
 * string values a `<select>` binding can produce; anything unparsable falls
 * back to the backend default so the server never sees an out-of-range ask.
 */
export function clampCaptureDuration(value: number | string | null | undefined): number {
  // `Number(null)` is 0 and `Number('')` is 0 — both must read as "unset".
  if (value == null || (typeof value === 'string' && value.trim() === '')) {
    return CAPTURE_DURATION_DEFAULT_S;
  }
  const parsed = typeof value === 'number' ? value : Number(value);
  if (!Number.isFinite(parsed)) return CAPTURE_DURATION_DEFAULT_S;
  const rounded = Math.round(parsed);
  return Math.min(CAPTURE_DURATION_MAX_S, Math.max(CAPTURE_DURATION_MIN_S, rounded));
}

/** Exact request path (query included; `api.ts` adds the `/api` prefix). */
export function capturePath(
  target: InterfaceCaptureTarget,
  durationS: number | string | undefined = CAPTURE_DURATION_DEFAULT_S
): string {
  return `/labs/${target.labPath}/nodes/${target.nodeId}/interfaces/${target.interfaceIndex}/capture?duration_s=${clampCaptureDuration(durationS)}`;
}

const FILENAME_PATTERN = /filename\*?=(?:UTF-8'')?"?([^";]+)/i;

function parseFilename(disposition: string | null, target: InterfaceCaptureTarget): string {
  const name = disposition ? FILENAME_PATTERN.exec(disposition)?.[1]?.trim() : null;
  if (name) return name;
  return `node${target.nodeId}-if${target.interfaceIndex}-capture.pcap`;
}

/**
 * Start one bounded capture and resolve with the PCAP. Rejects with
 * `ApiError` (structured refusal, outage, or non-PCAP response) or with the
 * fetch `AbortError` when the caller aborts — check with
 * {@link isCaptureCancelled}.
 */
export async function captureInterface(
  target: InterfaceCaptureTarget,
  options: { durationS?: number | string; signal?: AbortSignal } = {}
): Promise<InterfaceCaptureResult> {
  const response = await apiPostDownload(capturePath(target, options.durationS), options.signal);
  const mediaType = (response.headers.get('Content-Type') ?? '').toLowerCase();
  if (!mediaType.startsWith(PCAP_MEDIA_TYPE)) {
    throw new ApiError('The server did not return a packet capture.');
  }
  const blob = await response.blob();
  const packetsHeader = response.headers.get('X-Capture-Packets');
  const packets = packetsHeader ? Number(packetsHeader) : null;
  return {
    blob,
    filename: parseFilename(response.headers.get('Content-Disposition'), target),
    stopReason: response.headers.get('X-Capture-Stop-Reason') || null,
    packets: packets !== null && Number.isFinite(packets) ? packets : null,
  };
}

/**
 * Why a capture on this node cannot start, or `''` when it can (#436/#473).
 * Shared by the port popover and the link inspector so both explain the
 * same refusals before Start: capture needs a running device on a host that
 * can capture. Anything the read model does not prove — stopped, a
 * non-running controller state (unknown/reserved), a host reporting
 * `capture: false` — is explained instead of failing after Start. An absent
 * host entry means "unknown", never "unsupported".
 */
export function captureUnavailableReason(
  node: Pick<NodeData, 'status' | 'runtime_state' | 'assigned_host_id'> | null | undefined,
  hostCapture: ReadonlyMap<string, boolean>
): string {
  if (!node) return '';
  if (node.status !== 2) return 'Start the device to capture packets.';
  const state = node.runtime_state;
  if (state && state !== 'running') return `The device is ${state}; capture needs it running.`;
  const hostId = node.assigned_host_id;
  if (hostId && hostCapture.get(hostId) === false) {
    return 'Packet capture is not available on the host running this device.';
  }
  return '';
}

/** True when the error is the caller's own cancel, not a failure. */
export function isCaptureCancelled(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError';
}

const STOP_REASON_LABELS: Record<string, string> = {
  duration: 'duration limit',
  packet_limit: 'packet limit',
  byte_limit: 'size limit',
};

/** One-line outcome for the popover status row, e.g. `Saved node3-if2-….pcap · 42 packets` . */
export function describeCaptureOutcome(result: InterfaceCaptureResult): string {
  const parts = [`Saved ${result.filename}`];
  if (result.packets !== null) parts.push(`${result.packets.toLocaleString()} packets`);
  const stop = result.stopReason ? STOP_REASON_LABELS[result.stopReason] : null;
  if (stop) parts.push(`stopped at ${stop}`);
  return parts.join(' · ');
}

/**
 * Save the PCAP as a browser download (object URL + synthetic link click).
 * Mirrors the IOL snapshot export flow: the link is removed immediately and
 * the object URL is revoked on the next tick.
 */
export function downloadPcap(blob: Blob, filename: string): void {
  if (typeof document === 'undefined') return;
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  try {
    link.click();
  } finally {
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  }
}
