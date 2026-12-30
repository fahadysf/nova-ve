<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script lang="ts" context="module">
  type RecoveryRestored = CustomEvent<{ nodeId: number; outcome: string }>;
  type RecoveryCaptured = CustomEvent<{ nodeId: number; name: string }>;

  export interface CanvasNodeDialogActions {
    confirmNodeDelete: () => void;
    cancelNodeDelete: () => void;
    stopNodeDelete: () => void;
    confirmNodeWipe: () => void;
    cancelNodeWipe: () => void;
    confirmNodePurge: () => void;
    cancelNodePurge: () => void;
    closeConfigBackups: () => void;
    handleConfigRestored: (event: RecoveryRestored) => void;
    closeNvramRecovery: () => void;
    handleNvramCaptured: (event: RecoveryCaptured) => void;
    handleNvramRestored: (event: RecoveryRestored) => void;
  }
</script>

<script lang="ts">
  import type { NodeData } from '$lib/types';
  import DeleteConfirmDialog from '$lib/components/DeleteConfirmDialog.svelte';
  import ConfigBackupsDialog from './ConfigBackupsDialog.svelte';
  import NvramRecoveryDialog from './NvramRecoveryDialog.svelte';

  type Target = { id: number; name: string };

  export let labId: string;
  export let nodeDeleteConfirm: Target[] | null;
  export let linkDeleteConfirm: string[];
  export let linkDeleteBusy: boolean;
  export let nodeWipeConfirm: Target | null;
  export let nodePurgeConfirm: Target | null;
  export let nodeDeleteBusy: boolean;
  export let nodeDeleteProgress: { completed: number; total: number } | null;
  export let nodeDeleteStopping: boolean;
  export let nodeWipeBusy: boolean;
  export let nodePurgeBusy: boolean;
  export let configBackupsNode: NodeData | null;
  export let nvramRecoveryNode: NodeData | null;
  export let actions: CanvasNodeDialogActions;
</script>

{#if nodeDeleteConfirm && nodeDeleteConfirm.length > 0}
  <DeleteConfirmDialog
    title={linkDeleteConfirm.length ? 'Delete selection?' : nodeDeleteConfirm.length === 1
      ? `Delete node "${nodeDeleteConfirm[0].name}"?`
      : `Delete ${nodeDeleteConfirm.length} nodes?`}
    message={linkDeleteConfirm.length
      ? 'The selected nodes and their disks and data will be deleted immediately, along with the selected links.'
      : nodeDeleteConfirm.length === 1
        ? 'Its disks and data will be deleted immediately and may not be recoverable.'
        : 'Their disks and data will be deleted immediately and may not be recoverable.'}
    items={linkDeleteConfirm.length || nodeDeleteConfirm.length > 1
      ? [...nodeDeleteConfirm.map((target) => target.name), ...linkDeleteConfirm] : []}
    confirmLabel={linkDeleteConfirm.length ? 'Delete selection' : nodeDeleteConfirm.length === 1
      ? 'Delete node'
      : `Delete ${nodeDeleteConfirm.length} nodes`}
    busy={nodeDeleteBusy || linkDeleteBusy}
    progress={nodeDeleteProgress
      ? nodeDeleteStopping ? 'Finishing the current deletion…' : `Processed ${nodeDeleteProgress.completed} of ${nodeDeleteProgress.total} nodes`
      : null}
    canStop={!nodeDeleteStopping && nodeDeleteProgress !== null && nodeDeleteProgress.total - nodeDeleteProgress.completed > 1}
    testId="node-delete-confirm"
    on:confirm={actions.confirmNodeDelete}
    on:cancel={actions.cancelNodeDelete}
    on:stop={actions.stopNodeDelete}
  />
{:else if linkDeleteConfirm.length > 0}
  <DeleteConfirmDialog
    title={linkDeleteConfirm.length === 1 ? 'Delete selected link?' : `Delete ${linkDeleteConfirm.length} links?`}
    message="The selected links will be removed from the lab."
    items={linkDeleteConfirm}
    confirmLabel={linkDeleteConfirm.length === 1 ? 'Delete link' : 'Delete links'}
    busy={linkDeleteBusy}
    testId="link-delete-confirm"
    on:confirm={actions.confirmNodeDelete}
    on:cancel={actions.cancelNodeDelete}
  />
{/if}
{#if nodeWipeConfirm}
  <DeleteConfirmDialog
    title={`Wipe node "${nodeWipeConfirm.name}"?`}
    message="Its guest disks and saved configuration will be discarded. Platform-held configuration backups (IOL snapshots and disk configuration backups) are kept. This cannot be undone."
    confirmLabel="Wipe node"
    busy={nodeWipeBusy}
    testId="node-wipe-confirm"
    on:confirm={actions.confirmNodeWipe}
    on:cancel={actions.cancelNodeWipe}
  />
{/if}
{#if nodePurgeConfirm}
  <DeleteConfirmDialog
    title={`Purge backups for "${nodePurgeConfirm.name}"?`}
    message="Permanently deletes the node's retained IOL snapshot and disk configuration backups. Its guest disks are not touched. This cannot be undone."
    confirmLabel="Purge backups"
    busy={nodePurgeBusy}
    testId="node-purge-confirm"
    on:confirm={actions.confirmNodePurge}
    on:cancel={actions.cancelNodePurge}
  />
{/if}
{#if configBackupsNode}
  <ConfigBackupsDialog
    labId={labId}
    nodeId={configBackupsNode.id}
    nodeName={configBackupsNode.name || `node ${configBackupsNode.id}`}
    nodeStopped={configBackupsNode.status === 0 && !configBackupsNode.transientStatus}
    on:close={actions.closeConfigBackups}
    on:restored={actions.handleConfigRestored}
  />
{/if}
{#if nvramRecoveryNode}
  <NvramRecoveryDialog
    labId={labId}
    nodeId={nvramRecoveryNode.id}
    nodeName={nvramRecoveryNode.name || `node ${nvramRecoveryNode.id}`}
    nodeStopped={nvramRecoveryNode.status === 0 && !nvramRecoveryNode.transientStatus}
    on:close={actions.closeNvramRecovery}
    on:captured={actions.handleNvramCaptured}
    on:restored={actions.handleNvramRestored}
  />
{/if}
