// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * CollapsibleSection (#721): the parent owns the open state through
 * bind:open, the content stays in the DOM while collapsed, and the header
 * carries the hint, the description and the attention marker.
 */

import { fireEvent, render, screen, within } from '@testing-library/svelte';
import { describe, expect, it } from 'vitest';
import CollapsibleSectionHarness from './CollapsibleSectionHarness.svelte';

function details(): HTMLDetailsElement {
  return screen.getByTestId('section') as HTMLDetailsElement;
}

/** What a browser does for a click on the summary: flip `open`, then fire `toggle`. */
async function clickHeader(open: boolean): Promise<void> {
  details().open = open;
  await fireEvent(details(), new Event('toggle'));
}

describe('CollapsibleSection (#721)', () => {
  it('starts closed and keeps its content in the DOM', async () => {
    render(CollapsibleSectionHarness);

    expect(details()).not.toHaveAttribute('open');
    expect(screen.getByText('Advanced')).toBeVisible();
    expect(screen.getByLabelText('Delay')).not.toBeVisible();
  });

  it('follows the open prop', async () => {
    const { rerender } = render(CollapsibleSectionHarness);

    await rerender({ open: true });
    expect(details()).toHaveAttribute('open');
    expect(screen.getByLabelText('Delay')).toBeVisible();

    await rerender({ open: false });
    expect(details()).not.toHaveAttribute('open');
    expect(screen.getByLabelText('Delay')).not.toBeVisible();
  });

  it('writes a click back to the parent through bind:open', async () => {
    const { rerender } = render(CollapsibleSectionHarness);
    expect(screen.getByTestId('parent-open')).toHaveTextContent('false');

    await clickHeader(true);
    expect(screen.getByTestId('parent-open')).toHaveTextContent('true');
    expect(details()).toHaveAttribute('open');

    // The parent stays the source of truth.
    await rerender({ open: false });
    expect(details()).not.toHaveAttribute('open');
  });

  it('shows the hint, the description and the attention marker in its header', async () => {
    const { rerender } = render(CollapsibleSectionHarness);
    const summary = () => details().querySelector('summary') as HTMLElement;
    expect(summary().textContent).not.toContain('installed');
    expect(summary().textContent).not.toContain('Delay, interface naming');
    expect(within(summary()).queryByRole('img', { name: 'Needs attention' })).toBeNull();

    await rerender({ hint: 'installed', description: 'Delay, interface naming', attention: true });
    expect(within(summary()).getByText('installed')).toBeInTheDocument();
    expect(within(summary()).getByText('Delay, interface naming')).toBeInTheDocument();
    expect(within(summary()).getByRole('img', { name: 'Needs attention' })).toBeInTheDocument();
  });
});
