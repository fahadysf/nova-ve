// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Node configuration backups (#428) and their reviewed comparison (#767).
 *
 * The list/diff payloads describe archives and per-file provenance only;
 * configuration text reaches the browser exclusively as the bounded diff the
 * backend approved for the comparison. Nothing here logs config content.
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
