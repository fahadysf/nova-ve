// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it, vi } from 'vitest';
import * as portLayout from '$lib/services/portLayout';
import { expandedNetworkFrameBox } from '$lib/services/canvasPlacement';
import { createCanvasProjection, type CanvasProjectionActions, type CanvasProjectionInput } from '$lib/services/canvasProjection';
import { BUILTIN_THEMES } from '$lib/stores/appearance';
import { makeCanvasProjectionFixture, summarizeCanvasProjection } from './fixtures/canvasProjection';
import golden from './fixtures/canvasProjection.golden.json';

function fixtureInput(): CanvasProjectionInput {
  const fixture = makeCanvasProjectionFixture();
  return {
    state: { ...fixture, labId: 'projection', defaults: { link_style: 'orthogonal' } },
    collapseCols: new Map(),
    requestedFrameId: null,
    activeFrameBox: null,
    showHostBadges: false,
    hostNames: new Map(),
    catalog: null,
    theme: BUILTIN_THEMES[0],
    dragTarget: null,
    focusedId: null,
    hoverFocusId: null,
  };
}

const actions: CanvasProjectionActions = {
  lifecycle: () => {},
  openConsole: () => {},
  toggleNetworkFrame: () => {},
};

describe('canvas projection', () => {
  it.each([1, 0])('faces both ends of a hidden explicit pair toward the peer (collapse=%s)', (collapse) => {
    const input = fixtureInput();
    const { nodes, networks } = input.state;
    nodes['1'] = {
      ...nodes['1'], left: 100, top: 350, ethernet: 6,
      interfaces: Array.from({ length: 6 }, (_, index) => ({ index, name: `eth${index}`, network_id: 0 })),
    };
    nodes['2'] = { ...nodes['2'], left: 100, top: 50 };
    // Saved bridge coordinates lie south of both cards and must never steer either port.
    input.state.networks = { '8': { ...networks['8'], implicit: false, visibility: false, left: 100, top: 700 } };
    input.state.links = [
      { id: 'south', from: { node_id: 1, interface_index: 4 }, to: { network_id: 8 } },
      { id: 'north', from: { node_id: 2, interface_index: 2 }, to: { network_id: 8 } },
    ];
    const projection = createCanvasProjection(actions);
    const result = projection.projectCanvas({ ...input, collapseCols: new Map([[1, collapse], [2, collapse]]) });
    expect(result.edges).toMatchObject([{
      source: 'node1', sourceHandle: 'iface-4', target: 'node2', targetHandle: 'iface-2',
    }]);
    expect(result.nodes.find(n => n.id === 'node1')?.data.portPositionsByInterfaceIndex)
      .toMatchObject({ '4': { side: 'top' } });
    expect(result.nodes.find(n => n.id === 'node2')?.data.portPositionsByInterfaceIndex)
      .toMatchObject({ '2': { side: 'bottom' } });
  });

  it('rechecks bridge visibility when the same links are projected again', () => {
    const input = fixtureInput();
    const projection = createCanvasProjection(actions);
    input.state.networks['8'] = { ...input.state.networks['8'], implicit: false, left: 100, top: 600 };
    const hidden = projection.projectCanvas(input);
    expect(hidden.edges.some(edge => edge.id === 'pair:net8')).toBe(true);
    expect(hidden.nodes.find(n => n.id === 'node1')?.data.portPositionsByInterfaceIndex)
      .toMatchObject({ '0': { side: 'right' } });

    input.state.networks['8'] = { ...input.state.networks['8'], visibility: true };
    const visible = projection.projectCanvas(input);
    expect(visible.edges.filter(edge => edge.target === 'network8')).toHaveLength(2);
    expect(visible.nodes.find(n => n.id === 'node1')?.data.portPositionsByInterfaceIndex)
      .toMatchObject({ '0': { side: 'bottom' } });
  });

  it('retains placement and link metadata for a hidden explicit bridge without a pair', () => {
    const input = fixtureInput();
    input.state.links = [input.state.links[0]];
    input.state.networks = { '7': { ...input.state.networks['7'], visibility: false, left: 100, top: 40 } };
    input.state.nodes['1'].top = 350;
    const { nodes } = createCanvasProjection(actions).projectCanvas(input);
    expect(nodes.some(n => n.id === 'network7')).toBe(false);
    const device = nodes.find(n => n.id === 'node1');
    expect(device?.data.portPositionsByInterfaceIndex).toMatchObject({ '1': { side: 'top' } });
    expect(device?.data.portRefsByInterfaceIndex).toMatchObject({ '1': { linkId: 'shared', endpointKey: 'from' } });
  });

  it('keeps a linked interface without inventing geometry for a missing peer', () => {
    const input = fixtureInput();
    input.state.links = [{ id: 'missing', from: { node_id: 1, interface_index: 1 }, to: { node_id: 99 } }];
    const { nodes } = createCanvasProjection(actions).projectCanvas(input);
    const device = nodes.find(n => n.id === 'node1');
    expect(device?.data.connectedInterfaceIndexes).toEqual([1]);
    expect(device?.data.portPositionsByInterfaceIndex).toEqual({});
  });

  it('faces a visible network when route-aware placement produces no position', () => {
    const input = fixtureInput();
    input.state.links = [input.state.links[0]];
    input.state.networks = { '7': { ...input.state.networks['7'], left: 100, top: 40 } };
    input.state.nodes['1'].top = 350;
    // Interface 1 of 3 would otherwise use the bottom perimeter slot.
    expect(portLayout.placeInterfaces(3)[1].side).toBe('bottom');
    const memo = vi.spyOn(portLayout, 'createPortPositionMemo').mockReturnValue(() => vi.fn());
    try {
      const { nodes } = createCanvasProjection(actions).projectCanvas(input);
      expect(nodes.find(n => n.id === 'node1')?.data.portPositionsByInterfaceIndex)
        .toMatchObject({ '1': { side: 'top' } });
      expect(nodes.find(n => n.id === 'network7')?.data.portPositionsByLinkId)
        .toMatchObject({ shared: { side: 'bottom' } });
    } finally {
      memo.mockRestore();
    }
  });

  it('matches mounted-canvas geometry at rest, halfway and fully open', () => {
    const projection = createCanvasProjection(actions);
    const input = fixtureInput();
    for (const collapse of [1, 0.5, 0] as const) {
      const { nodes, edges } = projection.projectCanvas({ ...input, collapseCols: new Map([[1, collapse]]) });
      const summary = summarizeCanvasProjection(nodes, edges);
      expect(JSON.parse(JSON.stringify(summary))).toEqual(golden[`${collapse}`]);
    }
  });

  it('uses the same frame dimensions for the network, its row handle and routing obstacles', () => {
    const projection = createCanvasProjection(actions);
    const input = fixtureInput();
    const frame = expandedNetworkFrameBox(input.state.networks['7'], 1);
    expect(frame).toEqual({ x: 265, y: 135, w: 210, h: 85 });
    const { nodes, edges } = projection.projectCanvas({ ...input, requestedFrameId: 7, activeFrameBox: frame });
    const network = nodes.find(node => node.id === 'network7');
    const otherLink = edges.find(edge => edge.id === 'pair:net8');
    expect(network?.style).toBe('width: 210px;');
    expect(network?.data.portPositionsByLinkId).toEqual({ shared: { side: 'left', offset: 70 / 85 } });
    expect(otherLink?.data?.obstacles).toContainEqual(frame);
  });

  it('retains unchanged entries and replaces geometry that follows a morph', () => {
    const projection = createCanvasProjection(actions);
    const input = fixtureInput();
    const folded = projection.projectCanvas(input);
    const repeated = projection.projectCanvas(input);
    folded.nodes.forEach((node, index) => expect(repeated.nodes[index]).toBe(node));
    folded.edges.forEach((edge, index) => expect(repeated.edges[index]).toBe(edge));

    const halfway = projection.projectCanvas({ ...input, collapseCols: new Map([[1, 0.5]]) });
    const findNode = (nodes: typeof folded.nodes, id: string) => nodes.find(node => node.id === id);
    const findEdge = (edges: typeof folded.edges, id: string) => edges.find(edge => edge.id === id);
    expect(findNode(halfway.nodes, 'node1')?.data.collapse).toBe(0.5);
    expect(findNode(halfway.nodes, 'node1')).not.toBe(findNode(folded.nodes, 'node1'));
    expect(findNode(halfway.nodes, 'node2')).toBe(findNode(folded.nodes, 'node2'));
    expect(findEdge(halfway.edges, 'pair:net8')).toBe(findEdge(folded.edges, 'pair:net8'));
    expect(findEdge(halfway.edges, 'link:orphan')).not.toBe(findEdge(folded.edges, 'link:orphan'));
  });
});
