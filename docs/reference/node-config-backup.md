# Node configuration backup

Reference for the per-node configuration backup (#428) and the versioned
IOL/Dynamips NVRAM recovery points (#796): what a template's
`config_backup` recipe declares, how the capture runs for each node state,
the archive formats, and the HTTP APIs. The operator-facing walkthrough lives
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
  **keeps** published configuration archives, the node's full NVRAM recovery
  history with its active selection, and legacy NVRAM snapshots (IOL and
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

## NVRAM recovery points (#796)

IOL/IOU and Dynamips nodes (templates declaring `save: native-nvram` and
`snapshot: nvram`) keep a **versioned history of verified NVRAM recovery
points** in the node's runtime work directory
(`/var/lib/nova-ve/tmp/<lab>/<node>/`). Every capture publishes a new,
immutable point and selects it; earlier points stay in the history. The
operator-facing walkthrough is in [the lab lifecycle
guide](../user-guides/lab-lifecycle.md#saving-an-iol-iou-or-dynamips-snapshot).

### Storage layout and limits

- `nvram-recovery/points/<name>.tar` — one archive per point, written
  atomically (private `0600` temporary, fsynced, hard-linked into place) and
  never overwritten.
- `nvram-recovery/active.json` — the atomic **active pointer**: the selected
  point's name and archive SHA-256. A corrupt, tampered or digest-mismatched
  pointer refuses `Saved` boots loudly — there is no silent fallback to
  legacy data.

Archive names are `<UTC stamp>[-<label slug>].tar`, with `-<n>` disambiguating
collisions (two captures of the same label in the same second). An optional
label is 1–64 characters of letters, digits, spaces, dots, underscores and
hyphens; it is stored verbatim in the manifest and slugified into the name.

Bounds, enforced on publish and on every read:

- **64 points per node** — the 65th capture refuses `point_limit` (409) until
  an inactive point is deleted. There is no auto-prune.
- **32 MiB per component**, **100 MiB per archive**, **64 KiB manifest**.

### The archive manifest

`manifest.json` plus one `files/<name>` member per component, every digest
SHA-256:

- Common identity: archive `version`/`kind`, `name`, `label`, `captured_at`,
  `legacy_source`, `lab_id`, the node (`id`, `name`, `type`, `template`,
  `image`) and the runtime (`platform`, `application_id`, `vm_name`, `vm_id`).
- One `files` entry per component: `name`, `member`, `component`, `bytes`,
  `sha256`. Unknown manifest keys, wrong member order, size or digest
  mismatches refuse the archive as `invalid_archive` before any use.
- IOL/IOU points hold exactly one `nvram` component named
  `nvram_<application-id>`. Dynamips points hold `rom`/`nvram` (plus optional
  `rommon_vars`) named `<platform>_<vm-name>_<component>`.

### Legacy compatibility (#695)

Existing `iol-snapshot.tar` and `dynamips-snapshot.tar` files remain
first-class citizens:

- **Read fallback.** While no versioned point is selected, listings include
  the legacy archive as an active, read-only entry and reviews compare
  against it. It is never rewritten or moved.
- **Lazy first-capture import.** The first capture on a node whose history is
  still legacy-only publishes the legacy archive's contents as a versioned
  point (label `Legacy snapshot`, `legacy_source: true`) before the new
  native capture, leaving the original file in place.
- **Legacy routes.** `POST .../config-snapshot` (and the IOL alias
  `POST .../iol-snapshot`) capture a new versioned point and select it,
  keeping their legacy response shape and adding the point summary in `data`
  when the runtime reports one. `GET` on both routes downloads the
  **runtime-native archive of the active point** (IOL: the raw
  `nvram_<application-id>` tar; Dynamips: a `dynamips-nvram-snapshot`
  manifest plus component files) — exactly what a `Saved` boot would
  materialize.

### Capture, list, delete

- **Capture** (`POST .../nvram-recovery-points`, `{"label": ...}`) needs the
  node stopped (a running node is refused). It reads the canonical native
  NVRAM files, publishes the verified archive and **selects the new point**
  — capture always moves the active pointer to the newest point. The lazy
  legacy import runs first when the history is legacy-only.
- **List** (`GET .../nvram-recovery-points`) is newest first; each entry
  carries name, label, captured-at, byte count, archive and manifest digests,
  component metadata, the `active` flag and `legacy`/`legacy_source` markers.
  A corrupt point appears as `valid: false` with an error — it never breaks
  the listing or hides the other points.
- **Delete** (`DELETE .../nvram-recovery-points/{name}`) removes an inactive
  point after re-verifying it. Deleting the active point refuses
  `active_point` (409) — select another point first. The read-only legacy
  entry can only be removed by purge.

### Comparing recovery points

`POST .../nvram-recovery-points/compare` with `{"left", "right"}` diffs two
points **by verified component metadata only**: each component in either
point appears once as `added`, `removed`, `changed` (different content
digest) or `unchanged`. Every entry carries per-side `left` and `right`
objects — each with the component's `name`, `component` role, byte count and
SHA-256 on that side. `left`/`right` entries carry `null` when the side does
not hold the component (`added` = left is `null`, `removed` = right is
`null`), so a `changed` entry exposes both hashes while the status alone
identifies the absent side. There is no text diff and **no component payload
ever leaves the archive** — comparison, like every other read, is
hash-and-size metadata.

### Restore review and selection

Restoring means **selecting a recovery point for the node's next explicit
`Saved` boot** — nothing is written to the guest by the selection itself.

- **Review** (`POST .../nvram-recovery-points/{name}/restore-review`)
  projects the outcome without mutating anything. It binds the lab identity,
  the node, the selected point, the currently active point, the node's
  current native NVRAM state (as component hashes), and one
  `create`/`replace`/`unchanged` action per component, plus
  `acknowledge_mismatch` and a `next_boot: Saved` note. The response's
  **`review_digest`** (SHA-256 over the canonical projection) moves with any
  change to the lab, node, selected/active points, current state or
  acknowledgement. When the archive's template or image differs from the
  node's, the review reports the mismatch and stays non-executable until
  acknowledged (`acknowledge_required: true`).
- **Selection** (`POST .../nvram-recovery-points/{name}/restore` with
  `{"review_digest": ...}`) recomputes the review under the node's lifecycle
  lock and compares the digest in constant time. A digest that no longer
  matches refuses `stale_review` (409) — review again and retry; an
  unacknowledged mismatch refuses `mismatch_ack_required` (409); a running
  node is refused before the pointer moves. The outcome is `selected` (the
  active pointer moved) or `already_selected` (that point, or its legacy
  equivalent, is already active).
- **Runtime checks.** A point captured for another runtime family, or a
  Dynamips point whose platform differs from the node's, refuses the typed
  code `incompatible` (422).
- **Saved boot resolution.** A start with the node's **Config** set to
  `Saved` resolves `active.json` first, re-verifies the archive and its
  digest, and materializes the components into a fresh private workspace
  under the node's current VM name (Dynamips renames components to the
  current `<platform>_<vm-name>`). An invalid pointer or archive fails the
  `Saved` boot — the launcher never falls back to legacy data when a pointer
  exists. An **ordinary `Unconfigured` start never reads the pointer**: it
  boots the node's native NVRAM regardless of any selection.

### Selections requested by API tokens

A personal access token's POST to the restore route does not select: the
server computes the review, stores a **pending approval** (`operation:
nvram_restore`) bound to the exact credential, lab identity and revision,
node, archive digest, active digest, current component hashes and
acknowledgement, and answers **HTTP 202 Accepted** — distinct from the
config-backup approval's 201. A refusal — running node, unacknowledged
mismatch, missing archive — answers exactly like the signed-in session's
restore route and creates nothing.

Deciding stays the account's signed-in user's alone, from the profile
approval panel or
`POST /api/labs/_/config-restore-approvals/{approval_id}/decision`. The
requesting token then applies it by opaque id —
`POST .../nvram-recovery-points/{name}/apply-restore` with
`{"approval_id": ...}` only — and the runtime re-checks the whole binding
and recomputes the review under the lock before the pointer moves. A changed
active selection, current state or started node consumes the approval stale
(409 `stale_review`). The apply runs as its own task; a repeated apply
replays the recorded outcome without executing the selection twice.
Approvals live in the controller process, expire after ten minutes and are
discarded by a restart.

### Cluster behavior

A node owned by another compute host routes the whole operation — capture,
list, compare, review, selection, delete and download — to that host, as the
existing snapshot routes do. A remote refusal keeps its real status and
typed reason: a remote `stale_review` answers 409, not a flattened 400.

### Wipe, purge and bundles

- **Wipe** keeps the complete recovery history, the active pointer and any
  legacy snapshot; the wipe response's `data.retained` lists the kept points
  and the audit event records counts and bytes — never NVRAM contents.
- **Purge backups** (or deleting the node or the lab) removes the versioned
  history and the legacy snapshots with it.
- **Bundles** export every versioned point plus an `active: true` marker on
  the selected one (`kind: nvram-recovery-point`,
  `member: artifacts/<node>/nvram-recovery/points/<name>`); legacy-only bundles
  exported before #796 still import unchanged, with no selection. Import
  re-verifies every inner archive in staging: a bundle may mark **at most
  one recovery point per node active**, and duplicate active markers are
  refused. All points are published before any active pointer is written —
  a corrupt export is refused before the new lab's runtime directory is
  created.

### API examples

All routes need lab access; API tokens cover capture, list, download,
compare, delete, review and the token apply flow under `console:config`.

```bash
API=http://<host>:8000
LAB=my-lab.json
NODE=1
AUTH="Authorization: Bearer $TOKEN"

# Capture a point (node stopped) and select it:
curl -X POST "$API/api/labs/$LAB/nodes/$NODE/nvram-recovery-points" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"label": "before upgrade"}'

# List, newest first:
curl -H "$AUTH" "$API/api/labs/$LAB/nodes/$NODE/nvram-recovery-points"

# Compare two points by component hashes:
curl -X POST "$API/api/labs/$LAB/nodes/$NODE/nvram-recovery-points/compare" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"left": "20261224T120000Z-before-upgrade.tar", "right": "20261224T130000Z-after-upgrade.tar"}'

# Download one point's archive:
curl -OJ -H "$AUTH" "$API/api/labs/$LAB/nodes/$NODE/nvram-recovery-points/20261224T120000Z-before-upgrade.tar"

# Delete an inactive point:
curl -X DELETE -H "$AUTH" \
  "$API/api/labs/$LAB/nodes/$NODE/nvram-recovery-points/20261224T120000Z-before-upgrade.tar"

# Review and select a point for the next Saved boot:
DIGEST=$(curl -s -X POST -H "$AUTH" -H "Content-Type: application/json" \
  "$API/api/labs/$LAB/nodes/$NODE/nvram-recovery-points/20261224T120000Z-before-upgrade.tar/restore-review" \
  -d '{}' | jq -r .data.review_digest)
curl -X POST -H "$AUTH" -H "Content-Type: application/json" \
  "$API/api/labs/$LAB/nodes/$NODE/nvram-recovery-points/20261224T120000Z-before-upgrade.tar/restore" \
  -d "{\"review_digest\": \"$DIGEST\"}"
# -> {"outcome": "selected", "next_boot": "Saved"}; start the node with Saved to apply it.

# Token flow: request approval, let the signed-in user decide, then apply:
APPROVAL=$(curl -s -X POST -H "$AUTH" -H "Content-Type: application/json" \
  "$API/api/labs/$LAB/nodes/$NODE/nvram-recovery-points/20261224T120000Z-before-upgrade.tar/restore" \
  -d '{}' | jq -r .data.id)
curl -X POST -H "$AUTH" -H "Content-Type: application/json" \
  "$API/api/labs/$LAB/nodes/$NODE/nvram-recovery-points/20261224T120000Z-before-upgrade.tar/apply-restore" \
  -d "{\"approval_id\": \"$APPROVAL\"}"
```

Downloaded recovery point archives hold the guest's NVRAM bytes and can
contain private device configuration — protect them like credentials.

The `node.nvram_recovery_capture`, `node.nvram_recovery_delete` and
`node.nvram_recovery_restore` audit events record lab/node identity, point
names and digests, review digests and counts — never NVRAM payload or
configuration text. The lab assistant can neither list nor download recovery
points.

## Comparing backups and the stopped disk (#767)

`POST /api/labs/{lab}/nodes/{node}/config-backups/diff` compares a verified
backup archive against a second *source* and reports what changed. The body
names `left_archive` — the **baseline** — and an optional `right_archive`,
the **candidate**; when `right_archive` is omitted or null, the candidate is
the node's own stopped disk. Both archive/archive and archive/disk
comparisons read the node's declared recipe files only.

- **Archives load strictly.** Both sides pass through the same verified
  loader as a download: the manifest contract, member set, per-file byte
  counts and SHA-256 digests must all check out, and a corrupt or tampered
  archive refuses `invalid_backup` before any comparison runs.
- **The disk side is read-only and never published.** The node's effective
  disk (the stopped overlay, else the base image; `no_disk` otherwise) is
  extracted with a read-only guestfish session into a private temporary
  directory that is removed on every outcome — a disk comparison produces no
  archive and writes nothing. A missing required recipe file refuses
  `file_missing`; a missing optional one is simply absent. A running node is
  refused `node_running` (409) before anything touches its disk.
- **Statuses.** Every recipe path in either source appears exactly once, in
  sorted order: `added` (candidate only), `removed` (baseline only),
  `changed` (both, different content digest) or `unchanged`. Each side
  carries its provenance — `fs` (the disk filesystem device), `disk_path`
  (path inside it, wildcards resolved), true `bytes` and `sha256` — and each
  source names its identity: an archive's name, manifest digest, template,
  image, method, consistency and capture stamp, or the disk's source disk,
  template and image (always `stopped-clean`).
- **Bounded text diffs.** A `changed` entry whose both payloads decode as
  strict UTF-8 carries a unified diff headered with each side's disk path.
  Each side's input is capped at 64 KiB (cut at a UTF-8 sequence boundary,
  never mid-character) and the diff itself at 200 lines; either bound sets
  `truncated: true`. Non-UTF-8 payloads report `text: false` with no diff.
  The side metadata always reports the true size and digest regardless of
  the bounds, and neither payload bytes nor diff lines ever reach logs or
  the audit trail.
- **`diff_digest`.** The result's digest canonicalizes both source identities
  and, per file, the path, status and side metadata — stable across
  equivalent runs, and it moves with any content or provenance change.

A node owned by another compute host routes the whole comparison to that
host before anything local is read. On the canvas, the node's right-click
**Config backups…** dialog offers the same comparison: pick a baseline
archive, choose a candidate archive or **stopped disk**, and **Compare**.

## Reviewing and restoring a backup (#767)

### The restore review

`POST /api/labs/{lab}/nodes/{node}/config-backups/{name}/restore-review`
previews exactly what restoring one archive would change. It is a preview:
nothing is written to the guest and nothing is restored. The baseline is the
node's stopped disk, the candidate the archive, and every declared recipe
path in either appears exactly once with one of four actions:

- **`create`** — the archive holds the file, the disk does not.
- **`replace`** — both hold it, with different content digests.
- **`unchanged`** — both hold it, same digest.
- **`disk_only`** — the disk holds it, the archive does not. Informational
  only: **a restore never deletes, and no entry ever carries a delete.**

Entries carry per-side provenance, size and digest plus the archive member —
never payload or diff text. The review also reports:

- **`recipe_mismatch` (422)** — the archive's declared recipe no longer
  equals the node's current `config_backup` recipe, so restoring is refused
  whatever else is acknowledged.
- **Template/image mismatch** — when the archive's template or image differs
  from the node's, the review lists both identities and stays a
  non-executable preview (`acknowledgement_required: true`, executable
  `false`, `review_digest: null`) until the request sets
  `acknowledge_mismatch: true`. The acknowledgement binds into the review
  digest only when a real mismatch exists — acknowledging an exact-match
  review changes nothing.
- **Warnings and effects** — a crash-consistent archive carries an explicit
  warning that its files may not reflect a clean shutdown, and every review
  states that the node must stay stopped while the restore writes, so plan
  for downtime.
- **`review_digest`** — present only on an executable review. It binds the
  lab identity, the baseline disk's identity, the node, the node's current
  template/image, the archive name and raw manifest digest, the recipe, the
  acknowledgement, and every action's per-side target/path/hash metadata —
  any change to the disk, archive, node, lab or acknowledgement digests
  differently.

A running node is refused `node_running` (409) and a node with more than one
effective disk `multi_disk_unsupported`; a node owned by another compute
host routes the whole preview there. On the canvas, **Config backups…** →
**Restore** on an archive runs this review; a template/image mismatch asks
for an explicit acknowledgement before the restore can execute, and a
`stale_review` answer discards the review and loads a fresh one to check
before retrying.

### Executing a reviewed restore

A signed-in session executes with
`POST /api/labs/{lab}/nodes/{node}/config-backups/{name}/restore`, naming the
`review_digest` (64 hex characters) a current review returned. The runtime
recomputes the review against the node's current disk under the node's
lifecycle lock: a missing or invalid digest refuses `review_required` (422),
a digest that no longer matches refuses `stale_review` (409, with the same
reason re-checked again after staging, just before publication), and an
unacknowledged identity mismatch refuses `mismatch_ack_required` (409). A
review with nothing to write answers `unchanged` without touching the disk.

Everything else is staged and verified before the node's real disk changes:

- **Staged QCOW2 only.** The stage is either a byte-for-byte clone of the
  stopped overlay (mode `0600`, fsynced — the original is never modified) or,
  when no overlay exists yet, a fresh qcow2 overlay created against the base
  image, which is only ever opened read-only. The current overlay and the
  base image are never written in place.
- **Only reviewed, verified bytes are written.** Solely `create`/`replace`
  entries write, and only after each entry's archive digest matches the
  verified backup's record for that path. Payloads are materialized into
  private `0600` host temporaries and written by a single writable guestfish
  session that opens only the stage: each file uploads to a unique sibling
  temporary path in its destination directory, receives its metadata there
  and is atomically renamed over the destination.
- **Metadata and resolution.** A replace must match exactly one existing
  regular file across the disk's filesystems and keeps that file's
  uid/gid/mode. A create must resolve to exactly one existing parent
  directory — directories are never created — and the new file lands as
  `root:root` mode `0600`. Zero or several candidates refuse
  `path_resolution_failed` (400); at most one wildcard segment is allowed
  and it must expand uniquely.
- **Read-back verification.** After the writer closes, an independent
  read-only runner re-extracts every written path from the stage; each
  file's size and SHA-256 must equal the verified archive's, else the whole
  restore refuses `verification_failed` (500).
- **Crash-safe publication.** Publishing the stage over the node's effective
  disk is journaled (names only, never payload) through `publish`,
  `rollback` and `cleanup` phases: the original is renamed aside, the stage
  takes its place, then the original is deleted. A failure before
  publication rolls back to the untouched original; a failure during
  post-publication cleanup answers the explicit successful outcome
  `restored_cleanup_pending` and keeps the journal — startup recovery
  finishes the deletion. A journal a crash left behind is converged the next
  time the disk operations recover; a corrupt or impossible journal is
  preserved with every byte it names for an operator, never guessed at.

The `node.config_backup_restore` audit event records the archive name and
digest, the review digest, the action counts and the outcome — never
configuration text.

### Restores requested by API tokens

A personal access token's POST to the restore route does not execute: the
server computes the executable review first and stores a **pending
approval** bound to the exact credential, lab identity and revision, node,
archive and review digest, answering 201 with the approval. A refusal — a
running node, an unacknowledged mismatch, a missing archive — answers
exactly like the direct route and creates nothing. Approvals live in the
controller process, **expire after ten minutes** and are discarded by a
restart.

Deciding is the account's signed-in user's alone (a token never attests its
own approval), from the profile approval panel or
`POST /api/labs/_/config-restore-approvals/{approval_id}/decision`, with an
optional note. Approval re-checks the lab identity, revision and node
identity first; a changed lab consumes the approval as `stale`. The
requesting token then applies it by opaque id —
`POST /api/labs/{lab}/nodes/{node}/config-backups/{name}/apply-restore` with
`{"approval_id": ...}` only — and the runtime re-checks the binding and
recomputes the review under the locks before writing, so a changed disk,
archive or started node consumes the approval stale (409 `approval_stale`)
before anything is written. The apply runs as its own task; a client that
loses the response reads the recorded outcome back from a repeated apply —
which replays it without executing twice — or from the approval's GET route.

## HTTP API

All routes need lab access, and API tokens cover capture, list, download,
diff, restore review and restore request/apply under the same scope as IOL
snapshots (`console:config`):

```text
POST /api/labs/{lab}/nodes/{node}/config-backup                                   # capture now
GET  /api/labs/{lab}/nodes/{node}/config-backups                                  # list, newest first
GET  /api/labs/{lab}/nodes/{node}/config-backups/{name}                           # download the TAR
POST /api/labs/{lab}/nodes/{node}/config-backups/purge                            # purge backups (interactive session only)
POST /api/labs/{lab}/nodes/{node}/config-backups/diff                             # compare: baseline archive vs candidate archive or stopped disk
POST /api/labs/{lab}/nodes/{node}/config-backups/{name}/restore-review            # preview a restore (signed-in session or token)
POST /api/labs/{lab}/nodes/{node}/config-backups/{name}/restore                   # execute (session, review_digest) or request approval (token)
GET  /api/labs/{lab}/nodes/{node}/config-backups/{name}/restore/approvals/{id}    # read one approval (its token, or the account's session)
POST /api/labs/{lab}/nodes/{node}/config-backups/{name}/apply-restore             # apply an approved restore (requesting token only)
POST /api/labs/{lab}/nodes/{node}/nvram-recovery-points                           # capture an IOL/Dynamips NVRAM recovery point, select it
GET  /api/labs/{lab}/nodes/{node}/nvram-recovery-points                           # list recovery points, newest first
POST /api/labs/{lab}/nodes/{node}/nvram-recovery-points/compare                   # compare two points by component hashes
GET  /api/labs/{lab}/nodes/{node}/nvram-recovery-points/{name}                    # download the point's TAR
DELETE /api/labs/{lab}/nodes/{node}/nvram-recovery-points/{name}                  # delete an inactive point
POST /api/labs/{lab}/nodes/{node}/nvram-recovery-points/{name}/restore-review     # preview a selection for the next Saved boot
POST /api/labs/{lab}/nodes/{node}/nvram-recovery-points/{name}/restore            # select (session, review_digest) or request approval (token)
POST /api/labs/{lab}/nodes/{node}/nvram-recovery-points/{name}/apply-restore      # apply an approved selection (requesting token only)
GET  /api/labs/_/config-restore-approvals                                         # the account's restore approvals (interactive session only)
POST /api/labs/_/config-restore-approvals/{approval_id}/decision                  # approve or deny one (interactive session only)
```

A capture answers with a summary: archive name, method, consistency,
captured-at, per-capture file count and bytes, and the manifest digest.
Audit events carry ids, counts and digests — never configuration text. The
lab assistant can neither list nor download backups.

## Lab bundle export and import (#696)

A lab can be exported as one portable `.tar.gz` bundle carrying the lab JSON
plus its platform-held configuration records — never live guest disks or
running state:

- IOL/IOU (`iol-snapshot.tar`) and Dynamips (`dynamips-snapshot.tar`) legacy
  NVRAM snapshots, plus every versioned NVRAM recovery point with an
  `active` marker on the selected one (#796);
- every published configuration backup under `config-backups/`;
- finished startup-config console read/save run records and captures (#438).

`bundle.json` records each artifact's node, kind, method/consistency (or run
status), byte count and SHA-256; versioned recovery points name their archive
member under `artifacts/<node>/nvram-recovery/points/<name>`. Export is
available from the **Export** button on a lab row (or `GET
/api/labs/{lab}/bundle`); API tokens need the `console:config` scope.
Legacy-only bundles exported before #796 still import unchanged; import
verifies every inner recovery archive before the new lab is created.

**Import bundle** on the Labs page (or `POST /api/labs/import-bundle`,
`labs:write` scope) verifies the outer archive, the manifest hashes and every
inner snapshot/backup archive before creating a **new lab identity** — so
importing alongside the original lab never overwrites its runtime state.
A bundle may mark at most one NVRAM recovery point per node active, and
duplicate active markers are refused. Nodes whose template or image changed
since export are annotated in the per-node mapping report shown after
import.

## Host prerequisites

- `libguestfs-tools` on the host running the node (the `guestfish`
  appliance). No guest agent is required.
- On Ubuntu, `/boot/vmlinuz-*` ships root-only (`0600`); the appliance is
  built as the service user and needs them readable:
  `sudo chmod 0644 /boot/vmlinuz-*`. Kernel upgrades restore the
  restriction — re-apply after upgrading the host kernel.
