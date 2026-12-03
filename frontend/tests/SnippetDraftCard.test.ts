// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/** A snippet the assistant drafted (#564): an administrator saves it on purpose; anyone else copies the YAML. */

import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import SnippetDraftCard from '$lib/components/labs/SnippetDraftCard.svelte';

const createSnippetWithMessage = vi.fn();
const listSnippetLibrary = vi.fn();

vi.mock('$lib/services/consoleSnippets', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/services/consoleSnippets')>();
  return {
    ...actual,
    createSnippetWithMessage: (...args: unknown[]) => createSnippetWithMessage(...args),
    listSnippetLibrary: (...args: unknown[]) => listSnippetLibrary(...args)
  };
});

const draft = { yaml: 'version: 1\nid: show-clock\nname: Show clock\n', id: 'show-clock', name: 'Show clock' };

beforeEach(() => {
  vi.resetAllMocks();
  listSnippetLibrary.mockResolvedValue({ snippets: [] });
});

describe('SnippetDraftCard', () => {
  it('shows the YAML and saves it only when an administrator clicks', async () => {
    createSnippetWithMessage.mockResolvedValue({ id: 'show-clock', message: 'Snippet created.' });
    render(SnippetDraftCard, { props: { draft, isAdmin: true } });
    expect(screen.getByTestId('snippet-draft-yaml').textContent).toBe(draft.yaml);
    expect(createSnippetWithMessage).not.toHaveBeenCalled();
    expect(screen.queryByTestId('snippet-draft-copy')).toBeNull();
    await fireEvent.click(screen.getByTestId('snippet-draft-save'));
    await waitFor(() => expect(screen.getByTestId('snippet-draft-saved').textContent).toBe('Snippet created.'));
    expect(createSnippetWithMessage).toHaveBeenCalledWith(draft.yaml);
  });

  it('says why a save failed and lets the administrator try again', async () => {
    createSnippetWithMessage.mockRejectedValue(new Error('A built-in snippet cannot be replaced.'));
    render(SnippetDraftCard, { props: { draft, isAdmin: true } });
    await fireEvent.click(screen.getByTestId('snippet-draft-save'));
    expect((await screen.findByTestId('snippet-draft-error')).textContent).toContain('built-in');
    expect((screen.getByTestId('snippet-draft-save') as HTMLButtonElement).disabled).toBe(false);
  });

  it('offers a non-administrator only Copy YAML', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    render(SnippetDraftCard, { props: { draft, isAdmin: false } });
    expect(screen.queryByTestId('snippet-draft-save')).toBeNull();
    await fireEvent.click(screen.getByTestId('snippet-draft-copy'));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(draft.yaml));
    expect(createSnippetWithMessage).not.toHaveBeenCalled();
  });

  it('warns before replacing a custom snippet with the same id, then shows the server message', async () => {
    listSnippetLibrary.mockResolvedValue({ snippets: [{ id: 'show-clock', source: 'custom' }] });
    createSnippetWithMessage.mockResolvedValue({ id: 'show-clock', message: 'Snippet replaced.' });
    render(SnippetDraftCard, { props: { draft, isAdmin: true } });
    await fireEvent.click(screen.getByTestId('snippet-draft-save'));
    expect((await screen.findByTestId('snippet-draft-replace')).textContent).toContain('This replaces custom snippet show-clock.');
    expect(createSnippetWithMessage).not.toHaveBeenCalled();
    await fireEvent.click(screen.getByTestId('snippet-draft-save'));
    await waitFor(() => expect(screen.getByTestId('snippet-draft-saved').textContent).toBe('Snippet replaced.'));
    expect(createSnippetWithMessage).toHaveBeenCalledTimes(1);
  });

  it('does not warn for a built-in id, which the server refuses on its own', async () => {
    listSnippetLibrary.mockResolvedValue({ snippets: [{ id: 'show-clock', source: 'builtin' }] });
    createSnippetWithMessage.mockRejectedValue(new Error('Built-in snippets are read-only.'));
    render(SnippetDraftCard, { props: { draft, isAdmin: true } });
    await fireEvent.click(screen.getByTestId('snippet-draft-save'));
    expect((await screen.findByTestId('snippet-draft-error')).textContent).toContain('read-only');
    expect(screen.queryByTestId('snippet-draft-replace')).toBeNull();
  });
});
