// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// #421 — node artwork precedence with saved themes: explicit per-node
// artwork, then the theme's template-key choice, then template defaults,
// then the theme's built-in fallback glyph.
import { describe, expect, it } from 'vitest';
import {
  ICON_PACKS,
  assetRef,
  glyphRef,
  iconPackById,
  nodeIconSources,
  packGlyph,
  parseIconRef,
  resolveNodeIcon
} from '$lib/services/nodeIcons';

const ASSETS = new Set(['Router.png', 'custom.png', 'template.png', 'choice.png', 'explicit.png']);
const CLASSIC = { iconPack: 'default' };
const url = (filename: string) => `/api/list/icons/${encodeURIComponent(filename)}`;

describe('resolveNodeIcon precedence (#421)', () => {
  it('keeps the pre-theme behaviour when no theme is involved', () => {
    expect(resolveNodeIcon({ theme: CLASSIC, nodeIcon: 'custom.png', templateIcon: 'template.png', type: 'iol', assets: ASSETS })).toEqual({
      sources: [url('custom.png'), url('template.png')],
      fallbackGlyph: 'router'
    });
    expect(resolveNodeIcon({ theme: CLASSIC, nodeIcon: '', templateIcon: 'template.png', type: 'qemu', assets: ASSETS })).toEqual({
      sources: [url('template.png')],
      fallbackGlyph: 'server'
    });
    expect(resolveNodeIcon({ theme: CLASSIC, nodeIcon: 'gone.png', templateIcon: 'gone.png', type: 'docker', assets: ASSETS })).toEqual({
      sources: [],
      fallbackGlyph: 'container'
    });
  });

  it('lets explicit per-node artwork win over the theme choice and the template default', () => {
    const theme = { iconPack: 'network', templateIcons: { 'qemu:vyos': 'glyph:shield' } };
    expect(
      resolveNodeIcon({ nodeIcon: 'explicit.png', templateKey: 'qemu:vyos', templateIcon: 'Router.png', type: 'qemu', theme, assets: ASSETS })
    ).toEqual({ sources: [url('explicit.png')], fallbackGlyph: 'shield' });
  });

  it('keeps a registered node icon explicit even when it equals the template default', () => {
    const theme = { iconPack: 'default', templateIcons: { 'qemu:vyos': 'glyph:shield' } };
    expect(
      resolveNodeIcon({ nodeIcon: 'Router.png', templateKey: 'qemu:vyos', templateIcon: 'Router.png', type: 'qemu', theme, assets: ASSETS })
    ).toEqual({ sources: [url('Router.png')], fallbackGlyph: 'shield' });
    // Equal filenames collapse to one image URL, as before themes.
    expect(
      resolveNodeIcon({ theme: CLASSIC, nodeIcon: 'template.png', templateKey: 'qemu:vyos', templateIcon: 'template.png', type: 'qemu', assets: ASSETS })
    ).toEqual({ sources: [url('template.png')], fallbackGlyph: 'server' });
  });

  it('lets the theme choice apply when the equal filenames are not registered assets', () => {
    const theme = { iconPack: 'default', templateIcons: { 'qemu:vyos': 'glyph:shield' } };
    expect(
      resolveNodeIcon({ nodeIcon: 'Router.png', templateKey: 'qemu:vyos', templateIcon: 'Router.png', type: 'qemu', theme, assets: new Set() })
    ).toEqual({ sources: [], fallbackGlyph: 'shield' });
  });

  it('treats an empty node icon (use template default) as inherited, so the theme choice applies', () => {
    const theme = { iconPack: 'default', templateIcons: { 'qemu:vyos': 'glyph:shield' } };
    expect(
      resolveNodeIcon({ nodeIcon: '', templateKey: 'qemu:vyos', templateIcon: 'Router.png', type: 'qemu', theme, assets: ASSETS })
    ).toEqual({ sources: [], fallbackGlyph: 'shield' });
    expect(
      resolveNodeIcon({ theme: CLASSIC, nodeIcon: '', templateKey: 'qemu:vyos', templateIcon: 'Router.png', type: 'qemu', assets: ASSETS })
    ).toEqual({ sources: [url('Router.png')], fallbackGlyph: 'server' });
  });

  it('leaves legacy category strings that are not registered assets to the built-in fallback', () => {
    expect(
      resolveNodeIcon({ theme: CLASSIC, nodeIcon: 'Router.png', templateKey: 'qemu:vyos', templateIcon: 'Router.png', type: 'qemu', assets: new Set() })
    ).toEqual({ sources: [], fallbackGlyph: 'server' });
    expect(
      resolveNodeIcon({ theme: CLASSIC, nodeIcon: 'Switch.png', templateKey: 'qemu:vyos', templateIcon: 'Firewall.png', type: 'docker', assets: ASSETS })
    ).toEqual({ sources: [], fallbackGlyph: 'container' });
  });

  it('serves registered SVG artwork from the same fixed URL as other assets', () => {
    expect(parseIconRef('asset:Router.svg')).toEqual({ asset: 'Router.svg' });
    expect(parseIconRef('asset:mark.SVG')).toEqual({ asset: 'mark.SVG' });
    for (const bad of ['asset:evil.svg.exe', 'asset:../x.svg', 'asset:x.svg/', 'asset:.hidden.svg', 'asset:Router.png\\x.svg']) {
      expect(parseIconRef(bad), bad).toBeNull();
    }
    expect(
      resolveNodeIcon({ theme: CLASSIC, nodeIcon: 'mark.svg', templateKey: 'qemu:vyos', templateIcon: 'Router.png', type: 'qemu', assets: new Set(['mark.svg', 'Router.png']) })
    ).toEqual({ sources: [url('mark.svg'), url('Router.png')], fallbackGlyph: 'server' });
    // Unregistered SVG artwork never produces a URL.
    expect(resolveNodeIcon({ theme: CLASSIC, nodeIcon: 'mark.svg', assets: new Set() }).sources).toEqual([]);
    expect(
      resolveNodeIcon({ nodeIcon: '', templateKey: 'qemu:vyos', templateIcon: '', type: 'qemu', theme: { templateIcons: { 'qemu:vyos': 'asset:mark.svg' } }, assets: new Set(['mark.svg']) }).sources
    ).toEqual([url('mark.svg')]);
  });

  it('ranks a theme glyph choice above an available template default asset', () => {
    const theme = { iconPack: 'default', templateIcons: { 'iol:iol': 'glyph:waypoints' } };
    expect(
      resolveNodeIcon({ nodeIcon: '', templateKey: 'iol:iol', templateIcon: 'template.png', type: 'iol', theme, assets: ASSETS })
    ).toEqual({ sources: [], fallbackGlyph: 'waypoints' });
  });

  it('uses a theme asset choice only while the asset is registered, keeping later defaults as fallbacks', () => {
    const theme = { iconPack: 'default', templateIcons: { 'iol:iol': 'asset:choice.png' } };
    expect(
      resolveNodeIcon({ nodeIcon: '', templateKey: 'iol:iol', templateIcon: 'template.png', type: 'iol', theme, assets: ASSETS })
    ).toEqual({ sources: [url('choice.png'), url('template.png')], fallbackGlyph: 'router' });

    const missing = new Set(['template.png']);
    expect(
      resolveNodeIcon({ nodeIcon: '', templateKey: 'iol:iol', templateIcon: 'template.png', type: 'iol', theme, assets: missing })
    ).toEqual({ sources: [url('template.png')], fallbackGlyph: 'router' });
  });

  it('applies the choice only to the matching template key', () => {
    const theme = { iconPack: 'default', templateIcons: { 'iol:other': 'glyph:cloud', docker: 'glyph:box' } };
    expect(
      resolveNodeIcon({ nodeIcon: 'Router.png', templateKey: 'iol:iol', templateIcon: 'Router.png', type: 'iol', theme, assets: ASSETS })
    ).toEqual({ sources: [url('Router.png')], fallbackGlyph: 'router' });
    expect(
      resolveNodeIcon({ nodeIcon: 'ubuntu.png', templateKey: 'docker:ubuntu', templateIcon: 'ubuntu.png', type: 'docker', theme, assets: ASSETS })
    ).toEqual({ sources: [], fallbackGlyph: 'container' });
  });

  it('ignores malformed theme rules', () => {
    // An unknown pack resolves to the default pack: the vendor library (#431).
    const theme = { iconPack: 'does-not-exist', templateIcons: { 'iol:iol': 'Router.png', 'qemu:vyos': 'glyph:nope' } };
    expect(
      resolveNodeIcon({ nodeIcon: 'Router.png', templateKey: 'iol:iol', templateIcon: 'Router.png', type: 'iol', theme, assets: new Set() })
    ).toEqual({ sources: [], fallbackGlyph: 'cisco-iol' });
    expect(
      resolveNodeIcon({ nodeIcon: '', templateKey: 'qemu:vyos', templateIcon: '', type: 'qemu', theme, assets: new Set() })
    ).toEqual({ sources: [], fallbackGlyph: 'vyos' });
  });

  it('falls back to the theme icon pack glyph by node type', () => {
    const network = { iconPack: 'network' };
    expect(resolveNodeIcon({ type: 'docker', theme: network, assets: ASSETS }).fallbackGlyph).toBe('box');
    expect(resolveNodeIcon({ type: 'iol', theme: network, assets: ASSETS }).fallbackGlyph).toBe('waypoints');
    expect(resolveNodeIcon({ type: 'dynamips', theme: network, assets: ASSETS }).fallbackGlyph).toBe('waypoints');
    expect(resolveNodeIcon({ type: 'qemu', theme: network, assets: ASSETS }).fallbackGlyph).toBe('hard-drive');
    expect(resolveNodeIcon({ type: 'iou', theme: network, assets: ASSETS }).fallbackGlyph).toBe('hard-drive');
    expect(resolveNodeIcon({ type: 'docker', theme: { iconPack: 'hardware' }, assets: ASSETS }).fallbackGlyph).toBe('box');
    expect(resolveNodeIcon({ type: 'docker', theme: { iconPack: 'hardware' }, assets: ASSETS }).fallbackGlyph).not.toBe('container');
    // The Classic pack keeps the pre-library glyphs; no theme at all uses
    // the default pack, the vendor library (#431).
    expect(resolveNodeIcon({ theme: CLASSIC, type: 'docker', assets: ASSETS }).fallbackGlyph).toBe('container');
    expect(resolveNodeIcon({ type: 'docker', assets: ASSETS }).fallbackGlyph).toBe('generic-container');
  });

  it('keeps the legacy nodeIconSources helper intact', () => {
    expect(nodeIconSources('custom node.png', 'template.png', new Set(['custom node.png', 'template.png']))).toEqual([
      '/api/list/icons/custom%20node.png',
      '/api/list/icons/template.png'
    ]);
    expect(nodeIconSources('', 'template.png', ASSETS)).toEqual([url('template.png')]);
    expect(nodeIconSources('legacy.png', 'template.png', ASSETS)).toEqual([url('template.png')]);
    expect(nodeIconSources('template.png', 'template.png', ASSETS)).toEqual([url('template.png')]);
    expect(nodeIconSources('legacy.png', 'missing.png', ASSETS)).toEqual([]);
  });
});

describe('icon references and packs (#421)', () => {
  it('encodes and parses glyph and asset references', () => {
    expect(glyphRef('router')).toBe('glyph:router');
    expect(assetRef('Router.png')).toBe('asset:Router.png');
    expect(parseIconRef('glyph:router')).toEqual({ glyph: 'router' });
    expect(parseIconRef('asset:Router.png')).toEqual({ asset: 'Router.png' });
    expect(parseIconRef('Router.png')).toBeNull();
    expect(parseIconRef('glyph:nope')).toBeNull();
    expect(parseIconRef('asset:')).toBeNull();
    expect(parseIconRef('glyph:')).toBeNull();
    expect(parseIconRef('')).toBeNull();
  });

  it('exposes distinct built-in packs with Classic matching the legacy glyphs', () => {
    expect(ICON_PACKS.length).toBeGreaterThanOrEqual(4);
    expect(new Set(ICON_PACKS.map((pack) => pack.id)).size).toBe(ICON_PACKS.length);
    // Saved themes keep the id ``default``; it is labelled Classic since #431.
    expect(iconPackById('default')).toMatchObject({
      label: 'Classic',
      glyphs: { docker: 'container', iol: 'router', dynamips: 'router', default: 'server' }
    });
    expect(iconPackById('unknown').id).toBe('library');
    expect(packGlyph('network', 'iol')).toBe('waypoints');
    expect(packGlyph('default', 'docker')).toBe('container');
    expect(packGlyph(undefined, 'docker')).toBe('generic-container');
    for (const pack of ICON_PACKS) {
      expect(Object.keys(pack.glyphs).sort()).toEqual(['default', 'docker', 'dynamips', 'iol']);
      expect(pack.label.length).toBeGreaterThan(0);
    }
  });
});
