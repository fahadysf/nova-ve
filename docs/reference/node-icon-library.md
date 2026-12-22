# Built-in node icon library

nova-ve ships a library of SVG node icons with the frontend, so every node gets
a recognizable icon without any upload. The library is the default **icon pack**
("Vendor library") of the built-in Dark and Light themes. Browse it under
**Library → Icons → Built-in library**.

## Theme colors

Library icons are flat, two-tone artwork rendered inline. The artwork contains no
colors of its own. Each shape names a role, and the role resolves to a theme token:

| Token | Default | Used for |
| --- | --- | --- |
| `--node-icon-primary` | the theme accent | device body, vendor mark |
| `--node-icon-secondary` | the node card's name color | details, OS badge |
| `--node-icon-on` | the node card's icon-box color | cut-outs and badge text |

The Dark and Light palettes, and any custom accent, recolor every icon
automatically. A custom theme can also choose:

- **Library icon style**: **Flat two-tone** (default) or **Gradient**, which shades
  the primary and secondary fills from the same tokens.
- **Library icon colors**: **Theme colors** (default) or **Vendor brand colors**.
  Brand colors apply only to vendor icons and are adjusted so they stay visible on
  both the Dark and Light canvas. Generic device icons keep the theme colors.

## Default icon per template

The library pack picks an icon in this order:

1. the template's own entry (for example `qemu:xrv9k` → Cisco IOS XR, `qemu:veos` →
   Arista vEOS). A paired child template uses its parent's icon.
2. the template's `icon_type`: router, switch, firewall, server, or host. This
   covers user templates.
3. the node type: Docker → container, IOL → Cisco IOL, Dynamips → Cisco IOS, and
   anything else → server.

| Icon | Templates |
| --- | --- |
| Cisco IOS / IOL / IOS L2 | `vios`, `c7200` (Dynamips), `iol`, `viosl2` |
| Cisco IOS XE | `csr`, `csr1000v`, `csr1000vng`, `c8000v`, `cat9kv`, `isrv` |
| Cisco IOS XR | `xrv`, `xrv9k` |
| Cisco NX-OS | `nxosv9k`, `titanium` |
| Cisco ASA / FTD / FMC / ISE / WLC / SD-WAN | `asav`; `firepower`, `firepower6`, `ftd7`; `fmc7`; `ise`; `c9800cl`, `vwlc`; `vtbond`, `vtedge`, `vtmgmt`, `vtsmart` |
| Arista vEOS / CloudVision | `veos`, `cvp` |
| Fortinet FortiGate / FortiADC / FortiAnalyzer / FortiManager / FortiWeb | `fortinet`, `fortiadc`, `fortianalyzer`, `fortimanager`, `fortiweb` |
| Palo Alto Networks PAN-OS / Panorama | `paloalto`, `panorama` |
| Juniper MX / SRX / QFX / EX / vRR / Junos / SSR | `vmx`, `vmxvcp`, `vmxvfp`; `vsrx`, `vsrx30`, `vsrxng`; `vqfxre`, `vqfxpfe`; `vjunosswitch`; `junipervrr`; `olive`; `128T` |
| VyOS | `vyos` |
| Other vendors | F5 BIG-IP, MikroTik CHR, Huawei VRP/USG, Dell OS10, NVIDIA Cumulus, SonicWall, VMware ESXi/vCenter/SD-WAN, pfSense, OPNsense, OpenWrt, Proxmox VE, Docker, Linux, Kali Linux, FreeBSD |
| Generic devices | router, switch, firewall, server, desktop, browser, load balancer, wireless controller, hypervisor, container, management, cloud, SD-WAN, Windows desktop and server |

## Overriding icons

The library pack is only the last step of the
[node artwork precedence](../user-guides/appearance.md#node-artwork-precedence).
Uploaded template artwork, a theme's per-template choice, and per-node artwork
all take precedence. In the theme editor, every library icon can be chosen for
any template under **Vendor icons** or **Device icons**. Themes refer to them as
`glyph:<id>`, for example `glyph:juniper-srx`. The previous line glyphs are still
available as the **Classic** pack and under **Line glyphs**.

## Trademarks

Cisco, IOS, IOS XE, IOS XR, NX-OS, Arista, EOS, CloudVision, Fortinet, FortiGate,
Palo Alto Networks, PAN-OS, Panorama, Juniper Networks, Junos, VyOS, F5, BIG-IP,
MikroTik, Huawei, Dell, NVIDIA, Cumulus, SonicWall, VMware, pfSense, OPNsense,
OpenWrt, Proxmox, Docker, Linux, Kali Linux, FreeBSD, Microsoft, and Windows are
trademarks or registered trademarks of their respective owners. The names and
marks identify the node images each icon is meant for. Their use does not imply
endorsement by, or affiliation with, those owners.

The vendor marks are adapted from [Simple Icons](https://simpleicons.org)
(CC0 1.0). The Arista and VyOS icons are original geometric monograms, not the
vendors' logos. The generic device icons are original nova-ve artwork.
