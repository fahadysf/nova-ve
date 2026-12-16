// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Interface capture service units (#436) — the download/cancel helper for
 * POST /api/labs/{lab}/nodes/{id}/interfaces/{index}/capture:
 * bounded duration_s, exact request path, same-origin auth, structured
 * failure envelopes, abort-vs-outage, PCAP blob + header parsing, and the
 * browser download flow.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Blob as NodeBlob } from 'node:buffer';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));

import { goto } from '$app/navigation';
import { ApiError } from '$lib/api';
import {
  CAPTURE_DURATION_DEFAULT_S,
  CAPTURE_DURATION_MAX_S,
  CAPTURE_DURATION_MIN_S,
  PCAP_MEDIA_TYPE,
  captureInterface,
  capturePath,
  clampCaptureDuration,
  describeCaptureOutcome,
  downloadPcap,
  isCaptureCancelled,
} from '$lib/services/interfaceCapture';

// The pinned jsdom's Blob has no text(), and on Node 24 Response#blob() takes
// the Blob constructor from the global object, so a capture's blob would lack
// the method a browser has. On Node 22 undici uses node:buffer's Blob itself,
// which is why CI never sees it (#747).
beforeEach(() => vi.stubGlobal('Blob', NodeBlob));

afterEach(() => vi.unstubAllGlobals());

const target = { labPath: 'demo.json', nodeId: 3, interfaceIndex: 2 };

function pcapResponse(overrides: Record<string, string> = {}, body = 'pcap-bytes'): Response {
  return new Response(body, {
    status: 200,
    headers: {
      'Content-Type': PCAP_MEDIA_TYPE,
      'Content-Disposition': 'attachment; filename="node3-if2-20261129T170500.pcap"',
      'X-Capture-Stop-Reason': 'packet_limit',
      'X-Capture-Packets': '4242',
      ...overrides,
    },
  });
}

function stubFetch(respond: () => Response | Promise<Response>): ReturnType<typeof vi.fn> {
  const mock = vi.fn(async () => respond());
  vi.stubGlobal('fetch', mock);
  return mock;
}

describe('clampCaptureDuration', () => {
  it('keeps in-window values, rounding halves away from the default', () => {
    expect(clampCaptureDuration(10)).toBe(10);
    expect(clampCaptureDuration(1)).toBe(1);
    expect(clampCaptureDuration(60)).toBe(60);
    expect(clampCaptureDuration(29.6)).toBe(30);
    // A <select> binding can hand back strings; they parse.
    expect(clampCaptureDuration('30')).toBe(30);
  });

  it('clamps out-of-window asks into the backend limits', () => {
    expect(clampCaptureDuration(0)).toBe(CAPTURE_DURATION_MIN_S);
    expect(clampCaptureDuration(-5)).toBe(CAPTURE_DURATION_MIN_S);
    expect(clampCaptureDuration(9999)).toBe(CAPTURE_DURATION_MAX_S);
  });

  it('falls back to the backend default for unparsable input', () => {
    expect(clampCaptureDuration(null)).toBe(CAPTURE_DURATION_DEFAULT_S);
    expect(clampCaptureDuration(undefined)).toBe(CAPTURE_DURATION_DEFAULT_S);
    expect(clampCaptureDuration('nope')).toBe(CAPTURE_DURATION_DEFAULT_S);
    expect(clampCaptureDuration(Number.NaN)).toBe(CAPTURE_DURATION_DEFAULT_S);
  });
});

describe('capturePath', () => {
  it('builds the exact lab-scoped path with the bounded duration', () => {
    expect(capturePath(target, 30)).toBe(
      '/labs/demo.json/nodes/3/interfaces/2/capture?duration_s=30'
    );
  });

  it('keeps nested lab paths intact and clamps the duration into the query', () => {
    expect(capturePath({ labPath: 'Shared/folder/nested', nodeId: 12, interfaceIndex: 0 }, 600)).toBe(
      '/labs/Shared/folder/nested/nodes/12/interfaces/0/capture?duration_s=60'
    );
    expect(capturePath(target, 0)).toContain('duration_s=1');
  });
});

describe('captureInterface', () => {
  it('POSTs with same-origin auth and resolves the PCAP plus capture headers', async () => {
    const fetchMock = stubFetch(() => pcapResponse());
    const result = await captureInterface(target, { durationS: 30 });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/labs/demo.json/nodes/3/interfaces/2/capture?duration_s=30');
    expect(init.method).toBe('POST');
    expect(init.credentials).toBe('include');

    expect(result.filename).toBe('node3-if2-20261129T170500.pcap');
    expect(result.stopReason).toBe('packet_limit');
    expect(result.packets).toBe(4242);
    expect(result.blob.type).toBe(PCAP_MEDIA_TYPE);
    expect(await result.blob.text()).toBe('pcap-bytes');
  });

  it('never sends an out-of-bounds duration, whatever the caller asked', async () => {
    const fetchMock = stubFetch(() => pcapResponse());
    await captureInterface(target, { durationS: 5000 });
    expect(fetchMock.mock.calls[0][0]).toContain('duration_s=60');
  });

  it('falls back to a stable filename and null metadata without headers', async () => {
    stubFetch(() =>
      pcapResponse({ 'Content-Disposition': '', 'X-Capture-Stop-Reason': '', 'X-Capture-Packets': '' })
    );
    const result = await captureInterface(target);
    expect(result.filename).toBe('node3-if2-capture.pcap');
    expect(result.stopReason).toBeNull();
    expect(result.packets).toBeNull();
  });

  it('surfaces a structured refusal as an ApiError carrying the reason', async () => {
    stubFetch(() =>
      new Response(
        JSON.stringify({
          code: 409,
          status: 'fail',
          reason: 'capture_busy',
          message: 'Another capture is already running on this host.',
        }),
        { status: 409, headers: { 'Content-Type': 'application/json' } }
      )
    );

    const error = await captureInterface(target).catch((err: unknown) => err);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      statusCode: 409,
      responseCode: 409,
      reason: 'capture_busy',
      message: 'Another capture is already running on this host.',
    });
  });

  it('treats a 401 envelope as an auth failure and redirects to login', async () => {
    stubFetch(() =>
      new Response(
        JSON.stringify({ code: 401, status: 'fail', reason: 'access_denied', message: 'Access denied.' }),
        { status: 401, headers: { 'Content-Type': 'application/json' } }
      )
    );

    const error = await captureInterface(target).catch((err: unknown) => err);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).unauthorized).toBe(true);
    expect(goto).toHaveBeenCalledWith(expect.stringMatching(/^\/login\?next=/));
  });

  it('rejects a 200 response that is not a PCAP', async () => {
    stubFetch(() => new Response('{"code":200}', { headers: { 'Content-Type': 'application/json' } }));
    const error = await captureInterface(target).catch((err: unknown) => err);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as Error).message).toBe('The server did not return a packet capture.');
  });

  it('reports a caller abort as cancelled, not failed', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(
        (_url: string, init: RequestInit) =>
          new Promise<Response>((_resolve, reject) => {
            init.signal?.addEventListener('abort', () =>
              reject(new DOMException('Aborted', 'AbortError'))
            );
          })
      )
    );

    const controller = new AbortController();
    const pending = captureInterface(target, { signal: controller.signal });
    controller.abort();
    const error = await pending.catch((err: unknown) => err);
    expect(isCaptureCancelled(error)).toBe(true);
    expect(error).not.toBeInstanceOf(ApiError);
  });

  it('wraps a backend outage in a reachable-API ApiError, not a raw TypeError', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('fetch failed'); }));
    const error = await captureInterface(target).catch((err: unknown) => err);
    expect(error).toBeInstanceOf(ApiError);
    expect(isCaptureCancelled(error)).toBe(false);
    expect((error as Error).message).toBe(
      'Unable to reach the API. Check the backend connection and try again.'
    );
  });
});

describe('describeCaptureOutcome', () => {
  it('summarizes filename, packets, and the stop reason', () => {
    expect(
      describeCaptureOutcome({ filename: 'node3-if2-x.pcap', stopReason: 'byte_limit', packets: 4242, blob: new Blob() })
    ).toBe('Saved node3-if2-x.pcap · 4,242 packets · stopped at size limit');
  });

  it('omits what the server did not report', () => {
    expect(
      describeCaptureOutcome({ filename: 'node3-if2-x.pcap', stopReason: null, packets: null, blob: new Blob() })
    ).toBe('Saved node3-if2-x.pcap');
  });
});

describe('downloadPcap', () => {
  it('downloads through an object URL, then removes the link and revokes the URL', async () => {
    const createUrl = vi.fn(() => 'blob:pcap');
    const revokeUrl = vi.fn();
    vi.stubGlobal('URL', Object.assign(class extends URL {}, {
      createObjectURL: createUrl,
      revokeObjectURL: revokeUrl,
    }));
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    try {
      downloadPcap(new Blob(['pcap'], { type: PCAP_MEDIA_TYPE }), 'node3-if2-x.pcap');
      expect(createUrl).toHaveBeenCalledTimes(1);
      expect(click).toHaveBeenCalledTimes(1);
      // The synthetic link never lingers in the document.
      expect(document.querySelector('a[download="node3-if2-x.pcap"]')).toBeNull();
      await new Promise((resolve) => setTimeout(resolve, 5));
      expect(revokeUrl).toHaveBeenCalledWith('blob:pcap');
    } finally {
      click.mockRestore();
    }
  });
});
