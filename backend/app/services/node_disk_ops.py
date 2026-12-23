# SPDX-License-Identifier: Apache-2.0

"""#701 Lane 2: legacy-to-managed disk migration and mutating disk operations.

A node's managed layout (``extras.disks``, #701 Lane 1) is data; this module
turns requests that change it into safe, crash-recoverable operations:

* ``migrate`` records a legacy node's effective plan as a layout, renaming its
  overlay files to ``<disk-id>.qcow2`` behind presentation symlinks, so the
  node's QEMU command line is byte-for-byte what it was before;
* ``move``/``swap``/``detach``/``attach``/``add``/``grow``/``delete`` reshape
  a managed layout, one disk identity at a time.

Every operation follows the same protocol, driven by the route:

1. :meth:`NodeDiskOperations.begin` — under the node lifecycle lock, in a
   worker: the running refusal, recovery of a journal a crash left behind,
   legacy auto-migration, validation and an argv pre-flight of the resulting
   layout, then the journal write and the non-destructive file steps.
2. The route — under the lab file lock — persists the resulting layout in
   ``extras.disks`` (this layer never writes ``lab.json``).
3. :meth:`NodeDiskOperations.finish` — again under the lifecycle lock — runs
   the destructive cleanup and removes the journal, then reports the
   inventory.

The work-directory journal (``disks-op.json``) is what makes a crash safe:
non-destructive steps land before the metadata, destructive ones after it, so
a node is bootable at every point of the sequence — the argv follows
``extras.disks``, which changes only between the two. Recovery converges from
whatever phase the journal names; :func:`recover_disks_journal` is also called
from the common QEMU start path, files-only, so a node left mid-operation
still boots. A configuration restore (#767) journals the same way with a
``config-restore`` kind — confined names, no payload, no metadata phase: its
publication is the whole operation, and recovery converges it outright.
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid as uuid_module
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.schemas.node import MAX_DISK_SLOT, QEMU_DISK_BUSES, validate_disks
from app.services.node_runtime_service import (
    NodeRuntimeError,
    NodeRuntimeService,
    _QEMU_BUS_RANK,
    _QEMU_SINGLE_OVERLAY_NAME,
    _disk_backing_relative,
    _extra_str,
    _node_extras,
    _qemu_first_disk,
    discover_qemu_media,
    disk_layout_from_extras,
    disk_link_name,
    node_disk_inventory,
    plan_disks_from_layout,
    plan_qemu_disks,
    qemu_boot_disk_overlay,
)

#: The journal file, in the node's work directory.
DISKS_JOURNAL = "disks-op.json"

#: The operations this module implements.
DISK_OPS = ("migrate", "move", "swap", "detach", "attach", "add", "grow", "delete")

#: The phases a config-restore journal advances through. ``rollback`` is the
#: durable intent to put the original back after a failed publication; a
#: journal at that phase is never completed by publishing the stage.
_CONFIG_RESTORE_PHASES = ("publish", "rollback", "cleanup")

#: The rollback file's name prefix; the journal keeps the unique full name.
_CONFIG_RESTORE_ROLLBACK_PREFIX = ".config-restore-rollback-"

#: Journal phases, in the order an operation advances through them.
_JOURNAL_PHASES = ("files", "metadata", "cleanup", "done")

_RUNNING_MESSAGE = "Stop the node before changing its disks."


class DiskOpError(Exception):
    """A typed refusal from a mutating disk operation.

    ``code`` is the HTTP status the route answers with, ``reason`` a
    machine-readable cause (``node_running``, ``layout_boundary``,
    ``cluster_managed``, ``layout_invalid`` …).
    """

    def __init__(self, code: int, message: str, *, reason: str | None = None):
        super().__init__(message)
        self.code = code
        self.reason = reason


# -- journal plumbing ---------------------------------------------------------


def _read_journal(work_dir: Path) -> dict[str, Any] | None:
    path = work_dir / DISKS_JOURNAL
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_journal(work_dir: Path, payload: dict[str, Any]) -> None:
    """Write the journal atomically (temporary file + rename)."""
    work_dir.mkdir(parents=True, exist_ok=True)
    temporary = work_dir / f".{DISKS_JOURNAL}.tmp"
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True))
    os.replace(temporary, work_dir / DISKS_JOURNAL)


def _remove_journal(work_dir: Path) -> None:
    try:
        (work_dir / DISKS_JOURNAL).unlink()
    except OSError:
        pass


def _journal_valid(journal: Any) -> bool:
    if _config_restore_journal_valid(journal):
        return True
    return (
        isinstance(journal, dict)
        and journal.get("op") in DISK_OPS
        and isinstance(journal.get("layout"), dict)
        and journal.get("phase") in _JOURNAL_PHASES
    )


def _config_restore_journal_valid(journal: Any) -> bool:
    """A ``config-restore`` journal: confined names only, never a payload."""
    return (
        isinstance(journal, dict)
        and journal.get("kind") == "config-restore"
        and journal.get("phase") in _CONFIG_RESTORE_PHASES
        and all(
            isinstance(journal.get(key), str) and journal[key]
            for key in ("target", "stage", "rollback")
        )
    )


def _canonical(layout: dict[str, Any] | None) -> str:
    if layout is None:
        return "legacy"
    return json.dumps(layout, sort_keys=True, separators=(",", ":"))


def _layout_token(node: dict[str, Any]) -> str:
    """The layout a node's ``extras`` records, as a comparable token."""
    extras = _node_extras(node)
    return "legacy" if extras.get("disks") is None else _canonical(extras.get("disks"))


def _entry_name(entry: dict[str, Any]) -> str:
    """The presentation name of an attached entry — its stored one, or its slot's default."""
    name = entry.get("name")
    return name if isinstance(name, str) else disk_link_name(entry["bus"], entry["slot"])


def _boot_rank_key(entry: dict[str, Any]) -> tuple[int, int, str]:
    """The deterministic order boot falls back to: slot, then bus rank, then name."""
    return (int(entry["slot"]), _QEMU_BUS_RANK[entry["bus"]], _entry_name(entry))


def _transfer_boot(attached: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Make exactly one attached entry the boot disk; returns the one chosen."""
    for entry in attached:
        entry["boot"] = False
    chosen = min(attached, key=_boot_rank_key) if attached else None
    if chosen is not None:
        chosen["boot"] = True
    return chosen


def _normalize_boot(layout: dict[str, Any]) -> None:
    """Keep exactly one boot disk whenever an attached disk exists."""
    attached = layout["attached"]
    boots = [entry for entry in attached if entry["boot"]]
    if attached and len(boots) != 1:
        _transfer_boot(attached)


def _run_cleanup(work_dir: Path, journal: dict[str, Any]) -> None:
    """The journal's destructive steps: unlink deleted files and stale links."""
    for name in journal.get("delete_files") or []:
        try:
            (work_dir / name).unlink()
        except OSError:
            pass
    for name in journal.get("cleanup_links") or []:
        path = work_dir / name
        try:
            if path.is_symlink() or path.is_file():
                path.unlink()
        except OSError:
            pass


# -- config-restore publication (#767 task 7) -----------------------------------


def _fsync_directory(path: Path) -> None:
    """Best-effort directory fsync so a rename that precedes it is durable."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _persist_journal(work_dir: Path, payload: dict[str, Any]) -> None:
    """Write the journal durably: atomic replace, file and directory fsync."""
    temporary = work_dir / f".{DISKS_JOURNAL}.tmp"
    with open(temporary, "w") as handle:
        handle.write(json.dumps(payload, indent=2, sort_keys=True))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, work_dir / DISKS_JOURNAL)
    _fsync_directory(work_dir)


def _confined_restore_path(work_dir: Path, candidate: Path, *, label: str) -> Path:
    """Resolve *candidate* against the node's work directory.

    The lexical position of *candidate* is established against the caller's
    (possibly unresolved) *work_dir*; the confined path is then anchored on
    the resolved root, so symlinks in ancestors ABOVE the work directory are
    honored. A symlink at or below the work directory — the name itself or
    any segment along it — and any ``..``/absolute escape are refused: a
    restore must never write through a link or outside the work directory.
    """
    if candidate.is_symlink():
        raise DiskOpError(409, f"Refusing to restore: the {label} is a symlink.", reason="restore_path_refused")
    try:
        relative = candidate.relative_to(work_dir)
    except ValueError:
        raise DiskOpError(
            409,
            f"Refusing to restore: the {label} escapes the node's work directory.",
            reason="restore_path_refused",
        ) from None
    if ".." in relative.parts:
        raise DiskOpError(
            409,
            f"Refusing to restore: the {label} escapes the node's work directory.",
            reason="restore_path_refused",
        )
    root = work_dir.resolve()
    path = root / relative
    resolved = path.resolve()
    if resolved != path or not resolved.is_relative_to(root):
        raise DiskOpError(
            409,
            f"Refusing to restore: the {label} escapes the node's work directory.",
            reason="restore_path_refused",
        )
    return resolved


def _confined_journal_path(root: Path, name: Any, *, label: str) -> Path:
    """Re-confine a journal-stored name at recovery; a corrupt name raises.

    Unlike :func:`_confined_restore_path` this refuses symlinks anywhere in
    the relative path, and it never deletes: a journal that cannot be fully
    confined is kept for an operator, never acted on.
    """
    if not isinstance(name, str) or not name:
        raise DiskOpError(500, "The config-restore journal is corrupt.", reason="restore_journal_corrupt")
    candidate = Path(name)
    if candidate.is_absolute() or ".." in candidate.parts or "\x00" in name:
        raise DiskOpError(500, "The config-restore journal is corrupt.", reason="restore_journal_corrupt")
    path = root / candidate
    resolved = path.resolve()
    if resolved != path or not resolved.is_relative_to(root):
        raise DiskOpError(500, "The config-restore journal is corrupt.", reason="restore_journal_corrupt")
    return path


def _reject_restore_symlink(path: Path, *, label: str) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise DiskOpError(
            500,
            f"The config-restore {label} ({path.name}) is not a regular file; refusing to touch it.",
            reason="restore_journal_corrupt",
        )


def publish_config_restore(work_dir: Path, target: Path, staged: Path) -> dict[str, Any]:
    """Publish *staged* — a caller-verified disk — as the node's *target*.

    The publication is the restore: it renames the staged file over the node's
    effective disk (a managed layout's ``<disk-id>.qcow2`` data file, or a
    legacy overlay), never a base image or a presentation symlink. The
    sequence is journaled so a crash converges on the next start:

    1. the journal lands at ``publish`` (fsynced) — names only, no payload;
    2. an existing target moves aside to a unique rollback name;
    3. the stage moves onto the target, the directory is fsynced;
    4. the journal re-lands at ``cleanup``; the rollback and any leftover
       stage are unlinked and the journal removed.

    A failure before the new target exists first persists the journal at a
    durable ``rollback`` phase, then converges immediately — the original
    target goes back, the leftover stage is dropped, the journal removed —
    and reports no success. If even the rollback cannot complete, the
    rollback-phase journal and every byte are left for recovery, which
    restores the original and never publishes the stage. A failure in the
    post-publication cleanup returns ``restored_cleanup_pending`` with the
    journal retained; startup recovery finishes the deletion. Returns
    ``{"outcome": "restored", "target": <relative name>}``.
    """
    work_dir = Path(work_dir)
    if work_dir.is_symlink():
        raise DiskOpError(
            409,
            "Refusing to restore: the node's work directory is a symlink.",
            reason="restore_path_refused",
        )
    root = work_dir.resolve()
    target = _confined_restore_path(work_dir, Path(target), label="restore target")
    staged = _confined_restore_path(work_dir, Path(staged), label="staged disk")
    if not staged.is_file():
        raise DiskOpError(
            422, "The staged disk does not exist or is not a regular file.", reason="restore_stage_invalid"
        )
    if target.exists() and not target.is_file():
        raise DiskOpError(
            409,
            f"Refusing to overwrite {target.name}: it is not a regular file.",
            reason="restore_path_refused",
        )

    rollback = root / f"{_CONFIG_RESTORE_ROLLBACK_PREFIX}{uuid_module.uuid4().hex}"
    while rollback.exists() or rollback.is_symlink():
        rollback = root / f"{_CONFIG_RESTORE_ROLLBACK_PREFIX}{uuid_module.uuid4().hex}"

    journal = {
        "kind": "config-restore",
        "phase": "publish",
        "target": str(target.relative_to(root)),
        "stage": str(staged.relative_to(root)),
        "rollback": rollback.name,
    }
    try:
        _persist_journal(root, journal)
    except OSError as exc:
        raise DiskOpError(
            500, f"Publishing the restored disk failed: {exc}", reason="restore_publish_failed"
        ) from exc

    try:
        if target.exists():
            os.replace(target, rollback)
        os.replace(staged, target)
    except OSError as exc:
        # The new target does not exist. Make the rollback intent durable
        # BEFORE touching anything else: a journal read at ``rollback`` is
        # completed only by restoring the original, never by publishing the
        # stage of a restore the API already reported as failed.
        try:
            journal["phase"] = "rollback"
            _persist_journal(root, journal)
        except OSError:
            pass  # the publish-phase journal still names the same bytes
        try:
            if rollback.exists() and not target.exists():
                os.replace(rollback, target)
        except OSError as rollback_exc:
            # Leave the rollback-phase journal and every byte for recovery.
            raise DiskOpError(
                500,
                "Publishing the restored disk failed and the original could not "
                f"be restored automatically: {rollback_exc}",
                reason="restore_publish_failed",
            ) from exc
        # The original is back: drop the leftover stage and the journal.
        try:
            staged.unlink(missing_ok=True)
            _remove_journal(root)
            _fsync_directory(root)
        except OSError:
            pass  # recovery finishes the leftovers
        raise DiskOpError(
            500, f"Publishing the restored disk failed: {exc}", reason="restore_publish_failed"
        ) from exc
    _fsync_directory(root)

    journal["phase"] = "cleanup"
    try:
        _persist_journal(root, journal)
        rollback.unlink(missing_ok=True)
        staged.unlink(missing_ok=True)
    except OSError:
        return {"outcome": "restored_cleanup_pending", "target": journal["target"]}
    _remove_journal(root)
    _fsync_directory(root)
    return {"outcome": "restored", "target": journal["target"]}


def _recover_config_restore(work_dir: Path, journal: dict[str, Any]) -> dict[str, Any]:
    """Converge a crashed config restore from the files that survived it.

    * target exists — the original before the first rename, the published
      stage after the second, or the restored original after a failed
      publication: either way the restore converged; only the rollback and
      any leftover stage are dropped.
    * target absent, stage present (``publish`` phase) — the verified stage
      becomes the target, then the rollback and journal are cleaned up.
    * target absent, rollback present (``rollback`` phase) — a publication the
      API reported as failed: the original goes back and the stage is never
      published.
    * anything else — a corrupt or impossible journal: raise, keep the
      journal and every byte it names for an operator; the only disk is never
      unlinked on a guess.
    """
    root = work_dir.resolve()
    target = _confined_journal_path(root, journal.get("target"), label="target")
    stage = _confined_journal_path(root, journal.get("stage"), label="stage")
    rollback = _confined_journal_path(root, journal.get("rollback"), label="rollback")

    def drop_leftovers() -> None:
        for path in (stage, rollback):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    _reject_restore_symlink(target, label="target")
    if target.exists():
        drop_leftovers()
        _remove_journal(root)
        _fsync_directory(root)
        return {"kind": "config-restore", "completed": True}
    if journal.get("phase") == "rollback":
        # The failure path persisted the intent before acting on it: restore
        # the original, drop the stage, and never the other way around.
        _reject_restore_symlink(rollback, label="rollback")
        if rollback.exists():
            os.replace(rollback, target)
            drop_leftovers()
            _remove_journal(root)
            _fsync_directory(root)
            return {"kind": "config-restore", "completed": True}
        raise DiskOpError(
            500,
            "The config-restore rollback is missing; the node's original data "
            "cannot be recovered automatically. The journal is preserved.",
            reason="restore_incomplete",
        )
    if stage.is_symlink() or stage.exists():
        _reject_restore_symlink(stage, label="stage")
        os.replace(stage, target)
        drop_leftovers()
        _remove_journal(root)
        _fsync_directory(root)
        return {"kind": "config-restore", "completed": True}
    _reject_restore_symlink(rollback, label="rollback")
    if rollback.exists():
        os.replace(rollback, target)
        _remove_journal(root)
        _fsync_directory(root)
        return {"kind": "config-restore", "completed": True}
    raise DiskOpError(
        500,
        "The config-restore journal names no remaining disk; the node's data "
        "cannot be recovered automatically. The journal is preserved.",
        reason="restore_incomplete",
    )


# -- the engine ----------------------------------------------------------------


class NodeDiskOperations:
    """The mutating-disk-operation engine, phasing work for the route (#701).

    The route drives one operation as::

        ops = NodeDiskOperations()
        ops.refuse_if_running(lab_data, node_id)         # cheap check, loop-safe
        outcome = run_in_worker(ops.begin, lab_data, node_id, op, payload, force=...)
        # ... write outcome["layout"] to extras.disks under the lab lock ...
        inventory = run_in_worker(ops.finish, lab_data, node_id)

    :meth:`begin` and :meth:`finish` take the node lifecycle lock themselves;
    they never touch ``lab.json`` — the route owns that write.
    """

    def __init__(self, runtime: NodeRuntimeService | None = None):
        self.runtime = runtime or NodeRuntimeService()

    # -- guards -----------------------------------------------------------------

    def refuse_if_running(self, lab_data: dict[str, Any], node_id: int) -> None:
        """Refuse a running node before any work is done (409 ``node_running``)."""
        self._require_local_qemu(lab_data, node_id)
        if self.runtime.is_node_running(self.runtime._lab_id(lab_data), node_id):
            raise DiskOpError(409, _RUNNING_MESSAGE, reason="node_running")

    def _require_local_qemu(self, lab_data: dict[str, Any], node_id: int) -> dict[str, Any]:
        node = (lab_data.get("nodes") or {}).get(str(node_id))
        if not isinstance(node, dict):
            raise DiskOpError(404, "Node does not exist.")
        if str(node.get("type") or "") != "qemu":
            raise DiskOpError(422, "Disks are managed for QEMU nodes only.", reason="not_qemu")
        # A node another compute host owns has its disks there. Mutating
        # operations stay controller-local in this lane (#701 Lane 2); the
        # GET already answers a remote node from its recorded layout.
        if self.runtime._routed(lab_data, node_id) is not None:
            raise DiskOpError(
                409,
                "This node runs on another compute host, so its disks are managed there. "
                "Change them on that host.",
                reason="cluster_managed",
            )
        return node

    def publish_config_restore(
        self,
        lab_data: dict[str, Any],
        node_id: int,
        staged: Path,
        *,
        confirm: Callable[[Path], None] | None = None,
    ) -> dict[str, Any]:
        """Publish a verified staged disk as the node's restored boot disk (#767).

        Under the node lifecycle lock — with a running node refused first —
        a journal a crash left behind converges, then the node's single
        effective disk is resolved (the #701 data file of a managed layout,
        the legacy overlay otherwise; never a base image or a presentation
        symlink). ``confirm`` (the task 10 restore executor) revalidates its
        review digest against that resolved target under this same
        publication lock, after the recovery/running/target checks and
        before any rename; raising aborts the publication untouched. The
        stage is published over the resolved target crash-safely.
        ``extras.disks``, disk ids and links are never touched here.
        """
        lab_id = self.runtime._lab_id(lab_data)
        node = self._require_local_qemu(lab_data, node_id)
        work_dir = self.runtime._work_dir(lab_id, node_id)
        with self.runtime._node_lifecycle_lock(lab_id, node_id):
            if self.runtime.is_node_running(lab_id, node_id):
                raise DiskOpError(409, _RUNNING_MESSAGE, reason="node_running")
            # A crash may have left a journal (a restore mid-publish, a disk
            # operation mid-flight): converge it before resolving anything new.
            pending = self._recover(work_dir)
            if pending is not None and pending.get("layout") is not None:
                # A regular disk operation is still mid-flight: its journal
                # carries the cleanup that only its route's metadata write
                # authorizes. Publishing a restore would overwrite that
                # journal and strand the recorded cleanup, so refuse and
                # leave the journal and every file it names for the disks
                # API to finish.
                raise DiskOpError(
                    409,
                    "A disk operation on this node has not finished: its journal "
                    "is still pending the layout metadata. Finish it through the "
                    "disks API before restoring a configuration backup.",
                    reason="disk_op_pending",
                )
            target = self._resolve_restore_target(node, work_dir)
            if confirm is not None:
                confirm(target)
            return publish_config_restore(work_dir, target, staged)

    def _resolve_restore_target(self, node: dict[str, Any], work_dir: Path) -> Path:
        """The disk file a restore publishes onto.

        A managed layout's target is its boot disk's ``<disk-id>.qcow2`` data
        file — the publication swaps the data behind the untouched
        presentation symlink. A legacy node's target is its overlay; when no
        overlay exists yet (the effective disk is still the base image), the
        target is the overlay path the node would have started with, so the
        restore creates it instead of writing the shared base image.
        """
        from app.services.node_config_backup import (  # local: avoid cycles
            ConfigBackupError,
            resolve_single_effective_disk,
        )

        images_dir = self.runtime.settings.IMAGES_DIR
        try:
            resolved = resolve_single_effective_disk(node, work_dir)
        except ConfigBackupError as exc:
            raise DiskOpError(exc.status, str(exc), reason=exc.reason) from exc
        layout = disk_layout_from_extras(node)
        if layout is not None:
            plan = plan_disks_from_layout(layout, work_dir, images_dir)
            boot = next((disk for disk in plan if disk.boot), None)
            if boot is None:
                raise DiskOpError(
                    422, "The node has no disk to restore its configuration onto.", reason="no_disk"
                )
            return boot.file_path
        if resolved.resolve().is_relative_to(work_dir.resolve()):
            return resolved
        overlay = qemu_boot_disk_overlay(node, work_dir, images_dir)
        return overlay if overlay is not None else work_dir / _QEMU_SINGLE_OVERLAY_NAME

    # -- phase 1: recovery, migration, validation, non-destructive file steps --

    def begin(
        self,
        lab_data: dict[str, Any],
        node_id: int,
        op: str,
        payload: dict[str, Any],
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Validate and stage *op*; the file steps land, the metadata does not.

        Returns ``{op, changed, layout, stored_token, pending}`` — the layout
        the route must persist (``None`` for an idempotent no-op), the token
        the stored layout must still match when the route writes, and what a
        recovered journal had left to do.
        """
        if op not in DISK_OPS:
            raise DiskOpError(422, f"Unknown disk operation {op!r}.")
        lab_id = self.runtime._lab_id(lab_data)
        node = self._require_local_qemu(lab_data, node_id)
        work_dir = self.runtime._work_dir(lab_id, node_id)
        images_dir = self.runtime.settings.IMAGES_DIR

        with self.runtime._node_lifecycle_lock(lab_id, node_id):
            if self.runtime.is_node_running(lab_id, node_id):
                raise DiskOpError(409, _RUNNING_MESSAGE, reason="node_running")

            pending = self._recover(work_dir)

            # The layout the operation applies to: the one a crashed
            # operation was about to persist (recovery folded it in), else
            # the stored one, else the legacy node's freshly planned migration.
            base_layout: dict[str, Any] | None = None
            stored_token = _layout_token(node)
            if pending is not None and pending.get("layout") is not None:
                base_layout = pending["layout"]
            else:
                try:
                    base_layout = disk_layout_from_extras(node)
                except NodeRuntimeError as exc:
                    raise DiskOpError(422, str(exc), reason="layout_invalid") from exc

            migrated = base_layout is None
            if migrated:
                base_layout = self._plan_migration(node, work_dir, images_dir)

            if op == "grow":
                disk_id = str(payload["disk_id"])
                if not (
                    self._find_attached(base_layout, disk_id)
                    or self._find_detached(base_layout, disk_id)
                ):
                    raise DiskOpError(422, f"No disk {disk_id} on this node.", reason="unknown_disk")
                verdict = self.check_grow_target(work_dir, disk_id, int(payload["size_gib"]))
                if verdict == "noop":
                    return self._unchanged(node, op, work_dir, images_dir, pending)

            final_layout = self._apply_op(base_layout, op, payload, force=force)
            try:
                final_layout = validate_disks(final_layout)
            except ValueError as exc:
                raise DiskOpError(422, str(exc), reason="layout_invalid") from exc
            self._preflight(node, final_layout, work_dir, images_dir)

            changed = _canonical(final_layout) != stored_token
            if not changed and op == "migrate" and not self._journal_orphans_to_fix(
                work_dir, final_layout
            ):
                # Idempotent: a managed node migrating again answers with its
                # layout unchanged (a pending journal is completed by the
                # write the token difference above already requested).
                return self._unchanged(node, op, work_dir, images_dir, pending)

            journal = self._journal_for(base_layout, final_layout, op, node_id, pending, payload)
            _write_journal(work_dir, journal)
            self._execute_file_steps(work_dir, journal, images_dir)
            return {
                "op": op,
                "changed": changed,
                "layout": final_layout if changed else None,
                "stored_token": stored_token,
                "pending": pending,
            }

    def _unchanged(
        self, node: dict[str, Any], op: str, work_dir: Path, images_dir: Path,
        pending: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return {
            "op": op,
            "changed": False,
            "layout": None,
            "stored_token": _layout_token(node),
            "pending": pending,
            "inventory": {**node_disk_inventory(node, work_dir, images_dir), "host": "local"},
        }

    def _journal_orphans_to_fix(self, work_dir: Path, layout: dict[str, Any]) -> bool:
        """Whether a migration still has files to rename or link (idempotence probe)."""
        try:
            planned = plan_disks_from_layout(layout, work_dir, self.runtime.settings.IMAGES_DIR)
        except NodeRuntimeError:
            return False
        for disk in planned:
            if (
                not disk.file_path.exists()
                and disk.link_path.is_file()
                and not disk.link_path.is_symlink()
            ):
                return True
            if disk.file_path.exists() and not (
                disk.link_path.is_symlink() and os.readlink(disk.link_path) == disk.file_path.name
            ):
                return True
        return False

    # -- migration planning ----------------------------------------------------

    def _plan_migration(self, node: dict[str, Any], work_dir: Path, images_dir: Path) -> dict[str, Any]:
        """The managed layout equivalent of a legacy node's effective plan.

        Every planned disk keeps its presentation name (the overlay file name
        today's argv uses), gains a fresh id, and — where the work directory
        holds the overlay as a plain file — will be renamed to
        ``<id>.qcow2`` behind a symlink of that name. The ``boot`` flag marks
        the disk ``_build_qemu_storage_args`` gives the bootindex to today,
        and the recorded backing file is the overlay's actual one when
        qemu-img can read it, so a hand-swapped node keeps running exactly as
        it does now. The plan never consults a backing file to decide a slot
        or bus: the file name is what the node runs on today.
        """
        image_name = str(node.get("image", "")).strip()
        try:
            disks, isos = discover_qemu_media(images_dir, image_name)
            if not disks and not isos:
                raise DiskOpError(
                    422,
                    f"Cannot migrate the disks of node {node.get('name') or node.get('id')}: its image "
                    f"{image_name!r} has no disks and no ISOs, and the work directory holds no overlay.",
                    reason="image_missing",
                )
            plan = plan_qemu_disks(node, disks)
        except NodeRuntimeError as exc:
            raise DiskOpError(422, str(exc), reason="layout_invalid") from exc
        first = _qemu_first_disk(plan)

        attached: list[dict[str, Any]] = []
        referenced: set[str] = set()
        for spec, overlay_name in plan:
            disk_id = uuid_module.uuid4().hex
            attached.append(
                {
                    "id": disk_id,
                    "bus": spec.bus,
                    "slot": spec.slot_index,
                    "boot": spec == first,
                    "backing": self._migration_backing(work_dir / overlay_name, spec, images_dir),
                    "name": overlay_name,
                }
            )
            referenced.add(overlay_name)
            referenced.add(f"{disk_id}.qcow2")
        return {
            "version": 1,
            "mode": "single" if len(attached) < 2 else "multi",
            "attached": attached,
            "detached": [],
        }

    def _migration_backing(self, overlay_path: Path, spec, images_dir: Path) -> str | None:
        """The backing a migrated disk records: the overlay's actual one, else the spec's."""
        derived = _disk_backing_relative(spec, images_dir)
        if not overlay_path.is_file() or overlay_path.is_symlink():
            return derived
        actual = self.runtime._qcow2_backing_file(overlay_path)
        if not actual:
            return derived
        actual_path = Path(actual)
        if not actual_path.is_absolute():
            actual_path = overlay_path.parent / actual_path
        try:
            return str(actual_path.resolve().relative_to(images_dir.resolve()))
        except (OSError, ValueError):
            return derived

    # -- operation application (pure data) --------------------------------------

    def _apply_op(
        self, base: dict[str, Any], op: str, payload: dict[str, Any], *, force: bool,
    ) -> dict[str, Any]:
        """The resulting layout of *op* over *base*; validates as it goes."""
        layout = json.loads(json.dumps(base))

        if op == "migrate":
            final = layout
        elif op == "move":
            final = self._op_move(layout, payload)
        elif op == "swap":
            final = self._op_swap(layout, payload)
        elif op == "detach":
            final = self._op_detach(layout, payload)
        elif op == "attach":
            final = self._op_attach(layout, payload)
        elif op == "add":
            final = self._op_add(layout, payload)
        elif op == "grow":
            final = self._op_grow(layout, payload)
        else:
            final = self._op_delete(layout, payload)

        # Boundary pinning: the single/multi presentation is part of the
        # node's identity (guest PCI addresses differ), so crossing it needs
        # an explicit ``force``.
        count = len(final["attached"])
        if final["mode"] == "single" and count >= 2:
            if not force:
                raise DiskOpError(
                    409,
                    "This node presents a single disk; a second attached disk switches its storage "
                    "layout (guest PCI addresses change). Retry with force=true to switch it to multi.",
                    reason="layout_boundary",
                )
            final["mode"] = "multi"
        elif final["mode"] == "multi" and count < 2:
            if not force:
                raise DiskOpError(
                    409,
                    "This node presents multiple disks; dropping below two switches its storage "
                    "layout (guest PCI addresses change). Retry with force=true to switch it to single.",
                    reason="layout_boundary",
                )
            final["mode"] = "single"
        _normalize_boot(final)
        return final

    def _find_attached(self, layout: dict[str, Any], disk_id: str) -> dict[str, Any] | None:
        return next((entry for entry in layout["attached"] if entry["id"] == disk_id), None)

    def _find_detached(self, layout: dict[str, Any], disk_id: str) -> dict[str, Any] | None:
        return next((entry for entry in layout["detached"] if entry["id"] == disk_id), None)

    def _require_attached(self, layout: dict[str, Any], disk_id: str) -> dict[str, Any]:
        entry = self._find_attached(layout, disk_id)
        if entry is None:
            raise DiskOpError(422, f"No attached disk {disk_id} on this node.", reason="unknown_disk")
        return entry

    def _check_bus_slot(self, bus: Any, slot: Any) -> None:
        if bus not in QEMU_DISK_BUSES:
            raise DiskOpError(
                422, f"Unknown disk bus {bus!r}; use one of: {', '.join(sorted(QEMU_DISK_BUSES))}.",
                reason="invalid_bus",
            )
        if isinstance(slot, bool) or not isinstance(slot, int) or not 0 <= slot <= MAX_DISK_SLOT:
            raise DiskOpError(
                422, f"Disk slot must be an integer between 0 and {MAX_DISK_SLOT}.", reason="invalid_slot",
            )

    def _slot_is_free(self, layout: dict[str, Any], entry: dict[str, Any], bus: str, slot: int) -> None:
        clash = next(
            (
                other for other in layout["attached"]
                if other is not entry and (other["bus"], other["slot"]) == (bus, slot)
            ),
            None,
        )
        if clash is not None:
            raise DiskOpError(
                422,
                f"Slot {bus}{chr(ord('a') + slot)} is held by disk {clash['id']}.",
                reason="slot_taken",
            )

    @staticmethod
    def _recomputed_name(entry: dict[str, Any], bus: str, slot: int) -> str | None:
        """The presentation name an entry takes at (*bus*, *slot*).

        A name that is the default of the entry's current slot carries no
        information of its own and is recomputed; any other name is the
        node's explicit choice (a re-bused boot disk, say) and is kept.
        """
        name = entry.get("name")
        if name is None or name == disk_link_name(entry["bus"], entry["slot"]):
            return disk_link_name(bus, slot)
        return None

    def _set_boot_flag(self, layout: dict[str, Any], entry: dict[str, Any], boot: bool | None) -> None:
        """Apply an explicit ``boot`` request for *entry*."""
        if boot is None:
            return
        if boot:
            for other in layout["attached"]:
                other["boot"] = other is entry
            return
        if entry["boot"]:
            others = [other for other in layout["attached"] if other is not entry]
            if not others:
                raise DiskOpError(
                    422, "This is the only attached disk; it must stay the boot disk.",
                    reason="boot_required",
                )
            entry["boot"] = False
            _transfer_boot(others)

    def _op_move(self, layout: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        entry = self._require_attached(layout, str(payload["disk_id"]))
        bus = payload["bus"]
        slot = payload["slot"]
        self._check_bus_slot(bus, slot)
        self._slot_is_free(layout, entry, bus, slot)
        recomputed = self._recomputed_name(entry, bus, slot)
        entry["bus"] = bus
        entry["slot"] = slot
        if recomputed is not None:
            entry["name"] = recomputed
        # Without an explicit boot request the boot role follows its disk.
        self._set_boot_flag(layout, entry, payload.get("boot"))
        return layout

    def _op_swap(self, layout: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        first = self._require_attached(layout, str(payload["disk_id_a"]))
        second = self._require_attached(layout, str(payload["disk_id_b"]))
        if first is second:
            raise DiskOpError(422, "Pick two different disks to swap.", reason="same_disk")
        # Swap the slot assignments; each disk keeps its own boot flag and
        # its own naming rule, applied to the slot it lands on. Both names
        # are decided before either entry moves, from the slots they leave.
        first_bus, first_slot = first["bus"], first["slot"]
        second_bus, second_slot = second["bus"], second["slot"]
        first_name = self._recomputed_name(first, second_bus, second_slot)
        second_name = self._recomputed_name(second, first_bus, first_slot)
        first["bus"], first["slot"] = second_bus, second_slot
        if first_name is not None:
            first["name"] = first_name
        second["bus"], second["slot"] = first_bus, first_slot
        if second_name is not None:
            second["name"] = second_name
        return layout

    def _op_detach(self, layout: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        entry = self._require_attached(layout, str(payload["disk_id"]))
        was_boot = entry["boot"]
        for key in ("bus", "slot", "boot", "name"):
            entry.pop(key, None)
        layout["attached"].remove(entry)
        layout["detached"].append(entry)
        if was_boot and layout["attached"]:
            # The boot role falls to the next disk deterministically.
            _transfer_boot(layout["attached"])
        return layout

    def _op_attach(self, layout: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        disk_id = str(payload["disk_id"])
        if self._find_attached(layout, disk_id) is not None:
            raise DiskOpError(422, f"Disk {disk_id} is already attached.", reason="already_attached")
        entry = self._find_detached(layout, disk_id)
        if entry is None:
            raise DiskOpError(422, f"No detached disk {disk_id} on this node.", reason="unknown_disk")
        bus = payload["bus"]
        slot = payload["slot"]
        self._check_bus_slot(bus, slot)
        self._slot_is_free(layout, entry, bus, slot)
        entry["bus"] = bus
        entry["slot"] = slot
        entry["name"] = disk_link_name(bus, slot)
        layout["detached"].remove(entry)
        layout["attached"].append(entry)
        entry["boot"] = False
        # When nothing is attached yet the attached disk becomes the boot one.
        self._set_boot_flag(layout, entry, payload.get("boot"))
        if not any(other["boot"] for other in layout["attached"]):
            _transfer_boot(layout["attached"])
        return layout

    def _op_add(self, layout: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        bus = payload["bus"]
        slot = payload["slot"]
        self._check_bus_slot(bus, slot)
        self._slot_is_free(layout, None, bus, slot)
        size_gib = payload.get("size_gib")
        entry: dict[str, Any] = {
            "id": uuid_module.uuid4().hex,
            "bus": bus,
            "slot": slot,
            "boot": False,
            "backing": None,
            "name": disk_link_name(bus, slot),
        }
        if size_gib is not None:
            entry["size_mib"] = int(size_gib) * 1024
        layout["attached"].append(entry)
        self._set_boot_flag(layout, entry, payload.get("boot"))
        if not any(other["boot"] for other in layout["attached"]):
            _transfer_boot(layout["attached"])
        return layout

    def _op_grow(self, layout: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        disk_id = str(payload["disk_id"])
        entry = self._find_attached(layout, disk_id) or self._find_detached(layout, disk_id)
        if entry is None:
            raise DiskOpError(422, f"No disk {disk_id} on this node.", reason="unknown_disk")
        entry["size_mib"] = int(payload["size_gib"]) * 1024
        return layout

    def _op_delete(self, layout: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        disk_id = str(payload["disk_id"])
        entry = self._find_attached(layout, disk_id)
        if entry is not None:
            was_boot = entry["boot"]
            layout["attached"].remove(entry)
            if was_boot and layout["attached"]:
                _transfer_boot(layout["attached"])
        else:
            entry = self._find_detached(layout, disk_id)
            if entry is None:
                raise DiskOpError(422, f"No disk {disk_id} on this node.", reason="unknown_disk")
            layout["detached"].remove(entry)
        return layout

    # -- argv pre-flight --------------------------------------------------------

    def _preflight(self, node: dict[str, Any], layout: dict[str, Any], work_dir: Path, images_dir: Path) -> None:
        """Build the resulting layout's storage argv before any file is touched.

        The same builders the start path uses (``_single_disk_storage_args``
        for a single disk, ``_build_qemu_storage_args`` otherwise, with the
        node's machine, QEMU version and NIC count) raise on an impossible
        layout — IDE slots beyond four, clashing controller pools, #700's
        bus-clash rules — while the node's disks are still as they were.
        """
        try:
            planned = plan_disks_from_layout(layout, work_dir, images_dir)
        except NodeRuntimeError as exc:
            raise DiskOpError(422, str(exc), reason="layout_invalid") from exc
        extras = _node_extras(node)
        machine = self.runtime._resolve_qemu_machine(node)[0]
        qemu_version = _extra_str(extras, "qemu_version")
        qemu_binary = (
            self.runtime._resolve_qemu_binary(
                _extra_str(extras, "architecture") or "x86_64", version=qemu_version
            )
            or ""
        )
        nic_count = self.runtime._qemu_nic_device_count(node, self.runtime._mgmt_nic_index(node))
        try:
            isos = discover_qemu_media(images_dir, str(node.get("image") or "").strip())[1]
        except NodeRuntimeError as exc:
            raise DiskOpError(422, str(exc), reason="layout_invalid") from exc
        boot_spec = next((disk.spec for disk in planned if disk.boot), None)
        try:
            if len(planned) > 1:
                self.runtime._build_qemu_storage_args(
                    machine=machine,
                    qemu_version=qemu_version,
                    disk_overlays=[(disk.spec, disk.link_path) for disk in planned],
                    isos=isos,
                    effective_boot_order=self.runtime._effective_boot_order(extras, bool(isos)),
                    qemu_binary=qemu_binary,
                    nic_count=nic_count,
                    boot_spec=boot_spec,
                )
            elif planned:
                self.runtime._single_disk_storage_args(
                    planned[0].spec,
                    planned[0].link_path,
                    self.runtime._virtide_scsi_off(qemu_binary, qemu_version),
                    machine=machine,
                    nic_count=nic_count,
                )
        except (NodeRuntimeError, ValueError) as exc:
            raise DiskOpError(
                422, f"The resulting disk layout cannot start: {exc}", reason="layout_invalid",
            ) from exc

    # -- journal and file steps --------------------------------------------------

    def _journal_for(
        self,
        base: dict[str, Any] | None,
        final: dict[str, Any],
        op: str,
        node_id: int,
        pending: dict[str, Any] | None,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """The journal of *op*: its final layout and every later step, by name.

        ``delete_files``/``cleanup_links`` hold the destructive steps (run
        only after the metadata write); ``create_blank``/``resize`` the
        qemu-img ones. A pending journal recovered in this same request folds
        its own lists in, so a crash between operations loses no cleanup.
        Orphan files — disk-named files no plan ever referenced — are never
        listed: they are reported, not touched.
        """
        journal: dict[str, Any] = {
            "op": op,
            "node_id": int(node_id),
            "phase": "files",
            "layout": final,
            "delete_files": [],
            "cleanup_links": [],
            "create_blank": [],
            "resize": [],
        }
        if pending is not None:
            for key in ("delete_files", "cleanup_links"):
                journal[key] = list(pending.get(key) or [])
        if base is not None:
            base_ids = {entry["id"] for entry in base["attached"]} | {
                entry["id"] for entry in base["detached"]
            }
            final_ids = {entry["id"] for entry in final["attached"]} | {
                entry["id"] for entry in final["detached"]
            }
            journal["delete_files"] += sorted(f"{disk_id}.qcow2" for disk_id in base_ids - final_ids)
            base_names = {_entry_name(entry) for entry in base["attached"]}
            final_names = {_entry_name(entry) for entry in final["attached"]}
            journal["cleanup_links"] += sorted(base_names - final_names)
        if op == "add":
            journal["create_blank"] = [
                {
                    "id": entry["id"],
                    "size_gib": (entry["size_mib"] // 1024) if entry.get("size_mib") else None,
                }
                for entry in final["attached"]
                if base is None or entry not in base["attached"]
            ]
        if op == "grow":
            journal["resize"] = [
                {"id": str(payload["disk_id"]), "size_gib": int(payload["size_gib"])}
            ]
        return journal

    def _execute_file_steps(self, work_dir: Path, journal: dict[str, Any], images_dir: Path) -> None:
        """Run the journal's non-destructive steps, idempotently.

        Data files are renamed from their presentation names (migration) or
        created blank (``add``); presentation links are (re)pointed at them.
        Nothing here destroys data: destructive steps are :func:`_run_cleanup`,
        after the metadata write. A missing data file is left to the lazy
        creation at start.
        """
        work_dir.mkdir(parents=True, exist_ok=True)
        planned = plan_disks_from_layout(journal["layout"], work_dir, images_dir)
        create_blank = {item["id"]: item.get("size_gib") for item in journal.get("create_blank") or []}
        for disk in planned:
            if disk.file_path.exists():
                continue
            if disk.disk_id in create_blank:
                self._create_blank_disk(disk.file_path, create_blank[disk.disk_id])
            elif disk.link_path.is_file() and not disk.link_path.is_symlink():
                # A legacy overlay still under its presentation name: the
                # data moves to the id-named file, atomically.
                os.replace(disk.link_path, disk.file_path)
        for disk in planned:
            if disk.file_path.exists():
                NodeRuntimeService._ensure_disk_presentation_link(disk.link_path, disk.file_path)
        for item in journal.get("resize") or []:
            self._converge_resize(work_dir / f"{item['id']}.qcow2", int(item["size_gib"]))

    def _create_blank_disk(self, path: Path, size_gib: int | None) -> None:
        """A blank qcow2 of *size_gib* GiB (10 GiB by default), at *path*."""
        if size_gib is None:
            self.runtime._create_qemu_overlay(path, None)
            return
        qemu_img = self.runtime._resolve_binary(self.runtime.settings.QEMU_IMG_BINARY)
        if qemu_img is None:
            raise DiskOpError(
                422,
                f"qemu-img binary required to create a disk: {self.runtime.settings.QEMU_IMG_BINARY}",
            )
        result = subprocess.run(
            [qemu_img, "create", "-f", "qcow2", str(path), f"{int(size_gib)}G"],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise NodeRuntimeError(result.stderr.strip() or "Failed to create the blank QCOW2 disk")

    def _qcow2_virtual_size(self, path: Path) -> int | None:
        """A qcow2's virtual size in bytes, or ``None`` when unreadable."""
        qemu_img = self.runtime._resolve_binary(self.runtime.settings.QEMU_IMG_BINARY)
        if qemu_img is None:
            return None
        try:
            result = subprocess.run(
                [qemu_img, "info", "-U", "--output=json", str(path)],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        try:
            info = json.loads(result.stdout)
        except ValueError:
            return None
        size = info.get("virtual-size")
        return int(size) if isinstance(size, int) else None

    def _converge_resize(self, path: Path, size_gib: int) -> None:
        """Grow *path* to *size_gib* GiB when it is smaller (idempotent)."""
        if not path.is_file():
            return
        current = self._qcow2_virtual_size(path)
        target = int(size_gib) * 1024 * 1024 * 1024
        if current is None or current >= target:
            return
        qemu_img = self.runtime._resolve_binary(self.runtime.settings.QEMU_IMG_BINARY)
        if qemu_img is None:
            return
        result = subprocess.run(
            [qemu_img, "resize", str(path), f"{int(size_gib)}G"],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise NodeRuntimeError(result.stderr.strip() or "Failed to grow the QCOW2 disk")

    def check_grow_target(self, work_dir: Path, disk_id: str, size_gib: int) -> str:
        """Validate an absolute grow target against the disk's virtual size.

        Returns ``"noop"`` when the disk is already that size. A shrink or a
        missing file is refused before anything is staged.
        """
        path = work_dir / f"{disk_id}.qcow2"
        if not path.is_file():
            raise DiskOpError(
                422, f"The disk file of {disk_id} does not exist; start the node once first.",
                reason="disk_file_missing",
            )
        current = self._qcow2_virtual_size(path)
        if current is None:
            raise DiskOpError(
                422, f"The size of disk {disk_id} could not be read.", reason="size_unreadable",
            )
        target = int(size_gib) * 1024 * 1024 * 1024
        if target < current:
            raise DiskOpError(
                422,
                f"Disk {disk_id} is {current // (1024 ** 3)} GiB; growing only goes up. "
                f"Target {int(size_gib)} GiB is smaller.",
                reason="shrink_refused",
            )
        return "noop" if target == current else "grow"

    # -- phase 3: destructive cleanup ---------------------------------------------

    def finish(self, lab_data: dict[str, Any], node_id: int) -> dict[str, Any]:
        """Run the journal's destructive steps and report the inventory.

        Safe without a running re-check: by now the metadata names the final
        layout, so the argv no longer references anything this removes — an
        unused link or file, or a link whose target stays reachable through
        its new name.
        """
        lab_id = self.runtime._lab_id(lab_data)
        node = self.runtime._node_data(lab_data, node_id)
        work_dir = self.runtime._work_dir(lab_id, node_id)
        images_dir = self.runtime.settings.IMAGES_DIR
        with self.runtime._node_lifecycle_lock(lab_id, node_id):
            journal = _read_journal(work_dir)
            if _journal_valid(journal) and journal.get("kind") != "config-restore":
                journal["phase"] = "cleanup"
                _write_journal(work_dir, journal)
                _run_cleanup(work_dir, journal)
                _remove_journal(work_dir)
        return {**node_disk_inventory(node, work_dir, images_dir), "host": "local"}

    # -- recovery -------------------------------------------------------------------

    def _recover(self, work_dir: Path) -> dict[str, Any] | None:
        """Converge a journal a crash left behind, and report what remains.

        A journal at the ``files``/``metadata`` phase is folded into the
        operation now beginning: its file steps are converged (idempotently)
        and its layout becomes the base, so the route's metadata write
        completes it. One at ``cleanup`` (or later) has its destructive steps
        already authorized by the metadata: they are run and the journal is
        removed.
        """
        journal = _read_journal(work_dir)
        if isinstance(journal, dict) and journal.get("kind") == "config-restore":
            # A restore is self-contained: no metadata write completes it, so
            # recovery converges it outright. A corrupt one is never deleted.
            if not _config_restore_journal_valid(journal):
                raise DiskOpError(
                    500, "The config-restore journal is corrupt.", reason="restore_journal_corrupt"
                )
            return _recover_config_restore(work_dir, journal)
        if not _journal_valid(journal):
            _remove_journal(work_dir)
            return None
        if journal["phase"] in ("files", "metadata"):
            try:
                self._execute_file_steps(work_dir, journal, self.runtime.settings.IMAGES_DIR)
            except (NodeRuntimeError, OSError):
                # The next start stays safe: nothing destructive ran, and the
                # stored layout keeps booting. The failure surfaces again if
                # the new operation needs the same files.
                pass
            return {
                "op": journal["op"],
                "layout": journal["layout"],
                "delete_files": list(journal.get("delete_files") or []),
                "cleanup_links": list(journal.get("cleanup_links") or []),
            }
        _run_cleanup(work_dir, journal)
        _remove_journal(work_dir)
        return {"op": journal["op"], "completed": True}


def recover_disks_journal(work_dir: Path) -> None:
    """Files-only journal recovery for the QEMU start path.

    Called before a node's disks are materialized — for every QEMU node, not
    only managed ones. A mutating operation that crashed after its metadata
    write (journal at ``cleanup``) has its destructive steps completed here; a
    journal from an earlier phase is left in place for the next API operation:
    the stored layout still boots, and the runtime never writes ``lab.json``.
    A crashed config restore is converged outright (its publication is the
    whole operation); a corrupt config-restore journal raises instead of
    deleting anything.
    """
    journal = _read_journal(work_dir)
    if isinstance(journal, dict) and journal.get("kind") == "config-restore":
        if not _config_restore_journal_valid(journal):
            raise DiskOpError(
                500, "The config-restore journal is corrupt.", reason="restore_journal_corrupt"
            )
        _recover_config_restore(work_dir, journal)
        return
    if not _journal_valid(journal):
        _remove_journal(work_dir)
        return
    if journal["phase"] in ("cleanup", "done"):
        _run_cleanup(work_dir, journal)
        _remove_journal(work_dir)
