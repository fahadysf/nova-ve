// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * PortInfoPopover capture action (#436):
 *
 * 1. the capture controls appear only for the interface kind when the store
 *    context (lab path + node + interface) is present;
 * 2. Start issues the exact bounded POST with same-origin auth, downloads
 *    the PCAP, and reports the outcome;
 * 3. Cancel aborts the in-flight request (the backend cancels the capture
 *    on disconnect) and closing the popover aborts it too;
 * 4. structured refusals surface their server message.
 */

import { fireEvent, render, waitFor } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
import PortInfoPopover from '$lib/components/canvas/PortInfoPopover.svelte';
import { labState } from '$lib/stores/labState';
import { selectedPortInfoStore } from '$lib/stores/portInfo';
import { toastStore } from '$lib/stores/toasts';
import { CAPTURE_DURATION_DEFAULT_S, PCAP_MEDIA_TYPE } from '$lib/services/interfaceCapture';

const PCAP_FILENAME = 'node3-if2-20261129T170500.pcap';
const CAPTURE_URL = `/api/labs/demo.json/nodes/3/interfaces/2/capture?duration_s=${CAPTURE_DURATION_DEFAULT_S}`;

const baseAnchor: DOMRect = {
  x: 100, y: 100, left: 100, top: 100, right: 110, bottom: 110, width: 10, height: 10,
  toJSON() { return {}; },
} as DOMRect;

interface PopoverProps {
  kind?: 'interface' | 'network';
  [key: string]: unknown;
}

function popoverProps(props: PopoverProps = {}) {
  return {
    kind: 'interface' as const,
    interfaceName: 'Gi3',
    plannedMac: null,
    liveMac: null,
    peerLabel: null,
    status: 'unknown' as const,
    speed: null,
    mtu: null,
    duplex: null,
    anchorRect: baseAnchor,
    placement: 'right' as const,
    ...props,
  };
}

function setStoreContext(labPath = 'demo.json') {
  selectedPortInfoStore.set({
    kind: 'interface',
    nodeId: 3,
    interfaceIndex: 2,
    anchorRect: baseAnchor,
    interfaceName: 'Gi3',
    plannedMac: null,
  });
  labState.setLabId(labPath);
}

function pcapResponse(): Response {
  return new Response('pcap-bytes', {
    status: 200,
    headers: {
      'Content-Type': PCAP_MEDIA_TYPE,
      'Content-Disposition': `attachment; filename="${PCAP_FILENAME}"`,
      'X-Capture-Stop-Reason': 'duration',
      'X-Capture-Packets': '4242',
    },
  });
}

function stubDownload() {
  const createUrl = vi.fn(() => 'blob:pcap');
  const revokeUrl = vi.fn();
  vi.stubGlobal('URL', Object.assign(class extends URL {}, {
    createObjectURL: createUrl,
    revokeObjectURL: revokeUrl,
  }));
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  return { click };
}

afterEach(async () => {
  // Let downloadPcap's deferred revoke fire while the URL stub is still in
  // place (jsdom has no createObjectURL/revokeObjectURL of its own).
  await new Promise((resolve) => setTimeout(resolve, 5));
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  selectedPortInfoStore.set(null);
  labState.setLabId('');
  // The popover portals to document.body; clean up between cases.
  document
    .querySelectorAll('[data-testid="port-info-popover"]')
    .forEach((node) => node.parentNode?.removeChild(node));
});

describe('PortInfoPopover capture action (#436)', () => {
  it('shows the capture controls for an interface with store context', () => {
    setStoreContext();
    render(PortInfoPopover, { props: popoverProps() });

    expect(document.querySelector('[data-testid="popover-capture"]')).not.toBeNull();
    expect(document.querySelector('[data-testid="popover-capture-start"]')).not.toBeNull();
    expect(document.querySelector('[data-testid="popover-capture-duration"]')).not.toBeNull();
    expect(document.querySelector('[data-testid="popover-capture-cancel"]')).toBeNull();
  });

  it('hides the capture controls for networks and without store context', () => {
    setStoreContext();
    render(PortInfoPopover, { props: popoverProps({ kind: 'network' }) });
    expect(document.querySelector('[data-testid="popover-capture"]')).toBeNull();
  });

  it('hides the capture controls when the popover has no node context', () => {
    selectedPortInfoStore.set(null);
    render(PortInfoPopover, { props: popoverProps() });
    expect(document.querySelector('[data-testid="popover-capture"]')).toBeNull();
  });

  it('starts the bounded capture with same-origin auth, downloads the PCAP, and reports it', async () => {
    setStoreContext();
    const fetchMock = vi.fn(async () => pcapResponse());
    vi.stubGlobal('fetch', fetchMock);
    const { click } = stubDownload();
    render(PortInfoPopover, { props: popoverProps() });

    await fireEvent.click(document.querySelector('[data-testid="popover-capture-start"]')!);

    await waitFor(() => {
      expect(document.querySelector('[data-testid="popover-capture-status"]')?.textContent)
        .toContain(`Saved ${PCAP_FILENAME}`);
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(CAPTURE_URL);
    expect(init.method).toBe('POST');
    expect(init.credentials).toBe('include');
    expect(init.signal).toBeInstanceOf(AbortSignal);
    expect(click).toHaveBeenCalledTimes(1);

    const toasts = get(toastStore);
    expect(toasts.some((toast) => toast.kind === 'success' && toast.message.includes(PCAP_FILENAME))).toBe(true);
    // Done, not busy: the Start control is back.
    expect(document.querySelector('[data-testid="popover-capture-start"]')).not.toBeNull();
  });

  it('honours the selected duration and a nested lab path', async () => {
    setStoreContext('Shared/folder/nested');
    const fetchMock = vi.fn(async () => pcapResponse());
    vi.stubGlobal('fetch', fetchMock);
    stubDownload();
    render(PortInfoPopover, { props: popoverProps() });

    await fireEvent.change(document.querySelector('[data-testid="popover-capture-duration"]')!, {
      target: { value: '30' },
    });
    await fireEvent.click(document.querySelector('[data-testid="popover-capture-start"]')!);

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        '/api/labs/Shared/folder/nested/nodes/3/interfaces/2/capture?duration_s=30',
        expect.objectContaining({ method: 'POST', credentials: 'include' })
      );
    });
  });

  it('cancel aborts the in-flight request and reports the cancellation', async () => {
    setStoreContext();
    let signal: AbortSignal | undefined;
    const fetchMock = vi.fn(
      (_url: string, init: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          signal = init.signal;
          signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
        })
    );
    vi.stubGlobal('fetch', fetchMock);
    render(PortInfoPopover, { props: popoverProps() });

    await fireEvent.click(document.querySelector('[data-testid="popover-capture-start"]')!);
    expect(document.querySelector('[data-testid="popover-capture-cancel"]')).not.toBeNull();

    await fireEvent.click(document.querySelector('[data-testid="popover-capture-cancel"]')!);
    await waitFor(() => {
      expect(document.querySelector('[data-testid="popover-capture-status"]')?.textContent)
        .toContain('Capture cancelled.');
    });
    expect(signal?.aborted).toBe(true);
    // The row is interactive again after cancelling.
    expect(document.querySelector('[data-testid="popover-capture-start"]')).not.toBeNull();
  });

  it('aborting on close: unmounting the popover cancels the capture', async () => {
    setStoreContext();
    let signal: AbortSignal | undefined;
    vi.stubGlobal(
      'fetch',
      vi.fn(
        (_url: string, init: RequestInit) =>
          new Promise<Response>((_resolve, reject) => {
            signal = init.signal;
            signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
          })
      )
    );
    const view = render(PortInfoPopover, { props: popoverProps() });

    await fireEvent.click(document.querySelector('[data-testid="popover-capture-start"]')!);
    view.unmount();

    await waitFor(() => expect(signal?.aborted).toBe(true));
  });

  it('surfaces a structured refusal with its server message', async () => {
    setStoreContext();
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            code: 409,
            status: 'fail',
            reason: 'node_not_running',
            message: 'The node is stopped.',
          }),
          { status: 409, headers: { 'Content-Type': 'application/json' } }
        )
      )
    );
    render(PortInfoPopover, { props: popoverProps() });

    await fireEvent.click(document.querySelector('[data-testid="popover-capture-start"]')!);

    await waitFor(() => {
      expect(document.querySelector('[data-testid="popover-capture-status"]')?.textContent)
        .toContain('The node is stopped.');
    });
    const toasts = get(toastStore);
    expect(toasts.some((toast) => toast.kind === 'error' && toast.message.includes('The node is stopped.'))).toBe(true);
  });
});
