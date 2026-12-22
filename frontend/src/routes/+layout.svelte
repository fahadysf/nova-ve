<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script>
  import '../app.css';
  import { onMount } from 'svelte';
  import { browser } from '$app/environment';
  import { page } from '$app/stores';
  import { titleForPath } from '$lib/components/shell/pageTitle';
  import { authStore, checkAuth } from '$lib/stores/auth';
  import ToastStack from '$lib/components/ToastStack.svelte';
  import CaptureStatusBar from '$lib/components/CaptureStatusBar.svelte';
  import { appearance, applyThemeToDocument, APPEARANCE_STORAGE_KEY } from '$lib/stores/appearance';

  onMount(() => {
    checkAuth();
    // #421: follow appearance changes made in another tab.
    /** @param {StorageEvent} event */
    const onStorage = (event) => {
      if (event.key === APPEARANCE_STORAGE_KEY) appearance.reload();
    };
    window.addEventListener('storage', onStorage);
    return () => window.removeEventListener('storage', onStorage);
  });

  // #421: the boot script in app.html applies the saved theme and accent
  // before the first paint; this keeps <html data-theme> and the accent
  // variables in step with activation and with the live preview in
  // Appearance settings.
  $: if (browser) applyThemeToDocument(document, $appearance.effectiveTheme);

  // #774: name every route in the tab and for the route announcer. The lab
  // editor (null here) names itself after the open lab.
  $: documentTitle = titleForPath($page.url.pathname);
</script>

<svelte:head>
  {#if documentTitle}
    <title>{documentTitle}</title>
  {/if}
</svelte:head>

<div class="h-screen w-screen flex flex-col">
  {#if $authStore.loading}
    <div class="flex-1 flex items-center justify-center">
      <div class="text-xl">Loading...</div>
    </div>
  {:else}
    <slot />
  {/if}
</div>

<ToastStack />

<!-- #436 F6: the packet-capture session outlives the port popover; its
     progress/Cancel control is rendered here so canvas clicks, Zen mode
     and popover close cannot discard a running capture. -->
<CaptureStatusBar />

