// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// #421 — Appearance settings interactions: switch, preview, save, edit and
// remove themes through the normal controls, with browser-local persistence.
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$lib/api', () => ({
  apiRequest: vi.fn(async (path: string) => {
    if (path === '/list/templates/qemu') {
      return { data: { vyos: { id: 'vyos', type: 'qemu', name: 'VyOS' } } };
    }
    if (path.startsWith('/list/templates/')) return { data: {} };
    if (path === '/library/icons') {
      // #422 payload shape; one valid PNG, one valid SVG, plus junk that must be dropped.
      return {
        data: {
          icons: [
            { filename: 'Router.svg', media_type: 'image/svg+xml' },
            { filename: 'custom node.png', media_type: 'image/png' },
            { filename: '../escape.png', media_type: 'image/png' },
            { filename: 'notes.txt', media_type: 'text/plain' },
            'junk',
            null,
            { media_type: 'image/png' }
          ],
          categories: [],
          limits: {}
        }
      };
    }
    if (path === '/system/settings') {
      return {
        data: {
          console: {
            terminal_font_options: [
              'Roboto Mono',
              'JetBrainsMono Nerd Font Mono',
              'FiraCode Nerd Font Mono',
              'MesloLGS Nerd Font Mono'
            ],
            terminal_font_size: 10
          }
        }
      };
    }
    throw new Error(`unexpected request ${path}`);
  }),
  ApiError: class ApiError extends Error {}
}));

import AppearanceSettings from '$lib/components/profile/AppearanceSettings.svelte';
import { ApiError, apiRequest } from '$lib/api';
import { toastStore } from '$lib/stores/toasts';
import { APPEARANCE_STORAGE_KEY, appearance } from '$lib/stores/appearance';

const stored = () => JSON.parse(window.localStorage.getItem(APPEARANCE_STORAGE_KEY) ?? 'null');
const htmlTheme = () => document.documentElement.getAttribute('data-theme') ?? 'dark';
const accentVariable = (name: string) => document.documentElement.style.getPropertyValue(name).trim();

beforeEach(() => {
  window.localStorage.clear();
  clearToasts();
  appearance.reload();
  delete document.documentElement.dataset.theme;
  document.documentElement.removeAttribute('style');
});

afterEach(() => {
  cleanup();
  appearance.preview(null);
  vi.mocked(apiRequest).mockClear();
  vi.mocked(apiRequest).mockImplementation(defaultApi);
  vi.restoreAllMocks();
});

const defaultApi = vi.mocked(apiRequest).getMockImplementation()!;

function clearToasts(): void {
  const unsubscribe = toastStore.subscribe((items) => items.forEach((item) => toastStore.remove(item.id)));
  unsubscribe();
}

function pushedToasts(): string[] {
  const messages: string[] = [];
  const unsubscribe = toastStore.subscribe((items) => {
    messages.length = 0;
    messages.push(...items.map((item) => item.message));
  });
  unsubscribe();
  return messages;
}

function saveCustom(theme: Parameters<typeof appearance.saveTheme>[0]): string {
  const result = appearance.saveTheme(theme);
  if (!result.ok) throw new Error(result.message);
  return result.theme.id;
}

describe('AppearanceSettings (#421)', () => {
  it('lists the built-in presets with Dark active and switches to Light', async () => {
    render(AppearanceSettings);
    const list = screen.getByTestId('appearance-theme-list');
    expect(within(list).getAllByRole('radio')).toHaveLength(2);
    expect(screen.getByTestId('appearance-theme-dark')).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByTestId('appearance-theme-light')).toHaveAttribute('aria-checked', 'false');

    await fireEvent.click(screen.getByTestId('appearance-use-light'));
    await tick();

    expect(screen.getByTestId('appearance-theme-light')).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByTestId('appearance-theme-dark')).toHaveAttribute('aria-checked', 'false');
    expect(htmlTheme()).toBe('light');
    expect(stored()).toMatchObject({ activeThemeId: 'light', themes: [] });
    expect(screen.getByTestId('theme-preview')).toHaveAttribute('data-theme', 'light');
    expect(screen.queryByTestId('appearance-use-light')).toBeNull();
    expect(screen.getByText('Active')).toBeInTheDocument();
  });

  it('activates rows from the keyboard and moves focus with the arrow keys', async () => {
    render(AppearanceSettings);
    const dark = screen.getByTestId('appearance-theme-dark');
    const light = screen.getByTestId('appearance-theme-light');
    expect(dark).toHaveAttribute('tabindex', '0');
    expect(light).toHaveAttribute('tabindex', '-1');

    dark.focus();
    await fireEvent.keyDown(dark, { key: 'ArrowDown' });
    expect(document.activeElement).toBe(light);
    await fireEvent.keyDown(light, { key: ' ' });
    await tick();
    expect(stored().activeThemeId).toBe('light');
    expect(light).toHaveAttribute('aria-checked', 'true');
    expect(light).toHaveAttribute('tabindex', '0');
    expect(dark).toHaveAttribute('tabindex', '-1');

    // Keys pressed on a button inside a row keep that button's own meaning:
    // Enter on the inactive row's Clone button does not activate the row.
    await fireEvent.keyDown(screen.getByTestId('appearance-clone-dark'), { key: 'Enter' });
    expect(stored().activeThemeId).toBe('light');
    expect(screen.queryByTestId('theme-editor')).toBeNull();
  });

  it('previews a new theme while editing and saves it as active', async () => {
    render(AppearanceSettings);
    await fireEvent.click(screen.getByTestId('appearance-new-theme'));
    await screen.findByTestId('theme-editor');

    await fireEvent.input(screen.getByTestId('theme-editor-name'), { target: { value: 'Teaching' } });
    await fireEvent.click(screen.getByTestId('theme-editor-appearance-light'));
    await fireEvent.click(screen.getByTestId('theme-editor-pack-network'));
    await waitFor(() => expect(screen.getByTestId('theme-editor-template-qemu-vyos')).toBeInTheDocument());
    await fireEvent.change(screen.getByTestId('theme-editor-template-qemu-vyos'), { target: { value: 'glyph:shield' } });

    // Live preview: the whole page follows the draft before anything is saved.
    expect(htmlTheme()).toBe('light');
    expect(stored()).toBeNull();
    const preview = screen.getByTestId('theme-preview');
    expect(preview).toHaveAttribute('data-theme', 'light');
    expect(preview.querySelector('[data-testid="theme-preview-node-qemu"] svg')!.classList.contains('lucide-shield')).toBe(true);
    expect(preview.querySelector('[data-testid="theme-preview-node-iol"] svg')!.classList.contains('lucide-waypoints')).toBe(true);
    expect(screen.getByTestId('theme-editor-pack-default')).not.toBeChecked();

    await fireEvent.click(screen.getByTestId('theme-editor-save'));

    const saved = stored();
    expect(saved.themes).toHaveLength(1);
    expect(saved.themes[0]).toEqual({
      id: expect.stringMatching(/^theme-/),
      name: 'Teaching',
      appearance: 'light',
      accent: null,
      iconPack: 'network',
      templateIcons: { 'qemu:vyos': 'glyph:shield' },
      iconStyle: 'flat',
      iconColors: 'theme'
    });
    expect(saved.activeThemeId).toBe(saved.themes[0].id);
    expect(screen.queryByTestId('theme-editor')).toBeNull();
    expect(screen.getByTestId(`appearance-theme-${saved.themes[0].id}`)).toHaveAttribute('aria-checked', 'true');
    expect(htmlTheme()).toBe('light');
    expect(screen.getByTestId(`appearance-edit-${saved.themes[0].id}`)).toBeInTheDocument();
    expect(screen.getByTestId(`appearance-remove-${saved.themes[0].id}`)).toBeInTheDocument();
    expect(screen.queryByTestId('appearance-remove-light')).toBeNull();
    expect(screen.queryByTestId('appearance-edit-dark')).toBeNull();
    expect(screen.getByTestId(`appearance-theme-${saved.themes[0].id}`)).toHaveTextContent('Light · Network');
  });

  it('previews, saves and resets a custom accent color', async () => {
    render(AppearanceSettings);
    await fireEvent.click(screen.getByTestId('appearance-new-theme'));
    await screen.findByTestId('theme-editor');
    await fireEvent.input(screen.getByTestId('theme-editor-name'), { target: { value: 'Violet lab' } });

    // Swatch: live preview through the inline variables on <html>.
    await fireEvent.click(screen.getByTestId('theme-editor-accent-violet'));
    expect(accentVariable('--blue-500-rgb')).toBe('139 92 246');
    expect(accentVariable('--accent')).toBe('rgb(139 92 246)');
    expect(accentVariable('--border-focus')).toBe('rgb(139 92 246)');
    expect(stored()).toBeNull();

    // Custom field: opens on a readable seed; invalid input is reported and
    // changes nothing.
    await fireEvent.click(screen.getByTestId('theme-editor-accent-custom'));
    expect(accentVariable('--blue-500-rgb')).toBe('14 165 233');
    await fireEvent.input(screen.getByTestId('theme-editor-accent-custom-input'), { target: { value: '#12' } });
    expect(accentVariable('--blue-500-rgb')).toBe('14 165 233');
    expect(screen.queryByTestId('theme-editor-error')).toBeNull();
    expect(screen.getByTestId('theme-editor-accent-custom-input')).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByTestId('theme-editor-accent-custom-help')).toHaveTextContent('#RRGGBB');
    expect(screen.getByTestId('theme-editor-accent-custom')).toBeChecked();

    // Regression: an invalid field must block Save — the draft still holds the
    // last valid color, which is not what the field shows.
    await fireEvent.click(screen.getByTestId('theme-editor-save'));
    expect(screen.getByRole('alert')).toHaveTextContent('Fix the custom accent color before saving.');
    expect(screen.getByTestId('theme-editor')).toBeInTheDocument();
    expect(stored()).toBeNull();
    expect(document.activeElement).toBe(screen.getByTestId('theme-editor-accent-custom-input'));

    await fireEvent.input(screen.getByTestId('theme-editor-accent-custom-input'), { target: { value: '#ABC' } });
    expect(screen.getByTestId('theme-editor-accent-custom-input')).not.toHaveAttribute('aria-invalid');
    expect(screen.queryByRole('alert')).toBeNull();
    expect(accentVariable('--blue-500-rgb')).toBe('170 187 204');

    await fireEvent.click(screen.getByTestId('theme-editor-save'));
    const saved = stored();
    expect(saved.themes[0].accent).toBe('#aabbcc');
    expect(saved.activeThemeId).toBe(saved.themes[0].id);
    expect(accentVariable('--blue-500-rgb')).toBe('170 187 204');

    // Picking a swatch releases an invalid custom field (the swatch is the accent now).
    await fireEvent.click(screen.getByTestId(`appearance-edit-${saved.themes[0].id}`));
    await fireEvent.input(screen.getByTestId('theme-editor-accent-custom-input'), { target: { value: 'nope' } });
    await fireEvent.click(screen.getByTestId('theme-editor-accent-violet'));
    await fireEvent.click(screen.getByTestId('theme-editor-save'));
    expect(stored().themes[0].accent).toBe('#8b5cf6');
    expect(screen.queryByTestId('theme-editor')).toBeNull();

    // Editing and choosing "Default" resets the theme to the base palette.
    await fireEvent.click(screen.getByTestId(`appearance-edit-${saved.themes[0].id}`));
    await screen.findByTestId('theme-editor');
    expect(screen.getByTestId('theme-editor-accent-violet')).toBeChecked();
    await fireEvent.click(screen.getByTestId('theme-editor-accent-default'));
    expect(accentVariable('--blue-500-rgb')).toBe('');
    await fireEvent.click(screen.getByTestId('theme-editor-save'));
    expect(stored().themes[0].accent).toBeNull();
    expect(accentVariable('--accent')).toBe('');
  });

  it('previews, validates, saves and resets a custom canvas background (#641)', async () => {
    render(AppearanceSettings);
    await fireEvent.click(screen.getByTestId('appearance-new-theme'));
    await screen.findByTestId('theme-editor');
    await fireEvent.input(screen.getByTestId('theme-editor-name'), { target: { value: 'Canvas lab' } });

    const canvasVar = () => document.documentElement.style.getPropertyValue('--bg-canvas').trim();
    const previewCanvasVar = () =>
      screen.getByTestId('theme-preview').style.getPropertyValue('--bg-canvas').trim();

    // Picker seeds from the base appearance canvas, not a fixed color.
    expect(screen.getByTestId('theme-editor-canvas-background-picker')).toHaveValue('#030712');
    await fireEvent.click(screen.getByTestId('theme-editor-appearance-light'));
    expect(screen.getByTestId('theme-editor-canvas-background-picker')).toHaveValue('#f3f4f6');

    // Preset swatch: live preview on <html> and in the preview panel.
    await fireEvent.click(screen.getByTestId('theme-editor-canvas-background-pure-black'));
    expect(canvasVar()).toBe('#000000');
    expect(document.documentElement.style.getPropertyValue('--xy-background-color').trim()).toBe('#000000');
    expect(previewCanvasVar()).toBe('#000000');
    expect(stored()).toBeNull();

    // Picker: any color applies immediately.
    await fireEvent.input(screen.getByTestId('theme-editor-canvas-background-picker'), {
      target: { value: '#123456' }
    });
    expect(canvasVar()).toBe('#123456');
    expect(previewCanvasVar()).toBe('#123456');

    // Invalid hex: inline error, last valid color kept, Save blocked.
    await fireEvent.input(screen.getByTestId('theme-editor-canvas-background-custom-input'), {
      target: { value: '#12' }
    });
    expect(canvasVar()).toBe('#123456');
    expect(screen.getByTestId('theme-editor-canvas-background-custom-input')).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByTestId('theme-editor-canvas-background-help')).toHaveTextContent('#RRGGBB');
    await fireEvent.click(screen.getByTestId('theme-editor-save'));
    expect(screen.getByRole('alert')).toHaveTextContent('Fix the canvas background before saving.');
    expect(stored()).toBeNull();

    await fireEvent.input(screen.getByTestId('theme-editor-canvas-background-custom-input'), {
      target: { value: '#ABC' }
    });
    expect(canvasVar()).toBe('#aabbcc');
    await fireEvent.click(screen.getByTestId('theme-editor-save'));
    const saved = stored();
    expect(saved.themes[0].canvasBackground).toBe('#aabbcc');
    expect(canvasVar()).toBe('#aabbcc');

    // Reset to Follow appearance clears the override and persists without it.
    await fireEvent.click(screen.getByTestId(`appearance-edit-${saved.themes[0].id}`));
    await screen.findByTestId('theme-editor');
    await fireEvent.click(screen.getByTestId('theme-editor-canvas-background-follow'));
    expect(canvasVar()).toBe('');
    expect(previewCanvasVar()).toBe('');
    await fireEvent.click(screen.getByTestId('theme-editor-save'));
    expect(stored().themes[0].canvasBackground).toBeUndefined();
    expect(canvasVar()).toBe('');

    // Switching to a built-in theme also restores the default canvas.
    const customId = saveCustom({
      id: '',
      name: 'Black canvas',
      appearance: 'dark',
      accent: null,
      canvasBackground: '#000000',
      iconPack: 'default',
      templateIcons: {}
    });
    appearance.activate(customId);
    await tick();
    expect(canvasVar()).toBe('#000000');
    appearance.activate('dark');
    await tick();
    expect(canvasVar()).toBe('');
  });

  it('clones a theme preserving its canvas background (#641)', async () => {
    const id = saveCustom({
      id: '',
      name: 'Cloned canvas',
      appearance: 'light',
      accent: null,
      canvasBackground: '#123456',
      iconPack: 'default',
      templateIcons: {}
    });
    render(AppearanceSettings);
    await fireEvent.click(screen.getByTestId(`appearance-clone-${id}`));
    await screen.findByTestId('theme-editor');
    expect(screen.getByTestId('theme-editor-canvas-background-custom-input')).toHaveValue('#123456');
    await fireEvent.click(screen.getByTestId('theme-editor-save'));
    const prefs = stored();
    expect(prefs.themes).toHaveLength(2);
    expect(prefs.themes[1].canvasBackground).toBe('#123456');
  });

  it('uses the white-safe primary action pair in the preview', () => {
    render(AppearanceSettings);
    const button = screen.getByTestId('theme-preview-primary-action');
    expect(button).toHaveClass('bg-[var(--primary-action)]', 'hover:bg-[var(--primary-action-hover)]', 'text-[var(--fg-on-accent)]');
    expect(button.className).not.toContain('bg-[var(--accent)]');
    expect(button.className).not.toContain('--accent-hover');
  });

  it('offers registered uploaded artwork for templates and keeps the choice on reload', async () => {
    render(AppearanceSettings);
    await fireEvent.click(screen.getByTestId('appearance-new-theme'));
    await screen.findByTestId('theme-editor');
    const select = await screen.findByTestId('theme-editor-template-qemu-vyos');
    await waitFor(() => expect(vi.mocked(apiRequest)).toHaveBeenCalledWith('/library/icons', { suppressToast: true }));
    await waitFor(() => expect(screen.getAllByTestId('theme-editor-template-assets')[0]).toBeInTheDocument());

    // Only strictly valid, servable filenames are offered; junk is dropped.
    const assets = screen.getAllByTestId('theme-editor-template-assets')[0];
    expect([...assets.querySelectorAll('option')].map((option) => option.value)).toEqual(['asset:custom node.png', 'asset:Router.svg']);
    expect(select).toHaveTextContent('Theme default');
    // #431: new themes start on the vendor library pack.
    expect(
      screen.getByTestId('theme-editor-template-preview-qemu-vyos').querySelector('[data-library-icon="vyos"] svg.nvi')
    ).not.toBeNull();

    await fireEvent.change(select, { target: { value: 'asset:Router.svg' } });
    // Existing policy: a registered asset renders from the fixed authenticated URL.
    const preview = screen.getByTestId('theme-editor-template-preview-qemu-vyos');
    expect(preview.querySelector('img')).toHaveAttribute('src', '/api/list/icons/Router.svg');
    expect(preview.querySelector('svg')).toBeNull();

    await fireEvent.input(screen.getByTestId('theme-editor-name'), { target: { value: 'Artwork' } });
    await fireEvent.click(screen.getByTestId('theme-editor-save'));
    const saved = stored();
    expect(saved.themes[0].templateIcons).toEqual({ 'qemu:vyos': 'asset:Router.svg' });
    expect(vi.mocked(apiRequest)).toHaveBeenCalledWith('/library/icons', { suppressToast: true });

    // Reload: the stored asset reference survives and is still offered and previewed.
    appearance.reload();
    await fireEvent.click(screen.getByTestId(`appearance-edit-${saved.themes[0].id}`));
    const reopened = await screen.findByTestId('theme-editor-template-qemu-vyos');
    await waitFor(() => expect(screen.getAllByTestId('theme-editor-template-assets')[0]).toBeInTheDocument());
    await waitFor(() => expect(reopened).toHaveValue('asset:Router.svg'));
    expect([...reopened.querySelectorAll('option')].map((option) => option.value)).toContain('asset:Router.svg');
    expect(screen.getByTestId('theme-editor-template-preview-qemu-vyos').querySelector('img')).toHaveAttribute('src', '/api/list/icons/Router.svg');
    expect(reopened).not.toHaveTextContent('(unavailable)');
  });

  it('falls back to built-in glyphs only when the icon library endpoint is missing', async () => {
    // Pre-#422: the endpoint does not exist yet (404) — silent, no artwork offered.
    vi.mocked(apiRequest).mockImplementation(async (path: string, options) => {
      if (path === '/library/icons') throw Object.assign(new ApiError('Request failed.'), { statusCode: 404 });
      return defaultApi(path, options);
    });
    render(AppearanceSettings);
    await fireEvent.click(screen.getByTestId('appearance-new-theme'));
    await screen.findByTestId('theme-editor-template-qemu-vyos');
    await waitFor(() => expect(vi.mocked(apiRequest)).toHaveBeenCalledWith('/library/icons', { suppressToast: true }));
    await tick();
    expect(screen.queryByTestId('theme-editor-template-assets')).toBeNull();
    expect(screen.queryByTestId('theme-editor-assets-error')).toBeNull();
    expect(screen.queryByText(/could not be loaded/i)).toBeNull();
    expect(screen.getByTestId('theme-editor-template-preview-qemu-vyos').querySelector('img')).toBeNull();

    // A stored asset that is no longer registered stays selectable but is marked unavailable.
    const id = saveCustom({ id: '', name: 'Legacy', appearance: 'dark', accent: null, iconPack: 'default', templateIcons: { 'qemu:vyos': 'asset:gone.png' } });
    expect(appearance.activate(id)).toBe(true);
    await screen.findByTestId(`appearance-edit-${id}`);
    await fireEvent.click(screen.getByTestId(`appearance-edit-${id}`));
    const select = await screen.findByTestId('theme-editor-template-qemu-vyos');
    expect(select).toHaveValue('asset:gone.png');
    expect(select).toHaveTextContent('gone.png (unavailable)');
    expect(screen.getByTestId('theme-editor-template-preview-qemu-vyos').querySelector('img')).toBeNull();
  });

  it.each([[403, 'forbidden'], [500, 'server error'], [0, 'offline']])(
    'surfaces a real artwork failure (%s) with the existing error UX, and recovers on Retry',
    async (statusCode) => {
      let failing = true;
      vi.mocked(apiRequest).mockImplementation(async (path: string, options) => {
        if (path === '/library/icons' && failing) throw Object.assign(new ApiError('boom'), { statusCode });
        return defaultApi(path, options);
      });
      render(AppearanceSettings);
      await fireEvent.click(screen.getByTestId('appearance-new-theme'));
      await screen.findByTestId('theme-editor-template-qemu-vyos');
      await screen.findByTestId('theme-editor-assets-error');
      expect(screen.queryByText('Template icons could not be loaded.')).toBeNull();
      expect(screen.queryByTestId('theme-editor-template-assets')).toBeNull();
      // Glyphs keep working while artwork is unavailable.
      expect(screen.getByTestId('theme-editor-template-qemu-vyos').querySelector('option')!.textContent).toBe('Theme default');

      failing = false;
      await fireEvent.click(screen.getByTestId('theme-editor-templates-retry'));
      await waitFor(() => expect(screen.getAllByTestId('theme-editor-template-assets').length).toBeGreaterThan(0));
      expect(screen.queryByTestId('theme-editor-assets-error')).toBeNull();
    }
  );

  it('says plainly when browser storage refuses a theme save', async () => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('QuotaExceededError');
    });
    render(AppearanceSettings);
    expect(screen.queryByTestId('appearance-persist-warning')).toBeNull();
    await fireEvent.click(screen.getByTestId('appearance-new-theme'));
    await screen.findByTestId('theme-editor');
    await fireEvent.input(screen.getByTestId('theme-editor-name'), { target: { value: 'Session only' } });
    await fireEvent.click(screen.getByTestId('theme-editor-accent-violet'));
    await fireEvent.click(screen.getByTestId('theme-editor-appearance-light'));
    await fireEvent.click(screen.getByTestId('theme-editor-save'));

    expect(window.localStorage.getItem(APPEARANCE_STORAGE_KEY)).toBeNull();
    expect(screen.getByTestId('appearance-theme-list')).toHaveTextContent('Session only');
    // Regression: the refused write must not skip activation — the theme is
    // what the session renders now (the editor is gone, so no preview holds it).
    expect(screen.queryByTestId('theme-editor')).toBeNull();
    const row = screen.getAllByRole('radio').find((radio) => radio.textContent?.includes('Session only'))!;
    expect(row).toHaveAttribute('aria-checked', 'true');
    expect(htmlTheme()).toBe('light');
    expect(accentVariable('--blue-500-rgb')).toBe('139 92 246');
    expect(screen.getByTestId('appearance-persist-warning')).toHaveTextContent('apply to this session only');
    expect(screen.getByTestId('appearance-persist-warning')).toHaveTextContent('apply to this session only');
    expect(pushedToasts().some((message) => message.includes('Browser storage is unavailable'))).toBe(true);
    expect(pushedToasts().some((message) => message === 'Theme saved.')).toBe(false);
  });

  it('cancels an unsaved draft and returns to the active theme', async () => {
    render(AppearanceSettings);
    screen.getByTestId('appearance-clone-light').focus();
    await fireEvent.click(screen.getByTestId('appearance-clone-light'));
    const editor = screen.getByTestId('theme-editor');
    expect((within(editor).getByLabelText('Name') as HTMLInputElement).value).toBe('Light copy');
    await fireEvent.click(screen.getByTestId('theme-editor-appearance-light'));
    expect(htmlTheme()).toBe('light');

    await fireEvent.click(screen.getByTestId('theme-editor-cancel'));

    expect(screen.queryByTestId('theme-editor')).toBeNull();
    expect(htmlTheme()).toBe('dark');
    expect(stored()).toBeNull();
    expect(document.activeElement).toBe(screen.getByTestId('appearance-clone-light'));
  });

  it('clones a custom theme and saves console color edits independently', async () => {
    const original = {
      id: '',
      name: 'Evening',
      appearance: 'light' as const,
      accent: '#0ea5e9',
      iconPack: 'hardware',
      iconStyle: 'gradient' as const,
      iconColors: 'brand' as const,
      templateIcons: { 'qemu:vyos': 'glyph:router' },
      consoleColors: { foreground: '#fde68a', background: '#101010' }
    };
    const id = saveCustom(original);
    render(AppearanceSettings);
    await fireEvent.click(screen.getByRole('button', { name: 'Clone Evening' }));
    expect(screen.getByLabelText('Name')).toHaveValue('Evening copy');
    expect(screen.getByLabelText('Foreground')).toHaveValue('#fde68a');
    expect(screen.getByLabelText('Background')).toHaveValue('#101010');

    await fireEvent.change(screen.getByLabelText('Console palette'), { target: { value: 'Green on black' } });
    expect(screen.getByLabelText('Foreground')).toHaveValue('#86efac');
    await fireEvent.input(screen.getByLabelText('Background'), { target: { value: '#202020' } });
    await fireEvent.click(screen.getByTestId('theme-editor-save'));
    appearance.reload();

    const prefs = stored();
    expect(prefs.themes).toHaveLength(2);
    expect(prefs.themes[0]).toMatchObject({ ...original, id });
    expect(prefs.themes[1]).toMatchObject({
      ...original,
      id: prefs.activeThemeId,
      name: 'Evening copy',
      consoleColors: { foreground: '#86efac', background: '#202020' }
    });
    expect(prefs.activeThemeId).not.toBe(id);
    expect(screen.getByTestId(`appearance-theme-${prefs.activeThemeId}`)).toHaveAttribute('aria-checked', 'true');
  });

  it('defaults serial console colors to the draft appearance and can reset to it', async () => {
    render(AppearanceSettings);
    await fireEvent.click(screen.getByTestId('appearance-new-theme'));
    expect(screen.getByLabelText('Foreground')).toHaveValue('#f5f5f5');
    expect(screen.getByLabelText('Background')).toHaveValue('#000000');
    await fireEvent.click(screen.getByTestId('theme-editor-appearance-light'));
    expect(screen.getByLabelText('Foreground')).toHaveValue('#000000');
    expect(screen.getByLabelText('Background')).toHaveValue('#f5f5f5');
    const palette = screen.getByLabelText('Console palette');
    await fireEvent.change(palette, { target: { value: 'Green on black' } });
    await fireEvent.change(palette, { target: { value: 'Follow appearance' } });
    expect(screen.getByLabelText('Foreground')).toHaveValue('#000000');
    expect(screen.getByLabelText('Background')).toHaveValue('#f5f5f5');
  });

  it('edits a custom theme in place', async () => {
    const id = saveCustom({ id: '', name: 'Draft', appearance: 'dark', accent: null, iconPack: 'default', templateIcons: {} });
    appearance.activate(id);
    render(AppearanceSettings);

    await fireEvent.click(screen.getByTestId(`appearance-edit-${id}`));
    await fireEvent.input(screen.getByTestId('theme-editor-name'), { target: { value: 'Evening lab' } });
    await fireEvent.click(screen.getByTestId('theme-editor-pack-hardware'));
    await fireEvent.click(screen.getByTestId('theme-editor-save'));

    const prefs = stored();
    expect(prefs.themes).toHaveLength(1);
    expect(prefs.themes[0]).toMatchObject({ id, name: 'Evening lab', iconPack: 'hardware' });
    expect(prefs.activeThemeId).toBe(id);
    expect(screen.getByTestId(`appearance-theme-${id}`)).toHaveAttribute('aria-checked', 'true');
  });

  it('removes a custom theme after confirmation and falls back to Dark', async () => {
    const id = saveCustom({ id: '', name: 'Scratch', appearance: 'light', accent: null, iconPack: 'network', templateIcons: {} });
    appearance.activate(id);
    render(AppearanceSettings);
    expect(htmlTheme()).toBe('light');

    await fireEvent.click(screen.getByTestId(`appearance-remove-${id}`));
    expect(stored().activeThemeId).toBe(id);
    const confirm = screen.getByTestId('theme-remove-confirm');
    expect(confirm).toHaveTextContent('Scratch');
    await fireEvent.click(within(confirm).getByRole('button', { name: 'Remove' }));

    expect(stored()).toMatchObject({ activeThemeId: 'dark', themes: [] });
    expect(screen.queryByTestId(`appearance-theme-${id}`)).toBeNull();
    expect(htmlTheme()).toBe('dark');
    expect(screen.getByTestId('appearance-theme-dark')).toHaveAttribute('aria-checked', 'true');
  });

  it('shows a refused save instead of closing the editor', async () => {
    for (let index = 0; index < 50; index += 1) {
      saveCustom({ id: '', name: `Theme ${index}`, appearance: 'dark', accent: null, iconPack: 'default', templateIcons: {} });
    }
    render(AppearanceSettings);
    await fireEvent.click(screen.getByTestId('appearance-new-theme'));
    await screen.findByTestId('theme-editor');
    await fireEvent.input(screen.getByTestId('theme-editor-name'), { target: { value: 'One too many' } });

    await fireEvent.click(screen.getByTestId('theme-editor-save'));

    const alert = screen.getByRole('alert');
    expect(alert).toHaveTextContent('50 themes');
    expect(screen.getByTestId('theme-editor')).toBeInTheDocument();
    expect(stored().themes).toHaveLength(50);
  });

  it('keeps the icon pack editable when the template list cannot load', async () => {
    vi.mocked(apiRequest).mockRejectedValue(new Error('offline'));
    render(AppearanceSettings);
    await fireEvent.click(screen.getByTestId('appearance-new-theme'));

    await screen.findByText('Template icons could not be loaded.');
    expect(screen.getByTestId('theme-editor-assets-error')).toBeInTheDocument();
    expect(screen.getByTestId('theme-editor-pack-network')).toBeInTheDocument();
    await fireEvent.input(screen.getByTestId('theme-editor-name'), { target: { value: 'Offline' } });
    await fireEvent.click(screen.getByTestId('theme-editor-pack-network'));
    await fireEvent.click(screen.getByTestId('theme-editor-save'));
    expect(stored().themes[0]).toMatchObject({ name: 'Offline', iconPack: 'network' });
  });

  it('lets the user configure console font and free-form font size with validation', async () => {
    render(AppearanceSettings);
    await fireEvent.click(screen.getByTestId('appearance-new-theme'));
    await screen.findByTestId('theme-editor');

    await fireEvent.input(screen.getByTestId('theme-editor-name'), { target: { value: 'Big Terminal' } });
    const fontSelect = screen.getByTestId('theme-editor-console-font') as HTMLSelectElement;
    const sizeInput = screen.getByTestId('theme-editor-console-font-size') as HTMLInputElement;
    expect(sizeInput.tagName).toBe('INPUT');

    await fireEvent.change(fontSelect, { target: { value: 'JetBrainsMono Nerd Font Mono' } });
    await fireEvent.input(sizeInput, { target: { value: '99' } });
    expect(screen.getByTestId('theme-editor-console-font-size-error')).toBeInTheDocument();

    await fireEvent.submit(screen.getByTestId('theme-editor'));
    expect(screen.getByTestId('theme-editor-error')).toHaveTextContent('Fix the console font size');
    expect(screen.getByTestId('theme-editor')).toBeInTheDocument();

    await fireEvent.input(sizeInput, { target: { value: '14' } });
    expect(screen.queryByTestId('theme-editor-console-font-size-error')).toBeNull();
    const preview = screen.getByTestId('theme-editor-console-preview');
    expect(preview.style.fontSize).toBe('14pt');
    expect(preview.style.fontFamily).toContain('JetBrainsMono Nerd Font Mono');

    await fireEvent.click(screen.getByTestId('theme-editor-save'));
    expect(screen.queryByTestId('theme-editor')).toBeNull();
    expect(stored().themes[0]).toMatchObject({
      name: 'Big Terminal',
      consoleFont: 'JetBrainsMono Nerd Font Mono',
      consoleFontSize: 14
    });
  });

  it('renders safely from malformed stored preferences', async () => {
    window.localStorage.setItem(APPEARANCE_STORAGE_KEY, '{not json');
    appearance.reload();
    const view = render(AppearanceSettings);
    expect(screen.getByTestId('appearance-theme-list')).toHaveTextContent(/\bDark\b/);
    expect(screen.getByTestId('appearance-theme-dark')).toHaveAttribute('aria-checked', 'true');
    expect(htmlTheme()).toBe('dark');

    window.localStorage.setItem(
      APPEARANCE_STORAGE_KEY,
      JSON.stringify({
        activeThemeId: 'theme-x',
        themes: [
          { id: 'theme-x', name: 'Mine', appearance: 'light', accent: 'red; background: url(x)', iconPack: 'network', templateIcons: { 'iol:iol': 'glyph:cloud' } },
          'junk'
        ]
      })
    );
    appearance.reload();
    await tick();
    expect(screen.getByTestId('appearance-theme-theme-x')).toHaveAttribute('aria-checked', 'true');
    expect(htmlTheme()).toBe('light');
    expect(accentVariable('--accent')).toBe('');
    expect(view.container.querySelectorAll('[data-testid="appearance-theme-"]')).toHaveLength(0);
    expect(screen.getByTestId('theme-preview')).toHaveAttribute('data-theme', 'light');
  });
});
