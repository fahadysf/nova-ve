/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

import {
  Box,
  CircuitBoard,
  Cloud,
  Container,
  Cpu,
  Database,
  Globe,
  HardDrive,
  Laptop,
  Monitor,
  Network,
  Router,
  Server,
  Shield,
  Terminal,
  Waypoints
} from 'lucide-svelte';
import { LIBRARY_ICONS, isLibraryIconId, libraryIconFor } from '$lib/icons/library';

/*
 * Node artwork (#421). A node's icon box resolves through one precedence
 * chain, first match wins:
 *
 *   1. explicit per-node artwork — a non-empty ``node.icon`` that the
 *      catalog registers in ``icon_assets`` (even when it equals the
 *      template default; "use template default" stores an empty icon),
 *   2. the active theme's template-key icon choice,
 *   3. template defaults — the template icon or a node icon that is not a
 *      registered asset (legacy category strings such as ``Router.png``),
 *   4. the theme's built-in fallback glyph: the icon pack's choice for the
 *      node's template, ``icon_type`` or type (#431 adds the "Vendor library"
 *      pack of themeable SVG icons, now the default).
 *
 * Artwork only counts while the catalog lists it in ``icon_assets``
 * (server-validated filenames served from the fixed authenticated URL
 * ``/api/list/icons/{filename}``); built-in glyphs are bundled with the app
 * and always available.
 */

/** Built-in glyphs (trusted, bundled — no network, no upload). */
export const NODE_GLYPHS = {
  container: Container,
  router: Router,
  server: Server,
  box: Box,
  network: Network,
  waypoints: Waypoints,
  'circuit-board': CircuitBoard,
  cpu: Cpu,
  'hard-drive': HardDrive,
  monitor: Monitor,
  laptop: Laptop,
  cloud: Cloud,
  shield: Shield,
  globe: Globe,
  terminal: Terminal,
  database: Database
} as const;

/** A lucide line glyph. */
export type LucideGlyph = keyof typeof NODE_GLYPHS;

/**
 * Any built-in artwork: a lucide glyph or a library icon id (#431). Both
 * share the ``glyph:<name>`` reference format; the ids never overlap.
 */
export type NodeGlyph = LucideGlyph | string;

export function isLucideGlyph(value: unknown): value is LucideGlyph {
  return typeof value === 'string' && Object.prototype.hasOwnProperty.call(NODE_GLYPHS, value);
}

export function isLibraryGlyph(value: unknown): value is string {
  return typeof value === 'string' && isLibraryIconId(value);
}

const GLYPH_REF_PREFIX = 'glyph:';
const ASSET_REF_PREFIX = 'asset:';

export function glyphRef(glyph: NodeGlyph): string {
  return `${GLYPH_REF_PREFIX}${glyph}`;
}

export function assetRef(filename: string): string {
  return `${ASSET_REF_PREFIX}${filename}`;
}

export type IconRef = { glyph: NodeGlyph } | { asset: string };

export function isNodeGlyph(value: unknown): value is NodeGlyph {
  return isLucideGlyph(value) || isLibraryGlyph(value);
}

/** Display label of a built-in glyph or library icon. */
export function glyphLabel(glyph: NodeGlyph): string {
  if (isLibraryIconId(glyph)) return LIBRARY_ICONS[glyph].label;
  return glyph
    .split('-')
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(' ');
}

/** Parse a persisted icon reference; anything malformed yields null. */
export function parseIconRef(ref: unknown): IconRef | null {
  if (typeof ref !== 'string') return null;
  if (ref.startsWith(GLYPH_REF_PREFIX)) {
    const glyph = ref.slice(GLYPH_REF_PREFIX.length);
    return isNodeGlyph(glyph) ? { glyph } : null;
  }
  if (ref.startsWith(ASSET_REF_PREFIX)) {
    const asset = ref.slice(ASSET_REF_PREFIX.length);
    // Same shape the backend enforces for /api/list/icons/{filename}.
    if (!asset || asset.length > 255 || asset.startsWith('.') || /[\\/\0]/.test(asset)) return null;
    return /\.(png|jpe?g|webp|gif|svg)$/i.test(asset) ? { asset } : null;
  }
  return null;
}

export function isIconRef(ref: unknown): ref is string {
  return parseIconRef(ref) !== null;
}

/** Label for a reference, e.g. "Router" for a glyph or the bare filename. */
export function iconRefLabel(ref: string): string {
  const parsed = parseIconRef(ref);
  if (!parsed) return ref;
  return 'glyph' in parsed ? glyphLabel(parsed.glyph) : parsed.asset;
}

export type IconPackKind = 'docker' | 'iol' | 'dynamips' | 'default';

export interface IconPack {
  readonly id: string;
  readonly label: string;
  /** Representative glyph per node type (also the pack's preview row). */
  readonly glyphs: Readonly<Record<IconPackKind, NodeGlyph>>;
  /** Per-template choice that refines ``glyphs`` (the library pack, #431). */
  readonly resolve?: (type: string | null | undefined, templateKey: string | null | undefined, iconType: string | null | undefined) => NodeGlyph;
}

/**
 * Built-in icon packs. ``library`` (#431) maps each template to a themeable
 * vendor or device icon and is the default; ``default`` keeps its id for
 * saved themes and reproduces the pre-theme lucide glyphs as "Classic".
 */
export const ICON_PACKS: readonly IconPack[] = [
  {
    id: 'library',
    label: 'Vendor library',
    glyphs: { docker: 'generic-container', iol: 'cisco-iol', dynamips: 'cisco-ios', default: 'generic-server' },
    resolve: libraryIconFor
  },
  {
    id: 'default',
    label: 'Classic',
    glyphs: { docker: 'container', iol: 'router', dynamips: 'router', default: 'server' }
  },
  {
    id: 'network',
    label: 'Network',
    glyphs: { docker: 'box', iol: 'waypoints', dynamips: 'waypoints', default: 'hard-drive' }
  },
  {
    id: 'hardware',
    label: 'Hardware',
    glyphs: { docker: 'box', iol: 'circuit-board', dynamips: 'circuit-board', default: 'cpu' }
  }
];

export const DEFAULT_ICON_PACK_ID = 'library';

export function iconPackById(id: string | null | undefined): IconPack {
  return ICON_PACKS.find((pack) => pack.id === id) ?? ICON_PACKS[0];
}

function packKind(type: string | null | undefined): IconPackKind {
  return type === 'docker' || type === 'iol' || type === 'dynamips' ? type : 'default';
}

/**
 * Fallback glyph for a node under the given pack (unknown packs → the
 * default pack). ``templateKey`` is ``${type}:${template}``; ``iconType`` is
 * the template's category (router, switch, ...). Packs without a
 * per-template choice look at the node type only.
 */
export function packGlyph(
  packId: string | null | undefined,
  type: string | null | undefined,
  templateKey?: string | null,
  iconType?: string | null
): NodeGlyph {
  const pack = iconPackById(packId);
  return pack.resolve ? pack.resolve(type, templateKey, iconType) : pack.glyphs[packKind(type)];
}

export function iconAssetUrl(filename: string): string {
  return `/api/list/icons/${encodeURIComponent(filename)}`;
}

export interface ThemeIconRules {
  iconPack?: string | null;
  /** ``${type}:${template}`` → icon reference (see glyphRef / assetRef). */
  templateIcons?: Readonly<Record<string, string>> | null;
}

export interface NodeIconInput {
  /** Per-node artwork filename (``node.icon``). */
  nodeIcon?: string | null;
  /** ``${type}:${template}`` key of the node's template. */
  templateKey?: string | null;
  /** Template default artwork filename. */
  templateIcon?: string | null;
  /** Template category (``icon_type``: router, switch, firewall, ...). */
  iconType?: string | null;
  type?: string | null;
  theme?: ThemeIconRules | null;
  /** Trusted, server-listed icon assets (``catalog.icon_assets``). */
  assets: ReadonlySet<string>;
}

export interface NodeIconArtwork {
  /** Image URLs to try in order; each is skipped when it fails to load. */
  sources: string[];
  /** Glyph shown while no image is loaded. */
  fallbackGlyph: NodeGlyph;
}

export function resolveNodeIcon(input: NodeIconInput): NodeIconArtwork {
  const { nodeIcon, templateIcon, type, theme, assets } = input;
  // A registered, non-empty node icon is the user's explicit choice for
  // this node and outranks theme overrides, even when it happens to equal
  // the template default. Unregistered strings fall through to the theme
  // choice and the template default below.
  const explicit = nodeIcon && assets.has(nodeIcon) ? nodeIcon : null;
  const chain: IconRef[] = [];
  if (explicit) chain.push({ asset: explicit });
  const choice = theme?.templateIcons?.[input.templateKey ?? ''];
  const parsedChoice = choice ? parseIconRef(choice) : null;
  if (parsedChoice) chain.push(parsedChoice);
  for (const filename of new Set([nodeIcon, templateIcon])) {
    if (filename) chain.push({ asset: filename });
  }

  const sources: string[] = [];
  let fallbackGlyph: NodeGlyph | null = null;
  for (const entry of chain) {
    if ('glyph' in entry) {
      fallbackGlyph = entry.glyph;
      break;
    }
    if (assets.has(entry.asset)) {
      const url = iconAssetUrl(entry.asset);
      if (!sources.includes(url)) sources.push(url);
    }
  }
  return { sources, fallbackGlyph: fallbackGlyph ?? packGlyph(theme?.iconPack, type, input.templateKey, input.iconType) };
}

/**
 * Image URLs for a node, most specific first (legacy helper kept for
 * callers that only need the artwork list).
 */
export function nodeIconSources(
  override: string | undefined,
  templateIcon: string | undefined,
  assets: ReadonlySet<string>
): string[] {
  return resolveNodeIcon({ nodeIcon: override, templateIcon, assets }).sources;
}
