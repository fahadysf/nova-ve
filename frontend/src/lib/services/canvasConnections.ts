// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import {
  createLabWsStores, type LabWsStores, type LinkChangeEvent, type NodeRuntimeEvent,
} from '$lib/stores/labWs';
import { primeHostNames, snapshotHostNames } from './cluster';
import { createWsClient, type WsClient } from './wsClient';

const topologyEvents = [
  'hello', 'force_resnapshot', 'lab_topology', 'layout_updated', 'node_created',
  'nodes_created', 'node_updated', 'node_deleted', 'network_created',
  'network_updated', 'network_deleted', 'network_promoted', 'interface_updated',
  'link_created', 'link_updated', 'link_deleted', 'link_patched', 'topology_updated',
];

interface CanvasConnections {
  labId: string;
  handleWindowMouseMove: (event: MouseEvent) => void;
  handleWindowMouseUp: (event: MouseEvent) => void;
  handleWindowKeyDown: (event: KeyboardEvent) => void;
  handleWindowKeyUp: (event: KeyboardEvent) => void;
  handleWindowBlur: () => void;
  handleBeforeUnload: () => void;
  flush: () => void;
  connectStores: (stores: LabWsStores | null) => void;
  requestSnapshot: () => void;
  refreshCatalog: () => void;
  publishFlowState: () => void;
  handleLinkChange: (event: LinkChangeEvent) => void;
  handleNodeRuntimeEvent: (event: NodeRuntimeEvent) => void;
  isDestroyed: () => boolean;
  assignHostNames: (names: ReadonlyMap<string, string>) => void;
}

/** Bind the canvas to browser gestures and the lab's live updates for one mount. */
export function mountCanvasConnections(browser: Window, options: CanvasConnections): () => void {
  browser.addEventListener('mousemove', options.handleWindowMouseMove);
  browser.addEventListener('mouseup', options.handleWindowMouseUp);
  browser.addEventListener('keydown', options.handleWindowKeyDown, true);
  browser.addEventListener('keyup', options.handleWindowKeyUp);
  browser.addEventListener('blur', options.handleWindowBlur);
  // Flush the last layout drag with keepalive when the page closes.
  browser.addEventListener('beforeunload', options.handleBeforeUnload);

  const client = createWsClient({ labId: options.labId });
  const stores = createLabWsStores(client);
  options.connectStores(stores);
  for (const event of topologyEvents) {
    client.on(event, options.requestSnapshot);
  }
  client.on('node_catalog_updated', options.refreshCatalog);
  client.on('__open', options.refreshCatalog);
  // labWs resets reconciliation on lab_topology. Republish so overlays clear.
  client.on('lab_topology', options.publishFlowState);
  // The initial synchronous store emission precedes any WS event. The
  // component already published that state from its reactive block.
  let primed = false;
  const removeReconciliation = stores.linkReconciliation.subscribe(() => {
    if (!primed) {
      primed = true;
      return;
    }
    options.publishFlowState();
  });
  const removeLinkChange = stores.onLinkChange(options.handleLinkChange);
  const removeNodeRuntime = stores.onNodeRuntime(options.handleNodeRuntimeEvent);
  void primeHostNames().then(() => {
    if (!options.isDestroyed()) options.assignHostNames(snapshotHostNames());
  });
  const debugWindow = browser as Window & { __novaWsClient?: WsClient };
  if (import.meta.env.DEV) debugWindow.__novaWsClient = client;
  client.connect();

  return () => {
    browser.removeEventListener('mousemove', options.handleWindowMouseMove);
    browser.removeEventListener('mouseup', options.handleWindowMouseUp);
    browser.removeEventListener('keydown', options.handleWindowKeyDown, true);
    browser.removeEventListener('keyup', options.handleWindowKeyUp);
    browser.removeEventListener('blur', options.handleWindowBlur);
    browser.removeEventListener('beforeunload', options.handleBeforeUnload);
    options.flush();
    removeReconciliation?.();
    removeLinkChange?.();
    removeNodeRuntime?.();
    client.close();
    if (import.meta.env.DEV) delete debugWindow.__novaWsClient;
    options.connectStores(null);
  };
}
