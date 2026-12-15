/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

import { writable } from 'svelte/store';
import { browser } from '$app/environment';

// External console launch (#269). When 'on', console actions emit OS protocol
// links (telnet://, vnc://, rdp://, ssh://) for the node's console instead of
// opening the in-browser console workspace; http/https always open in a new tab.
// The choice persists per browser profile.
export type ExternalConsoleMode = 'on' | 'off';

const STORAGE_KEY = 'nova-ve.external-console';
const DEFAULT_MODE: ExternalConsoleMode = 'off';

function readStoredMode(): ExternalConsoleMode {
  if (!browser) return DEFAULT_MODE;
  try {
    return window.localStorage.getItem(STORAGE_KEY) === 'on' ? 'on' : DEFAULT_MODE;
  } catch {
    return DEFAULT_MODE;
  }
}

function persistMode(mode: ExternalConsoleMode) {
  if (!browser) return;
  try {
    window.localStorage.setItem(STORAGE_KEY, mode);
  } catch {
    /* storage unavailable — the toggle still works for this session */
  }
}

function createExternalConsoleStore() {
  const { subscribe, update } = writable<ExternalConsoleMode>(readStoredMode());

  return {
    subscribe,
    setMode(mode: ExternalConsoleMode) {
      update(() => mode);
      persistMode(mode);
    },
    toggle(): ExternalConsoleMode {
      let next: ExternalConsoleMode = 'off';
      update((mode) => {
        next = mode === 'on' ? 'off' : 'on';
        return next;
      });
      persistMode(next);
      return next;
    }
  };
}

export const externalConsoleStore = createExternalConsoleStore();

export function buildExternalConsoleUrl(info: { scheme: string; host: string; port: number }): string {
  // host:port only — credentials are never embedded in external links.
  return `${info.scheme}://${info.host}:${info.port}`;
}

export function preopenExternalBrowserTab(): Window | null {
  if (typeof window === 'undefined') return null;
  const popup = window.open('about:blank', '_blank');
  if (popup) {
    // Detach opener synchronously while keeping the handle so async resolution
    // can navigate or close the tab without losing transient user activation.
    popup.opener = null;
    // The node's web server should not learn the address of the page that opened it.
    const referrer = popup.document.createElement('meta');
    referrer.name = 'referrer';
    referrer.content = 'no-referrer';
    popup.document.head.appendChild(referrer);
  }
  return popup;
}

export function navigateExternalBrowserTab(tab: Window, url: string): boolean {
  if (tab.closed) return false;
  tab.opener = null;
  tab.location.replace(url);
  return true;
}

export function openExternalBrowserUrl(url: string, pendingTab?: Window | null): boolean {
  if (pendingTab !== undefined) {
    return pendingTab ? navigateExternalBrowserTab(pendingTab, url) : false;
  }
  if (typeof window === 'undefined') return false;
  window.open(url, '_blank', 'noopener,noreferrer');
  return true;
}
