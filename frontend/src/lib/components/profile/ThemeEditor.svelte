<!-- Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com> -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<!--
  Theme editor (#421): inline create/edit form for a saved appearance theme.
  Every draft change is pushed to ``appearance.preview`` immediately so the
  whole app and the preview panel follow; Save persists and activates,
  Cancel (and unmount) drop the preview.
-->
<script lang="ts">
  import { createEventDispatcher, onDestroy, onMount } from 'svelte';
  import { apiRequest } from '$lib/api';
  import { toastStore } from '$lib/stores/toasts';
  import { appearance, type SavedTheme, type ThemeAppearance } from '$lib/stores/appearance';
  import {
    ICON_PACKS,
    NODE_GLYPHS,
    assetRef,
    glyphRef,
    iconRefLabel,
    resolveNodeIcon,
    type NodeGlyph
  } from '$lib/services/nodeIcons';
  import { LIBRARY_ICONS, LIBRARY_ICON_IDS, type NodeIconColors, type NodeIconStyle } from '$lib/icons/library';
  import NodeGlyphIcon from '$lib/components/NodeGlyphIcon.svelte';
  import {
    CONSOLE_COLOR_PRESETS,
    CONSOLE_FONT_OPTIONS,
    DEFAULT_CONSOLE_FONT_SIZE,
    MAX_CONSOLE_FONT_SIZE,
    MIN_CONSOLE_FONT_SIZE,
    normalizeConsoleFont,
    normalizeConsoleFontSize,
    resolveConsoleColors,
    type ConsoleColors
  } from '$lib/services/consoleColors';
  import {
    ACCENT_SWATCHES,
    CANVAS_BACKGROUND_SWATCHES,
    normalizeAccentHex,
    normalizeCanvasBackground
  } from '$lib/services/themeAccent';
  import { fetchAppearanceIconAssets, type AppearanceIconAsset } from '$lib/services/appearanceIconAssets';

  const dispatch = createEventDispatcher<{ saved: SavedTheme; cancelled: void }>();

  /** Seed: a blank new theme, a copy to edit, or a theme to clone. */
  export let theme: SavedTheme;

  // The draft is a copy: editing never touches the stored theme before Save.
  let draft: SavedTheme = { ...theme, templateIcons: { ...theme.templateIcons } };
  $: consoleColors = resolveConsoleColors(draft);
  $: consolePreset = draft.consoleColors
    ? CONSOLE_COLOR_PRESETS.find(({ colors }) =>
        colors.foreground === consoleColors.foreground && colors.background === consoleColors.background
      )?.label ?? 'Custom'
    : 'Follow appearance';

  let nameInput: HTMLInputElement | null = null;
  let customAccentInput: HTMLInputElement | null = null;
  let customCanvasInput: HTMLInputElement | null = null;
  let consoleFontSizeInput: HTMLInputElement | null = null;
  /** Why the last Save was refused (empty name, or the store's own message). */
  let saveError = '';

  let consoleFontOptions: string[] = [...CONSOLE_FONT_OPTIONS];
  let systemDefaultFontSize = DEFAULT_CONSOLE_FONT_SIZE;
  let consoleFontSizeText = draft.consoleFontSize != null ? String(draft.consoleFontSize) : '';
  let consoleFontSizeError = '';

  $: allConsoleFontOptions =
    draft.consoleFont && !consoleFontOptions.includes(draft.consoleFont)
      ? [...consoleFontOptions, draft.consoleFont]
      : consoleFontOptions;

  // --- Template list -------------------------------------------------------
  // Loaded independently of the other fields so name/appearance/pack editing
  // keeps working when the API is unreachable. Partial failures still show
  // whatever loaded, with a Retry to fetch the rest.
  interface TemplateEntry {
    id: string;
    type: string;
    name: string;
    icon_type?: string;
  }
  interface TemplateRow {
    type: string;
    key: string;
    name: string;
    iconType?: string;
  }
  interface TemplateGroup {
    type: string;
    rows: TemplateRow[];
  }

  const TEMPLATE_TYPES = ['docker', 'dynamips', 'iol', 'qemu'] as const;
  const ASSET_OPTGROUP_LABEL = 'Uploaded artwork';
  const TYPE_LABELS: Record<string, string> = { docker: 'Docker', dynamips: 'Dynamips', iol: 'IOL', qemu: 'QEMU' };
  const byLabel = (a: { label: string }, b: { label: string }) => a.label.localeCompare(b.label);
  const GLYPH_OPTIONS = (Object.keys(NODE_GLYPHS) as NodeGlyph[])
    .map((glyph) => ({ value: glyphRef(glyph), label: iconRefLabel(glyphRef(glyph)) }))
    .sort(byLabel);
  // #431: the bundled SVG library, vendor icons first, then generic devices.
  const libraryOptions = (category: 'vendor' | 'generic') =>
    LIBRARY_ICON_IDS.filter((id) => LIBRARY_ICONS[id].category === category)
      .map((id) => ({ value: glyphRef(id), label: LIBRARY_ICONS[id].label }))
      .sort(byLabel);
  const VENDOR_OPTIONS = libraryOptions('vendor');
  const DEVICE_OPTIONS = libraryOptions('generic');
  const BUILT_IN_OPTIONS = [...GLYPH_OPTIONS, ...VENDOR_OPTIONS, ...DEVICE_OPTIONS];
  const ICON_STYLES: { value: NodeIconStyle; label: string }[] = [
    { value: 'flat', label: 'Flat two-tone' },
    { value: 'gradient', label: 'Gradient' }
  ];
  const ICON_COLORS: { value: NodeIconColors; label: string }[] = [
    { value: 'theme', label: 'Theme colors' },
    { value: 'brand', label: 'Vendor brand colors' }
  ];

  let templateRows: TemplateRow[] = [];
  let templatesLoading = true;
  let templatesFailed = false;
  let disposed = false;

  // --- Uploaded artwork (#421) ----------------------------------------------
  // Registered PNG/SVG assets from the icon library (read-only seam; the
  // endpoint ships with #422 — until it answers, nothing is offered). They
  // render through the same policy as the canvas: only registered filenames
  // produce an image URL, anything else falls back to the glyph. Only a
  // missing endpoint is silent; real failures (403, 5xx, offline) are shown.
  let libraryIcons: AppearanceIconAsset[] = [];
  let libraryAssets: ReadonlySet<string> = new Set();
  let assetsFailed = false;

  async function loadLibraryIcons(): Promise<void> {
    const result = await fetchAppearanceIconAssets();
    if (disposed) return;
    assetsFailed = result.status === 'error';
    libraryIcons = result.status === 'ok' ? result.icons : [];
    libraryAssets = new Set(libraryIcons.map((icon) => icon.filename));
  }

  async function loadConsoleSettings(): Promise<void> {
    try {
      const response = await apiRequest<{
        console?: {
          terminal_font_options?: unknown;
          terminal_font_size?: unknown;
        };
      }>('/system/settings', { suppressToast: true });
      if (disposed) return;
      const options = response.data?.console?.terminal_font_options;
      if (Array.isArray(options)) {
        const valid = options
          .map((item) => normalizeConsoleFont(item))
          .filter((item): item is string => item !== null);
        if (valid.length > 0) consoleFontOptions = valid;
      }
      const defaultSize = normalizeConsoleFontSize(response.data?.console?.terminal_font_size);
      if (defaultSize !== null) systemDefaultFontSize = defaultSize;
    } catch {
      // Keep shipped defaults when settings are unavailable.
    }
  }

  async function loadTemplates(): Promise<void> {
    templatesLoading = true;
    templatesFailed = false;
    const results = await Promise.allSettled(
      TEMPLATE_TYPES.map((type) =>
        apiRequest<Record<string, TemplateEntry>>(`/list/templates/${type}`, { suppressToast: true })
      )
    );
    if (disposed) return;
    const rows: TemplateRow[] = [];
    results.forEach((result, index) => {
      if (result.status !== 'fulfilled') return;
      const data = result.value.data;
      if (!data) return;
      for (const entry of Object.values(data)) {
        if (!entry || typeof entry.id !== 'string' || !entry.id) continue;
        rows.push({
          type: TEMPLATE_TYPES[index],
          key: entry.id,
          name: entry.name || entry.id,
          iconType: typeof entry.icon_type === 'string' ? entry.icon_type : undefined
        });
      }
    });
    templateRows = rows;
    templatesFailed = results.some((result) => result.status === 'rejected');
    templatesLoading = false;
  }

  /** API rows plus any template the draft already has a choice for. */
  function groupedTemplateRows(rows: TemplateRow[], choices: Record<string, string>): TemplateGroup[] {
    const merged = rows.map((row) => ({ ...row }));
    const known = new Set(merged.map((row) => `${row.type}:${row.key}`));
    for (const key of Object.keys(choices)) {
      if (known.has(key)) continue;
      const separator = key.indexOf(':');
      if (separator <= 0 || separator === key.length - 1) continue;
      const template = key.slice(separator + 1);
      merged.push({ type: key.slice(0, separator), key: template, name: template });
    }
    merged.sort((a, b) => a.type.localeCompare(b.type) || a.name.localeCompare(b.name) || a.key.localeCompare(b.key));
    const groups: TemplateGroup[] = [];
    for (const row of merged) {
      const last = groups[groups.length - 1];
      if (last && last.type === row.type) last.rows.push(row);
      else groups.push({ type: row.type, rows: [row] });
    }
    return groups;
  }

  // A stored choice that is neither a built-in glyph nor a registered asset
  // has no option of its own; add one so the select still shows the value.
  function extraTemplateOptions(choices: Record<string, string>, icons: AppearanceIconAsset[]): Record<string, string> {
    const extras: Record<string, string> = {};
    for (const [key, ref] of Object.entries(choices)) {
      if (!ref || BUILT_IN_OPTIONS.some((option) => option.value === ref)) continue;
      if (icons.some((icon) => assetRef(icon.filename) === ref)) continue;
      extras[key] = `${iconRefLabel(ref)} (unavailable)`;
    }
    return extras;
  }

  function typeLabel(type: string): string {
    return TYPE_LABELS[type] ?? type.charAt(0).toUpperCase() + type.slice(1);
  }

  // Shared look for the selectable option cards (accent swatches).
  function optionClass(selected: boolean): string {
    return `flex cursor-pointer items-center rounded-lg border transition-colors ${
      selected
        ? 'border-[var(--border-focus)] bg-[var(--accent-soft)]'
        : 'border-[var(--border-subtle)] bg-[var(--surface-2)] hover:border-[var(--border-default)]'
    }`;
  }

  $: templateGroups = groupedTemplateRows(templateRows, draft.templateIcons);
  // The library is passed in explicitly so the derived values re-run when it
  // finishes loading (a reactive statement only tracks what it names).
  $: extraOptions = extraTemplateOptions(draft.templateIcons, libraryIcons);
  $: artworkByKey = artworkFor(templateGroups, draft, libraryAssets);

  /** Artwork preview per template row: the first image URL, else a glyph. */
  function artworkFor(
    groups: TemplateGroup[],
    theme: SavedTheme,
    assets: ReadonlySet<string>
  ): Record<string, { source?: string; glyph: NodeGlyph }> {
    const artwork: Record<string, { source?: string; glyph: NodeGlyph }> = {};
    for (const group of groups) {
      for (const row of group.rows) {
        const templateKey = `${row.type}:${row.key}`;
        const { sources, fallbackGlyph } = resolveNodeIcon({
          type: row.type,
          templateKey,
          iconType: row.iconType,
          theme,
          assets
        });
        artwork[templateKey] = { source: sources[0], glyph: fallbackGlyph };
      }
    }
    return artwork;
  }

  // --- Custom accent (#421) -------------------------------------------------
  // Besides the offered swatches any color may be typed as #RRGGBB (or
  // #RGB). Only a validated hex value ever reaches the draft — and through
  // it the preview and the inline CSS variables — so the field can never
  // carry arbitrary CSS.
  const CUSTOM_ACCENT_SEED = '#0ea5e9';
  /** Text in the custom field, kept while invalid so the user can fix it. */
  let customAccentText = '';
  let customAccentError = '';

  /** The custom field owns the accent when it is not one of the swatches. */
  $: customAccentActive =
    draft.accent !== null && !ACCENT_SWATCHES.some((swatch) => swatch.value === draft.accent);

  function applyCustomAccent(value: string) {
    const hex = normalizeAccentHex(value);
    if (!hex) {
      // An empty field is not an error; it simply changes nothing.
      customAccentError = value.trim() ? 'Enter a color as #RRGGBB.' : '';
      return;
    }
    customAccentError = '';
    setAccent(hex);
  }

  /** Picking Default or a swatch ends whatever the custom field was holding. */
  function chooseAccent(value: string | null) {
    customAccentError = '';
    setAccent(value);
  }

  function selectCustomAccent() {
    // Opening the field with nothing typed starts from a readable sky blue.
    if (!customAccentText.trim()) customAccentText = CUSTOM_ACCENT_SEED;
    applyCustomAccent(customAccentText);
  }

  function onCustomAccentInput(event: Event) {
    customAccentText = (event.currentTarget as HTMLInputElement).value;
    applyCustomAccent(customAccentText);
  }

  // --- Custom canvas background (#641) --------------------------------------
  /** Canvas color of the base appearance, used to seed the picker when following it. */
  $: canvasSeed = draft.appearance === 'light' ? '#f3f4f6' : '#030712';
  let customCanvasText =
    draft.canvasBackground && !CANVAS_BACKGROUND_SWATCHES.some((swatch) => swatch.value === draft.canvasBackground)
      ? draft.canvasBackground
      : '';
  let customCanvasError = '';

  $: customCanvasActive =
    draft.canvasBackground != null && !CANVAS_BACKGROUND_SWATCHES.some((swatch) => swatch.value === draft.canvasBackground);

  function applyCustomCanvas(value: string) {
    const hex = normalizeCanvasBackground(value);
    if (!hex) {
      customCanvasError = value.trim() ? 'Enter a color as #RRGGBB.' : '';
      return;
    }
    customCanvasError = '';
    setCanvasBackground(hex);
  }

  function chooseCanvasBackground(value: string | null) {
    customCanvasError = '';
    if (value !== null) customCanvasText = value;
    setCanvasBackground(value);
  }

  function selectCustomCanvas() {
    if (!customCanvasText.trim()) customCanvasText = draft.canvasBackground ?? canvasSeed;
    applyCustomCanvas(customCanvasText);
  }

  function onCustomCanvasInput(event: Event) {
    customCanvasText = (event.currentTarget as HTMLInputElement).value;
    applyCustomCanvas(customCanvasText);
  }

  function onCustomCanvasColorInput(event: Event) {
    const value = (event.currentTarget as HTMLInputElement).value;
    customCanvasError = '';
    customCanvasText = value;
    setCanvasBackground(normalizeCanvasBackground(value));
  }

  function slug(label: string): string {
    return label.toLowerCase().replace(/[^a-z0-9]+/g, '-');
  }

  // --- Draft edits (each one previews live) --------------------------------
  function syncPreview() {
    saveError = '';
    appearance.preview(draft);
  }

  function setName(value: string) {
    draft = { ...draft, name: value };
    syncPreview();
  }

  function setAppearance(value: ThemeAppearance) {
    draft = { ...draft, appearance: value };
    syncPreview();
  }

  function setAccent(value: string | null) {
    draft = { ...draft, accent: value };
    syncPreview();
  }

  function setCanvasBackground(value: string | null) {
    draft = { ...draft, canvasBackground: value };
    syncPreview();
  }

  function setConsoleColors(value: ConsoleColors | undefined) {
    draft = { ...draft, consoleColors: value };
    syncPreview();
  }

  function setConsoleFont(value: string) {
    const font = normalizeConsoleFont(value);
    draft = { ...draft, consoleFont: font ?? undefined };
    syncPreview();
  }

  function onConsoleFontSizeInput(event: Event) {
    const raw = (event.currentTarget as HTMLInputElement).value;
    consoleFontSizeText = raw;
    const trimmed = raw.trim();
    if (!trimmed) {
      consoleFontSizeError = '';
      draft = { ...draft, consoleFontSize: undefined };
      syncPreview();
      return;
    }
    if (!/^\d+$/.test(trimmed)) {
      consoleFontSizeError = `Enter a whole number between ${MIN_CONSOLE_FONT_SIZE} and ${MAX_CONSOLE_FONT_SIZE}.`;
      return;
    }
    const parsed = normalizeConsoleFontSize(Number(trimmed));
    if (parsed === null) {
      consoleFontSizeError = `Font size must be between ${MIN_CONSOLE_FONT_SIZE} and ${MAX_CONSOLE_FONT_SIZE}.`;
      return;
    }
    consoleFontSizeError = '';
    draft = { ...draft, consoleFontSize: parsed };
    syncPreview();
  }

  function setIconPack(value: string) {
    draft = { ...draft, iconPack: value };
    syncPreview();
  }

  function setIconStyle(value: NodeIconStyle) {
    draft = { ...draft, iconStyle: value };
    syncPreview();
  }

  function setIconColors(value: NodeIconColors) {
    draft = { ...draft, iconColors: value };
    syncPreview();
  }

  function setTemplateIcon(key: string, value: string) {
    draft = { ...draft, templateIcons: { ...draft.templateIcons, [key]: value } };
    syncPreview();
  }

  function save() {
    const name = draft.name.trim();
    if (!name) {
      // The input is `required`, so browsers block first; this covers
      // programmatic submits (Enter in a harness, fireEvent.submit).
      saveError = 'Enter a name.';
      nameInput?.focus();
      return;
    }
    if (customAccentError) {
      // Never save a theme behind an accent the user is still typing: the
      // draft still holds the last valid color, which is not what the field
      // shows. Fix the field (or pick another accent) before saving.
      saveError = 'Fix the custom accent color before saving.';
      customAccentInput?.focus();
      return;
    }
    if (customCanvasError) {
      saveError = 'Fix the canvas background before saving.';
      customCanvasInput?.focus();
      return;
    }
    if (consoleFontSizeError) {
      saveError = 'Fix the console font size before saving.';
      consoleFontSizeInput?.focus();
      return;
    }
    const templateIcons: Record<string, string> = {};
    for (const [key, ref] of Object.entries(draft.templateIcons)) {
      if (ref) templateIcons[key] = ref;
    }
    const result = appearance.saveTheme({ ...draft, name, templateIcons });
    if (!result.ok) {
      saveError = result.message;
      return;
    }
    // The theme applies now regardless of storage. Durability needs both
    // writes — the theme and the active choice — to have succeeded; a
    // failed write must never skip the activation.
    const activated = appearance.activate(result.theme.id);
    const durable = result.persisted && activated;
    if (durable) {
      toastStore.push('Theme saved.', 'success');
    } else {
      // Never claim a durable save when browser storage refused the write.
      toastStore.push(
        'Browser storage is unavailable: the theme applies to this session only and will not be kept on reload.',
        'error'
      );
    }
    dispatch('saved', result.theme);
  }

  function cancel() {
    appearance.preview(null);
    dispatch('cancelled');
  }

  onMount(() => {
    nameInput?.focus();
    syncPreview();
    void loadTemplates();
    void loadLibraryIcons();
    void loadConsoleSettings();
    return () => {
      disposed = true;
    };
  });

  // Leaving the editor by any route (cancel, save, navigation) ends the preview.
  onDestroy(() => {
    appearance.preview(null);
  });
</script>

<form
  data-testid="theme-editor"
  class="mt-4 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-canvas)] p-4"
  on:submit|preventDefault={save}
>
  <div class="text-[10px] uppercase tracking-[0.05em] text-[var(--fg-4)]">Theme editor</div>

  <div class="mt-3 grid grid-cols-1 gap-x-6 gap-y-4 lg:grid-cols-2">
    <div class="space-y-4">
      <div>
        <label for="theme-editor-name" class="block text-[11px] uppercase tracking-[0.05em] text-[var(--fg-4)]">
          Name
        </label>
        <input
          id="theme-editor-name"
          bind:this={nameInput}
          type="text"
          maxlength="60"
          required
          value={draft.name}
          on:input={(event) => setName(event.currentTarget.value)}
          data-testid="theme-editor-name"
          class="mt-1.5 w-full rounded-lg border border-[var(--border-default)] bg-[var(--surface-2)] px-3 py-2 text-sm text-[var(--fg-1)] transition-colors focus:border-[var(--border-focus)]"
        />
      </div>

      <fieldset>
        <legend class="block text-[11px] uppercase tracking-[0.05em] text-[var(--fg-4)]">Appearance</legend>
        <div class="mt-2 grid grid-cols-2 gap-2">
          <label
            class="flex cursor-pointer items-center gap-2.5 rounded-lg border px-3 py-2.5 transition-colors {draft.appearance === 'dark'
              ? 'border-[var(--border-focus)] bg-[var(--accent-soft)]'
              : 'border-[var(--border-subtle)] bg-[var(--surface-2)] hover:border-[var(--border-default)]'}"
          >
            <input
              type="radio"
              name="theme-appearance"
              class="h-4 w-4"
              checked={draft.appearance === 'dark'}
              on:change={() => setAppearance('dark')}
              data-testid="theme-editor-appearance-dark"
            />
            <span class="text-sm text-[var(--fg-1)]">Dark</span>
            <span
              data-theme="dark"
              aria-hidden="true"
              class="ml-auto h-5 w-5 rounded-md border border-[var(--border-default)]"
              style="background: linear-gradient(135deg, var(--bg-canvas) 50%, var(--surface-1) 50%)"
            ></span>
          </label>
          <label
            class="flex cursor-pointer items-center gap-2.5 rounded-lg border px-3 py-2.5 transition-colors {draft.appearance === 'light'
              ? 'border-[var(--border-focus)] bg-[var(--accent-soft)]'
              : 'border-[var(--border-subtle)] bg-[var(--surface-2)] hover:border-[var(--border-default)]'}"
          >
            <input
              type="radio"
              name="theme-appearance"
              class="h-4 w-4"
              checked={draft.appearance === 'light'}
              on:change={() => setAppearance('light')}
              data-testid="theme-editor-appearance-light"
            />
            <span class="text-sm text-[var(--fg-1)]">Light</span>
            <span
              data-theme="light"
              aria-hidden="true"
              class="ml-auto h-5 w-5 rounded-md border border-[var(--border-default)]"
              style="background: linear-gradient(135deg, var(--bg-canvas) 50%, var(--surface-1) 50%)"
            ></span>
          </label>
        </div>
      </fieldset>

      <fieldset>
        <legend class="block text-[11px] uppercase tracking-[0.05em] text-[var(--fg-4)]">Accent</legend>
        <div class="mt-2 flex flex-wrap gap-2">
          <label class="{optionClass(draft.accent === null)} gap-2 px-2.5 py-1.5">
            <input
              type="radio"
              name="theme-accent"
              class="h-3.5 w-3.5"
              checked={draft.accent === null}
              on:change={() => chooseAccent(null)}
              data-testid="theme-editor-accent-default"
            />
            <span class="h-4 w-4 rounded-full border-2 border-[var(--border-strong)]" aria-hidden="true"></span>
            <span class="text-[12px] text-[var(--fg-1)]">Default</span>
          </label>
          {#each ACCENT_SWATCHES as swatch (swatch.value)}
            <!-- The chip must show the actual colour the user is choosing. -->
            <label class="{optionClass(draft.accent === swatch.value)} gap-2 px-2.5 py-1.5">
              <input
                type="radio"
                name="theme-accent"
                class="h-3.5 w-3.5"
                checked={draft.accent === swatch.value}
                on:change={() => chooseAccent(swatch.value)}
                data-testid="theme-editor-accent-{swatch.label.toLowerCase()}"
              />
              <span
                class="h-4 w-4 rounded-full border border-[var(--border-default)]"
                style="background: {swatch.value}"
                aria-hidden="true"
              ></span>
              <span class="text-[12px] text-[var(--fg-1)]">{swatch.label}</span>
            </label>
          {/each}
          <label class="{optionClass(customAccentActive)} gap-2 px-2.5 py-1.5">
            <input
              type="radio"
              name="theme-accent"
              class="h-3.5 w-3.5"
              checked={customAccentActive}
              on:change={selectCustomAccent}
              data-testid="theme-editor-accent-custom"
            />
            <span
              class="h-4 w-4 rounded-full border border-[var(--border-default)]"
              style="background: {customAccentActive ? draft.accent : CUSTOM_ACCENT_SEED}"
              aria-hidden="true"
            ></span>
            <span class="text-[12px] text-[var(--fg-1)]">Custom</span>
          </label>
          <input
            bind:this={customAccentInput}
            type="text"
            value={customAccentText}
            placeholder="#0ea5e9"
            maxlength="7"
            spellcheck="false"
            autocomplete="off"
            aria-label="Custom accent color"
            aria-invalid={customAccentError ? 'true' : undefined}
            aria-describedby="theme-editor-accent-custom-help"
            on:input={onCustomAccentInput}
            data-testid="theme-editor-accent-custom-input"
            class="w-24 rounded-lg border px-2.5 py-1.5 font-mono text-[12px] transition-colors {customAccentError
              ? 'border-[var(--border-danger)] bg-[var(--surface-2)] text-[var(--fg-1)]'
              : 'border-[var(--border-default)] bg-[var(--surface-2)] text-[var(--fg-1)] focus:border-[var(--border-focus)]'}"
          />
        </div>
        <p id="theme-editor-accent-custom-help" class="mt-1.5 text-[11px] {customAccentError ? 'text-red-300' : 'text-[var(--fg-4)]'}" data-testid="theme-editor-accent-custom-help">
          {customAccentError || 'Any color as #RRGGBB. Buttons, links and focus rings stay readable.'}
        </p>
      </fieldset>

      <fieldset>
        <legend class="block text-[11px] uppercase tracking-[0.05em] text-[var(--fg-4)]">Canvas background</legend>
        <div class="mt-2 flex flex-wrap items-center gap-2">
          <label class="{optionClass(draft.canvasBackground == null)} gap-2 px-2.5 py-1.5">
            <input
              type="radio"
              name="theme-canvas-background"
              class="h-3.5 w-3.5"
              checked={draft.canvasBackground == null}
              on:change={() => chooseCanvasBackground(null)}
              data-testid="theme-editor-canvas-background-follow"
            />
            <span class="h-4 w-4 rounded-full border-2 border-[var(--border-strong)]" aria-hidden="true"></span>
            <span class="text-[12px] text-[var(--fg-1)]">Follow appearance</span>
          </label>
          {#each CANVAS_BACKGROUND_SWATCHES as swatch (swatch.value)}
            <label class="{optionClass(draft.canvasBackground === swatch.value)} gap-2 px-2.5 py-1.5">
              <input
                type="radio"
                name="theme-canvas-background"
                class="h-3.5 w-3.5"
                checked={draft.canvasBackground === swatch.value}
                on:change={() => chooseCanvasBackground(swatch.value)}
                data-testid="theme-editor-canvas-background-{slug(swatch.label)}"
              />
              <span
                class="h-4 w-4 rounded-full border border-[var(--border-default)]"
                style="background: {swatch.value}"
                aria-hidden="true"
              ></span>
              <span class="text-[12px] text-[var(--fg-1)]">{swatch.label}</span>
            </label>
          {/each}
          <label class="{optionClass(customCanvasActive)} gap-2 px-2.5 py-1.5">
            <input
              type="radio"
              name="theme-canvas-background"
              class="h-3.5 w-3.5"
              checked={customCanvasActive}
              on:change={selectCustomCanvas}
              data-testid="theme-editor-canvas-background-custom"
            />
            <span
              class="h-4 w-4 rounded-full border border-[var(--border-default)]"
              style="background: {customCanvasActive ? draft.canvasBackground : canvasSeed}"
              aria-hidden="true"
            ></span>
            <span class="text-[12px] text-[var(--fg-1)]">Custom</span>
          </label>
          <input
            bind:this={customCanvasInput}
            type="text"
            value={customCanvasText}
            placeholder="#0f172a"
            maxlength="7"
            spellcheck="false"
            autocomplete="off"
            aria-label="Custom canvas background"
            aria-invalid={customCanvasError ? 'true' : undefined}
            aria-describedby="theme-editor-canvas-background-help"
            on:input={onCustomCanvasInput}
            data-testid="theme-editor-canvas-background-custom-input"
            class="w-24 rounded-lg border px-2.5 py-1.5 font-mono text-[12px] transition-colors {customCanvasError
              ? 'border-[var(--border-danger)] bg-[var(--surface-2)] text-[var(--fg-1)]'
              : 'border-[var(--border-default)] bg-[var(--surface-2)] text-[var(--fg-1)] focus:border-[var(--border-focus)]'}"
          />
          <label class="inline-flex items-center gap-2 text-[12px] text-[var(--fg-2)]">
            <input
              type="color"
              value={draft.canvasBackground ?? canvasSeed}
              on:input={onCustomCanvasColorInput}
              aria-label="Canvas background color picker"
              data-testid="theme-editor-canvas-background-picker"
              class="h-7 w-9 cursor-pointer rounded border border-[var(--border-default)] bg-[var(--surface-2)] p-0.5"
            />
            Pick
          </label>
          <button
            type="button"
            on:click={() => chooseCanvasBackground(null)}
            data-testid="theme-editor-canvas-background-reset"
            class="rounded-lg border border-[var(--border-default)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--fg-2)] transition-colors hover:border-[var(--border-focus)] hover:text-[var(--fg-1)]"
          >
            Reset
          </button>
        </div>
        <p id="theme-editor-canvas-background-help" class="mt-1.5 text-[11px] {customCanvasError ? 'text-red-300' : 'text-[var(--fg-4)]'}" data-testid="theme-editor-canvas-background-help">
          {customCanvasError || 'Canvas color as #RRGGBB, or follow the base appearance.'}
        </p>
      </fieldset>

      <fieldset>
        <legend class="block text-[11px] uppercase tracking-[0.05em] text-[var(--fg-4)]">Serial / Telnet console</legend>
        <div class="mt-2 grid grid-cols-1 gap-3 sm:grid-cols-2">
          <label class="block text-[12px] text-[var(--fg-2)]">
            Console palette
            <select
              value={consolePreset}
              on:change={(event) => setConsoleColors(
                CONSOLE_COLOR_PRESETS.find(({ label }) => label === event.currentTarget.value)?.colors
              )}
              data-testid="theme-editor-console-palette"
              class="mt-1 block w-full rounded-lg border border-[var(--border-default)] bg-[var(--surface-2)] px-3 py-2 text-sm text-[var(--fg-1)]"
            >
              <option>Follow appearance</option>
              {#each CONSOLE_COLOR_PRESETS as { label } (label)}
                <option>{label}</option>
              {/each}
              <option disabled>Custom</option>
            </select>
          </label>
          <label class="block text-[12px] text-[var(--fg-2)]">
            Console font
            <select
              value={draft.consoleFont ?? ''}
              on:change={(event) => setConsoleFont(event.currentTarget.value)}
              data-testid="theme-editor-console-font"
              class="mt-1 block w-full rounded-lg border border-[var(--border-default)] bg-[var(--surface-2)] px-3 py-2 text-sm text-[var(--fg-1)]"
            >
              <option value="">System default</option>
              {#each allConsoleFontOptions as font (font)}
                <option value={font}>{font}</option>
              {/each}
            </select>
          </label>
        </div>
        <div class="mt-2 flex flex-wrap items-center gap-x-4 gap-y-2 text-[12px] text-[var(--fg-2)]">
          <label class="inline-flex items-center gap-2">
            <input
              type="color"
              value={consoleColors.foreground}
              on:input={(event) => setConsoleColors({ ...consoleColors, foreground: event.currentTarget.value })}
              class="h-7 w-9 cursor-pointer rounded border border-[var(--border-default)] bg-[var(--surface-2)] p-0.5"
            />
            Foreground
          </label>
          <label class="inline-flex items-center gap-2">
            <input
              type="color"
              value={consoleColors.background}
              on:input={(event) => setConsoleColors({ ...consoleColors, background: event.currentTarget.value })}
              class="h-7 w-9 cursor-pointer rounded border border-[var(--border-default)] bg-[var(--surface-2)] p-0.5"
            />
            Background
          </label>
          <label class="inline-flex items-center gap-2">
            <span>Font size</span>
            <input
              bind:this={consoleFontSizeInput}
              type="number"
              min={MIN_CONSOLE_FONT_SIZE}
              max={MAX_CONSOLE_FONT_SIZE}
              step="1"
              inputmode="numeric"
              value={consoleFontSizeText}
              placeholder={String(systemDefaultFontSize)}
              aria-invalid={consoleFontSizeError ? 'true' : undefined}
              aria-describedby={consoleFontSizeError ? 'theme-editor-console-font-size-error' : undefined}
              on:input={onConsoleFontSizeInput}
              data-testid="theme-editor-console-font-size"
              class="w-20 rounded-lg border px-2.5 py-1 text-sm transition-colors {consoleFontSizeError
                ? 'border-[var(--border-danger)] bg-[var(--surface-2)] text-[var(--fg-1)]'
                : 'border-[var(--border-default)] bg-[var(--surface-2)] text-[var(--fg-1)] focus:border-[var(--border-focus)]'}"
            />
            <span class="text-[11px] text-[var(--fg-4)]">pt</span>
          </label>
        </div>
        {#if consoleFontSizeError}
          <p
            id="theme-editor-console-font-size-error"
            data-testid="theme-editor-console-font-size-error"
            class="mt-1.5 text-[11px] text-red-300"
          >
            {consoleFontSizeError}
          </p>
        {/if}
        <div
          data-testid="theme-editor-console-preview"
          class="mt-2 overflow-hidden rounded-lg border border-[var(--border-default)] px-3 py-2 font-mono"
          style:color={consoleColors.foreground}
          style:background-color={consoleColors.background}
          style:font-family={draft.consoleFont ? `"${draft.consoleFont}", var(--font-mono), monospace` : undefined}
          style:font-size="{draft.consoleFontSize ?? systemDefaultFontSize}pt"
        >Router&gt; show version</div>
        <p class="mt-1.5 text-[11px] text-[var(--fg-4)]">Save the theme, then open or reload the console to apply.</p>
      </fieldset>

      <fieldset>
        <legend class="block text-[11px] uppercase tracking-[0.05em] text-[var(--fg-4)]">Icon pack</legend>
        <div class="mt-2 space-y-2">
          {#each ICON_PACKS as pack (pack.id)}
            <label
              class="flex cursor-pointer items-center gap-3 rounded-lg border px-3 py-2.5 transition-colors {draft.iconPack === pack.id
                ? 'border-[var(--border-focus)] bg-[var(--accent-soft)]'
                : 'border-[var(--border-subtle)] bg-[var(--surface-2)] hover:border-[var(--border-default)]'}"
            >
              <input
                type="radio"
                name="theme-icon-pack"
                class="h-4 w-4"
                checked={draft.iconPack === pack.id}
                on:change={() => setIconPack(pack.id)}
                data-testid="theme-editor-pack-{pack.id}"
              />
              <span class="text-sm text-[var(--fg-1)]">{pack.label}</span>
              <span class="ml-auto flex items-center gap-2.5 text-[var(--fg-3)]" aria-hidden="true">
                {#each Object.entries(pack.glyphs) as [kind, glyph] (kind)}
                  <span title={kind} class="flex">
                    <NodeGlyphIcon
                      {glyph}
                      class="h-4 w-4"
                      libraryClass="h-6 w-6"
                      iconStyle={draft.iconStyle}
                      iconColors={draft.iconColors}
                    />
                  </span>
                {/each}
              </span>
            </label>
          {/each}
        </div>
      </fieldset>

      <fieldset>
        <legend class="block text-[11px] uppercase tracking-[0.05em] text-[var(--fg-4)]">Library icon style</legend>
        <div class="mt-2 flex flex-wrap gap-2">
          {#each ICON_STYLES as option (option.value)}
            <label class="{optionClass(draft.iconStyle === option.value)} gap-2 px-3 py-2">
              <input
                type="radio"
                name="theme-icon-style"
                class="h-4 w-4"
                checked={draft.iconStyle === option.value}
                on:change={() => setIconStyle(option.value)}
                data-testid="theme-editor-icon-style-{option.value}"
              />
              <span class="text-[12px] text-[var(--fg-1)]">{option.label}</span>
            </label>
          {/each}
        </div>
      </fieldset>

      <fieldset>
        <legend class="block text-[11px] uppercase tracking-[0.05em] text-[var(--fg-4)]">Library icon colors</legend>
        <div class="mt-2 flex flex-wrap gap-2">
          {#each ICON_COLORS as option (option.value)}
            <label class="{optionClass(draft.iconColors === option.value)} gap-2 px-3 py-2">
              <input
                type="radio"
                name="theme-icon-colors"
                class="h-4 w-4"
                checked={draft.iconColors === option.value}
                on:change={() => setIconColors(option.value)}
                data-testid="theme-editor-icon-colors-{option.value}"
              />
              <span class="text-[12px] text-[var(--fg-1)]">{option.label}</span>
            </label>
          {/each}
        </div>
        <p class="mt-1.5 text-[11px] text-[var(--fg-4)]">
          Theme colors follow the palette and accent. Brand colors apply to vendor icons only.
        </p>
      </fieldset>
    </div>

    <div class="flex min-w-0 flex-col lg:h-0 lg:min-h-full" data-testid="theme-editor-template-icons-column">
      <div class="block shrink-0 text-[11px] uppercase tracking-[0.05em] text-[var(--fg-4)]">Template icons</div>
      {#if templatesLoading}
        <p class="mt-2 text-[12px] text-[var(--fg-4)]" data-testid="theme-editor-templates-loading">Loading templates…</p>
      {:else}
        {#if templatesFailed || assetsFailed}
          <div class="mt-2 flex shrink-0 flex-wrap items-center gap-3">
            {#if templatesFailed}
              <p class="text-[12px] text-red-300">Template icons could not be loaded.</p>
            {/if}
            {#if assetsFailed}
              <p class="text-[12px] text-red-300" data-testid="theme-editor-assets-error">Uploaded artwork could not be loaded.</p>
            {/if}
            <button
              type="button"
              class="rounded-lg border border-[var(--border-default)] px-2.5 py-1 text-[11px] font-medium text-[var(--fg-2)] transition-colors hover:border-[var(--border-focus)] hover:text-[var(--fg-1)]"
              on:click={() => {
                void loadTemplates();
                void loadLibraryIcons();
              }}
              data-testid="theme-editor-templates-retry"
            >
              Retry
            </button>
          </div>
        {/if}
        {#if templateGroups.length === 0}
          <p class="mt-2 text-[12px] text-[var(--fg-4)]">No templates.</p>
        {:else}
          <div
            data-testid="theme-editor-template-list"
            class="mt-2 max-h-[26rem] space-y-3 overflow-y-auto pr-1 lg:min-h-0 lg:max-h-none lg:flex-1"
          >
            {#each templateGroups as group (group.type)}
              <div>
                <div class="text-[10px] uppercase tracking-[0.05em] text-[var(--fg-4)]">{typeLabel(group.type)}</div>
                <div class="mt-1 space-y-0.5">
                  {#each group.rows as row (row.key)}
                    {@const rowKey = `${row.type}:${row.key}`}
                    {@const artwork = artworkByKey[rowKey]}
                    <label class="flex items-center gap-2.5 rounded-lg px-1.5 py-1 transition-colors hover:bg-[var(--surface-1)]">
                      <!-- Existing artwork policy: a registered asset renders
                           from /api/list/icons/<filename>, anything else is a glyph. -->
                      <span
                        class="flex h-7 w-7 shrink-0 items-center justify-center rounded-md bg-[var(--card-canvas-icon-bg)] text-[var(--card-canvas-sub-fg)]"
                        aria-hidden="true"
                        data-testid="theme-editor-template-preview-{row.type}-{row.key}"
                      >
                        {#if artwork.source}
                          <img src={artwork.source} alt="" class="h-4 w-4 select-none object-contain" />
                        {:else}
                          <NodeGlyphIcon
                            glyph={artwork.glyph}
                            class="h-4 w-4"
                            libraryClass="h-6 w-6"
                            iconStyle={draft.iconStyle}
                            iconColors={draft.iconColors}
                          />
                        {/if}
                      </span>
                      <span class="min-w-0 flex-1 truncate text-[12px] text-[var(--fg-2)]" title={row.name}>{row.name}</span>
                      <select
                        data-testid="theme-editor-template-{row.type}-{row.key}"
                        class="w-40 shrink-0 rounded-lg border border-[var(--border-default)] bg-[var(--surface-2)] px-2 py-1.5 text-[12px] text-[var(--fg-1)] transition-colors focus:border-[var(--border-focus)]"
                        value={draft.templateIcons[rowKey] ?? ''}
                        on:change={(event) => setTemplateIcon(rowKey, event.currentTarget.value)}
                      >
                        <option value="">Theme default</option>
                        <optgroup label="Vendor icons">
                          {#each VENDOR_OPTIONS as option (option.value)}
                            <option value={option.value}>{option.label}</option>
                          {/each}
                        </optgroup>
                        <optgroup label="Device icons">
                          {#each DEVICE_OPTIONS as option (option.value)}
                            <option value={option.value}>{option.label}</option>
                          {/each}
                        </optgroup>
                        <optgroup label="Line glyphs">
                          {#each GLYPH_OPTIONS as option (option.value)}
                            <option value={option.value}>{option.label}</option>
                          {/each}
                        </optgroup>
                        {#if libraryIcons.length > 0}
                          <optgroup label={ASSET_OPTGROUP_LABEL} data-testid="theme-editor-template-assets">
                            {#each libraryIcons as icon (icon.filename)}
                              <option value={assetRef(icon.filename)}>{icon.filename}</option>
                            {/each}
                          </optgroup>
                        {/if}
                        {#if extraOptions[rowKey]}
                          <option value={draft.templateIcons[rowKey]}>{extraOptions[rowKey]}</option>
                        {/if}
                      </select>
                    </label>
                  {/each}
                </div>
              </div>
            {/each}
          </div>
        {/if}
      {/if}
    </div>
  </div>

  <div class="mt-4 flex flex-wrap items-center justify-end gap-2">
    {#if saveError}
      <p role="alert" class="mr-auto text-[12px] text-red-300" data-testid="theme-editor-error">{saveError}</p>
    {/if}
    <button
      type="button"
      class="rounded-lg border border-[var(--border-default)] px-4 py-2 text-[12px] font-medium text-[var(--fg-2)] transition-colors hover:border-[var(--border-focus)] hover:text-[var(--fg-1)]"
      on:click={cancel}
      data-testid="theme-editor-cancel"
    >
      Cancel
    </button>
    <button
      type="submit"
      class="rounded-lg bg-[var(--primary-action)] px-4 py-2 text-[12px] font-medium text-[var(--fg-on-accent)] transition hover:bg-[var(--primary-action-hover)]"
      data-testid="theme-editor-save"
    >
      Save theme
    </button>
  </div>
</form>
