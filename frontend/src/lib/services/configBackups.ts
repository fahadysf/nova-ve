// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Node configuration backups (#428), their reviewed comparison (#767) and
 * the reviewed restore of one archive into a stopped node (#767).
 *
 * The list/diff payloads describe archives and per-file provenance only;
 * configuration text reaches the browser exclusively as the bounded diff the
 * backend approved for the comparison. Restore reviews and results carry
 * metadata, counts, warnings and effects — never configuration content.
 */

import { apiRequest } from '$lib/api';

/** One published archive as listed by the backend, newest first. */
export interface ConfigBackupSummary {
  name: string;
  bytes: number;
  captured_at: string | null;
  method: string | null;
  consistency: string | null;
  files: number | null;
}

export type ConfigDiffSourceKind = 'archive' | 'disk';

/** Self-describing summary of one diff side (`ConfigSource.identity`, #767). */
export interface ConfigDiffIdentity {
  archive?: string | null;
  manifest_sha256?: string | null;
  template?: string | null;
  image?: string | null;
  method?: string | null;
  consistency?: string | null;
  captured_at?: string | null;
  source_disk?: string | null;
}

export interface ConfigDiffSource {
  kind: ConfigDiffSourceKind;
  identity: ConfigDiffIdentity;
}

/** Per-side file facts: provenance, size and content hash. */
export interface ConfigDiffSide {
  fs: string;
  disk_path: string;
  bytes: number;
  sha256: string;
}

export type ConfigDiffStatus = 'added' | 'removed' | 'changed' | 'unchanged';

export interface ConfigDiffFile {
  path: string;
  status: ConfigDiffStatus;
  left: ConfigDiffSide | null;
  right: ConfigDiffSide | null;
  /** False when either payload was not strict UTF-8 (binary file); changed entries only. */
  text?: boolean;
  /** Bounded unified diff, headered with each side's disk path; changed entries only. */
  diff?: string | null;
  /** True when an input byte cap or the line cap bounded the diff; changed entries only. */
  truncated?: boolean;
}

export interface ConfigBackupCounts {
  added: number;
  removed: number;
  changed: number;
  unchanged: number;
}

/** The `diff_sources` result: right (candidate) compared against left (baseline). */
export interface ConfigBackupDiff {
  left: ConfigDiffSource;
  right: ConfigDiffSource;
  counts: ConfigBackupCounts;
  files: ConfigDiffFile[];
  diff_digest: string;
}

function backupsPath(labId: string, nodeId: number): string {
  return `/labs/${labId}/nodes/${nodeId}/config-backups`;
}

export type ConfigRestoreFileAction = 'create' | 'replace' | 'unchanged' | 'disk_only';

/** One side of a reviewed restore file: provenance, size and digest only. */
export interface ConfigRestoreSide {
  fs?: string | null;
  disk_path?: string | null;
  bytes?: number | null;
  sha256?: string | null;
  member?: string | null;
}

/** What restoring does to one recipe path — never its content (#767). */
export interface ConfigRestoreFile {
  path: string;
  action: ConfigRestoreFileAction;
  deletes: boolean;
  current: ConfigRestoreSide | null;
  archive: ConfigRestoreSide | null;
}

export interface ConfigRestoreCounts {
  create: number;
  replace: number;
  unchanged: number;
  disk_only: number;
}

export interface ConfigRestoreEffects {
  requires_stopped: boolean;
  downtime: string;
  summary: string;
}

export interface ConfigRestoreMismatch {
  field: string;
  archive: string | null;
  current: string | null;
}

/** The archive identity a review/restore result is bound to. */
export interface ConfigRestoreArchiveIdentity {
  name: string;
  manifest_sha256: string;
  template?: string | null;
  image?: string | null;
  method?: string | null;
  consistency?: string | null;
  captured_at?: string | null;
}

/**
 * The `restore-review` result (#767): the node's stopped disk is the
 * baseline and the archive the candidate. Metadata, counts, warnings and
 * effects only — no configuration payload is fetched or rendered. The
 * review is executable (and carries its 64-hex `review_digest`) only once
 * every template/image mismatch is acknowledged.
 */
export interface ConfigRestoreReview {
  current: ConfigDiffSource;
  archive: ConfigRestoreArchiveIdentity;
  mismatches: ConfigRestoreMismatch[];
  warnings: string[];
  effects: ConfigRestoreEffects;
  counts: ConfigRestoreCounts;
  files: ConfigRestoreFile[];
  acknowledgement_required: boolean;
  acknowledged: boolean;
  executable: boolean;
  review_digest: string | null;
}

/** Per-file provenance of one applied restore (the `restore` result). */
export interface ConfigRestoreResultFile {
  path: string;
  action: ConfigRestoreFileAction;
  fs?: string | null;
  disk_path?: string | null;
  sha256?: string | null;
  bytes?: number | null;
}

/** The `restore` result: identities, digest, counts, outcome — no payload. */
export interface ConfigRestoreResult {
  archive: { name: string; manifest_sha256: string };
  review_digest: string;
  counts: ConfigRestoreCounts;
  files: ConfigRestoreResultFile[];
  target?: string | null;
  outcome: string;
}

/**
 * Same-origin download URL of one published archive (#428). Cookie auth
 * covers the plain anchor, matching the published-capture download URLs.
 */
export function configBackupDownloadUrl(labId: string, nodeId: number, name: string): string {
  return `/api${backupsPath(labId, nodeId)}/${encodeURIComponent(name)}`;
}

export async function listConfigBackups(labId: string, nodeId: number): Promise<ConfigBackupSummary[]> {
  const response = await apiRequest<{ backups: ConfigBackupSummary[] }>(backupsPath(labId, nodeId), {
    suppressToast: true
  });
  return response.data?.backups ?? [];
}

/**
 * Compare ``rightArchive`` (candidate) against ``leftArchive`` (baseline);
 * a null/omitted ``rightArchive`` reads the node's stopped disk instead.
 */
export async function diffConfigBackups(
  labId: string,
  nodeId: number,
  leftArchive: string,
  rightArchive: string | null
): Promise<ConfigBackupDiff> {
  const response = await apiRequest<ConfigBackupDiff>(`${backupsPath(labId, nodeId)}/diff`, {
    method: 'POST',
    body: { left_archive: leftArchive, right_archive: rightArchive },
    suppressToast: true
  });
  return response.data;
}

/**
 * Preview exactly what restoring ``name`` would change (#767). The body
 * carries only the mismatch acknowledgement; the answer is metadata,
 * counts, warnings and effects — never configuration content.
 */
export async function reviewConfigBackupRestore(
  labId: string,
  nodeId: number,
  name: string,
  acknowledgeMismatch = false
): Promise<ConfigRestoreReview> {
  const response = await apiRequest<ConfigRestoreReview>(
    `${backupsPath(labId, nodeId)}/${encodeURIComponent(name)}/restore-review`,
    {
      method: 'POST',
      body: { acknowledge_mismatch: acknowledgeMismatch },
      suppressToast: true
    }
  );
  return response.data;
}

/**
 * Execute a reviewed restore (#767): ``reviewDigest`` names the current
 * review and ``acknowledgeMismatch`` repeats the review's acknowledgement.
 * Refusals keep the server's typed ``reason`` (``stale_review``,
 * ``mismatch_ack_required``, ``node_running``, …) on the thrown ApiError.
 */
export async function restoreConfigBackup(
  labId: string,
  nodeId: number,
  name: string,
  reviewDigest: string,
  acknowledgeMismatch = false
): Promise<ConfigRestoreResult> {
  const response = await apiRequest<ConfigRestoreResult>(
    `${backupsPath(labId, nodeId)}/${encodeURIComponent(name)}/restore`,
    {
      method: 'POST',
      body: { review_digest: reviewDigest, acknowledge_mismatch: acknowledgeMismatch },
      suppressToast: true
    }
  );
  return response.data;
}
