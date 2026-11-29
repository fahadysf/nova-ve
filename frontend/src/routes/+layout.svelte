<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<script>
  import '../app.css';
  import { onMount } from 'svelte';
  import { browser } from '$app/environment';
  import { authStore, checkAuth } from '$lib/stores/auth';
  import ToastStack from '$lib/components/ToastStack.svelte';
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
</script>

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
