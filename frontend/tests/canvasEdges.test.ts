// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from 'vitest';
import {
  assignNetworkSlots,
  attachRouteObstacles,
  buildNetworkSlotMap,
  deriveEdges,
  slotHandleId,
  slotPosition,
} from '$lib/services/canvasEdges';
import type { Link, LinkReconciliation } from '$lib/types';

const ALPINE_DEMO_LINKS: Link[] = [
  {
    id: 'lnk_001',
    from: { node_id: 1, interface_index: 0 },
    to: { network_id: 1 },
    style_override: null,
    label: '',
    color: '',
    width: '1',
  },
  {
    id: 'lnk_002',
    from: { node_id: 3, interface_index: 0 },
    to: { network_id: 1 },
    style_override: null,
    label: '',
    color: '',
    width: '1',
  },
];

describe('canvasEdges.deriveEdges', () => {
  it('produces two edges with link:lnk_001 / link:lnk_002 ids for the alpine-docker-demo fixture', () => {
    const edges = deriveEdges(ALPINE_DEMO_LINKS, { link_style: 'orthogonal' });
    expect(edges).toHaveLength(2);
    expect(edges[0].id).toBe('link:lnk_001');
    expect(edges[1].id).toBe('link:lnk_002');
  });

  it('resolves source and target ids to node{N} / network{N}', () => {
    const edges = deriveEdges(ALPINE_DEMO_LINKS, { link_style: 'orthogonal' });
    expect(edges[0].source).toBe('node1');
    expect(edges[0].target).toBe('network1');
    expect(edges[1].source).toBe('node3');
    expect(edges[1].target).toBe('network1');
  });

  it("threads style_override='bezier' through to data.style_override", () => {
    const links: Link[] = [
      {
        id: 'lnk_010',
        from: { node_id: 2, interface_index: 1 },
        to: { network_id: 5 },
        style_override: 'bezier',
        label: 'curved',
        color: '#ff0',
        width: '2',
      },
    ];
    const edges = deriveEdges(links, { link_style: 'orthogonal' });
    expect(edges).toHaveLength(1);
    expect(edges[0].id).toBe('link:lnk_010');
    expect(edges[0].type).toBe('link');
    const data = edges[0].data as { style_override?: string; default_style?: string } | undefined;
    expect(data?.style_override).toBe('bezier');
    expect(data?.default_style).toBe('orthogonal');
  });

  it('returns an empty array for empty / null / undefined links', () => {
    expect(deriveEdges([], { link_style: 'orthogonal' })).toEqual([]);
    expect(deriveEdges(null, { link_style: 'orthogonal' })).toEqual([]);
    expect(deriveEdges(undefined, null)).toEqual([]);
  });

  it('produces target=node{N} for a node-to-node link (to.node_id)', () => {
    const links: Link[] = [
      {
        id: 'lnk_p2p',
        from: { node_id: 4, interface_index: 0 },
        to: { node_id: 5, interface_index: 1 },
        style_override: null,
        label: 'p2p',
        color: '',
        width: '1',
      },
    ];
    const edges = deriveEdges(links, { link_style: 'orthogonal' });
    expect(edges).toHaveLength(1);
    expect(edges[0].source).toBe('node4');
    expect(edges[0].target).toBe('node5');
    expect(edges[0].id).toBe('link:lnk_p2p');
  });

  it('every produced edge has both sourceHandle and targetHandle populated', () => {
    const edges = deriveEdges(ALPINE_DEMO_LINKS, { link_style: 'orthogonal' });
    for (const edge of edges) {
      expect(edge.sourceHandle).toBeTruthy();
      expect(edge.targetHandle).toBeTruthy();
    }
  });

  it('sourceHandle is iface-{interface_index} for node-side from endpoint', () => {
    const edges = deriveEdges(ALPINE_DEMO_LINKS, { link_style: 'orthogonal' });
    // lnk_001: from.interface_index = 0
    expect(edges[0].sourceHandle).toBe('iface-0');
    // lnk_002: from.interface_index = 0
    expect(edges[1].sourceHandle).toBe('iface-0');
  });

  it('targetHandle is network:{N}:slot:{k} unique per link into the same network', () => {
    const edges = deriveEdges(ALPINE_DEMO_LINKS, { link_style: 'orthogonal' });
    // Both links go to network_id=1 — each gets its own slot, sorted by id.
    // lnk_001 < lnk_002 → lnk_001 → slot 0, lnk_002 → slot 1.
    expect(edges[0].targetHandle).toBe('network:1:slot:0');
    expect(edges[1].targetHandle).toBe('network:1:slot:1');
    // Critically: the two links no longer collapse onto the same handle id.
    expect(edges[0].targetHandle).not.toBe(edges[1].targetHandle);
  });

  it('targetHandle is iface-{index} for node-to-node link', () => {
    const links: Link[] = [
      {
        id: 'lnk_p2p2',
        from: { node_id: 4, interface_index: 2 },
        to: { node_id: 5, interface_index: 3 },
        style_override: null,
        label: '',
        color: '',
        width: '1',
      },
    ];
    const edges = deriveEdges(links, { link_style: 'orthogonal' });
    expect(edges[0].sourceHandle).toBe('iface-2');
    expect(edges[0].targetHandle).toBe('iface-3');
  });
});

// ──────────────────────────────────────────────────────────────────────────
// US-403 / US-404 — overlay branches.
//
// Overlay state is no longer carried on Link fields (removed in the
// unification refactor).  Instead:
//   - divergent entries arrive via the 3rd arg ``divergentByLinkId``.
// ──────────────────────────────────────────────────────────────────────────

describe('canvasEdges.deriveEdges — overlay branches (US-403 / US-404)', () => {
  const BASE_LINK: Link = {
    id: 'lnk_base',
    from: { node_id: 1, interface_index: 0 },
    to: { network_id: 1 },
    style_override: null,
    label: '',
    color: '',
    width: '1',
  };

  const DIVERGENT_RECON: LinkReconciliation = {
    kind: 'divergent',
    key: 'link:lnk_base',
    link_id: 'lnk_base',
    last_checked: '2026-04-28T12:34:56+00:00',
    reason: 'no veth found',
  };

  it('renders a divergent link with the red dashed overlay when divergentByLinkId is set', () => {
    const edges = deriveEdges(
      [BASE_LINK],
      { link_style: 'orthogonal' },
      { [DIVERGENT_RECON.link_id!]: DIVERGENT_RECON }
    );
    expect(edges).toHaveLength(1);
    const edge = edges[0];
    expect(edge.style).toContain('stroke: var(--edge-divergent)');
    expect(edge.style).toContain('stroke-dasharray: 2 2');
    expect(edge.style).toContain('opacity: 0.7');
    const data = edge.data as { divergent?: boolean; last_checked?: string | null };
    expect(data.divergent).toBe(true);
    expect(data.last_checked).toBe('2026-04-28T12:34:56+00:00');
  });

  it('plain links (no divergent entry) keep the default stroke', () => {
    const edges = deriveEdges(ALPINE_DEMO_LINKS, { link_style: 'orthogonal' });
    for (const edge of edges) {
      expect(edge.style).toContain('stroke: var(--edge-default)');
      expect(edge.style).not.toContain('stroke-dasharray');
    }
  });

  it('threads last_checked through edge.data for the LinkEdge tooltip', () => {
    const edges = deriveEdges(
      [BASE_LINK],
      { link_style: 'orthogonal' },
      { [DIVERGENT_RECON.link_id!]: DIVERGENT_RECON }
    );
    const data = edges[0].data as { last_checked?: string | null };
    expect(data.last_checked).toBe('2026-04-28T12:34:56+00:00');
  });
});

describe('canvasEdges slot helpers', () => {
  describe('slotHandleId', () => {
    it('formats as network:{N}:slot:{k}', () => {
      expect(slotHandleId(1, 0)).toBe('network:1:slot:0');
      expect(slotHandleId(42, 5)).toBe('network:42:slot:5');
    });
  });

  describe('slotPosition', () => {
    it('places the only slot on the right at offset 0.5', () => {
      expect(slotPosition(0, 1)).toEqual({ side: 'right', offset: 0.5 });
    });

    it('round-robins across right → bottom → left → top for low slot counts', () => {
      expect(slotPosition(0, 4)).toEqual({ side: 'right', offset: 0.5 });
      expect(slotPosition(1, 4)).toEqual({ side: 'bottom', offset: 0.5 });
      expect(slotPosition(2, 4)).toEqual({ side: 'left', offset: 0.5 });
      expect(slotPosition(3, 4)).toEqual({ side: 'top', offset: 0.5 });
    });

    it('packs extra slots evenly along the same side', () => {
      // 5 slots → right gets 2, others get 1 each.
      const p0 = slotPosition(0, 5); // right, slot-on-side 0 of 2
      const p4 = slotPosition(4, 5); // right, slot-on-side 1 of 2
      expect(p0.side).toBe('right');
      expect(p4.side).toBe('right');
      expect(p0.offset).toBeCloseTo(1 / 3, 5);
      expect(p4.offset).toBeCloseTo(2 / 3, 5);
    });

    it('falls back to right/0.5 for out-of-range slot indices', () => {
      expect(slotPosition(0, 0)).toEqual({ side: 'right', offset: 0.5 });
      expect(slotPosition(-1, 4)).toEqual({ side: 'right', offset: 0.5 });
      expect(slotPosition(10, 4)).toEqual({ side: 'right', offset: 0.5 });
    });
  });

  describe('assignNetworkSlots', () => {
    it('assigns sequential slot indices to ids sorted lexicographically', () => {
      const map = assignNetworkSlots(['lnk_002', 'lnk_001', 'lnk_003']);
      expect(map.get('lnk_001')).toBe(0);
      expect(map.get('lnk_002')).toBe(1);
      expect(map.get('lnk_003')).toBe(2);
    });

    it('keeps optimistic tmp_* ids after real ids so a freshly-created link does not bump existing slots', () => {
      const map = assignNetworkSlots(['tmp_abc', 'lnk_001', 'lnk_002']);
      expect(map.get('lnk_001')).toBe(0);
      expect(map.get('lnk_002')).toBe(1);
      expect(map.get('tmp_abc')).toBe(2);
    });

    it('returns an empty map for no inputs', () => {
      expect(assignNetworkSlots([]).size).toBe(0);
    });
  });

  describe('buildNetworkSlotMap', () => {
    it('groups links by to.network_id and assigns slots per network', () => {
      const links: Link[] = [
        { id: 'a', from: { node_id: 1, interface_index: 0 }, to: { network_id: 1 }, style_override: null, label: '', color: '', width: '1' },
        { id: 'b', from: { node_id: 2, interface_index: 0 }, to: { network_id: 1 }, style_override: null, label: '', color: '', width: '1' },
        { id: 'c', from: { node_id: 3, interface_index: 0 }, to: { network_id: 2 }, style_override: null, label: '', color: '', width: '1' },
      ];
      const slotMap = buildNetworkSlotMap(links);
      expect(slotMap.get(1)?.get('a')).toBe(0);
      expect(slotMap.get(1)?.get('b')).toBe(1);
      expect(slotMap.get(2)?.get('c')).toBe(0);
    });

    it('ignores p2p links (no to.network_id)', () => {
      const links: Link[] = [
        { id: 'p2p', from: { node_id: 1, interface_index: 0 }, to: { node_id: 2, interface_index: 0 }, style_override: null, label: '', color: '', width: '1' },
      ];
      expect(buildNetworkSlotMap(links).size).toBe(0);
    });

    it('returns an empty map for null/undefined input', () => {
      expect(buildNetworkSlotMap(null).size).toBe(0);
      expect(buildNetworkSlotMap(undefined).size).toBe(0);
    });
  });

  describe('deriveEdges slot resolution', () => {
    it('survives re-derivation with the same links — slot ids are stable', () => {
      const a = deriveEdges(ALPINE_DEMO_LINKS, { link_style: 'orthogonal' });
      const b = deriveEdges(ALPINE_DEMO_LINKS, { link_style: 'orthogonal' });
      expect(a.map((e) => e.targetHandle)).toEqual(b.map((e) => e.targetHandle));
    });
  });
});

describe('canvasEdges.deriveEdges — implicit-bridge collapse and orphan', () => {
  function implicitNetwork(id: number, overrides: Partial<import('$lib/types').Network> = {}) {
    return {
      id,
      name: '',
      type: 'linux_bridge' as const,
      left: 0,
      top: 0,
      icon: '01-Cloud-Default.svg',
      width: 0,
      style: 'Solid',
      linkstyle: 'Straight',
      color: '',
      label: '',
      visibility: false,
      implicit: true,
      smart: -1,
      config: {},
      ...overrides,
    };
  }

  it('collapses a healthy 2-half implicit bridge into a single node-to-node edge', () => {
    const links: Link[] = [
      {
        id: 'lnk_pair_a',
        from: { node_id: 3, interface_index: 1 },
        to: { network_id: 7 },
        style_override: null,
        label: '',
        color: '',
        width: '1',
      },
      {
        id: 'lnk_pair_b',
        from: { node_id: 6, interface_index: 0 },
        to: { network_id: 7 },
        style_override: null,
        label: '',
        color: '',
        width: '1',
      },
    ];
    const networks = { '7': implicitNetwork(7) };
    const edges = deriveEdges(links, { link_style: 'orthogonal' }, null, networks);
    expect(edges).toHaveLength(1);
    expect(edges[0].id).toBe('pair:net7');
    // Lower (node_id, iface) wins source side — node 3 / iface 1 vs node 6 / iface 0.
    expect(edges[0].source).toBe('node3');
    expect(edges[0].target).toBe('node6');
    expect(edges[0].sourceHandle).toBe('iface-1');
    expect(edges[0].targetHandle).toBe('iface-0');
    const data = edges[0].data as { implicit_bridge_network_id?: number; implicit_bridge_link_ids?: string[] };
    expect(data.implicit_bridge_network_id).toBe(7);
    expect(data.implicit_bridge_link_ids?.sort()).toEqual(['lnk_pair_a', 'lnk_pair_b']);
  });

  it('renders an orphan implicit-bridge half as an amber dashed edge to the (force-shown) network', () => {
    const links: Link[] = [
      {
        id: 'lnk_orphan',
        from: { node_id: 3, interface_index: 1 },
        to: { network_id: 7 },
        style_override: null,
        label: '',
        color: '',
        width: '1',
      },
    ];
    const networks = { '7': implicitNetwork(7) };
    const edges = deriveEdges(links, { link_style: 'orthogonal' }, null, networks);
    expect(edges).toHaveLength(1);
    expect(edges[0].id).toBe('link:lnk_orphan');
    expect(edges[0].target).toBe('network7');
    expect(edges[0].style).toContain('stroke: var(--edge-warning)');
    expect(edges[0].style).toContain('stroke-dasharray');
    const data = edges[0].data as { orphan_implicit?: boolean };
    expect(data.orphan_implicit).toBe(true);
  });

  it('does not collapse when the network is not implicit (regular paired-via-explicit-bridge stays as two edges)', () => {
    const links: Link[] = [
      {
        id: 'lnk_a',
        from: { node_id: 3, interface_index: 1 },
        to: { network_id: 7 },
        style_override: null,
        label: '',
        color: '',
        width: '1',
      },
      {
        id: 'lnk_b',
        from: { node_id: 6, interface_index: 0 },
        to: { network_id: 7 },
        style_override: null,
        label: '',
        color: '',
        width: '1',
      },
    ];
    const networks = { '7': implicitNetwork(7, { implicit: false, visibility: true }) };
    const edges = deriveEdges(links, { link_style: 'orthogonal' }, null, networks);
    expect(edges).toHaveLength(2);
    expect(edges.map((e) => e.id).sort()).toEqual(['link:lnk_a', 'link:lnk_b']);
    for (const edge of edges) {
      expect(edge.target).toBe('network7');
    }
  });
});

describe('canvasEdges.deriveEdges — parallel peer lanes (#811)', () => {
  function bridgeHalf(id: string, node: number, iface: number, network: number): Link {
    return {
      id,
      from: { node_id: node, interface_index: iface },
      to: { network_id: network },
    };
  }

  function direct(id: string, fromNode: number, fromInterface: number, toNode: number, toInterface: number): Link {
    return {
      id,
      from: { node_id: fromNode, interface_index: fromInterface },
      to: { node_id: toNode, interface_index: toInterface },
    };
  }

  const hiddenBridge = { implicit: true, visibility: false };

  function offsets(edges: ReturnType<typeof deriveEdges>) {
    return Object.fromEntries(edges.map(({ id, data }) => [id, data?.lane_offset]));
  }

  it('fans out editor-created peer pairs while preserving their endpoints and bridge identities', () => {
    const networks = { '7': hiddenBridge, '9': hiddenBridge };
    const links = [
      bridgeHalf('nine-right', 11, 1, 9),
      bridgeHalf('seven-left', 2, 0, 7),
      bridgeHalf('nine-left', 2, 3, 9),
      bridgeHalf('seven-right', 11, 4, 7),
    ];
    const edges = deriveEdges(links, null, null, networks);
    const seven = edges.find((edge) => edge.id === 'pair:net7');
    expect(seven).toMatchObject({
      source: 'node2',
      target: 'node11',
      sourceHandle: 'iface-0',
      targetHandle: 'iface-4',
      data: {
        parallel_peer: true,
        implicit_bridge_network_id: 7,
        implicit_bridge_link_ids: ['seven-left', 'seven-right'],
        endpoints: [
          { link_id: 'seven-left', node_id: 2, interface_index: 0, network_id: 7 },
          { link_id: 'seven-right', node_id: 11, interface_index: 4, network_id: 7 },
        ],
      },
    });

    expect(offsets(edges)).toEqual({ 'pair:net7': -6, 'pair:net9': 6 });
    expect(offsets(deriveEdges([...links].reverse(), null, null, networks))).toEqual(offsets(edges));
    const withObstacles = attachRouteObstacles(edges, new Map());
    expect(offsets(withObstacles)).toEqual(offsets(edges));
    expect(withObstacles.every(({ data }) => data?.parallel_peer === true)).toBe(true);
  });

  it('groups legacy and collapsed links together and keeps canonical lanes through reversals and reordering', () => {
    const networks = { '7': hiddenBridge };
    const forward = direct('b', 2, 2, 11, 3);
    const reverse = direct('a', 11, 3, 2, 2);
    // The bridge sorts first on node2's interface, then on node11's.
    // The two legacy links with identical indexes use edge id as the tie break.
    const links = [
      direct('c', 2, 6, 11, 0),
      forward,
      bridgeHalf('left', 2, 2, 7),
      reverse,
      bridgeHalf('right', 11, 1, 7),
    ];
    const original = offsets(deriveEdges(links, null, null, networks));
    expect(original).toEqual({ 'pair:net7': -18, 'link:a': -6, 'link:b': 6, 'link:c': 18 });
    expect(offsets(deriveEdges([...links].reverse(), null, null, networks))).toEqual(original);

    const reorderedAndReversed = [
      { ...forward, from: forward.to, to: forward.from },
      ...links.filter((link) => link.id !== forward.id).reverse(),
    ];
    expect(offsets(deriveEdges(reorderedAndReversed, null, null, networks))).toEqual(original);
  });

  it('marks the center lane as parallel while leaving single links, loopbacks and network edges untouched', () => {
    const links = [
      direct('first', 1, 0, 2, 2),
      direct('center', 1, 1, 2, 1),
      direct('last', 1, 2, 2, 0),
      direct('singleton', 1, 3, 3, 0),
      direct('self1', 1, 4, 1, 5),
      direct('self2', 1, 6, 1, 7),
      bridgeHalf('self-left', 1, 8, 7),
      bridgeHalf('self-right', 1, 9, 7),
      bridgeHalf('network-one', 1, 10, 2),
      bridgeHalf('network-two', 1, 11, 2),
    ];
    const edges = deriveEdges(links, null, null, {
      '2': { visibility: true },
      '7': hiddenBridge,
    });
    expect(edges.filter((edge) => edge.data?.lane_offset !== undefined).map((edge) => edge.id))
      .toEqual(['link:first', 'link:last']);
    expect(offsets(edges)).toMatchObject({ 'link:first': -12, 'link:last': 12 });
    expect(edges.filter((edge) => edge.data?.parallel_peer === true).map((edge) => edge.id))
      .toEqual(['link:first', 'link:center', 'link:last']);
    expect(edges.find(({ id }) => id === 'link:center')?.data).not.toHaveProperty('lane_offset');
    for (const edge of edges.filter((edge) => !edge.data?.parallel_peer)) {
      expect(edge.data).not.toHaveProperty('parallel_peer');
      expect(edge.data).not.toHaveProperty('lane_offset');
    }
  });
});

describe('canvasEdges.attachRouteObstacles (#254/#258)', () => {
  const boxes = new Map([
    ['node1', { x: 0, y: 0, w: 100, h: 40 }],
    ['node2', { x: 300, y: 0, w: 100, h: 40 }],
    ['network3', { x: 150, y: 200, w: 140, h: 44 }],
  ]);

  it('attaches every box except the edge endpoints', () => {
    const out = attachRouteObstacles(
      [
        {
          id: 'link:1',
          source: 'node1',
          target: 'network3',
          data: { label: '' },
        },
      ] as unknown as Parameters<typeof attachRouteObstacles>[0],
      boxes
    );
    expect(out[0].data?.obstacles).toEqual([boxes.get('node2')]);
  });

  it('excludes both endpoints of node-to-node pair edges', () => {
    const out = attachRouteObstacles(
      [
        {
          id: 'pair:net9',
          source: 'node1',
          target: 'node2',
          data: {},
        },
      ] as unknown as Parameters<typeof attachRouteObstacles>[0],
      boxes
    );
    expect(out[0].data?.obstacles).toEqual([boxes.get('network3')]);
  });

  it('creates the data bag when the edge has none', () => {
    const out = attachRouteObstacles(
      [
        { id: 'x', source: 'node1', target: 'node2' },
      ] as unknown as Parameters<typeof attachRouteObstacles>[0],
      boxes
    );
    expect(out[0].data?.obstacles).toHaveLength(1);
  });

  it('returns an empty obstacle list for a two-box world reduced to nothing', () => {
    const two = new Map([
      ['node1', { x: 0, y: 0, w: 100, h: 40 }],
      ['node2', { x: 300, y: 0, w: 100, h: 40 }],
    ]);
    const out = attachRouteObstacles(
      [
        { id: 'pair:net9', source: 'node1', target: 'node2', data: {} },
      ] as unknown as Parameters<typeof attachRouteObstacles>[0],
      two
    );
    expect(out[0].data?.obstacles).toEqual([]);
  });
});
