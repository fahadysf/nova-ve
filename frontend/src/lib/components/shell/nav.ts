// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

/**
 * Left-navigation model for the app shell (#260).
 */
import {
  Activity,
  Boxes,
  FlaskConical,
  Gauge,
  HardDrive,
  ScrollText,
  Server,
  Settings,
  Shapes,
  SquareTerminal,
  Users,
} from 'lucide-svelte';

/**
 * Narrow-viewport drawer breakpoint (#775). Must equal Tailwind's `md`
 * screen, which the shell's `md:*` classes use; tests/shell/pageTitle.test.ts
 * checks the two against the resolved Tailwind config.
 */
export const DESKTOP_MIN_WIDTH_PX = 768;

/** Icon constructor type (mirrors the `as const` map pattern in CustomNode). */
export type NavIcon = typeof FlaskConical;

export interface NavItem {
  label: string;
  href: string;
  icon: NavIcon;
}

export interface NavSection {
  title: string | null;
  adminOnly: boolean;
  items: NavItem[];
}

export const NAV_SECTIONS: readonly NavSection[] = [
  {
    // Labs grouping (#260): the browser plus lab-instance management sit
    // under their own superheading instead of an un-sectioned first entry.
    title: 'Labs',
    adminOnly: false,
    items: [
      { label: 'Labs', href: '/labs', icon: FlaskConical },
      { label: 'Lab Management', href: '/manage/labs', icon: Activity },
    ],
  },
  {
    title: 'Management',
    adminOnly: true,
    items: [
      { label: 'Users', href: '/manage/users', icon: Users },
      { label: 'Running Nodes', href: '/manage/nodes', icon: Boxes },
    ],
  },
  {
    title: 'Library',
    adminOnly: true,
    items: [
      { label: 'Images & Templates', href: '/library/images', icon: HardDrive },
      // Shared icon library (#422): uploaded PNG/SVG assets templates pick from.
      { label: 'Icons', href: '/library/icons', icon: Shapes },
      // Console snippet definitions (#429): the YAML snippets for built-in consoles.
      { label: 'Snippets', href: '/library/snippets', icon: SquareTerminal },
    ],
  },
  {
    title: 'System',
    adminOnly: true,
    items: [
      // #436 — multi-host cluster administration (enrollment, maintenance).
      { label: 'Cluster', href: '/system/cluster', icon: Server },
      { label: 'Status', href: '/system/status', icon: Gauge },
      { label: 'Logs', href: '/system/logs', icon: ScrollText },
      { label: 'Settings', href: '/system/settings', icon: Settings },
    ],
  },
];

/**
 * Active-link test: an item is active when the pathname equals its href or
 * lives underneath it (editor-deep routes keep the Labs entry lit).
 */
export function isNavActive(pathname: string, href: string): boolean {
  if (href === '/labs') {
    return pathname === '/labs' || pathname.startsWith('/labs/');
  }
  return pathname === href || pathname.startsWith(`${href}/`);
}
