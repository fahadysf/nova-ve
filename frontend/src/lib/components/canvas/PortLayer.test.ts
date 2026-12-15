// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { render, screen } from '@testing-library/svelte';
import { describe, expect, it } from 'vitest';
import PortLayer from './PortLayer.svelte';
import type { NodeInterface } from '$lib/types';

const interfaces = [
  { index: 0, name: 'eth0' },
  { index: 1, name: 'eth1' },
] as unknown as NodeInterface[];

describe('PortLayer', () => {
  it('marks the interface the management NIC occupies', () => {
    render(PortLayer, { props: { nodeId: 1, interfaces, reservedMgmtInterfaceIndex: 0 } });

    expect(screen.getByTestId('port-mgmt-badge').getAttribute('title')).toBe('eth0 is the management NIC');
  });

  it('draws plain ports when no management NIC sits among the interfaces', () => {
    render(PortLayer, { props: { nodeId: 1, interfaces } });

    expect(screen.queryByTestId('port-mgmt-badge')).toBeNull();
  });
});
