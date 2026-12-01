/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Console sign-in for the lab assistant (#561): per-node credentials the
 * assistant types at a login or enable prompt. The API is write-only — it
 * reports which fields are saved, never their values.
 */

import { apiRequest } from '$lib/api';

export interface ConsoleLoginFlags {
  username: boolean;
  password: boolean;
  enable_secret: boolean;
}

/** Fields to save; an omitted or empty field is left unchanged. */
export interface ConsoleLoginInput {
  username?: string;
  password?: string;
  enable_secret?: string;
}

function consoleLoginUrl(labId: string, nodeId: number): string {
  const lab = labId.split('/').filter(Boolean).map(encodeURIComponent).join('/');
  return `/labs/${lab}/nodes/${nodeId}/console-login`;
}

/** Read defensively: a missing or non-boolean flag means "not saved". */
export function normalizeConsoleLoginFlags(raw: unknown): ConsoleLoginFlags {
  const value = typeof raw === 'object' && raw !== null ? (raw as Record<string, unknown>) : {};
  return {
    username: value.username === true,
    password: value.password === true,
    enable_secret: value.enable_secret === true
  };
}

export async function getConsoleLogin(labId: string, nodeId: number): Promise<ConsoleLoginFlags> {
  const response = await apiRequest<unknown>(consoleLoginUrl(labId, nodeId), {
    suppressToast: true
  });
  return normalizeConsoleLoginFlags(response.data);
}

export async function saveConsoleLogin(
  labId: string,
  nodeId: number,
  input: ConsoleLoginInput
): Promise<ConsoleLoginFlags | null> {
  const body: Record<string, string> = {};
  for (const key of ['username', 'password', 'enable_secret'] as const) {
    const value = input[key];
    if (typeof value === 'string' && value !== '') body[key] = value;
  }
  const response = await apiRequest<unknown>(consoleLoginUrl(labId, nodeId), {
    method: 'PUT',
    body
  });
  return response.data == null ? null : normalizeConsoleLoginFlags(response.data);
}

export async function clearConsoleLogin(labId: string, nodeId: number): Promise<void> {
  await apiRequest<unknown>(consoleLoginUrl(labId, nodeId), { method: 'DELETE' });
}
