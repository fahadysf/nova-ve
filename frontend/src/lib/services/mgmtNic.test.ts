// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from 'vitest';
import { describeMgmtNic, reservedMgmtInterfaceIndex } from './mgmtNic';

describe('reservedMgmtInterfaceIndex', () => {
  it('is null without a management NIC and for one after the data interfaces', () => {
    expect(reservedMgmtInterfaceIndex({ ethernet: 2, extras: { mgmt_access: true } })).toBeNull();
    expect(reservedMgmtInterfaceIndex({ ethernet: 2, extras: {} })).toBeNull();
  });

  it('is interface 0 for the first position when the node has interfaces', () => {
    expect(reservedMgmtInterfaceIndex({ ethernet: 2, extras: { mgmt_access: 'yes', mgmt_nic_position: 'first' } })).toBe(0);
    expect(reservedMgmtInterfaceIndex({ ethernet: 0, extras: { mgmt_access: 'yes', mgmt_nic_position: 'first' } })).toBeNull();
  });

  it('is the chosen interface for a manual position inside the data interfaces', () => {
    const extras = { mgmt_access: true, mgmt_nic_position: 'manual', mgmt_nic_index: '1' };

    expect(reservedMgmtInterfaceIndex({ ethernet: 2, extras })).toBe(1);
    expect(reservedMgmtInterfaceIndex({ ethernet: 2, extras: { ...extras, mgmt_nic_index: 2 } })).toBeNull();
    expect(reservedMgmtInterfaceIndex({ ethernet: 2, extras: { ...extras, mgmt_nic_index: 'x' } })).toBeNull();
  });
});

describe('describeMgmtNic', () => {
  it.each([
    [{ type: 'qemu', ethernet: 2, extras: { mgmt_access: true } }, 'after the data interfaces, DHCP client on the lab management bridge'],
    [
      { type: 'qemu', ethernet: 2, extras: { mgmt_access: true, mgmt_nic_position: 'first' } },
      'interface 0, DHCP client on the lab management bridge',
    ],
    [
      { type: 'qemu', ethernet: 2, extras: { mgmt_access: true, mgmt_mode: 'static', mgmt_static_cidr: '10.0.0.2/24' } },
      'after the data interfaces, static 10.0.0.2/24',
    ],
    [
      { type: 'qemu', ethernet: 2, extras: { mgmt_access: true, mgmt_mode: 'dhcp_server', mgmt_dhcp_target: '10.9.8.7' } },
      'after the data interfaces, node serves DHCP (target 10.9.8.7)',
    ],
    [{ type: 'docker', ethernet: 2, extras: { mgmt_access: true, mgmt_mode: 'static' } }, 'after the data interfaces, DHCP client on the lab management bridge'],
  ])('describes the NIC of %j', (node, expected) => {
    expect(describeMgmtNic(node)).toBe(expected);
  });

  it('is empty without a management NIC', () => {
    expect(describeMgmtNic({ type: 'qemu', extras: { mgmt_mode: 'static' } })).toBe('');
  });
});
