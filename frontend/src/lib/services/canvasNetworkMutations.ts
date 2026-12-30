// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { apiRequest } from '$lib/api';
import { labState, type LabEditorState } from '$lib/stores/labState';
import { toastStore } from '$lib/stores/toasts';
import type { NetworkCreateConfig, NetworkData, NetworkType } from '$lib/types';
import { dhcpEnabled, LEASES_KEPT_NOTE, networkKind, ONE_DHCP_SERVER_NOTE } from './networkDhcp';

interface CanvasNetworkMutationOptions {
  readState: () => LabEditorState;
  getLabId: () => string;
  adoptRevision: (response: unknown) => boolean;
  publishFlowState: () => void;
  dispatchCanvasChange: (reason: 'network-create' | 'network-delete' | 'network-update') => void;
}

interface NetworkEditCallbacks {
  start: () => void;
  saved: () => void;
  error: (error: unknown) => void;
  finish: () => void;
}

function networkSavedMessage(before: NetworkData, after: NetworkData, sent?: NetworkCreateConfig): string {
  const wasOn = dhcpEnabled(before);
  const isOn = dhcpEnabled(after);
  if (wasOn && !isOn) return `DHCP disabled. ${LEASES_KEPT_NOTE}`;
  const rangeChanged = ['dhcp_server', 'dhcp_start', 'dhcp_end'].some(
    (key) => before.config?.[key] !== after.config?.[key]
  );
  // ``dhcp`` sent without changing it asks for a drifted server to be fixed.
  if (sent?.dhcp === isOn && wasOn === isOn && !rangeChanged) {
    if (!isOn) return 'DHCP server stopped.';
    return Number(after.runtime?.dhcp_pid ?? 0) > 0 ? 'DHCP server started.' : 'Network settings saved.';
  }
  if (!isOn || (wasOn && !rangeChanged)) return 'Network settings saved.';
  // The host reports a pid only for a server it verified as running.
  const started = Number(after.runtime?.dhcp_pid ?? 0) > 0;
  if (!wasOn) {
    const enabled = started ? 'DHCP enabled; server running.' : 'DHCP enabled.';
    return networkKind(after) === 'linux_bridge' ? `${enabled} ${ONE_DHCP_SERVER_NOTE}` : enabled;
  }
  return started ? 'DHCP range updated; server restarted.' : 'DHCP range updated.';
}

/** Bind network mutations to a canvas and read its latest snapshot when adopting each response. */
export function createCanvasNetworkMutations({
  readState,
  getLabId,
  adoptRevision,
  publishFlowState,
  dispatchCanvasChange,
}: CanvasNetworkMutationOptions) {
  async function changeNetworkSharing(id: number, shared: boolean) {
    try {
      const response = await apiRequest(`/labs/${getLabId()}/networks/${id}/sharing`, {
        method: 'PUT',
        body: { shared },
      });
      if (!adoptRevision(response)) return;
      const updated = (response as unknown as { network: NetworkData }).network;
      const current = readState().networks[String(id)];
      if (current) {
        labState.setNetworks({
          ...readState().networks,
          [String(id)]: { ...current, shared: updated.shared === true },
        });
        publishFlowState();
      }
      toastStore.push(response.message, 'success');
    } catch (_error) {
      // apiRequest already surfaced a toast.
    }
  }

  async function deleteNetwork(id: number) {
    const response = await apiRequest(`/labs/${getLabId()}/networks/${id}`, { method: 'DELETE' });
    if (!adoptRevision(response)) return;
    const nextNetworks = { ...readState().networks };
    delete nextNetworks[String(id)];
    labState.setNetworks(nextNetworks);
    labState.setTopology(readState().topology.filter((link) => link.network_id !== id));
    for (const node of Object.values(readState().nodes)) {
      for (const iface of node.interfaces) {
        if (iface.network_id === id) iface.network_id = 0;
      }
    }
    labState.setNodes({ ...readState().nodes });
    publishFlowState();
    dispatchCanvasChange('network-delete');
  }

  async function createNetworkAt(
    position: { x: number; y: number },
    options: { name: string; type: NetworkType; config?: NetworkCreateConfig }
  ) {
    const body: {
      name: string;
      type: NetworkType;
      left: number;
      top: number;
      config?: NetworkCreateConfig;
    } = {
      name: options.name,
      type: options.type,
      left: Math.round(position.x),
      top: Math.round(position.y),
    };
    if (options.config && Object.keys(options.config).length > 0) {
      body.config = options.config;
    }
    const response = await apiRequest<NetworkData>(`/labs/${getLabId()}/networks`, {
      method: 'POST',
      body,
      suppressToast: true,
    });
    // Write routes return the record in ``network``. List routes use ``data``.
    const created = (response as unknown as { network: NetworkData }).network;
    if (!adoptRevision(response)) return;
    labState.setNetworks({
      ...readState().networks,
      [String(created.id)]: created,
    });
    publishFlowState();
    dispatchCanvasChange('network-create');
  }

  async function saveNetworkEdit(
    network: NetworkData,
    detail: { name: string; config?: NetworkCreateConfig },
    callbacks: NetworkEditCallbacks
  ) {
    const body: Record<string, unknown> = {};
    if (detail.name !== network.name) body.name = detail.name;
    if (detail.config && Object.keys(detail.config).length > 0) body.config = detail.config;

    callbacks.start();
    try {
      const response = await apiRequest<NetworkData>(`/labs/${getLabId()}/networks/${network.id}`, {
        method: 'PATCH',
        body,
        suppressToast: true,
      });
      const updated = (response as unknown as { network: NetworkData }).network;
      if (!adoptRevision(response)) return;
      labState.setNetworks({ ...readState().networks, [String(updated.id)]: updated });
      publishFlowState();
      toastStore.push(networkSavedMessage(network, updated, detail.config), 'success');
      callbacks.saved();
      dispatchCanvasChange('network-update');
    } catch (error) {
      callbacks.error(error);
    } finally {
      callbacks.finish();
    }
  }

  /** Right-click DHCP on/off through the same PATCH route as Configure. */
  async function toggleNetworkDhcp(id: number, before: NetworkData, enable: boolean, onFinished: () => void) {
    try {
      const response = await apiRequest<NetworkData>(`/labs/${getLabId()}/networks/${id}`, {
        method: 'PATCH',
        body: { config: { dhcp: enable } },
        suppressToast: true,
      });
      const updated = (response as unknown as { network: NetworkData }).network;
      if (!adoptRevision(response)) return;
      labState.setNetworks({ ...readState().networks, [String(updated.id)]: updated });
      publishFlowState();
      // The lease and second-server notes stay up longer.
      const short = enable && networkKind(updated) !== 'linux_bridge';
      toastStore.push(networkSavedMessage(before, updated, { dhcp: enable }), 'success', short ? 4000 : 8000);
      dispatchCanvasChange('network-update');
    } catch (error) {
      const reason = error instanceof Error ? error.message : String(error);
      toastStore.push(`Could not ${enable ? 'enable' : 'disable'} DHCP on ${before.name}: ${reason}`, 'error', 8000);
    } finally {
      onFinished();
    }
  }

  return { changeNetworkSharing, deleteNetwork, createNetworkAt, saveNetworkEdit, toggleNetworkDhcp };
}
