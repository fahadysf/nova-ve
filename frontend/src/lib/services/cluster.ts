// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Cluster service (#436) — API wrappers plus display helpers for the
 * multi-host cluster surfaces, following the controller contract draft
 * (controller-contract.md):
 *
 * - GET  /api/cluster/hosts                (admin)        {hosts, limit, cluster_enabled}
 * - GET  /api/cluster/hosts/{id}           (admin)        Host + dependencies
 * - POST /api/cluster/hosts/{id}/check     (admin)        retry readiness checks
 * - POST /api/cluster/hosts/{id}/drain|resume (admin)     {host, dependencies}
 * - DELETE /api/cluster/hosts/{id}         (admin)        409 host_has_dependencies|local_host_required
 * - POST /api/cluster/enrollment           (admin)        {name?} -> command (+ epoch-s expiry)
 * - GET  /api/cluster/placement?type=&image=&template=&cpu=&ram= (auth)   {hosts, cluster_enabled, limit}
 * - GET  /api/cluster/status               (auth)         {totals, hosts_reporting, hosts_total, hosts}
 *
 * Every read is best-effort: callers probe availability with
 * {@link isClusterUnavailable} and degrade to the single-host experience.
 * Telemetry is never assumed — a missing or stale sample must never look
 * like free capacity or a healthy host.
 */
import { apiGetData, apiRequest, ApiError } from '$lib/api';
import type {
  ClusterEnrollment,
  ClusterHost,
  ClusterHostCheck,
  ClusterHostDetail,
  ClusterStatus,
  ClusterStatusSummary,
  PlacementHost,
  PlacementOptions,
} from '$lib/types';

const CLUSTER_BASE = '/cluster';
const HOSTS_PATH = `${CLUSTER_BASE}/hosts`;
const PLACEMENT_PATH = `${CLUSTER_BASE}/placement`;
const STATUS_PATH = `${CLUSTER_BASE}/status`;

/** Contact is considered lost after this long without a management ping. */
export const HOST_CONTACT_STALE_SECONDS = 120;
/** Telemetry older than this (or missing) is flagged, not trusted. */
export const TELEMETRY_STALE_SECONDS = 90;
/** Host display names are reused for this long before a re-prime. */
const HOST_NAME_TTL_MS = 60_000;

// --- API wrappers -----------------------------------------------------------

/** Admin host inventory + release limit (`GET /api/cluster/hosts`). Pass
 * `suppressToast` for best-effort probes that degrade silently. */
export async function loadCluster(options: { suppressToast?: boolean } = {}): Promise<ClusterStatus> {
  return apiGetData<ClusterStatus>(HOSTS_PATH, options);
}

/** One host plus the dependencies that block its removal (`admin`). */
export async function loadClusterHost(hostId: string): Promise<ClusterHostDetail> {
  return apiGetData<ClusterHostDetail>(`${HOSTS_PATH}/${encodeURIComponent(hostId)}`, {
    suppressToast: true,
    retry: 0
  });
}

/** Re-run a host's readiness checks (`POST /api/cluster/hosts/{id}/check`). */
export async function checkHost(hostId: string): Promise<ClusterHost> {
  const response = await apiRequest<ClusterHost>(
    `${HOSTS_PATH}/${encodeURIComponent(hostId)}/check`,
    { method: 'POST', body: null }
  );
  return response.data;
}

/**
 * Placement choices any signed-in user may pin a node to. The optional
 * filters let the server explain eligibility for the node being configured
 * (runtime type, template, image, cpu, ram).
 */
export async function loadPlacementOptions(
  filters: {
    type?: string;
    image?: string;
    template?: string;
    cpu?: number;
    ram?: number;
  } = {},
  options: { suppressToast?: boolean } = {}
): Promise<PlacementOptions> {
  const params = new URLSearchParams();
  if (filters.type) params.set('type', filters.type);
  if (filters.image) params.set('image', filters.image);
  if (filters.template) params.set('template', filters.template);
  if (typeof filters.cpu === 'number' && filters.cpu > 0) params.set('cpu', String(filters.cpu));
  if (typeof filters.ram === 'number' && filters.ram > 0) params.set('ram', String(filters.ram));
  const query = params.toString();
  return apiGetData<PlacementOptions>(query ? `${PLACEMENT_PATH}?${query}` : PLACEMENT_PATH, {
    ...options,
    retry: 0
  });
}

/** Authenticated cluster summary for the Status page (`GET /api/cluster/status`). */
export async function loadClusterSummary(
  options: { suppressToast?: boolean } = {}
): Promise<ClusterStatusSummary> {
  return apiGetData<ClusterStatusSummary>(STATUS_PATH, { ...options, retry: 0 });
}

/**
 * Generate a short-lived, single-use enrollment command for a new host.
 * `name` optionally pre-labels the host; the server rejects the request with
 * reason `host_limit` once the release limit is reached.
 */
export async function createEnrollment(name?: string): Promise<ClusterEnrollment> {
  const response = await apiRequest<ClusterEnrollment>(`${CLUSTER_BASE}/enrollment`, {
    method: 'POST',
    body: name?.trim() ? { name: name.trim() } : null
  });
  return response.data;
}

/** Drain a host: refuses new placements while its devices keep running.
 * Returns the refreshed host and the dependencies the operator must resolve
 * before removal. */
export async function drainHost(
  hostId: string
): Promise<{ host?: ClusterHost | null; dependencies?: ClusterHostDetail['dependencies'] }> {
  const response = await apiRequest<{ host?: ClusterHost | null; dependencies?: ClusterHostDetail['dependencies'] }>(
    `${HOSTS_PATH}/${encodeURIComponent(hostId)}/drain`,
    { method: 'POST', body: null }
  );
  return response.data;
}

/** Resume a drained host back into placement eligibility. */
export async function resumeHost(
  hostId: string
): Promise<{ host?: ClusterHost | null; dependencies?: ClusterHostDetail['dependencies'] }> {
  const response = await apiRequest<{ host?: ClusterHost | null; dependencies?: ClusterHostDetail['dependencies'] }>(
    `${HOSTS_PATH}/${encodeURIComponent(hostId)}/resume`,
    { method: 'POST', body: null }
  );
  return response.data;
}

/**
 * Remove a host. The server refuses with 409 `host_has_dependencies` (the
 * payload carries dependency lists on `error.data`) or `local_host_required`
 * while anything still depends on it; those surface as a normal `ApiError`
 * the caller displays.
 */
export async function removeHost(hostId: string): Promise<void> {
  await apiRequest(`${HOSTS_PATH}/${encodeURIComponent(hostId)}`, {
    method: 'DELETE'
  });
}

/**
 * True when an error means "no cluster controller for this user/backend"
 * (missing route, forbidden role, or not implemented) rather than a real
 * failure. Callers use it to quietly fall back to the single-host UI.
 */
export function isClusterUnavailable(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false;
  return error.statusCode === 404 || error.statusCode === 403 || error.statusCode === 501;
}

// --- Time helpers -----------------------------------------------------------

/**
 * Parse a controller timestamp: epoch seconds (numbers, or numeric strings),
 * epoch milliseconds, or an ISO string. Returns epoch milliseconds or null.
 */
export function parseTimestamp(value: string | number | null | undefined, nowMs = Date.now()): number | null {
  if (value == null) return null;
  if (typeof value === 'number') {
    // Values this large are already milliseconds.
    return value > 1e12 ? value : value * 1000;
  }
  const numeric = Number(value);
  if (!Number.isNaN(numeric) && value.trim() !== '' && !value.includes('-') && !value.includes(':')) {
    return numeric > 1e12 ? numeric : numeric * 1000;
  }
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? null : parsed;
}

/** Human relative age for a timestamp, e.g. `42s ago`, `3m ago`, `2h ago`. */
export function describeAge(value: string | number | null | undefined, nowMs = Date.now()): string {
  const then = parseTimestamp(value, nowMs);
  if (then === null) return 'never';
  const seconds = Math.max(0, Math.round((nowMs - then) / 1000));
  if (seconds < 10) return 'just now';
  if (seconds < 60) return `${seconds}s ago`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

/** Localized expiry time for the enrollment command; '' when unknown. */
export function formatExpiry(value: string | number | null | undefined): string {
  const when = parseTimestamp(value);
  if (when === null) return '';
  return new Date(when).toLocaleTimeString();
}

// --- Display helpers --------------------------------------------------------

/** Operator-facing label with a graceful fallback chain. */
export function hostDisplayName(host: Pick<ClusterHost, 'id' | 'name'>): string {
  return host.name?.trim() || host.id;
}

/** Roles as display text, e.g. `controller + compute`. */
export function hostRoleLabel(host: Pick<ClusterHost, 'roles'>): string {
  const roles = host.roles ?? [];
  if (roles.length === 0) return 'host';
  if (roles.length === 1) return roles[0];
  return `${roles.slice(0, -1).join(' + ')} + ${roles[roles.length - 1]}`;
}

/** Enabled runtime names from a capabilities map, e.g. `qemu · docker`. */
export function runtimesLabel(
  capabilities: { runtimes?: Record<string, boolean> | null } | null | undefined
): string {
  const runtimes = capabilities?.runtimes ?? {};
  const enabled = Object.entries(runtimes).filter(([, enabled]) => enabled === true).map(([name]) => name);
  return enabled.join(' · ');
}

export type HostHealthLevel = 'ok' | 'warn' | 'error' | 'unknown';

export interface HostHealth {
  level: HostHealthLevel;
  /** Short label, e.g. `Ready`, `Drained`, `No telemetry`. */
  label: string;
  /** Longer explanation for the row title / aria description. */
  detail: string;
  /** Tailwind dot + text classes; color is never the only signal. */
  dot: string;
  text: string;
}

const HEALTH_STYLES: Record<HostHealthLevel, { dot: string; text: string }> = {
  ok: { dot: 'bg-emerald-400', text: 'text-emerald-300' },
  warn: { dot: 'bg-amber-400', text: 'text-amber-300' },
  error: { dot: 'bg-red-400', text: 'text-red-300' },
  unknown: { dot: 'bg-gray-500', text: 'text-gray-400' }
};

/** Structural input for {@link hostHealth}: satisfied by both `ClusterHost`
 * (admin inventory) and `ClusterStatusSummary` host rows. */
export interface HostHealthInput {
  status?: string | null;
  drained?: boolean | null;
  checks?: ClusterHostCheck[] | null;
  stale?: boolean | null;
  sample_time?: string | number | null;
}

/** True when any of the host's enrollment checks failed. */
export function hasFailedCheck(host: Pick<ClusterHost, 'checks'>): boolean {
  return (host.checks ?? []).some((check) => check.state?.toLowerCase() === 'failed');
}

/**
 * Derive the row health badge from the controller contract's Host shape.
 * Server status wins when present; a host that reports ready but has no
 * fresh sample is downgraded — a missing sample is unknown state, never
 * healthy capacity. A lost management connection reads unreachable; a
 * failed service probe reads degraded.
 */
export function hostHealth(host: HostHealthInput, nowMs = Date.now()): HostHealth {
  const style = (level: HostHealthLevel, label: string, detail: string): HostHealth => ({
    level, label, detail, ...HEALTH_STYLES[level]
  });

  if (host.drained === true) {
    return style('warn', 'Drained', 'Not accepting new placements.');
  }

  const status = host.status?.toLowerCase();
  switch (status) {
    case 'ready': {
      const staleness = sampleStaleness(host, nowMs);
      if (staleness === 'missing') {
        return style('warn', 'No telemetry', 'The host reports ready but has not delivered a usage sample.');
      }
      if (staleness === 'stale') {
        return style('warn', 'Stale telemetry', 'The latest usage sample is out of date; capacity is unknown.');
      }
      return style('ok', 'Ready', 'Enrolled, reachable, and reporting.');
    }
    case 'draining':
      return style('warn', 'Draining', 'Drain in progress; new placements are paused.');
    case 'pending':
      if (hasFailedCheck(host)) {
        return style('error', 'Enrollment failed', 'Enrollment checks failed; retry the checks or re-enroll the host.');
      }
      return style('warn', 'Enrolling', 'Running enrollment checks.');
    case 'degraded':
      return style('warn', 'Degraded', 'Reachable, but one or more checks or services are failing.');
    case 'unreachable':
      return style('error', 'Unreachable', 'No recent management contact; state may be unknown.');
    default:
      return style('unknown', 'Unknown', 'The controller has not reported a state for this host.');
  }
}

export type TelemetryStaleness = 'fresh' | 'stale' | 'missing';

/**
 * Classify a host's latest telemetry sample. The server's `stale` flag wins;
 * otherwise the age of `sample_time` decides. Never guesses: unknown means
 * missing.
 */
export function sampleStaleness(
  host: { stale?: boolean | null; sample_time?: string | number | null },
  nowMs = Date.now()
): TelemetryStaleness {
  if (host.stale === true) return 'stale';
  const sampled = parseTimestamp(host.sample_time, nowMs);
  // No sample timestamp means no sample — never trusted as fresh capacity,
  // whatever a stale=false default might imply.
  if (sampled === null) return 'missing';
  const ageSeconds = Math.max(0, (nowMs - sampled) / 1000);
  return ageSeconds > TELEMETRY_STALE_SECONDS ? 'stale' : 'fresh';
}

export interface HostCheckStep {
  label: string;
  state: 'pending' | 'running' | 'passed' | 'failed';
  detail: string;
}

/** Contract check ids mapped to their canonical enrollment phase names. */
const CHECK_ID_LABELS: Record<string, string> = {
  identity: 'Identity verification',
  runtime: 'Runtime discovery',
  overlay: 'Overlay reachability',
  ready: 'Readiness'
};

/** Canonical enrollment phases, in order (issue #436). */
export const ENROLLMENT_PHASES = [
  'Identity verification',
  'Runtime discovery',
  'Overlay reachability',
  'Readiness'
] as const;

function normalizeCheckState(state: string | null | undefined): HostCheckStep['state'] {
  switch (state?.toLowerCase()) {
    case 'ok':
    case 'passed':
    case 'done':
      return 'passed';
    case 'running':
    case 'in_progress':
      return 'running';
    case 'failed':
    case 'error':
      return 'failed';
    default:
      return 'pending';
  }
}

/**
 * Build the enrollment progress checklist for a host. Controller-reported
 * checks (ids `identity`/`runtime`/`overlay`/`ready`) are used directly;
 * without them the four canonical phases are derived from the host status so
 * the operator always sees where enrollment stands.
 */
export function enrollmentChecklist(host: ClusterHost): HostCheckStep[] {
  const rawChecks = (host.checks ?? []).filter((check) => Boolean(check.id ?? check.label ?? check.name));
  if (rawChecks.length > 0) {
    return rawChecks.map((check) => ({
      label: CHECK_ID_LABELS[String(check.id).toLowerCase()] ?? String(check.label ?? check.name ?? check.id),
      state: normalizeCheckState(check.state),
      detail: check.message ?? check.detail ?? ''
    }));
  }

  const failed = hasFailedCheck(host);
  const pending = host.status?.toLowerCase() === 'pending';
  if (!pending && !failed) {
    // Enrolled (or unknown): every phase reads as settled.
    const settled: HostCheckStep['state'] = host.status?.toLowerCase() === 'ready' ? 'passed' : 'pending';
    return ENROLLMENT_PHASES.map((label) => ({ label, state: settled, detail: '' }));
  }

  // Without per-check detail, show the phases with a generic in-progress
  // marker; the retry affordance covers naming the failure.
  return ENROLLMENT_PHASES.map((label, index) => ({
    label,
    state: failed && index === ENROLLMENT_PHASES.length - 1 ? 'failed' : 'running',
    detail: failed ? 'Enrollment did not complete; retry the checks or re-enroll.' : ''
  }));
}

/** Human-readable ineligibility reasons for a placement choice. */
export function placementReasonLines(host: PlacementHost): string[] {
  return (host.reasons ?? [])
    .map((reason) => {
      if (typeof reason === 'string') return reason;
      return reason.message?.trim() || reason.reason;
    })
    .filter((line): line is string => Boolean(line));
}

// --- Placement --------------------------------------------------------------

/**
 * Normalize the node form's host choice into the wire field (#436):
 * `'automatic'` (the empty choice) maps to `null`; a pinned host maps to its
 * id. Returns `undefined` when the field must be omitted entirely (legacy
 * local labs on backends without placement options loaded).
 */
export function placementHostIdPayload(
  choice: string,
  options: PlacementOptions | null
): string | null | undefined {
  if (!options || !options.cluster_enabled) return undefined;
  const trimmed = choice.trim();
  return trimmed === '' ? null : trimmed;
}

/**
 * Inverse mapping for display: the node's requested placement as text.
 * An absent field reads as the legacy local default rather than Automatic.
 */
export function describePlacement(
  node: { placement_host_id?: string | null },
  hostNames: ReadonlyMap<string, string>
): string | null {
  if (!Object.prototype.hasOwnProperty.call(node, 'placement_host_id')) return null;
  if (node.placement_host_id == null) return 'Automatic';
  return hostNames.get(node.placement_host_id) ?? node.placement_host_id;
}

/**
 * #436 — label for a node's assigned compute host, for the canvas host
 * badge. Only cluster-placed nodes opt in: a node without
 * `assigned_host_id` (every standalone/local node) yields null and no
 * badge is rendered. Resolution order: the controller-resolved
 * `assigned_host_name` from the node read model, the placement host-name
 * cache, then the raw host id.
 */
export function nodeHostBadgeLabel(
  node: { assigned_host_id?: string | null; assigned_host_name?: string | null },
  hostNames: ReadonlyMap<string, string>
): string | null {
  const hostId = node.assigned_host_id;
  if (!hostId) return null;
  return node.assigned_host_name?.trim() || hostNames.get(hostId) || hostId;
}

// --- Host-name cache ---------------------------------------------------------

const hostNames = new Map<string, string>();
let hostNamesPrimed = false;
let hostNamesExpiresAt = 0;
let primeInFlight: Promise<void> | null = null;

/**
 * Resolve a host id to its display name once placement options have been
 * fetched. Returns undefined when the id is unknown (the raw id is the
 * fallback at the call site).
 */
export function hostNameFor(hostId: string | null | undefined): string | undefined {
  if (!hostId) return undefined;
  return hostNames.get(hostId);
}

async function doPrimeHostNames(): Promise<void> {
  try {
    // Background, best-effort: a probe failure (standalone install, older
    // backend, offline) must stay silent — surface errors through the
    // surfaces that actually need placement options, not every mount.
    const options = await loadPlacementOptions({}, { suppressToast: true });
    hostNames.clear();
    for (const host of options.hosts ?? []) {
      hostNames.set(host.id, host.name?.trim() || host.id);
    }
    hostNamesPrimed = true;
    hostNamesExpiresAt = Date.now() + HOST_NAME_TTL_MS;
  } catch {
    // Unavailable backend or single-host deployment: keep whatever we had.
  }
}

/**
 * Fetch placement options and cache id → display name. Safe to call from
 * every mounted component: concurrent calls share one request and a fresh
 * cache is reused for the TTL window. Failures leave the cache as-is
 * (callers fall back to raw ids).
 */
export function primeHostNames(): Promise<void> {
  if (primeInFlight) return primeInFlight;
  if (hostNamesPrimed && Date.now() < hostNamesExpiresAt) return Promise.resolve();
  primeInFlight = doPrimeHostNames().finally(() => {
    primeInFlight = null;
  });
  return primeInFlight;
}

/** Test hook: reset the module-level name cache between cases. */
export function resetHostNameCache(): void {
  hostNames.clear();
  hostNamesPrimed = false;
  hostNamesExpiresAt = 0;
  primeInFlight = null;
}

/** Snapshot of the id → display-name cache for reactive recompute. */
export function snapshotHostNames(): ReadonlyMap<string, string> {
  return new Map(hostNames);
}

/** Whether a prime has succeeded at least once (diagnostics/tests). */
export function hostNamesReady(): boolean {
  return hostNamesPrimed;
}

// --- Cluster totals (admin Cluster page) ------------------------------------

export interface ClusterTotals {
  hosts: number;
  hostsReporting: number;
  hostsStale: number;
  runningNodes: number | null;
  cpuReserved: number | null;
  ramReservedMb: number | null;
}

/**
 * Sum per-host resources into cluster totals. Hosts without a fresh sample
 * are counted but never contribute to the sums — the UI says how many hosts
 * reported rather than guessing capacity.
 */
export function clusterTotals(hosts: ClusterHost[], nowMs = Date.now()): ClusterTotals {
  let hostsReporting = 0;
  let hostsStale = 0;
  let runningNodes: number | null = null;
  let cpuReserved: number | null = null;
  let ramReservedMb: number | null = null;

  for (const host of hosts) {
    const staleness = sampleStaleness(host, nowMs);
    if (staleness === 'stale') hostsStale += 1;
    if (staleness === 'missing') continue;
    // Stale hosts still count as contributing, but their numbers are not
    // trusted — only fresh samples add to the totals.
    hostsReporting += 1;
    if (staleness !== 'fresh') continue;
    const resources = host.resources;
    if (!resources) continue;
    if (typeof resources.running_nodes === 'number') {
      runningNodes = (runningNodes ?? 0) + resources.running_nodes;
    }
    if (typeof resources.cpu_reserved === 'number') {
      cpuReserved = (cpuReserved ?? 0) + resources.cpu_reserved;
    }
    if (typeof resources.ram_reserved_mb === 'number') {
      ramReservedMb = (ramReservedMb ?? 0) + resources.ram_reserved_mb;
    }
  }

  return { hosts: hosts.length, hostsReporting, hostsStale, runningNodes, cpuReserved, ramReservedMb };
}
