<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Icon library (#422). Every signed-in user can browse and preview; only
  administrators upload, and templates reference icons by filename through
  their Edit dialog. Previews always load as <img> sources from the
  authenticated icon endpoint — icon bytes are never inlined into the
  document. The built-in library (#431) is bundled artwork and renders
  inline so it follows the theme.
-->
<script lang="ts">
  import { onMount } from 'svelte';
  import { ImageOff, RefreshCw, Upload } from 'lucide-svelte';
  import PageHeader from '$lib/components/shell/PageHeader.svelte';
  import BuiltInIconLibrary from '$lib/components/manage/BuiltInIconLibrary.svelte';
  import { describeIconKind, iconAssetUrl, iconUploadProblem, loadLibraryIcons, uploadLibraryIcon } from '$lib/services/libraryIcons';
  import { authStore } from '$lib/stores/auth';
  import { toastStore } from '$lib/stores/toasts';
  import type { LibraryIcon, LibraryIconsResponse } from '$lib/types';

  let icons: LibraryIcon[] = [];
  let categories: LibraryIconsResponse['categories'] = [];
  let limits: LibraryIconsResponse['limits'] | null = null;
  let loading = false;
  let loadError = '';
  let search = '';
  let uploadError = '';
  let uploading = false;
  let failedPreviews = new Set<string>();
  let fileInput: HTMLInputElement;
  let refreshGeneration = 0;

  // Browsing is open to every signed-in user; the upload endpoint is not.
  $: canUpload = $authStore.user?.role === 'admin';
  $: visibleIcons = filteredIcons(icons, search);
  $: limitsLine = limits
    ? `${limits.formats.map(describeIconKind).join(' or ')}, up to ${limits.max_bytes >= 1024 ? `${Math.round(limits.max_bytes / 1024)} KiB` : `${limits.max_bytes} bytes`}, ${limits.max_dimension}×${limits.max_dimension} px`
    : '';

  async function refresh() {
    const generation = ++refreshGeneration;
    loading = true;
    loadError = '';
    try {
      const data = await loadLibraryIcons();
      if (generation !== refreshGeneration) return;
      icons = data?.icons ?? [];
      categories = data?.categories ?? [];
      limits = data?.limits ?? null;
    } catch (error) {
      if (generation !== refreshGeneration) return;
      loadError = error instanceof Error ? error.message : 'Unable to load the icon library.';
    } finally {
      if (generation === refreshGeneration) loading = false;
    }
  }

  function filteredIcons(list: LibraryIcon[], query: string): LibraryIcon[] {
    const needle = query.trim().toLowerCase();
    if (!needle) return list;
    return list.filter((icon) => icon.filename.toLowerCase().includes(needle));
  }

  function formatSize(bytes: number): string {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  }

  function formatDimensions(icon: LibraryIcon): string {
    return icon.width && icon.height ? `${icon.width}×${icon.height}` : '—';
  }

  function onFileChange(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    void handleFiles(input.files);
    // Reset so picking the same file again still fires a change event.
    input.value = '';
  }

  function onDrop(event: DragEvent) {
    void handleFiles(event.dataTransfer?.files ?? null);
  }

  async function handleFiles(files: FileList | null) {
    const file = files?.[0];
    if (!file || uploading || !canUpload) return;

    const problem = iconUploadProblem(file, limits);
    if (problem) {
      uploadError = problem;
      return;
    }

    uploading = true;
    uploadError = '';
    try {
      await uploadLibraryIcon(file);
      toastStore.push(`Icon ${file.name} uploaded.`, 'success');
    } catch (error) {
      uploadError = error instanceof Error ? error.message : 'Unable to upload the icon.';
      return;
    } finally {
      uploading = false;
    }
    await refresh();
  }

  function markPreviewFailed(filename: string) {
    failedPreviews = new Set([...failedPreviews, filename]);
  }

  onMount(() => {
    void refresh();
  });
</script>

<div class="p-6">
  <div class="space-y-6">
    <PageHeader issue={422}>
      <span slot="kicker" class="text-[10px] uppercase tracking-[0.05em] text-gray-500">
        Library
      </span>
      <span slot="title">Icons</span>
      <span slot="actions" class="flex flex-wrap gap-2">
        {#if canUpload}
          <input
            type="file"
            accept=".png,.svg,image/png,image/svg+xml"
            class="hidden"
            tabindex="-1"
            aria-hidden="true"
            bind:this={fileInput}
            on:change={onFileChange}
            data-testid="icon-file-input"
          />
          <button
            class="inline-flex items-center gap-1.5 rounded-md bg-blue-600 px-3 py-2 text-[10px] font-medium uppercase tracking-[0.05em] text-white transition hover:bg-blue-500 disabled:cursor-not-allowed disabled:opacity-60"
            on:click={() => fileInput?.click()}
            disabled={uploading}
            data-testid="icons-upload"
          >
            <Upload class="h-3 w-3" />
            {uploading ? 'Uploading…' : 'Upload icon'}
          </button>
        {/if}
        <button
          class="inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-3 py-2 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
          on:click={() => void refresh()}
          data-testid="icons-refresh"
        >
          <RefreshCw class="h-3 w-3" />
          Refresh
        </button>
      </span>
    </PageHeader>

    {#if uploadError}
      <p
        class="rounded-lg border border-red-800 bg-red-950/60 px-3 py-2 text-sm text-red-200"
        role="alert"
        data-testid="icon-upload-error"
      >{uploadError}</p>
    {/if}

    <div class="flex flex-wrap items-center justify-between gap-3">
      <input
        class="w-56 max-w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-1.5 text-[12px] text-gray-200 placeholder-gray-600 focus:border-blue-500 focus:outline-none"
        placeholder="Search icons…"
        bind:value={search}
        data-testid="icons-search"
      />
      <p class="text-[11px] text-gray-500" data-testid="icons-limits">{limitsLine}</p>
    </div>
    <p class="text-xs leading-relaxed text-gray-400" data-testid="icons-help">
      {#if canUpload}
        To use an icon, open a template under Library → Images &amp; Templates,
        click Edit, and choose it next to Icon category. Templates without an
        assigned icon keep their category default.
      {:else}
        An administrator assigns icons to templates; templates without an
        assigned icon keep their category default.
      {/if}
    </p>

    <!-- Drag-and-drop target for uploads (administrators), doubling as the list container. -->
    <div
      role="region"
      aria-label={canUpload ? 'Icon list — drop a PNG or SVG file here to upload it' : 'Icon list'}
      on:dragover|preventDefault
      on:drop|preventDefault={onDrop}
      data-testid="icons-panel"
    >
      {#if loadError}
        <div class="rounded-2xl border border-gray-800 bg-gray-900/95 px-5 py-6 text-center text-sm">
          <p class="text-red-300" role="alert" data-testid="icons-error">{loadError}</p>
          <button
            class="mt-3 inline-flex items-center gap-1.5 rounded-md border border-gray-700 px-3 py-1.5 text-[10px] uppercase tracking-[0.05em] text-gray-300 transition hover:border-blue-500 hover:text-white"
            on:click={() => void refresh()}
            data-testid="icons-retry"
          >
            <RefreshCw class="h-3 w-3" />
            Retry
          </button>
        </div>
      {:else if loading && icons.length === 0}
        <div class="rounded-2xl border border-gray-800 bg-gray-900/95 px-5 py-10 text-center text-sm text-gray-500" data-testid="icons-loading">
          Loading icons…
        </div>
      {:else if visibleIcons.length === 0}
        <div class="rounded-2xl border border-dashed border-gray-700 bg-gray-900/95 px-5 py-10 text-center text-sm text-gray-500" data-testid="icons-empty">
          {#if search}
            No icons match “{search}”.
          {:else if canUpload}
            No icons uploaded yet — choose <strong>Upload icon</strong> above, or drop a
            PNG or SVG file here, to add one.
          {:else}
            No icons uploaded yet.
          {/if}
        </div>
      {:else}
        <section class="overflow-hidden rounded-2xl border border-gray-800 bg-gray-900/95">
          <table class="w-full text-left text-sm">
            <thead>
              <tr class="border-b border-gray-800 text-[10px] uppercase tracking-[0.05em] text-gray-500">
                <th class="px-5 py-2.5">Preview</th>
                <th class="px-3 py-2.5">Filename</th>
                <th class="px-3 py-2.5">Kind</th>
                <th class="px-3 py-2.5">Dimensions</th>
                <th class="px-3 py-2.5">Size</th>
                <th class="px-5 py-2.5">Used by</th>
              </tr>
            </thead>
            <tbody>
              {#each visibleIcons as icon (icon.filename)}
                {@const failed = failedPreviews.has(icon.filename)}
                <tr class="border-b border-gray-800/60 align-top last:border-0 hover:bg-gray-800/40" data-testid={`icon-row-${icon.filename}`}>
                  <td class="px-5 py-3">
                    <div
                      class="flex h-10 w-10 items-center justify-center rounded-lg border border-gray-700 bg-gray-950 text-gray-600"
                      aria-hidden="true"
                      data-testid={`icon-preview-${icon.filename}`}
                    >
                      {#if failed}
                        <ImageOff class="h-4 w-4" />
                      {:else}
                        <img
                          src={iconAssetUrl(icon.filename)}
                          alt=""
                          class="h-8 w-8 object-contain"
                          loading="lazy"
                          on:error={() => markPreviewFailed(icon.filename)}
                        />
                      {/if}
                    </div>
                  </td>
                  <td class="px-3 py-3">
                    <div class="font-medium text-gray-100">{icon.filename}</div>
                    {#if failed}
                      <div class="mt-0.5 text-[11px] text-amber-300/90">Preview unavailable</div>
                    {/if}
                  </td>
                  <td class="px-3 py-3 text-[12px] text-gray-300">{describeIconKind(icon.media_type)}</td>
                  <td class="px-3 py-3 text-[12px] text-gray-300">{formatDimensions(icon)}</td>
                  <td class="px-3 py-3 text-[12px] text-gray-300">{formatSize(icon.size)}</td>
                  <td class="px-5 py-3">
                    {#if icon.used_by.length === 0}
                      <span class="text-[11px] text-gray-600">unreferenced</span>
                    {:else}
                      <div class="flex max-w-xs flex-wrap gap-1">
                        {#each icon.used_by as ref (`${ref.type}/${ref.key}`)}
                          <span
                            class="rounded-full border border-gray-700 px-1.5 py-px text-[10px] text-gray-400"
                            title={`template ${ref.key} (${ref.type})`}
                          >{ref.name}</span>
                        {/each}
                      </div>
                    {/if}
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </section>
      {/if}
    </div>

    <BuiltInIconLibrary {search} />

    <section class="rounded-2xl border border-gray-800 bg-gray-900/95 px-5 py-4" aria-labelledby="icon-categories-title" data-testid="icon-categories">
      <h2 id="icon-categories-title" class="text-[10px] uppercase tracking-[0.05em] text-gray-500">
        Category defaults
      </h2>
      <div class="mt-2 flex flex-wrap gap-1.5">
        {#each categories as category (category.icon_type)}
          <span
            class="inline-flex items-center gap-1.5 rounded-full border border-gray-700 px-2 py-0.5 text-[11px] text-gray-400"
            title={`templates in the ${category.icon_type} category use ${category.filename} unless they assign a custom icon`}
          >
            <span class="text-gray-300">{category.icon_type}</span>
            <span class="text-gray-600">→</span>
            <span class="font-mono text-[10px] text-gray-400">{category.filename}</span>
          </span>
        {/each}
        {#if categories.length === 0}
          <span class="text-[11px] text-gray-600">No category defaults reported.</span>
        {/if}
      </div>
    </section>
  </div>
</div>
