# Versioned NVRAM recovery points design

- Issue: #796
- Date: 2026-12-24
- Status: Approved design; awaiting written-spec review
- Runtimes: IOL/IOU and Dynamips

## 1. Purpose

Extend the existing single-slot NVRAM snapshots into named, verified recovery
points. Operators can retain configuration history, compare opaque NVRAM by
hash, and explicitly select an earlier point for a `Saved` boot without changing
ordinary boot behavior.

This is configuration history, not a running-VM checkpoint system. QEMU disk
backups/restores remain owned by #428/#767. Text diffs of opaque NVRAM and
automatic restoration on ordinary boot are out of scope.

## 2. Existing behavior that must survive

- IOL capture reads the canonical native `nvram_<application-id>` file and
  atomically publishes `iol-snapshot.tar`.
- Dynamips capture reads its ROM/NVRAM and optional ROM-monitor variables and
  atomically publishes `dynamips-snapshot.tar` with per-file hashes.
- A `config: Saved` start validates and materializes the explicitly captured
  snapshot into a private workspace. An ordinary start does not restore it.
- Capture requires a stopped node. A failed capture retains the previous
  snapshot and does not modify active guest NVRAM.
- Wipe retains platform-held configuration artifacts by default. Explicit
  purge, node deletion, and lab deletion remove them.
- Lab bundles and cluster placements carry the existing snapshots.
- Existing labs and bundles must remain readable without an eager migration or
  loss of their current snapshot.

## 3. Chosen architecture

Use self-contained, immutable recovery-point archives and one atomic active
pointer in the existing node work directory:

```text
<node-work-dir>/
├── iol-snapshot.tar                 # optional pre-#796 fallback
├── dynamips-snapshot.tar            # optional pre-#796 fallback
└── nvram-recovery/
    ├── active.json
    └── points/
        ├── 20261224T120000Z-before-upgrade.tar
        └── 20261224T130000Z-after-upgrade.tar
```

The active pointer contains only the pointer schema version, archive name, and
whole-archive SHA-256. It deliberately contains no lab identity, so a bundle can
be imported under a fresh lab id. Restore reviews bind the current lab and node
identity separately.

This avoids dual publication of a legacy latest copy and avoids a database
catalog that would be difficult to keep consistent across cluster hosts and
portable bundles.

### 3.1 Names and labels

- A capture may include an optional label of 1–64 ASCII letters, digits,
  spaces, `.`, `_`, or `-` after trimming.
- Archive names use `yyyyMMddTHHmmssZ[-slug][-N].tar` in UTC. The slug is a
  lowercase alphanumeric/hyphen projection of the label, capped at 32 chars.
- Names collide only through explicit `-2`, `-3`, … suffixes; capture never
  overwrites an existing point.
- Imported legacy points receive a `-legacy` slug.
- The synthetic legacy list entry uses its real legacy filename.
- Versioned names fullmatch
  `^\d{8}T\d{6}Z(?:-[a-z0-9]+(?:-[a-z0-9]+)*)?\.tar$`; the two exact legacy
  filenames are accepted only for the synthetic fallback. All route and
  filesystem consumers apply this allowlist. Paths, separators, traversal,
  symlinks, and partial names are rejected.

### 3.2 Bounds

- At most 64 recovery points per node, including a synthetic legacy point.
  Capture at the limit is refused; no automatic pruning is performed.
- Native members retain runtime-specific nonempty size limits, with a common
  hard ceiling of 32 MiB per member and 100 MiB per archive.
- Manifests are capped at 64 KiB. Archives contain only `manifest.json` and the
  declared `files/…` regular members.
- Pointer, manifest, archive, member-count, decompression, and digest checks are
  mandatory before download, comparison, restore review, boot materialization,
  or bundle publication.

## 4. Archive and manifest contract

New captures use a common archive schema for both runtimes. Dynamips legacy
manifests remain accepted by the legacy reader; they are not silently treated as
the new common schema.

`manifest.json` has this logical shape:

```json
{
  "version": 1,
  "kind": "nvram-recovery-point",
  "name": "20261224T120000Z-before-upgrade.tar",
  "label": "before upgrade",
  "captured_at": "2026-12-24T12:00:00Z",
  "legacy_source": false,
  "lab_id": "source-lab-uuid",
  "node": {
    "id": 1,
    "name": "R1",
    "type": "iol",
    "template": "iol-l3",
    "image": "i86bi_Linux-L3-..."
  },
  "runtime": {
    "platform": null,
    "application_id": 1,
    "vm_name": null,
    "vm_id": null
  },
  "files": [
    {
      "name": "nvram_00001",
      "member": "files/nvram_00001",
      "component": "nvram",
      "bytes": 262144,
      "sha256": "<64 lowercase hex>"
    }
  ]
}
```

Unknown manifest keys and unknown archive members are rejected. The archive name
must equal the manifest name. Node type is `iol`, `iou`, or `dynamips`; `iol` and
`iou` are compatible aliases, while Dynamips is a different runtime family.

Runtime requirements:

- IOL/IOU: exactly one `nvram` component; `application_id` and native filename
  must agree and use the existing canonical IOL rules.
- Dynamips: `platform` and `vm_name` are required; `vm_id` is optional.
  Components are `rom`, `nvram`, and optional `rommon_vars`, with at least one of
  `rom` or `nvram`. Existing platform, VM-name, and native-member rules apply.
- Component keys are unique within an archive. Comparison uses `component`, not
  host-specific native filenames.

Whole-archive SHA-256 is calculated from the stored bytes. Manifest SHA-256 is
calculated from the exact manifest bytes for review/approval projections.

### 4.1 Verified archive objects

A runtime-neutral store will own names, pointer publication, listing, deletion,
and safe file opening. Small IOL and Dynamips adapters will own native source
discovery, archive encoding/decoding, compatibility, and private-workspace
materialization.

The store returns a verified archive object containing an owned file handle,
manifest, whole-archive digest, and validated component descriptors. Callers
must use that same verified object through materialization; they must not
resolve a name, validate one file, and later reopen a potentially different
active selection.

## 5. Legacy compatibility

### 5.1 Read fallback

If `nvram-recovery/active.json` does not exist, the runtime reads the existing
legacy snapshot exactly as before. Listing presents a valid legacy snapshot as
one synthetic active recovery point marked `legacy: true`.

An existing but invalid active pointer is an error and must not fall back to a
stale legacy archive. If no pointer exists, a missing legacy snapshot means the
node has no recovery points; an invalid legacy snapshot is reported as invalid.

List returns per-point validity so one corrupt inactive archive does not hide
the remaining history. Download, compare, restore, and `Saved` boot always
refuse invalid selected archives.

### 5.2 Lazy import

No startup migration or read-time mutation is performed.

Before the first successful versioned capture, a valid legacy fallback is
re-encoded into the common archive schema and added as an inactive legacy
point. The original legacy file remains untouched as a rollback/compatibility
artifact. Once an active pointer exists, that ignored legacy file is not listed
or exported again.

A synthetic legacy point is already the active fallback, so reviewed selection
of that point is an idempotent `already_selected` operation. It neither imports
the archive nor creates a pointer. Legacy import occurs only during the first
versioned capture, before a different point becomes active.

### 5.3 Legacy API archive format

The existing `iol-snapshot` and `config-snapshot` POST routes become capture
aliases that create and select a versioned point.

Their GET routes continue returning the runtime-native legacy archive format
for the active point, reconstructed from verified components when necessary.
The new recovery-point GET route returns the self-contained common archive.
This preserves existing API consumers while making versioned downloads
portable.

## 6. Capture and selection semantics

### 6.1 Capture

Under the node lifecycle lock:

1. Resolve and authorize the current node and compute host.
2. Reuse existing runtime/source liveness checks and require a stopped node.
3. Lazily import a valid legacy fallback, if present.
4. Read native source files without writing to them and build the common
   archive in a temporary file in `points/`.
5. Set mode `0600`, flush and fsync, publish without overwrite, and verify the
   stored archive by reopening it and checking every member hash.
6. Atomically publish `active.json` naming the new archive and its digest.

The newly captured point becomes active, preserving current latest-snapshot
behavior. Failure before new-point publication leaves prior points and active
NVRAM untouched. Failure after archive publication but before pointer
publication leaves a valid inactive point, preserves the previous selection,
and returns an error so the operator can retry or explicitly select it.

Capture never writes through the native NVRAM source and never changes the
node's `config` extra.

### 6.2 Active pointer

`active.json` is a regular private file written through a same-directory
temporary file, fsync, and atomic replace. Readers reject symlinks, unknown
keys, invalid names/digests, missing archives, and digest mismatches.

Capture, delete, restore, wipe, purge, bundle import, and `Saved` start hold the
same per-node lifecycle serialization as existing snapshot operations.

### 6.3 Delete and purge

- Individual deletion is allowed only for inactive points.
- Deleting the active point returns `409 active_point`; the operator must first
  select another point or use explicit purge.
- Deletion never touches current guest NVRAM or legacy fallback files.
- Wipe retains the complete `nvram-recovery/` directory and any legacy fallback
  files while removing runtime workspaces and temporary capture files.
- Explicit purge and node/lab deletion remove versioned history, pointer,
  legacy snapshots, and temporary files.

## 7. Hash-level comparison

`POST …/nvram-recovery-points/compare` accepts exactly `left` and `right` point
names. Both archives are fully verified before comparison.

For each union of component keys, return:

- `added`, `removed`, `changed`, or `unchanged`;
- component/native name and role metadata;
- left/right byte counts and SHA-256 values.

No NVRAM payload or decoded configuration text appears in the response, logs,
or audit records.

## 8. Reviewed restore/select

### 8.1 Meaning of restore

For NVRAM, restore is an explicit selection for a subsequent `Saved` boot. It
does not rewrite the current guest files and does not change ordinary start
behavior. The response and UI state `next_boot: "Saved"`.

To recover configuration A after configuration B:

1. Stop the node.
2. Review and select A with its exact review digest.
3. Start with the documented explicit `Saved` workflow.
4. The runtime materializes A into a fresh private workspace.

### 8.2 Review inputs and projection

`POST …/{name}/restore-review` accepts only `acknowledge_mismatch`.

The server computes a projection containing:

- Current lab/revision and stable node identity.
- Current node name/type/template/image and runtime compatibility.
- Selected archive name, archive/manifest digests, label, and capture time.
- Current active archive name/digest, if any.
- Current stopped guest component sizes/hashes, read without publishing a
  recovery point.
- Per-component `create`, `replace`, or `unchanged` actions and omitted
  optional components.
- A downtime/apply explanation: selection is immediate while stopped; guest
  state changes only on the next explicit `Saved` start.
- Compatibility warnings and whether acknowledgement is required.
- A random-free SHA-256 review digest over the canonical projection.

Template or image drift requires `acknowledge_mismatch=true`. Runtime-family
mismatch and Dynamips platform mismatch are hard refusals. Original lab/node
provenance in an imported archive is informational and does not prevent a
compatible bundle import from being selected.

### 8.3 Apply

`POST …/{name}/restore` accepts the point's `review_digest` and the same
acknowledgement flag. Under the lifecycle lock the service:

1. Re-reads the node, runtime state, current guest component hashes, active
   pointer, and selected archive.
2. Recomputes the review and compares its digest using constant-time equality.
3. Refuses running targets, stale reviews, changed archives/current state,
   missing acknowledgement, and incompatible targets before mutation.
4. Atomically publishes the exact selected name and whole-archive digest. An
   already-active synthetic legacy selection returns `already_selected`
   without creating a pointer or modifying any file.

Selecting the already-active archive is an idempotent `already_selected`
success. Otherwise the outcome is `selected`. Neither outcome starts the node
or edits its `config` extra.

Suggested typed statuses are `404` for an unknown point, `409` for running,
stale-review, acknowledgement, or active-delete conflicts, `422` for an
unsupported/incompatible runtime, `413` for bounds, and the existing cluster
error mapping for compute-host failures.

## 9. `Saved` boot integration

Only the explicit `Saved` path calls the recovery-point resolver.

- With an active pointer, validate and materialize the selected common archive.
- Without a pointer, use the legacy reader and legacy archive unchanged.
- IOL retains its application-id ownership/conflict checks and writes the
  verified native NVRAM into a fresh `.saved-…` workspace.
- Dynamips retains platform checks and writes verified components under the
  current VM name into a fresh `.dynamips-saved-…` workspace.
- Imported source provenance does not become a host path. Materialization uses
  validated component data and current runtime names only.
- Ordinary starts never select, import, or materialize recovery points.

## 10. HTTP, scopes, approvals, and audit

New routes below `/api/labs/{lab_path}/nodes/{node_id}`:

```text
POST   /nvram-recovery-points
GET    /nvram-recovery-points
POST   /nvram-recovery-points/compare
GET    /nvram-recovery-points/{point_name}
DELETE /nvram-recovery-points/{point_name}
POST   /nvram-recovery-points/{point_name}/restore-review
POST   /nvram-recovery-points/{point_name}/restore
POST   /nvram-recovery-points/{point_name}/apply-restore
```

Specific routes are registered before the parameterized download route.
Request schemas forbid unknown fields. Download uses `application/x-tar`, an
attachment filename, and `Cache-Control: private, no-store`.

- Read/list/download use the existing `console:config` read scope.
- Capture/compare/review/restore/apply/delete use its existing write/action
  scope, following the current config-backup conventions.
- Session users execute reviewed restore directly.
- A personal access token restore creates a pending approval instead of
  executing. Extend the existing in-process config-restore approval store with
  `operation: "nvram_restore"` and an NVRAM metadata projection rather than
  creating a second approval queue.
- The account's signed-in user lists and decides requests. Only the requesting
  token can apply by opaque approval id.
- Apply rechecks the review under lock, consumes stale approvals before
  mutation, records deterministic outcomes, and replays a repeated apply
  without selecting twice.
- Approval expiry, actor/credential binding, lab revision/identity binding, and
  metadata-only responses follow #767.

Audit capture, delete, restore/select, purge, and approval decisions with
existing node context plus point names, digests, outcome, and counts. Never log
native NVRAM bytes or configuration text.

## 11. Cluster behavior

Remote-placed nodes execute capture, list, open/download, compare metadata,
delete, review, and restore on their compute host under the same lifecycle
lock. The controller routes by current placement and preserves typed agent
errors.

Binary archive streaming remains bounded and validated on the owning host.
Comparison and review responses contain metadata only. Bundle export may stream
each verified archive through the existing agent mechanism.

## 12. Bundle behavior

The existing bundle schema remains version 1 with an additive artifact kind
`nvram-recovery-point`:

- One artifact per versioned point, with the existing outer member SHA-256 and
  an `active: true` marker on at most one point per node.
- A lab with only a legacy snapshot exports exactly as before.
- Once versioned history exists, ignored legacy duplicate files are omitted.
- Old bundles containing only `iol-snapshot` or `dynamips-snapshot` import as a
  legacy fallback with no pointer.
- New bundles stage and verify every outer hash and every inner common archive
  before publishing any node artifacts.
- Import publishes all points first and the active pointer last. Missing,
  duplicate, or digest-mismatched active markers are rejected.
- Original manifest provenance is retained; compatibility warnings are
  calculated against the imported lab's current node/template/image/platform.
- Bundle import all-or-nothing staging and fresh lab identity behavior remain
  unchanged.

Older servers that do not know the additive artifact kind will reject rather
than silently drop history.

## 13. Frontend

Add a typed `nvramRecoveryPoints` service and a focused
`NvramRecoveryDialog.svelte` rather than extending the QEMU-specific backup
dialog with unrelated disk logic.

The dialog provides:

- Optional-label capture and busy/error states.
- Point name/label, timestamp, size, component count, validity, legacy marker,
  and active badge.
- Versioned archive download.
- Two-point selection and metadata-only comparison.
- Inactive-point deletion with confirmation; active-delete errors surfaced.
- Restore review, compatibility warnings, mismatch acknowledgement, exact
  digest submission, and token-approval status where applicable.
- Persistent guidance that selection affects the next explicit `Saved` boot.

The existing Save/Export menu actions remain shortcuts for capture and
runtime-native active-point download. A new Recovery points action opens the
history dialog. The dialog follows existing modal focus, keyboard, accessible
name, error, dark/light, and narrow-viewport patterns.

The shared approval panel renders `nvram_restore` using component metadata and
never attempts to display binary diffs.

## 14. Documentation

Update:

- `docs/reference/node-config-backup.md` with storage/archive compatibility,
  version history, comparison, reviewed selection, API, bundle, and wipe/purge
  behavior.
- `docs/user-guides/lab-lifecycle.md` with the IOL/Dynamips A → B → select A →
  `Saved` boot workflow and its distinction from ordinary start.
- Relevant token/approval and bundle reference sections.
- The untracked `AGENTS.md` live-check recipe after live verification, without
  committing environment-specific details.

## 15. Testing and acceptance evidence

### 15.1 Hermetic backend tests

Write failing tests first for each implementation unit:

- Common archive validation, unknown/missing keys and members, limits, unsafe
  paths/symlinks, digest mismatches, names/labels, and collision handling.
- IOL and Dynamips common round-trips and native legacy reads/writes.
- Legacy synthetic listing, lazy import, invalid-pointer no-fallback behavior,
  and old snapshot/`Saved` boot compatibility.
- Atomic capture, no-overwrite, read-back verification, inactive-point result
  after pointer failure, and prior-state preservation on every failure stage.
- Active pointer validation and idempotent selection.
- Inactive delete, active-delete refusal, wipe retention, and purge.
- Hash comparison across added/removed/changed/unchanged components.
- Review digest stability, current-state/archive staleness, mismatch
  acknowledgement, hard incompatibility, running refusal, and no guest writes.
- Legacy and new routes, streaming shapes, scopes, assistant/API enumeration,
  and metadata-only audit records.
- Token request/decision/apply/replay/expiry/stale behavior for NVRAM without
  regressing QEMU config restore approvals.
- Cluster success/error routing and remote streaming.
- Old/new bundle round-trips, active marker validation, corruption staging,
  and fresh-lab compatibility warnings.

Run the existing IOL, Dynamips, wipe, bundle, API-token, MCP, cluster, config
restore, and route tests as regression suites, then the full backend suite.

### 15.2 Frontend tests and QA

- Typed client success/error and binary download tests.
- Dialog capture/list/compare/delete/review/restore/token-approval states.
- Legacy Save/Export shortcuts and menu/dialog integration.
- Approval panel NVRAM rendering.
- `npm run check`, `npx vitest run`, and `npm run build`.
- Sandbox browser QA in dark, light, and 390 px layouts, including keyboard and
  dialog focus behavior.

### 15.3 Independent review and CI

A separate agent performs spec/implementation quality review. Findings are
fixed before PR. The PR is rebased on fresh `origin/main`, and merge waits for
reported green checks on the exact head SHA.

### 15.4 Live acceptance

After merge and test-host deployment, use disposable `zz-…` labs for both IOL
and Dynamips:

1. Configure and save A, stop, and capture point A.
2. Configure and save B, stop, and capture point B.
3. Compare A/B and verify component hashes distinguish them.
4. Review/select A, start through explicit `Saved`, and verify the guest
   returns to A.
5. Verify ordinary start alone never materializes a newly selected point.
6. Download archives and independently verify archive and component hashes.
7. Verify legacy snapshot compatibility, wipe retention, explicit purge,
   bundle export/import history and active selection, and running/corrupt/
   stale-review refusals.
8. Confirm metadata-only audit records, no temporary workspaces or capture
   files left behind, and complete lab/lock/scratch cleanup.

Close #796 only with these results and links to the merged PR and live evidence.

## 16. Explicit non-goals and deferred work

- No text decoding or text diff of Cisco NVRAM.
- No running-IOL/Dynamips memory checkpoint or automatic NVRAM capture.
- No automatic restore on ordinary boot.
- No QEMU disk or whole-VM checkpoint changes.
- No generic per-image/release recipe matcher.
- No container recovery-point tier.
- No automatic retention pruning; operators explicitly delete or purge.
