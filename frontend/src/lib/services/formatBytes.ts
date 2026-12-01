// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

const KB = 1024;
const MB = 1024 ** 2;
const GB = 1024 ** 3;

/**
 * Format a byte count with automatic unit selection across B, KB, MB, and GB (#521).
 * Negative or non-finite inputs clamp to `0 B`.
 */
export function formatDiskBytes(bytes: number | null | undefined): string {
  const value = Number(bytes ?? 0);
  if (!Number.isFinite(value) || value <= 0) return '0 B';
  if (value < KB) return `${Math.round(value)} B`;
  if (value < MB) return `${(value / KB).toFixed(1)} KB`;
  if (value < GB) return `${(value / MB).toFixed(1)} MB`;
  return `${(value / GB).toFixed(1)} GB`;
}
