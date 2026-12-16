<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  The disks of a QEMU node (#701). A managed layout lists disks by stable
  identity with move, swap, detach, attach, grow, add and delete; a legacy
  node shows its derived disks with a one-click upgrade. Operations run on
  stopped nodes only. Crossing the single/multi presentation boundary is
  refused with a 409 the panel answers with an explicit confirm, retried
  with force — the guest's PCI addresses change with the layout. Every
  mutation lands with the fresh inventory, so the table reflects the
  server's truth immediately.
-->
<script lang="ts">
  import { createEventDispatcher, onDestroy, onMount } from 'svelte';
  import { toastStore } from '$lib/stores/toasts';
  import type { NodeDetachedDisk, NodeDiskEntry, NodeDisksResponse } from '$lib/types';
  import {
    DISK_BUSES,
    DISK_SLOT_LETTERS,
    addDisk,
    attachDisk,
    deleteDisk,
    detachDisk,
    getNodeDisks,
    growDisk,
    migrateDisks,
    moveDisk,
    refusalReason,
    slotName,
    swapDisks,
    type DisksStats,
    type DiskBus,
    type NodeDisksInventory,
  } from '$lib/services/nodeDisks';

  export let labId: string;
  export let nodeId: number;
  /** True while the node runs (status 2): the inventory is read-only. */
  export let running = false;

  const dispatch = createEventDispatcher<{ stats: DisksStats }>();

  const inputClass =
    'w-full rounded-xl border border-slate-800 bg-slate-900 px-3 py-1.5 text-sm text-slate-100 disabled:text-slate-500';
  const labelClass = 'mb-1 block text-[10px] uppercase tracking-[0.05em] text-slate-500';
  const quietButton =
    'rounded-lg border border-slate-700 px-2.5 py-1 text-[11px] text-slate-300 transition hover:border-slate-500 hover:text-slate-100 disabled:cursor-not-allowed disabled:opacity-50';
  const dangerButton =
    'rounded-lg border border-red-500/40 px-2.5 py-1 text-[11px] text-red-300 transition hover:bg-red-500/10 hover:text-red-200 disabled:cursor-not-allowed disabled:opacity-50';
  const actionButton =
    'rounded-lg border border-slate-700 px-2 py-1 text-[11px] text-slate-400 transition hover:border-slate-500 hover:text-slate-100 disabled:cursor-not-allowed disabled:opacity-50';

  let inventory: NodeDisksResponse | null = null;
  // True from the first frame: onMount's fetch keeps it true until the
  // inventory or the failure lands, so no "No disks." flash precedes it.
  let loading = true;
  let loadFailed = false;
  /** One mutating operation in flight. */
  let busy = false;
  /** The last operation's refusal message, shown until the next attempt. */
  let opError = '';
  /** Lab revision of the last answer; guards the next write via If-Match. */
  let revision: number | null = null;
  let requestId = 0;

  // One inline row form at a time.
  type RowFormKind = 'move' | 'grow' | 'delete' | 'attach';
  let rowForm: { kind: RowFormKind; diskId: string } | null = null;
  /** The disk whose slot another one will swap with. */
  let swapFrom: string | null = null;
  let showAddForm = false;
  /** A refused single↔multi crossing, waiting for an explicit confirm. */
  let pendingBoundary: { message: string; invoke: (force: boolean) => Promise<NodeDisksInventory> } | null = null;

  // Inline form values. Slot choices are strings in the DOM; the numeric
  // payload field is derived (Svelte binds selects as strings).
  let moveBus: DiskBus = 'virtio';
  let moveSlotValue = '0';
  let moveBoot = false;
  let growSize = '';
  let attachBus: DiskBus = 'virtio';
  let attachSlotValue = '0';
  let attachBoot = false;
  let addBus: DiskBus = 'virtio';
  let addSlotValue = '0';
  let addSize = '10';
  $: moveSlot = Number(moveSlotValue);
  $: attachSlot = Number(attachSlotValue);
  $: addSlot = Number(addSlotValue);

  $: attached = inventory?.attached ?? [];
  $: detached = inventory?.detached ?? [];
  $: orphans = inventory?.orphans ?? [];
  $: managed = inventory?.layout === 'managed';
  $: remote = inventory?.host === 'remote';
  $: readOnly = running || remote;
  $: canSwap = managed && !readOnly && attached.filter((disk) => disk.id !== null).length >= 2;

  $: growTarget = rowForm?.kind === 'grow' ? findDisk(rowForm.diskId) : null;
  $: growCurrentGib = growTarget?.size_mib != null ? growTarget.size_mib / 1024 : null;
  $: growMin = growCurrentGib != null ? Math.floor(growCurrentGib) + 1 : 1;
  $: growValue = Number(growSize);
  $: growValid = growSize !== '' && Number.isFinite(growValue) && growValue >= growMin && growValue <= 4096;

  function findAttached(diskId: string): NodeDiskEntry | null {
    return attached.find((disk) => disk.id === diskId) ?? null;
  }

  // The disk the move form edits, and whether its target is a no-op.
  // Derived (not a template function call): a call's reads are invisible
  // to the template's dependency tracking, so the button would never
  // re-enable after a change.
  $: moveTarget = rowForm?.kind === 'move' ? findAttached(rowForm.diskId) : null;
  $: moveApplyDisabled = busy
    || (moveTarget !== null
      && moveBus === moveTarget.bus
      && moveSlot === moveTarget.slot
      && moveBoot === moveTarget.boot);

  $: addValue = Number(addSize);
  $: addValid = addSize === '' || (Number.isFinite(addValue) && addValue >= 1 && addValue <= 4096);

  // #721 — the section header hint: a live disk count, an attention dot on
  // refusals the operator has to act on.
  let lastStatsSignature = '';
  $: statsSignature = `${loading}:${loadFailed}:${opError}:${inventory?.layout ?? ''}:${attached.length}:${detached.length}`;
  $: if (statsSignature !== lastStatsSignature) {
    lastStatsSignature = statsSignature;
    dispatch('stats', disksStats());
  }

  /** Focus the safe choice when the boundary confirm appears. */
  function focusOnMount(node: HTMLElement) {
    node.focus();
  }

  function disksStats(): DisksStats {
    if (loading) return { hint: 'loading…', attention: false };
    if (loadFailed) return { hint: 'unavailable', attention: true };
    if (inventory === null) return { hint: '', attention: false };
    if (inventory.layout === 'legacy') {
      const count = attached.length + detached.length;
      return { hint: `legacy · ${count} disk${count === 1 ? '' : 's'}`, attention: opError !== '' };
    }
    const hint = `${attached.length} attached${detached.length > 0 ? `, ${detached.length} detached` : ''}`;
    return { hint, attention: opError !== '' };
  }

  function findDisk(diskId: string): NodeDiskEntry | NodeDetachedDisk | undefined {
    return attached.find((disk) => disk.id === diskId) ?? detached.find((disk) => disk.id === diskId);
  }

  function backingLabel(backing: string | null): string {
    const base = backing?.split('/').pop()?.trim();
    return base && base !== '' ? base : 'blank';
  }

  function formatSize(sizeMib: number | null): string {
    if (sizeMib == null || !Number.isFinite(sizeMib) || sizeMib < 0) return '—';
    const gib = sizeMib / 1024;
    if (gib >= 100) return `${Math.round(gib)} GiB`;
    const rounded = Math.round(gib * 10) / 10;
    return `${Number.isInteger(rounded) ? rounded.toFixed(0) : rounded.toFixed(1)} GiB`;
  }

  function slotTaken(bus: string, slot: number, exceptId?: string | null): boolean {
    return attached.some((disk) =>
      (exceptId == null || disk.id !== exceptId) && disk.bus === bus && disk.slot === slot
    );
  }

  function firstFreeSlot(bus: string): number {
    for (let slot = 0; slot < DISK_SLOT_LETTERS.length; slot += 1) {
      if (!slotTaken(bus, slot)) return slot;
    }
    return 0;
  }

  async function load(): Promise<void> {
    const current = ++requestId;
    loading = true;
    loadFailed = false;
    try {
      const data = await getNodeDisks(labId, nodeId);
      if (current === requestId) inventory = data;
    } catch {
      if (current === requestId) {
        loadFailed = true;
        inventory = null;
      }
    } finally {
      if (current === requestId) loading = false;
    }
  }

  function applyInventory(result: NodeDisksInventory): void {
    inventory = result.data;
    if (Number.isFinite(result.revision)) revision = result.revision;
    rowForm = null;
    swapFrom = null;
    showAddForm = false;
    pendingBoundary = null;
  }

  /**
   * Drive one operation. A `layout_boundary` refusal (single↔multi) parks
   * the call in the confirm dialog instead of showing it as an error; a
   * `stale_revision` drops the If-Match guard, refreshes the inventory,
   * and leaves the server's message for the operator to retry.
   */
  async function run(
    invoke: (force: boolean) => Promise<NodeDisksInventory>,
    options: { forced?: boolean } = {},
  ): Promise<void> {
    pendingBoundary = null;
    opError = '';
    busy = true;
    try {
      const result = await invoke(options.forced === true);
      applyInventory(result);
      if (result.pending) {
        toastStore.push(
          `A disk operation interrupted earlier (${result.pending.op}) was completed with this one.`,
          'info',
        );
      }
      toastStore.push(result.message, 'success');
    } catch (error) {
      const reason = refusalReason(error);
      if (!options.forced && reason === 'layout_boundary') {
        pendingBoundary = {
          message: error instanceof Error ? error.message : '',
          invoke,
        };
      } else {
        if (reason === 'stale_revision') {
          revision = null;
          void load();
        }
        opError = error instanceof Error && error.message !== ''
          ? error.message
          : 'The operation failed.';
      }
    } finally {
      busy = false;
    }
  }

  async function confirmBoundary(): Promise<void> {
    if (!pendingBoundary) return;
    const { invoke } = pendingBoundary;
    await run(invoke, { forced: true });
  }

  function cancelForms(): void {
    rowForm = null;
    swapFrom = null;
    showAddForm = false;
    pendingBoundary = null;
  }

  function openMove(disk: NodeDiskEntry): void {
    cancelForms();
    if (disk.id === null) return;
    rowForm = { kind: 'move', diskId: disk.id };
    moveBus = (DISK_BUSES as readonly string[]).includes(disk.bus) ? (disk.bus as DiskBus) : 'virtio';
    moveSlotValue = String(disk.slot);
    moveBoot = disk.boot;
  }

  /** A bus change keeps the slot unless another disk holds it there. */
  function onMoveBusChange(): void {
    if (moveTarget !== null && slotTaken(moveBus, moveSlot, moveTarget.id)) {
      moveSlotValue = String(firstFreeSlot(moveBus));
    }
  }

  async function onMove(disk: NodeDiskEntry): Promise<void> {
    const id = disk.id;
    if (id === null) return;
    await run((force) => moveDisk(labId, nodeId, {
      disk_id: id, bus: moveBus, slot: moveSlot, boot: moveBoot,
    }, { force, ifMatch: revision }));
  }

  function beginSwap(disk: NodeDiskEntry): void {
    if (disk.id === null) return;
    cancelForms();
    swapFrom = disk.id;
  }

  async function completeSwap(other: NodeDiskEntry): Promise<void> {
    const a = swapFrom;
    const b = other.id;
    if (a === null || b === null || a === b) return;
    swapFrom = null;
    await run((force) => swapDisks(labId, nodeId, { disk_id_a: a, disk_id_b: b }, { force, ifMatch: revision }));
  }

  function openGrow(disk: NodeDiskEntry | NodeDetachedDisk): void {
    cancelForms();
    if (disk.id === null) return;
    rowForm = { kind: 'grow', diskId: disk.id };
    // One notch above the current size (floor + 1 clears the min on
    // fractional sizes too); blank when the size is unknown.
    growSize = disk.size_mib != null ? String(Math.floor(disk.size_mib / 1024) + 1) : '';
  }

  async function onGrow(disk: NodeDiskEntry | NodeDetachedDisk): Promise<void> {
    const id = disk.id;
    if (id === null || !growValid) return;
    await run((force) => growDisk(labId, nodeId, id, { size_gib: growValue }, { force, ifMatch: revision }));
  }

  async function onDetach(disk: NodeDiskEntry): Promise<void> {
    const id = disk.id;
    if (id === null) return;
    await run((force) => detachDisk(labId, nodeId, id, { force, ifMatch: revision }));
  }

  function openDelete(disk: NodeDiskEntry | NodeDetachedDisk): void {
    cancelForms();
    if (disk.id === null) return;
    rowForm = { kind: 'delete', diskId: disk.id };
  }

  async function onDelete(disk: NodeDiskEntry | NodeDetachedDisk): Promise<void> {
    const id = disk.id;
    if (id === null) return;
    await run((force) => deleteDisk(labId, nodeId, id, { force, ifMatch: revision }));
  }

  function openAttach(disk: NodeDetachedDisk): void {
    cancelForms();
    rowForm = { kind: 'attach', diskId: disk.id };
    attachBus = 'virtio';
    attachSlotValue = String(firstFreeSlot('virtio'));
    attachBoot = false;
  }

  function onAttachBusChange(): void {
    if (slotTaken(attachBus, attachSlot)) attachSlot = firstFreeSlot(attachBus);
  }

  async function onAttach(disk: NodeDetachedDisk): Promise<void> {
    await run((force) => attachDisk(labId, nodeId, {
      disk_id: disk.id, bus: attachBus, slot: attachSlot, boot: attachBoot,
    }, { force, ifMatch: revision }));
  }

  function openAddForm(): void {
    cancelForms();
    showAddForm = true;
    addBus = 'virtio';
    addSlotValue = String(firstFreeSlot('virtio'));
    addSize = '10';
  }

  function onAddBusChange(): void {
    if (slotTaken(addBus, addSlot)) addSlot = firstFreeSlot(addBus);
  }

  async function onAdd(): Promise<void> {
    if (!addValid) return;
    await run((force) => addDisk(labId, nodeId, {
      bus: addBus,
      slot: addSlot,
      ...(addSize !== '' ? { size_gib: addValue } : {}),
      boot: false,
    }, { force, ifMatch: revision }));
  }

  async function onMigrate(): Promise<void> {
    await run((force) => migrateDisks(labId, nodeId, { force, ifMatch: revision }));
  }

  onMount(() => {
    void load();
  });

  onDestroy(() => {
    requestId += 1;
  });
</script>

<div class="space-y-3" data-testid="node-disks">
  {#if inventory?.note}
    <p class="text-[11px] text-amber-300" role="status" data-testid="node-disks-note">{inventory.note}</p>
  {/if}

  {#if running}
    <p class="text-[11px] leading-relaxed text-amber-300" data-testid="node-disks-running-hint">
      The node is running, so its disks are read-only. Stop the node to manage them.
    </p>
  {:else if remote}
    <p class="text-[11px] leading-relaxed text-amber-300" data-testid="node-disks-remote-hint">
      This node's disks live on another compute host; they can only be changed there.
    </p>
  {/if}

  {#if loading}
    <p class="text-xs text-slate-500" role="status" data-testid="node-disks-loading">Loading disks…</p>
  {:else if loadFailed}
    <p class="text-[11px] text-amber-300" role="status" data-testid="node-disks-error">
      Disk inventory is unavailable.
      <button type="button" class="underline underline-offset-2 hover:text-amber-200" on:click={() => void load()}>
        Retry
      </button>
    </p>
  {:else if inventory}
    {#if pendingBoundary}
      <!-- The single↔multi boundary: the guest's PCI addresses change with
           the layout, so the retry with force needs an explicit decision. -->
      <div
        class="rounded-xl border border-amber-500/50 bg-amber-500/10 p-4"
        role="dialog"
        aria-label="Storage layout change"
        data-testid="node-disks-boundary"
      >
        <div class="text-[10px] uppercase tracking-[0.06em] text-amber-300">Switch the storage layout?</div>
        {#if pendingBoundary.message}
          <p class="mt-1.5 text-xs text-amber-100">{pendingBoundary.message}</p>
        {/if}
        <p class="mt-1.5 text-xs leading-relaxed text-amber-200/80">
          Changing between one and several disks switches this node's storage layout: devices inside the
          guest move to different PCI addresses, so an operating system that expects them at fixed
          addresses (for example mount entries pinned to a device name) may fail to boot.
        </p>
        <div class="mt-3 flex justify-end gap-2">
          <button
            type="button"
            class="rounded-full border border-slate-600 px-3 py-1.5 text-xs text-slate-300 transition hover:text-white"
            data-testid="node-disks-boundary-cancel"
            use:focusOnMount
            on:click={() => (pendingBoundary = null)}
          >
            Cancel
          </button>
          <button
            type="button"
            class="rounded-full border border-amber-500/60 bg-amber-500/20 px-3 py-1.5 text-xs text-amber-100 transition hover:bg-amber-500/30 disabled:cursor-not-allowed disabled:opacity-50"
            data-testid="node-disks-boundary-confirm"
            disabled={busy}
            on:click={() => void confirmBoundary()}
          >
            Switch layout
          </button>
        </div>
      </div>
    {/if}

    {#if opError}
      <p
        class="rounded-xl border border-red-500/40 bg-red-500/10 p-3 text-xs leading-relaxed text-red-200"
        role="alert"
        data-testid="node-disks-op-error"
      >
        {opError}
      </p>
    {/if}

    {#if swapFrom}
      <div
        class="flex flex-wrap items-center gap-2 rounded-xl border border-blue-500/40 bg-blue-500/10 p-3 text-xs text-blue-100"
        role="status"
        data-testid="node-disks-swap-banner"
      >
        <span>
          Pick the disk to swap slots with
          <span class="font-mono">{attached.find((disk) => disk.id === swapFrom)?.slot_name ?? swapFrom}</span>.
        </span>
        <button
          type="button"
          class="ml-auto underline underline-offset-2 hover:text-white"
          data-testid="node-disks-swap-cancel"
          on:click={() => (swapFrom = null)}
        >
          Cancel swap
        </button>
      </div>
    {/if}

    {#if managed}
      {#if showAddForm}
        <form
          class="rounded-xl border border-slate-700 bg-slate-950/60 p-3"
          on:submit|preventDefault={() => void onAdd()}
          data-testid="node-disks-add-form"
        >
          <div class="grid gap-3 sm:grid-cols-3">
            <label class="block" for="node-disks-add-bus">
              <span class={labelClass}>Bus</span>
              <select
                id="node-disks-add-bus"
                class={inputClass}
                data-testid="node-disks-add-bus"
                bind:value={addBus}
                on:change={onAddBusChange}
              >
                {#each DISK_BUSES as bus (bus)}
                  <option value={bus}>{bus}</option>
                {/each}
              </select>
            </label>
            <label class="block" for="node-disks-add-slot">
              <span class={labelClass}>Slot</span>
              <select
                id="node-disks-add-slot"
                class={inputClass}
                bind:value={addSlotValue}
              >
                {#each DISK_SLOT_LETTERS as letter, slot (letter)}
                  <option value={slot} disabled={slotTaken(addBus, slot)}>
                    {letter} — {slotName(addBus, slot)}{slotTaken(addBus, slot) ? ' (in use)' : ''}
                  </option>
                {/each}
              </select>
            </label>
            <label class="block" for="node-disks-add-size">
              <span class={labelClass}>Size (GiB)</span>
              <input
                id="node-disks-add-size"
                class={inputClass}
                type="number"
                min="1"
                max="4096"
                step="1"
                value={addSize}
                on:input={(event) => (addSize = (event.currentTarget as HTMLInputElement).value)}
                aria-invalid={addValid ? 'false' : 'true'}
                data-testid="node-disks-add-size"
              />
            </label>
          </div>
          <p class="mt-2 text-[11px] text-slate-500">
            Attaches a blank disk as <span class="font-mono">{slotName(addBus, addSlot)}</span>
            {addSize !== '' ? ` · ${addValue} GiB` : ' · 10 GiB (default)'}.
          </p>
          <div class="mt-2 flex justify-end gap-2">
            <button type="button" class={quietButton} data-testid="node-disks-add-cancel" on:click={cancelForms}>
              Cancel
            </button>
            <button
              type="submit"
              class="rounded-lg border border-blue-500/40 bg-blue-500/15 px-3 py-1 text-[11px] text-blue-100 transition hover:bg-blue-500/25 disabled:cursor-not-allowed disabled:opacity-50"
              data-testid="node-disks-add-apply"
              disabled={busy || !addValid}
            >
              Add disk
            </button>
          </div>
        </form>
      {:else}
        <div class="flex flex-wrap items-center justify-between gap-2">
          <p class="text-[11px] text-slate-500" data-testid="node-disks-summary">
            {attached.length} attached{detached.length > 0 ? ` · ${detached.length} detached` : ''}
            {inventory.mode === 'single' ? ' · single-disk layout' : inventory.mode === 'multi' ? ' · multi-disk layout' : ''}
          </p>
          {#if !readOnly}
            <button
              type="button"
              class="rounded-lg border border-blue-500/40 bg-blue-500/15 px-3 py-1 text-[11px] text-blue-100 transition hover:bg-blue-500/25 disabled:cursor-not-allowed disabled:opacity-50"
              data-testid="node-disks-add"
              disabled={busy}
              on:click={openAddForm}
            >
              Add blank disk
            </button>
          {/if}
        </div>
      {/if}
    {:else}
      <!-- Legacy: the plan is derived from overlay file names. One click
           records it as a managed layout — the command line stays the same. -->
      <div class="rounded-xl border border-slate-800 bg-slate-950/60 p-3" data-testid="node-disks-legacy">
        <p class="text-xs leading-relaxed text-slate-400">
          This node's disks are derived from its image's overlay file names. Upgrading to a managed
          layout makes slots rearrangeable and disks detachable, growable and deletable — the node's
          command line does not change.
        </p>
        {#if !readOnly}
          <button
            type="button"
            class="mt-2 rounded-lg border border-blue-500/40 bg-blue-500/15 px-3 py-1.5 text-xs text-blue-100 transition hover:bg-blue-500/25 disabled:cursor-not-allowed disabled:opacity-50"
            data-testid="node-disks-migrate"
            disabled={busy}
            on:click={() => void onMigrate()}
          >
            Upgrade to managed disks
          </button>
        {/if}
      </div>
    {/if}

    {#if attached.length > 0}
      <div class="space-y-2" data-testid="node-disks-attached">
        {#each attached as disk (disk.id ?? disk.slot_name)}
          {@const key = disk.slot_name}
          <div
            class="rounded-xl border bg-slate-950/60 p-3 transition-colors
              {swapFrom === disk.id ? 'border-blue-500/50 bg-blue-500/5' : 'border-slate-800'}"
            data-testid="node-disk-row-{key}"
          >
            <div class="flex flex-wrap items-center gap-x-3 gap-y-2">
              <span
                class="rounded-md border border-slate-700 bg-slate-900 px-2 py-0.5 font-mono text-[11px] text-slate-200"
                title="{disk.bus} bus · slot {disk.slot}"
              >
                {disk.slot_name}
              </span>
              {#if disk.boot}
                <span
                  class="rounded-full border border-emerald-700/50 bg-emerald-900/30 px-1.5 py-0.5 text-[9px] uppercase tracking-wider text-emerald-300"
                >
                  Boot
                </span>
              {/if}
              <span class="min-w-0 break-all text-xs text-slate-200" title={disk.backing ?? 'blank disk'}>
                {backingLabel(disk.backing)}
              </span>
              <span class="text-xs text-slate-500">{formatSize(disk.size_mib)}</span>
              {#if disk.exists === false}
                <span class="text-[10px] uppercase tracking-wide text-amber-400" title="The disk's data file is missing on the host">
                  file missing
                </span>
              {/if}

              {#if !readOnly && managed}
                <div class="ml-auto flex flex-wrap items-center gap-1.5">
                  {#if swapFrom !== null}
                    {#if disk.id !== null && disk.id !== swapFrom}
                      <button
                        type="button"
                        class="rounded-lg border border-blue-500/50 bg-blue-500/15 px-2.5 py-1 text-[11px] text-blue-100 transition hover:bg-blue-500/25 disabled:cursor-not-allowed disabled:opacity-50"
                        data-testid="node-disk-{key}-swap-with"
                        disabled={busy}
                        on:click={() => void completeSwap(disk)}
                      >
                        Swap with
                      </button>
                    {/if}
                  {:else}
                    {#if canSwap && disk.id !== null}
                      <button
                        type="button"
                        class={actionButton}
                        title="Swap this disk's slot with another disk's"
                        data-testid="node-disk-{key}-swap"
                        disabled={busy}
                        on:click={() => beginSwap(disk)}
                      >
                        Swap
                      </button>
                    {/if}
                    <button type="button" class={actionButton} data-testid="node-disk-{key}-move" disabled={busy} on:click={() => openMove(disk)}>
                      Move
                    </button>
                    <button type="button" class={actionButton} data-testid="node-disk-{key}-grow" disabled={busy} on:click={() => openGrow(disk)}>
                      Grow
                    </button>
                    <button type="button" class={actionButton} data-testid="node-disk-{key}-detach" disabled={busy} on:click={() => void onDetach(disk)}>
                      Detach
                    </button>
                    <button type="button" class={dangerButton} data-testid="node-disk-{key}-delete" disabled={busy} on:click={() => openDelete(disk)}>
                      Delete
                    </button>
                  {/if}
                </div>
              {/if}
            </div>

            {#if rowForm?.kind === 'move' && rowForm.diskId === disk.id}
              <form
                class="mt-3 rounded-lg border border-slate-800 bg-slate-900/40 p-3"
                on:submit|preventDefault={() => void onMove(disk)}
                data-testid="node-disk-{key}-move-form"
              >
                <div class="grid gap-3 sm:grid-cols-[minmax(0,10rem)_minmax(0,12rem)_auto]">
                  <label class="block" for="node-disk-{key}-move-bus">
                    <span class={labelClass}>Bus</span>
                    <select
                      id="node-disk-{key}-move-bus"
                      class={inputClass}
                      data-testid="node-disk-{key}-move-bus"
                      bind:value={moveBus}
                      on:change={onMoveBusChange}
                    >
                      {#each DISK_BUSES as bus (bus)}
                        <option value={bus}>{bus}</option>
                      {/each}
                    </select>
                  </label>
                  <label class="block" for="node-disk-{key}-move-slot">
                    <span class={labelClass}>Slot</span>
                    <select
                      id="node-disk-{key}-move-slot"
                      class={inputClass}
                      data-testid="node-disk-{key}-move-slot"
                      bind:value={moveSlotValue}
                    >
                      {#each DISK_SLOT_LETTERS as letter, slot (letter)}
                        <option value={slot} disabled={slotTaken(moveBus, slot, disk.id)}>
                          {letter} — {slotName(moveBus, slot)}{slotTaken(moveBus, slot, disk.id) ? ' (in use)' : ''}
                        </option>
                      {/each}
                    </select>
                  </label>
                  <label class="flex items-end gap-2 pb-1.5 text-xs text-slate-300">
                    <input
                      type="checkbox"
                      class="h-4 w-4 accent-blue-500"
                      bind:checked={moveBoot}
                      data-testid="node-disk-{key}-move-boot"
                    />
                    Boot disk
                  </label>
                </div>
                <p class="mt-2 text-[11px] text-slate-500">
                  Re-seats the disk as <span class="font-mono">{slotName(moveBus, moveSlot)}</span>.
                </p>
                <div class="mt-2 flex justify-end gap-2">
                  <button type="button" class={quietButton} data-testid="node-disk-{key}-move-cancel" on:click={cancelForms}>
                    Cancel
                  </button>
                  <button
                    type="submit"
                    class="rounded-lg border border-blue-500/40 bg-blue-500/15 px-3 py-1 text-[11px] text-blue-100 transition hover:bg-blue-500/25 disabled:cursor-not-allowed disabled:opacity-50"
                    data-testid="node-disk-{key}-move-apply"
                    disabled={moveApplyDisabled}
                  >
                    Move disk
                  </button>
                </div>
              </form>
            {/if}

            {#if rowForm?.kind === 'grow' && rowForm.diskId === disk.id}
              <form
                class="mt-3 rounded-lg border border-slate-800 bg-slate-900/40 p-3"
                on:submit|preventDefault={() => void onGrow(disk)}
                data-testid="node-disk-{key}-grow-form"
              >
                <label class="block max-w-[12rem]" for="node-disk-{key}-grow-size">
                  <span class={labelClass}>New size (GiB)</span>
                  <input
                    id="node-disk-{key}-grow-size"
                    class={inputClass}
                    type="number"
                    min={growMin}
                    max="4096"
                    step="1"
                    value={growSize}
                    on:input={(event) => (growSize = (event.currentTarget as HTMLInputElement).value)}
                    aria-invalid={growValid ? 'false' : 'true'}
                    data-testid="node-disk-{key}-grow-size"
                  />
                </label>
                <p class="mt-2 text-[11px] text-slate-500">
                  The size is absolute — it can only grow
                  {growCurrentGib != null ? `, from ${formatSize(disk.size_mib)} now` : ''}.
                </p>
                <div class="mt-2 flex justify-end gap-2">
                  <button type="button" class={quietButton} data-testid="node-disk-{key}-grow-cancel" on:click={cancelForms}>
                    Cancel
                  </button>
                  <button
                    type="submit"
                    class="rounded-lg border border-blue-500/40 bg-blue-500/15 px-3 py-1 text-[11px] text-blue-100 transition hover:bg-blue-500/25 disabled:cursor-not-allowed disabled:opacity-50"
                    data-testid="node-disk-{key}-grow-apply"
                    disabled={busy || !growValid}
                  >
                    Grow disk
                  </button>
                </div>
              </form>
            {/if}

            {#if rowForm?.kind === 'delete' && rowForm.diskId === disk.id}
              <div
                class="mt-3 rounded-lg border border-red-500/30 bg-red-500/5 px-3 py-2"
                data-testid="node-disk-{key}-delete-confirm"
              >
                <p class="text-xs leading-relaxed text-red-200">
                  Delete <span class="font-mono">{disk.slot_name}</span> ({backingLabel(disk.backing)})?
                  Its data file is removed — this cannot be undone.
                </p>
                <div class="mt-2 flex justify-end gap-2">
                  <button type="button" class={quietButton} data-testid="node-disk-{key}-delete-cancel" on:click={cancelForms}>
                    Cancel
                  </button>
                  <button
                    type="button"
                    class="rounded-lg border border-red-500/50 bg-red-500/15 px-3 py-1 text-[11px] text-red-100 transition hover:bg-red-500/25 disabled:cursor-not-allowed disabled:opacity-50"
                    data-testid="node-disk-{key}-delete-apply"
                    disabled={busy}
                    on:click={() => void onDelete(disk)}
                  >
                    Delete disk
                  </button>
                </div>
              </div>
            {/if}
          </div>
        {/each}
      </div>
    {:else}
      <p class="rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs text-slate-500" data-testid="node-disks-attached-empty">
        No disks attached.
      </p>
    {/if}

    {#if detached.length > 0}
      <div class="rounded-xl border border-slate-800 bg-slate-900/40 p-3" data-testid="node-disks-detached">
        <div class="text-[10px] uppercase tracking-[0.06em] text-slate-500">Detached — kept, not attached</div>
        <div class="mt-2 space-y-2">
          {#each detached as disk (disk.id)}
            {@const shortId = disk.id.slice(0, 8)}
            <div class="rounded-lg border border-slate-800 bg-slate-950/60 p-2.5" data-testid="node-detached-row-{shortId}">
              <div class="flex flex-wrap items-center gap-x-3 gap-y-2">
                <span
                  class="rounded-md border border-slate-700 bg-slate-900 px-2 py-0.5 font-mono text-[10px] text-slate-500"
                  title={disk.id}
                >
                  {shortId}
                </span>
                <span class="min-w-0 break-all text-xs text-slate-200" title={disk.backing ?? 'blank disk'}>
                  {backingLabel(disk.backing)}
                </span>
                <span class="text-xs text-slate-500">{formatSize(disk.size_mib)}</span>
                {#if disk.exists === false}
                  <span class="text-[10px] uppercase tracking-wide text-amber-400" title="The disk's data file is missing on the host">
                    file missing
                  </span>
                {/if}
                {#if !readOnly && managed}
                  <div class="ml-auto flex flex-wrap items-center gap-1.5">
                    <button type="button" class={actionButton} data-testid="node-detached-{shortId}-attach" disabled={busy} on:click={() => openAttach(disk)}>
                      Attach
                    </button>
                    <button type="button" class={actionButton} data-testid="node-detached-{shortId}-grow" disabled={busy} on:click={() => openGrow(disk)}>
                      Grow
                    </button>
                    <button type="button" class={dangerButton} data-testid="node-detached-{shortId}-delete" disabled={busy} on:click={() => openDelete(disk)}>
                      Delete
                    </button>
                  </div>
                {/if}
              </div>

              {#if rowForm?.kind === 'attach' && rowForm.diskId === disk.id}
                <form
                  class="mt-2.5 rounded-lg border border-slate-800 bg-slate-900/40 p-2.5"
                  on:submit|preventDefault={() => void onAttach(disk)}
                  data-testid="node-detached-{shortId}-attach-form"
                >
                  <div class="grid gap-3 sm:grid-cols-[minmax(0,10rem)_minmax(0,12rem)_auto]">
                    <label class="block" for="node-detached-{shortId}-attach-bus">
                      <span class={labelClass}>Bus</span>
                      <select
                        id="node-detached-{shortId}-attach-bus"
                        class={inputClass}
                        data-testid="node-detached-{shortId}-attach-bus"
                        bind:value={attachBus}
                        on:change={onAttachBusChange}
                      >
                        {#each DISK_BUSES as bus (bus)}
                          <option value={bus}>{bus}</option>
                        {/each}
                      </select>
                    </label>
                    <label class="block" for="node-detached-{shortId}-attach-slot">
                      <span class={labelClass}>Slot</span>
                      <select
                        id="node-detached-{shortId}-attach-slot"
                        class={inputClass}
                        data-testid="node-detached-{shortId}-attach-slot"
                        bind:value={attachSlotValue}
                      >
                        {#each DISK_SLOT_LETTERS as letter, slot (letter)}
                          <option value={slot} disabled={slotTaken(attachBus, slot)}>
                            {letter} — {slotName(attachBus, slot)}{slotTaken(attachBus, slot) ? ' (in use)' : ''}
                          </option>
                        {/each}
                      </select>
                    </label>
                    <label class="flex items-end gap-2 pb-1.5 text-xs text-slate-300">
                      <input
                        type="checkbox"
                        class="h-4 w-4 accent-blue-500"
                        bind:checked={attachBoot}
                        data-testid="node-detached-{shortId}-attach-boot"
                      />
                      Boot disk
                    </label>
                  </div>
                  <p class="mt-2 text-[11px] text-slate-500">
                    Attaches as <span class="font-mono">{slotName(attachBus, attachSlot)}</span>.
                  </p>
                  <div class="mt-2 flex justify-end gap-2">
                    <button type="button" class={quietButton} data-testid="node-detached-{shortId}-attach-cancel" on:click={cancelForms}>
                      Cancel
                    </button>
                    <button
                      type="submit"
                      class="rounded-lg border border-blue-500/40 bg-blue-500/15 px-3 py-1 text-[11px] text-blue-100 transition hover:bg-blue-500/25 disabled:cursor-not-allowed disabled:opacity-50"
                      data-testid="node-detached-{shortId}-attach-apply"
                      disabled={busy}
                    >
                      Attach disk
                    </button>
                  </div>
                </form>
              {/if}

              {#if rowForm?.kind === 'grow' && rowForm.diskId === disk.id}
                <form
                  class="mt-2.5 rounded-lg border border-slate-800 bg-slate-900/40 p-2.5"
                  on:submit|preventDefault={() => void onGrow(disk)}
                  data-testid="node-detached-{shortId}-grow-form"
                >
                  <label class="block max-w-[12rem]" for="node-detached-{shortId}-grow-size">
                    <span class={labelClass}>New size (GiB)</span>
                    <input
                      id="node-detached-{shortId}-grow-size"
                      class={inputClass}
                      type="number"
                      min={growMin}
                      max="4096"
                      step="1"
                      value={growSize}
                      on:input={(event) => (growSize = (event.currentTarget as HTMLInputElement).value)}
                      aria-invalid={growValid ? 'false' : 'true'}
                      data-testid="node-detached-{shortId}-grow-size"
                    />
                  </label>
                  <p class="mt-2 text-[11px] text-slate-500">
                    The size is absolute — it can only grow
                    {growCurrentGib != null ? `, from ${formatSize(disk.size_mib)} now` : ''}.
                  </p>
                  <div class="mt-2 flex justify-end gap-2">
                    <button type="button" class={quietButton} data-testid="node-detached-{shortId}-grow-cancel" on:click={cancelForms}>
                      Cancel
                    </button>
                    <button
                      type="submit"
                      class="rounded-lg border border-blue-500/40 bg-blue-500/15 px-3 py-1 text-[11px] text-blue-100 transition hover:bg-blue-500/25 disabled:cursor-not-allowed disabled:opacity-50"
                      data-testid="node-detached-{shortId}-grow-apply"
                      disabled={busy || !growValid}
                    >
                      Grow disk
                    </button>
                  </div>
                </form>
              {/if}

              {#if rowForm?.kind === 'delete' && rowForm.diskId === disk.id}
                <div
                  class="mt-2.5 rounded-lg border border-red-500/30 bg-red-500/5 px-3 py-2"
                  data-testid="node-detached-{shortId}-delete-confirm"
                >
                  <p class="text-xs leading-relaxed text-red-200">
                    Delete the detached disk {backingLabel(disk.backing)} ({shortId})?
                    Its data file is removed — this cannot be undone.
                  </p>
                  <div class="mt-2 flex justify-end gap-2">
                    <button type="button" class={quietButton} data-testid="node-detached-{shortId}-delete-cancel" on:click={cancelForms}>
                      Cancel
                    </button>
                    <button
                      type="button"
                      class="rounded-lg border border-red-500/50 bg-red-500/15 px-3 py-1 text-[11px] text-red-100 transition hover:bg-red-500/25 disabled:cursor-not-allowed disabled:opacity-50"
                      data-testid="node-detached-{shortId}-delete-apply"
                      disabled={busy}
                      on:click={() => void onDelete(disk)}
                    >
                      Delete disk
                    </button>
                  </div>
                </div>
              {/if}
            </div>
          {/each}
        </div>
      </div>
    {/if}

    {#if orphans.length > 0}
      <div class="rounded-xl border border-amber-700/40 bg-amber-900/10 p-3" data-testid="node-disks-orphans">
        <div class="text-[10px] uppercase tracking-[0.06em] text-amber-300">Unreferenced files</div>
        <p class="mt-1 text-xs leading-relaxed text-amber-200/80">
          In the node's work directory, but no disk plan references them; left untouched:
        </p>
        <ul class="mt-1.5 space-y-0.5 font-mono text-[11px] text-amber-200/90">
          {#each orphans as file (file)}
            <li class="break-all">{file}</li>
          {/each}
        </ul>
      </div>
    {/if}
  {:else}
    <p class="text-xs text-slate-500" data-testid="node-disks-empty">No disks.</p>
  {/if}
</div>
