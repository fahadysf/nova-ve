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
import CollapsibleSectionPairHarness from './CollapsibleSectionPairHarness.svelte';

function details(): HTMLDetailsElement {
  return screen.getByTestId('section') as HTMLDetailsElement;
}

function header(): HTMLElement {
  return details().querySelector('summary') as HTMLElement;
}

/** A `toggle` event with no click behind it, as a script or the browser would fire it. */
async function deliverToggle(open: boolean): Promise<void> {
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

  it('opens on a click and tells the parent in the same task (#725)', async () => {
    render(CollapsibleSectionHarness);
    expect(screen.getByTestId('parent-open')).toHaveTextContent('false');

    // Nothing fires `toggle` here: the browser queues it as a task after the
    // click, so the parent must hear about the click from the click itself.
    await fireEvent.click(header());
    expect(details()).toHaveAttribute('open');
    expect(screen.getByLabelText('Delay')).toBeVisible();
    expect(screen.getByTestId('parent-open')).toHaveTextContent('true');

    await fireEvent.click(header());
    expect(details()).not.toHaveAttribute('open');
    expect(screen.getByTestId('parent-open')).toHaveTextContent('false');
  });

  it('keeps a clicked section open when another section changes before its toggle event arrives (#725)', async () => {
    render(CollapsibleSectionPairHarness);
    const advanced = screen.getByTestId('advanced') as HTMLDetailsElement;
    const detailsSection = screen.getByTestId('details') as HTMLDetailsElement;

    await fireEvent.click(detailsSection.querySelector('summary') as HTMLElement);
    expect(detailsSection).toHaveAttribute('open');

    // An async auto-open writes to the shared state, which re-runs every
    // section's bound write-back. Until #725 a click reached the state only
    // with its toggle event, a later task, so this closed the section again.
    await fireEvent.click(screen.getByRole('button', { name: 'Expand Advanced' }));
    // A toggle event that turns up after the click changes nothing.
    await fireEvent(detailsSection, new Event('toggle'));

    expect(advanced).toHaveAttribute('open');
    expect(detailsSection).toHaveAttribute('open');
    expect(screen.getByTestId('parent-open')).toHaveTextContent('advanced details');
  });

  it('follows a toggle event that arrives without a click, and the parent stays in charge', async () => {
    const { rerender } = render(CollapsibleSectionHarness);
    expect(screen.getByTestId('parent-open')).toHaveTextContent('false');

    await deliverToggle(true);
    expect(screen.getByTestId('parent-open')).toHaveTextContent('true');
    expect(details()).toHaveAttribute('open');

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
