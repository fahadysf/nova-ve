// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from 'vitest';
import {
  decodeCanvasNodes, encodeCanvasNodes, prepareCanvasNodePaste,
} from '$lib/services/canvasNodeClipboard';
import type { NodeData } from '$lib/types';

const labId = 'labs/copy-topology.json';

function node(overrides: Partial<NodeData> = {}): NodeData {
  return {
    id: 11, name: 'Router', type: 'qemu', template: 'vyos', image: 'vyos-test',
    left: 100, top: 20, icon: 'Router.png', ethernet: 4, console: 'telnet', secondConsole: 'vnc',
    cpu: 2, ram: 2048, delay: 3, status: 2, interfaces: [{ index: 0, name: 'eth0', network_id: 4 }],
    ...overrides,
  };
}

describe('canvas node clipboard', () => {
  it('copies the standalone create fields and omits runtime state and credentials', () => {
    const encoded = encodeCanvasNodes([node({
      uuid: 'old-uuid',
      firstmac: 'old-mac',
      placement_host_id: null,
      assigned_host_id: 'runtime-host',
      data_host_id: 'data-host',
      interface_naming_scheme: 'Ethernet{n}',
      extras: {
        rdp_password: 'remove-rdp', vnc_password: 'remove-vnc',
        has_rdp_password: true, has_vnc_password: true, clear_rdp_password: true, clear_vnc_password: true,
        uuid: 'old-extra-uuid', firstmac: 'old-extra-mac',
        disks: { version: 1, mode: 'multi', attached: [{ id: 'old-disk' }], detached: [] },
        port_forwards: [{ host_port: 18181, target_ip: '192.0.2.10' }],
        rdp_security: 'tls', disk_bus: 'scsi', custom_option: { enabled: true },
      },
    })], labId);
    const decoded = decodeCanvasNodes(encoded, labId);

    expect(decoded?.nodes).toEqual([{
      name: 'Router', type: 'qemu', template: 'vyos', image: 'vyos-test',
      left: 100, top: 20, icon: 'Router.png', ethernet: 4, console: 'telnet', second_console: 'vnc',
      cpu: 2, ram: 2048, delay: 3, placement_host_id: null, interface_naming_scheme: 'Ethernet{n}',
      extras: { rdp_security: 'tls', disk_bus: 'scsi', custom_option: { enabled: true } },
    }]);
    expect(encoded).not.toContain('remove-rdp');
    expect(encoded).not.toContain('remove-vnc');
    expect(encoded).not.toContain('old-disk');
    expect(encoded).not.toContain('port_forwards');
    expect(encoded).not.toContain('old-extra-uuid');
  });

  it('whitelists the parsed structure again before a paste', () => {
    const incoming = JSON.parse(encodeCanvasNodes([node()], labId));
    incoming.nodes[0] = {
      ...incoming.nodes[0], id: 999, imports: ['other-node'], links: [{ id: 'external' }],
      extras: JSON.parse('{"__proto__":{"polluted":true},"rdp_password":"remove","qemu_options":"-serial mon:stdio"}'),
    };

    const decoded = decodeCanvasNodes(JSON.stringify(incoming), labId);
    expect(decoded).not.toBeNull();
    const [payload] = prepareCanvasNodePaste(decoded!, [], { x: 0, y: 0 });
    expect(payload).not.toHaveProperty('id');
    expect(payload).not.toHaveProperty('imports');
    expect(payload).not.toHaveProperty('links');
    expect(payload.extras).toEqual({ qemu_options: '-serial mon:stdio' });
    expect(Object.hasOwn(payload.extras, '__proto__')).toBe(false);
  });

  it('scrubs nested credentials and Docker environment secrets at both clipboard boundaries', () => {
    const extras = {
      management: { session_token: 'remove-session', address: 'example.invalid' },
      environment: [
        { key: 'NOVA_VE_MGMT_PASSWORD', value: 'remove-env' },
        { name: 'API_TOKEN', value: 'remove-token' },
        'SESSION_COOKIE=remove-cookie',
        { key: 'RUNTIME_MODE', value: 'development' },
        'MODE=testing',
      ],
    };
    const safe = {
      management: { address: 'example.invalid' },
      environment: [{ key: 'RUNTIME_MODE', value: 'development' }, 'MODE=testing'],
    };
    const encoded = encodeCanvasNodes([node({ extras })], labId);
    expect(encoded).not.toContain('remove-');
    expect(decodeCanvasNodes(encoded, labId)?.nodes[0].extras).toEqual(safe);

    const envelope = JSON.parse(encoded);
    envelope.nodes[0].extras = extras;
    expect(decodeCanvasNodes(JSON.stringify(envelope), labId)?.nodes[0].extras).toEqual(safe);
  });

  it('rejects another lab, unsupported envelopes and malformed node values', () => {
    const encoded = encodeCanvasNodes([node()], labId);
    const envelope = JSON.parse(encoded);
    expect(decodeCanvasNodes(encoded, 'labs/other-topology.json')).toBeNull();
    expect(decodeCanvasNodes('{', labId)).toBeNull();
    expect(decodeCanvasNodes(JSON.stringify({ ...envelope, version: 2 }), labId)).toBeNull();
    expect(decodeCanvasNodes(JSON.stringify({ ...envelope, kind: 'other' }), labId)).toBeNull();
    expect(decodeCanvasNodes(JSON.stringify({ ...envelope, nodes: [] }), labId)).toBeNull();
    for (const malformed of [
      { name: ' ' }, { template: null }, { type: 'unknown' }, { console: 'invalid' },
      { cpu: -2 }, { ram: '2048' }, { ethernet: 1.5 }, { extras: [] }, { left: Number.MAX_SAFE_INTEGER + 1 },
    ]) {
      expect(decodeCanvasNodes(JSON.stringify({
        ...envelope, nodes: [envelope.nodes[0], { ...envelope.nodes[0], ...malformed }],
      }), labId)).toBeNull();
    }
  });

  it('pastes the group at the anchor and preserves relative spacing and unique names', () => {
    const decoded = decodeCanvasNodes(encodeCanvasNodes([
      node({ left: 100, top: 20 }),
      node({ id: 12, name: 'router', left: -20, top: 100 }),
    ], labId), labId);
    expect(decoded).not.toBeNull();

    const pasted = prepareCanvasNodePaste(decoded!, ['ROUTER (COPY)', 'router (copy 2)'], { x: 50.4, y: -40.8 });
    expect(pasted.map(({ name, left, top }) => ({ name, left, top }))).toEqual([
      { name: 'Router (copy 3)', left: 170, top: -41 },
      { name: 'router (copy 4)', left: 50, top: 39 },
    ]);
    expect(prepareCanvasNodePaste(decoded!, [], { x: Infinity, y: 0 })).toEqual([]);
  });

  it('uses the creation type for legacy IOU and keeps serial out of standalone request overrides', () => {
    const decoded = decodeCanvasNodes(encodeCanvasNodes([
      node({ type: 'iou', console: 'telnet', secondConsole: null, ethernet: 0 }),
      node({ id: 12, template: 'pair__child', console: 'serial', secondConsole: 'vnc' }),
    ], labId), labId);
    expect(decoded).not.toBeNull();

    const [iol, paired] = prepareCanvasNodePaste(decoded!, [], { x: 0, y: 0 });
    expect(iol).toMatchObject({ type: 'iol', console: 'telnet', ethernet: 0 });
    expect(paired).not.toHaveProperty('console');
    expect(paired.second_console).toBe('vnc');
  });
});
