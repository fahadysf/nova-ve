// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Snippet library page (#429) — /library/snippets, administrators only:
 *
 * 1. lists built-in and custom definitions with console role, images,
 *    variables, steps, revision, the templates that allow them, and the
 *    server's limits; search and the source filter narrow the list;
 * 2. built-ins are read-only (View, Export) while custom definitions also
 *    offer Edit and Delete;
 * 3. create and edit go through a YAML editor that refuses an empty or
 *    oversized definition locally and shows the server's refusal inline;
 * 4. delete and invalid-file removal sit behind a confirmation;
 * 5. import takes a YAML file plus an explicit replace choice, all-or-nothing;
 * 6. definition files that failed validation are listed, exportable, and only
 *    a custom one can be removed;
 * 7. load failures expose Retry; non-administrators get a notice and no requests.
 */

import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const listSnippetLibrary = vi.fn();
const loadSnippet = vi.fn();
const saveSnippet = vi.fn();
const deleteSnippet = vi.fn();
const importSnippets = vi.fn();
const deleteInvalidSnippet = vi.fn();

vi.mock('$lib/services/consoleSnippets', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/consoleSnippets')>();
  return {
    ...actual,
    // Export URLs stay real so the links are checked against actual paths.
    listSnippetLibrary: (...args: unknown[]) => listSnippetLibrary(...args),
    loadSnippet: (...args: unknown[]) => loadSnippet(...args),
    saveSnippet: (...args: unknown[]) => saveSnippet(...args),
    deleteSnippet: (...args: unknown[]) => deleteSnippet(...args),
    importSnippets: (...args: unknown[]) => importSnippets(...args),
    deleteInvalidSnippet: (...args: unknown[]) => deleteInvalidSnippet(...args),
  };
});

import SnippetsPage from '../../src/routes/(shell)/library/snippets/+page.svelte';
import { NAV_SECTIONS } from '$lib/components/shell/nav';
import { NEW_SNIPPET_YAML } from '$lib/services/snippetLibrary';
import { toastStore } from '$lib/stores/toasts';
import { authStore } from '$lib/stores/session';
import type { SnippetLibrary, SnippetLibraryDetail, SnippetLibraryEntry, SnippetLibraryInvalid, SnippetVariable } from '$lib/types';

function variable(name: string, defaultValue: string | null): SnippetVariable {
  return {
    name,
    type: 'string',
    description: 'Interface name as entered on the device',
    default: defaultValue,
    required: defaultValue === null,
    min: null,
    max: null,
    min_length: null,
    max_length: null,
    pattern: null
  };
}

const BUILTIN: SnippetLibraryEntry = {
  id: 'ios-running-config',
  name: 'Capture running configuration',
  description: 'Running configuration as the CLI shows it',
  console: 'primary',
  images: ['iosv*', 'csr1000v*'],
  source: 'builtin',
  revision: '0123456789abcdef',
  variables: [],
  captures: ['running-config'],
  step_count: 4,
  read_only: true,
  updated_iso: null,
  used_by: [{ type: 'qemu', key: 'iosv', name: 'IOSv' }]
};

const CUSTOM: SnippetLibraryEntry = {
  id: 'ios-interface-config',
  name: 'Capture interface configuration',
  description: null,
  console: 'second',
  images: null,
  source: 'custom',
  revision: 'fedcba9876543210',
  variables: [variable('interface', 'GigabitEthernet0/0')],
  captures: ['interface-config'],
  step_count: 2,
  read_only: false,
  updated_iso: '2026-11-29T09:00:00Z',
  used_by: []
};

const INVALID: SnippetLibraryInvalid[] = [
  { filename: 'broken.yml', source: 'custom', reason: 'steps[1]: unknown key "capture_as"' },
  { filename: 'legacy.yml', source: 'builtin', reason: 'prompt: must be a valid regular expression' }
];

function library(snippets: SnippetLibraryEntry[] = [BUILTIN, CUSTOM], invalid: SnippetLibraryInvalid[] = INVALID): SnippetLibrary {
  return {
    snippets,
    invalid,
    limits: { max_file_bytes: 65536, max_definitions: 256, max_import_documents: 64 },
    schema_version: 1
  };
}

function detail(entry: SnippetLibraryEntry, yaml: string): SnippetLibraryDetail {
  return { ...entry, yaml };
}

const CUSTOM_YAML = 'version: 1\nid: ios-interface-config\nname: Capture interface configuration\n';

let toast: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  authStore.setUser({ username: 'admin', role: 'admin', email: '', name: '' } as never);
  listSnippetLibrary.mockReset();
  listSnippetLibrary.mockResolvedValue(library());
  loadSnippet.mockReset();
  loadSnippet.mockResolvedValue(detail(CUSTOM, CUSTOM_YAML));
  saveSnippet.mockReset();
  deleteSnippet.mockReset();
  deleteSnippet.mockResolvedValue(undefined);
  importSnippets.mockReset();
  deleteInvalidSnippet.mockReset();
  deleteInvalidSnippet.mockResolvedValue(undefined);
  toast = vi.spyOn(toastStore, 'push').mockImplementation(() => {});
});

afterEach(() => {
  toast.mockRestore();
});

const row = (id: string) => screen.getByTestId(`snippet-row-${id}`);
const editor = () => screen.getByTestId('snippet-dialog');

describe('Library Snippets page (#429)', () => {
  it('adds an admin-only Snippets entry to the Library nav section', () => {
    const libraryNav = NAV_SECTIONS.find((section) => section.title === 'Library');
    expect(libraryNav?.adminOnly).toBe(true);
    const entry = libraryNav?.items.find((item) => item.href === '/library/snippets');
    expect(entry?.label).toBe('Snippets');
  });

  it('lists built-in and custom definitions with what they declare and what allows them', async () => {
    render(SnippetsPage);
    await screen.findByTestId('snippet-row-ios-running-config');

    const builtin = within(row('ios-running-config'));
    expect(builtin.getByText('Capture running configuration')).toBeInTheDocument();
    expect(builtin.getByText('ios-running-config')).toBeInTheDocument();
    expect(builtin.getByText('Running configuration as the CLI shows it')).toBeInTheDocument();
    expect(builtin.getByText('Primary console')).toBeInTheDocument();
    expect(builtin.getByText('iosv*, csr1000v*')).toBeInTheDocument();
    expect(builtin.getByText('Built-in')).toBeInTheDocument();
    expect(builtin.getByTitle('Captures: running-config')).toHaveTextContent('4 · 1 capture');
    // Allowed-by chips carry the template name; type and key live in the title.
    expect(builtin.getByText('IOSv')).toHaveAttribute('title', 'template iosv (qemu)');
    expect(builtin.queryByTestId('snippet-edit-ios-running-config')).toBeNull();
    expect(builtin.queryByTestId('snippet-delete-ios-running-config')).toBeNull();

    const custom = within(row('ios-interface-config'));
    expect(custom.getByText('Second console')).toBeInTheDocument();
    expect(custom.getByText('any image')).toBeInTheDocument();
    // A variable with a default reads "name=default".
    expect(custom.getByText('interface=GigabitEthernet0/0')).toBeInTheDocument();
    expect(custom.getByText('Custom')).toBeInTheDocument();
    expect(custom.getByText('no template')).toBeInTheDocument();
    expect(custom.getByTestId('snippet-edit-ios-interface-config')).toBeInTheDocument();
    expect(custom.getByTestId('snippet-delete-ios-interface-config')).toBeInTheDocument();

    expect(screen.getByTestId('snippets-limits')).toHaveTextContent('up to 256 custom definitions, 64 KiB per file, 64 documents per import');
    expect(screen.getByTestId('snippets-help')).toHaveTextContent(/Templates allow snippets individually/);
    expect(listSnippetLibrary).toHaveBeenCalledTimes(1);
  });

  it('filters by search and by source', async () => {
    render(SnippetsPage);
    await screen.findByTestId('snippet-row-ios-running-config');

    await fireEvent.input(screen.getByTestId('snippets-search'), { target: { value: 'interface' } });
    expect(screen.queryByTestId('snippet-row-ios-running-config')).toBeNull();
    expect(screen.getByTestId('snippet-row-ios-interface-config')).toBeInTheDocument();

    await fireEvent.input(screen.getByTestId('snippets-search'), { target: { value: 'nothing-here' } });
    expect(screen.getByTestId('snippets-empty')).toHaveTextContent('No snippets match these filters.');

    await fireEvent.input(screen.getByTestId('snippets-search'), { target: { value: '' } });
    await fireEvent.change(screen.getByTestId('snippets-source-filter'), { target: { value: 'builtin' } });
    expect(screen.getByTestId('snippet-row-ios-running-config')).toBeInTheDocument();
    expect(screen.queryByTestId('snippet-row-ios-interface-config')).toBeNull();

    await fireEvent.change(screen.getByTestId('snippets-source-filter'), { target: { value: 'custom' } });
    expect(screen.queryByTestId('snippet-row-ios-running-config')).toBeNull();
  });

  it('exports one definition or the whole library through same-origin downloads', async () => {
    render(SnippetsPage);
    await screen.findByTestId('snippet-row-ios-running-config');

    expect(screen.getByTestId('snippet-export-ios-running-config')).toHaveAttribute('href', '/api/library/snippets/ios-running-config/export');
    expect(screen.getByTestId('snippets-export-all')).toHaveAttribute('href', '/api/library/snippets/export');
  });

  it('creates a custom definition from the YAML editor after a local check', async () => {
    const created = detail({ ...CUSTOM, id: 'my-snippet', name: 'My snippet' }, NEW_SNIPPET_YAML);
    saveSnippet.mockResolvedValue(created);
    render(SnippetsPage);
    await screen.findByTestId('snippet-row-ios-running-config');

    await fireEvent.click(screen.getByTestId('snippets-new'));
    const textarea = screen.getByTestId('snippet-dialog-yaml') as HTMLTextAreaElement;
    expect(textarea.value).toBe(NEW_SNIPPET_YAML);
    expect(textarea).toHaveFocus();
    expect(screen.getByTestId('snippet-dialog-save')).toHaveTextContent('Create snippet');

    // Nothing to save yet: refused here, the server is not asked.
    await fireEvent.input(textarea, { target: { value: '   ' } });
    await fireEvent.click(screen.getByTestId('snippet-dialog-save'));
    expect(await screen.findByTestId('snippet-dialog-problem')).toHaveTextContent('Paste a snippet definition in YAML.');
    expect(textarea).toHaveAttribute('aria-invalid', 'true');
    expect(saveSnippet).not.toHaveBeenCalled();

    // Larger than the server accepts: also refused before it leaves the browser.
    await fireEvent.input(textarea, { target: { value: 'a'.repeat(65537) } });
    await fireEvent.click(screen.getByTestId('snippet-dialog-save'));
    expect(screen.getByTestId('snippet-dialog-problem')).toHaveTextContent('The definition is larger than the 64 KiB limit.');
    expect(saveSnippet).not.toHaveBeenCalled();

    await fireEvent.input(textarea, { target: { value: NEW_SNIPPET_YAML } });
    await fireEvent.click(screen.getByTestId('snippet-dialog-save'));
    await waitFor(() => expect(saveSnippet).toHaveBeenCalledWith(null, NEW_SNIPPET_YAML));
    await waitFor(() => expect(screen.queryByTestId('snippet-dialog')).toBeNull());
    expect(toast).toHaveBeenCalledWith('Snippet my-snippet created.', 'success');
    expect(listSnippetLibrary).toHaveBeenCalledTimes(2);
  });

  it('shows the server’s rejection inside the editor and keeps the draft', async () => {
    saveSnippet.mockRejectedValue(new Error('id: "my snippet" must match ^[a-z0-9][a-z0-9-]{0,63}$.'));
    render(SnippetsPage);
    await screen.findByTestId('snippet-row-ios-running-config');

    await fireEvent.click(screen.getByTestId('snippets-new'));
    const textarea = screen.getByTestId('snippet-dialog-yaml') as HTMLTextAreaElement;
    await fireEvent.input(textarea, { target: { value: 'version: 1\nid: my snippet\n' } });
    await fireEvent.click(screen.getByTestId('snippet-dialog-save'));

    expect(await screen.findByTestId('snippet-dialog-error')).toHaveTextContent('id: "my snippet" must match');
    expect(textarea.value).toBe('version: 1\nid: my snippet\n');
    expect(toast).not.toHaveBeenCalled();
    expect(listSnippetLibrary).toHaveBeenCalledTimes(1);
  });

  it('edits a custom definition with its stored YAML', async () => {
    render(SnippetsPage);
    await screen.findByTestId('snippet-row-ios-interface-config');

    // A real click focuses the button first; the editor gives that focus back when it closes.
    screen.getByTestId('snippet-edit-ios-interface-config').focus();
    await fireEvent.click(screen.getByTestId('snippet-edit-ios-interface-config'));
    expect(loadSnippet).toHaveBeenCalledWith('ios-interface-config');
    const textarea = (await screen.findByTestId('snippet-dialog-yaml')) as HTMLTextAreaElement;
    expect(textarea.value).toBe(CUSTOM_YAML);
    expect(editor()).toHaveTextContent('Edit snippet ios-interface-config');
    expect(screen.getByTestId('snippet-dialog-revision')).toHaveTextContent('fedcba9876543210');
    expect(screen.getByTestId('snippet-dialog-save')).toHaveTextContent('Save snippet');

    const changed = `${CUSTOM_YAML}description: One interface\n`;
    saveSnippet.mockResolvedValue(detail({ ...CUSTOM, description: 'One interface' }, changed));
    await fireEvent.input(textarea, { target: { value: changed } });
    await fireEvent.click(screen.getByTestId('snippet-dialog-save'));

    await waitFor(() => expect(saveSnippet).toHaveBeenCalledWith('ios-interface-config', changed));
    await waitFor(() => expect(screen.queryByTestId('snippet-dialog')).toBeNull());
    expect(toast).toHaveBeenCalledWith('Snippet ios-interface-config updated.', 'success');
    // Focus returns to the control that opened the editor.
    await waitFor(() => expect(screen.getByTestId('snippet-edit-ios-interface-config')).toHaveFocus());
  });

  it('views a built-in definition read-only', async () => {
    loadSnippet.mockResolvedValue(detail(BUILTIN, 'version: 1\nid: ios-running-config\n'));
    render(SnippetsPage);
    await screen.findByTestId('snippet-row-ios-running-config');

    screen.getByTestId('snippet-view-ios-running-config').focus();
    await fireEvent.click(screen.getByTestId('snippet-view-ios-running-config'));
    const textarea = (await screen.findByTestId('snippet-dialog-yaml')) as HTMLTextAreaElement;
    expect(textarea).toHaveAttribute('readonly');
    expect(textarea).toHaveFocus();
    expect(editor()).toHaveTextContent('View snippet ios-running-config');
    expect(screen.queryByTestId('snippet-dialog-save')).toBeNull();
    expect(screen.getByTestId('snippet-dialog-help')).toHaveTextContent('Built-in snippets are read-only');

    // The viewer holds keyboard focus: Tab cycles inside the dialog…
    const close = screen.getByTestId('snippet-dialog-close');
    const cancel = screen.getByTestId('snippet-dialog-cancel');
    close.focus();
    await fireEvent.keyDown(close, { key: 'Tab', shiftKey: true });
    expect(cancel).toHaveFocus();
    await fireEvent.keyDown(cancel, { key: 'Tab' });
    expect(close).toHaveFocus();

    // …and Escape, wherever it is pressed inside, closes without saving anything.
    textarea.focus();
    await fireEvent.keyDown(textarea, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByTestId('snippet-dialog')).toBeNull());
    expect(saveSnippet).not.toHaveBeenCalled();
    // Focus goes back to the control that opened the viewer.
    await waitFor(() => expect(screen.getByTestId('snippet-view-ios-running-config')).toHaveFocus());
  });

  it('deletes a custom definition only after confirmation', async () => {
    render(SnippetsPage);
    await screen.findByTestId('snippet-row-ios-interface-config');

    await fireEvent.click(screen.getByTestId('snippet-delete-ios-interface-config'));
    const confirm = screen.getByTestId('snippet-delete-confirm-dialog');
    expect(confirm).toHaveTextContent('Delete snippet ios-interface-config?');
    expect(confirm).toHaveTextContent('Past runs keep their saved output');

    await fireEvent.click(screen.getByTestId('snippet-delete-confirm-cancel'));
    expect(screen.queryByTestId('snippet-delete-confirm-dialog')).toBeNull();
    expect(deleteSnippet).not.toHaveBeenCalled();

    await fireEvent.click(screen.getByTestId('snippet-delete-ios-interface-config'));
    await fireEvent.click(screen.getByTestId('snippet-delete-confirm-confirm'));
    await waitFor(() => expect(deleteSnippet).toHaveBeenCalledWith('ios-interface-config'));
    await waitFor(() => expect(listSnippetLibrary).toHaveBeenCalledTimes(2));
    expect(toast).toHaveBeenCalledWith('Snippet ios-interface-config deleted.', 'success');
  });

  it('imports a YAML file only once a file is chosen, with the replace choice sent along', async () => {
    importSnippets.mockResolvedValue({ imported: ['one', 'two'] });
    render(SnippetsPage);
    await screen.findByTestId('snippet-row-ios-running-config');

    await fireEvent.click(screen.getByTestId('snippets-import'));
    expect(screen.getByTestId('snippet-import-file')).toHaveFocus();
    expect(screen.getByTestId('snippet-import-submit')).toBeDisabled();

    // An empty or oversized file is refused here, before anything is uploaded.
    await fireEvent.change(screen.getByTestId('snippet-import-file'), {
      target: { files: [new File([''], 'empty.yml', { type: 'application/x-yaml' })] }
    });
    expect(await screen.findByTestId('snippet-import-problem')).toHaveTextContent('Choose a non-empty YAML file.');
    expect(screen.getByTestId('snippet-import-submit')).toBeDisabled();
    await fireEvent.change(screen.getByTestId('snippet-import-file'), {
      target: { files: [new File([new Uint8Array(65537)], 'big.yml', { type: 'application/x-yaml' })] }
    });
    expect(screen.getByTestId('snippet-import-problem')).toHaveTextContent('Imports must be 64 KiB or smaller.');
    expect(importSnippets).not.toHaveBeenCalled();

    const file = new File(['version: 1\n---\nversion: 1\n'], 'snippets.yml', { type: 'application/x-yaml' });
    await fireEvent.change(screen.getByTestId('snippet-import-file'), { target: { files: [file] } });
    expect(screen.queryByTestId('snippet-import-problem')).toBeNull();
    await fireEvent.click(screen.getByTestId('snippet-import-overwrite'));
    expect(screen.getByTestId('snippet-import-submit')).toBeEnabled();

    await fireEvent.click(screen.getByTestId('snippet-import-submit'));
    await waitFor(() => expect(importSnippets).toHaveBeenCalledWith(expect.objectContaining({ name: 'snippets.yml' }), true));
    await waitFor(() => expect(screen.queryByTestId('snippet-import-dialog')).toBeNull());
    expect(toast).toHaveBeenCalledWith('Imported 2 snippets: one, two (replaced existing).', 'success');
    expect(listSnippetLibrary).toHaveBeenCalledTimes(2);
  });

  it('keeps the import dialog open with the reason when the file is rejected', async () => {
    importSnippets.mockRejectedValue(new Error('Document 2: "id" is required. Nothing was imported.'));
    render(SnippetsPage);
    await screen.findByTestId('snippet-row-ios-running-config');

    await fireEvent.click(screen.getByTestId('snippets-import'));
    await fireEvent.change(screen.getByTestId('snippet-import-file'), {
      target: { files: [new File(['x: 1'], 'bad.yml', { type: 'application/x-yaml' })] }
    });
    await fireEvent.click(screen.getByTestId('snippet-import-submit'));

    expect(await screen.findByTestId('snippet-import-error')).toHaveTextContent('Nothing was imported.');
    expect(screen.getByTestId('snippet-import-file')).toBeInTheDocument();
    expect(toast).not.toHaveBeenCalled();
    expect(listSnippetLibrary).toHaveBeenCalledTimes(1);
  });

  it('lists definition files that failed validation, and removes only a custom one', async () => {
    render(SnippetsPage);
    const section = await screen.findByTestId('snippets-invalid');
    expect(section).toHaveTextContent('Unavailable definition files (2)');

    const broken = screen.getByTestId('snippet-invalid-row-broken.yml');
    expect(screen.getByTestId('snippet-invalid-reason-broken.yml')).toHaveTextContent('steps[1]: unknown key "capture_as"');
    expect(within(broken).getByTestId('snippet-invalid-export-broken.yml')).toHaveAttribute(
      'href',
      '/api/library/snippets/files/broken.yml/export'
    );
    expect(within(broken).getByTestId('snippet-invalid-delete-broken.yml')).toBeInTheDocument();

    // A built-in file cannot be deleted; it can only be inspected.
    const legacy = screen.getByTestId('snippet-invalid-row-legacy.yml');
    expect(within(legacy).getByTestId('snippet-invalid-export-legacy.yml')).toHaveAttribute(
      'href',
      '/api/library/snippets/files/legacy.yml/export'
    );
    expect(within(legacy).queryByTestId('snippet-invalid-delete-legacy.yml')).toBeNull();

    await fireEvent.click(within(broken).getByTestId('snippet-invalid-delete-broken.yml'));
    expect(screen.getByTestId('snippet-invalid-delete-confirm-dialog')).toHaveTextContent('Delete broken.yml?');
    await fireEvent.click(screen.getByTestId('snippet-invalid-delete-confirm-cancel'));
    expect(deleteInvalidSnippet).not.toHaveBeenCalled();

    await fireEvent.click(within(broken).getByTestId('snippet-invalid-delete-broken.yml'));
    await fireEvent.click(screen.getByTestId('snippet-invalid-delete-confirm-confirm'));
    await waitFor(() => expect(deleteInvalidSnippet).toHaveBeenCalledWith('broken.yml'));
    await waitFor(() => expect(listSnippetLibrary).toHaveBeenCalledTimes(2));
    expect(toast).toHaveBeenCalledWith('Removed broken.yml.', 'success');
  });

  it('hides the unavailable-files section when every file loaded', async () => {
    listSnippetLibrary.mockResolvedValue(library([BUILTIN], []));
    render(SnippetsPage);
    await screen.findByTestId('snippet-row-ios-running-config');
    expect(screen.queryByTestId('snippets-invalid')).toBeNull();
  });

  it('shows an action failure inline and leaves the library on screen', async () => {
    deleteSnippet.mockRejectedValue(new Error('Snippet is still allowed by a template.'));
    render(SnippetsPage);
    await screen.findByTestId('snippet-row-ios-interface-config');

    await fireEvent.click(screen.getByTestId('snippet-delete-ios-interface-config'));
    await fireEvent.click(screen.getByTestId('snippet-delete-confirm-confirm'));

    expect(await screen.findByTestId('snippets-action-error')).toHaveTextContent('Snippet is still allowed by a template.');
    expect(toast).not.toHaveBeenCalled();
    expect(screen.getByTestId('snippet-row-ios-interface-config')).toBeInTheDocument();
  });

  it('exposes a load error with Retry', async () => {
    listSnippetLibrary.mockRejectedValueOnce(new Error('Unable to reach the API.'));
    render(SnippetsPage);

    expect(await screen.findByRole('alert')).toHaveTextContent('Unable to reach the API.');
    expect(screen.queryByTestId('snippet-row-ios-running-config')).toBeNull();

    await fireEvent.click(screen.getByTestId('snippets-retry'));
    expect(await screen.findByTestId('snippet-row-ios-running-config')).toBeInTheDocument();
  });

  it('reports the loading state and explains an empty library', async () => {
    listSnippetLibrary.mockReturnValueOnce(new Promise(() => {}));
    const first = render(SnippetsPage);
    expect(await screen.findByTestId('snippets-loading')).toBeInTheDocument();
    first.unmount();

    listSnippetLibrary.mockResolvedValue(library([], []));
    render(SnippetsPage);
    const empty = await screen.findByTestId('snippets-empty');
    expect(empty).toHaveTextContent('No snippet definitions yet');
    expect(empty).toHaveTextContent(/New snippet/);
  });

  it('offers a non-administrator a notice and makes no requests', async () => {
    authStore.setUser({ username: 'trainee', role: 'user', email: '', name: '' } as never);
    render(SnippetsPage);

    expect(await screen.findByTestId('snippets-forbidden')).toHaveTextContent('managed by administrators');
    expect(listSnippetLibrary).not.toHaveBeenCalled();
    expect(screen.queryByTestId('snippets-new')).toBeNull();
    expect(screen.queryByTestId('snippets-import')).toBeNull();
    expect(screen.queryByTestId('snippets-table')).toBeNull();
  });
});
