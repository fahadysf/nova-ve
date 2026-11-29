// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// #421 — appearance tokens: the Light theme is complete (every palette
// shade and semantic token the UI can use has a Light value), Dark keeps
// Tailwind's literal palette, and the Light pairs stay readable.
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import tailwindConfig from '../tailwind.config.js';
// @ts-expect-error — Tailwind ships colors.js as CommonJS without types.
import tailwindColors from 'tailwindcss/colors.js';

const frontend = resolve(__dirname, '..');
const css = readFileSync(join(frontend, 'src/app.css'), 'utf8');

type Vars = Map<string, string>;

function blockVars(source: string, blockPattern: RegExp): Vars {
  const vars: Vars = new Map();
  const blockRe = new RegExp(blockPattern.source, 'g');
  let block: RegExpExecArray | null;
  while ((block = blockRe.exec(source))) {
    const open = blockRe.lastIndex;
    let depth = 1;
    let end = open;
    for (; end < source.length && depth > 0; end += 1) {
      if (source[end] === '{') depth += 1;
      else if (source[end] === '}') depth -= 1;
    }
    const body = source.slice(open, end - 1).replace(/\/\*[\s\S]*?\*\//g, '');
    for (const match of body.matchAll(/--([a-z0-9-]+)\s*:\s*([^;]+);/g)) {
      vars.set(`--${match[1]}`, match[2].trim());
    }
  }
  return vars;
}

const root = blockVars(css, /:root\s*\{/g);
const light = blockVars(css, /\[data-theme=['"]light['"]\]\s*\{/g);
const lightBlock = css.match(/\[data-theme=['"]light['"]\]\s*\{[^}]*\}/)?.[0] ?? '';
const darkBlocks = blockVars(css, /\[data-theme=['"]dark['"]\]\s*\{/g);

const INVARIANT_PREFIXES = ['--font-', '--fs-', '--lh-', '--tracking-', '--space-', '--radius-'];
const isChannel = (name: string) => name.endsWith('-rgb');
const isInvariant = (name: string) =>
  INVARIANT_PREFIXES.some((prefix) => name.startsWith(prefix)) || name === '--shadow-card';

interface Rgba {
  r: number;
  g: number;
  b: number;
  a: number;
}

function parseColor(value: string): Rgba {
  const hex = value.match(/^#([0-9a-f]{3,8})$/i);
  if (hex) {
    let h = hex[1];
    if (h.length === 3 || h.length === 4) h = [...h].map((c) => c + c).join('');
    return {
      r: parseInt(h.slice(0, 2), 16),
      g: parseInt(h.slice(2, 4), 16),
      b: parseInt(h.slice(4, 6), 16),
      a: h.length === 8 ? parseInt(h.slice(6, 8), 16) / 255 : 1
    };
  }
  const fn = value.match(/^rgba?\(\s*([\d.]+)[\s,]+([\d.]+)[\s,]+([\d.]+)(?:\s*[,/]\s*([\d.]+%?))?\s*\)$/i);
  if (fn) {
    const alpha = fn[4] === undefined ? 1 : fn[4].endsWith('%') ? parseFloat(fn[4]) / 100 : parseFloat(fn[4]);
    return { r: +fn[1], g: +fn[2], b: +fn[3], a: alpha };
  }
  throw new Error(`unparseable color: ${value}`);
}

function resolveVar(name: string, theme: Vars): string {
  let value = theme.get(name) ?? root.get(name);
  if (value === undefined) throw new Error(`undefined variable ${name}`);
  const seen = new Set<string>([name]);
  // Substitute var() references until the value is literal (bounded by the
  // number of declared variables; a cycle throws).
  for (let i = 0; i <= root.size + light.size && value.includes('var('); i += 1) {
    value = value.replace(/var\(\s*(--[a-z0-9-]+)\s*(?:,\s*([^()]+))?\)/gi, (_m, ref: string, fallback?: string) => {
      const next = theme.get(ref) ?? root.get(ref) ?? fallback?.trim();
      if (next === undefined) throw new Error(`undefined variable ${ref} (from ${name})`);
      if (seen.has(ref)) throw new Error(`cycle at ${ref}`);
      seen.add(ref);
      return next;
    });
  }
  if (value.includes('var(')) throw new Error(`unresolved variable in ${name}: ${value}`);
  return value.replace(/\s+/g, ' ').trim();
}

function color(name: string, theme: Vars): Rgba {
  const value = resolveVar(name, theme);
  if (name.endsWith('-rgb')) {
    const [r, g, b] = value.split(' ').map(Number);
    return { r, g, b, a: 1 };
  }
  return parseColor(value);
}

function over(top: Rgba, bottom: Rgba): Rgba {
  const a = top.a + bottom.a * (1 - top.a);
  return {
    r: (top.r * top.a + bottom.r * bottom.a * (1 - top.a)) / a,
    g: (top.g * top.a + bottom.g * bottom.a * (1 - top.a)) / a,
    b: (top.b * top.a + bottom.b * bottom.a * (1 - top.a)) / a,
    a
  };
}

function luminance({ r, g, b }: Rgba): number {
  const f = (c: number) => {
    const s = c / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
}

function contrast(a: Rgba, b: Rgba): number {
  const [l1, l2] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (l1 + 0.05) / (l2 + 0.05);
}

/** Contrast of `fg` over `bg` (optionally a translucent `tint` layer on top). */
function ratio(fg: string, bg: string, theme: Vars, tint?: string): number {
  const base = color(bg, theme);
  const back = tint ? over(color(tint, theme), base) : base;
  const front = color(fg, theme);
  return contrast(over(front, back), back);
}

function toHex({ r, g, b }: Rgba): string {
  return [r, g, b].map((c) => Math.round(c).toString(16).padStart(2, '0')).join('');
}

function sourceFiles(dir: string, out: string[] = []): string[] {
  for (const entry of readdirSync(dir)) {
    const path = join(dir, entry);
    if (statSync(path).isDirectory()) sourceFiles(path, out);
    else if (/\.(svelte|ts)$/.test(entry) && !entry.endsWith('.test.ts')) out.push(path);
  }
  return out;
}

const sources = sourceFiles(join(frontend, 'src')).map((file) => readFileSync(file, 'utf8')).join('\n');
const UTILITY_NAMES = 'bg|text|border|from|to|via|fill|stroke|divide|outline|shadow|placeholder|decoration|accent|caret|ring';
const NEUTRALS = new Set(['gray', 'slate', 'zinc', 'neutral', 'stone']);

/** Every `palette-shade` pair used by the given colour utilities in src/. */
function used(utility: string, predicate: (palette: string) => boolean): string[] {
  const found = new Set<string>();
  const re = new RegExp(`\\b(?:[a-z-]+:)*-?(?:${utility})-([a-z]+)-(\\d{2,3})\\b`, 'g');
  for (const match of sources.matchAll(re)) {
    const [palette, shade] = [match[1], match[2]];
    if (typeof tailwindColors[palette] === 'object' && predicate(palette)) found.add(`${palette}-${shade}`);
  }
  return [...found].sort();
}

const usedShades = used(UTILITY_NAMES, () => true);
const usedText = (palette: string) => used('text', (p) => (NEUTRALS.has(p) ? palette === 'neutral' : palette === 'color'));
const coloredText = usedText('color');
const neutralText = usedText('neutral');

describe('appearance tokens (#421)', () => {
  it('binds the Tailwind palettes to alpha-capable channel variables', () => {
    const colors = tailwindConfig.theme.extend.colors as Record<string, Record<string, string>>;
    for (const [palette, shade] of [
      ['gray', '900'], ['slate', '800'], ['blue', '500'], ['amber', '300'], ['emerald', '400'], ['red', '200']
    ]) {
      expect(colors[palette][shade]).toBe(`rgb(var(--${palette}-${shade}-rgb) / <alpha-value>)`);
    }
    expect(colors.gray['50']).toBe('rgb(var(--gray-50-rgb) / <alpha-value>)');
    for (const palette of ['gray', 'slate']) {
      expect(Object.keys(colors[palette]).sort()).toEqual(Object.keys(tailwindColors[palette]).sort());
    }
  });

  it('keeps Dark on the literal Tailwind palette', () => {
    let channels = 0;
    for (const [name] of root) {
      if (!isChannel(name)) continue;
      channels += 1;
      const [palette, shade] = name.slice(2, -4).split(/-(?=\d+$)/);
      expect(tailwindColors[palette], name).toBeDefined();
      expect(toHex(color(name, root)), name).toBe(tailwindColors[palette][shade].slice(1));
    }
    expect(channels).toBeGreaterThanOrEqual(150);
    expect(toHex(color('--bg-app', root))).toBe(tailwindColors.gray[900].slice(1));
    expect(toHex(color('--bg-canvas', root))).toBe(tailwindColors.gray[950].slice(1));
    expect(toHex(color('--card-canvas-bg', root))).toBe('1c1e21');
    expect(toHex(color('--card-canvas-sub-fg', root))).toBe('7c8994');
    expect(resolveVar('--surface-3', root)).toMatch(/^rgb\(17 24 39 \/ 0\.95\)$/);
    expect(resolveVar('--overlay', root)).toMatch(/^rgb\(17 24 39 \/ 0\.7\)$/);
    expect(resolveVar('--accent-soft', root)).toMatch(/^rgb\(59 130 246 \/ 0\.1\)$/);
    // Tokens introduced for #421 keep the historical literals in Dark.
    expect(toHex(color('--primary-action', root))).toBe(tailwindColors.blue[600].slice(1));
    expect(toHex(color('--primary-action-hover', root))).toBe(tailwindColors.blue[500].slice(1));
    expect(toHex(color('--edge-warning', root))).toBe('fbbf24');
    expect(toHex(color('--edge-divergent', root))).toBe('f87171');
    expect(toHex(color('--focus-pulse-strong', root))).toBe('c0c0c0');
    expect(toHex(color('--focus-pulse-soft', root))).toBe('606060');
    expect(toHex(color('--field-bg-alt', root))).toBe(tailwindColors.gray[700].slice(1));
    expect(toHex(color('--running-dot', root))).toBe('34d399');
    expect(toHex(color('--edge-label-fg', root))).toBe(tailwindColors.gray[300].slice(1));
  });

  it('gives Light a value for every palette shade the UI uses and every semantic token', () => {
    expect(usedShades.length).toBeGreaterThan(40);
    expect(usedShades.filter((shade) => !light.has(`--${shade}-rgb`))).toEqual([]);

    const semantic = [...root.keys()].filter((name) => !isChannel(name) && !isInvariant(name));
    expect(semantic).toEqual(
      expect.arrayContaining([
        '--bg-app', '--bg-canvas', '--surface-1', '--surface-2', '--surface-3', '--overlay',
        '--border-subtle', '--border-default', '--border-strong', '--border-focus', '--border-danger',
        '--fg-1', '--fg-2', '--fg-3', '--fg-4', '--fg-mute', '--fg-on-accent',
        '--accent', '--accent-hover', '--accent-press', '--accent-soft', '--accent-ring',
        '--status-running-fg', '--status-running-bg', '--status-running-dot',
        '--status-stopped-fg', '--status-stopped-bg', '--status-stopped-dot',
        '--status-network-fg', '--status-network-bg', '--status-network-dot',
        '--toast-error-bg', '--toast-error-bd', '--toast-error-fg',
        '--toast-success-bg', '--toast-success-bd', '--toast-success-fg',
        '--toast-info-bg', '--toast-info-bd', '--toast-info-fg',
        '--canvas-grid', '--edge-default', '--edge-label-fg',
        '--card-canvas-bg', '--card-canvas-bg-hover', '--card-canvas-border', '--card-canvas-border-hover',
        '--card-canvas-icon-bg', '--card-canvas-icon-bg-hover', '--card-canvas-frame-header',
        '--card-canvas-name-fg', '--card-canvas-sub-fg', '--card-canvas-halo',
        '--tl-close', '--tl-min', '--tl-max', '--shadow-dialog',
        '--primary-action', '--primary-action-hover', '--edge-warning', '--edge-divergent',
        '--focus-pulse-strong', '--focus-pulse-soft', '--field-bg-alt', '--running-dot',
        '--toast-label-fg', '--fg-on-accent-soft', '--fg-on-success-soft', '--fg-danger-muted',
        '--focus-border', '--focus-ring', '--border-error', '--focus-ring-error'
      ])
    );
    expect(semantic.filter((name) => !light.has(name))).toEqual([]);
    expect(lightBlock).toMatch(/color-scheme:\s*light;/);
    expect(darkBlocks.size).toBe(0);
  });

  it('resolves the Light semantic tokens to the Light palette, not the Dark one', () => {
    expect(toHex(color('--bg-app', light))).not.toBe(toHex(color('--bg-app', root)));
    expect(luminance(color('--bg-app', light))).toBeGreaterThan(0.85);
    expect(luminance(color('--fg-1', light))).toBeLessThan(0.15);
    expect(luminance(color('--bg-canvas', light))).toBeGreaterThan(0.7);
    expect(toHex(color('--gray-900', light))).toBe(toHex(color('--gray-900-rgb', light)));
  });
});

describe('Light readability (#421)', () => {
  const textPairs: Array<[string, string, string?]> = [
    ['--fg-1', '--bg-app'],
    ['--fg-1', '--surface-1'],
    ['--fg-1', '--surface-3'],
    ['--fg-2', '--bg-app'],
    ['--fg-2', '--surface-1'],
    ['--fg-2', '--surface-3'],
    ['--fg-3', '--bg-app'],
    ['--fg-3', '--surface-1'],
    ['--fg-4', '--bg-app'],
    ['--fg-4', '--surface-1'],
    ['--fg-on-accent', '--accent'],
    ['--fg-on-accent', '--accent-hover'],
    ['--fg-on-accent', '--accent-press'],
    ['--status-running-fg', '--surface-2', '--status-running-bg'],
    ['--status-stopped-fg', '--surface-2', '--status-stopped-bg'],
    ['--status-network-fg', '--surface-2', '--status-network-bg'],
    ['--toast-error-fg', '--surface-2', '--toast-error-bg'],
    ['--toast-success-fg', '--surface-2', '--toast-success-bg'],
    ['--toast-info-fg', '--surface-2', '--toast-info-bg'],
    ['--card-canvas-name-fg', '--card-canvas-bg'],
    ['--card-canvas-name-fg', '--card-canvas-bg-hover'],
    ['--card-canvas-sub-fg', '--card-canvas-bg'],
    ['--card-canvas-sub-fg', '--card-canvas-icon-bg'],
    ['--edge-label-fg', '--bg-canvas']
  ];
  it('finds the coloured and neutral text shades in use', () => {
    expect(coloredText.length).toBeGreaterThan(8);
    expect(neutralText.length).toBeGreaterThan(8);
  });

  it.each(textPairs)('keeps %s readable on %s', (fg, bg, tint) => {
    expect(ratio(fg, bg, light, tint), `${fg} on ${bg}`).toBeGreaterThanOrEqual(4.5);
  });

  it.each(coloredText)('keeps text-%s readable on Light surfaces', (shade) => {
    expect(ratio(`--${shade}-rgb`, '--gray-950-rgb', light), `${shade} on gray-950`).toBeGreaterThanOrEqual(4.5);
    expect(ratio(`--${shade}-rgb`, '--gray-900-rgb', light), `${shade} on gray-900`).toBeGreaterThanOrEqual(4.5);
  });

  it.each(neutralText)('keeps text-%s readable on Light surfaces', (shade) => {
    expect(ratio(`--${shade}-rgb`, '--gray-950-rgb', light), `${shade} on gray-950`).toBeGreaterThanOrEqual(4.5);
    expect(ratio(`--${shade}-rgb`, '--gray-900-rgb', light), `${shade} on gray-900`).toBeGreaterThanOrEqual(4.5);
  });

  it('keeps Light controls, dots and canvas marks visible', () => {
    expect(ratio('--border-focus', '--gray-950-rgb', light)).toBeGreaterThanOrEqual(3);
    expect(ratio('--border-focus', '--gray-900-rgb', light)).toBeGreaterThanOrEqual(3);
    expect(ratio('--accent', '--bg-app', light)).toBeGreaterThanOrEqual(3);
    expect(ratio('--gray-700-rgb', '--gray-950-rgb', light), 'input border on input bg').toBeGreaterThanOrEqual(2.4);
    expect(ratio('--gray-800-rgb', '--gray-900-rgb', light), 'card border on page').toBeGreaterThanOrEqual(1.3);
    expect(ratio('--slate-700-rgb', '--slate-900-rgb', light), 'slate input border').toBeGreaterThanOrEqual(2.4);
    expect(ratio('--slate-800-rgb', '--slate-900-rgb', light), 'slate card border').toBeGreaterThanOrEqual(1.3);
    for (const dot of ['--emerald-400-rgb', '--amber-300-rgb', '--gray-500-rgb', '--red-400-rgb']) {
      expect(ratio(dot, '--card-canvas-bg', light), `${dot} dot on card`).toBeGreaterThanOrEqual(3);
    }
    expect(ratio('--card-canvas-halo', '--bg-canvas', light), 'selection halo').toBeGreaterThanOrEqual(3);
    expect(ratio('--status-running-dot', '--card-canvas-bg', light)).toBeGreaterThanOrEqual(3);
    expect(ratio('--status-network-dot', '--card-canvas-bg', light)).toBeGreaterThanOrEqual(3);
    expect(ratio('--status-stopped-dot', '--card-canvas-bg', light)).toBeGreaterThanOrEqual(3);
    expect(ratio('--edge-default', '--bg-canvas', light), 'edges').toBeGreaterThanOrEqual(3);
    expect(ratio('--edge-warning', '--bg-canvas', light), 'pending edge').toBeGreaterThanOrEqual(3);
    expect(ratio('--edge-divergent', '--bg-canvas', light), 'divergent edge').toBeGreaterThanOrEqual(3);
    expect(ratio('--focus-pulse-strong', '--bg-canvas', light), 'pulse outline').toBeGreaterThanOrEqual(3);
    expect(ratio('--field-bg-alt', '--gray-600-rgb', light), 'login field vs its border').toBeGreaterThanOrEqual(3);
    expect(ratio('--canvas-grid', '--bg-canvas', light), 'grid').toBeGreaterThanOrEqual(1.15);
  });

  it('does not regress the Dark pairs it mirrors', () => {
    const darkTextPairs: Array<[string, string, string?]> = [
      ['--fg-1', '--bg-app'],
      ['--fg-2', '--bg-app'],
      ['--fg-3', '--bg-app'],
      ['--status-running-fg', '--surface-2', '--status-running-bg'],
      ['--card-canvas-sub-fg', '--card-canvas-bg'],
      ['--edge-label-fg', '--bg-canvas']
    ];
    for (const [fg, bg, tint] of darkTextPairs) {
      expect(ratio(fg, bg, new Map(), tint), `${fg} on ${bg} (dark)`).toBeGreaterThanOrEqual(4.5);
    }
  });
});

describe('selected control labels on soft accent (#421)', () => {
  const lab = readFileSync(join(frontend, 'src/routes/labs/[...id]/+page.svelte'), 'utf8');
  const recordings = readFileSync(join(frontend, 'src/lib/components/canvas/RecordingsPanel.svelte'), 'utf8');

  it('uses --fg-on-accent-soft for the selected console-mode buttons, active console tab and pressed recordings control', () => {
    expect(lab).toContain("consoleMode === 'tabbed' ? 'bg-blue-500/20 text-[color:var(--fg-on-accent-soft)]'");
    expect(lab).toContain("consoleMode === 'floating' ? 'bg-blue-500/20 text-[color:var(--fg-on-accent-soft)]'");
    expect(lab).toContain("tab.id === consoleWorkspace.activeTabId ? 'border-blue-500 bg-blue-500/10 text-[color:var(--fg-on-accent-soft)]'");
    expect(lab).not.toMatch(/consoleMode === '(tabbed|floating)' \? 'bg-blue-500\/20 text-white'/);
    expect(recordings).toContain('aria-pressed:bg-blue-500/15 aria-pressed:text-[color:var(--fg-on-accent-soft)]');
    expect(recordings).not.toContain('aria-pressed:text-white');
  });

  it('keeps Dark white and makes the Light labels readable on the accent wash', () => {
    expect(toHex(color('--fg-on-accent-soft', root))).toBe('ffffff');
    for (const [surface, alpha] of [['--gray-900-rgb', 0.2], ['--gray-950-rgb', 0.15], ['--gray-900-rgb', 0.1]] as const) {
      for (const theme of [root, light]) {
        const accent = { ...color('--blue-500-rgb', theme), a: alpha };
        const back = over(accent, color(surface, theme));
        const fg = over(color('--fg-on-accent-soft', theme), back);
        expect(contrast(fg, back), `${surface} @${alpha} (${theme === light ? 'light' : 'dark'})`).toBeGreaterThanOrEqual(4.5);
      }
    }
  });
});

describe('theme boot script (#421)', () => {
  it('applies a persisted Light choice before the first paint', () => {
    const html = readFileSync(join(frontend, 'src/app.html'), 'utf8');
    expect(html.indexOf("localStorage.getItem('nova-ve.appearance')")).toBeGreaterThan(html.indexOf('<head>'));
    expect(html.indexOf('data-theme')).toBeLessThan(html.indexOf('%sveltekit.head%'));
    expect(html).toMatch(/appearance === 'light'/);
  });
});
