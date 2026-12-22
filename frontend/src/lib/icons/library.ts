/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

import { contrastRatio } from '$lib/services/themeAccent';
import { VENDOR_MARKS, type VendorMarkId } from './vendorMarks';

/*
 * Built-in node icon library (#431).
 *
 * Every icon is trusted, bundled SVG rendered inline, so the theme's CSS
 * variables reach the artwork. The artwork never names a color: shapes carry
 * one of a few role classes and app.css maps the roles to the
 * ``--node-icon-*`` tokens, which follow the active palette and accent.
 *
 *   nvi-p        primary fill (the device body / vendor mark)
 *   nvi-s        secondary fill (details, OS badge)
 *   nvi-on       fill that contrasts with both (cut-outs, badge text)
 *   nvi-on-line  stroke in the contrasting color (arrows, seams)
 *   nvi-s-line   stroke in the secondary color
 *   nvi-edge     contrasting outline that separates stacked shapes
 *
 * Gradient style gives the primary and secondary shapes an inline fill that
 * points at per-instance gradients (inline style outranks the role class);
 * brand colors swap the tokens for the vendor's own color.
 *
 * Artwork rule: shapes with a fill role carry no ``style`` attribute of
 * their own, so the gradient fill can be added without merging styles.
 */

export type LibraryIconCategory = 'vendor' | 'generic';

export interface LibraryIcon {
  readonly id: string;
  readonly label: string;
  readonly category: LibraryIconCategory;
  /** Trademark owner credited for the mark, for vendor icons. */
  readonly vendor?: string;
  /** OS or product badge under the mark. */
  readonly badge?: string;
  /** Artwork markup on a 24x24 grid, using the role classes above. */
  readonly art: string;
  /** Area of the grid the artwork covers; vendor marks are fitted by it. */
  readonly box?: readonly [number, number, number, number];
  /** Vendor brand color (``#rrggbb``) for the brand-colors option. */
  readonly brand?: string;
}

// ------------------------------------------------------------------ artwork

const GENERIC_ART = {
  router:
    '<circle class="nvi-p" cx="12" cy="12" r="10"/>' +
    '<path class="nvi-on-line" d="M6.5 6.5 10 10M10 7.2V10H7.2M17.5 17.5 14 14M14 16.8V14h2.8M10 14l-3.5 3.5M6.5 14.7v2.8h2.8M14 10l3.5-3.5M14.7 6.5h2.8v2.8"/>',
  switch:
    '<rect class="nvi-p" x="2" y="4" width="20" height="16" rx="3"/>' +
    '<path class="nvi-on-line" d="M5 9h11M13.5 6.5 16 9l-2.5 2.5M19 15H8M10.5 12.5 8 15l2.5 2.5"/>',
  firewall:
    '<rect class="nvi-p" x="2" y="4" width="20" height="16" rx="2"/>' +
    '<path class="nvi-on-line" style="stroke-width:1.4" d="M2.5 9.33h19M2.5 14.67h19M8 4.5v4.83M16 4.5v4.83M12 9.33v5.34M8 14.67v4.83M16 14.67v4.83"/>',
  server:
    '<rect class="nvi-p" x="3" y="3" width="18" height="8" rx="2"/>' +
    '<rect class="nvi-p" x="3" y="13" width="18" height="8" rx="2"/>' +
    '<circle class="nvi-s" cx="7" cy="7" r="1.3"/><circle class="nvi-s" cx="7" cy="17" r="1.3"/>' +
    '<path class="nvi-on-line" d="M11 7h6M11 17h6"/>',
  desktop:
    '<rect class="nvi-p" x="2" y="3" width="20" height="14" rx="2"/>' +
    '<rect class="nvi-on" x="4" y="5" width="16" height="10" rx="1"/>' +
    '<path class="nvi-s" d="M10 17h4v2h3v2H7v-2h3z"/>',
  browser:
    '<rect class="nvi-p" x="2" y="3" width="20" height="18" rx="2.5"/>' +
    '<rect class="nvi-on" x="4" y="8" width="16" height="11" rx="1"/>' +
    '<circle class="nvi-s" cx="5.5" cy="5.5" r="1"/><circle class="nvi-s" cx="8.5" cy="5.5" r="1"/>' +
    '<path class="nvi-s-line" d="M8 13.5a4 4 0 1 0 8 0 4 4 0 1 0-8 0M8 13.5h8"/>',
  'load-balancer':
    '<rect class="nvi-p" x="2" y="4" width="20" height="16" rx="3"/>' +
    '<path class="nvi-on-line" d="M5.5 12H9l6-4.5M9 12h6M9 12l6 4.5"/>' +
    '<circle class="nvi-s" cx="16.5" cy="7.5" r="1.6"/><circle class="nvi-s" cx="16.5" cy="12" r="1.6"/><circle class="nvi-s" cx="16.5" cy="16.5" r="1.6"/>',
  wireless:
    '<path class="nvi-s-line" style="stroke-width:2" d="M4.5 8.2a10.6 10.6 0 0 1 15 0M7.8 11.4a6 6 0 0 1 8.4 0"/>' +
    '<circle class="nvi-s" cx="12" cy="13.3" r="1.3"/>' +
    '<rect class="nvi-p" x="3" y="15.5" width="18" height="6" rx="3"/>' +
    '<circle class="nvi-on" cx="7" cy="18.5" r="1"/>',
  hypervisor:
    '<path class="nvi-s nvi-edge" d="M12 11.5 21 16 12 20.5 3 16z"/>' +
    '<path class="nvi-s nvi-edge" d="M12 7.5 21 12 12 16.5 3 12z"/>' +
    '<path class="nvi-p nvi-edge" d="M12 3.5 21 8 12 12.5 3 8z"/>',
  container:
    '<path class="nvi-s" d="M3.5 8.2 11.3 12.4v9.3l-7.8-4.2z"/>' +
    '<path class="nvi-p" opacity=".72" d="M20.5 8.2 12.7 12.4v9.3l7.8-4.2z"/>' +
    '<path class="nvi-p" d="M12 2.5 20.5 7 12 11.5 3.5 7z"/>',
  management:
    '<rect class="nvi-p" x="2" y="3" width="20" height="18" rx="2.5"/>' +
    '<path class="nvi-on" d="M5.5 17.5H8v-5H5.5zM10.75 17.5h2.5v-9h-2.5zM16 17.5h2.5v-7H16z"/>' +
    '<circle class="nvi-s" cx="5.5" cy="6" r="1"/>',
  cloud:
    '<path class="nvi-p" d="M7 19.5a5 5 0 0 1-.5-9.98 6.5 6.5 0 0 1 12.3-.94A5.2 5.2 0 0 1 17.8 19.5z"/>',
  'sd-wan':
    '<path class="nvi-p" d="M7 19.5a5 5 0 0 1-.5-9.98 6.5 6.5 0 0 1 12.3-.94A5.2 5.2 0 0 1 17.8 19.5z"/>' +
    '<path class="nvi-on-line" d="M7.5 14.5h8.5M13.5 12l2.5 2.5-2.5 2.5"/>'
} as const;

type GenericArt = keyof typeof GENERIC_ART;

/*
 * Original geometric monograms for vendors without a mark in the Simple
 * Icons set. They are not the vendors' logos; the OS badge and label carry
 * the identification.
 */
const MONOGRAM_ART = {
  arista: '<path class="nvi-p" d="M12 2.5 22 21.5h-4.6L12 11.2 6.6 21.5H2zM9.4 15.5h5.2l1.5 2.8H7.9z"/>',
  vyos: '<path class="nvi-p" d="M2.5 4h4.6L12 14.8 16.9 4h4.6l-7.6 16h-3.8z"/>'
} as const;

function markArt(id: VendorMarkId): string {
  return `<path class="nvi-p" d="${VENDOR_MARKS[id].d}"/>`;
}

function vendor(
  id: string,
  label: string,
  mark: VendorMarkId,
  badge?: string
): LibraryIcon {
  return {
    id,
    label,
    category: 'vendor',
    vendor: VENDOR_MARKS[mark].owner,
    badge,
    art: markArt(mark),
    box: VENDOR_MARKS[mark].box,
    brand: VENDOR_MARKS[mark].brand
  };
}

function generic(id: string, label: string, art: GenericArt, badge?: string): LibraryIcon {
  return { id, label, category: 'generic', badge, art: GENERIC_ART[art] };
}

// --------------------------------------------------------------- the library

const ICONS: readonly LibraryIcon[] = [
  // Cisco
  vendor('cisco-ios', 'Cisco IOS', 'cisco', 'IOS'),
  vendor('cisco-iol', 'Cisco IOL', 'cisco', 'IOL'),
  vendor('cisco-iosl2', 'Cisco IOS L2', 'cisco', 'IOS L2'),
  vendor('cisco-iosxe', 'Cisco IOS XE', 'cisco', 'IOS-XE'),
  vendor('cisco-iosxr', 'Cisco IOS XR', 'cisco', 'IOS-XR'),
  vendor('cisco-nxos', 'Cisco NX-OS', 'cisco', 'NX-OS'),
  vendor('cisco-asa', 'Cisco ASA', 'cisco', 'ASA'),
  vendor('cisco-ftd', 'Cisco Firepower Threat Defense', 'cisco', 'FTD'),
  vendor('cisco-fmc', 'Cisco Firepower Management Center', 'cisco', 'FMC'),
  vendor('cisco-ise', 'Cisco ISE', 'cisco', 'ISE'),
  vendor('cisco-wlc', 'Cisco Wireless Controller', 'cisco', 'WLC'),
  vendor('cisco-sdwan', 'Cisco SD-WAN', 'cisco', 'SD-WAN'),
  // Arista
  {
    id: 'arista-eos',
    label: 'Arista vEOS',
    category: 'vendor',
    vendor: 'Arista Networks',
    badge: 'vEOS',
    art: MONOGRAM_ART.arista,
    brand: '#2B5CAB'
  },
  {
    id: 'arista-cvp',
    label: 'Arista CloudVision',
    category: 'vendor',
    vendor: 'Arista Networks',
    badge: 'CVP',
    art: MONOGRAM_ART.arista,
    brand: '#2B5CAB'
  },
  // Fortinet
  vendor('fortinet-fortigate', 'Fortinet FortiGate', 'fortinet', 'FGT'),
  vendor('fortinet-fortiadc', 'Fortinet FortiADC', 'fortinet', 'FAD'),
  vendor('fortinet-fortianalyzer', 'Fortinet FortiAnalyzer', 'fortinet', 'FAZ'),
  vendor('fortinet-fortimanager', 'Fortinet FortiManager', 'fortinet', 'FMG'),
  vendor('fortinet-fortiweb', 'Fortinet FortiWeb', 'fortinet', 'FWB'),
  // Palo Alto Networks
  vendor('paloalto-panos', 'Palo Alto Networks PAN-OS', 'paloaltonetworks', 'PAN-OS'),
  vendor('paloalto-panorama', 'Palo Alto Networks Panorama', 'paloaltonetworks', 'PANO'),
  // Juniper
  vendor('juniper-mx', 'Juniper MX', 'junipernetworks', 'MX'),
  vendor('juniper-srx', 'Juniper SRX', 'junipernetworks', 'SRX'),
  vendor('juniper-qfx', 'Juniper QFX', 'junipernetworks', 'QFX'),
  vendor('juniper-ex', 'Juniper EX', 'junipernetworks', 'EX'),
  vendor('juniper-vrr', 'Juniper vRR', 'junipernetworks', 'vRR'),
  vendor('juniper-junos', 'Juniper Junos', 'junipernetworks', 'JUNOS'),
  vendor('juniper-ssr', 'Juniper Session Smart Router', 'junipernetworks', 'SSR'),
  // VyOS
  {
    id: 'vyos',
    label: 'VyOS',
    category: 'vendor',
    vendor: 'VyOS Inc.',
    badge: 'VyOS',
    art: MONOGRAM_ART.vyos,
    brand: '#1A9AD7'
  },
  // Other vendors
  vendor('f5-bigip', 'F5 BIG-IP', 'f5', 'BIG-IP'),
  vendor('mikrotik-chr', 'MikroTik RouterOS', 'mikrotik', 'CHR'),
  vendor('huawei-vrp', 'Huawei VRP', 'huawei', 'VRP'),
  vendor('huawei-usg', 'Huawei USG', 'huawei', 'USG'),
  vendor('dell-os10', 'Dell SmartFabric OS10', 'dell', 'OS10'),
  vendor('nvidia-cumulus', 'NVIDIA Cumulus Linux', 'nvidia', 'CL'),
  vendor('sonicwall', 'SonicWall', 'sonicwall', 'NSv'),
  vendor('vmware-esxi', 'VMware ESXi', 'vmware', 'ESXi'),
  vendor('vmware-vcenter', 'VMware vCenter', 'vmware', 'vCenter'),
  vendor('vmware-sdwan', 'VMware SD-WAN', 'vmware', 'SD-WAN'),
  vendor('pfsense', 'pfSense', 'pfsense'),
  vendor('opnsense', 'OPNsense', 'opnsense'),
  vendor('openwrt', 'OpenWrt', 'openwrt'),
  vendor('proxmox', 'Proxmox VE', 'proxmox'),
  vendor('docker', 'Docker', 'docker'),
  vendor('linux', 'Linux', 'linux'),
  vendor('kali-linux', 'Kali Linux', 'kalilinux'),
  vendor('freebsd', 'FreeBSD', 'freebsd'),
  // Generic devices
  generic('generic-router', 'Router', 'router'),
  generic('generic-switch', 'Switch', 'switch'),
  generic('generic-firewall', 'Firewall', 'firewall'),
  generic('generic-server', 'Server', 'server'),
  generic('generic-desktop', 'Desktop', 'desktop'),
  generic('generic-browser', 'Browser', 'browser'),
  generic('generic-load-balancer', 'Load balancer', 'load-balancer'),
  generic('generic-wireless', 'Wireless controller', 'wireless'),
  generic('generic-hypervisor', 'Hypervisor', 'hypervisor'),
  generic('generic-container', 'Container', 'container'),
  generic('generic-management', 'Management', 'management'),
  generic('generic-cloud', 'Cloud', 'cloud'),
  generic('generic-sdwan', 'SD-WAN', 'sd-wan'),
  generic('generic-windows', 'Windows desktop', 'desktop', 'WIN'),
  generic('generic-windows-server', 'Windows server', 'server', 'WIN')
];

export const LIBRARY_ICONS: Readonly<Record<string, LibraryIcon>> = Object.freeze(
  Object.fromEntries(ICONS.map((icon) => [icon.id, icon]))
);

export const LIBRARY_ICON_IDS: readonly string[] = ICONS.map((icon) => icon.id);

export function isLibraryIconId(value: string): boolean {
  return Object.prototype.hasOwnProperty.call(LIBRARY_ICONS, value);
}

/** Vendors credited for the marks in the library, in display order. */
export const LIBRARY_TRADEMARK_OWNERS: readonly string[] = [
  ...new Set(ICONS.flatMap((icon) => (icon.vendor ? [icon.vendor] : [])))
];

export const LIBRARY_TRADEMARK_NOTICE =
  'Cisco, IOS, IOS XE, IOS XR, NX-OS, Arista, EOS, CloudVision, Fortinet, FortiGate, Palo Alto Networks, ' +
  'PAN-OS, Panorama, Juniper Networks, Junos, VyOS, and the other product names and logos shown are ' +
  'trademarks or registered trademarks of their respective owners. They identify the node images each ' +
  'icon is meant for; their use does not imply endorsement by, or affiliation with, those owners.';

// ------------------------------------------------------- default mapping

/**
 * Library icon for every bundled template, keyed ``${type}:${template}``.
 * Templates not listed (user templates, new images) fall back to their
 * ``icon_type`` and then to their node type.
 */
export const TEMPLATE_LIBRARY_ICONS: Readonly<Record<string, string>> = {
  'docker:browser': 'generic-browser',
  'docker:desktop': 'generic-desktop',
  'docker:docker': 'docker',
  'docker:mgmt-server': 'generic-management',
  'dynamips:c7200': 'cisco-ios',
  'iol:iol': 'cisco-iol',
  'qemu:128T': 'juniper-ssr',
  'qemu:aruba': 'generic-wireless',
  'qemu:arubacx': 'generic-switch',
  'qemu:asav': 'cisco-asa',
  'qemu:bigip': 'f5-bigip',
  'qemu:c8000v': 'cisco-iosxe',
  // Keys that saved nodes carry and that the catalog resolves to `c8000v`.
  'qemu:catalyst8000v': 'cisco-iosxe',
  'qemu:c9800cl': 'cisco-wlc',
  'qemu:cat9kv': 'cisco-iosxe',
  'qemu:clearpass': 'generic-management',
  'qemu:cpsg': 'generic-firewall',
  'qemu:csr': 'cisco-iosxe',
  'qemu:csr1000v': 'cisco-iosxe',
  'qemu:csr1000vng': 'cisco-iosxe',
  'qemu:csr8000v': 'cisco-iosxe',
  'qemu:cumulus': 'nvidia-cumulus',
  'qemu:cvp': 'arista-cvp',
  'qemu:dellos10': 'dell-os10',
  'qemu:dockerserver': 'docker',
  'qemu:esxi': 'vmware-esxi',
  'qemu:extremexos': 'generic-switch',
  'qemu:firepower': 'cisco-ftd',
  'qemu:firepower6': 'cisco-ftd',
  'qemu:fmc7': 'cisco-fmc',
  'qemu:fortiadc': 'fortinet-fortiadc',
  'qemu:fortianalyzer': 'fortinet-fortianalyzer',
  'qemu:fortimanager': 'fortinet-fortimanager',
  'qemu:fortinet': 'fortinet-fortigate',
  'qemu:fortiweb': 'fortinet-fortiweb',
  'qemu:freebsd': 'freebsd',
  'qemu:ftd7': 'cisco-ftd',
  'qemu:huaweiar1k': 'huawei-vrp',
  'qemu:huaweice6800': 'huawei-vrp',
  'qemu:huaweine40': 'huawei-vrp',
  'qemu:huaweiusg6kv': 'huawei-usg',
  'qemu:ise': 'cisco-ise',
  'qemu:isrv': 'cisco-iosxe',
  'qemu:junipervrr': 'juniper-vrr',
  'qemu:kali': 'kali-linux',
  'qemu:linux': 'linux',
  'qemu:mikrotik': 'mikrotik-chr',
  'qemu:nxosv9k': 'cisco-nxos',
  'qemu:olive': 'juniper-junos',
  'qemu:openwrt': 'openwrt',
  'qemu:opnsense': 'opnsense',
  'qemu:paloalto': 'paloalto-panos',
  'qemu:panorama': 'paloalto-panorama',
  'qemu:pfsense': 'pfsense',
  'qemu:proxmox': 'proxmox',
  'qemu:sonicwall': 'sonicwall',
  'qemu:sophosutm': 'generic-firewall',
  'qemu:sophosxg': 'generic-firewall',
  'qemu:titanium': 'cisco-nxos',
  'qemu:vcenter': 'vmware-vcenter',
  'qemu:veloedge': 'vmware-sdwan',
  'qemu:velogw': 'vmware-sdwan',
  'qemu:veloorch': 'vmware-sdwan',
  'qemu:veos': 'arista-eos',
  'qemu:vios': 'cisco-ios',
  'qemu:viosl2': 'cisco-iosl2',
  'qemu:vjunosswitch': 'juniper-ex',
  'qemu:vmx': 'juniper-mx',
  'qemu:vmxvcp': 'juniper-mx',
  'qemu:vmxvfp': 'juniper-mx',
  'qemu:vqfxpfe': 'juniper-qfx',
  'qemu:vqfxre': 'juniper-qfx',
  'qemu:vsrx': 'juniper-srx',
  'qemu:vsrx30': 'juniper-srx',
  'qemu:vsrxng': 'juniper-srx',
  'qemu:vtbond': 'cisco-sdwan',
  'qemu:vtedge': 'cisco-sdwan',
  'qemu:vtmgmt': 'cisco-sdwan',
  'qemu:vtsmart': 'cisco-sdwan',
  'qemu:vwlc': 'cisco-wlc',
  'qemu:vyos': 'vyos',
  'qemu:watchguard': 'generic-firewall',
  'qemu:win': 'generic-windows',
  'qemu:winserver': 'generic-windows-server',
  'qemu:xrv': 'cisco-iosxr',
  'qemu:xrv9k': 'cisco-iosxr'
};

/** Template ``icon_type`` → library icon, for templates without their own entry. */
export const ICON_TYPE_LIBRARY_ICONS: Readonly<Record<string, string>> = {
  router: 'generic-router',
  switch: 'generic-switch',
  firewall: 'generic-firewall',
  server: 'generic-server',
  host: 'generic-desktop'
};

/** Node type → library icon, the last resort. */
export const TYPE_LIBRARY_ICONS: Readonly<Record<string, string>> = {
  docker: 'generic-container',
  iol: 'cisco-iol',
  dynamips: 'cisco-ios',
  qemu: 'generic-server'
};

const FOLDED_TEMPLATE_ICONS = new Map(
  Object.entries(TEMPLATE_LIBRARY_ICONS).map(([key, id]) => [key.toLowerCase(), id])
);

/**
 * Library icon for a node: its template first (paired child templates such
 * as ``vmx__vfp`` use their parent's icon), then ``icon_type``, then type.
 */
export function libraryIconFor(
  type: string | null | undefined,
  templateKey: string | null | undefined,
  iconType?: string | null
): string {
  const key = (templateKey ?? '').toLowerCase();
  const byTemplate = FOLDED_TEMPLATE_ICONS.get(key) ?? FOLDED_TEMPLATE_ICONS.get(key.split('__')[0]);
  if (byTemplate) return byTemplate;
  const byIconType = ICON_TYPE_LIBRARY_ICONS[(iconType ?? '').trim().toLowerCase()];
  if (byIconType) return byIconType;
  return TYPE_LIBRARY_ICONS[type ?? ''] ?? 'generic-server';
}

// -------------------------------------------------------------- rendering

export type NodeIconStyle = 'flat' | 'gradient';
export type NodeIconColors = 'theme' | 'brand';

export function isNodeIconStyle(value: unknown): value is NodeIconStyle {
  return value === 'flat' || value === 'gradient';
}

export function isNodeIconColors(value: unknown): value is NodeIconColors {
  return value === 'theme' || value === 'brand';
}

// The node icon surfaces brand colors must stay visible on (the canvas
// icon box of each base palette).
const DARK_ICON_SURFACE = { r: 0x36, g: 0x3b, b: 0x40 };
const LIGHT_ICON_SURFACE = { r: 0xe5, g: 0xe7, b: 0xeb };
const MIN_BRAND_CONTRAST = 2.4;

function hexToRgb(hex: string) {
  return { r: parseInt(hex.slice(1, 3), 16), g: parseInt(hex.slice(3, 5), 16), b: parseInt(hex.slice(5, 7), 16) };
}

function rgbToHex({ r, g, b }: { r: number; g: number; b: number }): string {
  return `#${[r, g, b].map((c) => Math.round(Math.min(255, Math.max(0, c))).toString(16).padStart(2, '0')).join('')}`;
}

/** The brand color, moved toward white or black until it reads on ``surface``. */
export function brandOn(hex: string, surface: { r: number; g: number; b: number }, toward: 'white' | 'black'): string {
  const base = hexToRgb(hex);
  const target = toward === 'white' ? 255 : 0;
  for (let step = 0; step <= 20; step += 1) {
    const t = step / 20;
    const color = {
      r: base.r + (target - base.r) * t,
      g: base.g + (target - base.g) * t,
      b: base.b + (target - base.b) * t
    };
    if (contrastRatio(color, surface) >= MIN_BRAND_CONTRAST) return rgbToHex(color);
  }
  return toward === 'white' ? '#ffffff' : '#000000';
}

/** White or near-black text, whichever reads better on ``hex``. */
function inkOn(hex: string): string {
  const color = hexToRgb(hex);
  return contrastRatio(color, { r: 255, g: 255, b: 255 }) >= contrastRatio(color, { r: 17, g: 24, b: 39 })
    ? '#ffffff'
    : '#111827';
}

/** CSS custom properties that carry an icon's brand colors for both palettes. */
export function brandVariables(icon: LibraryIcon): string {
  if (!icon.brand) return '';
  const dark = brandOn(icon.brand, DARK_ICON_SURFACE, 'white');
  const light = brandOn(icon.brand, LIGHT_ICON_SURFACE, 'black');
  return `--nvi-brand-d:${dark};--nvi-brand-d-on:${inkOn(dark)};--nvi-brand-l:${light};--nvi-brand-l-on:${inkOn(light)};`;
}

const BADGE_FIT = 6;
const FULL_GRID = [0, 0, 24, 24] as const;
// Where the artwork goes on the 48x48 canvas: above the badge, or the whole icon.
const MARK_AREA_WITH_BADGE = [4, 1.5, 40, 27.5] as const;
const MARK_AREA_ALONE = [3, 3, 42, 42] as const;

/** Transform that fits ``box`` (grid units) centred into ``area`` (canvas units). */
function fitTransform(
  box: readonly [number, number, number, number],
  area: readonly [number, number, number, number]
): string {
  const [bx, by, bw, bh] = box;
  const [ax, ay, aw, ah] = area;
  const scale = Math.min(aw / bw, ah / bh);
  const round = (value: number) => Math.round(value * 1000) / 1000;
  const x = ax + (aw - bw * scale) / 2 - bx * scale;
  const y = ay + (ah - bh * scale) / 2 - by * scale;
  return `translate(${round(x)} ${round(y)}) scale(${round(scale)})`;
}

function escapeText(value: string): string {
  return value.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

export interface LibraryIconRenderOptions {
  style?: NodeIconStyle;
  colors?: NodeIconColors;
  /** Unique per rendered instance; scopes the gradient ids. */
  uid: string;
}

/**
 * Complete ``<svg>`` markup for a library icon on a 48x48 view box. All
 * inputs are bundled constants; ``uid`` is generated by the caller.
 */
export function libraryIconSvg(icon: LibraryIcon, options: LibraryIconRenderOptions): string {
  // Re-checked here: the values end up in markup.
  const style: NodeIconStyle = isNodeIconStyle(options.style) ? options.style : 'flat';
  const colors: NodeIconColors = icon.brand && isNodeIconColors(options.colors) ? options.colors : 'theme';
  const uid = options.uid.replace(/[^A-Za-z0-9_-]/g, '');
  const variables = colors === 'brand' ? brandVariables(icon) : '';
  const art =
    style === 'gradient'
      ? icon.art.replace(
          /class="nvi-(p|s)((?: [\w-]+)*)"/g,
          (_match, role: string, rest: string) => `class="nvi-${role}${rest}" style="fill:url(#${uid}-${role})"`
        )
      : icon.art;
  const defs =
    style === 'gradient'
      ? `<defs>` +
        `<linearGradient id="${uid}-p" x1="0" y1="0" x2="0" y2="1"><stop offset="0" class="nvi-stop-p-hi"/><stop offset="1" class="nvi-stop-p-lo"/></linearGradient>` +
        `<linearGradient id="${uid}-s" x1="0" y1="0" x2="0" y2="1"><stop offset="0" class="nvi-stop-s-hi"/><stop offset="1" class="nvi-stop-s-lo"/></linearGradient>` +
        `</defs>`
      : '';
  const box = icon.box ?? FULL_GRID;
  const body = icon.badge
    ? `<g transform="${fitTransform(box, MARK_AREA_WITH_BADGE)}">${art}</g>` +
      `<rect class="nvi-s" x="2" y="31" width="44" height="16" rx="4"${
        style === 'gradient' ? ` style="fill:url(#${uid}-s)"` : ''
      }/>` +
      `<text class="nvi-badge" x="24" y="42.6" text-anchor="middle"${
        icon.badge.length >= BADGE_FIT ? ' textLength="40" lengthAdjust="spacingAndGlyphs"' : ''
      }>${escapeText(icon.badge)}</text>`
    : `<g transform="${fitTransform(box, MARK_AREA_ALONE)}">${art}</g>`;
  return (
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" width="100%" height="100%" ` +
    `class="nvi" data-icon="${icon.id}" data-style="${style}" data-colors="${colors}"` +
    `${variables ? ` style="${variables}"` : ''} aria-hidden="true" focusable="false">` +
    `${defs}${body}</svg>`
  );
}
