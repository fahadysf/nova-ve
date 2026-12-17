# Node configuration backup

Reference for the per-node configuration backup (#428): what a template's
`config_backup` recipe declares, how the capture runs for each node state,
the archive format, and the HTTP API. The operator-facing walkthrough lives
in [the lab lifecycle guide](../user-guides/lab-lifecycle.md).

## The recipe

A template's optional `config_backup` block declares the persisted files the
node's disks hold. The capture reads exactly those files and nothing else.
The node's **current template** is authoritative at capture time — a recipe
fix applies to the next capture without touching existing nodes.

```yaml
config_backup:
  notes: "VyOS persistent configuration (live-boot overlay)"
  files:
    - path: /boot/*/rw/opt/vyatta/etc/config/config.boot
    - path: /config/extra.cfg
      optional: true
```

A path is **relative to a filesystem root on the node's disk** — the leading
`/` names that root and is kept for readability. The capture mounts every
readable filesystem the disk has and tries the path on each; the first
match wins. One whole segment may be `*`: it expands to the sorted entries
of its parent directory at capture time (only entries that look like safe
file names). The shipped VyOS recipe uses it because the rolling images
are live-boot disks: the saved configuration lives in the persistence
filesystem under `boot/<version>/rw/...`, where the version directory
changes with every image release.

Validation rules, enforced when the template loads (an invalid recipe refuses
to load):

- 1–16 entries.
- `path` is a `/`-separated list of segments using only letters, digits,
  `.`, `_` and `-`, plus at most one whole `*` segment — the path travels
  verbatim on the guestfish command stream and resolved entries become
  archive member names, so whitespace and shell characters are refused;
  `..` segments, empty segments, a path made only of the wildcard and
  duplicate paths are refused too.
- `optional: true` marks a file the capture skips — with a note in the
  manifest — when it is absent from the disk; a missing **required** file
  fails the capture.
- Unknown keys are refused, so a field is never silently dropped.

## Declared capability axes (`config`)

A template's optional `config` block (#693) declares three independent axes so
the UI, API and MCP tools report what a node supports without inferring it
from its type or image. A template that omits `config` has `none` on every
axis:

```yaml
config:
  save: console        # console | native-nvram | container | none
  snapshot: disk       # nvram | disk | container | none
  checkpoint: none     # disk | none (multi-disk is reserved and refused)
```

- **`save`** — how the guest's startup configuration is explicitly saved.
  `console` requires a [`console_profile`](console-profiles.md);
  `native-nvram` (IOL and Dynamips only) means the operator saves in the
  guest; `container` (Docker only) means declared container setup.
- **`snapshot`** — what a platform-held configuration snapshot captures.
  `nvram` (IOL and Dynamips only) is the NVRAM snapshot artifact; `disk`
  requires a `config_backup` recipe; `container` (Docker only) covers
  declared container state.
- **`checkpoint`** — whole-disk persistent-state recovery points (`qemu`
  only). No built-in template declares one yet; `multi-disk` is reserved
  until disk-identity management (#701) lands.

Template-load validation refuses unknown axes or values, and refuses
`save: console` without a `console_profile` or `snapshot: disk` without a
`config_backup` recipe. User template overrides inherit the built-in's
`config` block when they omit it, re-validated against the effective
profile and recipe.

Node list and detail responses carry the resolved axes as
`config_capabilities`, and the startup-config capability endpoint (and MCP
`get_startup_config_capabilities`) reports them as `config` with per-axis
`config_reasons`. On the canvas, snapshot actions follow the node's
declared `snapshot` axis when present, and the node configuration dialog's
Details section shows all three axes.

## How the capture works

The reader never uses guestfish's `-i` inspection — live-boot disks have no
inspectable operating system. Instead, one read-only guestfish session
lists the disk's partitions and their filesystem types; every non-swap,
known-type filesystem is then mounted read-only at its own private
mountpoint (a second session, only when the recipe declares a wildcard,
lists the wildcard's parent directories to resolve the candidates —
unique `echo` markers separate the listings in the output stream); a final
session mounts the filesystems again and downloads every candidate, the
first one that lands winning per file.

- **Stopped node** — the above runs on the effective disk (the node's
  overlay, or the base image before the first start). The manifest labels
  the capture `stopped-clean`.
- **Running node** — the platform drives the hypervisor over QMP: the live
  disk is discovered by its exact overlay path, a detached raw target
  pre-created at the disk's virtual size is attached, a full
  `blockdev-backup` copies the disk, and the concluded job is dismissed and
  the node released. The copy is then read like any other disk. The manifest
  labels the capture `crash-consistent` — the guest is not paused, so save
  the configuration inside the guest first. The copy reads the whole virtual
  disk, so large disks take a while.
- **No write path.** Nothing is ever written to the node's disks and no
  command is issued inside the guest.

## The archive

`<UTC stamp>-<stopped|running>.tar` under the node's runtime work directory,
written atomically and never overwriting an earlier capture:

- `manifest.json` — archive version, lab, node, template, image, method
  (`guestfish-ro` or `qmp-blockdev-backup`), consistency
  (`stopped-clean` or `crash-consistent`), source disk, capture time, the
  recipe as declared, per-file `path` (as declared), `member`, `bytes`,
  `sha256`, `fs` (the filesystem device the file was read from) and
  `disk_path` (the path inside that filesystem, wildcards resolved), and
  notes (such as skipped optional files).
- `files/<index>/<basename>` — the captured files.

Archive names are `<date>T<time>Z-(stopped|running).tar`, with an optional
`-<n>` disambiguating two captures in the same second. Listings are newest
first.

## Wipe retention and explicit purge (#694)

Resetting a node and destroying its backups are separate actions:

- **Wipe** stops the node and removes its guest disks and runtime state, but
  **keeps** published configuration archives and NVRAM snapshots (IOL and
  Dynamips). The wipe response's `data.retained` lists what was kept, and
  the audit event records the count and total bytes — never file contents.
  Deleting a node (`purge=true` internally) or deleting the lab still
  removes its backups with the runtime directory.
- **Purge backups** is a separate, explicit action on a stopped node that
  permanently deletes the retained archives and NVRAM snapshots while
  leaving the guest's disks untouched. On the canvas, stopped nodes offer
  **Purge backups…** after a confirmation dialog; the route is restricted to
  interactive sessions. API tokens request a wipe with `purge: true`, which
  shows purge-specific effects for signed-in approval before it can run.

## NVRAM snapshots (#695)

Nodes whose template declares `save: native-nvram` and `snapshot: nvram`
(IOL/IOU and Dynamips `c7200`) also expose the generic snapshot routes
below. `/iol-snapshot` remains the IOL-specific alias:

```text
POST /api/labs/{lab}/nodes/{node}/config-snapshot  # capture while stopped
GET  /api/labs/{lab}/nodes/{node}/config-snapshot  # download the TAR
```

Capture is refused while the node is running and is idempotent when stopped.
A node with the `Saved` config extra materializes the archive into a private
per-launch workspace; a clean (`Unconfigured`) start never reads it. For
Dynamips the archive contains `manifest.json` plus `files/<name>` for the
VM's NVRAM store (`<platform>_<vm>_rom` on c3725 or `<platform>_<vm>_nvram`
on c7200, plus optional `_rommon_vars`), verified by SHA-256 before
materialization.

## HTTP API

All routes need lab access, and API tokens cover capture, list and download
under the same scope as IOL snapshots (`console:config`):

```text
POST /api/labs/{lab}/nodes/{node}/config-backup          # capture now
GET  /api/labs/{lab}/nodes/{node}/config-backups         # list, newest first
GET  /api/labs/{lab}/nodes/{node}/config-backups/{name}  # download the TAR
POST /api/labs/{lab}/nodes/{node}/config-backups/purge   # purge backups (interactive session only)
```

A capture answers with a summary: archive name, method, consistency,
captured-at, per-capture file count and bytes, and the manifest digest.
Audit events carry ids, counts and digests — never configuration text. The
lab assistant can neither list nor download backups.

## Lab bundle export and import (#696)

A lab can be exported as one portable `.tar.gz` bundle carrying the lab JSON
plus its platform-held configuration records — never live guest disks or
running state:

- IOL/IOU (`iol-snapshot.tar`) and Dynamips (`dynamips-snapshot.tar`) NVRAM
  snapshots;
- every published configuration backup under `config-backups/`;
- finished startup-config console read/save run records and captures (#438).

`bundle.json` records each artifact's node, kind, method/consistency (or run
status), byte count and SHA-256. Export is available from the **Export**
button on a lab row (or `GET /api/labs/{lab}/bundle`); API tokens need the
`console:config` scope.

**Import bundle** on the Labs page (or `POST /api/labs/import-bundle`,
`labs:write` scope) verifies the outer archive, the manifest hashes and every
inner snapshot/backup archive before creating a **new lab identity** — so
importing alongside the original lab never overwrites its runtime state.
Nodes whose template or image changed since export are annotated in the
per-node mapping report shown after import.

## Host prerequisites

- `libguestfs-tools` on the host running the node (the `guestfish`
  appliance). No guest agent is required.
- On Ubuntu, `/boot/vmlinuz-*` ships root-only (`0600`); the appliance is
  built as the service user and needs them readable:
  `sudo chmod 0644 /boot/vmlinuz-*`. Kernel upgrades restore the
  restriction — re-apply after upgrading the host kernel.
