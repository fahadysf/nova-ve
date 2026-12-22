<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  App shell (#260): compact top bar + left navigation shared by every
  non-editor view. The lab editor stays chrome-less and fullscreen.

  Narrow viewports (#775): below the `md` breakpoint the navigation is a
  drawer behind the top bar's menu button, so page content gets the full
  width. From `md` up the sidebar is the fixed column it always was.
-->
<script lang="ts">
  import { onMount, tick } from 'svelte';
  import { goto } from '$app/navigation';
  import { LogOut, Menu, X } from 'lucide-svelte';
  import { authStore, logout } from '$lib/stores/auth';
  import BrandMark from '$lib/components/BrandMark.svelte';
  import ThemeToggle from '$lib/components/ThemeToggle.svelte';
  import { DESKTOP_MIN_WIDTH_PX, NAV_SECTIONS, isNavActive } from './nav';

  /** Current route pathname (drives the active-nav state). */
  export let pathname = '/';

  $: sections = NAV_SECTIONS.filter(
    (section) => !section.adminOnly || $authStore.user?.role === 'admin'
  );
  $: userLabel = $authStore.user?.name || $authStore.user?.username || '';

  async function handleLogout() {
    await logout();
    goto('/login');
  }

  // #775: narrow-viewport navigation drawer. Only ever open below `md`.
  const DESKTOP_QUERY = `(min-width: ${DESKTOP_MIN_WIDTH_PX}px)`;
  let navOpen = false;
  let menuButton: HTMLButtonElement | undefined;
  let closeButton: HTMLButtonElement | undefined;

  async function openNav() {
    navOpen = true;
    await tick();
    closeButton?.focus();
  }

  async function closeNav(restoreFocus: boolean) {
    if (!navOpen) return;
    navOpen = false;
    if (!restoreFocus) return;
    // The menu button sits in the content column, which stays inert (and so
    // unfocusable) until Svelte applies the close; focus after that update.
    await tick();
    menuButton?.focus();
  }

  function handleKeydown(event: KeyboardEvent) {
    if (navOpen && event.key === 'Escape') {
      event.preventDefault();
      closeNav(true);
    }
  }

  // Following a nav link closes the drawer (see the links' on:click). A link
  // to the current page does not navigate, so focus goes back to the menu
  // button; otherwise the new page takes it. Back/forward closes it too.
  $: pathname, (navOpen = false);

  onMount(() => {
    if (typeof window.matchMedia !== 'function') return;
    // Widening past the breakpoint turns the drawer back into the sidebar;
    // drop the open state so the content column is never left inert.
    const query = window.matchMedia(DESKTOP_QUERY);
    const onChange = (event: MediaQueryListEvent) => {
      if (event.matches) navOpen = false;
    };
    query.addEventListener('change', onChange);
    return () => query.removeEventListener('change', onChange);
  });
</script>

<svelte:window on:keydown={handleKeydown} />

<div class="relative flex h-full min-h-0 flex-1 bg-gray-900 text-gray-200">
  {#if navOpen}
    <!-- #775: drawer backdrop (narrow viewports only); a click closes it. -->
    <div
      class="fixed inset-0 z-30 bg-black/50 md:hidden"
      aria-hidden="true"
      data-testid="app-nav-backdrop"
      on:click={() => closeNav(true)}
    ></div>
  {/if}

  <!-- Left navigation (#260): brand block on top, then grouped sections.
       Below `md` it is hidden until the menu button opens it as a drawer. -->
  <nav
    id="app-nav"
    class={`${
      navOpen ? 'fixed inset-y-0 left-0 z-40 flex w-64 max-w-[85vw] bg-gray-900 shadow-2xl' : 'hidden'
    } shrink-0 flex-col border-r border-gray-800 md:static md:z-auto md:flex md:w-52 md:max-w-none md:bg-gray-900/95 md:shadow-none`}
    aria-label="Primary"
    data-testid="app-nav"
    data-open={navOpen ? 'true' : 'false'}
  >
    <!-- Brand sits at the top of the sidebar; the top bar stays utility-only. -->
    <div class="flex h-12 shrink-0 items-center gap-2.5 border-b border-gray-800 px-4" data-testid="app-brand">
      <div class="flex h-7 w-7 items-center justify-center rounded-lg border border-gray-700 bg-gray-950/90">
        <BrandMark size={15} />
      </div>
      <div class="min-w-0 flex-1 leading-tight">
        <div class="text-sm font-semibold tracking-tight text-gray-100">nova-ve</div>
        <div class="truncate text-[9px] uppercase tracking-[0.08em] text-gray-600">canvas lab platform</div>
      </div>
      <button
        bind:this={closeButton}
        type="button"
        class="-mr-1.5 inline-flex h-8 w-8 items-center justify-center rounded-lg text-gray-400 transition hover:bg-gray-800/70 hover:text-gray-100 md:hidden"
        aria-label="Close navigation"
        data-testid="app-nav-close"
        on:click={() => closeNav(true)}
      >
        <X class="h-4 w-4" aria-hidden="true" />
      </button>
    </div>

    <div class="flex-1 overflow-y-auto">
      {#each sections as section (section.title ?? 'root')}
        <div class="mt-4 px-4 pb-1">
          {#if section.title}
            <div class="px-2 text-[10px] uppercase tracking-[0.08em] text-gray-600">
              {section.title}
            </div>
          {/if}
          <ul class="mt-1 space-y-0.5">
            {#each section.items as item (item.href)}
              {@const active = isNavActive(pathname, item.href)}
              <li>
                <a
                  href={item.href}
                  class={`group flex items-center gap-2.5 rounded-lg px-3 py-2 text-[13px] transition ${
                    active
                      ? 'bg-blue-500/15 text-blue-100'
                      : 'text-gray-400 hover:bg-gray-800/70 hover:text-gray-100'
                  }`}
                  aria-current={active ? 'page' : undefined}
                  data-testid={`nav-${item.label.toLowerCase().replace(/[^a-z]+/g, '-')}`}
                  on:click={() => closeNav(item.href === pathname)}
                >
                  <svelte:component this={item.icon} class={`h-4 w-4 shrink-0 ${active ? 'text-blue-300' : ''}`} />
                  <span class="flex-1 truncate">{item.label}</span>
                </a>
              </li>
            {/each}
          </ul>
        </div>
      {/each}
    </div>

    <!-- Quick appearance toggle (#430): bottom-left of the main menu, one
         click to flip Dark/Light without a trip to profile settings. -->
    <div
      class="flex h-12 shrink-0 items-center justify-between gap-2 border-t border-gray-800 px-4"
      data-testid="app-nav-footer"
    >
      <span class="text-[10px] uppercase tracking-[0.08em] text-gray-600">Theme</span>
      <ThemeToggle />
    </div>
  </nav>

  <!-- While the drawer is open the page behind it takes no focus or clicks. -->
  <div class="flex min-w-0 flex-1 flex-col" inert={navOpen || undefined} data-testid="app-content">
    <!-- Compact utility top bar (#260): brand lives in the sidebar; below
         `md` the bar also carries the menu button and a compact brand. -->
    <header
      class="flex h-12 shrink-0 items-center justify-end gap-3 border-b border-gray-800 bg-gray-900/95 px-4"
      data-testid="app-topbar"
    >
      <div class="mr-auto flex shrink-0 items-center gap-2 md:hidden">
        <button
          bind:this={menuButton}
          type="button"
          class="-ml-1.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-gray-300 transition hover:bg-gray-800/70 hover:text-gray-100"
          aria-label="Open navigation"
          aria-controls="app-nav"
          aria-expanded={navOpen}
          data-testid="app-nav-toggle"
          on:click={openNav}
        >
          <Menu class="h-5 w-5" aria-hidden="true" />
        </button>
        <span class="shrink-0"><BrandMark size={15} /></span>
        <span class="shrink-0 text-sm font-semibold tracking-tight text-gray-100">nova-ve</span>
      </div>
      {#if $authStore.user?.role}
        <span class="shrink-0 rounded-full border border-gray-700 px-2 py-px text-[9px] uppercase tracking-[0.08em] text-gray-400">
          {$authStore.user.role}
        </span>
      {/if}
      <a
        href="/profile"
        class="min-w-0 max-w-[7rem] truncate text-[13px] text-gray-400 transition hover:text-gray-100 sm:max-w-none"
        title="Open profile"
        data-testid="app-profile-link"
      >{userLabel}</a>
      <button
        class="inline-flex shrink-0 items-center gap-1.5 rounded-lg px-2 py-1.5 text-[12px] text-gray-400 transition hover:bg-gray-800/70 hover:text-red-300"
        on:click={handleLogout}
        aria-label="Sign out"
        title="Sign out"
        data-testid="app-logout"
      >
        <LogOut class="h-3.5 w-3.5" aria-hidden="true" />
        <!-- Icon-only below `sm` (#775) so the narrow top bar keeps the brand. -->
        <span class="hidden sm:inline">Sign out</span>
      </button>
    </header>

    <main class="min-h-0 flex-1 overflow-y-auto">
      <slot />
    </main>
  </div>
</div>
