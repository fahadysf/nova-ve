// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { cleanup, render, screen } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('@xyflow/svelte', async () => ({
  ViewportPortal: (await import('./mocks/SlotStub.svelte')).default
}));

import AnnotationLayer from '$lib/components/canvas/AnnotationLayer.svelte';

afterEach(cleanup);

describe('AnnotationLayer', () => {
  it('renders each note as text at its canvas position', () => {
    render(AnnotationLayer, {
      notes: [{ id: 1, text: 'Core <b>site</b>\nVLAN 10', left: 40, top: -8 }]
    });

    const note = screen.getByTestId('canvas-annotation');
    expect(note.textContent).toBe('Core <b>site</b>\nVLAN 10');
    expect(note.children).toHaveLength(0);
    expect(note.getAttribute('style')).toContain('left: 40px');
    expect(note.getAttribute('style')).toContain('top: -8px');
  });

  it('adds nothing to a lab without notes', () => {
    render(AnnotationLayer, { notes: [] });

    expect(screen.queryByTestId('canvas-annotation')).toBeNull();
  });
});
