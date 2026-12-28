// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * #796 — typed frontend client for a node's NVRAM recovery point history:
 * versioned capture, listing, metadata-only comparison, digest-bound restore
 * review/selection, deletion and the versioned download URL. The archives
 * themselves travel only in the download stream, never in JSON.
 */

import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api';
import {
  captureNvramRecoveryPoint,
  compareNvramRecoveryPoints,
  deleteNvramRecoveryPoint,
  listNvramRecoveryPoints,
  nvramRecoveryDownloadUrl,
  restoreNvramRecoveryPoint,
  reviewNvramRecoveryRestore,
  type NvramComparison,
  type NvramRecoveryPoint,
  type NvramRestoreResult,
  type NvramRestoreReview
} from '$lib/services/nvramRecoveryPoints';

const LAB = 'folder/demo.json';
const NODE_ID = 3;
const BASE = `/api/labs/${LAB}/nodes/${NODE_ID}/nvram-recovery-points`;

function envelope(data: unknown): Response {
  return new Response(JSON.stringify({ code: 200, status: 'success', message: 'ok', data }), {
    status: 200,
    headers: { 'Content-Type': 'application/json' }
  });
}

function pointSummary(overrides: Partial<NvramRecoveryPoint> = {}): NvramRecoveryPoint {
  return {
    name: '20261220T120000Z-pre-change.tar',
    label: 'pre-change',
    captured_at: '2026-12-20T12:00:00Z',
    bytes: 4096,
    sha256: 'aa'.repeat(32),
    manifest_sha256: 'bb'.repeat(32),
    files: [
      {
        name: 'nvram',
        member: 'files/nvram',
        component: 'nvram',
        bytes: 2048,
        sha256: 'cc'.repeat(32)
      }
    ],
    legacy_source: false,
    legacy: false,
    valid: true,
    active: false,
    ...overrides
  };
}

describe('nvramRecoveryPoints client (#796)', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('lists recovery points from the GET path and maps data.points', async () => {
    const points = [pointSummary(), pointSummary({ name: '20261221T080000Z.tar', active: true })];
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(envelope({ points }));

    const result = await listNvramRecoveryPoints(LAB, NODE_ID);
    expect(result).toEqual(points);
    expect(fetchMock).toHaveBeenCalledWith(`${BASE}`, expect.objectContaining({ method: 'GET' }));
  });

  it('captures with the exact {label} JSON body, including null', async () => {
    const fetchMock = vi
      .spyOn(globalThis, 'fetch')
      .mockImplementation(() => Promise.resolve(envelope(pointSummary())));

    await captureNvramRecoveryPoint(LAB, NODE_ID, 'before upgrade');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    let [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(BASE);
    expect(init?.method).toBe('POST');
    expect(JSON.parse(String(init?.body))).toEqual({ label: 'before upgrade' });

    fetchMock.mockClear();
    await captureNvramRecoveryPoint(LAB, NODE_ID, null);
    [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(String(init?.body))).toEqual({ label: null });
  });

  it('deletes by encoded point name on the DELETE path', async () => {
    const fetchMock = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValue(
        new Response(JSON.stringify({ code: 200, status: 'success', message: 'deleted' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' }
        })
      );

    const name = '20261220T120000Z-my point.tar';
    await deleteNvramRecoveryPoint(LAB, NODE_ID, name);
    expect(fetchMock).toHaveBeenCalledWith(
      `${BASE}/${encodeURIComponent(name)}`,
      expect.objectContaining({ method: 'DELETE' })
    );
  });

  it('compares two points with left/right on the compare path', async () => {
    const comparison: NvramComparison = {
      left: { name: 'a.tar', sha256: 'aa'.repeat(32), manifest_sha256: 'ab'.repeat(32) },
      right: { name: 'b.tar', sha256: 'bb'.repeat(32), manifest_sha256: 'bc'.repeat(32) },
      components: [
        {
          name: 'nvram',
          component: 'nvram',
          bytes: 2048,
          sha256: 'cc'.repeat(32),
          status: 'changed'
        }
      ]
    };
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(envelope(comparison));

    const result = await compareNvramRecoveryPoints(LAB, NODE_ID, 'a.tar', 'b.tar');
    expect(result).toEqual(comparison);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`${BASE}/compare`);
    expect(init?.method).toBe('POST');
    expect(JSON.parse(String(init?.body))).toEqual({ left: 'a.tar', right: 'b.tar' });
  });

  it('reviews a restore with only the acknowledge_mismatch flag', async () => {
    const review: NvramRestoreReview = {
      selected: {
        name: 'a.tar',
        label: 'pre-change',
        captured_at: '2026-12-20T12:00:00Z',
        bytes: 4096,
        sha256: 'aa'.repeat(32),
        manifest_sha256: 'ab'.repeat(32),
        legacy_source: false
      },
      active: null,
      current_files: [],
      components: [
        {
          name: 'nvram',
          member: 'files/nvram',
          component: 'nvram',
          bytes: 2048,
          sha256: 'cc'.repeat(32),
          action: 'create',
          omitted: false
        }
      ],
      mismatches: [{ kind: 'image', archive: 'img-old', current: 'img-new' }],
      provenance: {},
      acknowledged: false,
      next_boot: 'Saved',
      downtime: 'Keep the node stopped while the selection changes.',
      acknowledge_required: true,
      review_digest: 'dd'.repeat(32)
    };
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(envelope(review));

    const result = await reviewNvramRecoveryRestore(LAB, NODE_ID, 'a.tar', true);
    expect(result).toEqual(review);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`${BASE}/${encodeURIComponent('a.tar')}/restore-review`);
    expect(init?.method).toBe('POST');
    expect(JSON.parse(String(init?.body))).toEqual({ acknowledge_mismatch: true });
  });

  it('types the executed restore outcome as exactly the engine\'s two values', async () => {
    const selected: NvramRestoreResult = {
      outcome: 'selected',
      active: {
        name: 'a.tar',
        label: 'pre-change',
        captured_at: '2026-12-20T12:00:00Z',
        bytes: 4096,
        sha256: 'aa'.repeat(32),
        manifest_sha256: 'ab'.repeat(32),
        legacy_source: false,
        active: true
      },
      next_boot: 'Saved'
    };
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      envelope({ ...selected, outcome: 'already_selected' })
    );
    const replayed = await restoreNvramRecoveryPoint(LAB, NODE_ID, 'a.tar', 'dd'.repeat(32), false);
    expect(replayed).toEqual({ kind: 'executed', ...selected, outcome: 'already_selected' });
    expect(selected.outcome).toBe('selected');
    // Compile-time guard (checked by npm run check): no other outcome value
    // is assignable; a config-backup 'restored' must not typecheck.
    // @ts-expect-error the engine only returns 'selected' | 'already_selected'
    const bogus: NvramRestoreResult['outcome'] = 'restored';
    expect(bogus).toBe('restored');
  });

  it('restores with the review digest and acknowledgement', async () => {
    const resultPayload: NvramRestoreResult = {
      outcome: 'selected',
      active: {
        name: 'a.tar',
        label: 'pre-change',
        captured_at: '2026-12-20T12:00:00Z',
        bytes: 4096,
        sha256: 'aa'.repeat(32),
        manifest_sha256: 'ab'.repeat(32),
        legacy_source: false,
        active: true
      },
      next_boot: 'Saved'
    };
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(envelope(resultPayload));

    const result = await restoreNvramRecoveryPoint(LAB, NODE_ID, 'a.tar', 'dd'.repeat(32), true);
    expect(result).toEqual({ kind: 'executed', ...resultPayload });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`${BASE}/${encodeURIComponent('a.tar')}/restore`);
    expect(init?.method).toBe('POST');
    expect(JSON.parse(String(init?.body))).toEqual({
      review_digest: 'dd'.repeat(32),
      acknowledge_mismatch: true
    });
  });

  it('maps a 202 pending approval to the approval_pending selection', async () => {
    const approval = {
      id: 'approval-1',
      operation: 'nvram_restore',
      state: 'pending',
      lab: `/${LAB}`,
      lab_id: 'lab-uuid',
      lab_name: 'demo',
      node_id: NODE_ID,
      node_name: 'core-r1',
      review_digest: 'ee'.repeat(32),
      expires_at: '2026-12-26T13:00:00Z'
    };
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(
        JSON.stringify({ code: 202, status: 'success', message: 'Approval requested.', data: approval }),
        { status: 202, headers: { 'Content-Type': 'application/json' } }
      )
    );

    const result = await restoreNvramRecoveryPoint(LAB, NODE_ID, 'a.tar', 'dd'.repeat(32), false);
    expect(result).toEqual({ kind: 'approval_pending', approval });
    // Compile-time guard: the discriminated client union has exactly the two
    // kinds; a bare restore result must not typecheck as a selection.
    // @ts-expect-error a bare restore result is not a discriminated selection
    const bogus: import('$lib/services/nvramRecoveryPoints').NvramRestoreSelection = {
      outcome: 'selected',
      active: approval,
      next_boot: 'Saved'
    };
    expect(bogus).toBeTruthy();
  });

  it('maps the backend per-side comparison entries exactly, with null for the absent side', async () => {
    const side = (bytes: number, sha256: string) => ({ name: 'nvram', component: 'nvram', bytes, sha256 });
    const payload = {
      left: { name: 'a.tar', sha256: 'aa'.repeat(32), manifest_sha256: 'ab'.repeat(32) },
      right: { name: 'b.tar', sha256: 'bb'.repeat(32), manifest_sha256: 'bc'.repeat(32) },
      components: [
        {
          component: 'nvram',
          status: 'changed',
          left: side(2048, 'c1'.repeat(32)),
          right: side(4096, 'c2'.repeat(32))
        },
        {
          component: 'startup',
          status: 'removed',
          left: side(512, 'dd'.repeat(32)),
          right: null
        },
        {
          component: 'vlan.dat',
          status: 'added',
          left: null,
          right: side(128, 'ee'.repeat(32))
        },
        {
          component: 'private-config',
          status: 'unchanged',
          left: side(64, 'ff'.repeat(32)),
          right: side(64, 'ff'.repeat(32))
        }
      ]
    };
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(envelope(payload));

    const result = await compareNvramRecoveryPoints(LAB, NODE_ID, 'a.tar', 'b.tar');
    expect(result.left).toEqual(payload.left);
    expect(result.right).toEqual(payload.right);
    expect(result.components).toEqual(payload.components);
    const [changed, removed, added] = result.components;
    // A changed entry exposes both sides' hashes; added/removed use null.
    expect(changed.left?.sha256).toBe('c1'.repeat(32));
    expect(changed.right?.sha256).toBe('c2'.repeat(32));
    expect(removed.right).toBeNull();
    expect(removed.left?.sha256).toBe('dd'.repeat(32));
    expect(added.left).toBeNull();
    expect(added.right?.sha256).toBe('ee'.repeat(32));
    for (const entry of result.components) {
      // The backend emits per-side objects only; flattened side-picking
      // fields must not exist or be read.
      // @ts-expect-error flattened fields do not exist on per-side entries
      expect(entry.bytes).toBeUndefined();
      // @ts-expect-error flattened fields do not exist on per-side entries
      expect(entry.sha256).toBeUndefined();
      // @ts-expect-error flattened fields do not exist on per-side entries
      expect(entry.name).toBeUndefined();
    }
  });

  it('builds the exact versioned download URL with the encoded name', () => {
    const name = '20261220T120000Z-my point.tar';
    expect(nvramRecoveryDownloadUrl(LAB, NODE_ID, name)).toBe(
      `${BASE}/${encodeURIComponent(name)}`
    );
    expect(nvramRecoveryDownloadUrl(LAB, NODE_ID, 'plain.tar')).toBe(`${BASE}/plain.tar`);
  });

  it('propagates server refusals with their reason instead of returning partial data', async () => {
    const refusal = new Response(
      JSON.stringify({
        code: 409,
        status: 'fail',
        message: 'The active legacy recovery point can only be removed by purge.',
        reason: 'active_point'
      }),
      { status: 409, headers: { 'Content-Type': 'application/json' } }
    );
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(refusal);

    const failure = await deleteNvramRecoveryPoint(LAB, NODE_ID, 'legacy.tar').catch(
      (error: unknown) => error
    );
    expect(failure).toBeInstanceOf(ApiError);
    expect((failure as ApiError).reason).toBe('active_point');
    expect((failure as ApiError).message).toContain('only be removed by purge');

    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(
        JSON.stringify({ code: 500, status: 'fail', message: 'store exploded' }),
        { status: 500, headers: { 'Content-Type': 'application/json' } }
      )
    );
    await expect(listNvramRecoveryPoints(LAB, NODE_ID)).rejects.toThrow('store exploded');
  });
});
