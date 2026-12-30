// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from 'vitest';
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
  it('matches mounted-canvas geometry at rest, halfway and fully open', () => {
    const projection = createCanvasProjection(actions);
    const input = fixtureInput();
    for (const collapse of [1, 0.5, 0] as const) {
      const { nodes, edges } = projection.projectCanvas({ ...input, collapseCols: new Map([[1, collapse]]) });
      const summary = summarizeCanvasProjection(nodes, edges);
      expect(JSON.parse(JSON.stringify(summary))).toEqual(golden[`${collapse}`]);
    }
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
