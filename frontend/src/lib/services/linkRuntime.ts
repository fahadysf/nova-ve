// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Link runtime control for the canvas link inspector (#473).
 *
 * A v2 link joins ONE node interface to ONE network, and its endpoint-scoped
 * `control` record is enforced by a root netem qdisc on that node's TAP —
 * which shapes traffic travelling TOWARD the node. So on a drawn
 * point-to-point edge (an implicit bridge collapsed into `pair:net{N}`)
 * the direction `A → B` lives on B's link record and `B → A` on A's; on a
 * shared-network spoke (`link:{id}`) the only scope is "traffic arriving at
 * this port from the network".
 *
 * This module holds the typed client for
 * `GET /labs/{lab}/links/{id}/runtime` and `POST /labs/{lab}/link-runtime`
 * plus the pure logic the inspector and the canvas indicators share:
 * endpoint resolution, direction choices, validation against the backend's
 * `LINK_SHAPE_LIMITS`, status wording and failure mapping.
 */

import type { Edge } from '@xyflow/svelte';
import { ApiError, apiRequest } from '$lib/api';
import { formatInterfaceName } from '$lib/services/interfaceNaming';
import type { Link, LinkAdvancedImpairment, LinkControl, NetworkData, NodeData } from '$lib/types';
import { advancedProfilesDiffer, advancedReadbackAgrees, describeAdvanced, type AdvancedReadback } from '$lib/services/linkAdvancedImpairment';

// ── limits ──────────────────────────────────────────────────────────────────

export const IMPAIRMENT_FIELDS = ['delay_ms', 'jitter_ms', 'loss_pct', 'bandwidth_kbps'] as const;
export type ImpairmentField = (typeof IMPAIRMENT_FIELDS)[number];
export type ImpairmentProfile = Record<ImpairmentField, number>;

export interface ImpairmentLimit {
  label: string;
  unit: string;
  min: number;
  max: number;
  default: number;
}

/** Mirror of the backend `host_net.LINK_SHAPE_LIMITS` (all integers, 0 = off). */
export const LINK_SHAPE_LIMITS: Readonly<Record<ImpairmentField, ImpairmentLimit>> = {
  delay_ms: { label: 'Delay', unit: 'ms', min: 0, max: 10_000, default: 0 },
  jitter_ms: { label: 'Jitter', unit: 'ms', min: 0, max: 1_000, default: 0 },
  loss_pct: { label: 'Loss', unit: '%', min: 0, max: 100, default: 0 },
  bandwidth_kbps: { label: 'Bandwidth', unit: 'kbit/s', min: 0, max: 10_000_000, default: 0 },
};

export const ZERO_PROFILE: Readonly<ImpairmentProfile> = {
  delay_ms: 0,
  jitter_ms: 0,
  loss_pct: 0,
  bandwidth_kbps: 0,
};

/** What an endpoint with no saved control record runs with. */
export const DEFAULT_CONTROL: Readonly<LinkControl> = { up: true, ...ZERO_PROFILE };

// ── API shapes (mirror backend/app/routers/lab_link_runtime.py) ─────────────

export type LinkRuntimeSettings = Omit<LinkControl, 'updated_at'>;

export interface LinkRuntimeReason {
  code: string;
  message: string;
}

export type LinkRuntimeVerification = 'verified' | 'acknowledged' | 'mismatch' | 'unverified' | 'pending';
export type LinkRuntimeOutcome =
  | 'observed'
  | 'supported'
  | 'unsupported'
  | 'unchanged'
  | 'pending'
  | 'completed';

export interface LinkRuntimeResult {
  lab: string;
  link_id: string;
  interface: { node_id: number; interface_index: number; name: string; node_type: string } | null;
  network_id: number | null;
  mode: 'read' | 'preflight' | 'apply';
  revision: number;
  changed: boolean;
  supported: boolean;
  advanced_impairment_supported?: boolean;
  advanced_impairment_reason?: string | null;
  reasons: LinkRuntimeReason[];
  previous: LinkRuntimeSettings | null;
  desired: LinkRuntimeSettings;
  outcome: LinkRuntimeOutcome;
  verification: LinkRuntimeVerification;
  observed: {
    node_state: 'stopped' | 'starting' | 'running' | 'unknown';
    carrier?: boolean | null;
    tap?: { present: boolean; attached: boolean; up: boolean } | null;
    impairment?: {
      qdisc: string | null;
      delay_ms: number | null;
      jitter_ms: number | null;
      loss_pct: number | null;
      bandwidth_kbps: number | null;
      advanced?: AdvancedReadback | null;
    } | null;
  };
  notes: string[];
}

/** One endpoint of a paired request; an omitted/null field keeps its saved value. */
export interface LinkRuntimeTarget {
  link_id: string;
  interface: { node_id: number; interface_index: number };
  up?: boolean | null;
  delay_ms?: number | null;
  jitter_ms?: number | null;
  loss_pct?: number | null;
  bandwidth_kbps?: number | null;
  advanced?: LinkAdvancedImpairment;
  reset_impairment?: boolean;
}

export interface LinkRuntimeBatchRequest {
  expected_revision: number;
  mode: 'preflight' | 'apply';
  targets: LinkRuntimeTarget[];
}

export interface LinkRuntimeBatchData {
  lab: string;
  mode: 'preflight' | 'apply';
  revision: number;
  changed: boolean;
  /** Same order as the request targets. */
  results: LinkRuntimeResult[];
}

export interface LinkRuntimeBatchResponse {
  status: 'success' | 'partial';
  message: string;
  data: LinkRuntimeBatchData;
}

export function linkRuntimePath(labPath: string, linkId: string): string {
  return `/labs/${labPath}/links/${encodeURIComponent(linkId)}/runtime`;
}

export function linkRuntimeBatchPath(labPath: string): string {
  return `/labs/${labPath}/link-runtime`;
}

/** Read one endpoint: saved settings, support on this host, and what is in force. */
export async function readLinkRuntime(labPath: string, linkId: string): Promise<LinkRuntimeResult> {
  const response = await apiRequest<LinkRuntimeResult>(linkRuntimePath(labPath, linkId), {
    method: 'GET',
    suppressToast: true,
  });
  if (!isRuntimeResult(response.data)) {
    throw new ApiError('The server returned an unexpected link runtime report.');
  }
  return response.data;
}

function isRuntimeResult(value: unknown): value is LinkRuntimeResult {
  if (!value || typeof value !== 'object') return false;
  const report = value as Partial<LinkRuntimeResult>;
  return typeof report.link_id === 'string'
    && typeof report.supported === 'boolean'
    && !!report.desired && typeof report.desired === 'object';
}

/**
 * Preflight or apply one or two endpoints as ONE operation under one
 * expected lab revision. Rejects with `ApiError` (`reason`, `data`) on a
 * refusal — map it with {@link describeRuntimeFailure}.
 */
export async function postLinkRuntime(
  labPath: string,
  request: LinkRuntimeBatchRequest
): Promise<LinkRuntimeBatchResponse> {
  const response = await apiRequest<LinkRuntimeBatchData>(linkRuntimeBatchPath(labPath), {
    method: 'POST',
    body: request as unknown as Record<string, unknown>,
    suppressToast: true,
  });
  const results = (response.data as Partial<LinkRuntimeBatchData> | null)?.results;
  if (!Array.isArray(results) || !results.every(isRuntimeResult)) {
    throw new ApiError('The server returned an unexpected link runtime report.');
  }
  return {
    status: (response.status as string) === 'partial' ? 'partial' : 'success',
    message: response.message ?? '',
    data: response.data,
  };
}

// ── profiles ────────────────────────────────────────────────────────────────

export function profileOf(control: Partial<LinkControl> | Partial<LinkRuntimeSettings> | null | undefined): ImpairmentProfile {
  const out = { ...ZERO_PROFILE };
  if (!control) return out;
  for (const field of IMPAIRMENT_FIELDS) {
    const value = control[field];
    out[field] = typeof value === 'number' && Number.isFinite(value) ? value : 0;
  }
  return out;
}

export function basicProfilesDiffer(
  a: Partial<LinkControl> | Partial<LinkRuntimeSettings> | null | undefined,
  b: Partial<LinkControl> | Partial<LinkRuntimeSettings> | null | undefined
): boolean {
  const left = profileOf(a);
  const right = profileOf(b);
  return IMPAIRMENT_FIELDS.some((field) => left[field] !== right[field]);
}

/** True when basic or advanced shaping differs. Carrier is separate. */
export function profilesDiffer(
  a: Partial<LinkControl> | Partial<LinkRuntimeSettings> | null | undefined,
  b: Partial<LinkControl> | Partial<LinkRuntimeSettings> | null | undefined,
): boolean {
  return basicProfilesDiffer(a, b) || advancedProfilesDiffer(a?.advanced, b?.advanced);
}

export function isImpaired(control: Partial<LinkControl> | Partial<LinkRuntimeSettings> | null | undefined): boolean {
  return profilesDiffer(control, null);
}

export function isCarrierDown(control: Partial<LinkControl> | Partial<LinkRuntimeSettings> | null | undefined): boolean {
  return control?.up === false;
}

export function formatRate(kbps: number): string {
  if (kbps >= 1_000_000 && kbps % 1_000_000 === 0) return `${kbps / 1_000_000} Gbit/s`;
  if (kbps >= 1_000 && kbps % 1_000 === 0) return `${kbps / 1_000} Mbit/s`;
  return `${kbps} kbit/s`;
}

/** e.g. `100 ms delay ±10 ms, 2% loss, 10 Mbit/s` — or `no impairment`. */
export function describeProfile(control: Partial<LinkControl> | Partial<LinkRuntimeSettings> | null | undefined): string {
  const p = profileOf(control);
  const parts: string[] = [];
  if (p.delay_ms || p.jitter_ms) {
    parts.push(p.jitter_ms ? `${p.delay_ms} ms delay ±${p.jitter_ms} ms` : `${p.delay_ms} ms delay`);
  }
  if (p.loss_pct && !control?.advanced?.burst_loss) parts.push(`${p.loss_pct}% loss`);
  if (p.bandwidth_kbps) parts.push(`${formatRate(p.bandwidth_kbps)} limit`);
  parts.push(...describeAdvanced(control?.advanced));
  return parts.length ? parts.join(', ') : 'no impairment';
}

// ── validation ──────────────────────────────────────────────────────────────

export type ProfileInput = Record<ImpairmentField, string | number | null | undefined>;

export interface ProfileValidation {
  ok: boolean;
  values: ImpairmentProfile | null;
  errors: Partial<Record<ImpairmentField, string>>;
}

/**
 * Validate the basic form the way the backend does: whole numbers within
 * {@link LINK_SHAPE_LIMITS}, and jitter no larger than delay.
 */
export function validateProfile(input: ProfileInput): ProfileValidation {
  const errors: Partial<Record<ImpairmentField, string>> = {};
  const values = { ...ZERO_PROFILE };
  for (const field of IMPAIRMENT_FIELDS) {
    const limit = LINK_SHAPE_LIMITS[field];
    const raw = input[field];
    const text = raw == null ? '' : String(raw).trim();
    if (text === '') {
      errors[field] = `Enter a value (${limit.default} for none).`;
      continue;
    }
    if (!/^\d+$/.test(text)) {
      errors[field] = 'Use a whole number.';
      continue;
    }
    const value = Number(text);
    if (value < limit.min || value > limit.max) {
      errors[field] = `Between ${limit.min} and ${limit.max.toLocaleString('en-US')} ${limit.unit}.`;
      continue;
    }
    values[field] = value;
  }
  if (!errors.delay_ms && !errors.jitter_ms && values.jitter_ms > values.delay_ms) {
    errors.jitter_ms = `Jitter cannot exceed the delay (${values.delay_ms} ms).`;
  }
  const ok = Object.keys(errors).length === 0;
  return { ok, values: ok ? values : null, errors };
}

// ── endpoints and directions ────────────────────────────────────────────────

/** Edge data `deriveEdges` attaches for each controllable endpoint. */
export interface EdgeEndpointRef {
  link_id: string;
  node_id: number;
  interface_index: number;
  network_id: number | null;
}

export interface LinkEndpointInfo {
  linkId: string;
  nodeId: number;
  interfaceIndex: number;
  nodeName: string;
  interfaceName: string;
  /** `R1 eth0` */
  label: string;
  networkId: number | null;
  control: LinkControl | null;
}

export interface EdgeEndpoints {
  kind: 'pair' | 'spoke';
  /** pair: [A, B] in edge orientation; spoke: [the node side]. */
  endpoints: LinkEndpointInfo[];
  /** The shared network of a spoke; null for a pair. */
  networkId: number | null;
  networkName: string | null;
  heading: string;
}

export interface LabStateSlice {
  links: Link[];
  nodes: Record<string, NodeData>;
  networks: Record<string, NetworkData>;
}

export function interfaceDisplayName(node: NodeData | undefined, interfaceIndex: number): string {
  const named = formatInterfaceName(node?.interface_naming_scheme, interfaceIndex);
  if (named) return named;
  const iface = node?.interfaces?.find((entry) => entry.index === interfaceIndex)
    ?? node?.interfaces?.[interfaceIndex];
  return iface?.name || `if${interfaceIndex}`;
}

function endpointInfo(link: Link, state: LabStateSlice): LinkEndpointInfo | null {
  const nodeId = link.from?.node_id;
  const interfaceIndex = link.from?.interface_index;
  if (typeof nodeId !== 'number' || typeof interfaceIndex !== 'number') return null;
  const node = state.nodes[String(nodeId)];
  const nodeName = node?.name ?? `node ${nodeId}`;
  const interfaceName = interfaceDisplayName(node, interfaceIndex);
  return {
    linkId: String(link.id),
    nodeId,
    interfaceIndex,
    nodeName,
    interfaceName,
    label: `${nodeName} ${interfaceName}`,
    networkId: typeof link.to?.network_id === 'number' ? link.to.network_id : null,
    control: link.control ?? null,
  };
}

/** Link ids behind a canvas edge (both halves of a collapsed pair). */
export function edgeLinkIds(edge: Pick<Edge, 'id' | 'data'>): string[] {
  const data = (edge.data ?? {}) as { endpoints?: EdgeEndpointRef[]; implicit_bridge_link_ids?: unknown };
  if (Array.isArray(data.endpoints) && data.endpoints.length > 0) {
    return data.endpoints.map((entry) => String(entry.link_id));
  }
  if (Array.isArray(data.implicit_bridge_link_ids)) {
    return data.implicit_bridge_link_ids.map((id) => String(id));
  }
  if (edge.id.startsWith('link:')) return [edge.id.slice('link:'.length)];
  return [];
}

/**
 * Resolve a canvas edge to the endpoints its runtime control can address,
 * with display labels. Returns null when none of its link records exist.
 */
export function edgeEndpoints(edge: Pick<Edge, 'id' | 'data'>, state: LabStateSlice): EdgeEndpoints | null {
  const ids = edgeLinkIds(edge);
  const endpoints: LinkEndpointInfo[] = [];
  for (const id of ids) {
    const link = state.links.find((entry) => String(entry.id) === id);
    const info = link ? endpointInfo(link, state) : null;
    if (info) endpoints.push(info);
  }
  if (endpoints.length === 0) return null;
  const pair = edge.id.startsWith('pair:');
  if (pair) {
    endpoints.sort((l, r) => l.nodeId - r.nodeId || l.interfaceIndex - r.interfaceIndex);
    const heading = endpoints.map((entry) => entry.label).join(' ↔ ');
    return { kind: 'pair', endpoints, networkId: null, networkName: null, heading };
  }
  const networkId = endpoints[0].networkId;
  const network = networkId !== null ? state.networks[String(networkId)] : undefined;
  const networkName = network?.name ?? (networkId !== null ? `network ${networkId}` : null);
  const heading = networkName ? `${endpoints[0].label} on ${networkName}` : endpoints[0].label;
  return { kind: 'spoke', endpoints: endpoints.slice(0, 1), networkId, networkName, heading };
}

/** Screen-reader name for an edge, e.g. `Link R1 eth0 to R2 eth1`. */
export function edgeAccessibleName(info: EdgeEndpoints | null): string {
  if (!info) return 'Link';
  if (info.kind === 'pair') return `Link ${info.endpoints.map((entry) => entry.label).join(' to ')}`;
  return `Link ${info.endpoints[0].label} to network ${info.networkName ?? ''}`.trim();
}

export type DirectionId = 'forward' | 'reverse' | 'both' | 'arriving';

export interface DirectionOption {
  id: DirectionId;
  label: string;
  description: string;
  /** The endpoints whose control records the choice writes. */
  targets: LinkEndpointInfo[];
}

/**
 * Direction choices for an edge. A pair offers `A → B` (enforced on B's
 * TAP), the reverse (on A's) and both; a spoke offers the single receiving
 * scope of its port.
 */
export function directionOptions(info: EdgeEndpoints | null): DirectionOption[] {
  if (!info || info.endpoints.length === 0) return [];
  if (info.kind === 'pair' && info.endpoints.length === 2) {
    const [a, b] = info.endpoints;
    return [
      {
        id: 'forward',
        label: `${a.label} → ${b.label}`,
        description: `Shapes traffic from ${a.label} as it arrives at ${b.label}.`,
        targets: [b],
      },
      {
        id: 'reverse',
        label: `${b.label} → ${a.label}`,
        description: `Shapes traffic from ${b.label} as it arrives at ${a.label}.`,
        targets: [a],
      },
      {
        id: 'both',
        label: 'Both directions',
        description: `Shapes traffic arriving at ${a.label} and at ${b.label}.`,
        targets: [a, b],
      },
    ];
  }
  const [port] = info.endpoints;
  const from = info.networkName ? ` from every peer on ${info.networkName}` : '';
  return [
    {
      id: 'arriving',
      label: 'Traffic arriving at this port from the network',
      description: `Shapes traffic${from} as it arrives at ${port.label}.`,
      targets: [port],
    },
  ];
}

export function defaultDirection(info: EdgeEndpoints | null): DirectionId {
  return directionOptions(info)[0]?.id ?? 'arriving';
}

// ── request builders ────────────────────────────────────────────────────────

function targetBase(endpoint: LinkEndpointInfo): LinkRuntimeTarget {
  return {
    link_id: endpoint.linkId,
    interface: { node_id: endpoint.nodeId, interface_index: endpoint.interfaceIndex },
  };
}

/** Send only the profile sections being applied. */
export function impairmentTargets(
  endpoints: LinkEndpointInfo[],
  profile: ImpairmentProfile | null,
  advanced?: LinkAdvancedImpairment,
): LinkRuntimeTarget[] {
  return endpoints.map((endpoint) => ({ ...targetBase(endpoint), ...profile, ...(advanced ? { advanced } : {}) }));
}

/** Clear basic and advanced impairment while keeping carrier. */
export function resetTargets(endpoints: LinkEndpointInfo[]): LinkRuntimeTarget[] {
  return endpoints.map((endpoint) => ({ ...targetBase(endpoint), reset_impairment: true }));
}

/** Carrier only; the shaping fields keep their saved values. */
export function carrierTargets(endpoints: LinkEndpointInfo[], up: boolean): LinkRuntimeTarget[] {
  return endpoints.map((endpoint) => ({ ...targetBase(endpoint), up }));
}

// ── status wording ──────────────────────────────────────────────────────────

export type EndpointStatusKind = 'applied' | 'pending' | 'unavailable' | 'attention';

export interface EndpointStatus {
  kind: EndpointStatusKind;
  label: 'Applied' | 'Saved for next start' | 'Unavailable' | 'Needs attention' | 'Not changed';
  detail: string;
}

export const SHAPING_VERIFIED = 'Shaping verified from kernel readback.';
export const CARRIER_ACKNOWLEDGED =
  'Shaping verified from kernel readback; the carrier change was acknowledged by QEMU, which cannot read it back.';

export const CARRIER_UNREAD =
  'Shaping verified from kernel readback; QEMU cannot report the carrier, so it is not read back.';

/**
 * Root queue kinds the kernel attaches by itself. With no impairment saved,
 * one of these means nothing shapes the interface; any other kind (a
 * foreign tbf, htb, netem...) is something to look at.
 */
const DEFAULT_QDISC_KINDS = new Set(['fq_codel', 'pfifo_fast', 'noqueue', 'mq', 'fq', 'pfifo', 'sfq', 'cake']);

/**
 * Whether everything the host could read agrees with the saved settings:
 * the TAP is present, attached and up, and the root qdisc carries exactly
 * the saved shaping (or, with none saved, is a kernel default). The carrier
 * is not part of it: QEMU has no query for it.
 */
export function kernelReadbackAgrees(result: LinkRuntimeResult): boolean {
  const observed = result.observed;
  if (!observed || observed.node_state !== 'running') return false;
  const tap = observed.tap;
  if (!tap || !(tap.present && tap.attached && tap.up)) return false;
  const impairment = observed.impairment;
  if (!impairment || impairment.qdisc == null) return false;
  if (!isImpaired(result.desired)) return DEFAULT_QDISC_KINDS.has(impairment.qdisc);
  const desired = profileOf(result.desired);
  const advanced = result.desired.advanced;
  return impairment.qdisc === 'netem'
    && IMPAIRMENT_FIELDS.every((field) => field === 'loss_pct' && advanced?.burst_loss
      || impairment[field] === desired[field])
    && advancedReadbackAgrees(advanced, impairment.advanced);
}

/** Status chip for one endpoint report (read, preflight or apply). */
export function statusFor(result: LinkRuntimeResult): EndpointStatus {
  if (!result.supported || result.outcome === 'unsupported') {
    return {
      kind: 'unavailable',
      label: 'Unavailable',
      detail: result.reasons?.[0]?.message ?? 'This endpoint cannot be controlled on this host.',
    };
  }
  const notes = result.notes?.filter(Boolean).join(' ') ?? '';
  const distribution = result.desired.advanced?.jitter_distribution;
  const distributionUnread = distribution && distribution !== 'default'
    && result.observed?.impairment?.advanced?.jitter_distribution == null;
  const shapingDetail = distributionUnread
    ? 'Kernel readback agrees for the fields Linux reports. Linux does not report the jitter distribution.'
    : '';
  switch (result.verification) {
    case 'pending':
      return {
        kind: 'pending',
        label: 'Saved for next start',
        detail: 'The device is not running; the settings take effect when it starts.',
      };
    case 'verified':
      return { kind: 'applied', label: 'Applied', detail: shapingDetail || SHAPING_VERIFIED };
    case 'acknowledged':
      return {
        kind: 'applied', label: 'Applied',
        detail: shapingDetail ? `${shapingDetail} QEMU acknowledged the carrier change.` : CARRIER_ACKNOWLEDGED,
      };
    case 'mismatch':
      return {
        kind: 'attention',
        label: 'Needs attention',
        detail: notes || 'The kernel readback differs from the saved settings. Apply again or reset.',
      };
    case 'unverified':
    default:
      // A read of a healthy running QEMU endpoint is `unverified` only
      // because the carrier cannot be read back: that is not a problem.
      if (result.verification === 'unverified' && kernelReadbackAgrees(result)) {
        return {
          kind: 'applied', label: 'Applied',
          detail: shapingDetail ? `${shapingDetail} QEMU cannot report the carrier.` : CARRIER_UNREAD,
        };
      }
      return {
        kind: 'attention',
        label: 'Needs attention',
        detail: notes || 'The settings are saved but could not be confirmed: the readback is incomplete.',
      };
  }
}

export type RuntimeFailureKind =
  | 'conflict'
  | 'unsupported'
  | 'failed'
  | 'reconciliation'
  | 'busy'
  | 'invalid'
  | 'other';

export interface RuntimeFailure {
  kind: RuntimeFailureKind;
  message: string;
  /** Per-endpoint status the failure reports, keyed by link id. */
  statuses: Record<string, EndpointStatus>;
  currentRevision: number | null;
}

function resultsOf(data: unknown): LinkRuntimeResult[] {
  const results = (data as { results?: unknown } | null | undefined)?.results;
  return Array.isArray(results)
    ? (results.filter((entry) => entry && typeof entry === 'object' && 'link_id' in entry) as LinkRuntimeResult[])
    : [];
}

/** Map a refused/failed `postLinkRuntime` to an actionable message and statuses. */
export function describeRuntimeFailure(error: unknown): RuntimeFailure {
  if (!(error instanceof ApiError)) {
    const message = error instanceof Error ? error.message : 'The link settings could not be applied.';
    return { kind: 'other', message, statuses: {}, currentRevision: null };
  }
  const statuses: Record<string, EndpointStatus> = {};
  const results = resultsOf(error.data);
  const reason = error.reason ?? '';
  if (reason === 'revision_mismatch') {
    const current = (error.data as { current_revision?: unknown } | null | undefined)?.current_revision;
    return {
      kind: 'conflict',
      message:
        'The lab changed since these settings were read, so nothing was applied. ' +
        'Reload and review the saved settings, then apply again.',
      statuses,
      currentRevision: typeof current === 'number' ? current : null,
    };
  }
  if (reason === 'unsupported') {
    for (const result of results.filter(isRuntimeResult)) statuses[result.link_id] = statusFor(result);
    return { kind: 'unsupported', message: error.message, statuses, currentRevision: null };
  }
  if (reason === 'reconciliation_required') {
    const failed = new Set(
      ((error.data as { failed_targets?: unknown } | null | undefined)?.failed_targets as unknown[] | undefined)
        ?.map((id) => String(id)) ?? []
    );
    for (const result of results) {
      statuses[result.link_id] = {
        kind: 'attention',
        label: 'Needs attention',
        detail: failed.has(result.link_id) || failed.size === 0
          ? 'This endpoint may still hold the new values. Apply again or reset impairment.'
          : 'Restored to the previous settings.',
      };
    }
    for (const id of failed) {
      statuses[id] ??= {
        kind: 'attention',
        label: 'Needs attention',
        detail: 'This endpoint may still hold the new values. Apply again or reset impairment.',
      };
    }
    return { kind: 'reconciliation', message: error.message, statuses, currentRevision: null };
  }
  if (reason === 'failed') {
    // The readback here is of the restored settings, so an agreeing one
    // must not read as "Applied": the requested change did not happen.
    for (const result of results.filter(isRuntimeResult)) {
      const readback = statusFor(result);
      statuses[result.link_id] = readback.kind === 'applied' || readback.kind === 'pending'
        ? {
            kind: 'attention',
            label: 'Not changed',
            detail: 'The host refused the change; this endpoint keeps its previous settings.',
          }
        : readback;
    }
    return {
      kind: 'failed',
      // The server message already says the previous settings were restored.
      message: error.message || 'The host refused the change; the previous settings were restored on every endpoint.',
      statuses,
      currentRevision: null,
    };
  }
  if (reason === 'busy') {
    return { kind: 'busy', message: error.message || 'The interface is busy; retry in a moment.', statuses, currentRevision: null };
  }
  if (['invalid_settings', 'duplicate_target', 'interface_mismatch', 'link_missing', 'node_missing'].includes(reason)) {
    return { kind: 'invalid', message: error.message, statuses, currentRevision: null };
  }
  return { kind: 'other', message: error.message, statuses, currentRevision: null };
}

// ── indicators ──────────────────────────────────────────────────────────────

export type IndicatorKind = 'divergent' | 'orphan' | 'down' | 'capturing' | 'impaired';

export interface Indicator {
  kind: IndicatorKind;
  /** Distinct glyph shape so the state reads without color. */
  glyph: string;
  text: string;
}

export const INDICATOR_GLYPHS: Readonly<Record<IndicatorKind, string>> = {
  divergent: '⚠',
  orphan: '⚠',
  down: '⊘',
  capturing: '◉',
  impaired: '≈',
};

export interface EdgeIndicatorState {
  divergent?: boolean;
  orphan_implicit?: boolean;
  last_checked?: string | null;
  indicators?: { down?: boolean; impaired?: boolean; impaired_summary?: string };
}

/**
 * Indicators for one edge in canvas status precedence: a missing attachment
 * (divergent or orphan) is dominant and shown alone — runtime state is
 * meaningless without the attachment — then carrier down, capturing,
 * impaired.
 */
export function edgeIndicators(data: EdgeIndicatorState | null | undefined, capturing: boolean): Indicator[] {
  if (data?.divergent) {
    return [{
      kind: 'divergent',
      glyph: INDICATOR_GLYPHS.divergent,
      text: `Declared in lab.json but not present in kernel. Last checked ${data.last_checked ?? 'unknown'}.`,
    }];
  }
  if (data?.orphan_implicit) {
    return [{
      kind: 'orphan',
      glyph: INDICATOR_GLYPHS.orphan,
      text: 'Missing attachment: the other half of this point-to-point link is gone.',
    }];
  }
  const out: Indicator[] = [];
  if (data?.indicators?.down) out.push({ kind: 'down', glyph: INDICATOR_GLYPHS.down, text: 'Carrier down' });
  if (capturing) out.push({ kind: 'capturing', glyph: INDICATOR_GLYPHS.capturing, text: 'Capturing packets' });
  if (data?.indicators?.impaired) {
    const summary = data.indicators.impaired_summary;
    out.push({
      kind: 'impaired',
      glyph: INDICATOR_GLYPHS.impaired,
      text: summary ? `Impaired: ${summary}` : 'Impaired',
    });
  }
  return out;
}

/** Indicators for the receiving port that holds the control record. */
export function portIndicators(control: Partial<LinkControl> | null | undefined, capturing: boolean): Indicator[] {
  const out: Indicator[] = [];
  if (isCarrierDown(control)) out.push({ kind: 'down', glyph: INDICATOR_GLYPHS.down, text: 'Carrier down' });
  if (capturing) out.push({ kind: 'capturing', glyph: INDICATOR_GLYPHS.capturing, text: 'Capturing packets' });
  if (isImpaired(control)) {
    out.push({ kind: 'impaired', glyph: INDICATOR_GLYPHS.impaired, text: `Impaired: ${describeProfile(control)}` });
  }
  return out;
}

/** The link record whose `from` is this node interface, if any. */
export function linkForInterface(links: readonly Link[], nodeId: number, interfaceIndex: number): Link | null {
  return links.find(
    (link) => link?.from?.node_id === nodeId && link.from.interface_index === interfaceIndex
  ) ?? null;
}

/** Where an endpoint capture observes packets, for labels and the artifact. */
export function capturePointLabel(endpoint: Pick<LinkEndpointInfo, 'label'>): string {
  return `host TAP of ${endpoint.label} (frames to and from the device)`;
}

/**
 * Keyboard entry to link actions. Svelte Flow 0.1 renders edges as
 * `role="img"` groups with no tab stop, so `LinkEdge` makes its hit area the
 * focusable control: Enter/Space opens Link settings, Shift+F10 or the
 * context-menu key opens the edge menu. The canvas provides the handlers
 * through this context key.
 */
export const LINK_EDGE_KEYBOARD_CONTEXT = 'nova-ve:link-edge-keyboard';

export interface LinkEdgeKeyboard {
  activate: (edgeId: string, element: Element) => void;
  openMenu: (edgeId: string, element: Element) => void;
}
