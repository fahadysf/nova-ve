// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Capture session service units (#436 F6): the capture is owned here, not
 * by the popover — one session at a time, explicit cancel, lab-switch and
 * logout aborts, and a terminal outcome that stays until dismissed.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));

import { authStore } from '$lib/stores/auth';
import { labState } from '$lib/stores/labState';
import { PCAP_MEDIA_TYPE } from '$lib/services/interfaceCapture';
import {
  cancelCapture,
  captureSession,
  dismissCaptureResult,
  downloadLastCapture,
  resetCaptureSession,
  startCapture,
} from '$lib/services/captureSession';
import CaptureStatusBar from '$lib/components/CaptureStatusBar.svelte';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';

function pcapResponse(packets = 17): Response {
  return new Response('pcap-bytes', {
    status: 200,
    headers: {
      'Content-Type': PCAP_MEDIA_TYPE,
      'Content-Disposition': 'attachment; filename="node3-if2-x.pcap"',
      'X-Capture-Stop-Reason': 'duration',
      'X-Capture-Packets': String(packets),
    },
  });
}

function pendingCapture() {
  let signal: AbortSignal | undefined;
  const fetchMock = vi.fn(
    (_url: string, init: RequestInit) =>
      new Promise<Response>((_resolve, reject) => {
        signal = init.signal;
        signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
      })
  );
  vi.stubGlobal('fetch', fetchMock);
  return { signal: () => signal };
}

const target = { labPath: 'demo.json', nodeId: 3, interfaceIndex: 2 };

beforeEach(() => {
  resetCaptureSession();
  labState.setLabId('demo.json');
});

afterEach(async () => {
  // downloadPcap revokes its object URL on the next tick; let that fire while
  // the URL stub is still in place (jsdom has no revokeObjectURL of its own).
  await new Promise((resolve) => setTimeout(resolve, 5));
  resetCaptureSession();
  vi.unstubAllGlobals();
});

describe('captureSession (#436 F6)', () => {
  it('runs one capture at a time — a second start is refused while busy', async () => {
    pendingCapture();
    startCapture(target, { durationS: 10, interfaceName: 'Gi3' });
    startCapture({ ...target, interfaceIndex: 5 }, { durationS: 10, interfaceName: 'Et0' });

    const session = get(captureSession);
    expect(session?.target.interfaceIndex).toBe(2);
    cancelCapture();
    await waitFor(() => expect(get(captureSession)?.status).toBe('cancelled'));
  });

  it('keeps the saved PCAP and visible outcome until explicitly dismissed', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => pcapResponse(0)));
    const createUrl = vi.fn(() => 'blob:pcap');
    const revokeUrl = vi.fn();
    vi.stubGlobal('URL', Object.assign(class extends URL {}, {
      createObjectURL: createUrl,
      revokeObjectURL: revokeUrl,
    }));
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    startCapture(target, {
      durationS: 10, interfaceName: 'Gi3', nodeName: 'edge-1', capturePoint: 'host TAP of edge-1 Gi3',
    });
    await waitFor(() => expect(get(captureSession)?.status).toBe('saved'));
    const session = get(captureSession)!;
    expect(session.message).toContain('node3-if2-x.pcap');
    expect(session.capturePoint).toBe('host TAP of edge-1 Gi3');
    expect(session.result).toMatchObject({
      filename: 'node3-if2-x.pcap', packets: 0, stopReason: 'duration',
      blob: { size: 10, type: PCAP_MEDIA_TYPE },
    });
    expect(click).toHaveBeenCalledTimes(1);
    expect(downloadLastCapture()).toBe(true);
    expect(click).toHaveBeenCalledTimes(2);
    expect(createUrl).toHaveBeenLastCalledWith(session.result?.blob);

    // Persistent: the bar stays with the saved outcome.
    render(CaptureStatusBar);
    const bar = screen.getByTestId('capture-session-bar');
    expect(within(bar).getByTestId('capture-session-outcome')).toHaveTextContent('Gi3 on edge-1');
    expect(within(bar).getByTestId('capture-session-outcome')).toHaveTextContent('Saved node3-if2-x.pcap');

    await fireEvent.click(within(bar).getByTestId('capture-session-dismiss'));
    expect(screen.queryByTestId('capture-session-bar')).toBeNull();
    expect(get(captureSession)).toBeNull();
    expect(downloadLastCapture()).toBe(false);
    expect(click).toHaveBeenCalledTimes(2);
    click.mockRestore();
  });

  it('shows live progress with an explicit Cancel while capturing', async () => {
    pendingCapture();
    render(CaptureStatusBar);

    startCapture(target, { durationS: 30, interfaceName: 'Gi3', nodeName: 'edge-1' });
    const bar = await screen.findByTestId('capture-session-bar');
    expect(within(bar).getByText(/Capturing Gi3 on edge-1/)).toBeInTheDocument();
    expect(within(bar).getByTestId('capture-session-cancel')).toBeInTheDocument();

    await fireEvent.click(within(bar).getByTestId('capture-session-cancel'));
    await waitFor(() => expect(get(captureSession)?.status).toBe('cancelled'));
    // The cancellation stays visible — it never silently disappears.
    expect(within(screen.getByTestId('capture-session-bar')).getByTestId('capture-session-outcome'))
      .toHaveTextContent('Capture cancelled.');
  });

  it('aborts when the active lab changes', async () => {
    const { signal } = pendingCapture();
    startCapture(target, { durationS: 10, interfaceName: 'Gi3' });
    labState.setLabId('other.json');
    await waitFor(() => expect(signal()?.aborted).toBe(true));
    expect(get(captureSession)?.status).toBe('cancelled');
    // A lab switch is not an operator cancel and must not read like one.
    expect(get(captureSession)?.message).toBe('Capture stopped: lab changed.');
  });

  it('a finished capture of the previous lab is cleared, PCAP included, when the lab changes', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => pcapResponse()));
    vi.stubGlobal('URL', Object.assign(class extends URL {}, {
      createObjectURL: vi.fn(() => 'blob:pcap'),
      revokeObjectURL: vi.fn(),
    }));
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    startCapture(target, { durationS: 10, interfaceName: 'Gi3' });
    await waitFor(() => expect(get(captureSession)?.status).toBe('saved'));

    labState.setLabId('other.json');
    expect(get(captureSession)).toBeNull();
    click.mockRestore();
  });

  it('aborts on logout and leaves nothing on screen for the login page', async () => {
    const { signal } = pendingCapture();
    authStore.setUser({ id: 1, username: 'admin', role: 'admin', token: 'x' } as never);
    render(CaptureStatusBar);
    startCapture(target, { durationS: 10, interfaceName: 'Gi3', nodeName: 'edge-1' });
    await screen.findByTestId('capture-session-bar');
    authStore.clear();
    await waitFor(() => expect(signal()?.aborted).toBe(true));
    await waitFor(() => expect(screen.queryByTestId('capture-session-bar')).toBeNull());
    expect(get(captureSession)).toBeNull();
  });

  it('cannot dismiss or download a capture while it is running', async () => {
    pendingCapture();
    startCapture(target, { durationS: 10, interfaceName: 'Gi3' });
    dismissCaptureResult();
    expect(get(captureSession)).toMatchObject({ status: 'capturing', result: null });
    expect(downloadLastCapture()).toBe(false);
    cancelCapture();
    await waitFor(() => expect(get(captureSession)?.status).toBe('cancelled'));
  });
});
