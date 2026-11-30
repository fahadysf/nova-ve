// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { ComponentType } from 'svelte';
import { AppWindow, Globe, Monitor, SquareTerminal, Terminal } from 'lucide-svelte';

const CONSOLE_ICON_MAP: Record<string, ComponentType> = {
  telnet: Terminal,
  serial: Terminal,
  ssh: SquareTerminal,
  vnc: Monitor,
  rdp: AppWindow,
  http: Globe,
  https: Globe,
};

const CONSOLE_LABEL_MAP: Record<string, string> = {
  telnet: 'telnet',
  serial: 'telnet',
  ssh: 'ssh',
  vnc: 'vnc',
  rdp: 'rdp',
  http: 'http',
  https: 'https',
};

export function consoleIconFor(mode?: string | null): ComponentType {
  const normalized = String(mode ?? 'telnet').trim().toLowerCase();
  return CONSOLE_ICON_MAP[normalized] ?? Terminal;
}

export function consoleLabelFor(mode?: string | null): string {
  const normalized = String(mode ?? 'telnet').trim().toLowerCase();
  return CONSOLE_LABEL_MAP[normalized] ?? (normalized || 'telnet');
}
