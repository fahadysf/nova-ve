// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { get, readonly, writable } from 'svelte/store';
import { apiRequest } from '$lib/api';
import type { NodeRuntimeEvent } from '$lib/stores/labWs';
import { toastStore } from '$lib/stores/toasts';
import type { NodeData } from '$lib/types';
import { nodeHostBadgeLabel } from './cluster';

const NODE_ACTION_POLL_SCHEDULE = [0, 250, 500, 1000, 2000];

export type LabNodeAction = 'start' | 'stop';
export type NodeLifecycleAction = LabNodeAction | 'wipe';

/**
 * #436 — per-device report of one bulk lab action: the assigned host,
 * live state, and the failure reason once known. Host labels resolve from
 * the node read model (`assigned_host_id`/`assigned_host_name`) and from
 * `node_runtime` events (which carry `host_id`), so a Start All started
 * before placement still reports the host the controller chose.
 */
export type LabNodeActionEntry = {
  nodeId: number;
  name: string;
  /** Host display name once placement is known; null while placing. */
  host: string | null;
  state: 'pending' | 'active' | 'done' | 'failed';
  /** Live progress message or the failure reason. */
  message: string | null;
};

export type LabNodeActionState = {
  action: LabNodeAction;
  completed: number;
  total: number;
  entries: LabNodeActionEntry[];
  selectedRun?: true;
  cancelling?: true;
};

export function isEligibleForLabAction(node: NodeData, action: LabNodeAction) {
  return node.status === (action === 'start' ? 0 : 2) && !node.transientStatus;
}

/**
 * #436 — per-host progress lines for the bulk action chip. Only cluster
 * runs report hosts: a run with no placement yet (standalone labs) keeps
 * the plain completed/total count.
 */
export function labActionHostGroups(action: LabNodeActionState): Array<{ host: string; done: number; total: number }> {
  if (!action.entries.some((entry) => entry.host)) return [];
  const groups = new Map<string, { done: number; total: number }>();
  for (const entry of action.entries) {
    const key = entry.host ?? 'placing…';
    const group = groups.get(key) ?? { done: 0, total: 0 };
    group.total += 1;
    if (entry.state === 'done' || entry.state === 'failed') group.done += 1;
    groups.set(key, group);
  }
  return Array.from(groups.entries(), ([host, counts]) => ({ host, ...counts }));
}

interface CanvasLabActionsOptions {
  getLabId: () => string;
  getNodes: () => Readonly<Record<string, NodeData>>;
  getHostNames: () => ReadonlyMap<string, string>;
  isCanvasDestroyed: () => boolean;
  publishNodeAction: (node: NodeData, reason: string) => void;
}

export function createCanvasLabActions({
  getLabId,
  getNodes,
  getHostNames,
  isCanvasDestroyed,
  publishNodeAction,
}: CanvasLabActionsOptions) {
  const labNodeAction = writable<LabNodeActionState | null>(null);
  const labNodeFailures = writable<{ action: LabNodeAction; entries: LabNodeActionEntry[] } | null>(null);
  const nodeActionTokens = new Map<number, number>();
  let nodeActionSequence = 0;
  let cancellationRequested = false;

  // Snapshot and lifecycle requests use the same per-node exclusion.
  function beginNodeAction(nodeId: number) {
    if (nodeActionTokens.has(nodeId)) return null;
    const labId = getLabId();
    const token = ++nodeActionSequence;
    nodeActionTokens.set(nodeId, token);
    return {
      labId,
      isCurrent: () => !isCanvasDestroyed() && getLabId() === labId && nodeActionTokens.get(nodeId) === token,
      finish: () => {
        if (nodeActionTokens.get(nodeId) !== token) return false;
        nodeActionTokens.delete(nodeId);
        return true;
      },
    };
  }

  function pause(ms: number) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  async function settleNodeAction(
    nodeId: number,
    actionLabId: string,
    actionIsCurrent: () => boolean,
    action: NodeLifecycleAction,
    targetStatus: 0 | 2,
    transientStatus: 'starting' | 'stopping',
    bulk: boolean
  ) {
    for (const delayMs of NODE_ACTION_POLL_SCHEDULE) {
      if (delayMs > 0) {
        await pause(delayMs);
      }
      if (!actionIsCurrent()) return false;

      const nodesPath = `/labs/${actionLabId}/nodes`;
      const options = { suppressToast: true };
      // Bulk actions only need to refresh the affected node. Listing every
      // node here would reconcile the entire lab once per action and poll.
      const refreshedNode = bulk
        ? (await apiRequest<NodeData>(`${nodesPath}/${nodeId}`, options)).data
        : (await apiRequest<Record<string, NodeData>>(nodesPath, options)).data?.[String(nodeId)];
      const currentNode = getNodes()[String(nodeId)];
      if (!actionIsCurrent() || !refreshedNode || !currentNode) return false;

      // A bulk run can outlast local canvas edits. Adopt just the refreshed
      // runtime fields and preserve the current node's geometry and config.
      const nextNode = bulk
        ? {
          ...currentNode,
          status: refreshedNode.status,
          cpu_usage: refreshedNode.cpu_usage,
          ram_usage: refreshedNode.ram_usage,
          // #436 F12: placement and the controller's runtime truth move with
          // the status; copy them or the node keeps a stale host and state.
          runtime_state: refreshedNode.runtime_state,
          runtime_error: refreshedNode.runtime_error,
          assigned_host_id: refreshedNode.assigned_host_id,
          assigned_host_name: refreshedNode.assigned_host_name,
          data_host_id: refreshedNode.data_host_id,
        }
        : { ...refreshedNode };
      // #436 F12: `status` stays 2 while the controller reports `unknown` or
      // `reserved`; only an observed `running` settles a start.
      const observedRunning = action !== 'start'
        || !refreshedNode.runtime_state
        || refreshedNode.runtime_state === 'running';
      if (refreshedNode.status === targetStatus && observedRunning) {
        delete nextNode.transientStatus;
        publishNodeAction(nextNode, `node-${action}`);
        return true;
      }
      nextNode.transientStatus = transientStatus;
      publishNodeAction(nextNode, `node-${action}-pending`);
    }

    return false;
  }

  function markEntry(nodeId: number, patch: Partial<LabNodeActionEntry>) {
    const state = get(labNodeAction);
    if (!state) return;
    labNodeAction.set({
      ...state,
      entries: state.entries.map((entry) =>
        entry.nodeId === nodeId ? { ...entry, ...patch } : entry
      ),
    });
  }

  function noteRuntimeEvent(event: NodeRuntimeEvent) {
    if (!get(labNodeAction)) return;
    const patch: Partial<LabNodeActionEntry> = {};
    if (event.host_id) patch.host = getHostNames().get(event.host_id) ?? event.host_id;
    const message = typeof event.message === 'string' ? event.message.trim() : '';
    if (message) patch.message = message;
    if (Object.keys(patch).length > 0) markEntry(event.node_id, patch);
  }

  function dismissLabNodeFailures() {
    labNodeFailures.set(null);
  }

  /** #436 — retry one failed device from the last bulk run, individually. */
  function retryFailedLabNode(nodeId: number) {
    const failures = get(labNodeFailures);
    if (!failures) return;
    const entry = failures.entries.find((failed) => failed.nodeId === nodeId);
    if (!entry) return;
    const remaining = failures.entries.filter((failed) => failed.nodeId !== nodeId);
    labNodeFailures.set(remaining.length ? { ...failures, entries: remaining } : null);
    const node = getNodes()[String(nodeId)];
    if (!node || !isEligibleForLabAction(node, failures.action)) return;
    void runNodeLifecycle(failures.action, node);
  }

  function cancelSelectedRun() {
    const active = get(labNodeAction);
    if (!active?.selectedRun) return;
    cancellationRequested = true;
    labNodeAction.set({ ...active, cancelling: true });
  }

  async function runLabNodeAction(action: LabNodeAction, selectedIds?: readonly number[]) {
    if (get(labNodeAction)) return;
    const selected = selectedIds ? new Set(selectedIds) : undefined;
    const candidates = Object.values(getNodes()).filter(node =>
      (!selected || selected.has(node.id)) && isEligibleForLabAction(node, action)
    );
    if (!candidates.length) return;

    const actionLabId = getLabId();
    const stillInLab = () => !isCanvasDestroyed() && getLabId() === actionLabId;
    const failures: Array<{ name: string; message: string }> = [];
    let succeeded = 0;
    dismissLabNodeFailures();
    cancellationRequested = false;
    labNodeAction.set({
      action,
      ...(selected ? { selectedRun: true as const } : {}),
      completed: 0,
      total: candidates.length,
      // #436: one entry per device so the run can report its host, live
      // progress, and failure reason (node_runtime events fill these in).
      entries: candidates.map((candidate) => ({
        nodeId: candidate.id,
        name: candidate.name,
        host: nodeHostBadgeLabel(candidate, getHostNames()),
        state: 'pending',
        message: null,
      })),
    });
    try {
      // Run one lifecycle operation at a time so large labs don't flood the
      // runtime with concurrent image copies, launches, or status requests.
      for (const [index, candidate] of candidates.entries()) {
        if (!stillInLab()) return;
        if (cancellationRequested) break;
        const currentNode = getNodes()[String(candidate.id)];
        if (currentNode && isEligibleForLabAction(currentNode, action) && !nodeActionTokens.has(currentNode.id)) {
          // The read model may have refreshed since the run was queued. A
          // cluster event may already have reported this device's host —
          // only override it when the read model actually carries one.
          const readModelHost = nodeHostBadgeLabel(currentNode, getHostNames());
          markEntry(candidate.id, {
            state: 'active',
            ...(readModelHost ? { host: readModelHost } : {}),
          });
          try {
            const settled = await runNodeLifecycle(action, currentNode, true);
            if (settled) {
              succeeded += 1;
              markEntry(candidate.id, { state: 'done' });
            } else {
              const message = 'Node did not reach the requested state.';
              failures.push({ name: currentNode.name, message });
              markEntry(candidate.id, { state: 'failed', message });
            }
          } catch (error) {
            const message = error instanceof Error ? error.message : 'The lifecycle request failed.';
            failures.push({ name: currentNode.name, message });
            markEntry(candidate.id, { state: 'failed', message });
          }
        } else if (currentNode) {
          // Became ineligible mid-run (another session reached the target
          // first, or a transition is in flight): report it as settled.
          markEntry(candidate.id, { state: 'done' });
        }
        labNodeAction.update((state) => ({ ...state!, completed: index + 1 }));
      }

      if (!stillInLab()) return;
      const pastTense = action === 'start' ? 'Started' : 'Stopped';
      const progress = `${pastTense} ${succeeded} ${succeeded === 1 ? 'node' : 'nodes'}.`;
      const success = cancellationRequested ? `Cancelled remaining actions. ${progress}` : progress;
      if (failures.length) {
        const [first, ...remaining] = failures;
        const more = remaining.length ? ` and ${remaining.length} more` : '';
        toastStore.push(`${success} Failed to ${action} ${first.name}${more}. ${first.message}`, 'error');
        // #436: keep the failed devices listed with their host and reason so
        // each can be retried individually; working devices stay untouched.
        labNodeFailures.set({
          action,
          entries: (get(labNodeAction)?.entries ?? []).filter((entry) => entry.state === 'failed'),
        });
      } else {
        toastStore.push(success, 'success');
      }
    } finally {
      labNodeAction.set(null);
    }
  }

  async function runNodeLifecycle(action: NodeLifecycleAction, node: NodeData, bulk = false) {
    const { id: nodeId } = node;
    const active = beginNodeAction(nodeId);
    if (!active) return false;
    const { labId: actionLabId, isCurrent: actionIsCurrent, finish } = active;
    const transientStatus = action === 'start' ? 'starting' : 'stopping';
    const targetStatus = action === 'start' ? 2 : 0;

    publishNodeAction({ ...node, transientStatus }, `node-${action}-pending`);
    try {
      const options = bulk ? { suppressToast: true, retry: 0 } : undefined;
      const response = await apiRequest<{ retained?: Array<{ name: string }> }>(
        `/labs/${actionLabId}/nodes/${nodeId}/${action}`,
        options
      );
      const retainedCount = action === 'wipe' ? (response?.data?.retained?.length ?? 0) : 0;
      if (retainedCount > 0 && actionIsCurrent()) {
        toastStore.push(
          `Node wiped. Kept ${retainedCount} platform configuration backup${retainedCount === 1 ? '' : 's'}.`,
          'success'
        );
      }
      return await settleNodeAction(nodeId, actionLabId, actionIsCurrent, action, targetStatus, transientStatus, bulk);
    } finally {
      if (actionIsCurrent()) {
        const currentNode = getNodes()[String(nodeId)];
        if (currentNode?.transientStatus === transientStatus) {
          const cleanedNode = { ...currentNode };
          delete cleanedNode.transientStatus;
          publishNodeAction(cleanedNode, 'node-edit');
        }
      }
      finish();
    }
  }

  return {
    labNodeAction: readonly(labNodeAction),
    labNodeFailures: readonly(labNodeFailures),
    beginNodeAction,
    noteRuntimeEvent,
    dismissLabNodeFailures,
    cancelSelectedRun,
    retryFailedLabNode,
    runLabNodeAction,
    runNodeLifecycle,
  };
}
