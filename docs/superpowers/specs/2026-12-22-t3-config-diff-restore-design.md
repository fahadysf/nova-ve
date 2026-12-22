# T3 configuration diff and reviewed restore design (#767)

## Context

The T3 capture side is shipped: QEMU configuration backups contain a versioned
manifest and hash-addressed files, with filesystem and resolved-path
provenance. Issue #767 closes the lifecycle loop by comparing those archives
and restoring one into a stopped, single-disk QEMU node without exposing the
base image or the current boot disk to an in-place write.

This design covers archive diff, stopped-disk diff, crash-safe restore,
reviewed token approval, browser workflows, and the live VyOS round-trip.
Running-node restore, whole-VM/multi-disk checkpoints, automatic restore on
start, boot-time text injection, T4 day0 media, and container restore remain
out of scope.

## Architecture

Keep capture, comparison, and writable restore behind separate interfaces:

- `node_config_backup.py` owns archive identity and verified reading. Its new
  verified loader is shared by download, diff, and restore.
- `node_config_diff.py` compares two verified file sets and bounds text output.
- `node_config_restore.py` stages and verifies a replacement boot disk through
  an injectable guestfish writer.
- `node_disk_ops.py` publishes an already verified stage using its managed
  disk identity and startup-recovery journal. It does not parse archives or
  run guestfish.
- `NodeRuntimeService` remains the orchestration seam: lifecycle locking,
  current template/recipe resolution, running-state checks, and cluster
  routing stay there rather than in the pure engines.

Cluster-placed nodes run diff-against-disk and restore on their compute agent.
Archive-to-archive diff may run wherever the verified archives are available;
the API behavior is the same for local and remote nodes.

## Verified archive reading

`read_config_backup_archive(work_dir, name)` returns a private in-memory or
spooled representation containing the manifest, raw manifest SHA-256, and file
payloads keyed by declared recipe path. It enforces all of these rules before
returning content:

1. The archive name and filesystem permissions pass the existing publication
   rules; symlinks and traversal are refused.
2. The tar contains exactly one regular `manifest.json` and the declared
   regular file members. Duplicate, unknown, missing, non-regular, or unsafe
   members are corrupt input.
3. The manifest has a supported version and valid node/template/image,
   consistency, recipe, and per-file fields. Recipe paths pass the same
   validation as template loading.
4. Every required recipe file is present. Optional files may be absent.
5. Every payload's byte count and SHA-256 match its manifest entry.

Payload reads are bounded by the recipe's 16-file limit, 16 MiB per file, and
64 MiB aggregate. Exceeding one is `invalid_backup`, never an unbounded
allocation. Existing download uses the same verifier before it rewinds and
streams the archive.

An invalid archive produces a clear `invalid_backup` error naming the archive,
without returning configuration text. Audit and log records contain the
archive name and digests only.

## Diff model

The diff endpoint accepts a left archive and either a right archive or the
current stopped boot disk. The left side is the baseline and the right side is
the candidate:

- `added`: present only in the candidate;
- `removed`: present only in the baseline;
- `changed`: present on both sides with different SHA-256;
- `unchanged`: present on both sides with the same SHA-256.

Files are keyed by declared recipe `path`, not resolved `disk_path`. Each entry
contains the status and, for each side that has the file, `fs`, `disk_path`,
byte count, and SHA-256. Source summaries carry archive name, manifest digest,
capture consistency, template and image, or the stopped disk's identity.

For archive-against-disk, the engine extracts the current recipe files from
the stopped effective boot disk into a private temporary directory. It does
not publish a backup. Running nodes are refused with `node_running`.

Unified text diffs are produced for changed UTF-8 text files. Inputs are capped
at 64 KiB per side and output at 200 diff lines per file; invalid UTF-8 is
reported as binary. Responses carry `text: false` or explicit `truncated`
flags, so clients never mistake a bounded rendering for the complete file.
Configuration text is response data for an authorized caller only and is never
written to audit records or logs.

## Restore semantics

Restore is available only to a stopped QEMU node whose effective layout has
exactly one attached disk and whose current template has a `config_backup`
recipe. Multi-disk restore is `multi_disk_unsupported`; running restore is
`node_running`.

The archive's declared recipe must equal the node's current recipe. A recipe
mismatch is always refused. Template or image mismatch is allowed only when
the request explicitly acknowledges it; the review displays both identities.
Capture consistency is shown as a warning for `crash-consistent` archives.

Restore writes every file present in the archive and leaves disk-only files
unchanged. In particular, an optional file absent from the archive is never a
deletion instruction. The review uses restore actions derived from the
current-disk/archive comparison:

- `create`: the archive file has no current target;
- `replace`: the target exists with a different hash;
- `unchanged`: the target already has the archive hash.

Disk-only entries are informational and have no restore action.

Wildcard resolution uses the capture filesystem-root rules. An existing unique
file wins. For a file being created, the wildcard parent and remaining parent
directory must resolve to exactly one candidate on the staged disk. Zero or
multiple candidates are refused. Archived `disk_path` is provenance, not a
path blindly reused on a different image.

### Staging and verification

1. Verify the archive completely before creating a stage.
2. Under the node lifecycle lock, re-check stopped state, node identity,
   single-disk layout, current recipe, compatibility acknowledgement, and the
   reviewed current-file hashes.
3. Copy the current QCOW2 overlay to a new temporary file in the same private
   work directory, preserving its backing-file relationship. If no overlay
   exists, create a new QCOW2 overlay against the resolved base image. No
   writable session ever opens the current overlay or a base image.
4. Mount only the stage read-write. Upload each archive payload to a temporary
   guest path in the destination directory, then rename it over the staged
   target. Parent directories must already exist; restore does not invent a
   directory tree.
5. For a replaced file, read its staged `uid`, `gid`, and mode before upload
   and re-apply them afterward. A created file is explicitly set to
   `root:root`, mode `0600`. Document this rule.
6. Close the writable session, reopen the stage read-only, and verify every
   `create`/`replace` payload's SHA-256. Delete the stage on any failure. The
   active boot disk remains untouched throughout these steps.

### Crash-safe publication

Add a `config-restore` journal variant to the #701 `disks-op.json` recovery
protocol. The journal contains only confined relative names for the target,
verified stage, and rollback, plus its phase. It does not contain configuration
content.

Publication runs under the lifecycle lock after staging succeeds:

1. Write and sync the journal's `publish` phase.
2. If a target exists, rename it to the rollback name.
3. Rename the verified stage to the target and sync the directory. Managed
   disk IDs, presentation symlinks, and `extras.disks` do not change.
4. Mark the journal `cleanup`, remove the rollback and stage if still present,
   then remove the journal.

The QEMU start path, for both legacy and managed layouts, recognizes this
journal before materializing disks. If the target is absent and the verified
stage exists, recovery completes the rename. If completion is impossible and
the rollback exists, recovery restores the rollback. Once a target exists,
recovery performs only cleanup. Therefore an interrupted operation converges
to either the original boot disk or the fully verified replacement, never a
partially written disk.

A post-publication cleanup failure is reported as
`restored_cleanup_pending`, with the journal retained for startup recovery;
it is not reported as a rollback or as an untouched original disk.

## Review digest and HTTP API

Routes sit beside the existing node config-backup routes:

```text
POST config-backups/diff
POST config-backups/{backup_name}/restore-review
POST config-backups/{backup_name}/restore
GET  config-backups/{backup_name}/restore/approvals/{approval_id}
POST config-backups/{backup_name}/apply-restore
GET  /labs/_/config-restore-approvals
POST /labs/_/config-restore-approvals/{approval_id}/decision
```

The diff body has `left_archive` and optional `right_archive`. Omitting
`right_archive` selects the stopped current disk. The response includes a
`diff_digest`: SHA-256 of canonical source identities and per-file status,
path, resolved location, size, and content digest metadata. Text lines are not
part of this digest.

The restore-review body and interactive restore body contain
`acknowledge_mismatch` (default `false`); the restore body additionally
contains `review_digest`. Review always returns the compatibility warnings and
restore-action summary. When acknowledgement is required but absent, it
returns `executable: false` and no digest. Otherwise it returns
`executable: true` and a `review_digest`: SHA-256 of canonical lab/node
identity, current template/image, archive manifest digest, current recipe,
acknowledgement, restore actions, and exact target/content hashes. It contains
no line-diff text. The UI repeats the review with acknowledgement enabled when
required, then submits that executable digest.

The server recomputes the review immediately before staging and again under
the lifecycle lock. Any change returns `stale_review`; clients must render a
fresh review. A restore request without a digest is `review_required`.

All routes require lab access and the `console:config` token scope. The lab
assistant is denied diff and restore capabilities.

## Token approval

A personal access token calling the restore route creates a review request
instead of executing it. A focused restore-approval store follows the wipe
approval lifecycle without refactoring the existing wipe store:

- pending → approved/denied/expired/stale → applying → applied;
- ten-minute expiry, bounded in-process storage, and retained apply outcomes;
- binding to actor, token credential, lab identity and revision, node identity,
  archive name and manifest digest, recipe, review digest, mismatch
  acknowledgement, and observed stopped state;
- signed-in decision routes for the same account, with lab access re-checked;
- apply only by the requesting token, one execution, replay of the recorded
  result, and `409` for pending, denied, expired, stale, or concurrent apply.

The approval summary contains node name/state, current and archived
template/image, archive name and digest, consistency, restore-action counts,
per-file paths and digests, mismatch acknowledgements, and downtime effects.
It does not retain line-diff text or payloads. Apply recomputes the review;
any archive, lab, node, recipe, disk-file, or running-state change makes the
approval stale before a stage is published.

The main audit event is `node.config_backup_restore`, with request and outcome
records carrying IDs, digests, action counts, approval ID, and outcome only.
Approval decision audits follow the same redaction rule.

## Browser workflows

Add a focused `ConfigBackupsDialog.svelte` and service/types rather than
expanding canvas markup with archive and diff rendering. A **Config backups…**
node-menu action appears for templates with `snapshot: disk`.

The dialog:

- lists published archives newest first and downloads them;
- compares two selected archives, or an archive with the current disk when
  stopped;
- renders status counts, per-file provenance and bounded text diffs with
  truncation labels;
- enables **Restore…** only for stopped, supported single-disk nodes;
- shows a restore review with create/replace/unchanged actions, downtime and
  crash-consistency warnings, and template/image mismatch acknowledgement when
  required;
- submits the returned review digest and refreshes node/disk state after a
  successful restore.

Extend the existing profile approval panel with a restore operation and its
archive/digest summary. Use existing dialog, loading, error, dark/light theme,
and narrow-viewport patterns.

## Errors and security

Use typed errors with stable reasons: `invalid_backup`, `node_running`,
`multi_disk_unsupported`, `config_backup_unsupported`, `recipe_mismatch`,
`mismatch_ack_required`, `path_resolution_failed`, `verification_failed`,
`review_required`, `stale_review`, and the approval reasons above. Missing
nodes/archives are `404`; unsupported layouts and recipes are `422`; running,
stale, and acknowledgement refusals are `409`; host tool failures use the
existing backup `5xx` conventions.

No restore path issues guest console commands or boot-time text pushes.
Writable guestfish receives only the staged path and command-stream-safe guest
paths. Host temporary files use private permissions and are removed on every
pre-publication failure. No configuration content appears in exceptions,
audit details, operation records, or cluster results.

## Testing and delivery

Deliver the implementation in three sequential stages within the #767 design:

1. **Verified reading and diff:** archive corruption cases, all four statuses,
   archive/disk extraction, UTF-8/binary handling, bounds, API/scope/cluster
   tests.
2. **Restore and approval:** stopped VyOS recipe staging, wildcard create and
   replace, metadata preservation, archive/recipe/mismatch guards, hash
   failure leaving the original byte-identical, journal interruption and
   recovery, running/multi-disk refusal, token request/decision/apply/replay,
   cluster execution, and audit redaction.
3. **UI, docs, and live proof:** dialog and approval-panel tests, complete
   backend/frontend suites, build, independent review, and docs checks.

The live disposable VyOS test saves config A, captures A, saves config B,
captures B, diffs A/B and A/current-disk, restores A, starts the guest, and
verifies an A-specific configuration value through the console. Repeat with a
crash-consistent archive. Confirm the base image is unchanged, the previous
overlay survives pre-publication failures, no restore scratch remains after
cleanup, and audit records contain no configuration text.

Update `docs/reference/node-config-backup.md` and
`docs/user-guides/lab-lifecycle.md` with diff direction, consistency and
mismatch warnings, downtime, ownership/mode behavior, approval flow, and
recovery semantics. Run the denylist docs check from the worktree root.

## Acceptance criteria

- Verified archive/archive and archive/stopped-disk diffs report all statuses
  and bounded text output while refusing corrupt archives.
- Reviewed restore on a stopped single-disk QEMU node stages, writes, and
  hash-verifies a disposable overlay before crash-safe publication; every
  pre-publication failure preserves the active boot disk.
- Existing file ownership/mode is preserved and created-file behavior is
  documented.
- Running and multi-disk restores are refused; stale reviews and approvals
  cannot execute.
- Token restore requires signed-in approval and audit/log records never carry
  configuration text.
- The browser supports archive listing, comparison, download, and reviewed
  restore with explicit warnings.
- The live VyOS A/B/restore-A boot test and all project verification pass.
