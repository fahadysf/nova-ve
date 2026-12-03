/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

import { browser } from '$app/environment';
import { goto } from '$app/navigation';
import { authStore } from '$lib/stores/session';
import { toastStore } from '$lib/stores/toasts';
import type { ApiResponse } from '$lib/types';

const API_BASE = '/api';

export class ApiError extends Error {
  statusCode: number;
  responseCode?: number;
  unauthorized: boolean;
  /** Request field the server blames, e.g. ``config.cidr`` (#320). */
  field?: string;
  /** Subnet a rejected CIDR overlaps, and what owns it (409 conflicts, #325). */
  conflictingCidr?: string;
  source?: string;
  /** Stable machine code the server attaches to a refusal, e.g. `stale_revision` (#429). */
  reason?: string;
  /** Raw error payload body (#436), e.g. dependency lists on 409 refusals. */
  data?: unknown;
  /** Where in the request the server blames, e.g. `tasks[0].steps[1].checks[0].command` (#564). */
  path?: string;

  constructor(
    message: string,
    options?: {
      statusCode?: number;
      responseCode?: number;
      unauthorized?: boolean;
      field?: string;
      conflictingCidr?: string;
      source?: string;
      reason?: string;
      data?: unknown;
      path?: string;
    }
  ) {
    super(message);
    this.field = options?.field;
    this.conflictingCidr = options?.conflictingCidr;
    this.source = options?.source;
    this.reason = options?.reason;
    this.data = options?.data;
    this.path = options?.path;
    this.name = 'ApiError';
    this.statusCode = options?.statusCode ?? 0;
    this.responseCode = options?.responseCode;
    this.unauthorized = options?.unauthorized ?? false;
  }
}

interface ApiRequestOptions extends Omit<RequestInit, 'body'> {
  body?: BodyInit | Record<string, unknown> | null;
  retry?: number;
  suppressToast?: boolean;
}

function buildUrl(path: string): string {
  if (path.startsWith('/api/')) {
    return path;
  }

  if (path.startsWith('/')) {
    return `${API_BASE}${path}`;
  }

  return `${API_BASE}/${path}`;
}

function normalizeBody(body: ApiRequestOptions['body'], headers: Headers): BodyInit | null | undefined {
  if (body == null || body instanceof FormData || typeof body === 'string' || body instanceof URLSearchParams || body instanceof Blob) {
    return body as BodyInit | null | undefined;
  }

  if (!headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }

  return JSON.stringify(body);
}

async function redirectToLogin() {
  authStore.clear();
  if (browser && window.location.pathname !== '/login') {
    const next = encodeURIComponent(window.location.pathname + window.location.search);
    await goto(`/login?next=${next}`);
  }
}

export async function apiRequest<T>(path: string, options: ApiRequestOptions = {}): Promise<ApiResponse<T>> {
  const method = options.method ?? 'GET';
  const retry = options.retry ?? (method === 'GET' ? 1 : 0);
  let attempt = 0;

  while (attempt <= retry) {
    const headers = new Headers(options.headers ?? {});

    try {
      const response = await fetch(buildUrl(path), {
        ...options,
        method,
        headers,
        credentials: 'include',
        body: normalizeBody(options.body, headers)
      });

      const payload = (await response.json()) as ApiResponse<T>;
      const unauthorized = response.status === 401 || payload.code === 401 || payload.status === 'unauthorized';

      if (unauthorized) {
        await redirectToLogin();
        throw new ApiError(payload.message || 'Your session has expired.', {
          statusCode: response.status,
          responseCode: payload.code,
          unauthorized: true
        });
      }

      if (!response.ok || payload.code >= 400 || payload.status === 'fail' || payload.status === 'error') {
        const detail = payload as {
          field?: string;
          conflicting_cidr?: string;
          source?: string;
          reason?: string;
          path?: string;
          data?: { reason?: string } & Record<string, unknown> | null;
        };
        throw new ApiError(payload.message || 'Request failed.', {
          statusCode: response.status,
          responseCode: payload.code,
          field: detail.field,
          path: typeof detail.path === 'string' ? detail.path : undefined,
          conflictingCidr: detail.conflicting_cidr,
          source: detail.source,
          // #436 F7: ClusterError.envelope() puts `reason` at the top
          // level; some older routes nest it under `data`. Read both.
          reason: detail.reason ?? detail.data?.reason,
          data: detail.data ?? undefined
        });
      }

      return payload;
    } catch (error) {
      const isApiError = error instanceof ApiError;
      const canRetry = !isApiError && attempt < retry;
      attempt += 1;

      if (canRetry) {
        await new Promise((resolve) => setTimeout(resolve, 250));
        continue;
      }

      const message = isApiError ? error.message : 'Unable to reach the API. Check the backend connection and try again.';
      if (!options.suppressToast) {
        toastStore.push(message, 'error');
      }
      throw isApiError ? error : new ApiError(message);
    }
  }

  throw new ApiError('Request failed.');
}

export async function apiGetBlob(path: string, signal?: AbortSignal): Promise<Blob> {
  const response = await fetch(buildUrl(path), { credentials: 'include', signal });
  if (response.ok) return response.blob();

  const payload = await response.json().catch(() => null) as Partial<ApiResponse<unknown>> | null;
  const unauthorized = response.status === 401;
  if (unauthorized && !signal?.aborted) await redirectToLogin();
  throw new ApiError(payload?.message || 'Download failed.', {
    statusCode: response.status,
    responseCode: payload?.code,
    unauthorized,
  });
}

/**
 * POST for a blob download (e.g. the interface packet capture, #436) and
 * return the successful `Response` so the caller can read headers (filename,
 * capture metadata) before calling `.blob()`. Auth and failure handling
 * mirror `apiGetBlob`; the structured refusal envelope's `reason` is kept
 * on the thrown `ApiError`. A caller-initiated abort propagates untouched.
 */
export async function apiPostDownload(path: string, signal?: AbortSignal): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(buildUrl(path), { method: 'POST', credentials: 'include', signal });
  } catch (error) {
    // Keep a caller-initiated abort distinguishable from a backend outage.
    if (signal?.aborted) throw error;
    throw new ApiError('Unable to reach the API. Check the backend connection and try again.');
  }
  if (response.ok) return response;

  const payload = await response.json().catch(() => null) as (Partial<ApiResponse<unknown>> & { reason?: string }) | null;
  const unauthorized = response.status === 401;
  if (unauthorized && !signal?.aborted) await redirectToLogin();
  throw new ApiError(payload?.message || 'Download failed.', {
    statusCode: response.status,
    responseCode: payload?.code,
    reason: payload?.reason,
    unauthorized,
  });
}

export async function apiGetData<T>(path: string, options: ApiRequestOptions = {}): Promise<T> {
  const response = await apiRequest<T>(path, { ...options, method: options.method ?? 'GET' });
  return response.data;
}

export async function moveLab(labPath: string, targetFolder: string) {
  return apiRequest(`/labs/_${labPath}/move`, {
    method: 'POST',
    body: { target_folder: targetFolder }
  });
}
