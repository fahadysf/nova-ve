<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Appearance settings (#421): the saved theme list, an always-on preview and
  the inline theme editor. Themes are a per-browser preference (localStorage,
  see stores/appearance) available to every signed-in user. The list is a
  radio group: the row itself activates on click / Enter / Space, arrows move
  between rows, and pointer users get an explicit "Use" button.
-->
<script lang="ts">
  import { get } from 'svelte/store';
  import { browser } from '$app/environment';
  import { Check } from 'lucide-svelte';
  import DeleteConfirmDialog from '$lib/components/DeleteConfirmDialog.svelte';
  import { appearance, applyThemeToDocument, type SavedTheme } from '$lib/stores/appearance';
  import { DEFAULT_ICON_PACK_ID, iconPackById } from '$lib/services/nodeIcons';
  import { accentStyle } from '$lib/services/themeAccent';
  import ThemeEditor from './ThemeEditor.svelte';
  import ThemePreview from './ThemePreview.svelte';

  /** Draft being edited (always a copy); null while no editor is open. */
  let editing: SavedTheme | null = null;
  /** Custom theme pending remove confirmation. */
  let removing: SavedTheme | null = null;

  let sectionEl: HTMLElement | null = null;
  /** Controls that opened the editor / the confirm; focus returns to them on close. */
  let editorTrigger: HTMLElement | null = null;
  let removeTrigger: HTMLElement | null = null;

  const actionButton =
    'rounded-lg border border-[var(--border-default)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--fg-2)] transition-colors hover:border-[var(--border-focus)] hover:text-[var(--fg-1)]';
  const dangerButton =
    'rounded-lg border border-red-500/50 px-2.5 py-1.5 text-[11px] font-medium text-red-400 transition-colors hover:bg-red-500/10 hover:text-red-300';

  // The root layout also does this; repeating it here keeps <html> in step
  // wherever the section is mounted on its own and makes the live preview
  // (palette + accent) apply to the whole page while editing.
  $: if (browser) applyThemeToDocument(document, $appearance.effectiveTheme);

  function focusedElement(): HTMLElement | null {
    return document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }

  function openEditor(draft: SavedTheme) {
    editorTrigger = focusedElement();
    editing = draft;
  }

  function startNewTheme() {
    openEditor({
      id: '',
      name: '',
      appearance: 'dark',
      accent: null,
      iconPack: DEFAULT_ICON_PACK_ID,
      templateIcons: {},
      iconStyle: 'flat',
      iconColors: 'theme'
    });
  }

  function editTheme(theme: SavedTheme) {
    openEditor({ ...theme, templateIcons: { ...theme.templateIcons } });
  }

  // A duplicate is a custom theme in its own right: no id, no built-in flag.
  function duplicateTheme(theme: SavedTheme) {
    openEditor({
      id: '',
      name: `${theme.name} copy`,
      appearance: theme.appearance,
      accent: theme.accent,
      iconPack: theme.iconPack,
      templateIcons: { ...theme.templateIcons },
      iconStyle: theme.iconStyle,
      iconColors: theme.iconColors
    });
  }

  function closeEditor() {
    editing = null;
    if (editorTrigger?.isConnected) editorTrigger.focus();
    editorTrigger = null;
  }

  function openRemove(theme: SavedTheme) {
    removeTrigger = focusedElement();
    removing = theme;
  }

  function focusRow(id: string) {
    // Ids are read back from localStorage: never splice them into a selector raw.
    sectionEl?.querySelector<HTMLElement>(`[data-testid="appearance-theme-${CSS.escape(id)}"]`)?.focus();
  }

  function confirmRemove() {
    if (!removing) return;
    appearance.removeTheme(removing.id);
    // Drop an editor that was open on the removed theme; its draft is gone.
    if (editing && editing.id === removing.id) {
      editing = null;
      editorTrigger = null;
    }
    removing = null;
    removeTrigger = null;
    // The Remove button went with its row; land on the active theme instead.
    focusRow(get(appearance).activeThemeId);
  }

  function cancelRemove() {
    removing = null;
    if (removeTrigger?.isConnected) removeTrigger.focus();
    removeTrigger = null;
  }

  function handleRowKeydown(event: KeyboardEvent, id: string) {
    // Only when the row itself has focus: a button inside keeps its own keys.
    if (event.target !== event.currentTarget) return;
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      appearance.activate(id);
      return;
    }
    if (
      event.key !== 'ArrowDown' &&
      event.key !== 'ArrowUp' &&
      event.key !== 'ArrowLeft' &&
      event.key !== 'ArrowRight'
    ) {
      return;
    }
    // Radio-group arrows: move focus (and only focus) between rows.
    event.preventDefault();
    const themes = get(appearance).themes;
    const index = themes.findIndex((theme) => theme.id === id);
    if (index < 0) return;
    const delta = event.key === 'ArrowDown' || event.key === 'ArrowRight' ? 1 : -1;
    focusRow(themes[(index + delta + themes.length) % themes.length].id);
  }
</script>

<section
  data-testid="appearance-section"
  class="rounded-2xl border border-gray-800 bg-gray-900/95 p-5"
  bind:this={sectionEl}
>
  <div class="flex flex-wrap items-start justify-between gap-3">
    <div class="min-w-0">
      <h2 class="text-lg font-semibold tracking-tight text-gray-100">Appearance</h2>
      <p class="mt-1 text-[12px] text-gray-500">Themes are saved in this browser only.</p>
    </div>
    <button
      type="button"
      class="rounded-lg bg-[var(--primary-action)] px-4 py-2 text-[12px] font-medium text-[var(--fg-on-accent)] transition hover:bg-[var(--primary-action-hover)]"
      on:click={startNewTheme}
      data-testid="appearance-new-theme"
    >
      New theme
    </button>
  </div>

  {#if !$appearance.persisted}
    <!-- The store applies every change in memory; this says plainly that
         browser storage refused the write, so nothing here survives a reload. -->
    <p
      role="alert"
      data-testid="appearance-persist-warning"
      class="mt-3 rounded-lg border border-[var(--border-danger)] bg-[var(--toast-error-bg)] px-3 py-2 text-[12px] text-[var(--toast-error-fg)]"
    >
      Browser storage is unavailable. Theme changes apply to this session only and will not be kept on reload.
    </p>
  {/if}

  <div class="mt-4 grid grid-cols-1 items-start gap-4 lg:grid-cols-[minmax(0,1fr)_400px]">
    <div class="min-w-0">
      <div class="text-[11px] uppercase tracking-[0.05em] text-[var(--fg-4)]">Theme</div>
      <div role="radiogroup" aria-label="Theme" data-testid="appearance-theme-list" class="mt-2 space-y-2">
        {#each $appearance.themes as theme (theme.id)}
          <div
            role="radio"
            aria-checked={theme.id === $appearance.activeThemeId}
            tabindex={theme.id === $appearance.activeThemeId ? 0 : -1}
            data-testid="appearance-theme-{theme.id}"
            class="flex cursor-pointer items-center gap-3 rounded-lg border px-3 py-2.5 transition-colors {theme.id ===
            $appearance.activeThemeId
              ? 'border-[var(--border-focus)] bg-[var(--accent-soft)]'
              : 'border-[var(--border-subtle)] bg-[var(--bg-canvas)] hover:border-[var(--border-default)]'}"
            on:click={() => appearance.activate(theme.id)}
            on:keydown={(event) => handleRowKeydown(event, theme.id)}
          >
            <!-- Palette swatch, scoped to the theme's own palette and accent -->
            <span
              data-theme={theme.appearance}
              style={accentStyle(theme.accent, theme.appearance)}
              aria-hidden="true"
              class="relative h-9 w-9 shrink-0 rounded-lg border border-[var(--border-default)]"
            >
              <span
                class="absolute inset-0 rounded-[7px]"
                style="background: linear-gradient(135deg, var(--bg-canvas) 50%, var(--surface-1) 50%)"
              ></span>
              <span
                class="absolute bottom-1 right-1 h-2.5 w-2.5 rounded-full bg-[var(--accent)] ring-2 ring-[var(--surface-1)]"
              ></span>
            </span>

            <span class="min-w-0 flex-1">
              <span class="flex items-center gap-2">
                <span class="truncate text-[13px] font-medium text-[var(--fg-1)]">{theme.name}</span>
                {#if theme.id === $appearance.activeThemeId}
                  <span
                    class="inline-flex shrink-0 items-center gap-1 rounded-full border border-[var(--border-strong)] px-2 py-0.5 text-[10px] font-medium uppercase tracking-[0.05em] text-[var(--fg-2)]"
                  >
                    <Check class="h-3 w-3 text-[var(--accent)]" aria-hidden="true" />
                    Active
                  </span>
                {/if}
              </span>
              <span class="mt-0.5 block text-[11px] text-[var(--fg-4)]">
                {theme.appearance === 'dark' ? 'Dark' : 'Light'} · {iconPackById(theme.iconPack).label}
              </span>
            </span>

            <span class="flex shrink-0 items-center gap-1.5">
              {#if theme.id !== $appearance.activeThemeId}
                <button
                  type="button"
                  class={actionButton}
                  on:click|stopPropagation={() => appearance.activate(theme.id)}
                  data-testid="appearance-use-{theme.id}"
                >
                  Use
                </button>
              {/if}
              {#if theme.builtIn}
                <button
                  type="button"
                  class={actionButton}
                  on:click|stopPropagation={() => duplicateTheme(theme)}
                  data-testid="appearance-duplicate-{theme.id}"
                >
                  Duplicate
                </button>
              {:else}
                <button
                  type="button"
                  class={actionButton}
                  on:click|stopPropagation={() => editTheme(theme)}
                  data-testid="appearance-edit-{theme.id}"
                >
                  Edit
                </button>
                <button
                  type="button"
                  class={dangerButton}
                  on:click|stopPropagation={() => openRemove(theme)}
                  data-testid="appearance-remove-{theme.id}"
                >
                  Remove
                </button>
              {/if}
            </span>
          </div>
        {/each}
      </div>
    </div>

    <ThemePreview theme={$appearance.effectiveTheme} />
  </div>

  {#if editing}
    {#key editing}
      <ThemeEditor theme={editing} on:saved={closeEditor} on:cancelled={closeEditor} />
    {/key}
  {/if}
</section>

{#if removing}
  <!-- DeleteConfirmDialog derives `{testId}-dialog/-cancel/-confirm`; the
       wrapper carries the bare id callers look up. -->
  <div data-testid="theme-remove-confirm">
    <DeleteConfirmDialog
      title="Remove theme"
      message={`“${removing.name}” will be removed from this browser.`}
      confirmLabel="Remove"
      testId="theme-remove-confirm"
      on:confirm={confirmRemove}
      on:cancel={cancelRemove}
    />
  </div>
{/if}
