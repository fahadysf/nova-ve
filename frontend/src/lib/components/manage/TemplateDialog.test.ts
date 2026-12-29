// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from '@testing-library/svelte';
import { describe, expect, it, vi } from 'vitest';
import TemplateDialog from './TemplateDialog.svelte';
import type { LibraryTemplate } from '$lib/types';

const TEMPLATE: LibraryTemplate = {
  type: 'qemu',
  key: 'vmxvcp',
  source: 'builtin',
  name: 'Juniper vMX VCP',
  description: 'Juniper vMX Virtual Control Plane (VCP)',
  icon_type: 'router',
  cpu: 1,
  ram: 2048,
  ethernet: 2,
  console_type: 'telnet',
  second_console: null,
  cpulimit: 1,
  image_aliases: ['vmxvcp-*'],
  capabilities: { machine: 'pc', hotplug: false, max_nics: 8 },
  extras: {},
  images: [],
};

function renderDialog(template: LibraryTemplate = TEMPLATE) {
  const onSave = vi.fn();
  render(TemplateDialog, {
    props: { template },
    events: {
      save: (event: CustomEvent) => onSave(event.detail),
      close: () => undefined,
    },
  });
  return onSave;
}

describe('TemplateDialog setup notes (#731)', () => {
  it('sends no setup_notes change when the field is untouched', () => {
    renderDialog();
    // Nothing changed anywhere, so the dialog has nothing to save; in
    // particular an absent setup_notes must not be sent as "".
    expect((screen.getByTestId('template-dialog-save') as HTMLButtonElement).disabled).toBe(true);
  });

  it('sends only the edited setup notes on save', async () => {
    const onSave = renderDialog();
    await fireEvent.input(screen.getByTestId('template-dialog-setup-notes'), {
      target: { value: 'Connect em1 to em1.\nConfigure on the VCP.' },
    });

    await fireEvent.click(screen.getByTestId('template-dialog-save'));

    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onSave.mock.calls[0][0].edit).toEqual({
      setup_notes: 'Connect em1 to em1.\nConfigure on the VCP.',
    });
  });

  it('sends an empty setup_notes when existing notes are cleared', async () => {
    const onSave = renderDialog({ ...TEMPLATE, setup_notes: 'Existing guidance.' });
    await fireEvent.input(screen.getByTestId('template-dialog-setup-notes'), {
      target: { value: '' },
    });

    await fireEvent.click(screen.getByTestId('template-dialog-save'));

    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onSave.mock.calls[0][0].edit).toEqual({ setup_notes: '' });
  });
});
