// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { NodeData } from '$lib/types';

/** Whether a console is a web page, which opens at its own address instead of in the console workspace. */
export function isWebConsole(
  node: Pick<NodeData, 'console' | 'secondConsole'>,
  mode: 'primary' | 'second'
): boolean {
  const console = (mode === 'second' ? node.secondConsole : node.console) ?? '';
  return console === 'http' || console === 'https';
}
