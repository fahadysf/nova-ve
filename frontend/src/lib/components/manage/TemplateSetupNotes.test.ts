// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { render, screen } from '@testing-library/svelte';
import { describe, expect, it } from 'vitest';
import TemplateSetupNotes from './TemplateSetupNotes.svelte';

describe('TemplateSetupNotes (#731)', () => {
  it('renders the notes with line breaks preserved', () => {
    render(TemplateSetupNotes, {
      props: { notes: 'Connect VCP em1 to VFP em1.\nConfigure on the VCP.' },
    });

    const block = screen.getByTestId('template-setup-notes');
    expect(block.textContent).toContain('Setup notes');
    expect(block.textContent).toContain('Connect VCP em1 to VFP em1.');
    expect(block.textContent).toContain('Configure on the VCP.');
    expect(block.querySelector('.whitespace-pre-line')).not.toBeNull();
  });

  it('renders nothing when the template has no notes', () => {
    render(TemplateSetupNotes, { props: { notes: undefined } });
    expect(screen.queryByTestId('template-setup-notes')).toBeNull();
  });

  it('renders nothing for blank notes', () => {
    render(TemplateSetupNotes, { props: { notes: '  \n  ' } });
    expect(screen.queryByTestId('template-setup-notes')).toBeNull();
  });
});
