<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!-- File-explorer style Labs browser (#322): folder tree + Name/Owner/Modified list.
     Running labs are surfaced three ways (#365): the virtual Running folder,
     a green count on each lab, and a pulsing dot on folders holding any. -->
<script lang="ts">
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import { Cpu, Download, FileText, Folder, FolderPlus, FilePlus, ChevronUp, HardDrive, MemoryStick, Upload, Users, Shield } from 'lucide-svelte';
  import { apiGetData, apiRequest, ApiError, moveLab } from '$lib/api';
  import {
    describeBundleWarning,
    downloadLabBundle,
    importLabBundle,
    type BundleImportResult
  } from '$lib/services/labBundles';
  import { formatDiskBytes } from '$lib/services/formatBytes';
  import { authStore } from '$lib/stores/auth';
  import { toastStore } from '$lib/stores/toasts';
  import FolderTreeNode from '$lib/components/labs/FolderTreeNode.svelte';
  import RunningDot from '$lib/components/labs/RunningDot.svelte';
  import DeleteConfirmDialog from '$lib/components/DeleteConfirmDialog.svelte';
  import {
    buildTree,
    canMoveLabTo,
    canWriteFolder,
    countLabs,
    crumbs,
    findNode,
    labDisplayName,
    normalizePath,
    ownerLabel,
    parentPath,
    RUNNING_FOLDER,
    SHARED_OWNER,
    SYSTEM_OWNER,
    type ExplorerNode
  } from '$lib/services/labsExplorer';
  import type { FolderListing, LabListItem } from '$lib/types';

  let root: ExplorerNode = buildTree({ folders: [], labs: [] });
  let currentFolder = '';
  let expanded = new Set<string>(['']);
  let selected = '';
  let loading = true;
  let busy = false;
  let error = '';

  $: current = findNode(root, currentFolder) ?? root;
  $: writableFolder = canWriteFolder(currentFolder, $authStore.user);
  $: pathCrumbs = crumbs(currentFolder);

  onMount(async () => {
    if (!$authStore.authenticated) {
      goto('/login');
      return;
    }
    await load();
  });

  async function load() {
    loading = true;
    error = '';
    try {
      const data = await apiGetData<FolderListing>('/folders/');
      root = buildTree(data);
      if (!findNode(root, currentFolder)) currentFolder = '';
    } catch (e) {
      error = e instanceof ApiError ? e.message : 'Unable to load labs.';
    } finally {
      loading = false;
    }
  }

  function navigate(path: string) {
    currentFolder = normalizePath(path);
    selected = '';
    // Expand every ancestor so the tree always reveals the current folder.
    const next = new Set(expanded);
    let walked = '';
    next.add('');
    for (const segment of currentFolder.split('/').filter(Boolean)) {
      walked += `/${segment}`;
      next.add(walked);
    }
    expanded = next;
  }

  function toggle(path: string) {
    const next = new Set(expanded);
    if (next.has(path)) next.delete(path);
    else next.add(path);
    expanded = next;
  }

  // #477 — per-lab resource totals: summed over the lab's running nodes by
  // the backend metrics poller, refreshed with the folder listing.
  function fmtCpuSum(value: number | undefined): string {
    return `${Number(value ?? 0).toFixed(0)}%`;
  }

  function fmtGb(bytes: number | undefined): string {
    return `${(Number(bytes ?? 0) / 1024 ** 3).toFixed(1)} GB`;
  }

  // #479 — compact `YYYY-mm-dd HH:MM` stamp in the viewer's local timezone
  // (from the listing's unix `umtime`); falls back to the server-rendered
  // string when a row predates the field.
  function fmtStamp(row: { umtime?: number; mtime?: string }): string {
    if (!row.umtime) return row.mtime ?? '—';
    const stamp = new Date(row.umtime * 1000);
    const pad = (n: number) => String(n).padStart(2, '0');
    return `${stamp.getFullYear()}-${pad(stamp.getMonth() + 1)}-${pad(stamp.getDate())} ${pad(stamp.getHours())}:${pad(stamp.getMinutes())}`;
  }

  function openLab(lab: LabListItem) {
    goto(`/labs${lab.path}`);
  }

  const canChangeFolder = (path: string, user: typeof $authStore.user) =>
    (path !== '/Shared' || user?.role === 'admin') && canWriteFolder(path, user);

  async function mutate(action: () => Promise<void>) {
    busy = true;
    try {
      await action();
    } catch (_error) {
      // toast already handled by api layer
    } finally {
      busy = false;
    }
  }

  async function createFolder() {
    if (!writableFolder) return;
    const name = window.prompt('New folder name');
    if (!name) return;
    await mutate(async () => {
      await apiRequest('/folders/', { method: 'POST', body: { path: currentFolder, name } });
      toastStore.push('Folder created.');
      await load();
    });
  }

  async function createLab() {
    if (!writableFolder) return;
    const name = window.prompt('New lab name');
    if (!name) return;
    await mutate(async () => {
      const response = await apiRequest<{ path: string }>('/labs/', {
        method: 'POST',
        body: { name, path: currentFolder || '', author: $authStore.user?.username || '', description: '' }
      });
      toastStore.push('Lab created.', 'success');
      await goto(`/labs${response.data.path}`);
    });
  }

  async function renameFolder(folder: ExplorerNode) {
    if (!canChangeFolder(folder.path, $authStore.user)) return;
    const nextName = window.prompt('Rename folder', folder.name);
    if (!nextName || nextName === folder.name) return;
    const nextPath = normalizePath(`${parentPath(folder.path)}/${nextName}`);
    await mutate(async () => {
      await apiRequest(`/folders${folder.path}`, { method: 'PUT', body: { path: nextPath } });
      toastStore.push('Folder renamed.');
      await load();
    });
  }

  async function deleteFolder(folder: ExplorerNode) {
    if (!canChangeFolder(folder.path, $authStore.user)) return;
    if (!window.confirm(`Delete folder "${folder.name}" and all nested contents?`)) return;
    await mutate(async () => {
      await apiRequest(`/folders${folder.path}`, { method: 'DELETE' });
      toastStore.push('Folder deleted.');
      await load();
    });
  }

  // #338: confirm first — lab file and every node's disks/data are deleted.
  let labDeleteConfirm: LabListItem | null = null;

  function deleteLab(lab: LabListItem) {
    labDeleteConfirm = lab;
  }

  async function confirmDeleteLab() {
    if (!labDeleteConfirm) return;
    const lab = labDeleteConfirm;
    await mutate(async () => {
      await apiRequest(`/labs/_${lab.path}`, { method: 'DELETE' });
      toastStore.push('Lab deleted.');
      labDeleteConfirm = null;
      await load();
    });
  }

  let movePicker: { lab: LabListItem; options: string[] } | null = null;
  let moveDestination = '';
  let bundleInput: HTMLInputElement;
  let bundleExporting: string | null = null;
  let bundleImportResult: BundleImportResult | null = null;

  async function exportBundle(lab: LabListItem) {
    bundleExporting = lab.path;
    try {
      await downloadLabBundle(lab.path, lab.file);
    } catch (error) {
      toastStore.push(error instanceof Error ? error.message : 'Unable to export the lab bundle.', 'error');
    } finally {
      bundleExporting = null;
    }
  }

  async function onBundleFileSelected(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    input.value = '';
    if (!file || !writableFolder) return;
    await mutate(async () => {
      bundleImportResult = await importLabBundle(file, currentFolder);
      toastStore.push(`Imported "${bundleImportResult.lab.name}" (${bundleImportResult.artifact_count} configuration artifacts).`, 'success');
      await load();
    });
  }

  function collectFolderPaths(node: ExplorerNode, into: Set<string>) {
    for (const child of node.folders) {
      into.add(child.path);
      collectFolderPaths(child, into);
    }
  }

  function openMovePicker(lab: LabListItem) {
    const paths = new Set<string>(['/Shared']);
    collectFolderPaths(root, paths);
    const accountFolder = normalizePath($authStore.user?.folder ?? '');
    if (accountFolder && $authStore.user?.role !== 'admin') paths.add(accountFolder);
    const currentDir = parentPath(lab.path);
    const options = [...paths].filter((path) => path !== currentDir && canMoveLabTo(path, lab, $authStore.user)).sort();
    if (!options.length) {
      toastStore.push('No other folders are available for this lab.', 'error');
      return;
    }
    moveDestination = options[0];
    movePicker = { lab, options };
  }

  function cancelMove() {
    movePicker = null;
    moveDestination = '';
  }

  async function confirmMove() {
    if (!movePicker || !moveDestination) return;
    const { lab } = movePicker;
    const destination = moveDestination;
    await mutate(async () => {
      await moveLab(lab.path, destination);
      toastStore.push(`Lab moved to ${destination}.`, 'success');
      movePicker = null;
      moveDestination = '';
      await load();
    });
  }

  function goUp() {
    if (currentFolder) navigate(parentPath(currentFolder));
  }
</script>

<div class="flex h-full min-h-[calc(100vh-4rem)] flex-col gap-4 p-3 sm:p-6">
  <header class="flex flex-wrap items-center justify-between gap-3">
    <div>
      <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Labs Browser</div>
      <nav class="mt-2 flex flex-wrap items-center gap-1 text-sm text-gray-300" aria-label="Path">
        {#each pathCrumbs as crumb, index}
          {#if index > 0}<span class="text-gray-600">/</span>{/if}
          <button
            class="rounded px-1.5 py-0.5 transition hover:bg-gray-800 hover:text-white {index === pathCrumbs.length - 1
              ? 'font-semibold text-gray-100'
              : ''}"
            on:click={() => navigate(crumb.path)}>{crumb.name}</button
          >
        {/each}
      </nav>
    </div>
    <div class="flex flex-wrap items-center gap-2">
      <button
        class="flex items-center gap-1.5 rounded-md border border-gray-700 px-3 py-2 text-xs text-gray-300 transition hover:border-blue-500 hover:text-white disabled:opacity-40"
        disabled={!currentFolder || busy}
        on:click={goUp}><ChevronUp size={14} /> Up</button
      >
      <button
        class="flex items-center gap-1.5 rounded-md border border-gray-700 px-3 py-2 text-xs text-gray-300 transition hover:border-blue-500 hover:text-white disabled:opacity-40"
        disabled={busy || !writableFolder}
        on:click={createFolder}><FolderPlus size={14} /> New folder</button
      >
      <button
        class="flex items-center gap-1.5 rounded-md border border-gray-700 px-3 py-2 text-xs text-gray-300 transition hover:border-blue-500 hover:text-white disabled:opacity-40"
        disabled={busy || !writableFolder}
        data-testid="labs-import-bundle"
        on:click={() => bundleInput.click()}><Upload size={14} /> Import bundle</button
      >
      <input
        bind:this={bundleInput}
        type="file"
        accept=".tar.gz,.tgz,.tar"
        class="hidden"
        on:change={onBundleFileSelected}
      />
      <button
        class="flex items-center gap-1.5 rounded-md border border-blue-500 px-3 py-2 text-xs text-blue-200 transition hover:bg-blue-500/10 disabled:opacity-40"
        disabled={busy || !writableFolder}
        on:click={createLab}><FilePlus size={14} /> New lab</button
      >
    </div>
  </header>

  {#if loading}
    <div class="animate-pulse rounded-xl border border-gray-800 bg-gray-900 p-6 text-sm text-gray-500">Loading labs…</div>
  {:else if error}
    <div class="max-w-xl rounded-xl border border-red-500/30 bg-red-500/10 p-4 text-sm text-red-100">
      <div class="font-medium">Unable to load labs</div>
      <p class="mt-2 text-red-100/80">{error}</p>
      <button class="mt-4 rounded-md border border-red-400/40 px-3 py-2 text-xs hover:bg-red-500/10" on:click={load}>Retry</button>
    </div>
  {:else}
    <!-- #682: narrow viewports stack the folder tree above the list (capped
         and scrollable) instead of squeezing both beside the app sidebar;
         side-by-side returns at lg, where there is room for it. -->
    <div
      class="grid flex-1 grid-cols-1 grid-rows-[auto_minmax(0,1fr)] overflow-hidden rounded-xl border border-gray-800 bg-gray-900/95 lg:grid-cols-[16rem_1fr] lg:grid-rows-1"
    >
      <div
        class="max-h-52 min-h-0 overflow-y-auto border-b border-gray-800 p-2 lg:max-h-none lg:border-b-0 lg:border-r"
        role="tree"
        aria-label="Folders"
      >
        <FolderTreeNode node={root} current={currentFolder} {expanded} onSelect={navigate} onToggle={toggle} />
      </div>

      <section class="flex min-h-0 min-w-0 flex-col">
        <!-- #682: columns appear as width allows — Name (+count) first, then
             Resources at md, then Owner/Modified at xl (the old fixed
             5-column template clipped between the sidebar and ~1280px).
             Below sm the single column puts actions on their own row. -->
        <div
          class="grid grid-cols-[minmax(0,1fr)] items-center gap-x-4 gap-y-1 border-b border-gray-800 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-500 sm:grid-cols-[minmax(0,1fr)_auto] sm:px-4 md:grid-cols-[minmax(0,1fr)_6.5rem_auto] xl:grid-cols-[minmax(0,1fr)_8rem_7rem_6.5rem_15rem]"
        >
          <div>Name</div>
          <div class="hidden xl:block">Owner</div>
          <div class="hidden xl:block">Modified</div>
          <div class="hidden md:block">Resources</div>
          <div class="hidden text-right normal-case tracking-normal sm:block">{current.folders.length} folders · {current.labs.length} labs</div>
        </div>

        <ul class="flex-1 divide-y divide-gray-800/70 overflow-y-auto" role="listbox" aria-label="Contents of {current.name}">
          {#each current.folders as folder (folder.path)}
            <li
              role="option"
              aria-selected={selected === folder.path}
              tabindex="0"
              class="group grid cursor-default grid-cols-[minmax(0,1fr)] items-center gap-x-4 gap-y-1 px-3 py-2 text-sm sm:grid-cols-[minmax(0,1fr)_auto] sm:px-4 md:grid-cols-[minmax(0,1fr)_6.5rem_auto] xl:grid-cols-[minmax(0,1fr)_8rem_7rem_6.5rem_15rem] {selected ===
              folder.path
                ? 'bg-blue-500/15'
                : 'hover:bg-gray-800/60'}"
              on:click={() => (selected = folder.path)}
              on:dblclick={() => navigate(folder.path)}
              on:keydown={(event) => event.key === 'Enter' && navigate(folder.path)}
            >
              <div class="flex min-w-0 items-center gap-3">
                <Folder size={18} class="shrink-0 fill-amber-400/20 text-amber-400" />
                <span class="whitespace-normal break-words text-gray-100">{folder.name}</span>
                {#if folder.running > 0}<RunningDot count={folder.running} />{/if}
                <span class="text-[10px] text-gray-600">{countLabs(folder)} labs</span>
                {#if folder.path === '/Shared'}
                  <span class="rounded border border-blue-500/40 px-1.5 py-0.5 text-[9px] uppercase tracking-wider text-blue-300">Shared space</span>
                {/if}
              </div>
              <div class="hidden items-center gap-1.5 truncate text-gray-400 xl:flex">
                {#if folder.owner === SHARED_OWNER}<Users size={13} class="text-blue-300" />{:else if folder.owner === SYSTEM_OWNER}<Shield size={13} />{/if}
                {ownerLabel(folder.owner)}
              </div>
              <div class="hidden whitespace-normal break-words text-gray-500 xl:block">{fmtStamp(folder)}</div>
              <div class="hidden text-gray-600 md:block" aria-hidden="true">—</div>
              <!-- #682: actions stay visible below xl — hover-reveal alone is
                   unreachable on touch/narrow layouts. -->
              <div class="flex justify-end gap-1 opacity-100 transition xl:opacity-0 xl:group-hover:opacity-100 xl:group-focus-within:opacity-100">
                <button class="rounded px-2 py-1 text-xs text-gray-300 hover:bg-gray-700" on:click|stopPropagation={() => navigate(folder.path)}>Open</button>
                <button class="rounded px-2 py-1 text-xs text-gray-300 hover:bg-gray-700 disabled:opacity-30" disabled={!canChangeFolder(folder.path, $authStore.user)} on:click|stopPropagation={() => renameFolder(folder)}>Rename</button>
                <button class="rounded px-2 py-1 text-xs text-red-300 hover:bg-red-500/10 disabled:opacity-30" disabled={!canChangeFolder(folder.path, $authStore.user)} on:click|stopPropagation={() => deleteFolder(folder)}>Delete</button>
              </div>
            </li>
          {/each}

          {#each current.labs as lab (lab.path)}
            <li
              role="option"
              aria-selected={selected === lab.path}
              tabindex="0"
              data-testid={`lab-row-${lab.file}`}
              class="group grid cursor-default grid-cols-[minmax(0,1fr)] items-center gap-x-4 gap-y-1 px-3 py-2 text-sm sm:grid-cols-[minmax(0,1fr)_auto] sm:px-4 md:grid-cols-[minmax(0,1fr)_6.5rem_auto] xl:grid-cols-[minmax(0,1fr)_8rem_7rem_6.5rem_15rem] {selected ===
              lab.path
                ? 'bg-blue-500/15'
                : 'hover:bg-gray-800/60'}"
              on:click={() => (selected = lab.path)}
              on:dblclick={() => openLab(lab)}
              on:keydown={(event) => event.key === 'Enter' && openLab(lab)}
            >
              <div class="flex min-w-0 items-center gap-3">
                <FileText size={18} class="shrink-0 text-sky-400" />
                <span class="whitespace-normal break-words text-gray-100">{labDisplayName(lab)}</span>
                {#if (lab.nodes_running ?? 0) > 0}
                  <span
                    class="rounded border border-emerald-500/40 bg-emerald-500/10 px-1.5 py-0.5 text-[9px] uppercase tracking-wider text-emerald-300"
                    title="{lab.nodes_running} nodes running in this lab"
                    data-testid="lab-running-count"
                  >
                    {lab.nodes_running} running
                  </span>
                {/if}
              </div>
              <div class="hidden truncate text-gray-400 xl:block">{ownerLabel(lab.owner)}</div>
              <div class="hidden whitespace-normal break-words text-gray-500 xl:block">{fmtStamp(lab)}</div>
              <!-- #479 — stacked vertically to keep the column narrow; the
                   name column takes the freed horizontal space. -->
              <div class="hidden min-w-0 flex-col gap-1 text-[11px] leading-tight text-gray-400 md:flex" data-testid="lab-resources">
                {#if (lab.nodes_running ?? 0) > 0 && lab.resources}
                  <span
                    class="inline-flex items-center gap-1.5"
                    title="CPU summed over the lab's running nodes (per-process %, can exceed 100% per node)"
                  >
                    <Cpu size={12} class="shrink-0 text-sky-300" />
                    {fmtCpuSum(lab.resources.cpu_usage)}
                  </span>
                  <span class="inline-flex items-center gap-1.5" title="Memory summed over the lab's running nodes (last-polled RSS)">
                    <MemoryStick size={12} class="shrink-0 text-violet-300" />
                    {fmtGb(lab.resources.ram_usage)}
                  </span>
                  <span class="inline-flex items-center gap-1.5" title="Disk summed over the lab's nodes (work dir, recordings, snippet runs)">
                    <HardDrive size={12} class="shrink-0 text-amber-300" />
                    {formatDiskBytes(lab.resources.disk_usage)}
                  </span>
                {:else}
                  <span class="text-gray-600">—</span>
                {/if}
              </div>
              <div class="flex justify-end gap-1 opacity-100 transition xl:opacity-0 xl:group-hover:opacity-100 xl:group-focus-within:opacity-100">
                <button class="rounded px-2 py-1 text-xs text-gray-300 hover:bg-gray-700" on:click|stopPropagation={() => openLab(lab)}>Open</button>
                <button
                  class="inline-flex items-center gap-1 rounded px-2 py-1 text-xs text-gray-300 hover:bg-gray-700 disabled:opacity-30"
                  disabled={busy || bundleExporting !== null}
                  data-testid={`lab-export-bundle-${lab.file}`}
                  on:click|stopPropagation={() => exportBundle(lab)}><Download size={12} /> {bundleExporting === lab.path ? 'Exporting…' : 'Export'}</button>
                <button class="rounded px-2 py-1 text-xs text-gray-300 hover:bg-gray-700 disabled:opacity-30" disabled={busy} on:click|stopPropagation={() => openMovePicker(lab)}>Move…</button>
                <button class="rounded px-2 py-1 text-xs text-red-300 hover:bg-red-500/10" on:click|stopPropagation={() => deleteLab(lab)}>Delete</button>
              </div>
            </li>
          {/each}

          {#if current.folders.length === 0 && current.labs.length === 0}
            <li class="px-4 py-10 text-center text-sm text-gray-500">
              {currentFolder === RUNNING_FOLDER ? 'No labs are running.' : 'This folder is empty.'}
            </li>
          {/if}
        </ul>
      </section>
    </div>
  {/if}

  {#if labDeleteConfirm}
    <DeleteConfirmDialog
      title={`Delete lab "${labDeleteConfirm.file}"?`}
      message="The lab file and all of its nodes' disks and data will be deleted immediately and may not be recoverable."
      confirmLabel="Delete lab"
      busy={busy}
      testId="lab-delete-confirm"
      on:confirm={confirmDeleteLab}
      on:cancel={() => (labDeleteConfirm = null)}
    />
  {/if}

  {#if bundleImportResult}
    <div class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
      <div class="w-full max-w-lg rounded-2xl border border-gray-700 bg-gray-900 p-5" data-testid="bundle-import-summary">
        <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Lab bundle imported</div>
        <h2 class="mt-2 text-lg font-semibold text-gray-100">{bundleImportResult.lab.name}</h2>
        <p class="mt-1 text-xs text-gray-400">
          Restored {bundleImportResult.artifact_count} configuration artifact{bundleImportResult.artifact_count === 1 ? '' : 's'}.
          Live guest disks and running state are never imported.
        </p>
        {#if bundleImportResult.node_mapping.length > 0}
          <ul class="mt-4 max-h-72 space-y-3 overflow-y-auto text-sm">
            {#each bundleImportResult.node_mapping as mapping (mapping.node_id)}
              <li class="rounded-lg border border-gray-800 bg-gray-950/60 p-3">
                <div class="flex items-center justify-between gap-2">
                  <span class="font-medium text-gray-200">{mapping.node_name || `Node ${mapping.node_id}`}</span>
                  <span class="text-[10px] uppercase tracking-wider {mapping.warnings.length ? 'text-amber-300' : 'text-emerald-300'}">
                    {mapping.artifacts.length} artifact{mapping.artifacts.length === 1 ? '' : 's'}
                  </span>
                </div>
                <div class="mt-1 text-xs text-gray-500">
                  {mapping.artifacts.map((artifact) => `${artifact.kind} (${artifact.name})`).join(', ')}
                </div>
                {#each mapping.warnings as warning}
                  <div class="mt-1.5 text-xs text-amber-300">{describeBundleWarning(warning)}</div>
                {/each}
              </li>
            {/each}
          </ul>
        {:else}
          <p class="mt-4 text-xs text-gray-500">The lab had no saved configuration artifacts to restore.</p>
        {/if}
        <div class="mt-5 flex justify-end gap-2">
          <button
            class="rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
            on:click={() => (bundleImportResult = null)}>Close</button
          >
          <button
            class="rounded-md border border-blue-500 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-blue-200 transition hover:bg-blue-500/10"
            on:click={() => { const target = bundleImportResult!.lab.path; bundleImportResult = null; goto(`/labs${target}`); }}>Open lab</button
          >
        </div>
      </div>
    </div>
  {/if}

  {#if movePicker}
    <div class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
      <div class="w-full max-w-md rounded-2xl border border-gray-700 bg-gray-900 p-5">
        <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Move lab</div>
        <h2 class="mt-2 text-lg font-semibold text-gray-100">{movePicker.lab.file}</h2>
        <label for="move-destination" class="mt-4 block text-[10px] uppercase tracking-[0.05em] text-gray-500">
          Target folder
        </label>
        <select
          id="move-destination"
          bind:value={moveDestination}
          class="mt-2 w-full rounded-md border border-gray-700 bg-gray-800 px-3 py-2 text-sm text-gray-100"
        >
          {#each movePicker.options as option}
            <option value={option}>{option}</option>
          {/each}
        </select>
        <div class="mt-5 flex justify-end gap-2">
          <button
            class="rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
            on:click={cancelMove}>Cancel</button
          >
          <button
            class="rounded-md border border-blue-500 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-blue-200 transition hover:bg-blue-500/10 disabled:opacity-40"
            disabled={busy || !moveDestination}
            on:click={confirmMove}>Move</button
          >
        </div>
      </div>
    </div>
  {/if}
</div>
