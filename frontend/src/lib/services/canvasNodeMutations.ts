// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { apiRequest } from '$lib/api';
import { labState, type LabEditorState } from '$lib/stores/labState';
import { toastStore } from '$lib/stores/toasts';
import type { ApiResponse, NodeBatchCreateResult, NodeData } from '$lib/types';

type NodeTarget = { id: number; name: string };

interface NodeConfirmation<T> {
  read: () => { target: T | null; busy: boolean };
  setTarget: (target: T | null) => void;
  setBusy: (busy: boolean) => void;
}

type RefreshReason = 'config-restore' | 'nvram-restore' | 'nvram-capture';
type NodeChangeReason = RefreshReason | 'node-delete' | 'node-create' | 'paired-create' | 'node-edit';

interface CanvasNodeMutationOptions {
  readState: () => LabEditorState;
  getLabId: () => string;
  isCanvasDestroyed: () => boolean;
  saveCanvasNode: (nodeId: number, body: Record<string, unknown>) => Promise<ApiResponse<NodeData> | null>;
  adoptRevision: (response: unknown) => boolean;
  recalculateNetworks: () => void;
  publishFlowState: () => void;
  dispatchCanvasChange: (reason: NodeChangeReason, detail: { nodeId?: number; node?: NodeData }) => void;
  runNodeLifecycle: (action: 'wipe', node: NodeData) => Promise<boolean>;
  deleteDialog: NodeConfirmation<NodeTarget[]> & {
    setProgress?: (progress: { completed: number; total: number } | null) => void;
    stopRequested?: () => boolean;
  };
  wipeDialog: NodeConfirmation<NodeTarget>;
  purgeDialog: NodeConfirmation<NodeTarget>;
  nodeModal: {
    getAnchor: () => { x: number; y: number };
    setSubmitting: (submitting: boolean) => void;
    close: () => void;
  };
}

/** Bind node mutations to a canvas and keep confirmation state in the controlling UI. */
export function createCanvasNodeMutations({
  readState,
  getLabId,
  isCanvasDestroyed,
  saveCanvasNode,
  adoptRevision,
  recalculateNetworks,
  publishFlowState,
  dispatchCanvasChange,
  runNodeLifecycle,
  deleteDialog,
  wipeDialog,
  purgeDialog,
  nodeModal,
}: CanvasNodeMutationOptions) {
  function isActiveLab() {
    if (isCanvasDestroyed()) return false;
    const activeLabId = readState().labId;
    return !activeLabId || activeLabId === getLabId();
  }

  async function confirmNodeDelete() {
    const { target, busy } = deleteDialog.read();
    if (!target || target.length === 0 || busy) return false;
    const targets = [...target];
    deleteDialog.setBusy(true);
    if (targets.length > 1) deleteDialog.setProgress?.({ completed: 0, total: targets.length });
    const deletedIds: number[] = [];
    const failedTargets: NodeTarget[] = [];
    let staleRevision = false;
    let remainingTargets: NodeTarget[] = [];
    try {
      for (const [index, target] of targets.entries()) {
        if (deleteDialog.stopRequested?.()) {
          remainingTargets = targets.slice(index);
          break;
        }
        if (!isActiveLab()) {
          staleRevision = true;
          break;
        }
        try {
          const response = await apiRequest(`/labs/${getLabId()}/nodes/${target.id}`, {
            method: 'DELETE'
          });
          if (!adoptRevision(response)) {
            staleRevision = true;
            break;
          }
          deletedIds.push(target.id);
        } catch {
          failedTargets.push(target);
        }
        if (targets.length > 1) deleteDialog.setProgress?.({ completed: index + 1, total: targets.length });
      }

      if (deletedIds.length > 0 && isActiveLab()) {
        const deletedSet = new Set(deletedIds);
        const deletedNodeRefs = new Set(deletedIds.map((id) => `node${id}`));
        const nextNodes = { ...readState().nodes };
        for (const nodeId of deletedIds) {
          delete nextNodes[String(nodeId)];
        }
        labState.setNodes(nextNodes);
        labState.setTopology(
          readState().topology.filter(
            (link) => !deletedNodeRefs.has(link.source) && !deletedNodeRefs.has(link.destination)
          )
        );
        labState.setLinks(
          readState().links.filter(
            (link) =>
              (link.from?.node_id == null || !deletedSet.has(link.from.node_id)) &&
              (link.to?.node_id == null || !deletedSet.has(link.to.node_id))
          )
        );
        recalculateNetworks();
        publishFlowState();
        for (const nodeId of deletedIds) {
          dispatchCanvasChange('node-delete', { nodeId });
        }
      }

      const retry = [...failedTargets, ...remainingTargets];
      deleteDialog.setTarget(staleRevision || retry.length === 0 ? null : retry);
      return !staleRevision && retry.length === 0 && isActiveLab();
    } finally {
      deleteDialog.setProgress?.(null);
      deleteDialog.setBusy(false);
    }
  }

  async function confirmNodeWipe() {
    const { target, busy } = wipeDialog.read();
    if (!target || busy) return;
    const node = readState().nodes[String(target.id)];
    if (!node) {
      wipeDialog.setTarget(null);
      return;
    }
    wipeDialog.setBusy(true);
    try {
      const settled = await runNodeLifecycle('wipe', node);
      // An unsettled wipe keeps the dialog available to retry or cancel.
      if (settled) wipeDialog.setTarget(null);
    } catch {
      // apiRequest already surfaced the error.
    } finally {
      wipeDialog.setBusy(false);
    }
  }

  async function confirmNodePurge() {
    const { target, busy } = purgeDialog.read();
    if (!target || busy) return;
    const actionLabId = getLabId();
    purgeDialog.setBusy(true);
    try {
      const response = await apiRequest(
        `/labs/${actionLabId}/nodes/${target.id}/config-backups/purge`,
        { method: 'POST' }
      );
      if (!isCanvasDestroyed() && getLabId() === actionLabId) {
        toastStore.push(response.message || 'Configuration backups purged.', 'success');
      }
      purgeDialog.setTarget(null);
    } catch {
      // apiRequest already surfaced the error. Keep the dialog open for retry or cancel.
    } finally {
      purgeDialog.setBusy(false);
    }
  }

  // Reviewed restores and captures can change the server's node read model.
  async function refreshNode(nodeId: number, reason: RefreshReason, successMessage?: string) {
    try {
      const response = await apiRequest<NodeData>(`/labs/${getLabId()}/nodes/${nodeId}`, {
        suppressToast: true
      });
      if (isCanvasDestroyed() || !response.data) return;
      labState.upsertNode(response.data.id, response.data);
      publishFlowState();
      dispatchCanvasChange(reason, { nodeId, node: JSON.parse(JSON.stringify(response.data)) as NodeData });
      if (successMessage) toastStore.push(successMessage, 'success');
    } catch {
      // Best-effort refresh. The next lab load reconciles the node's state.
    }
  }

  function handleConfigRestored(event: CustomEvent<{ nodeId: number; outcome: string }>) {
    const { nodeId, outcome } = event.detail;
    return refreshNode(nodeId, 'config-restore', `Configuration restore ${outcome} on node ${nodeId}.`);
  }

  function handleNvramRestored(event: CustomEvent<{ nodeId: number; outcome: string }>) {
    const { nodeId, outcome } = event.detail;
    return refreshNode(nodeId, 'nvram-restore', `NVRAM recovery point ${outcome} on node ${nodeId}.`);
  }

  function handleNvramCaptured(event: CustomEvent<{ nodeId: number; name: string }>) {
    return refreshNode(event.detail.nodeId, 'nvram-capture');
  }

  async function handleNodeModalSubmit(
    event: CustomEvent<
      | {
          mode: 'create';
          payload: {
            type: NodeData['type'];
            template: string;
            image: string;
            name_prefix: string;
            count: number;
            placement: 'grid' | 'row';
            icon: string;
            cpu: number;
            ram: number;
            ethernet: number;
            console: NodeData['console'];
            second_console: NonNullable<NodeData['secondConsole']> | null;
            delay: number;
            extras: Record<string, unknown>;
            /** #436 — null = Automatic; undefined = omit (legacy local). */
            placement_host_id?: string | null;
          };
        }
      | {
          mode: 'create-paired';
          payload: {
            template_key: string;
            name_overrides: Record<string, string>;
          };
        }
      | {
          mode: 'edit';
          nodeId: number;
          payload: {
            name: string;
            icon: string;
            interface_naming_scheme: string | null;
            image?: string;
            cpu?: number;
            ram?: number;
            ethernet?: number;
            console?: NodeData['console'];
            second_console?: NonNullable<NodeData['secondConsole']> | null;
            delay?: number;
            extras?: Record<string, unknown>;
            /** #436 — null = Automatic; undefined = omit (legacy local). */
            placement_host_id?: string | null;
          };
        }
    >
  ) {
    nodeModal.setSubmitting(true);
    try {
      if (event.detail.mode === 'create') {
        const anchor = nodeModal.getAnchor();
        const response = await apiRequest<NodeBatchCreateResult>(`/labs/${getLabId()}/nodes/batch`, {
          method: 'POST',
          body: {
            ...event.detail.payload,
            left: Math.round(anchor.x),
            top: Math.round(anchor.y),
          }
        });
        if (!adoptRevision(response)) {
          nodeModal.close();
          return;
        }
        const nextNodes = { ...readState().nodes };
        for (const node of response.data.nodes) {
          nextNodes[String(node.id)] = node;
        }
        labState.setNodes(nextNodes);
        publishFlowState();
        dispatchCanvasChange('node-create', {});
      } else if (event.detail.mode === 'create-paired') {
        const anchor = nodeModal.getAnchor();
        await apiRequest<{ nodes: NodeData[]; links: unknown[] }>(
          `/labs/${getLabId()}/nodes/from-paired-template`,
          {
            method: 'POST',
            body: {
              template_key: event.detail.payload.template_key,
              name_overrides: event.detail.payload.name_overrides,
              base_left: Math.round(anchor.x),
              base_top: Math.round(anchor.y),
            }
          }
        );
        // Paired creation adds 2+ nodes plus an implicit bridge network and
        // the auto-link halves; route through the parent's full lab refresh
        // path so the network and topology snapshots stay consistent.
        dispatchCanvasChange('paired-create', {});
      } else {
        const response = await saveCanvasNode(event.detail.nodeId, event.detail.payload);
        if (!response) return;
        if (!adoptRevision(response)) {
          nodeModal.close();
          return;
        }
        labState.setNodes({
          ...readState().nodes,
          [String(response.data.id)]: response.data,
        });
        publishFlowState();
        dispatchCanvasChange('node-edit', {
          nodeId: response.data.id,
          node: JSON.parse(JSON.stringify(response.data)) as NodeData,
        });
      }

      nodeModal.close();
    } finally {
      nodeModal.setSubmitting(false);
    }
  }

  return {
    confirmNodeDelete,
    confirmNodeWipe,
    confirmNodePurge,
    handleConfigRestored,
    handleNvramRestored,
    handleNvramCaptured,
    handleNodeModalSubmit,
  };
}
