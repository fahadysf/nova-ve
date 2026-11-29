/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Fixture scene for the Appearance preview (#421). The three templates are
 * the canonical one-per-type fixtures; names follow the lab naming style.
 */
export interface PreviewNodeFixture {
  /** Node type, e.g. ``docker`` — also the preview-card test id suffix. */
  type: string;
  /** ``${type}:${template}`` key the theme resolves an icon for. */
  templateKey: string;
  name: string;
  sub: string;
  running: boolean;
}

export const PREVIEW_NODES: readonly PreviewNodeFixture[] = [
  { type: 'docker', templateKey: 'docker:alpine', name: 'alpine-1', sub: '1 NIC · telnet', running: true },
  { type: 'iol', templateKey: 'iol:iol', name: 'core-rtr-01', sub: '4 NICs · telnet', running: false },
  { type: 'qemu', templateKey: 'qemu:vyos', name: 'edge-fw-01', sub: '2 NICs · vnc', running: true }
];
