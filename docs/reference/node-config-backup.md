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
  notes: "VyOS persistent configuration"
  files:
    - path: /config/config.boot
    - path: /config/extra.cfg
      optional: true
```

Validation rules, enforced when the template loads (an invalid recipe refuses
to load):

- 1–16 entries.
- `path` is an absolute guest path using only letters, digits, `/`, `.`, `_`
  and `-` — the path travels verbatim on the guestfish command stream and
  becomes an archive member name, so whitespace and shell characters are
  refused; `..` segments and duplicate paths are refused too.
- `optional: true` marks a file the capture skips — with a note in the
  manifest — when it is absent from the disk; a missing **required** file
  fails the capture.
- Unknown keys are refused, so a field is never silently dropped.

## How the capture works

- **Stopped node** — one read-only `guestfish` session on the effective disk
  (the node's overlay, or the base image before the first start) downloads
  each recipe file. The manifest labels the capture `stopped-clean`.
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
  recipe as declared, per-file `guest_path`, `member`, `bytes` and `sha256`,
  and notes (such as skipped optional files).
- `files/<index>/<basename>` — the captured files.

Archive names are `<date>T<time>Z-(stopped|running).tar`, with an optional
`-<n>` disambiguating two captures in the same second. Listings are newest
first. **Wipe** removes a node's backups together with its runtime directory
(retention policy is tracked separately).

## HTTP API

All routes need lab access, and API tokens cover them under the same scope
as IOL snapshots (`console:config`):

```text
POST /api/labs/{lab}/nodes/{node}/config-backup          # capture now
GET  /api/labs/{lab}/nodes/{node}/config-backups         # list, newest first
GET  /api/labs/{lab}/nodes/{node}/config-backups/{name}  # download the TAR
```

A capture answers with a summary: archive name, method, consistency,
captured-at, per-capture file count and bytes, and the manifest digest.
Audit events carry ids, counts and digests — never configuration text. The
lab assistant can neither list nor download backups.

## Host prerequisites

- `libguestfs-tools` on the host running the node (the `guestfish`
  appliance). No guest agent is required.
- On Ubuntu, `/boot/vmlinuz-*` ships root-only (`0600`); the appliance is
  built as the service user and needs them readable:
  `sudo chmod 0644 /boot/vmlinuz-*`. Kernel upgrades restore the
  restriction — re-apply after upgrading the host kernel.

## Known limitation

The shipped VyOS rolling images are live-boot disks: the guest's saved
configuration lives in the live overlay (`boot/<version>/rw/...` on the
persistence partition) rather than at a fixed guest path an inspected mount
exposes, so captures from those images refuse with a clear reason. The
filesystem-relative recipe paths that resolve this are tracked in
[#704](https://github.com/fahadysf/nova-ve/issues/704).
