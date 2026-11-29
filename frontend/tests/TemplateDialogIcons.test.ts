// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Template icon assignment (#422) — TemplateDialog surfaces:
 *
 * 1. the Icon block previews the assigned icon (`custom_icon`) as an <img>
 *    through the authenticated icon endpoint and otherwise the category
 *    default glyph;
 * 2. choosing an icon from the picker enables Save with only the icon change,
 *    clearing emits `{icon: null}`, and re-choosing the current icon adds no
 *    `icon` field;
 * 3. the picker itself reports loading, error (with Retry), and empty states.
 */

import { fireEvent, render, screen } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import type { LibraryIcon, LibraryIconsResponse, LibraryTemplate } from '$lib/types';

// #429: the dialog also reads the snippet library for its allowlist editor.
// Keep the icon tests about icons: that read is doubled with an empty library.
const listSnippetLibrary = vi.fn();

vi.mock('$lib/services/consoleSnippets', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/consoleSnippets')>();
  return {
    ...actual,
    listSnippetLibrary: (...args: unknown[]) => listSnippetLibrary(...args)
  };
});

const loadLibraryIcons = vi.fn();

vi.mock('$lib/services/libraryIcons', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/libraryIcons')>();
  return {
    ...actual,
    // Only the network call is doubled; pure helpers stay real so the dialog
    // is tested against the actual change/URL semantics.
    loadLibraryIcons: (...args: unknown[]) => loadLibraryIcons(...args),
  };
});

import TemplateDialogHarness from './TemplateDialogHarness.svelte';

const ICONS: LibraryIcon[] = [
  {
    filename: 'x.svg',
    media_type: 'image/svg+xml',
    size: 412,
    width: 24,
    height: 24,
    mtime_iso: '2026-11-29 06:53',
    used_by: [],
  },
  {
    filename: 'box.png',
    media_type: 'image/png',
    size: 1180,
    width: 64,
    height: 64,
    mtime_iso: '2026-11-28 10:00',
    used_by: [{ type: 'qemu', key: 'veos', name: 'vEOS-QEMU' }],
  },
];

function catalog(icons: LibraryIcon[] = ICONS): LibraryIconsResponse {
  return {
    icons,
    categories: [{ icon_type: 'router', filename: 'Router.png' }],
    limits: { max_bytes: 262144, max_dimension: 1024, formats: ['image/png', 'image/svg+xml'] },
  };
}

function makeTemplate(overrides: Partial<LibraryTemplate> = {}): LibraryTemplate {
  return {
    type: 'qemu',
    key: 'veos',
    source: 'builtin',
    name: 'vEOS-QEMU',
    description: '',
    icon_type: 'router',
    cpu: 1,
    ram: 2048,
    ethernet: 4,
    console_type: 'telnet',
    cpulimit: 1,
    image_aliases: ['veos'],
    images: [],
    ...overrides,
  };
}

function savedEdit(): Record<string, unknown> {
  return JSON.parse(screen.getByTestId('saved-edit').textContent ?? 'null');
}

beforeEach(() => {
  loadLibraryIcons.mockReset();
  loadLibraryIcons.mockResolvedValue(catalog());
  listSnippetLibrary.mockReset();
  listSnippetLibrary.mockResolvedValue({
    snippets: [], invalid: [], limits: { max_file_bytes: 65536, max_definitions: 256, max_import_documents: 64 }, schema_version: 1
  });
});

describe('TemplateDialog icon assignment (#422)', () => {
  it('previews the assigned icon through the icon endpoint and recovers from a broken image', async () => {
    render(TemplateDialogHarness, { props: { template: makeTemplate({ custom_icon: 'x.svg', icon: 'x.svg' }) } });
    await tick();

    const preview = screen.getByTestId('template-icon-preview');
    const image = preview.querySelector('img');
    expect(image).toHaveAttribute('src', '/api/list/icons/x.svg');
    expect(image).toHaveAttribute('alt', '');
    expect(screen.getByTestId('template-icon-label')).toHaveTextContent('x.svg');
    expect(screen.queryByTestId('template-icon-default')).toBeTruthy();

    await fireEvent.error(image!);
    expect(preview.querySelector('img')).toBeNull();
    expect(preview.querySelector('svg')).toBeTruthy();
    // The assignment itself is unaffected — only the preview is gone.
    expect(screen.getByTestId('template-icon-label')).toHaveTextContent('x.svg');
    expect(screen.getByTestId('template-icon-preview-missing')).toHaveTextContent(/can't be previewed/);
  });

  it('shows the category default glyph for unassigned templates', async () => {
    render(TemplateDialogHarness, { props: { template: makeTemplate() } });
    await tick();

    const preview = screen.getByTestId('template-icon-preview');
    expect(preview.querySelector('img')).toBeNull();
    expect(preview.querySelector('svg')).toBeTruthy();
    expect(screen.getByTestId('template-icon-label')).toHaveTextContent('Category default (router)');
    expect(screen.queryByTestId('template-icon-default')).toBeNull();
  });

  it('choosing an icon enables Save and the save event carries only the icon change', async () => {
    render(TemplateDialogHarness, { props: { template: makeTemplate() } });
    await tick();

    const save = screen.getByTestId('template-dialog-save');
    expect(save).toBeDisabled();

    await fireEvent.click(screen.getByTestId('template-icon-choose'));
    await fireEvent.click(await screen.findByTestId('icon-option-x.svg'));

    expect(screen.getByTestId('template-icon-label')).toHaveTextContent('x.svg');
    expect(screen.getByTestId('template-icon-preview').querySelector('img')).toHaveAttribute('src', '/api/list/icons/x.svg');
    expect(screen.getByTestId('template-icon-default')).toBeTruthy();
    expect(save).toBeEnabled();

    await fireEvent.click(save);
    expect(savedEdit()).toEqual({ icon: 'x.svg' });
  });

  it('clearing the assignment emits icon null', async () => {
    render(TemplateDialogHarness, { props: { template: makeTemplate({ custom_icon: 'x.svg', icon: 'x.svg' }) } });
    await tick();

    const save = screen.getByTestId('template-dialog-save');
    expect(save).toBeDisabled();

    await fireEvent.click(screen.getByTestId('template-icon-default'));
    await tick();

    expect(screen.getByTestId('template-icon-label')).toHaveTextContent('Category default (router)');
    expect(screen.queryByTestId('template-icon-default')).toBeNull();
    expect(save).toBeEnabled();

    await fireEvent.click(save);
    expect(savedEdit()).toEqual({ icon: null });
  });

  it('re-choosing the current icon adds no icon field to the edit', async () => {
    render(TemplateDialogHarness, { props: { template: makeTemplate({ custom_icon: 'x.svg', icon: 'x.svg' }) } });
    await tick();

    const save = screen.getByTestId('template-dialog-save');
    await fireEvent.click(screen.getByTestId('template-icon-choose'));
    await fireEvent.click(await screen.findByTestId('icon-option-x.svg'));

    expect(save).toBeDisabled();

    await fireEvent.input(screen.getByTestId('template-dialog-ram'), { target: { value: '4096' } });
    await fireEvent.click(save);
    expect(savedEdit()).toEqual({ ram: 4096 });
  });

  it('treats an unassigned-but-effective icon as the category default', async () => {
    // Legacy payload: only the effective `icon` (category default) is present.
    render(TemplateDialogHarness, { props: { template: makeTemplate({ icon: 'Router.png' }) } });
    await tick();

    expect(screen.getByTestId('template-icon-label')).toHaveTextContent('Category default (router)');
    expect(screen.getByTestId('template-icon-preview').querySelector('img')).toBeNull();

    await fireEvent.click(screen.getByTestId('template-icon-choose'));
    await fireEvent.click(await screen.findByTestId('icon-option-x.svg'));
    await fireEvent.click(screen.getByTestId('template-dialog-save'));
    expect(savedEdit()).toEqual({ icon: 'x.svg' });
  });

  it('marks the chosen icon inside the picker and keeps the panel usable', async () => {
    render(TemplateDialogHarness, { props: { template: makeTemplate({ custom_icon: 'x.svg', icon: 'x.svg' }) } });
    await tick();

    await fireEvent.click(screen.getByTestId('template-icon-choose'));
    const option = await screen.findByTestId('icon-option-x.svg');
    expect(option).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('icon-option-box.png')).toHaveAttribute('aria-pressed', 'false');

    await fireEvent.click(screen.getByTestId('icon-option-box.png'));
    expect(screen.queryByTestId('template-icon-picker')).toBeNull();
    expect(screen.getByTestId('template-icon-label')).toHaveTextContent('box.png');
    await fireEvent.click(screen.getByTestId('template-dialog-save'));
    expect(savedEdit()).toEqual({ icon: 'box.png' });
  });
});

describe('TemplateIconPicker states', () => {
  it('reports loading while the icon library is being fetched', async () => {
    loadLibraryIcons.mockReturnValue(new Promise(() => {}));
    render(TemplateDialogHarness, { props: { template: makeTemplate() } });
    await tick();

    await fireEvent.click(screen.getByTestId('template-icon-choose'));
    expect(screen.getByTestId('icon-picker-loading')).toBeInTheDocument();
  });

  it('shows the load error inline and retries into the icon list', async () => {
    loadLibraryIcons.mockRejectedValueOnce(new Error('Unable to reach the API.'));
    render(TemplateDialogHarness, { props: { template: makeTemplate() } });
    await tick();

    await fireEvent.click(screen.getByTestId('template-icon-choose'));
    expect(await screen.findByTestId('icon-picker-error')).toHaveAttribute('role', 'alert');
    expect(screen.getByTestId('icon-picker-error')).toHaveTextContent('Unable to reach the API.');
    expect(screen.queryByTestId('icon-option-x.svg')).toBeNull();

    await fireEvent.click(screen.getByTestId('icon-picker-retry'));
    expect(await screen.findByTestId('icon-option-x.svg')).toBeInTheDocument();
  });

  it('explains where to upload when the library is empty', async () => {
    loadLibraryIcons.mockResolvedValue(catalog([]));
    render(TemplateDialogHarness, { props: { template: makeTemplate() } });
    await tick();

    await fireEvent.click(screen.getByTestId('template-icon-choose'));
    expect(await screen.findByTestId('icon-picker-empty')).toHaveTextContent(/No icons uploaded yet/);
    expect(screen.getByTestId('icon-picker-empty')).toHaveTextContent(/Library → Icons/);
  });
});
