// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

export type MgmtMode = 'dhcp_client' | 'dhcp_server' | 'static';
export type MgmtNicPosition = 'last' | 'first' | 'manual';

export function isTruthyMgmt(value: unknown): boolean {
  const raw = String(value ?? '').trim().toLowerCase();
  return raw === 'true' || raw === '1' || raw === 'yes' || raw === 'on';
}

export function normalizeMgmtNicPosition(value: unknown): MgmtNicPosition {
  const pos = String(value ?? 'last').trim().toLowerCase();
  if (pos === 'first' || pos === 'manual') return pos;
  return 'last';
}

export function normalizeMgmtMode(nodeType: string, value: unknown): MgmtMode {
  if (nodeType !== 'qemu') return 'dhcp_client';
  const mode = String(value ?? 'dhcp_client').trim().toLowerCase();
  if (mode === 'dhcp_server' || mode === 'static') return mode;
  return 'dhcp_client';
}

export function isValidIpv4(value: string): boolean {
  const parts = value.trim().split('.');
  if (parts.length !== 4) return false;
  return parts.every((part) => /^(0|[1-9]\d{0,2})$/.test(part) && Number(part) <= 255);
}

function parseIpv4Uint32(value: string): number | null {
  if (!isValidIpv4(value)) return null;
  const octets = value.trim().split('.').map(Number);
  return (((octets[0] << 24) | (octets[1] << 16) | (octets[2] << 8) | octets[3]) >>> 0);
}

function isForbiddenOobIpv4(addr: number): boolean {
  const firstOctet = (addr >>> 24) & 0xff;
  const secondOctet = (addr >>> 16) & 0xff;
  if (firstOctet === 0) return true; // 0.0.0.0/8 (includes unspecified 0.0.0.0)
  if (firstOctet === 127) return true; // 127.0.0.0/8 loopback
  if (firstOctet === 169 && secondOctet === 254) return true; // 169.254.0.0/16 link-local
  if (firstOctet >= 224) return true; // multicast (224+/4), reserved (240+/4), broadcast (255.255.255.255)
  return false;
}

export function validateOobMgmtConfig(options: {
  nodeType: string;
  ethernet: number;
  mgmtEnabled: boolean;
  mgmtPosition: MgmtNicPosition;
  mgmtIndex: unknown;
  mgmtMode: unknown;
  mgmtStaticCidr: unknown;
  mgmtHostIp: unknown;
  mgmtDhcpTarget: unknown;
}): string | null {
  const { nodeType, ethernet, mgmtEnabled, mgmtPosition, mgmtIndex } = options;
  if ((nodeType !== 'qemu' && nodeType !== 'docker') || !mgmtEnabled) return null;

  if (mgmtPosition === 'first' && Number(ethernet) === 0) {
    return 'First NIC cannot be reserved when Ethernets is 0.';
  }
  if (mgmtPosition === 'manual') {
    const idx = typeof mgmtIndex === 'number' ? mgmtIndex : Number(mgmtIndex);
    if (mgmtIndex === undefined || mgmtIndex === null || mgmtIndex === '' || !Number.isInteger(idx) || idx < 0 || idx > Number(ethernet)) {
      return `Management NIC index must be an integer between 0 and ${ethernet}.`;
    }
  }

  if (nodeType !== 'qemu') {
    const rawMode = String(options.mgmtMode ?? 'dhcp_client').trim().toLowerCase() || 'dhcp_client';
    if (rawMode !== 'dhcp_client') {
      return "Only QEMU nodes support mgmt_mode 'dhcp_server' or 'static'.";
    }
    return null;
  }

  const rawMode = String(options.mgmtMode ?? 'dhcp_client').trim().toLowerCase() || 'dhcp_client';
  if (rawMode !== 'dhcp_client' && rawMode !== 'dhcp_server' && rawMode !== 'static') {
    return 'Management mode must be dhcp_client, dhcp_server, or static.';
  }

  if (rawMode === 'static') {
    const rawCidr = typeof options.mgmtStaticCidr === 'string' ? options.mgmtStaticCidr.trim() : '';
    if (!rawCidr) {
      return 'Device static IP / CIDR is required when Management mode is static.';
    }
    const parts = rawCidr.split('/');
    if (/\s/.test(rawCidr) || parts.length !== 2 || !/^\d{1,2}$/.test(parts[1])) {
      return 'Device static IP / CIDR must be an IPv4 CIDR address (e.g. 192.168.1.99/24).';
    }
    const guestAddr = parseIpv4Uint32(parts[0]);
    const prefix = Number(parts[1]);
    if (guestAddr === null) {
      return 'Device static IP / CIDR must contain a valid IPv4 address.';
    }
    if (!Number.isInteger(prefix) || prefix < 1 || prefix > 30) {
      return 'Device static IP / CIDR prefix length must be between /1 and /30.';
    }
    if (isForbiddenOobIpv4(guestAddr)) {
      return 'Device static IP / CIDR cannot be loopback, link-local, multicast, unspecified, reserved, or broadcast.';
    }
    const mask = (0xffffffff << (32 - prefix)) >>> 0;
    const networkAddr = (guestAddr & mask) >>> 0;
    const broadcastAddr = (networkAddr | (~mask >>> 0)) >>> 0;
    if (guestAddr === networkAddr || guestAddr === broadcastAddr) {
      return 'Device static IP / CIDR cannot be the subnet network or broadcast address.';
    }

    const rawHostIp = typeof options.mgmtHostIp === 'string' ? options.mgmtHostIp.trim() : '';
    if (rawHostIp !== '') {
      const hostAddr = parseIpv4Uint32(rawHostIp);
      if (hostAddr === null) {
        return 'Host peer IP must be a valid IPv4 address.';
      }
      if (isForbiddenOobIpv4(hostAddr)) {
        return 'Host peer IP cannot be loopback, link-local, multicast, unspecified, reserved, or broadcast.';
      }
      if (((hostAddr & mask) >>> 0) !== networkAddr) {
        return 'Host peer IP must be inside the Device static IP / CIDR subnet.';
      }
      if (hostAddr === networkAddr || hostAddr === broadcastAddr) {
        return 'Host peer IP cannot be the subnet network or broadcast address.';
      }
      if (hostAddr === guestAddr) {
        return 'Host peer IP cannot equal the device IP in Device static IP / CIDR.';
      }
    }
  } else if (rawMode === 'dhcp_server') {
    const rawTarget = typeof options.mgmtDhcpTarget === 'string' ? options.mgmtDhcpTarget.trim() : '';
    if (rawTarget !== '' && rawTarget.toLowerCase() !== 'gateway') {
      const targetAddr = parseIpv4Uint32(rawTarget);
      if (targetAddr === null) {
        return 'Device target IP must be "gateway" or a valid IPv4 address.';
      }
      if (isForbiddenOobIpv4(targetAddr)) {
        return 'Device target IP cannot be loopback, link-local, multicast, unspecified, reserved, or broadcast.';
      }
    }
  }

  return null;
}
