// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0
// @vitest-environment node

/**
 * Production compile guard (#463).
 *
 * The production bundler deletes a call whose result is unused when it is
 * annotated as side-effect free. A TypeScript preprocessor annotates
 * constructions such as `new Set()` that way; Svelte then moves `$:`
 * statements and can leave the annotation on whatever followed them. That is
 * how `TemplateDialog` lost its `onMount` — and with it the snippet list — in
 * every built app, while component tests (which never tree-shake) passed.
 *
 * So every component is compiled with the project's own preprocessor, and the
 * annotation may only ever sit on a construction.
 */

import { readdirSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { compile, preprocess } from 'svelte/compiler';
import { describe, expect, it } from 'vitest';
import config from '../svelte.config.js';

const SOURCES = path.resolve(process.cwd(), 'src');
const MISPLACED_ANNOTATION = /\/\*\s*[@#]__PURE__\s*\*\/(?!\s*\(?\s*new\b)\s*([^\n]{0,60})/g;

describe('production compile', () => {
  it('never marks anything but a construction as side-effect free', async () => {
    const components = readdirSync(SOURCES, { recursive: true, encoding: 'utf8' })
      .filter((name) => name.endsWith('.svelte'));
    expect(components.length).toBeGreaterThan(0);

    const offenders: string[] = [];
    for (const name of components) {
      const filename = path.join(SOURCES, name);
      const { code } = await preprocess(readFileSync(filename, 'utf8'), config.preprocess ?? [], { filename });
      const { js } = compile(code, { filename, generate: 'client', dev: false });
      for (const match of js.code.matchAll(MISPLACED_ANNOTATION)) offenders.push(`${name}: ${match[1]}`);
    }

    expect(offenders).toEqual([]);
  }, 120_000);
});
