// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { ConsoleMode, NodeConsoleMode, NodeData } from '$lib/types';
import type { PointLike } from './portLayout';

const KIND = 'nova-ve.canvas-nodes';
const VERSION = 1;
const CONSOLES = new Set<string>(['telnet', 'vnc', 'rdp', 'ssh', 'http', 'https']);

type CreateNodeType = Exclude<NodeData['type'], 'iou'>;

interface ClipboardNode {
  name: string;
  type: CreateNodeType;
  template: string;
  image: string;
  console: NodeConsoleMode;
  second_console: ConsoleMode | null;
  cpu: number;
  ram: number;
  ethernet: number;
  delay: number;
  left: number;
  top: number;
  icon: string | null;
  extras: Record<string, unknown>;
  interface_naming_scheme: string | null;
  placement_host_id?: string | null;
}

export interface CanvasNodeClipboard {
  kind: typeof KIND;
  version: typeof VERSION;
  labId: string;
  nodes: ClipboardNode[];
}

export interface CanvasNodePastePayload extends Omit<ClipboardNode, 'console'> {
  console?: ConsoleMode;
}

// NodeCreate refuses console password edits. QEMU accepts UUID and MAC
// overrides, so remove these too and let it generate distinct identities.
// Disk IDs and fixed forwarding bindings belong to the source node.
const UNSAFE_CREATE_EXTRAS = new Set([
  'vnc_password', 'has_vnc_password', 'clear_vnc_password',
  'rdp_password', 'has_rdp_password', 'clear_rdp_password',
  'uuid', 'firstmac', 'disks', 'port_forwards',
  '__proto__', 'constructor', 'prototype',
]);

// Match the lab clone policy, including names carried by Docker environment
// entries. Scrub at both clipboard boundaries, including crafted input.
const SECRET_NAME = /passw|passphrase|(?:^|[_-])(?:pass|pwd|auth|key)(?:$|[_-])|secret|token|credential|api[_-]?key|private[_-]?key|cookie|session/i;

function cleanExtra(value: unknown): unknown {
  if (Array.isArray(value)) {
    const cleaned: unknown[] = [];
    for (const item of value) {
      const name = isRecord(item) ? item.key ?? item.name
        : typeof item === 'string' && item.includes('=') ? item.slice(0, item.indexOf('=')) : undefined;
      if (typeof name === 'string' && SECRET_NAME.test(name)) continue;
      if (isRecord(item) && typeof item.key === 'string') {
        const { key, ...rest } = item;
        cleaned.push({ key, ...cleanExtras(rest) });
      } else {
        cleaned.push(cleanExtra(item));
      }
    }
    return cleaned;
  }
  return isRecord(value) ? cleanExtras(value) : value;
}

function cleanExtras(extras: Record<string, unknown>): Record<string, unknown> {
  const entries = Object.entries(extras)
    .filter(([key]) => !UNSAFE_CREATE_EXTRAS.has(key.toLowerCase()) && !SECRET_NAME.test(key))
    .map(([key, value]) => [key, cleanExtra(value)]);
  return Object.fromEntries(entries);
}

export function encodeCanvasNodes(nodes: readonly NodeData[], labId: string): string {
  const payload: CanvasNodeClipboard = {
    kind: KIND,
    version: VERSION,
    labId,
    nodes: nodes.map(node => ({
      name: node.name.trim() || 'Node',
      type: node.type === 'iou' ? 'iol' : node.type,
      template: node.template,
      image: node.image,
      console: node.console,
      second_console: node.secondConsole ?? null,
      cpu: node.cpu,
      ram: node.ram,
      ethernet: node.ethernet,
      delay: node.delay,
      left: node.left,
      top: node.top,
      icon: node.icon ?? null,
      extras: cleanExtras(node.extras ?? {}),
      interface_naming_scheme: node.interface_naming_scheme ?? null,
      ...(node.placement_host_id === undefined ? {} : { placement_host_id: node.placement_host_id }),
    })),
  };
  return JSON.stringify(payload);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isText(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0;
}

function isSafeInteger(value: unknown): value is number {
  return Number.isSafeInteger(value);
}

function isResource(value: unknown): value is number {
  return isSafeInteger(value) && value >= 0;
}

function isConsole(value: unknown): value is ConsoleMode {
  return typeof value === 'string' && CONSOLES.has(value);
}

function decodeNode(value: unknown): ClipboardNode | null {
  if (!isRecord(value)) return null;
  const {
    name, type, template, image, console, second_console = null, cpu, ram, ethernet, delay,
    left, top, icon = null, extras = {}, interface_naming_scheme = null, placement_host_id,
  } = value;

  if (
    !isText(name) || !isText(template) || !isText(image) ||
    (type !== 'qemu' && type !== 'docker' && type !== 'iol' && type !== 'dynamips') ||
    (!isConsole(console) && console !== 'serial') || (second_console !== null && !isConsole(second_console)) ||
    !isResource(cpu) || !isResource(ram) || !isResource(ethernet) || !isResource(delay) ||
    !isSafeInteger(left) || !isSafeInteger(top) || !isRecord(extras) ||
    (icon !== null && typeof icon !== 'string') ||
    (interface_naming_scheme !== null && typeof interface_naming_scheme !== 'string') ||
    (placement_host_id !== undefined && placement_host_id !== null &&
      (typeof placement_host_id !== 'string' || placement_host_id.length > 36))
  ) return null;

  return {
    name, type, template, image, console, second_console, cpu, ram, ethernet, delay,
    left, top, icon, extras: cleanExtras(extras), interface_naming_scheme,
    ...(placement_host_id === undefined ? {} : { placement_host_id }),
  };
}

export function decodeCanvasNodes(text: string, labId: string): CanvasNodeClipboard | null {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    return null;
  }
  if (
    !isRecord(value) || value.kind !== KIND || value.version !== VERSION ||
    !labId || value.labId !== labId || !Array.isArray(value.nodes) || value.nodes.length === 0
  ) return null;

  const nodes: ClipboardNode[] = [];
  for (const entry of value.nodes) {
    const node = decodeNode(entry);
    if (!node) return null;
    nodes.push(node);
  }
  return { kind: KIND, version: VERSION, labId, nodes };
}

export function prepareCanvasNodePaste(
  decoded: CanvasNodeClipboard,
  existingNames: Iterable<string>,
  anchor: PointLike
): CanvasNodePastePayload[] {
  let leftmost = Infinity;
  let topmost = Infinity;
  for (const node of decoded.nodes) {
    leftmost = Math.min(leftmost, node.left);
    topmost = Math.min(topmost, node.top);
  }

  const taken = new Set(Array.from(existingNames, name => name.trim().toLowerCase()));
  const nextCopyNumber = new Map<string, number>();
  const payloads: CanvasNodePastePayload[] = [];
  for (const node of decoded.nodes) {
    const left = Math.round(anchor.x + (node.left - leftmost));
    const top = Math.round(anchor.y + (node.top - topmost));
    if (!Number.isSafeInteger(left) || !Number.isSafeInteger(top)) return [];

    const { console, name: originalName, ...config } = node;
    const base = originalName.trim();
    const baseKey = base.toLowerCase();
    let number = nextCopyNumber.get(baseKey) ?? 1;
    let name = number === 1 ? `${base} (copy)` : `${base} (copy ${number})`;
    while (taken.has(name.toLowerCase())) {
      number++;
      name = `${base} (copy ${number})`;
    }
    taken.add(name.toLowerCase());
    nextCopyNumber.set(baseKey, number + 1);

    payloads.push({
      ...config,
      name,
      left,
      top,
      // Serial is reserved for paired templates. Omit the override so the
      // standalone create endpoint can apply its normal template validation.
      ...(console === 'serial' ? {} : { console }),
    });
  }
  return payloads;
}
