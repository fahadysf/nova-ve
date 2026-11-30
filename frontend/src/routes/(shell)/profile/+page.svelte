<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Self-service profile (#261): every signed-in user may edit their own
  email, display name, password, and console preference. Role/quotas/
  tenancy are admin-managed (the backend PATCH guard rejects them here).

  The page is three sub-tabs (#470), each independent of the profile load:
  User Profile, Appearance (#421) and MCP (#438). Every panel stays mounted
  and only the selected one is shown, so switching tabs keeps unsaved
  edits, an open token form and an undismissed one-time secret.
-->
<script lang="ts">
  import { onMount } from 'svelte';
  import PageHeader from '$lib/components/shell/PageHeader.svelte';
  import ApiTokens from '$lib/components/profile/ApiTokens.svelte';
  import LabApprovals from '$lib/components/profile/LabApprovals.svelte';
  import AppearanceSettings from '$lib/components/profile/AppearanceSettings.svelte';
  import { apiRequest } from '$lib/api';
  import { authStore } from '$lib/stores/session';
  import { toastStore } from '$lib/stores/toasts';

  type ProfileTab = 'profile' | 'appearance' | 'mcp';

  /** Left to right. `issue` is the one the header chip links to. */
  const TABS: ReadonlyArray<{ key: ProfileTab; label: string; issue: number }> = [
    { key: 'profile', label: 'User Profile', issue: 261 },
    { key: 'appearance', label: 'Appearance', issue: 421 },
    { key: 'mcp', label: 'MCP', issue: 438 }
  ];

  let tab: ProfileTab = 'profile';
  let tabList: HTMLDivElement | null = null;

  let email = '';
  let name = '';
  let password = '';
  let html5 = true;
  let saving = false;
  let loaded = false;

  /** Arrow keys move from the focused tab and take focus along; Home and End jump to the ends. */
  function moveTab(event: KeyboardEvent, from: ProfileTab) {
    const index = TABS.findIndex((option) => option.key === from);
    let next = index;
    if (event.key === 'ArrowRight') next = (index + 1) % TABS.length;
    else if (event.key === 'ArrowLeft') next = (index - 1 + TABS.length) % TABS.length;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = TABS.length - 1;
    else return;
    event.preventDefault();
    tab = TABS[next].key;
    tabList?.querySelector<HTMLElement>(`[data-testid="profile-tab-${tab}"]`)?.focus();
  }

  onMount(async () => {
    const username = $authStore.user?.username;
    if (!username) return;
    try {
      const data = await apiRequest<typeof $authStore.user>(`/users/${encodeURIComponent(username)}`);
      const me = data.data;
      email = me?.email ?? '';
      name = me?.name ?? '';
      html5 = me?.html5 !== false;
      loaded = true;
    } catch {
      /* toasted */
    }
  });

  async function save() {
    const username = $authStore.user?.username;
    if (!username) return;
    saving = true;
    try {
      const payload: Record<string, unknown> = { email: email.trim(), name: name.trim(), html5 };
      if (password) payload.password = password;
      await apiRequest(`/users/${encodeURIComponent(username)}`, {
        method: 'PATCH',
        body: payload
      });
      authStore.setUser({
        ...$authStore.user!,
        email: email.trim(),
        name: name.trim(),
        html5
      });
      password = '';
      toastStore.push('Profile updated.', 'success');
    } catch {
      /* toasted */
    } finally {
      saving = false;
    }
  }
</script>

<div class="p-6">
  <div class="space-y-6">
    <PageHeader issue={TABS.find((option) => option.key === tab)?.issue ?? null}>
      <span slot="kicker" class="text-[10px] uppercase tracking-[0.05em] text-gray-500">
        Account
      </span>
      <span slot="title">Profile</span>
    </PageHeader>

    <div class="flex gap-1" role="tablist" aria-label="Profile sections" bind:this={tabList}>
      {#each TABS as option (option.key)}
        <button
          type="button"
          role="tab"
          id="profile-tab-{option.key}"
          aria-selected={tab === option.key}
          aria-controls="profile-panel-{option.key}"
          tabindex={tab === option.key ? 0 : -1}
          class={`rounded-lg px-3 py-1.5 text-[12px] transition ${
            tab === option.key
              ? 'border border-blue-500/50 bg-blue-500/10 text-blue-200'
              : 'border border-transparent text-gray-500 hover:bg-gray-800/60 hover:text-gray-300'
          }`}
          on:click={() => (tab = option.key)}
          on:keydown={(event) => moveTab(event, option.key)}
          data-testid="profile-tab-{option.key}"
        >{option.label}</button>
      {/each}
    </div>

    <div
      id="profile-panel-profile"
      role="tabpanel"
      aria-labelledby="profile-tab-profile"
      hidden={tab !== 'profile'}
      data-testid="profile-panel-profile"
    >
      {#if loaded}
        <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
          <form class="rounded-2xl border border-gray-800 bg-gray-900/95 p-5" on:submit|preventDefault={save}>
            <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Editable</div>
            <div class="mt-3 space-y-3">
              <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500">
                Full name
                <input
                  class="mt-1 w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 text-sm text-gray-100 focus:border-blue-500 focus:outline-none"
                  bind:value={name}
                  data-testid="profile-name"
                />
              </label>
              <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500">
                Email
                <input
                  type="email"
                  class="mt-1 w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 text-sm text-gray-100 focus:border-blue-500 focus:outline-none"
                  bind:value={email}
                  data-testid="profile-email"
                />
              </label>
              <label class="block text-[11px] uppercase tracking-[0.05em] text-gray-500">
                New password (blank = unchanged)
                <input
                  type="password"
                  class="mt-1 w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 text-sm text-gray-100 focus:border-blue-500 focus:outline-none"
                  bind:value={password}
                  data-testid="profile-password"
                />
              </label>
              <label class="flex items-center gap-2 text-[12px] text-gray-400">
                <input type="checkbox" bind:checked={html5} class="h-4 w-4 rounded border-gray-700 bg-gray-950" />
                HTML5 console
              </label>
            </div>
            <div class="mt-4 flex justify-end">
              <button
                type="submit"
                disabled={saving}
                class="rounded-lg bg-[var(--primary-action)] px-4 py-2 text-[12px] font-medium text-white transition hover:bg-[var(--primary-action-hover)] disabled:opacity-50"
                data-testid="profile-save"
              >
                {saving ? 'Saving…' : 'Save profile'}
              </button>
            </div>
          </form>

          <div class="rounded-2xl border border-gray-800 bg-gray-900/95 p-5" data-testid="profile-info">
            <div class="text-[10px] uppercase tracking-[0.05em] text-gray-500">Managed by administrators</div>
            <dl class="mt-3 space-y-2 text-sm">
              <div class="flex items-center justify-between">
                <dt class="text-gray-500">Username</dt>
                <dd class="font-mono text-[12px] text-gray-300">{$authStore.user?.username}</dd>
              </div>
              <div class="flex items-center justify-between">
                <dt class="text-gray-500">Role</dt>
                <dd class="font-mono text-[12px] text-gray-300">{$authStore.user?.role}</dd>
              </div>
              <div class="flex items-center justify-between">
                <dt class="text-gray-500">Tenant (pod)</dt>
                <dd class="font-mono text-[12px] text-gray-300">{$authStore.user?.pod ?? 0}</dd>
              </div>
              <div class="flex items-center justify-between">
                <dt class="text-gray-500">Lab root</dt>
                <dd class="font-mono text-[12px] text-gray-300">{$authStore.user?.folder || '/'}</dd>
              </div>
              <div class="flex items-center justify-between">
                <dt class="text-gray-500">CPU quota</dt>
                <dd class="font-mono text-[12px] text-gray-300">
                  {($authStore.user?.cpu ?? -1) < 0 ? 'unlimited' : $authStore.user?.cpu}
                </dd>
              </div>
              <div class="flex items-center justify-between">
                <dt class="text-gray-500">RAM quota</dt>
                <dd class="font-mono text-[12px] text-gray-300">
                  {($authStore.user?.ram ?? -1) < 0 ? 'unlimited' : `${$authStore.user?.ram} MB`}
                </dd>
              </div>
            </dl>
            <p class="mt-4 text-[11px] text-gray-600">
              Quota and tenancy changes are applied by an administrator from the Users view.
            </p>
          </div>
        </div>
      {:else}
        <div class="rounded-2xl border border-gray-800 bg-gray-900/95 px-5 py-10 text-center text-sm text-gray-500">
          Loading profile…
        </div>
      {/if}
    </div>

    <!-- #421: per-browser appearance themes; independent of the profile load. -->
    <div
      id="profile-panel-appearance"
      role="tabpanel"
      aria-labelledby="profile-tab-appearance"
      hidden={tab !== 'appearance'}
      data-testid="profile-panel-appearance"
    >
      <AppearanceSettings />
    </div>

    <!-- #438: personal access tokens for the MCP endpoint and the approvals
         their requests wait for; both load on their own. -->
    <div
      id="profile-panel-mcp"
      role="tabpanel"
      aria-labelledby="profile-tab-mcp"
      hidden={tab !== 'mcp'}
      class="space-y-6"
      data-testid="profile-panel-mcp"
    >
      <ApiTokens />
      <LabApprovals />
    </div>
  </div>
</div>
