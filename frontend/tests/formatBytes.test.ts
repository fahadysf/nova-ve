// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from 'vitest';
import { formatDiskBytes } from '../src/lib/services/formatBytes';

describe('formatDiskBytes (#521)', () => {
  it('auto-selects B, KB, MB, and GB units', () => {
    expect(formatDiskBytes(0)).toBe('0 B');
    expect(formatDiskBytes(512)).toBe('512 B');
    expect(formatDiskBytes(1023)).toBe('1023 B');
    expect(formatDiskBytes(1024)).toBe('1.0 KB');
    expect(formatDiskBytes(1536)).toBe('1.5 KB');
    expect(formatDiskBytes(1024 ** 2)).toBe('1.0 MB');
    expect(formatDiskBytes(512 * 1024 ** 2)).toBe('512.0 MB');
    expect(formatDiskBytes(1024 ** 3)).toBe('1.0 GB');
    expect(formatDiskBytes(2.5 * 1024 ** 3)).toBe('2.5 GB');
  });

  it('clamps negative, null, undefined, and NaN values to 0 B', () => {
    expect(formatDiskBytes(-10)).toBe('0 B');
    expect(formatDiskBytes(null)).toBe('0 B');
    expect(formatDiskBytes(undefined)).toBe('0 B');
    expect(formatDiskBytes(Number.NaN)).toBe('0 B');
  });
});
