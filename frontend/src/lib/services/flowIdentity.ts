// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * #801 — identity stabilization for per-frame canvas projections.
 *
 * The collapse morph re-projects the whole flow canvas once per animation
 * frame. Rebuilding every node/edge object each frame forced Svelte Flow,
 * LinkEdge and Port to re-diff and re-route the entire canvas per frame
 * (O(nodes x links) work while only one card changes). Stabilizing identity
 * fixes that: an entry whose serialized content is unchanged keeps its
 * previous object, so everything not affected by the morph is skipped by
 * downstream reactive consumers.
 *
 * Serialization deliberately drops functions: the flow-node data callbacks
 * close over component-stable scope, so reusing the previous closure is
 * behaviorally identical, and per-frame closure identities must not defeat
 * the cache.
 */
export function createIdentityStabilizer<T extends { id: string }>() {
  const cache = new Map<string, { sig: string; value: T }>();

  return {
    stabilize(value: T): T {
      const sig = JSON.stringify(value);
      const hit = cache.get(value.id);
      if (hit && hit.sig === sig) return hit.value;
      cache.set(value.id, { sig, value });
      return value;
    },

    /** Drop entries whose ids are no longer in the live set (deleted nodes/edges). */
    retain(liveIds: Set<string>): void {
      for (const key of [...cache.keys()]) {
        if (!liveIds.has(key)) cache.delete(key);
      }
    },

    forget(id: string): void {
      cache.delete(id);
    },

    clear(): void {
      cache.clear();
    },
  };
}
