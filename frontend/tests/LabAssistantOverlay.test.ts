// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Canvas preview of a lab assistant plan (#438): dashed ghosts in the canvas'
 * own coordinates. A new lab is drawn beside the lab on screen, never over it;
 * a layout plan draws each moved object where it goes, with a trail from where
 * it is. The layer is visual only.
 */

import { render, screen } from '@testing-library/svelte';
import { describe, expect, it } from 'vitest';
import LabAssistantOverlayHarness from './LabAssistantOverlayHarness.svelte';
import { editPlan, layoutPlan, plan } from './labAssistantFixtures';

describe('LabAssistantOverlay', () => {
  it('draws every proposed node and connection, and only visible networks', () => {
    render(LabAssistantOverlayHarness, { props: { plan: plan() } });
    const overlay = screen.getByTestId('lab-assistant-overlay');
    expect(overlay).toHaveAttribute('aria-hidden', 'true');
    expect(overlay).toHaveClass('pointer-events-none');
    expect(screen.getByTestId('lab-assistant-overlay-title')).toHaveTextContent('Proposed new lab: Routing exercise');
    const nodes = screen.getAllByTestId('lab-assistant-overlay-node');
    const lines = (element: Element) => Array.from(element.querySelectorAll('text')).map((text) => text.textContent);
    expect(nodes.map(lines)).toEqual([
      ['Router A', 'qemu · router-1.0'],
      ['Router B', 'qemu · router-1.0']
    ]);
    expect(nodes[0].getAttribute('transform')).toBe('translate(48, 96)');
    expect(screen.getAllByTestId('lab-assistant-overlay-network')).toHaveLength(1);
    expect(screen.getByTestId('lab-assistant-overlay-network')).toHaveTextContent('Student LAN');
    const links = screen.getByTestId('lab-assistant-overlay-svg').querySelectorAll('line');
    expect(links).toHaveLength(2);
    expect(links[0].querySelector('title')).toHaveTextContent('Router A eth0 ↔ Router B eth0');
  });

  it('uses the shared viewport transform and shifts a new lab beside the current one', () => {
    const view = render(LabAssistantOverlayHarness, { props: { plan: plan() } });
    const group = () => screen.getByTestId('lab-assistant-overlay-svg').querySelector('g');
    expect(group()?.getAttribute('transform')).toBe('translate(0, 0) scale(1)');
    expect(screen.getAllByTestId('lab-assistant-overlay-node')[0].getAttribute('transform')).toBe('translate(48, 96)');

    view.rerender({ props: { plan: plan(), currentNodes: [{ left: 600, top: 40, width: '180' }] } });
    expect(screen.getAllByTestId('lab-assistant-overlay-node')[0].getAttribute('transform')).toBe(
      'translate(1068, 96)'
    );
  });

  it('draws a layout plan where each object goes, with a trail from where it is', () => {
    // The lab on screen holds R1 where the plan found it; a layout is not shifted.
    render(LabAssistantOverlayHarness, { props: { plan: layoutPlan(), currentNodes: [{ left: 10, top: 10, width: '0' }] } });
    expect(screen.getByTestId('lab-assistant-overlay-title')).toHaveTextContent('Proposed layout changes: Existing');
    const lines = (element: Element) => Array.from(element.querySelectorAll('text')).map((text) => text.textContent);
    const [node] = screen.getAllByTestId('lab-assistant-overlay-node');
    expect(node.getAttribute('transform')).toBe('translate(240, 120)');
    expect(lines(node)).toEqual(['R1', 'from 10,10']);
    const network = screen.getByTestId('lab-assistant-overlay-network');
    expect(network.getAttribute('transform')).toBe('translate(400, 400)');
    expect(lines(network)).toEqual(['LAN']);
    const trails = screen.getAllByTestId('lab-assistant-overlay-trail');
    expect(trails.map((trail) => trail.querySelector('title')?.textContent)).toEqual([
      'R1: 10,10 → 240,120',
      'LAN: 150,200 → 400,400'
    ]);
    // From the centre of where the object is to the centre of where it goes.
    expect(['x1', 'y1', 'x2', 'y2'].map((name) => trails[0].getAttribute(name))).toEqual(['95', '39', '325', '149']);
    expect(['x1', 'y1', 'x2', 'y2'].map((name) => trails[1].getAttribute(name))).toEqual(['178', '228', '428', '428']);
  });

  it('draws an edit plan in place, saying and crossing out what is removed', () => {
    render(LabAssistantOverlayHarness, { props: { plan: editPlan() } });
    expect(screen.getByTestId('lab-assistant-overlay-title')).toHaveTextContent('Proposed lab changes: Existing');
    const nodes = screen.getAllByTestId('lab-assistant-overlay-node');
    expect(nodes.map((node) => [node.getAttribute('data-tone'), node.getAttribute('transform')])).toEqual([
      ['remove', 'translate(600, 10)'],
      ['add', 'translate(240, 300)'],
      ['rename', 'translate(300, 10)']
    ]);
    expect(nodes[0]).toHaveTextContent('− remove');
    expect(nodes[0].querySelectorAll('line')).toHaveLength(1);
    expect(nodes[2]).toHaveTextContent('renamed from R2');
    const links = screen.getAllByTestId('lab-assistant-overlay-link');
    expect(links.map((link) => link.getAttribute('data-tone'))).toEqual(['remove', 'add']);
  });
});
