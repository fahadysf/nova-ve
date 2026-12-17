// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { apiGetBlob, apiRequest } from '$lib/api';

export interface BundleArtifactResult {
  kind: string;
  name: string;
  status: string;
  warnings: string[];
}

export interface BundleNodeMapping {
  node_id: number;
  node_name: string | null;
  status: string;
  artifacts: BundleArtifactResult[];
  warnings: string[];
}

export interface BundleImportResult {
  lab: { id: string; filename: string; path: string; name: string; revision: number };
  artifact_count: number;
  node_mapping: BundleNodeMapping[];
}

export function bundleFilenameForLab(labFile: string): string {
  return `${labFile.replace(/\.json$/i, '')}-bundle.tar.gz`;
}

export function bundleNameForFile(filename: string): string {
  return filename.replace(/\.(?:tar\.gz|tgz|tar)$/i, '').replace(/-bundle$/i, '') || 'Imported lab';
}

export function describeBundleWarning(warning: string): string {
  if (warning.startsWith('template_changed:')) {
    return `Template changed since export (${warning.slice('template_changed:'.length)})`;
  }
  if (warning.startsWith('platform_changed:')) {
    return `Dynamips platform changed since export (${warning.slice('platform_changed:'.length)})`;
  }
  switch (warning) {
    case 'image_changed':
      return 'Image changed since export';
    case 'template_does_not_declare_nvram_snapshot':
      return 'Current template does not declare NVRAM snapshots';
    case 'template_has_no_config_backup_recipe':
      return 'Current template has no configuration backup recipe';
    default:
      return warning;
  }
}

export async function downloadLabBundle(labPath: string, labFile: string): Promise<void> {
  const archive = await apiGetBlob(`/labs${labPath}/bundle`);
  const url = URL.createObjectURL(archive);
  const link = document.createElement('a');
  link.href = url;
  link.download = bundleFilenameForLab(labFile);
  document.body.appendChild(link);
  try {
    link.click();
  } finally {
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  }
}

export async function importLabBundle(file: File, folder: string): Promise<BundleImportResult> {
  const form = new FormData();
  form.append('file', file);
  form.append('path', folder);
  form.append('name', bundleNameForFile(file.name));
  const response = await apiRequest<BundleImportResult>('/labs/import-bundle', {
    method: 'POST',
    body: form,
  });
  return response.data;
}
