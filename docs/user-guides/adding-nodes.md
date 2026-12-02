# Adding nodes

nova-ve nodes come in four flavours:

| Runtime | Backed by | Used for |
|---|---|---|
| **Docker** | A pre-built Docker image (e.g. `nova-ve/alpine-telnet:latest`) | Lightweight Linux endpoints, traffic generators, host emulators |
| **QEMU** | A `.qcow2` boot disk under `/var/lib/nova-ve/images/qemu/` | Full network OSes — vendor routers, switches, firewalls |
| **IOL** | Cisco IOS-on-Linux images under `/var/lib/nova-ve/images/iol/` | Cisco router/switch images that run as Linux processes |
| **Dynamips** | Cisco IOS `.bin` images under `/var/lib/nova-ve/images/dynamips/` | Emulated classic Cisco hardware (c3725, c7200) — see [Dynamips nodes](dynamips-nodes.md) |

All runtimes are added from the canvas's add-element menu.

## From a template

Templates pre-fill all the bits a runtime needs (image path, CPU, RAM, NIC count, boot disk, console settings). Built-in templates plus anything imported from EVE-NG appear in the "Add node" modal. Every node is instantiated from a template.

1. From the lab editor, click the round **+** button at the bottom-left of the canvas ("Open add element menu").
2. Pick **Node** — the "Add node" modal opens with type tabs (QEMU / Docker / IOL / Dynamips).
3. Pick a template from the dropdown, then set the name prefix, how many nodes to add, and the placement grid.
4. Confirm — the nodes appear on the canvas.

On a multi-host installation the node editor also has a **Compute host** selector: **Automatic** lets nova-ve pick a host with capacity, or choose one. A node whose disks are on a host stays on that host until it is wiped. See [Multi-host clusters](../development/cluster.md).

## Canvas icons

Every template already has a built-in icon. The
[built-in node icon library](../reference/node-icon-library.md) ships vendor
and OS icons, including Cisco IOS, IOS XE, IOS XR, and NX-OS, Arista vEOS,
Fortinet FortiGate, Palo Alto Networks, Juniper MX and SRX, and VyOS. It also
has generic device icons, and all of them follow the active appearance theme.
Uploaded icons replace them where you assign them.

Uploaded icons live in a shared library. An administrator uploads PNG or SVG files
under **Library → Icons** in the navigation, where every icon is listed with
a preview, its dimensions, and the templates that use it; other users can
browse the same list. Uploads are validated: a PNG must be a well-formed,
single-frame image (colour profiles and text metadata are removed), an SVG
must be a static drawing made of shapes and gradients (no scripts, links to
other files, animations, style sheets, or `<use>` symbols), and both must be
at most 256 KiB and 1024 × 1024 pixels. An upload never replaces an existing
icon, and the built-in category names (`Router.png`, `Server.png`,
`Switch.png`, `Firewall.png`) are reserved.

To give a template its own icon, open **Library → Images & Templates**,
click **Edit** on the template, and choose an icon next to **Icon category**.
Choosing **Use category default** clears it. The template's YAML keeps the
assignment as `icon: edge-router.svg`; leave the key out to use the category
default. Editing a built-in template stores the change as an override next to
the shipped template, like every other template edit.

Files placed by hand in the `icons/` subdirectory of `USER_TEMPLATES_DIR`
(`/var/lib/nova-ve/templates/icons/` on a default install) join the library
too, as long as the service can read them. Raster formats installed this way
(PNG, JPEG, WebP, GIF) keep working; an SVG is only listed and served when it
passes the same static-content check as an upload.

Reopen the lab editor to refresh its icon choices. In the node settings,
select an image under **Icon** to override the template, or select **Use
template default** to reset the override. The canvas tries the node's own
icon, then the template icon, and falls back to its built-in glyph if
neither image can be displayed.

## Custom templates

Templates are YAML files. The built-in ones ship with the backend; your own live under `/var/lib/nova-ve/templates/<type>/<key>.yml` (`USER_TEMPLATES_DIR`), one file per template, and are loaded alongside the built-ins. A file there with the same type and key as a built-in replaces it, which is how editing a built-in template in **Library → Images & Templates** stores the change; a template uploaded through that page sits at the top level of the directory instead. Legacy `*.json` templates are still read. Templates imported from EVE-NG land in the same directory; see [Importing from EVE-NG](../importing-eveng/index.md).

## Per-port interface naming

Each node's NICs are named after a naming scheme (e.g. `eth0`, `eth1` for Linux; `Gi0/0`, `Gi0/1` for Cisco IOSv; `ge-0/0/0` for Juniper). The scheme is template-defined; presets plus a **Custom…** entry are available in the node editor.

To use your own scheme, open the node editor → **Interface naming** → choose **Custom…** → enter a comma-separated list (e.g. `mgmt0, lan0, lan1`). Interfaces already created keep their names, so a change to a template's naming applies to nodes added afterwards and to interfaces added when you raise a node's interface count (see [Growing a node](#growing-a-node)). Custom schemes are used exactly as typed.

### Placeholders

A scheme is a comma-separated list. Entries before the last are fixed names, one per interface in order; the last entry carries a placeholder and names every remaining interface, counting from the first one it covers.

| Placeholder | Value | Example |
|---|---|---|
| `{n}`, `{slot}` | 0-based number | `eth{n}` gives `eth0`, `eth1` |
| `{port}` | 1-based number | `Gi{port}` gives `Gi1`, `Gi2` |
| `{bay}` | number divided by the bay width, rounded down | `e{bay}/{unit}` gives `e0/0` … `e0/3`, `e1/0` |
| `{unit}` | remainder of that division | |

The bay width is 4 unless a template sets `ports_per_bay` (a whole number from 1 to 64) beside `format` in its `interface_naming` block. A scheme typed on a node always uses 4. Counting is relative, so with `Ma0,Et{bay}/{unit}` the first interface is `Ma0`, the second `Et0/0` and the sixth `Et1/0`.

### Growing a node

When you raise a node's interface count, the added interfaces are named from the node's own scheme if it has one, and otherwise from its template's current naming; existing interfaces keep their names. A node whose interfaces are all still the default `eth0`, `eth1`, … while its template would name them differently predates that naming, and keeps adding `eth` names so it stays consistent. If the template has since been deleted, added interfaces are named `eth{n}`.

### Overriding a built-in template

A file in your templates directory that replaces a built-in template and has no `interface_naming` block keeps the built-in's naming, `ports_per_bay` included. Set `interface_naming` yourself to change it, or to `null` for no template naming.

### Cisco IOL

IOL numbers its Ethernet interfaces by bay and unit, four units to a bay, so the built-in IOL template names new nodes' interfaces `e0/0`, `e0/1`, `e0/2`, `e0/3`, `e1/0` and so on. These are the abbreviations of the `Ethernet0/0`, `Ethernet0/1`, … names that `show ip interface brief` lists, and they match the device for any interface count. The L2 and L3 images use the same numbering.

```yaml
interface_naming:
  format: "e{bay}/{unit}"
  ports_per_bay: 4
```

Nodes that already exist keep the names stored in their lab, and no lab file is rewritten; only IOL nodes created after the update get the new names. To relabel an existing IOL node on the canvas, open the node editor, choose **Interface naming**, pick **Cisco IOL — e{bay}/{unit}** and save. That changes the labels drawn on the canvas; the names stored in the lab file, and so those the API and the lab assistant report, stay as they were. To get the stored names too, create the node again.

### Label abbreviations

A port label carries at most four letters before its first digit, slash or dot, so that it stays readable on a node card. Numbering is never changed — only the words are shortened. Built-in templates use the short form the platform itself prints where there is one, and a chosen short form otherwise:

| Platform | Full interface type | Label |
|---|---|---|
| Cisco IOS, IOS-XE | `FastEthernet`, `GigabitEthernet`, `TwoGigabitEthernet`, `FiveGigabitEthernet` | `Fa`, `Gi`, `Tw`, `Fi` |
| Cisco IOS, IOS-XE | `TenGigabitEthernet`, `TwentyFiveGigE`, `FortyGigabitEthernet`, `FiftyGigabitEthernet` | `Te`, `Twe`, `Fo`, `Fif` |
| Cisco IOS, IOS-XE | `HundredGigE`, `TwoHundredGigE`, `FourHundredGigE` | `Hu`, `Two`, `Fou` |
| Cisco IOS, IOS-XE | `Loopback`, `Tunnel`, `Port-channel`, `Vlan`, `Serial`, `Dialer` | `Lo`, `Tu`, `Po`, `Vl`, `Se`, `Di` |
| Cisco IOL | `Ethernet0/0` | `e0/0` |
| Cisco ASAv, FTD | `Management0/0`, `Diagnostic0/0` | `Ma0/0`, `Diag0/0` |
| Cisco NX-OS | `Ethernet`, `Loopback`, `Port-channel` | `Eth`, `Lo`, `Po` |
| Cisco IOS-XR | `MgmtEth`, `GigabitEthernet`, `Bundle-Ether` | `Mg`, `Gi`, `BE` |
| Arista EOS | `Ethernet`, `Management`, `Port-Channel`, `Loopback`, `Vlan`, `Tunnel` | `Et`, `Ma`, `Po`, `Lo`, `Vl`, `Tu` |
| Palo Alto PAN-OS | `ethernet1/1`, `loopback`, `tunnel`, `vlan` | `e1/1`, `lo`, `tu`, `vl` |
| Dell OS10 | `ethernet1/1/1` | `eth1/1/1` |
| Aruba, Huawei, HPE Comware | `GigabitEthernet` | `GE` |
| Huawei VRP | `LoopBack`, `Vlanif`, `Tunnel` | `Lo`, `Vl`, `Tu` |
| HPE Comware | `Ten-GigabitEthernet`, `Bridge-Aggregation`, `Route-Aggregation` | `XGE`, `BAGG`, `RAGG` |
| Windows | `Ethernet` | `Eth` |
| MikroTik RouterOS | `ether1` | `e1` |
| VMware ESXi | `vmnic0` | `vmn0` |
| FreeBSD, pfSense, OPNsense | `vtnet0` | `vtn0` |

Juniper (`ge-0/0/0`), Nokia (`1/1/c1/1`), F5 (`1.1`), Fortinet (`port1`) and the Linux family (`eth0`, `swp1`) are already short and are used unchanged.

## Where node state lives

| Path | Holds |
|---|---|
| `/var/lib/nova-ve/labs/<lab>.json` | Lab topology — every node, its config, its links |
| `/var/lib/nova-ve/tmp/<lab>/<node-id>/` | Per-node runtime state — qcow2 overlays, log files, IOL snapshots |
| `/var/lib/nova-ve/images/<type>/<image>/` | Read-only base images (shared across labs) |

When you delete a node from the canvas, the runtime state directory and any links touching that node are cleaned up.
