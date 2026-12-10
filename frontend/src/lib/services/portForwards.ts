// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { PortForwardRule } from '$lib/types';
import { hasMgmtNic } from '$lib/services/mgmtNic';

const DEFAULT_TARGET_PORT = 80;

function consoleRole(value: unknown): PortForwardRule['console_role'] {
  return value === 'primary' || value === 'second' ? value : null;
}

/** A node's port forward rules; a node without any has an empty list. */
export function portForwardRules(extras: Record<string, unknown> | undefined): PortForwardRule[] {
  const raw = extras?.port_forwards;
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((entry): entry is Record<string, unknown> => typeof entry === 'object' && entry !== null)
    .map((entry) => ({
      id: String(entry.id ?? ''),
      protocol: entry.protocol === 'udp' ? 'udp' : 'tcp',
      host_port: Number(entry.host_port) || 0,
      target_port: Number(entry.target_port) || 0,
      interface_index: typeof entry.interface_index === 'number' ? entry.interface_index : null,
      target_ip: String(entry.target_ip ?? ''),
      console_role: consoleRole(entry.console_role),
    }));
}

export function addPortForward(rules: PortForwardRule[]): PortForwardRule[] {
  return [
    ...rules,
    {
      id: '',
      protocol: 'tcp',
      host_port: 0,
      target_port: DEFAULT_TARGET_PORT,
      interface_index: null,
      target_ip: '',
      console_role: null,
    },
  ];
}

export function updatePortForward(
  rules: PortForwardRule[],
  index: number,
  patch: Partial<PortForwardRule>
): PortForwardRule[] {
  return rules.map((rule, position) => (position === index ? { ...rule, ...patch } : rule));
}

export function removePortForward(rules: PortForwardRule[], index: number): PortForwardRule[] {
  return rules.filter((_rule, position) => position !== index);
}

/** The interfaces a VM's forward can leave through; the first entry is the default one. */
export function portForwardInterfaces(extras: Record<string, unknown>, ethernet: number) {
  const dataInterfaces = Array.from({ length: ethernet }, (_value, index) => ({
    value: String(index),
    label: `Interface ${index}`,
  }));
  return [{ value: '', label: hasMgmtNic(extras) ? 'Management NIC' : 'First interface' }, ...dataInterfaces];
}

/** Where a forward ends inside the node: its own port, or an address with a port. */
export function forwardTarget(forward: Pick<PortForwardRule, 'target_ip' | 'target_port'>): string {
  const address = String(forward.target_ip ?? '').trim();
  return !address || address.startsWith('127.')
    ? `port ${forward.target_port}`
    : `${address}:${forward.target_port}`;
}
