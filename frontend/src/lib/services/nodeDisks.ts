/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Node disks inventory and operations (#701 Lane 3).
 *
 * A QEMU node's disks either carry a stable identity (a managed layout in
 * ``extras.disks``) or derive their bus and slot from overlay file names
 * (legacy). Reads answer the inventory; every mutation answers the fresh
 * inventory plus the lab revision that guards the next write via
 * If-Match. A refusal carries a machine ``reason`` — ``node_running``,
 * ``layout_boundary`` (crossing the single/multi presentation boundary,
 * retry with force after a confirm), ``cluster_managed`` — which the UI
 * turns into the right follow-up instead of a raw error.
 *
 * Responses are normalized defensively: a lab older than the disks API,
 * or a test double answering an unexpected shape, degrades to a null
 * inventory the caller renders as "unavailable" rather than a crash.
 */

import { apiRequest } from '$lib/api';
import type { NodeDetachedDisk, NodeDiskEntry, NodeDisksResponse } from '$lib/types';

/** Canonical QEMU disk buses, spelled the way the backend names them. */
export const DISK_BUSES: readonly DiskBus[] = [
  'virtio', 'sata', 'hd', 'scsi', 'lsi', 'megasas', 'virtide',
];
export type DiskBus = 'virtio' | 'sata' | 'hd' | 'scsi' | 'lsi' | 'megasas' | 'virtide';

/** Disk slots are letter indexes: 0 = `a` … 25 = `z`. */
export const DISK_SLOT_LETTERS: readonly string[] = 'abcdefghijklmnopqrstuvwxyz'.split('');

/** Live summary of the disks panel for the section header (#721 hint). */
export interface DisksStats {
  /** Short live status shown next to the section title. */
  hint: string;
  /** The panel holds an error or warning the user has to see. */
  attention: boolean;
}

/** The answer of a mutating disk operation: inventory + the next If-Match token. */
export interface NodeDisksInventory {
  message: string;
  revision: number;
  data: NodeDisksResponse;
  /** The journal of a crashed operation this request recovered and completed. */
  pending?: { op: string; completed: boolean };
}

/** Options shared by every mutating call. */
export interface DisksCallOptions {
  /** Cross the pinned single/multi presentation boundary, after a confirm. */
  force?: boolean;
  /** Lab revision this UI last saw; guards the write with If-Match. */
  ifMatch?: number | null;
}

export interface MoveDiskInput {
  disk_id: string;
  bus: DiskBus;
  slot: number;
  /** Make this the boot disk (true), explicitly not (false). */
  boot?: boolean;
}

export interface SwapDisksInput {
  disk_id_a: string;
  disk_id_b: string;
}

export interface AttachDiskInput {
  disk_id: string;
  bus: DiskBus;
  slot: number;
  boot?: boolean;
}

export interface AddDiskInput {
  bus: DiskBus;
  slot: number;
  /** Absolute size in GiB; omitted means the server default (10). */
  size_gib?: number;
  boot?: boolean;
}

export interface GrowDiskInput {
  /** Absolute size in GiB — never smaller than the current size. */
  size_gib: number;
}

export function slotLetter(slot: number): string {
  return DISK_SLOT_LETTERS[slot] ?? '';
}

/** The guest-facing device name of a (bus, slot) pair, e.g. `virtioa`. */
export function slotName(bus: string, slot: number): string {
  return `${bus}${slotLetter(slot)}`;
}

function disksUrl(labId: string, nodeId: number, suffix = ''): string {
  const lab = labId.split('/').filter(Boolean).map(encodeURIComponent).join('/');
  return `/labs/${lab}/nodes/${nodeId}/disks${suffix}`;
}

function str(value: unknown): string | null {
  return typeof value === 'string' ? value : null;
}

function num(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

/** Defensive read of the GET/`data` inventory; null when the shape is off. */
export function normalizeNodeDisks(raw: unknown): NodeDisksResponse | null {
  if (typeof raw !== 'object' || raw === null) return null;
  const value = raw as Record<string, unknown>;

  const attached = Array.isArray(value.attached)
    ? value.attached.flatMap((entry): NodeDiskEntry[] => {
        if (typeof entry !== 'object' || entry === null) return [];
        const disk = entry as Record<string, unknown>;
        const bus = str(disk.bus) ?? '';
        const slot = num(disk.slot) ?? 0;
        return [{
          id: str(disk.id),
          bus,
          slot,
          slot_name: str(disk.slot_name) ?? slotName(bus, slot),
          boot: disk.boot === true,
          backing: str(disk.backing),
          size_mib: num(disk.size_mib),
          ...(typeof disk.exists === 'boolean' ? { exists: disk.exists } : {}),
        }];
      })
    : [];

  const detached = Array.isArray(value.detached)
    ? value.detached.flatMap((entry): NodeDetachedDisk[] => {
        if (typeof entry !== 'object' || entry === null) return [];
        const disk = entry as Record<string, unknown>;
        const id = str(disk.id);
        if (id === null) return [];
        return [{
          id,
          backing: str(disk.backing),
          size_mib: num(disk.size_mib),
          ...(typeof disk.exists === 'boolean' ? { exists: disk.exists } : {}),
        }];
      })
    : [];

  const orphans = Array.isArray(value.orphans)
    ? value.orphans.flatMap((file) => (typeof file === 'string' ? [file] : []))
    : [];
  const note = str(value.note);

  return {
    layout: value.layout === 'managed' ? 'managed' : 'legacy',
    mode: value.mode === 'single' || value.mode === 'multi' ? value.mode : null,
    attached,
    detached,
    orphans,
    host: value.host === 'remote' ? 'remote' : 'local',
    ...(note !== null ? { note } : {}),
  };
}

/** `GET /api/labs/{lab}/nodes/{id}/disks`. */
export async function getNodeDisks(labId: string, nodeId: number): Promise<NodeDisksResponse> {
  const response = await apiRequest<unknown>(disksUrl(labId, nodeId), { suppressToast: true });
  const data = normalizeNodeDisks((response as { data?: unknown } | undefined)?.data);
  if (data === null) throw new Error('The disks of this node could not be read.');
  return data;
}

function parseInventory(response: unknown): NodeDisksInventory {
  const value = typeof response === 'object' && response !== null
    ? (response as Record<string, unknown>)
    : {};
  const data = normalizeNodeDisks(value.data);
  if (data === null) throw new Error('The disks answer of this node could not be read.');
  const pending = value.pending_disks_op;
  return {
    message: str(value.message) ?? 'Done.',
    revision: num(value.revision) ?? 0,
    data,
    ...(typeof pending === 'object' && pending !== null && str((pending as Record<string, unknown>).op) !== null
      ? { pending: { op: str((pending as Record<string, unknown>).op) as string, completed: true } }
      : {}),
  };
}

interface MutateInit {
  method: 'POST' | 'DELETE';
  body?: Record<string, unknown>;
  query?: Record<string, string>;
}

/**
 * Drive one mutating call. `force` rides in the body everywhere the
 * backend models it (every POST route derives from `DisksOpBody`) and in
 * the query string on the DELETE route, which takes both flags there.
 * `If-Match` carries the revision of the last inventory this UI saw.
 */
async function mutateDisks(
  labId: string,
  nodeId: number,
  suffix: string,
  init: MutateInit,
  options: DisksCallOptions = {},
): Promise<NodeDisksInventory> {
  const query = new URLSearchParams(init.query ?? {});
  if (init.method === 'DELETE' && options.force) query.set('force', 'true');
  const search = query.toString();
  const response = await apiRequest<unknown>(
    disksUrl(labId, nodeId, suffix) + (search ? `?${search}` : ''),
    {
      method: init.method,
      ...(init.body !== undefined ? { body: { ...init.body, force: options.force === true } } : {}),
      ...(options.ifMatch != null ? { headers: { 'If-Match': String(options.ifMatch) } } : {}),
      suppressToast: true,
    },
  );
  return parseInventory(response);
}

/** `POST …/disks/migrate` — record a legacy node's plan as a managed layout. Idempotent. */
export function migrateDisks(labId: string, nodeId: number, options: DisksCallOptions = {}): Promise<NodeDisksInventory> {
  return mutateDisks(labId, nodeId, '/migrate', { method: 'POST', body: {} }, options);
}

/** `POST …/disks/move` — re-seat an attached disk; `boot` re-assigns the boot role. */
export function moveDisk(
  labId: string,
  nodeId: number,
  input: MoveDiskInput,
  options: DisksCallOptions = {},
): Promise<NodeDisksInventory> {
  return mutateDisks(labId, nodeId, '/move', { method: 'POST', body: { ...input } }, options);
}

/** `POST …/disks/swap` — exchange the slots of two attached disks. */
export function swapDisks(
  labId: string,
  nodeId: number,
  input: SwapDisksInput,
  options: DisksCallOptions = {},
): Promise<NodeDisksInventory> {
  return mutateDisks(labId, nodeId, '/swap', { method: 'POST', body: { ...input } }, options);
}

/** `POST …/disks/attach` — re-attach a detached disk. */
export function attachDisk(
  labId: string,
  nodeId: number,
  input: AttachDiskInput,
  options: DisksCallOptions = {},
): Promise<NodeDisksInventory> {
  return mutateDisks(labId, nodeId, '/attach', { method: 'POST', body: { ...input } }, options);
}

/** `POST …/disks/{id}/detach` — detach a disk; its data file is kept. */
export function detachDisk(
  labId: string,
  nodeId: number,
  diskId: string,
  options: DisksCallOptions = {},
): Promise<NodeDisksInventory> {
  return mutateDisks(labId, nodeId, `/${diskId}/detach`, { method: 'POST', body: {} }, options);
}

/** `POST …/disks` — add a blank disk. */
export function addDisk(
  labId: string,
  nodeId: number,
  input: AddDiskInput,
  options: DisksCallOptions = {},
): Promise<NodeDisksInventory> {
  return mutateDisks(labId, nodeId, '', { method: 'POST', body: { ...input } }, options);
}

/** `POST …/disks/{id}/grow` — grow a disk to an absolute size in GiB. */
export function growDisk(
  labId: string,
  nodeId: number,
  diskId: string,
  input: GrowDiskInput,
  options: DisksCallOptions = {},
): Promise<NodeDisksInventory> {
  return mutateDisks(labId, nodeId, `/${diskId}/grow`, { method: 'POST', body: { ...input } }, options);
}

/** `DELETE …/disks/{id}?confirm=true` — remove the disk and delete its data file. */
export function deleteDisk(
  labId: string,
  nodeId: number,
  diskId: string,
  options: DisksCallOptions = {},
): Promise<NodeDisksInventory> {
  return mutateDisks(labId, nodeId, `/${diskId}`, { method: 'DELETE', query: { confirm: 'true' } }, options);
}

/**
 * The machine-readable refusal cause of a disk-operation error, if any
 * (`node_running`, `layout_boundary`, `cluster_managed`,
 * `stale_revision`, …). Duck-typed so a mocked `$lib/api` in unrelated
 * modal tests cannot turn the check into a crash.
 */
export function refusalReason(error: unknown): string | null {
  if (typeof error === 'object' && error !== null && 'reason' in error) {
    const reason = (error as { reason?: unknown }).reason;
    if (typeof reason === 'string' && reason !== '') return reason;
  }
  return null;
}
