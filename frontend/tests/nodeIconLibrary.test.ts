// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// #431 — built-in, themeable SVG node icon library: coverage of every bundled
// template, the glyph reference format, the theme-token-only artwork and the
// rendering options (flat/gradient, theme/brand colors).
import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { render, screen } from '@testing-library/svelte';
import { describe, expect, it } from 'vitest';
import NodeGlyphIcon from '$lib/components/NodeGlyphIcon.svelte';
import BuiltInIconLibrary from '$lib/components/manage/BuiltInIconLibrary.svelte';
import {
  ICON_TYPE_LIBRARY_ICONS,
  LIBRARY_ICONS,
  LIBRARY_ICON_IDS,
  LIBRARY_TRADEMARK_NOTICE,
  LIBRARY_TRADEMARK_OWNERS,
  TEMPLATE_LIBRARY_ICONS,
  TYPE_LIBRARY_ICONS,
  brandVariables,
  libraryIconFor,
  libraryIconSvg
} from '$lib/icons/library';
import { contrastRatio } from '$lib/services/themeAccent';
import {
  ICON_PACKS,
  NODE_GLYPHS,
  glyphRef,
  iconRefLabel,
  isNodeGlyph,
  packGlyph,
  parseIconRef,
  resolveNodeIcon
} from '$lib/services/nodeIcons';
import { parseAppearancePrefs } from '$lib/stores/appearance';

const TEMPLATES_DIR = join(__dirname, '..', '..', 'backend', 'templates');

/** ``${type}:${key}`` and ``icon_type`` of every template the backend ships. */
function bundledTemplates(): { key: string; iconType: string }[] {
  const templates: { key: string; iconType: string }[] = [];
  for (const type of readdirSync(TEMPLATES_DIR)) {
    for (const file of readdirSync(join(TEMPLATES_DIR, type))) {
      if (!file.endsWith('.yml')) continue;
      const source = readFileSync(join(TEMPLATES_DIR, type, file), 'utf8');
      const iconType = /^icon_type:\s*(\S+)/m.exec(source)?.[1] ?? '';
      templates.push({ key: `${type}:${file.replace(/\.yml$/, '')}`, iconType });
    }
  }
  return templates;
}

const hex = (value: string) => ({
  r: parseInt(value.slice(1, 3), 16),
  g: parseInt(value.slice(3, 5), 16),
  b: parseInt(value.slice(5, 7), 16)
});

describe('library coverage (#431)', () => {
  it('maps every bundled template to a library icon', () => {
    const templates = bundledTemplates();
    expect(templates.length).toBeGreaterThan(70);
    const unmapped = templates.filter(({ key }) => !TEMPLATE_LIBRARY_ICONS[key]).map(({ key }) => key);
    expect(unmapped).toEqual([]);
    for (const { key, iconType } of templates) {
      const id = libraryIconFor(key.split(':')[0], key, iconType);
      expect(LIBRARY_ICONS[id], key).toBeDefined();
    }
  });

  it('keeps the icon of a node saved under a key that resolves to another template', () => {
    expect(libraryIconFor('qemu', 'qemu:catalyst8000v', 'router')).toBe('cisco-iosxe');
    expect(libraryIconFor('qemu', 'qemu:csr8000v', 'router')).toBe('cisco-iosxe');
  });

  it('only maps to icons that exist', () => {
    for (const id of [
      ...Object.values(TEMPLATE_LIBRARY_ICONS),
      ...Object.values(ICON_TYPE_LIBRARY_ICONS),
      ...Object.values(TYPE_LIBRARY_ICONS)
    ]) {
      expect(LIBRARY_ICONS[id], id).toBeDefined();
    }
  });

  it('ships the requested vendor OS icons with their badges', () => {
    const expected: Record<string, string> = {
      'qemu:vios': 'IOS',
      'qemu:nxosv9k': 'NX-OS',
      'qemu:xrv9k': 'IOS-XR',
      'qemu:c8000v': 'IOS-XE',
      'qemu:veos': 'vEOS',
      'qemu:fortinet': 'FGT',
      'qemu:fortiadc': 'FAD',
      'qemu:fortianalyzer': 'FAZ',
      'qemu:fortimanager': 'FMG',
      'qemu:fortiweb': 'FWB',
      'qemu:paloalto': 'PAN-OS',
      'qemu:vmx': 'MX',
      'qemu:vsrx': 'SRX',
      'qemu:vyos': 'VyOS'
    };
    for (const [templateKey, badge] of Object.entries(expected)) {
      const icon = LIBRARY_ICONS[TEMPLATE_LIBRARY_ICONS[templateKey]];
      expect(icon.category, templateKey).toBe('vendor');
      expect(icon.badge, templateKey).toBe(badge);
    }
  });

  it('resolves by template, then paired parent, then icon_type, then node type', () => {
    expect(libraryIconFor('qemu', 'qemu:xrv', 'router')).toBe('cisco-iosxr');
    expect(libraryIconFor('qemu', 'QEMU:XRV', 'router')).toBe('cisco-iosxr');
    expect(libraryIconFor('qemu', 'qemu:vmx__vfp', 'router')).toBe('juniper-mx');
    expect(libraryIconFor('qemu', 'qemu:my-own-router', 'router')).toBe('generic-router');
    expect(libraryIconFor('qemu', 'qemu:my-own-switch', 'Switch ')).toBe('generic-switch');
    expect(libraryIconFor('qemu', 'qemu:unknown', 'weird')).toBe('generic-server');
    expect(libraryIconFor('docker', 'docker:alpine', null)).toBe('generic-container');
    expect(libraryIconFor('iol', null, null)).toBe('cisco-iol');
    expect(libraryIconFor(undefined, undefined)).toBe('generic-server');
  });
});

describe('library references (#431)', () => {
  it('shares the glyph: reference format with the lucide glyphs, without overlapping ids', () => {
    for (const id of LIBRARY_ICON_IDS) {
      expect(Object.prototype.hasOwnProperty.call(NODE_GLYPHS, id), id).toBe(false);
      expect(isNodeGlyph(id)).toBe(true);
      expect(parseIconRef(glyphRef(id))).toEqual({ glyph: id });
    }
    expect(iconRefLabel('glyph:cisco-iosxr')).toBe('Cisco IOS XR');
    expect(iconRefLabel('glyph:router')).toBe('Router');
    expect(parseIconRef('glyph:cisco-nope')).toBeNull();
  });

  it('keeps a library choice in a saved theme and lets it win over the pack', () => {
    const prefs = parseAppearancePrefs(
      JSON.stringify({
        activeThemeId: 'theme-a',
        themes: [
          {
            id: 'theme-a',
            name: 'Vendor',
            appearance: 'dark',
            iconPack: 'default',
            templateIcons: { 'qemu:linux': 'glyph:juniper-srx' },
            iconStyle: 'gradient',
            iconColors: 'brand'
          },
          { id: 'theme-b', name: 'Junk', appearance: 'dark', iconStyle: 'glossy', iconColors: 'neon' }
        ]
      })
    );
    const [theme, junk] = prefs.themes;
    expect(theme).toMatchObject({ iconStyle: 'gradient', iconColors: 'brand', templateIcons: { 'qemu:linux': 'glyph:juniper-srx' } });
    expect(junk).toMatchObject({ iconStyle: 'flat', iconColors: 'theme', iconPack: 'library' });
    expect(
      resolveNodeIcon({ type: 'qemu', templateKey: 'qemu:linux', theme, assets: new Set() }).fallbackGlyph
    ).toBe('juniper-srx');
    // Explicit, registered node artwork still outranks it.
    expect(
      resolveNodeIcon({ nodeIcon: 'mine.png', type: 'qemu', templateKey: 'qemu:linux', theme, assets: new Set(['mine.png']) })
    ).toEqual({ sources: ['/api/list/icons/mine.png'], fallbackGlyph: 'juniper-srx' });
  });

  it('only names real glyphs in every icon pack', () => {
    for (const pack of ICON_PACKS) {
      for (const glyph of Object.values(pack.glyphs)) expect(isNodeGlyph(glyph), `${pack.id}:${glyph}`).toBe(true);
    }
  });

  it('makes the library the default pack and passes icon_type through', () => {
    expect(packGlyph(undefined, 'qemu', 'qemu:veos', 'switch')).toBe('arista-eos');
    expect(packGlyph('library', 'qemu', 'qemu:custom', 'firewall')).toBe('generic-firewall');
    expect(packGlyph('default', 'qemu', 'qemu:veos', 'switch')).toBe('server');
    expect(
      resolveNodeIcon({ type: 'qemu', templateKey: 'qemu:custom', iconType: 'switch', assets: new Set() }).fallbackGlyph
    ).toBe('generic-switch');
  });
});

describe('library artwork (#431)', () => {
  const COLOR_LITERAL = /#[0-9a-f]{3,8}\b|rgb\(|hsl\(|(?:fill|stroke|stop-color)="(?!none)/i;

  it('names roles, never colors, so the theme tokens recolor it', () => {
    for (const icon of Object.values(LIBRARY_ICONS)) {
      expect(icon.art, icon.id).not.toMatch(COLOR_LITERAL);
      expect(icon.art, icon.id).toMatch(/class="nvi-p/);
      // Only simple shapes: no scripts, links, images, text or styles that could pull in content.
      const elements = [...icon.art.matchAll(/<([a-zA-Z]+)/g)].map((match) => match[1]);
      expect(elements.every((name) => ['path', 'circle', 'rect'].includes(name)), icon.id).toBe(true);
      const flat = libraryIconSvg(icon, { uid: 'x1' });
      expect(flat, icon.id).not.toMatch(COLOR_LITERAL);
      expect(flat).toContain('data-style="flat"');
      expect(flat).toContain('data-colors="theme"');
    }
  });

  it('renders badges for OS variants, fitting long labels to the badge', () => {
    const xr = libraryIconSvg(LIBRARY_ICONS['cisco-iosxr'], { uid: 'a' });
    expect(xr).toMatch(/<text class="nvi-badge"[^>]*textLength="40"[^>]*>IOS-XR<\/text>/);
    const ios = libraryIconSvg(LIBRARY_ICONS['cisco-ios'], { uid: 'a' });
    expect(ios).toMatch(/<text class="nvi-badge"[^>]*>IOS<\/text>/);
    expect(ios).not.toContain('textLength');
    expect(libraryIconSvg(LIBRARY_ICONS['generic-router'], { uid: 'a' })).not.toContain('<text');
  });

  it('scopes gradient fills to the rendered instance', () => {
    const svg = libraryIconSvg(LIBRARY_ICONS['juniper-mx'], { style: 'gradient', uid: 'nvi-7"><script>' });
    expect(svg).toContain('data-style="gradient"');
    expect(svg).toContain('<linearGradient id="nvi-7script-p"');
    // Every role-filled shape points at this instance's gradients, inline.
    expect(svg).toContain('class="nvi-p" style="fill:url(#nvi-7script-p)"');
    expect(svg).toContain('class="nvi-s" x="2" y="31" width="44" height="16" rx="4" style="fill:url(#nvi-7script-s)"');
    expect(svg).not.toContain('<script');
    const generic = libraryIconSvg(LIBRARY_ICONS['generic-hypervisor'], { style: 'gradient', uid: 'h' });
    expect(generic).toContain('class="nvi-p nvi-edge" style="fill:url(#h-p)"');
    expect(generic).toContain('class="nvi-s nvi-edge" style="fill:url(#h-s)"');
    // Shapes with a fill role never carry their own style attribute (it would be duplicated).
    for (const icon of Object.values(LIBRARY_ICONS)) {
      expect(icon.art, icon.id).not.toMatch(/class="nvi-[ps](?: [\w-]+)*"[^>]*style=|style=[^>]*class="nvi-[ps][ "]/);
    }
  });

  it('only writes known style and color options into the markup', () => {
    const svg = libraryIconSvg(LIBRARY_ICONS['cisco-ios'], {
      style: '"><script>' as never,
      colors: 'x" onload="y' as never,
      uid: 'u'
    });
    expect(svg).toContain('data-style="flat"');
    expect(svg).toContain('data-colors="theme"');
    expect(svg).not.toMatch(/script|onload/);
  });

  it('switches vendor icons to brand colors that stay visible on both palettes', () => {
    const svg = libraryIconSvg(LIBRARY_ICONS['fortinet-fortigate'], { colors: 'brand', uid: 'b' });
    expect(svg).toContain('data-colors="brand"');
    expect(svg).toMatch(/--nvi-brand-d:#[0-9a-f]{6};--nvi-brand-d-on:#[0-9a-f]{6};--nvi-brand-l:#[0-9a-f]{6}/);
    // Generic icons have no brand and keep the theme colors.
    expect(libraryIconSvg(LIBRARY_ICONS['generic-switch'], { colors: 'brand', uid: 'b' })).toContain('data-colors="theme"');

    for (const icon of Object.values(LIBRARY_ICONS)) {
      if (!icon.brand) continue;
      const variables = Object.fromEntries(
        brandVariables(icon)
          .split(';')
          .filter(Boolean)
          .map((pair) => pair.split(':'))
      );
      expect(contrastRatio(hex(variables['--nvi-brand-d']), hex('#363b40')), icon.id).toBeGreaterThanOrEqual(2.4);
      expect(contrastRatio(hex(variables['--nvi-brand-l']), hex('#e5e7eb')), icon.id).toBeGreaterThanOrEqual(2.4);
      expect(contrastRatio(hex(variables['--nvi-brand-d']), hex(variables['--nvi-brand-d-on'])), icon.id).toBeGreaterThanOrEqual(3);
    }
  });

  it('maps every role class to a --node-icon token resolved in every theme scope', () => {
    const css = readFileSync(join(__dirname, '..', 'src', 'app.css'), 'utf8');
    // One declaration on :root and every [data-theme] scope, so nested previews use their own accent.
    expect(css).toMatch(/:root,\s*\[data-theme\] \{\s*--node-icon-primary: var\(--accent\);/);
    for (const token of ['--node-icon-primary', '--node-icon-secondary', '--node-icon-on']) {
      expect(css.match(new RegExp(`${token}:`, 'g'))?.length, token).toBe(1);
    }
    // Gradient stops keep a plain color before color-mix() for older engines.
    expect(css).toMatch(/\.nvi-stop-p-hi \{\s*stop-color: var\(--nvi-p\);\s*stop-color: color-mix/);
    for (const role of ['nvi-p', 'nvi-s', 'nvi-on', 'nvi-on-line', 'nvi-s-line', 'nvi-edge', 'nvi-badge']) {
      expect(css, role).toContain(`.nvi .${role}`);
    }
    expect(css).toMatch(/\[data-theme='light'\] \.nvi\[data-colors='brand'\]/);
    expect(css.indexOf("[data-theme='dark'] .nvi[data-colors='brand']")).toBeGreaterThan(
      css.indexOf("[data-theme='light'] .nvi[data-colors='brand']")
    );
  });

  it('credits the trademark owners', () => {
    for (const owner of ['Cisco', 'Arista', 'Fortinet', 'Palo Alto Networks', 'Juniper', 'VyOS']) {
      expect(LIBRARY_TRADEMARK_NOTICE).toContain(owner);
    }
    expect(LIBRARY_TRADEMARK_OWNERS).toEqual(expect.arrayContaining(['Cisco', 'Arista Networks', 'Fortinet', 'Palo Alto Networks', 'Juniper Networks', 'VyOS Inc.']));
  });
});

describe('library rendering (#431)', () => {
  it('renders a library icon inline and a lucide glyph as before', () => {
    const { container } = render(NodeGlyphIcon, {
      props: { glyph: 'cisco-nxos', class: 'h-6 w-6', libraryClass: 'h-9 w-9', iconStyle: 'gradient', iconColors: 'brand' }
    });
    const wrapper = container.querySelector('[data-library-icon="cisco-nxos"]')!;
    expect(wrapper).toHaveClass('h-9', 'w-9');
    expect(wrapper).toHaveAttribute('aria-hidden', 'true');
    const svg = wrapper.querySelector('svg.nvi')!;
    expect(svg).toHaveAttribute('data-style', 'gradient');
    expect(svg).toHaveAttribute('data-colors', 'brand');
    expect(svg.querySelector('linearGradient')).not.toBeNull();
    expect(svg.querySelector('text')).toHaveTextContent('NX-OS');

    const lucide = render(NodeGlyphIcon, { props: { glyph: 'router', class: 'h-6 w-6' } });
    expect(lucide.container.querySelector('svg')!.classList.contains('lucide-router')).toBe(true);
    expect(lucide.container.querySelector('[data-testid="library-icon"]')).toBeNull();
  });

  it('gives each rendered instance its own gradient ids', () => {
    const first = render(NodeGlyphIcon, { props: { glyph: 'vyos', iconStyle: 'gradient' } });
    const second = render(NodeGlyphIcon, { props: { glyph: 'vyos', iconStyle: 'gradient' } });
    const id = (result: typeof first) => result.container.querySelector('linearGradient')!.id;
    expect(id(first)).not.toBe(id(second));
  });

  it('lists the built-in library with the trademark notice, filtered by the page search', async () => {
    const view = render(BuiltInIconLibrary, { props: { search: '' } });
    for (const id of LIBRARY_ICON_IDS) expect(screen.getByTestId(`builtin-icon-${id}`)).toBeInTheDocument();
    expect(screen.getByTestId('builtin-icon-cisco-iosxr')).toHaveAttribute('title', 'Default for: xrv, xrv9k');
    expect(screen.getByTestId('builtin-icon-cisco-iosxr').querySelector('[role="img"]')).toHaveAttribute('aria-label', 'Cisco IOS XR');
    expect(screen.getByTestId('builtin-icons-trademarks')).toHaveTextContent(/registered trademarks of their respective owners/);

    await view.rerender({ search: 'juniper' });
    expect(screen.getByTestId('builtin-icon-juniper-srx')).toBeInTheDocument();
    expect(screen.queryByTestId('builtin-icon-cisco-ios')).toBeNull();
    // Template keys match too.
    await view.rerender({ search: 'xrv9k' });
    expect(screen.getByTestId('builtin-icon-cisco-iosxr')).toBeInTheDocument();
    await view.rerender({ search: 'zzz' });
    expect(screen.getByTestId('builtin-icons-empty')).toBeInTheDocument();
  });
});
