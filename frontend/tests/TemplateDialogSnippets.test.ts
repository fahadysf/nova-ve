// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from '@testing-library/svelte';
import { expect, it, vi } from 'vitest';
import type { LibraryTemplate } from '$lib/types';
import TemplateDialogHarness from './TemplateDialogHarness.svelte';

const { listSnippetLibrary } = vi.hoisted(() => ({ listSnippetLibrary: vi.fn() }));

vi.mock('$lib/services/consoleSnippets', () => ({ listSnippetLibrary }));

it('edits a legacy template without loading or saving any snippet settings', async () => {
  const template: LibraryTemplate & { console_snippets: string[] } = {
    type: 'qemu', key: 'iosv', source: 'builtin', name: 'IOSv', description: '', icon_type: 'router',
    cpu: 1, ram: 2048, ethernet: 4, console_type: 'telnet', cpulimit: 1, image_aliases: ['iosv'], images: [],
    console_snippets: ['ios-running-config']
  };
  render(TemplateDialogHarness, { props: { template } });

  expect(screen.queryByText('Console snippets')).not.toBeInTheDocument();
  expect(listSnippetLibrary).not.toHaveBeenCalled();

  await fireEvent.input(screen.getByTestId('template-dialog-ram'), { target: { value: '4096' } });
  await fireEvent.click(screen.getByTestId('template-dialog-save'));
  expect(JSON.parse(screen.getByTestId('saved-edit').textContent ?? 'null')).toEqual({ ram: 4096 });
});
