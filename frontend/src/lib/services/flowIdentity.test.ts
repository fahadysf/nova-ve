// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from 'vitest';
import { createIdentityStabilizer } from './flowIdentity';

describe('flowIdentity (#801)', () => {
  it('returns the same object while content is unchanged', () => {
    const stabilizer = createIdentityStabilizer<{ id: string; w: number }>();
    const first = stabilizer.stabilize({ id: 'node1', w: 72 });
    // A fresh, deep-equal object (what each projection frame builds) keeps
    // the previous identity.
    expect(stabilizer.stabilize({ id: 'node1', w: 72 })).toBe(first);
  });

  it('adopts the new object when content changes and keeps it stable after', () => {
    const stabilizer = createIdentityStabilizer<{ id: string; w: number }>();
    const first = stabilizer.stabilize({ id: 'node1', w: 72 });
    const morphed = stabilizer.stabilize({ id: 'node1', w: 80 });
    expect(morphed).not.toBe(first);
    expect(morphed.w).toBe(80);
    expect(stabilizer.stabilize({ id: 'node1', w: 80 })).toBe(morphed);
  });

  it('keeps distinct ids independent', () => {
    const stabilizer = createIdentityStabilizer<{ id: string; w: number }>();
    const a = stabilizer.stabilize({ id: 'node1', w: 72 });
    const b = stabilizer.stabilize({ id: 'node2', w: 72 });
    expect(b).not.toBe(a);
    expect(stabilizer.stabilize({ id: 'node1', w: 72 })).toBe(a);
  });

  it('drops entries that left the live set and keeps the rest', () => {
    const stabilizer = createIdentityStabilizer<{ id: string; w: number }>();
    const a = stabilizer.stabilize({ id: 'node1', w: 72 });
    stabilizer.stabilize({ id: 'node2', w: 72 });
    stabilizer.retain(new Set(['node1']));
    expect(stabilizer.stabilize({ id: 'node1', w: 72 })).toBe(a);
    // node2's cache line is gone: a fresh object is cached anew
    const b2 = stabilizer.stabilize({ id: 'node2', w: 72 });
    expect(stabilizer.stabilize({ id: 'node2', w: 72 })).toBe(b2);
  });

  it('serializes structurally — equal nested data keeps identity, functions are ignored', () => {
    const stabilizer = createIdentityStabilizer<{ id: string; data: Record<string, unknown> }>();
    const fn = () => {};
    const otherFn = () => {};
    const a = stabilizer.stabilize({ id: 'e1', data: { obstacles: [{ x: 1, y: 2, w: 3, h: 4 }], cb: fn } });
    // equal nested values but a different function reference — the cache
    // must hold, because retained closures are behaviorally identical.
    expect(stabilizer.stabilize({ id: 'e1', data: { obstacles: [{ x: 1, y: 2, w: 3, h: 4 }], cb: otherFn } })).toBe(a);
    const moved = stabilizer.stabilize({ id: 'e1', data: { obstacles: [{ x: 2, y: 2, w: 3, h: 4 }], cb: fn } });
    expect(moved).not.toBe(a);
  });
});
