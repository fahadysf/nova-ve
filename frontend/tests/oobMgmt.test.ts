// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from 'vitest';

import {
  isTruthyMgmt,
  isValidIpv4,
  normalizeMgmtMode,
  normalizeMgmtNicPosition,
  validateOobMgmtConfig,
} from '$lib/services/oobMgmt';

const baseValid = {
  nodeType: 'qemu',
  ethernet: 4,
  mgmtEnabled: true,
  mgmtPosition: 'last' as const,
  mgmtIndex: 0,
  mgmtMode: 'dhcp_client',
  mgmtStaticCidr: '',
  mgmtHostIp: '',
  mgmtDhcpTarget: '',
};

describe('oobMgmt normalization helpers', () => {
  it('parses truthy mgmt_access values', () => {
    expect(isTruthyMgmt(true)).toBe(true);
    expect(isTruthyMgmt('TRUE')).toBe(true);
    expect(isTruthyMgmt('1')).toBe(true);
    expect(isTruthyMgmt('yes')).toBe(true);
    expect(isTruthyMgmt('on')).toBe(true);
    expect(isTruthyMgmt('false')).toBe(false);
    expect(isTruthyMgmt('')).toBe(false);
    expect(isTruthyMgmt(undefined)).toBe(false);
  });

  it('normalizes mgmt_nic_position and restricts non-qemu mgmt_mode to dhcp_client', () => {
    expect(normalizeMgmtNicPosition('first')).toBe('first');
    expect(normalizeMgmtNicPosition('manual')).toBe('manual');
    expect(normalizeMgmtNicPosition('unknown')).toBe('last');

    expect(normalizeMgmtMode('qemu', 'STATIC')).toBe('static');
    expect(normalizeMgmtMode('qemu', 'dhcp_server')).toBe('dhcp_server');
    expect(normalizeMgmtMode('qemu', 'bogus')).toBe('dhcp_client');
    expect(normalizeMgmtMode('docker', 'static')).toBe('dhcp_client');
    expect(normalizeMgmtMode('iol', 'dhcp_server')).toBe('dhcp_client');
  });

  it('validates IPv4 dotted quads strictly without leading zeros or whitespace', () => {
    expect(isValidIpv4('192.168.1.99')).toBe(true);
    expect(isValidIpv4('0.0.0.0')).toBe(true);
    expect(isValidIpv4('255.255.255.255')).toBe(true);
    expect(isValidIpv4('192.168.01.1')).toBe(false);
    expect(isValidIpv4('192.168.1.256')).toBe(false);
    expect(isValidIpv4('192.168.1')).toBe(false);
    expect(isValidIpv4('192.168. 1.1')).toBe(false);
  });
});

describe('validateOobMgmtConfig — static mode boundaries & errors', () => {
  it('accepts /1 and /30 boundary subnets including high-bit IPv4 addresses', () => {
    expect(validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '128.0.0.2/1',
      mgmtHostIp: '223.255.255.254',
    })).toBeNull();

    expect(validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '192.168.1.1/30',
      mgmtHostIp: '192.168.1.2',
    })).toBeNull();

    expect(validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '192.168.1.99/24',
      mgmtHostIp: '',
    })).toBeNull();
  });

  it('rejects internal whitespace inside mgmt_static_cidr', () => {
    const errSpaceBeforeSlash = validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '192.168.1.99 /24',
    });
    expect(errSpaceBeforeSlash).toMatch(/Device static IP \/ CIDR/);

    const errSpaceAfterSlash = validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '192.168.1.99/ 24',
    });
    expect(errSpaceAfterSlash).toMatch(/Device static IP \/ CIDR/);

    const errTab = validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '192.168.1.99\t/24',
    });
    expect(errTab).toMatch(/Device static IP \/ CIDR/);
  });

  it('rejects out-of-range prefix lengths and missing CIDR', () => {
    expect(validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '',
    })).toMatch(/Device static IP \/ CIDR is required/);

    expect(validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '192.168.1.1/0',
    })).toMatch(/\/1 and \/30/);

    expect(validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '192.168.1.1/31',
    })).toMatch(/\/1 and \/30/);

    expect(validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '192.168.1.1/32',
    })).toMatch(/\/1 and \/30/);
  });

  it('rejects forbidden IPv4 ranges and subnet network/broadcast addresses', () => {
    for (const cidr of [
      '0.0.0.1/24',
      '127.0.0.1/24',
      '169.254.1.1/16',
      '224.0.0.1/24',
      '255.255.255.255/24',
    ]) {
      expect(validateOobMgmtConfig({
        ...baseValid,
        mgmtMode: 'static',
        mgmtStaticCidr: cidr,
      })).toMatch(/Device static IP \/ CIDR cannot be loopback/);
    }

    expect(validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '192.168.1.0/30',
    })).toMatch(/network or broadcast/);

    expect(validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '192.168.1.3/30',
    })).toMatch(/network or broadcast/);
  });

  it('validates mgmt_host_ip containment, broadcast/network, and inequality with device IP', () => {
    expect(validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '192.168.1.99/24',
      mgmtHostIp: '192.168.2.1',
    })).toMatch(/Host peer IP must be inside the Device static IP \/ CIDR subnet/);

    expect(validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '192.168.1.1/30',
      mgmtHostIp: '192.168.1.3',
    })).toMatch(/Host peer IP cannot be the subnet network or broadcast/);

    expect(validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'static',
      mgmtStaticCidr: '192.168.1.99/24',
      mgmtHostIp: '192.168.1.99',
    })).toMatch(/Host peer IP cannot equal the device IP in Device static IP \/ CIDR/);
  });
});

describe('validateOobMgmtConfig — dhcp_server & general guards', () => {
  it('accepts empty, gateway (case-insensitive), and valid unicast mgmt_dhcp_target', () => {
    for (const target of ['', 'gateway', 'GATEWAY', '10.10.10.2']) {
      expect(validateOobMgmtConfig({
        ...baseValid,
        mgmtMode: 'dhcp_server',
        mgmtDhcpTarget: target,
      })).toBeNull();
    }
  });

  it('rejects invalid or forbidden mgmt_dhcp_target values', () => {
    expect(validateOobMgmtConfig({
      ...baseValid,
      mgmtMode: 'dhcp_server',
      mgmtDhcpTarget: 'not-an-ip',
    })).toMatch(/Device target IP must be "gateway" or a valid IPv4 address/);

    for (const badTarget of ['0.0.0.0', '127.0.0.1', '169.254.1.1', '224.0.0.1', '255.255.255.255']) {
      expect(validateOobMgmtConfig({
        ...baseValid,
        mgmtMode: 'dhcp_server',
        mgmtDhcpTarget: badTarget,
      })).toMatch(/Device target IP cannot be loopback/);
    }
  });

  it('rejects non-dhcp_client modes for docker and enforces NIC index bounds', () => {
    expect(validateOobMgmtConfig({
      ...baseValid,
      nodeType: 'docker',
      mgmtMode: 'static',
    })).toMatch(/Only QEMU nodes support/);

    expect(validateOobMgmtConfig({
      ...baseValid,
      ethernet: 0,
      mgmtPosition: 'first',
    })).toMatch(/Ethernets is 0/);

    expect(validateOobMgmtConfig({
      ...baseValid,
      ethernet: 2,
      mgmtPosition: 'manual',
      mgmtIndex: 3,
    })).toMatch(/between 0 and 2/);
  });
});
