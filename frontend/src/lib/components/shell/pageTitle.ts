// SPDX-License-Identifier: Apache-2.0

/**
 * Document titles (#774): every route names itself in the browser tab, and
 * SvelteKit's route announcer reads that name to screen readers after each
 * navigation instead of "untitled page".
 *
 * The root layout renders `titleForPath()`; the lab editor sets its own title
 * from the lab name with `labEditorTitle()`.
 */
import { NAV_SECTIONS, type NavItem } from './nav';

export const APP_TITLE = 'nova-ve';

/** Routes that are not in the left navigation. */
const EXTRA_PAGE_NAMES: Readonly<Record<string, string>> = {
  '/login': 'Sign in',
  '/profile': 'Profile',
  '/admin/docker-images': 'Docker Images',
};

/** `<page> · nova-ve`, or just `nova-ve` when there is no page name. */
export function formatTitle(pageName?: string | null): string {
  const name = pageName?.trim();
  return name ? `${name} · ${APP_TITLE}` : APP_TITLE;
}

/** The lab editor (`/labs/<lab path>`) names itself after the open lab. */
export function isLabEditorPath(pathname: string): boolean {
  return pathname.startsWith('/labs/') && pathname.length > '/labs/'.length;
}

/**
 * Title for a route, or `null` for the lab editor, which renders its own.
 * Nav pages use their nav label; the longest matching nav href wins, so a
 * nested route keeps its section's name.
 */
export function titleForPath(pathname: string): string | null {
  if (isLabEditorPath(pathname)) return null;
  const path = pathname.replace(/\/+$/, '') || '/';
  const extra = EXTRA_PAGE_NAMES[path];
  if (extra) return formatTitle(extra);

  let best: NavItem | null = null;
  for (const section of NAV_SECTIONS) {
    for (const item of section.items) {
      const matches = path === item.href || path.startsWith(`${item.href}/`);
      if (matches && (!best || item.href.length > best.href.length)) best = item;
    }
  }
  return formatTitle(best?.label ?? null);
}

/**
 * A readable stand-in for a lab's name from its (already decoded) route path
 * (`folder/Core OSPF.json` → `Core OSPF`), used until the lab's name loads.
 */
export function labNameFromPath(labPath?: string | null): string {
  const last = (labPath ?? '').split('/').filter(Boolean).pop() ?? '';
  return last.replace(/\.json$/i, '').trim();
}

/**
 * Title for the lab editor: the lab's name once loaded, before that a name
 * from the lab's path, so the route announcer (which reads the title once,
 * right after navigation) names the lab rather than a generic "Lab".
 */
export function labEditorTitle(labName?: string | null, labPath?: string | null): string {
  return formatTitle(labName?.trim() || labNameFromPath(labPath) || 'Lab');
}
