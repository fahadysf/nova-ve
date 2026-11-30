// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Template allowlist editor (#429, #463) in TemplateDialog: a scrolling list
 * with one line and one checkbox per snippet definition, loaded as the dialog
 * opens, the template's saved allowlist checked and listed first, and a save
 * that sends
 * `console_snippets` only when the set of ids actually changed — `[]` when the
 * last one is cleared. Ids the library no longer has stay visible so they can
 * be removed, and a failed library load never blocks the dialog.
 */

import { fireEvent, render, screen } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { LibraryTemplate, SnippetLibrary, SnippetLibraryEntry } from '$lib/types';

const listSnippetLibrary = vi.fn();

vi.mock('$lib/services/consoleSnippets', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/consoleSnippets')>();
  return {
    ...actual,
    // Only the network call is doubled; the dialog's change detection stays real.
    listSnippetLibrary: (...args: unknown[]) => listSnippetLibrary(...args)
  };
});

import TemplateDialogHarness from './TemplateDialogHarness.svelte';

function entry(id: string, name: string, role: 'primary' | 'second' = 'primary'): SnippetLibraryEntry {
  return {
    id, name, description: null, console: role, images: null, source: 'builtin', revision: 'rev1',
    variables: [], captures: ['config'], step_count: 2, read_only: true, updated_iso: null, used_by: []
  };
}

const RUNNING = entry('ios-running-config', 'Capture running configuration');
const STARTUP = entry('ios-startup-config', 'Capture startup configuration');
const AUX = entry('aux-config', 'Auxiliary port config', 'second');

function library(snippets: SnippetLibraryEntry[]): SnippetLibrary {
  return {
    snippets, invalid: [],
    limits: { max_file_bytes: 65536, max_definitions: 256, max_import_documents: 64 }, schema_version: 1
  };
}

function makeTemplate(overrides: Partial<LibraryTemplate> = {}): LibraryTemplate {
  return {
    type: 'qemu', key: 'iosv', source: 'builtin', name: 'IOSv', description: '', icon_type: 'router',
    cpu: 1, ram: 2048, ethernet: 4, console_type: 'telnet', cpulimit: 1, image_aliases: ['iosv'], images: [], ...overrides
  };
}

function savedEdit(): Record<string, unknown> {
  return JSON.parse(screen.getByTestId('saved-edit').textContent ?? 'null');
}

function checkbox(id: string): HTMLInputElement {
  return screen.getByTestId(`template-snippet-${id}`) as HTMLInputElement;
}

function row(id: string): HTMLLabelElement {
  return checkbox(id).closest('label') as HTMLLabelElement;
}

function listedIds(): string[] {
  return [...screen.getByTestId('template-snippets').querySelectorAll('input')].map(
    (input) => (input.dataset.testid as string).replace('template-snippet-', '')
  );
}

beforeEach(() => {
  listSnippetLibrary.mockReset();
  listSnippetLibrary.mockResolvedValue(library([RUNNING, STARTUP]));
});

describe('TemplateDialog console snippet allowlist', () => {
  it('lists the library with the template allowlist checked and explains the rule', async () => {
    render(TemplateDialogHarness, { props: { template: makeTemplate({ console_snippets: ['ios-startup-config'] }) } });
    await screen.findByTestId('template-snippet-ios-running-config');

    expect(listSnippetLibrary).toHaveBeenCalledTimes(1);
    expect(checkbox('ios-startup-config').checked).toBe(true);
    expect(checkbox('ios-running-config').checked).toBe(false);
    // One line per definition: its name, with the id and console on hover.
    expect(row('ios-running-config').textContent?.trim()).toBe('Capture running configuration');
    expect(row('ios-running-config')).toHaveAttribute('title', 'ios-running-config · primary console');
    expect(screen.getByTestId('template-snippets-help')).toHaveTextContent('Check the snippets to offer');
    expect(screen.getByTestId('template-snippets-help')).toHaveTextContent('turning on Show all');
    // Untouched: nothing to save.
    expect(screen.getByTestId('template-dialog-save')).toBeDisabled();
  });

  it('sends the changed allowlist in library order, then the removals, down to an empty list', async () => {
    render(TemplateDialogHarness, { props: { template: makeTemplate({ console_snippets: ['ios-startup-config'] }) } });
    await screen.findByTestId('template-snippet-ios-running-config');

    await fireEvent.click(checkbox('ios-running-config'));
    expect(screen.getByTestId('template-dialog-save')).toBeEnabled();
    await fireEvent.click(screen.getByTestId('template-dialog-save'));
    expect(savedEdit()).toEqual({ console_snippets: ['ios-running-config', 'ios-startup-config'] });

    await fireEvent.click(checkbox('ios-startup-config'));
    await fireEvent.click(screen.getByTestId('template-dialog-save'));
    expect(savedEdit()).toEqual({ console_snippets: ['ios-running-config'] });

    await fireEvent.click(checkbox('ios-running-config'));
    await fireEvent.click(screen.getByTestId('template-dialog-save'));
    expect(savedEdit()).toEqual({ console_snippets: [] });
  });

  it('re-checking the original set sends no field, order aside', async () => {
    // The server order differs from the library order: still the same set.
    render(TemplateDialogHarness, { props: { template: makeTemplate({ console_snippets: ['ios-startup-config', 'ios-running-config'] }) } });
    await screen.findByTestId('template-snippet-ios-running-config');

    expect(screen.getByTestId('template-dialog-save')).toBeDisabled();
    await fireEvent.click(checkbox('ios-running-config'));
    await fireEvent.click(checkbox('ios-running-config'));
    expect(screen.getByTestId('template-dialog-save')).toBeDisabled();

    await fireEvent.input(screen.getByTestId('template-dialog-ram'), { target: { value: '4096' } });
    await fireEvent.click(screen.getByTestId('template-dialog-save'));
    expect(savedEdit()).toEqual({ ram: 4096 });
  });

  it('names the console role of each definition', async () => {
    listSnippetLibrary.mockResolvedValue(library([AUX]));
    render(TemplateDialogHarness, { props: { template: makeTemplate() } });
    await screen.findByTestId('template-snippet-aux-config');

    expect(row('aux-config')).toHaveTextContent('Auxiliary port config');
    expect(row('aux-config')).toHaveTextContent('2nd console');
    expect(checkbox('aux-config').checked).toBe(false);
  });

  it('keeps an id the library no longer has visible and removable', async () => {
    listSnippetLibrary.mockResolvedValue(library([RUNNING]));
    render(TemplateDialogHarness, { props: { template: makeTemplate({ console_snippets: ['ghost', 'ios-running-config'] }) } });
    await screen.findByTestId('template-snippet-ghost');

    expect(row('ghost')).toHaveTextContent('ghost');
    expect(row('ghost')).toHaveTextContent('not in library');
    expect(checkbox('ghost').checked).toBe(true);
    // Still the same set: nothing to save.
    expect(screen.getByTestId('template-dialog-save')).toBeDisabled();

    await fireEvent.click(checkbox('ghost'));
    await fireEvent.click(screen.getByTestId('template-dialog-save'));
    expect(savedEdit()).toEqual({ console_snippets: ['ios-running-config'] });
  });

  it('shows loading, then the empty state of a library without definitions', async () => {
    let resolve!: (value: SnippetLibrary) => void;
    listSnippetLibrary.mockReturnValue(new Promise<SnippetLibrary>((done) => (resolve = done)));
    render(TemplateDialogHarness, { props: { template: makeTemplate() } });

    expect(await screen.findByTestId('template-snippets-loading')).toHaveAttribute('role', 'status');
    resolve(library([]));
    expect(await screen.findByTestId('template-snippets-empty')).toHaveTextContent('No snippet definitions have been added yet.');
    expect(screen.queryByTestId('template-snippets')).toBeNull();
  });

  it('reports a failed load, keeps the allowlist editable, and retries', async () => {
    listSnippetLibrary.mockRejectedValueOnce(new Error('Unable to reach the API.'));
    render(TemplateDialogHarness, { props: { template: makeTemplate({ console_snippets: ['ios-running-config'] }) } });

    expect(await screen.findByTestId('template-snippets-error')).toHaveTextContent('Unable to reach the API.');
    // The dialog keeps working: the current allowlist can still be changed.
    expect(screen.getByTestId('template-snippets')).not.toHaveTextContent('not in library');
    await fireEvent.click(checkbox('ios-running-config'));
    await fireEvent.click(screen.getByTestId('template-dialog-save'));
    expect(savedEdit()).toEqual({ console_snippets: [] });

    await fireEvent.click(screen.getByTestId('template-snippets-retry'));
    await screen.findByTestId('template-snippet-ios-startup-config');
    expect(screen.queryByTestId('template-snippets-error')).toBeNull();
  });

  it('lists the saved selections first in a scrolling box and keeps rows still while editing', async () => {
    listSnippetLibrary.mockResolvedValue(library([RUNNING, STARTUP, AUX]));
    render(TemplateDialogHarness, { props: { template: makeTemplate({ console_snippets: ['aux-config'] }) } });
    await screen.findByTestId('template-snippet-ios-running-config');

    expect(screen.getByTestId('template-snippets')).toHaveClass('max-h-40', 'overflow-y-auto');
    expect(listedIds()).toEqual(['aux-config', 'ios-running-config', 'ios-startup-config']);
    expect(screen.getByTestId('template-snippets-count')).toHaveTextContent('1 selected');

    await fireEvent.click(checkbox('ios-startup-config'));
    expect(listedIds()).toEqual(['aux-config', 'ios-running-config', 'ios-startup-config']);
    expect(screen.getByTestId('template-snippets-count')).toHaveTextContent('2 selected');
    await fireEvent.click(screen.getByTestId('template-dialog-save'));
    // Display order never leaks into the saved list.
    expect(savedEdit()).toEqual({ console_snippets: ['ios-startup-config', 'aux-config'] });
  });

  it('keeps edits made while the library is still loading', async () => {
    let resolve!: (value: SnippetLibrary) => void;
    listSnippetLibrary.mockReturnValue(new Promise<SnippetLibrary>((done) => (resolve = done)));
    render(TemplateDialogHarness, { props: { template: makeTemplate({ console_snippets: ['ios-running-config'] }) } });

    // The saved selection is on screen and editable before the list arrives.
    expect(await screen.findByTestId('template-snippets-loading')).toBeTruthy();
    expect(checkbox('ios-running-config').checked).toBe(true);
    expect(row('ios-running-config')).not.toHaveTextContent('not in library');
    await fireEvent.click(checkbox('ios-running-config'));
    await fireEvent.input(screen.getByTestId('template-dialog-ram'), { target: { value: '4096' } });

    resolve(library([RUNNING, STARTUP]));
    await screen.findByTestId('template-snippet-ios-startup-config');

    expect(screen.queryByTestId('template-snippets-loading')).toBeNull();
    expect(row('ios-running-config')).toHaveTextContent('Capture running configuration');
    expect(checkbox('ios-running-config').checked).toBe(false);
    expect((screen.getByTestId('template-dialog-ram') as HTMLInputElement).value).toBe('4096');
    await fireEvent.click(screen.getByTestId('template-dialog-save'));
    expect(savedEdit()).toEqual({ ram: 4096, console_snippets: [] });
  });

  it('tells definitions that share a name apart', async () => {
    listSnippetLibrary.mockResolvedValue(library([RUNNING, entry('my-running-config', RUNNING.name)]));
    render(TemplateDialogHarness, { props: { template: makeTemplate() } });
    await screen.findByTestId('template-snippet-my-running-config');

    expect(row('ios-running-config')).toHaveTextContent('ios-running-config');
    expect(row('my-running-config')).toHaveTextContent('my-running-config');
  });

  it('tolerates a malformed library response', async () => {
    listSnippetLibrary.mockResolvedValue({});
    render(TemplateDialogHarness, { props: { template: makeTemplate({ console_snippets: ['ios-running-config'] }) } });

    expect(await screen.findByTestId('template-snippet-ios-running-config')).toBeTruthy();
    expect(checkbox('ios-running-config').checked).toBe(true);
  });
});
