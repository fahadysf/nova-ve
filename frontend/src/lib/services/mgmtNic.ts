// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { NodeData } from '$lib/types';

export type MgmtMode = 'dhcp_client' | 'static' | 'dhcp_server';
export type MgmtNicPosition = 'last' | 'first' | 'manual';

type MgmtNode = Pick<NodeData, 'extras'> & { type?: string };

/** Whether node extras opt the node into a management NIC. */
export function hasMgmtNic(extras: Record<string, unknown> | undefined): boolean {
  return ['true', '1', 'yes', 'on'].includes(String(extras?.mgmt_access ?? '').trim().toLowerCase());
}

export function mgmtNicPosition(extras: Record<string, unknown> | undefined): MgmtNicPosition {
  const position = String(extras?.mgmt_nic_position ?? 'last').trim().toLowerCase();
  return position === 'first' || position === 'manual' ? position : 'last';
}

export function mgmtMode(nodeType: string | undefined, extras: Record<string, unknown> | undefined): MgmtMode {
  const mode = String(extras?.mgmt_mode ?? 'dhcp_client').trim().toLowerCase();
  return nodeType === 'qemu' && (mode === 'static' || mode === 'dhcp_server') ? mode : 'dhcp_client';
}

/**
 * The interface index the management NIC occupies among a node's data
 * interfaces; null when it is not one of them.
 */
export function reservedMgmtInterfaceIndex(node: Pick<NodeData, 'extras' | 'ethernet'>): number | null {
  if (!hasMgmtNic(node.extras)) return null;
  const ethernet = node.ethernet ?? 0;
  const position = mgmtNicPosition(node.extras);
  if (position === 'first') return ethernet > 0 ? 0 : null;
  if (position !== 'manual') return null;
  const text = String(node.extras?.mgmt_nic_index ?? '').trim();
  const index = /^\d+$/.test(text) ? Number(text) : NaN;
  return Number.isInteger(index) && index < ethernet ? index : null;
}

/** One line for a node's info panel: where its management NIC sits and how it is wired. */
export function describeMgmtNic(node: MgmtNode): string {
  if (!hasMgmtNic(node.extras)) return '';
  const extras = node.extras ?? {};
  const position = mgmtNicPosition(extras);
  const where =
    position === 'first'
      ? 'interface 0'
      : position === 'manual'
        ? `interface ${String(extras.mgmt_nic_index ?? '').trim()}`
        : 'after the data interfaces';
  const mode = mgmtMode(node.type, extras);
  if (mode === 'static') {
    const host = String(extras.mgmt_host_ip ?? '').trim();
    const device = String(extras.mgmt_static_cidr ?? '').trim();
    return `${where}, static${device ? ` ${device}` : ''}${host ? `, host ${host}` : ''}`;
  }
  if (mode === 'dhcp_server') {
    const target = String(extras.mgmt_dhcp_target ?? '').trim();
    return `${where}, node serves DHCP${target && target.toLowerCase() !== 'gateway' ? ` (target ${target})` : ''}`;
  }
  return `${where}, DHCP client on the lab management bridge`;
}
