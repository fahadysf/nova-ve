// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { apiRequest, ApiError } from '$lib/api';
import { dragLinkStore, getDragLinkSnapshot, type DragLinkSnapshot } from '$lib/stores/dragLink';
import { labState, type LabEditorState } from '$lib/stores/labState';
import { toastStore } from '$lib/stores/toasts';
import type { Link, LinkStyle } from '$lib/types';
import type { CanvasLinkAppearanceChange } from './canvasHistoryWire';
import { createdFromLinkResponse, type LinkCreateResponse } from './linkCreate';

export interface CanvasLinkConfirmationDetail {
  styleOverride: LinkStyle;
  sourceInterfaceIndex?: number;
  targetInterfaceIndex?: number;
}

interface CanvasLinkMutationOptions {
  readState: () => LabEditorState;
  getLabId: () => string;
  isCurrentLab: () => boolean;
  getLinkIndexesForEdge: (edgeId: string) => number[];
  adoptRevision: (response: unknown) => boolean;
  saveLinkAppearance: (changes: CanvasLinkAppearanceChange[]) => Promise<number | null>;
  recalculateNetworks: () => void;
  publishFlowState: () => void;
  requestSnapshot: () => void;
  dispatchCanvasChange: (reason: 'topology' | 'link-create-reload') => void;
  clearDragSourceAnchor: () => void;
}

/** Bind link writes to one canvas while reading current state at each adoption step. */
export function createCanvasLinkMutations({
  readState,
  getLabId,
  isCurrentLab,
  getLinkIndexesForEdge,
  adoptRevision,
  saveLinkAppearance,
  recalculateNetworks,
  publishFlowState,
  requestSnapshot,
  dispatchCanvasChange,
  clearDragSourceAnchor,
}: CanvasLinkMutationOptions) {
  async function deleteLink(edgeId: string) {
    const indexes = getLinkIndexesForEdge(edgeId);
    if (indexes.length === 0) {
      return;
    }

    const deleteIndexes = new Set(indexes);
    const linksToDelete = indexes
      .map((index) => readState().links[index])
      .filter((link): link is Link => !!link?.id);
    for (const v2Link of linksToDelete) {
      if (
        typeof v2Link.from?.node_id === 'number' &&
        typeof v2Link.from.interface_index === 'number'
      ) {
        const node = readState().nodes[String(v2Link.from.node_id)];
        const iface = node?.interfaces[v2Link.from.interface_index];
        if (iface) iface.network_id = 0;
      }
      if (
        typeof v2Link.to?.node_id === 'number' &&
        typeof v2Link.to.interface_index === 'number'
      ) {
        const node = readState().nodes[String(v2Link.to.node_id)];
        const iface = node?.interfaces[v2Link.to.interface_index];
        if (iface) iface.network_id = 0;
      }
    }

    labState.setNodes({ ...readState().nodes });
    labState.setTopology(readState().topology.filter((_, currentIndex) => !deleteIndexes.has(currentIndex)));
    labState.setLinks(readState().links.filter((_, currentIndex) => !deleteIndexes.has(currentIndex)));
    recalculateNetworks();
    publishFlowState();
    dispatchCanvasChange('topology');

    // Issue #174 follow-up: link deletion is a v2 link operation. Use
    // DELETE /links/{id} (the proper REST surface) instead of the legacy
    // PUT /topology — that endpoint regenerates links[] from topology[]
    // and used to silently wipe ALL surviving links on this lab when the
    // delete trimmed an entry from a local topology that was already empty
    // (v2-only labs). tmp_ ids are placeholders for in-flight POST /links;
    // skip the DELETE because there's no server-side link yet.
    const persistedLinks = linksToDelete.filter((link) => !String(link.id).startsWith('tmp_'));
    if (persistedLinks.length === 0) return;

    try {
      const responses = await Promise.all(
        persistedLinks.map((link) =>
          apiRequest(`/labs/${getLabId()}/links/${encodeURIComponent(link.id)}`, {
            method: 'DELETE',
            suppressToast: true,
          })
        )
      );
      responses.forEach(adoptRevision);
    } catch (error) {
      if (!isCurrentLab()) return;
      requestSnapshot();
      const message =
        error instanceof ApiError
          ? error.message
          : error instanceof Error
            ? error.message
            : 'Failed to delete link';
      toastStore.push(message, 'error');
    }
  }

  async function setLinkStyle(edgeId: string, style: LinkStyle | null) {
    const indexes = getLinkIndexesForEdge(edgeId);
    if (indexes.length === 0) return;

    const targets = indexes
      .map((index) => readState().links[index])
      .filter((link): link is Link => !!link?.id);
    // Temp IDs belong to the pending create. Keep their local preview
    // without including them in a guarded write or a history entry.
    const persistedTargets = targets.filter((link) => !String(link.id).startsWith('tmp_'));
    if (persistedTargets.length !== targets.length) {
      const temporaryIds = new Set(targets
        .filter((link) => String(link.id).startsWith('tmp_'))
        .map((link) => link.id));
      labState.setLinks(readState().links.map((link) =>
        temporaryIds.has(link.id) ? { ...link, style_override: style } : link
      ));
      publishFlowState();
    }
    if (persistedTargets.length === 0) return;

    try {
      await saveLinkAppearance(persistedTargets.map((link) => ({
        link_id: String(link.id),
        style_override: style,
      })));
    } catch (error) {
      if (!isCurrentLab()) return;
      // A guard conflict already surfaces the canvas reload message.
      if (error instanceof ApiError && [error.statusCode, error.responseCode].some(
        (code) => code === 409 || code === 412
      )) return;
      // The server may have committed before a transport failure.
      if (!(error instanceof ApiError) || error.statusCode === 0 || error.statusCode >= 500) {
        requestSnapshot();
      }
      const message = error instanceof Error ? error.message : 'Failed to update link style';
      toastStore.push(message, 'error');
    }
  }

  /** Whether the other half of an implicit bridge's pair is already in local state. */
  function hasPeerHalf(networkId: number, linkId: string): boolean {
    return readState().links.some(
      (entry) =>
        entry.id !== linkId &&
        !String(entry.id).startsWith('tmp_') &&
        entry.to?.network_id === networkId
    );
  }

  async function confirmLink(detail: CanvasLinkConfirmationDetail) {
    const snap = getDragLinkSnapshot();
    if (!snap.source || !snap.target || !snap.idempotencyKey) {
      dragLinkStore.cancel();
      return;
    }

    const idempotencyKey = snap.idempotencyKey;
    const styleOverride = detail.styleOverride;
    const tempId = `tmp_${idempotencyKey}`;

    function endpointForPost(
      endpoint: NonNullable<DragLinkSnapshot['source']>,
      selectedInterfaceIndex: number | undefined
    ) {
      if (endpoint.kind === 'network') {
        return { network_id: endpoint.networkId };
      }
      if (endpoint.kind === 'interface') {
        return { node_id: endpoint.nodeId, interface_index: endpoint.interfaceIndex };
      }
      if (typeof selectedInterfaceIndex !== 'number') {
        return null;
      }
      return { node_id: endpoint.nodeId, interface_index: selectedInterfaceIndex };
    }

    const fromEndpoint = endpointForPost(snap.source, detail.sourceInterfaceIndex);
    const toEndpoint = endpointForPost(snap.target, detail.targetInterfaceIndex);
    if (!fromEndpoint || !toEndpoint) {
      toastStore.push('Choose an unused interface for the new link.', 'error');
      return;
    }

    // The wire contract requires the node-side endpoint as ``from`` whenever
    // exactly one side is a node; flip the orientation if the user dragged
    // from a network onto an interface.
    let postFrom = fromEndpoint;
    let postTo = toEndpoint;
    if (
      snap.source.kind === 'network' &&
      (snap.target.kind === 'interface' || snap.target.kind === 'node-slot')
    ) {
      postFrom = toEndpoint;
      postTo = { network_id: snap.source.networkId };
    }

    // Optimistic insertion: append a temporary id to the link list so the
    // edge renders immediately. The server response replaces the temp id.
    const optimisticLink: Link = {
      id: tempId,
      from: postFrom,
      to: postTo,
      style_override: styleOverride,
      label: '',
      color: '',
      width: '1',
    };

    labState.setLinks([...readState().links, optimisticLink]);
    publishFlowState();
    dragLinkStore.cancel();
    clearDragSourceAnchor();

    try {
      const response = await apiRequest<LinkCreateResponse>(`/labs/${getLabId()}/links`, {
        method: 'POST',
        headers: { 'Idempotency-Key': idempotencyKey },
        body: {
          from: postFrom,
          to: postTo,
          style_override: styleOverride,
        },
        suppressToast: true,
      });
      const created = createdFromLinkResponse(response);
      if (!adoptRevision(response)) return;

      // The lab can only be patched in place from a complete result. A
      // node-to-node link is stored as an implicit bridge with two halves, but
      // the response carries just the half that was requested — the other
      // arrives over the WebSocket, usually before this response. Adopting
      // the bridge without both halves would paint it as a broken (orphaned)
      // bridge until the peer lands. So when the result is incomplete, let the
      // lab reload pick it up; the optimistic line stays on screen until the
      // snapshot replaces it, so the link never blinks out.
      const bridge = created.network;
      const incomplete =
        !created.link || (bridge?.implicit === true && !hasPeerHalf(bridge.id, created.link.id));
      if (incomplete || !created.link) {
        dispatchCanvasChange('link-create-reload');
        return;
      }

      labState.applyCreatedLink(created.link, created.network, tempId);
      publishFlowState();
      dispatchCanvasChange('topology');
    } catch (error) {
      labState.setLinks(readState().links.filter((entry) => entry.id !== tempId));
      publishFlowState();
      const message =
        error instanceof ApiError
          ? error.message
          : error instanceof Error
            ? error.message
            : 'Failed to create link';
      toastStore.push(message, 'error');
    }
  }

  return { deleteLink, setLinkStyle, confirmLink };
}
