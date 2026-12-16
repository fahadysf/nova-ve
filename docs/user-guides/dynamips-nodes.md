# Dynamips nodes (Cisco IOS routers)

Dynamips emulates Cisco router hardware by running an unpacked IOS `.bin`
image under a MIPS/PowerPC instruction translator. nova-ve supports two
platforms:

- **c3725** — 3 NM slots (slot 0 = built-in `GT96100-FE` 2-port
  FastEthernet, slots 1–2 user-configurable). Lightweight; IOS 12.4 fits.
- **c7200** — 7 PA slots, configurable NPE / midplane. Beefier; more
  interface types. It ships as the built-in `c7200` template; a c3725
  template comes from the EVE-NG importer or from a hand-authored file
  (see below).

Additional platforms (c1700 / c2600 / c2691 / c3620 / c3640 / c3745) are
recognised by the EVE-NG importer but flagged `needs-manual-review`; the
runtime does not support them.

!!! warning "You supply your own IOS images"
    nova-ve does **not** ship Cisco IOS binaries. You must legally
    obtain unpacked `.bin` images for the platforms you want to run and
    place them under `/var/lib/nova-ve/images/dynamips/`. The standard
    file-naming convention (`c3725-adventerprisek9-mz.124-15.T14.bin`)
    is what the importer matches on.

## Where images live

Both of the following on-disk layouts are accepted:

**Flat layout** (typical for hand-authored templates):

```
/var/lib/nova-ve/images/dynamips/
├── c3725-adventerprisek9-mz.124-15.T14.image
└── c7200-adventerprisek9-mz.124-24.T5.image
```

**Per-image subdir layout** (what the EVE-NG importer produces):

```
/var/lib/nova-ve/images/dynamips/
├── c3725-adventerprisek9-mz.124-15.T14/
│   └── c3725-adventerprisek9-mz.124-15.T14.image
└── c7200-adventerprisek9-mz.124-24.T5/
    └── c7200-adventerprisek9-mz.124-24.T5.image
```

The template stores only the basename in its `image` field; the runtime
finds it in either layout automatically. Both `.bin` (Cisco distribution
default) and `.image` (EVE-NG naming convention) extensions work — the
file content is the same unpacked IOS binary either way.

If you imported an EVE-NG host with `import-eveng-templates`, images are
moved from `/opt/unetlab/addons/dynamips/` (a symlink is left at the
original path; `--copy-only` copies instead) and templates are generated
by the EVE-NG vendor adapter. See
[Importing from EVE-NG](../importing-eveng/index.md).

## Idle-PC — why it matters

Without a correct idle-PC value, a single Dynamips instance pegs one CPU
core at 100 % permanently. The value is image-specific (per IOS build),
not platform-specific. nova-ve resolves it in this order:

1. **Template override.** If the template (or per-node extras) sets
   `idlepc`, it wins unconditionally.
2. **Per-image cache.** nova-ve maintains a SHA-256-keyed cache at
   `/var/lib/nova-ve/runtime/idle_pc_cache.json`. Once a value has been
   determined for an image, every subsequent node using that image reads
   it from the cache.
3. **No value available — fail fast.** A Dynamips node with no idle-PC
   refuses to start. The runtime surfaces a clear error pointing here
   rather than silently boot-looping at 100 % CPU.

To populate the cache for an image you imported from EVE-NG: the EVE-NG
template usually carries the idle-PC in its YAML; the importer's
vendor adapter copies that value across into the generated nova-ve
template. For images you supplied yourself, set `idlepc` on the
template before instantiation.

## Link changes on a running node

A link added to a running Dynamips or IOL node is plugged in live when
the interface already has its TAP device, and deleting a link unplugs
the interface. An interface without a TAP yet is connected at the node's
next start.

The canvas refuses a link that would need a new NIC on a running node
whose template sets `hotplug: false` (Dynamips and IOL templates default
to `hotplug: true`) and shows a "Restart required to change topology"
banner for a few seconds.

## Authoring a template by hand

When you have an image but no EVE-NG template to import, drop a YAML
file at `/var/lib/nova-ve/templates/dynamips/<your-key>.yml` (the file
name without the extension is the template key; legacy `*.json` files
are still read):

```yaml
type: dynamips
name: Cisco c3725 (IOS 12.4)
image_aliases:
  - "c3725-adventerprisek9-mz.124-15.T14*"
icon_type: router
cpu: 1
ram: 256
ethernet: 2
console_type: telnet
extras:
  platform: c3725
  slot0: GT96100-FE
  slot1: NM-16ESW
  nvram: 128
  idlepc: "0x60c09320"
```

The node editor's **Dynamips options** section, which starts collapsed,
lets you override the slot bindings, NPE / midplane, NVRAM, flash (disk0)
and `idlepc` per node; the platform comes from the template and is shown
read-only.

## Troubleshooting

| Symptom | Where to look |
|---|---|
| Node refuses to start with `no idle-PC value...` | Add `idlepc` to the template, or set it for that node in the node editor's **Dynamips options** section |
| One Dynamips node pegs a CPU core | Idle-PC is set but wrong for this IOS build — extract it once via the Dynamips hypervisor `vm extract_idle_pc` command and update the template |
| `dynamips` binary not found | Re-run the nova-ve installer. It builds the supported GNS3 Dynamips fork under `/usr/local/bin/dynamips` |
| `ubridge` binary not found when starting IOL | Re-run the nova-ve installer. It builds uBridge under `/usr/local/bin/ubridge` and applies the TAP/raw-socket capabilities needed by IOL networking |
| Imported EVE-NG c2691 / c2600 template shows `needs-manual-review` | Only c3725 and c7200 are supported by the runtime; other chassis are recognised by the importer but not run |

## Current limitations

- **Platforms:** c3725 + c7200 only.
- **Calibration API:** idle-PC calibration is available via
  `POST /api/dynamips/calibrate` — it boots a throwaway VM against one
  image and populates the per-image cache. There is no CLI subcommand or
  UI affordance for it yet; template- or node-level `idlepc` values are
  the usual path.

## IOL / IOU nodes

IOL nodes run imported `*.bin` images from
`/var/lib/nova-ve/images/iol/<image-key>/`. nova-ve launches each node with a
per-node IOU application id, writes a matching `NETMAP` in that node's runtime
directory, and uses uBridge to connect each declared interface to the lab's
Linux bridge through an isolated UDP-to-TAP bridge.

IOL / IOU nodes need an IOURC license. nova-ve uses an image-local `iourc` file
when one exists beside the selected image, otherwise it looks in the system
license directory (`/var/lib/nova-ve/iourc/` by default). In the IOL node
editor the **IOURC license** section shows the system license status in its
header and starts collapsed. When no license is installed it opens by itself
and offers an upload button for that directory.

A link added to a running IOL node is plugged in live when the interface
already has its TAP device, and deleting a link unplugs the interface.
An interface without a TAP yet is connected at the node's next start.
When a template sets `hotplug: false`, the canvas refuses a link that
would need a new NIC on a running node and shows the "Restart required
to change topology" banner.
