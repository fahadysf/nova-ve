// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * NVRAM recovery points (#796): a stopped IOL/IOU or Dynamips node's NVRAM
 * history — versioned capture, listing, metadata-only comparison, digest-bound
 * restore review/selection, deletion and the versioned archive download.
 *
 * Every payload here is metadata: names, labels, timestamps, byte counts and
 * SHA-256 digests. The archive bytes travel only in the download stream,
 * never in JSON. Invalid points may arrive as bare summaries (name/valid/
 * active/error), so the list type keeps its non-identity fields optional.
 */

import { apiRequest } from '$lib/api';

/** Per-component metadata of a recovery point (`component_metadata`, #796). */
export interface NvramComponentMeta {
  name: string;
  member: string;
  component: string;
  bytes: number;
  sha256: string;
}

/**
 * One recovery point as listed by the backend, newest first. A verified
 * versioned point fills every field; a corrupt archive degrades to
 * ``{name, valid: false, active: false, error}``.
 */
export interface NvramRecoveryPoint {
  name: string;
  valid: boolean;
  active: boolean;
  label?: string | null;
  captured_at?: string | null;
  bytes?: number | null;
  sha256?: string | null;
  manifest_sha256?: string | null;
  files?: NvramComponentMeta[] | null;
  legacy_source?: boolean;
  legacy?: boolean;
  error?: string | null;
}

/** One side of a comparison: identity plus the manifest digest. */
export interface NvramComparisonSide {
  name: string;
  sha256: string;
  manifest_sha256: string;
}

export type NvramCompareStatus = 'added' | 'removed' | 'changed' | 'unchanged';

/** One side's facts for a component: identity, byte count and digest. */
export interface NvramComparisonComponentSide {
  name: string | null;
  component: string;
  bytes: number;
  sha256: string;
}

/**
 * One per-side component entry of a `compare` result (`compare_component_sets`):
 * the component key, its status against the other side, and each side's
 * facts. `left` is `null` for `added` entries, `right` is `null` for
 * `removed` entries; `changed` exposes both hashes. No payload.
 */
export interface NvramComparisonComponent {
  component: string;
  status: NvramCompareStatus;
  left: NvramComparisonComponentSide | null;
  right: NvramComparisonComponentSide | null;
}

/** The `compare` result: two identities plus a hash-only component diff. */
export interface NvramComparison {
  left: NvramComparisonSide;
  right: NvramComparisonSide;
  components: NvramComparisonComponent[];
}

/**
 * Compile-time guard (#796): `compare` entries are exactly the backend's
 * per-side `{component, status, left, right}` — reintroducing a flattened
 * single-side field fails `npm run check` here instead of drifting from
 * `compare_component_sets`.
 */
type ExactKeys<T, K extends PropertyKey> = Exclude<keyof T, K> extends never
  ? Exclude<K, keyof T> extends never
    ? true
    : never
  : never;
const _PER_SIDE_COMPARE_ENTRY: ExactKeys<
  NvramComparisonComponent,
  'component' | 'status' | 'left' | 'right'
> = true;

/** Point identity as carried by restore reviews and results. */
export interface NvramPointMeta {
  name: string;
  label: string | null;
  captured_at: string | null;
  bytes: number;
  sha256: string;
  manifest_sha256: string;
  legacy_source: boolean;
  active?: boolean;
}

export type NvramRestoreAction = 'create' | 'replace' | 'unchanged';

/** What selecting a point does to one component — metadata only, never payload. */
export interface NvramRestoreComponent {
  name: string;
  member: string;
  component: string;
  bytes: number;
  sha256: string;
  action: NvramRestoreAction;
  /** True when the component exists only on the node's current state. */
  omitted: boolean;
}

/** One template/image difference between the archive and the node. */
export interface NvramRestoreMismatch {
  kind: string;
  archive: string | null;
  current: string | null;
}

/** Informational origin differences (foreign lab/node) that do not block. */
export interface NvramRestoreProvenance {
  lab_id?: string;
  node?: { id?: number; name?: string };
}

/**
 * The `restore-review` result: the digest-bound projection of selecting one
 * point. Carries the selected/active metadata, per-component effects,
 * mismatches, provenance and the downtime explanation — plus
 * ``acknowledge_required`` and the ``review_digest`` itself.
 */
export interface NvramRestoreReview {
  lab_id?: string;
  lab_revision?: number | string | null;
  node?: Record<string, unknown>;
  selected: NvramPointMeta;
  active: NvramPointMeta | null;
  current_files: NvramComponentMeta[];
  components: NvramRestoreComponent[];
  mismatches: NvramRestoreMismatch[];
  provenance: NvramRestoreProvenance;
  acknowledged: boolean;
  next_boot: string;
  downtime: string;
  acknowledge_required: boolean;
  review_digest: string | null;
}

/** The `restore` result: the selection outcome and the now-active summary. */
export interface NvramRestoreResult {
  outcome: 'selected' | 'already_selected';
  active: NvramPointMeta;
  next_boot: string;
}

/**
 * Compile-time guard (#796): the engine restores with exactly the outcomes
 * above — widening the union fails `npm run check` here instead of letting
 * a fabricated value (e.g. a config-backup `restored`) drift in.
 */
type ExactUnion<T, K extends string> = [T] extends [K] ? ([K] extends [T] ? true : never) : never;
const _RESTORE_OUTCOME_EXACT: ExactUnion<
  NvramRestoreResult['outcome'],
  'selected' | 'already_selected'
> = true;

/**
 * The pending approval a personal access token's restore creates (#796 task
 * 12): HTTP 202 with the approval the account's signed-in user decides. The
 * dialog surfaces its metadata; it never dispatches a completed restore.
 */
export interface NvramRestoreApproval {
  id: string;
  operation: 'nvram_restore';
  state: 'pending';
  lab?: string;
  lab_id?: string;
  lab_name?: string;
  node_id?: number;
  node_name?: string;
  review_digest?: string;
  expires_at?: string;
}

/**
 * The `restore` answer, discriminated by what the server did (#796 task 16):
 * a signed-in session executes the selection (`executed`), while a personal
 * access token stores a pending approval (`approval_pending`, HTTP 202).
 */
export type NvramRestoreSelection =
  | ({ kind: 'executed' } & NvramRestoreResult)
  | { kind: 'approval_pending'; approval: NvramRestoreApproval };

function pointsPath(labId: string, nodeId: number): string {
  return `/labs/${labId}/nodes/${nodeId}/nvram-recovery-points`;
}

/**
 * Same-origin download URL of one versioned recovery point. Cookie auth
 * covers the plain anchor; the archive bytes stay in the response stream.
 */
export function nvramRecoveryDownloadUrl(labId: string, nodeId: number, name: string): string {
  return `/api${pointsPath(labId, nodeId)}/${encodeURIComponent(name)}`;
}

export async function listNvramRecoveryPoints(
  labId: string,
  nodeId: number
): Promise<NvramRecoveryPoint[]> {
  const response = await apiRequest<{ points: NvramRecoveryPoint[] }>(pointsPath(labId, nodeId), {
    suppressToast: true
  });
  return response.data?.points ?? [];
}

/**
 * Capture the stopped node's NVRAM as a versioned point. The optional label
 * is trimmed server-side too; a blank/absent label is sent as explicit null.
 */
export async function captureNvramRecoveryPoint(
  labId: string,
  nodeId: number,
  label: string | null
): Promise<NvramRecoveryPoint> {
  const response = await apiRequest<NvramRecoveryPoint>(pointsPath(labId, nodeId), {
    method: 'POST',
    body: { label },
    suppressToast: true
  });
  return response.data;
}

/**
 * Delete one inactive recovery point. The server refuses the active point
 * (``active_point``, 409); the thrown ApiError keeps that reason.
 */
export async function deleteNvramRecoveryPoint(
  labId: string,
  nodeId: number,
  name: string
): Promise<void> {
  await apiRequest<Record<string, never>>(
    `${pointsPath(labId, nodeId)}/${encodeURIComponent(name)}`,
    { method: 'DELETE', suppressToast: true }
  );
}

/**
 * Compare ``right`` (candidate) against ``left`` (baseline) by verified
 * component metadata — names, byte counts and SHA-256 only.
 */
export async function compareNvramRecoveryPoints(
  labId: string,
  nodeId: number,
  left: string,
  right: string
): Promise<NvramComparison> {
  const response = await apiRequest<NvramComparison>(`${pointsPath(labId, nodeId)}/compare`, {
    method: 'POST',
    body: { left, right },
    suppressToast: true
  });
  return response.data;
}

/**
 * Project what selecting ``name`` would change, without mutating anything.
 * The body carries only the mismatch acknowledgement; the answer is metadata,
 * effects and the 64-hex ``review_digest`` the restore must bind.
 */
export async function reviewNvramRecoveryRestore(
  labId: string,
  nodeId: number,
  name: string,
  acknowledgeMismatch = false
): Promise<NvramRestoreReview> {
  const response = await apiRequest<NvramRestoreReview>(
    `${pointsPath(labId, nodeId)}/${encodeURIComponent(name)}/restore-review`,
    {
      method: 'POST',
      body: { acknowledge_mismatch: acknowledgeMismatch },
      suppressToast: true
    }
  );
  return response.data;
}

/**
 * Execute a reviewed selection: ``reviewDigest`` names the review the server
 * recomputes under the node lock, and ``acknowledgeMismatch`` repeats the
 * review's acknowledgement. Drift refuses with the typed reason
 * (``stale_review``, ``mismatch_ack_required``, …) on the thrown ApiError.
 * A personal access token stores a pending approval instead: the 202 answer
 * discriminates to ``approval_pending``.
 */
export async function restoreNvramRecoveryPoint(
  labId: string,
  nodeId: number,
  name: string,
  reviewDigest: string,
  acknowledgeMismatch = false
): Promise<NvramRestoreSelection> {
  const response = await apiRequest<NvramRestoreResult | NvramRestoreApproval>(
    `${pointsPath(labId, nodeId)}/${encodeURIComponent(name)}/restore`,
    {
      method: 'POST',
      body: { review_digest: reviewDigest, acknowledge_mismatch: acknowledgeMismatch },
      suppressToast: true
    }
  );
  if (response.code === 202) {
    return { kind: 'approval_pending', approval: response.data as NvramRestoreApproval };
  }
  return { kind: 'executed', ...(response.data as NvramRestoreResult) };
}
