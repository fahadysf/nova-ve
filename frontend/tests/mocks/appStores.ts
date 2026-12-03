// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

// Test double for SvelteKit's $app/stores under vitest: a readable page
// store defaulting to "/" that tests can retarget per-suite.
import { readable } from 'svelte/store';

export interface MockPage {
  url: { pathname: string; search: string; origin: string };
  params: Record<string, string>;
  route: { id: string | null };
}

let currentPathname = '/';
let currentParams: Record<string, string> = {};

// Mounted pages follow a change made after they rendered (a lab change).
const subscribers = new Set<(value: MockPage) => void>();

export function setPagePathname(pathname: string): void {
  currentPathname = pathname;
  subscribers.forEach((set) => set(makePage()));
}

export function setPageParams(params: Record<string, string>): void {
  currentParams = params;
  subscribers.forEach((set) => set(makePage()));
}

function makePage(): MockPage {
  return {
    url: { pathname: currentPathname, search: '', origin: 'http://test.local' },
    params: currentParams,
    route: { id: null },
  };
}

export const page = readable(makePage(), (set) => {
  set(makePage());
  subscribers.add(set);
  return () => subscribers.delete(set);
});
export const navigating = readable(null);
export const updated = readable({ subscribe: () => () => {} });
