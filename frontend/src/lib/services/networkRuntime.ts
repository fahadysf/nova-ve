// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Cross-host network runtime (#436 F3) — `GET /api/labs/{lab_path}/network-runtime`
 * (`routers/capture.py`): the real contract for a network's cluster view.
 *
 * ```json
 * { "data": { "networks": [{
 *   "network_id": 2, "network_uid": "lab.2", "scope": "cross_host",
 *   "vni": 12, "mtu": 1446, "service_host_id": "host-a",
 *   "participants": ["host-a", "host-b"], "deleting": false,
 *   "hosts": { "host-a": { "name": "Host A", "health": "ready",
 *                           "observation": { …network-contract.md… } } }
 * }] } }
 * ```
 *
 * The network *info* endpoint never returns a `cluster` section, so this
 * service is the read model for the "Cluster" section of the network info
 * panel. The WS `network_runtime` events carry per-host observations only;
 * the runtime-ui lane wires those — `refreshNetworkRuntime()` drops the
 * cache so its handler can force a re-read here.
 */

import { apiGetData } from '$lib/api';
import type { Readable } from 'svelte/store';
import { writable } from 'svelte/store';

/** Per-host entry of the network-runtime response. */
export interface NetworkRuntimeHost {
  name?: string | null;
  /** `ready`, `degraded`, or `unknown` — the controller computed it. */
  health?: string | null;
  /** The agent's observation dict (network-contract.md); rendered defensively. */
  observation?: Record<string, unknown> | null;
}

/** One network entry of the network-runtime response. */
export interface NetworkRuntimeNetwork {
  network_id: number;
  network_uid?: string | null;
  scope?: string | null;
  vni?: number | null;
  mtu?: number | null;
  service_host_id?: string | null;
  participants?: string[] | null;
  deleting?: boolean | null;
  hosts?: Record<string, NetworkRuntimeHost> | null;
}

interface NetworkRuntimeState {
  labPath: string | null;
  networks: NetworkRuntimeNetwork[];
  error: string | null;
}

const RUNTIME_PATH = (labPath: string) => `/labs/${labPath}/network-runtime`;

const CACHE_TTL_MS = 5_000;

interface CacheEntry {
  labPath: string;
  networks: NetworkRuntimeNetwork[];
  at: number;
}

interface InflightRequest {
  labPath: string;
  generation: number;
  promise: Promise<NetworkRuntimeNetwork[]>;
}

let cache: CacheEntry | null = null;
let inflight: InflightRequest | null = null;
/** Bumped by every refresh/reset: results of older requests are ignored. */
let generation = 0;
/** Token of the newest request; only its outcome may write state. */
let latestRequest = 0;

const { subscribe, update } = writable<NetworkRuntimeState>({
  labPath: null,
  networks: [],
  error: null
});

/**
 * Live cluster runtime for the current lab. Multiple open info panels share
 * one request per TTL window; failures keep the last data of the SAME lab
 * and surface the error without toasting (the section is supplementary).
 */
export const networkRuntimeStore: Readable<NetworkRuntimeState> = { subscribe };

/**
 * Drop the shared cache so the next load hits the wire (WS event hook). A
 * request already in flight is abandoned: it may carry pre-event data.
 */
export function refreshNetworkRuntime(): void {
  generation += 1;
  cache = null;
  inflight = null;
}

/**
 * Fetch the lab's network runtime. Standalone labs (and backends without
 * cluster records) resolve to an empty list — the panel then hides the
 * section. A missing route (404) is likewise quiet.
 */
export function loadNetworkRuntime(labPath: string): Promise<NetworkRuntimeNetwork[]> {
  if (cache && cache.labPath === labPath && Date.now() - cache.at < CACHE_TTL_MS) {
    return Promise.resolve(cache.networks);
  }
  if (inflight && inflight.labPath === labPath && inflight.generation === generation) {
    return inflight.promise;
  }
  const token = ++latestRequest;
  const startedIn = generation;
  // A result may write state only while it is the newest request of the
  // current generation (no refresh/reset and no later load since).
  const current = () => token === latestRequest && startedIn === generation;
  const promise = apiGetData<{ networks?: NetworkRuntimeNetwork[] }>(RUNTIME_PATH(labPath), {
    suppressToast: true,
    retry: 0
  })
    .then((data) => {
      const networks = Array.isArray(data?.networks) ? data.networks : [];
      if (current()) {
        cache = { labPath, networks, at: Date.now() };
        update(() => ({ labPath, networks, error: null }));
      }
      return networks;
    })
    .catch((error: unknown) => {
      const message = error instanceof Error ? error.message : String(error);
      let kept: NetworkRuntimeNetwork[] = [];
      update((state) => {
        // Keep the last runtime only for the same lab: after a lab switch a
        // stale read must not show the previous lab's VNI, MTU and hosts.
        kept = state.labPath === labPath ? state.networks : [];
        return current() ? { labPath, networks: kept, error: message } : state;
      });
      return kept;
    })
    .finally(() => {
      if (inflight?.promise === promise) inflight = null;
    });
  inflight = { labPath, generation: startedIn, promise };
  return promise;
}

/** Test hook: reset module state between cases. */
export function resetNetworkRuntimeCache(): void {
  refreshNetworkRuntime();
  latestRequest += 1;
  update(() => ({ labPath: null, networks: [], error: null }));
}

// --- Display mapping (F3: render `unknown` and `deleting` explicitly) -------

export type NetworkRuntimeHealth = 'ok' | 'warn' | 'error' | 'unknown';

export interface NetworkRuntimeHostView {
  level: NetworkRuntimeHealth;
  label: string;
  detail: string;
}

/** Map the controller's host health onto a row badge. */
export function runtimeHostHealth(host: NetworkRuntimeHost): NetworkRuntimeHostView {
  switch (host.health?.toLowerCase()) {
    case 'ready':
      return { level: 'ok', label: 'Ready', detail: 'Attachment healthy.' };
    case 'degraded':
      return {
        level: 'error',
        label: 'Degraded',
        detail: 'The attachment or its services are failing on this host.'
      };
    default:
      return {
        level: 'unknown',
        label: 'Unknown',
        detail: 'No current observation from this host — its state is unknown.'
      };
  }
}

/** Overall summary across the participating hosts. */
export function runtimeOverallHealth(network: NetworkRuntimeNetwork): NetworkRuntimeHostView {
  const views = Object.values(network.hosts ?? {}).map(runtimeHostHealth);
  if (views.length === 0) {
    return { level: 'unknown', label: 'Unknown', detail: 'No host observations yet.' };
  }
  if (views.some((view) => view.level === 'error')) {
    return {
      level: 'error',
      label: 'Degraded',
      detail: 'At least one participating host reports a failing attachment.'
    };
  }
  if (views.every((view) => view.level === 'ok')) {
    return { level: 'ok', label: 'Layer 2 connected', detail: 'All participating hosts are ready.' };
  }
  return {
    level: 'unknown',
    label: 'Partially unknown',
    detail: 'Some participating hosts have no current observation.'
  };
}

export const RUNTIME_HEALTH_STYLES: Record<NetworkRuntimeHealth, { dot: string; text: string }> = {
  ok: { dot: 'bg-emerald-400', text: 'text-emerald-300' },
  warn: { dot: 'bg-amber-400', text: 'text-amber-300' },
  error: { dot: 'bg-red-400', text: 'text-red-300' },
  unknown: { dot: 'bg-gray-500', text: 'text-gray-400' }
};

/** Overlay state from a host's observation dict, if it reported one. */
export function runtimeOverlayState(
  host: NetworkRuntimeHost
): { state: string | null; issues: string[] } {
  const overlay = host.observation?.['overlay'];
  if (!overlay || typeof overlay !== 'object') return { state: null, issues: [] };
  const state = (overlay as { state?: unknown }).state;
  const issuesRaw = (overlay as { issues?: unknown }).issues;
  const issues = Array.isArray(issuesRaw) ? issuesRaw.map((entry) => String(entry)) : [];
  return {
    state: typeof state === 'string' ? state : null,
    issues
  };
}

/** Managed-service state from the service host's observation, if any. */
export function runtimeServiceState(host: NetworkRuntimeHost): string | null {
  const service = host.observation?.['service'];
  if (!service || typeof service !== 'object') return null;
  const state = (service as { state?: unknown }).state;
  return typeof state === 'string' ? state : null;
}
