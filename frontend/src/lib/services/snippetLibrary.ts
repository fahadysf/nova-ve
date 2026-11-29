/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Presentation helpers for the administrator snippet library page (#429):
 * the starting YAML of a new definition and the checks that can run before
 * the server sees a save. The server validates the full schema either way.
 */

import type { SnippetConsoleRole, SnippetLibraryLimits } from '$lib/types';

/**
 * Starting point of a new custom definition: a typed variable with a
 * default, one capture and a restore step. Written for Cisco IOS-family
 * prompts; the prompt, error and command lines are what a different platform
 * changes.
 */
export const NEW_SNIPPET_YAML = `version: 1
id: my-snippet
name: My snippet
description: What this snippet captures
console: primary
variables:
  interface:
    type: string
    description: Interface name as entered on the device
    default: GigabitEthernet0/0
prompt: '(?m)^[A-Za-z0-9_.-]+#[ \\t]*$'
errors:
  - '(?m)^[ \\t]*% .*$'
steps:
  - command: terminal length 0
  - command: show running-config interface {{interface}}
    capture: interface-config
restore:
  - command: terminal length 24
    label: terminal length
`;

function byteLength(text: string): number {
  return new TextEncoder().encode(text).length;
}

export function kibLabel(bytes: number): string {
  return `${Math.max(1, Math.round(bytes / 1024))} KiB`;
}

/** Why a definition cannot be saved yet, or '' when it can be sent. */
export function snippetYamlProblem(yaml: string, maxBytes: number | null): string {
  if (!yaml.trim()) return 'Paste a snippet definition in YAML.';
  if (maxBytes !== null && byteLength(yaml) > maxBytes) {
    return `The definition is larger than the ${kibLabel(maxBytes)} limit.`;
  }
  return '';
}

export function describeSnippetConsole(role: SnippetConsoleRole | string): string {
  return role === 'second' ? 'Second console' : 'Primary console';
}

/** The library's limits as one line, e.g. "up to 256 custom definitions, 64 KiB per file, 64 documents per import". */
export function snippetLimitsLine(limits: SnippetLibraryLimits | null): string {
  if (!limits) return '';
  return `up to ${limits.max_definitions} custom definitions, ${kibLabel(limits.max_file_bytes)} per file, ${limits.max_import_documents} documents per import`;
}

/**
 * Why an import file cannot be sent, or '' when it can. The server bounds a
 * whole upload to one definition's worth of bytes, however many documents
 * it holds, and refuses an empty file.
 */
export function snippetImportProblem(file: File | undefined, maxBytes: number | null): string {
  if (!file) return '';
  if (file.size === 0) return 'Choose a non-empty YAML file.';
  if (maxBytes !== null && file.size > maxBytes) return `Imports must be ${kibLabel(maxBytes)} or smaller.`;
  return '';
}
