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
2. Pick **Node** — the "Add node" modal opens with type tabs (QEMU / Docker / IOL / Dynamips). Its fields sit in collapsible sections: **General**, **Console access** and **Resources** start open; **Advanced**, the type's options (for example **QEMU options**), **Details** and, for IOL, **IOURC license** start collapsed. On wider screens, the **Advanced** and **Details** headers list what they hold while collapsed; the IOURC and options headers carry a status or a setting count.
3. Pick a template from the dropdown, then set the name prefix and how many nodes to add. **Placement** (grid or row) is in **Advanced**; click the section's header to open it.
4. Confirm — the nodes appear on the canvas.

A section with something to act on, such as a failed placement lookup or a missing license, opens by itself; collapse it again and an amber dot next to its title keeps the reminder. A purely informational warning, such as an empty slot 0 on a Dynamips node, only sets the dot.

On a multi-host installation the node editor's **Advanced** section also has a **Compute host** selector: **Automatic** lets nova-ve pick a host with capacity, or choose one. A node whose disks are on a host stays on that host until it is wiped. See [Multi-host clusters](../development/cluster.md).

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

A template can carry optional `setup_notes`: plain-text guidance (line breaks preserved, up to 4000 characters) shown in **Library → Images & Templates** and in the node editor before a node is created. It suits the instructions a one-line description cannot hold — a companion image to install, how to cable a pair of VMs, which console to configure. Set it in the template YAML, or with the **Setup notes** field when you create or edit a template in the library. A file that replaces a built-in template and has no `setup_notes` keeps the built-in's notes; set it to an empty string to clear them. A paired (multi-node) template carries its guidance at the top level, and each child inherits it unless the child defines its own.

## Per-port interface naming

Each node's NICs are named after a naming scheme (e.g. `eth0`, `eth1` for Linux; `Gi0/0`, `Gi0/1` for Cisco IOSv; `ge-0/0/0` for Juniper). The scheme is template-defined; presets plus a **Custom…** entry are available in the node editor.

To use your own scheme, open the node editor, expand **Advanced**, and under **Interface naming** choose **Custom…** and enter a comma-separated list (e.g. `mgmt0, lan0, lan1`). Interfaces already created keep their names, so a change to a template's naming applies to nodes added afterwards and to interfaces added when you raise a node's interface count (see [Growing a node](#growing-a-node)). Custom schemes are used exactly as typed.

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

Nodes that already exist keep the names stored in their lab, and no lab file is rewritten; only IOL nodes created after the update get the new names. To relabel an existing IOL node on the canvas, open the node editor, expand **Advanced**, and under **Interface naming** pick **Cisco IOL — e{bay}/{unit}** and save. That changes the labels drawn on the canvas; the names stored in the lab file, and so those the API and the lab assistant report, stay as they were. To get the stored names too, create the node again.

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

## VyOS disk images: interface names start at eth1

**Symptom.** A VyOS node booted from a pre-installed qcow2 image names its first NIC `eth1` and its second `eth2`, while the canvas and API label them `eth0` and `eth1`. Configuration written against the canvas names does not apply.

**Cause.** An image installed on another machine carries that machine's interface naming state inside its root filesystem. `/boot/<version>/rw/opt/vyatta/etc/config/interface-mapping.json` reserves `eth0` for the MAC address of the NIC the installer ran with, and older releases also keep `hw-id <mac>` lines (typically inside `interfaces { ethernet ethX { ... } }`) in `config.boot`. Neither matches your nodes' MAC addresses, so VyOS skips `eth0`. The template's `eth{n}` naming is right for a clean image, so the image is what needs fixing.

**Fix.** Make a cleaned copy with `deploy/scripts/prepare-vyos-image.py`. It needs Linux and `qemu-img` (`qemu-utils`), `sfdisk` (`fdisk`) and `debugfs` and `e2fsck` (`e2fsprogs`). Run it as the service user, the owner of the image directory, and never as root; root is refused. `-I` keeps Python from importing modules out of the checkout:

```sh
sudo -u nova-ve python3 -I /var/lib/nova-ve/nova-ve-git/deploy/scripts/prepare-vyos-image.py --dry-run \
    /var/lib/nova-ve/images/qemu/vyos-<version> \
    /var/lib/nova-ve/images/qemu/vyos-<version>-clean      # show what would change
sudo -u nova-ve python3 -I /var/lib/nova-ve/nova-ve-git/deploy/scripts/prepare-vyos-image.py \
    /var/lib/nova-ve/images/qemu/vyos-<version> \
    /var/lib/nova-ve/images/qemu/vyos-<version>-clean
```

The first argument is a qcow2 file or an image directory holding one `*.qcow2`. The second is a new directory and must not exist; its name becomes the image name, so start it with `vyos-` for the built-in template to match it. Its parent must be owned by the user running the script and must not be group- or world-writable; if the image directory is owned by root, hand it over first with `sudo chown nova-ve: /var/lib/nova-ve/images/qemu`. The source must be owned by root or by the user running the script and must not be group- or world-writable, so nobody else can change it while it is read. The new files belong to the user running the script. The output file keeps the source file's own permission bits (limited to owner read/write and group/other read), so a source that is readable by others stays readable by others even if it sat in a private directory, and the output directory is world-readable: check the source file's mode first.

The scratch copy needs free space equal to the image's declared virtual size (plus 10%); the script checks again with the sizes actually in use before writing the output, because a compressed image expands while it is converted. It refuses images that declare more than 64 GiB unless you raise the limit with `--max-virtual-size 128G`. It refuses an image whose filesystem was not shut down cleanly (its journal needs recovery, or still holds data even though the flag is clear): boot the image once and shut it down cleanly, then run the script again, because replaying a journal means running `e2fsck` over data the image controls. It also refuses a `config.boot` that has extended attributes or immutable/append-only flags, since rewriting it would lose them, one that is not a regular file or has other hard links (in any directory), and a filesystem larger than its partition. The script removes every `hw-id` line in `config.boot`, wherever it is, and prints each one. The rewritten file gets a new modification time. Each tool it runs has a time limit and limits on memory and on the size of the files it may write, and everything the script creates is private to you until the output is complete.

The script never modifies the source. Node disks are qcow2 overlays that point at the base image by path, so editing it in place would corrupt every node already built from it. It opens the source once, reads it through that open file, and refuses a source that has a backing file or an external data file, checking again after the copy that none appeared and that the file did not change. It works on a scratch copy outside the image directory, clamps partition-table entries to the size of the disk, refuses a filesystem with an external journal, re-reads the result and checks it with `e2fsck` before writing it, and removes anything it created if a step fails or it is interrupted.

Existing nodes keep their own interface names until you wipe them. Add new nodes from the cleaned image. A VyOS installed from the ISO inside a nova-ve node is not affected, because it first booted with that node's own NICs.

See also [Importing images](../importing-eveng/images.md) for how image directories are laid out and [Filesystem layout](../reference/filesystem.md).

## Where node state lives

| Path | Holds |
|---|---|
| `/var/lib/nova-ve/labs/<lab>.json` | Lab topology — every node, its config, its links |
| `/var/lib/nova-ve/tmp/<lab>/<node-id>/` | Per-node runtime state — qcow2 overlays, log files, IOL snapshots |
| `/var/lib/nova-ve/images/<type>/<image>/` | Read-only base images (shared across labs) |

When you delete a node from the canvas, the runtime state directory and any links touching that node are cleaned up.
