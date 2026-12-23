# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""The staged-disk configuration restore lane (#767, tasks 8 and 9).

The writable half of the restore lane. Where the capture engine
(:mod:`app.services.node_config_backup`) only ever reads a node's disk, the
restore writer copies configuration files onto a **caller-private staged
disk** — never the node's current overlay, never a base image:

* Every session, read-only or writable, opens only the staged path: the
  writable session is ``guestfish --rw --format=<fmt> -a <stage>`` with no
  base/current disk arguments, no ``-i`` inspection, and no guest console
  or shell commands at any point.
* Destinations resolve with the capture's own rules — filesystem-relative
  recipe paths, one optional ``*`` segment — in read-only sessions on the
  stage. A replace must match exactly one existing regular file across the
  candidates and a create exactly one existing parent directory: zero or
  several is ``path_resolution_failed``, and missing parent directories
  are never invented (no ``mkdir-p``). The capture's first-wins download
  rule never applies to a write.
* The single writable session mounts, writable, only the filesystems that
  hold a resolved target. Each file is uploaded to a unique sibling
  temporary path in its destination directory, given its metadata there —
  the staged file's own uid/gid/mode for a replace, ``0:0``/``0600``
  explicitly for a create — and atomically renamed over the destination.
  The session closes with ``exit`` before the resolved files are returned.

Task 9 wraps that writer in :class:`ConfigRestoreEngine`, the staging half
of the lane ahead of the crash-safe publisher (Task 7,
:func:`app.services.node_disk_ops.publish_config_restore`):

* The stage is either a byte-for-byte clone of the node's stopped overlay
  (same directory, so a relative backing reference keeps resolving, mode
  ``0600``, flushed and fsynced — the original is never modified) or, when
  no overlay exists yet, a fresh qcow2 overlay created against the
  resolved base image, which is never opened writable.
* The review decides what is written: only ``create``/``replace`` entries,
  and only after every actionable path was matched to the verified backup
  and its declared digest. ``unchanged``/``disk_only`` are never written.
  Payloads are materialized into private ``0600`` host temporaries.
* After the writer closes, an independent read-only runner re-extracts
  every written path from the stage and each file's size and SHA-256 must
  equal the verified archive's, with concrete provenance — anything else
  is ``verification_failed``. Publication is deliberately not done here.

Errors are :class:`ConfigBackupError` with the same typed reasons the
capture uses: ``guestfish_missing`` (503), ``path_resolution_failed``
(400) and ``restore_write_failed`` (500, first appliance output line only,
never configuration payload text), plus the engine's own ``invalid_review``
(400), ``invalid_work_dir``/``invalid_restore_target``/
``invalid_restore_base`` (400) and ``verification_failed`` (500).
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from app.services import node_config_backup as _backup
from app.services.node_config_backup import (
    ConfigBackupError,
    GuestfishProcessRunner,
    GuestfishRunner,
    VerifiedBackup,
    _Candidate,
    _split_on_markers,
    _wildcard_segments,
)

__all__ = [
    "ConfigRestoreEngine",
    "GuestfishRestoreProcessRunner",
    "GuestfishRestoreRunner",
    "ResolvedRestoreFile",
    "RestoreWrite",
    "StagedRestore",
]

#: Restore destinations are validated recipe paths: absolute, one segment at
#: a time over the recipe charset (segments start with an alphanumeric, so
#: ``.`` and ``..`` can never appear), with at most one ``*`` segment. The
#: same charset the capture resolves against keeps every destination (and
#: every expanded wildcard entry) command-stream-safe — no injection
#: surface.
_RESTORE_PATH_RE = re.compile(r"(?:/(?:[A-Za-z0-9][A-Za-z0-9._-]*|\*))+")
#: Disk image formats the writer will pass to guestfish's ``--format``.
_IMAGE_FORMAT_RE = re.compile(r"[a-z0-9]+")
#: One ``statns`` output field, as the appliance prints it.
_STATNS_RE = re.compile(r"^st_(mode|uid|gid): (\d+)$")


@dataclass(frozen=True)
class RestoreWrite:
    """One configuration file to write onto a staged disk.

    ``path`` is a filesystem-relative recipe path (with the capture's one
    optional ``*`` segment). ``payload`` is a host-side file holding the
    content; its path is passed as one guestfish ``upload`` argument, so it
    must not contain whitespace. ``exists`` selects replace — the staged
    file must already exist in exactly one place and keeps its uid/gid/mode
    — versus create — the parent directory must exist on exactly one
    filesystem and the new file is set to ``root:root`` mode ``0600``.
    """

    path: str
    payload: Path
    exists: bool

    def __post_init__(self) -> None:
        if not _RESTORE_PATH_RE.fullmatch(self.path):
            raise ValueError(f"invalid restore path: {self.path!r}")
        # The capture's resolution understands exactly one wildcard segment
        # (#704); a second one could never be expanded and is refused here.
        if sum(1 for segment in self.path.split("/") if segment == "*") > 1:
            raise ValueError(f"invalid restore path (multiple wildcards): {self.path!r}")


@dataclass(frozen=True)
class ResolvedRestoreFile:
    """Where one restore write landed, fresh from the staged disk.

    ``path`` is the declared recipe path, ``fs`` the disk's filesystem
    device that holds the file and ``disk_path`` the path inside it
    (wildcards resolved). The caller uses this for its own read-back
    verification before publishing the stage.
    """

    path: str
    fs: str
    disk_path: str


class GuestfishRestoreRunner(Protocol):
    """Write guest files onto a staged disk image, and no other disk."""

    def write(
        self,
        disk: Path,
        image_format: str,
        files: Sequence[RestoreWrite],
    ) -> tuple[ResolvedRestoreFile, ...]:
        """Write every file onto ``disk``; return each file's resolution.

        ``disk`` is a caller-private staged copy of the node's boot disk
        and the only disk a writable session may ever open. Destination
        refusals raise :class:`ConfigBackupError`
        ``path_resolution_failed``; appliance and write failures raise
        ``restore_write_failed``.
        """
        ...


class _RestorePlan(NamedTuple):
    """One write planned end to end: destination plus its metadata rules."""

    write: RestoreWrite
    device: str
    appliance_path: str
    disk_path: str
    uid: int
    gid: int
    mode: int


def _parent_appliance_path(appliance_path: str) -> str:
    """The appliance path of a file's parent directory."""
    parent, _, _ = appliance_path.rpartition("/")
    return parent or "/"


class GuestfishRestoreProcessRunner(GuestfishProcessRunner):
    """The default :class:`GuestfishRestoreRunner`.

    Reuses the capture runner's session, enumeration and wildcard
    machinery. Resolution runs entirely read-only on the stage — partition
    enumeration, wildcard expansion, then one marker-separated ``statns``
    probe session that maps every candidate to its existence and metadata.
    Only then is the single writable session scripted: it mounts just the
    target filesystems (``mount``, never ``mount-ro``) and uploads each
    payload to a unique sibling temporary path, applies the metadata there
    and renames it over the destination. Nothing is written in place, no
    error text ever carries payload content, and a failed write triggers a
    best-effort temp cleanup before the typed error is raised.
    """

    def write(
        self,
        disk: Path,
        image_format: str,
        files: Sequence[RestoreWrite],
    ) -> tuple[ResolvedRestoreFile, ...]:
        binary = _backup._guestfish_binary()
        if not binary:
            raise ConfigBackupError(
                "guestfish_missing",
                "Writing the staged disk requires the guestfish tool from the "
                "libguestfs-tools package, which is not installed on this host.",
                status=503,
            )
        entries = tuple(files)
        if not _IMAGE_FORMAT_RE.fullmatch(image_format):
            raise ValueError(f"unsupported disk image format: {image_format!r}")
        if not entries:
            return ()
        for entry in entries:
            # ``upload`` takes the host path as one command-stream argument
            # (guestfish scripts have no quoting): whitespace would split it.
            if any(character.isspace() for character in str(entry.payload)):
                raise ValueError("restore payload paths must not contain whitespace")
        # Every session — read-only resolution and the writable write —
        # opens only the staged disk.
        ro_command = [binary, "--ro", f"--format={image_format}", "-a", str(disk)]
        mounts = self._enumerate_mounts(ro_command)
        plans = self._plan_writes(ro_command, mounts, entries)
        rw_command = [binary, "--rw", f"--format={image_format}", "-a", str(disk)]
        return self._write_files(rw_command, mounts, plans)

    # -- read-only resolution ------------------------------------------------

    def _plan_writes(
        self,
        command: list[str],
        mounts: list[tuple[str, str]],
        files: Sequence[RestoreWrite],
    ) -> list[_RestorePlan]:
        """Resolve every destination on the staged disk, read-only.

        Wildcard paths expand with the capture's own resolver; plain paths
        are tried at every filesystem root in order. A replace must match
        exactly one existing regular file across all candidates and reuses
        that file's uid/gid/mode; a create must have exactly one existing
        parent directory. Zero or several is ``path_resolution_failed`` —
        unlike the capture's download, a write never guesses between
        candidates. The archived provenance of a backup is never
        consulted: destinations resolve fresh on the stage.
        """
        expanded: dict[str, list[_Candidate]] = {}
        if any(_wildcard_segments(entry.path) is not None for entry in files):
            expanded = self._resolve_wildcards(command, mounts, files)  # type: ignore[arg-type]
        requests: list[tuple[int, _Candidate, str]] = []
        for index, entry in enumerate(files):
            if _wildcard_segments(entry.path) is not None:
                candidates = expanded.get(entry.path, [])
            else:
                candidates = [
                    _Candidate(f"{mountpoint}{entry.path}", device, entry.path)
                    for device, mountpoint in mounts
                ]
            for candidate in candidates:
                probe = (
                    candidate.appliance_path
                    if entry.exists
                    else _parent_appliance_path(candidate.appliance_path)
                )
                requests.append((index, candidate, probe))
        probed = (
            self._probe_stats(command, mounts, [probe for _, _, probe in requests])
            if requests
            else []
        )
        per_file: dict[int, list[tuple[_Candidate, dict[str, int] | None]]] = {
            index: [] for index in range(len(files))
        }
        for (index, candidate, _), stats in zip(requests, probed):
            per_file[index].append((candidate, stats))

        plans: list[_RestorePlan] = []
        for index, entry in enumerate(files):
            candidates = per_file[index]
            if entry.exists:
                matches = [
                    (candidate, probed)
                    for candidate, probed in candidates
                    if probed is not None and stat.S_ISREG(probed["mode"])
                ]
                if len(matches) != 1:
                    raise ConfigBackupError(
                        "path_resolution_failed",
                        (
                            f"The configuration file {entry.path} does not exist "
                            "on the staged disk, so it cannot be replaced."
                            if not matches
                            else f"The configuration file {entry.path} matches "
                            f"{len(matches)} files on the staged disk; the "
                            "replace target is ambiguous."
                        ),
                    )
                candidate, probed = matches[0]
                plans.append(
                    _RestorePlan(
                        write=entry,
                        device=candidate.device,
                        appliance_path=candidate.appliance_path,
                        disk_path=candidate.disk_path,
                        uid=probed["uid"],
                        gid=probed["gid"],
                        mode=probed["mode"] & 0o7777,
                    )
                )
                continue
            destinations = [
                candidate
                for candidate, stats in candidates
                if stats is not None and stat.S_ISDIR(stats["mode"])
            ]
            if len(destinations) != 1:
                raise ConfigBackupError(
                    "path_resolution_failed",
                    (
                        f"No unique destination for {entry.path} exists on the "
                        "staged disk"
                        if not destinations
                        else f"The destination for {entry.path} is ambiguous "
                        "across the staged disk's filesystems"
                    )
                    + "; restore does not create or choose directories.",
                )
            candidate = destinations[0]
            plans.append(
                _RestorePlan(
                    write=entry,
                    device=candidate.device,
                    appliance_path=candidate.appliance_path,
                    disk_path=candidate.disk_path,
                    uid=0,
                    gid=0,
                    mode=0o600,
                )
            )
        return plans

    def _probe_stats(
        self,
        command: list[str],
        mounts: list[tuple[str, str]],
        paths: Sequence[str],
    ) -> list[dict[str, int] | None]:
        """One read-only session: ``statns`` every path, marker-separated.

        A path that does not stat — or prints no complete uid/gid/mode —
        reports ``None`` and never aborts the session (ignore-errors
        prefix); the session itself failing is an appliance failure of the
        write, typed ``restore_write_failed``.
        """
        token = uuid.uuid4().hex
        markers: list[str] = []
        script: list[str] = ["run", *self._mount_script(mounts)]
        for path in paths:
            script.append(f"-statns {path}")
            marker = f"@CFGPROBE-{token}-{len(markers)}@"
            script.append(f"echo {marker}")
            markers.append(marker)
        script.append("exit")
        result = self._session(command, script)
        if result.returncode != 0:
            raise self._write_failure(result)
        parts = _split_on_markers(result.stdout or "", markers)
        probed: list[dict[str, int] | None] = []
        for part in parts:
            values: dict[str, int] = {}
            for line in part.splitlines():
                match = _STATNS_RE.match(line.strip())
                if match:
                    values[match.group(1)] = int(match.group(2))
            if {"mode", "uid", "gid"} <= set(values):
                probed.append(values)
            else:
                probed.append(None)
        return probed

    # -- the single writable session ------------------------------------------

    def _write_files(
        self,
        command: list[str],
        mounts: list[tuple[str, str]],
        plans: Sequence[_RestorePlan],
    ) -> tuple[ResolvedRestoreFile, ...]:
        """Run the writable session; upload, metadata, atomic rename.

        Only the filesystems that hold a resolved target are mounted, and
        writable — nothing else on the disk is touched. Every command after
        the mount prologue carries no ignore-errors prefix: an actual write
        or mount error fails the session instead of silently claiming
        success. Each file is uploaded to a unique sibling temporary path
        in its destination directory, given its metadata there, and renamed
        over the target, so no partial file is ever visible at the
        destination. The session closes with ``exit`` before the resolved
        files are returned.
        """
        devices = list(dict.fromkeys(plan.device for plan in plans))
        write_mounts = [(device, mp) for device, mp in mounts if device in devices]
        token = uuid.uuid4().hex[:12]
        temps: list[str] = []
        script: list[str] = ["run", *self._mount_script(write_mounts, read_only=False)]
        for index, plan in enumerate(plans):
            directory, _, _ = plan.appliance_path.rpartition("/")
            temp = f"{directory}/.config-restore-{token}-{index}.tmp"
            temps.append(temp)
            if plan.write.exists:
                # Not ignored: if the target vanished since the probe, the
                # session must fail rather than write beside it.
                script.append(f"statns {plan.appliance_path}")
            script.append(f"upload {plan.write.payload} {temp}")
            script.append(f"chown {plan.uid} {plan.gid} {temp}")
            # guestfish parses the mode strtol base 0: the legacy octal
            # form (``0640``) is required, a bare ``640`` reads as decimal.
            script.append(f"chmod 0{format(plan.mode, 'o')} {temp}")
            script.append(f"mv {temp} {plan.appliance_path}")
        script.append("exit")
        result = self._session(command, script)
        if result.returncode != 0:
            self._discard_temps(command, write_mounts, temps)
            raise self._write_failure(result)
        return tuple(
            ResolvedRestoreFile(
                path=plan.write.path, fs=plan.device, disk_path=plan.disk_path
            )
            for plan in plans
        )

    def _discard_temps(
        self,
        command: list[str],
        mounts: list[tuple[str, str]],
        temps: Sequence[str],
    ) -> None:
        """Best-effort removal of leftover temp files after a failed write."""
        if not temps:
            return
        script = [
            "run",
            *self._mount_script(mounts, read_only=False),
            *(f"-rm {temp}" for temp in temps),
            "exit",
        ]
        try:
            self._session(command, script)
        except ConfigBackupError:
            pass

    @staticmethod
    def _write_failure(result: subprocess.CompletedProcess[str]) -> ConfigBackupError:
        """A failed write session: first output line only, never a payload."""
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        return ConfigBackupError(
            "restore_write_failed",
            "Writing the staged disk failed"
            + (f": {detail[0]}" if detail else " (guestfish reported an error)"),
            status=500,
        )


# ---------------------------------------------------------------------------
# Staged restore (task 9): clone or create, write, verify, hand over
# ---------------------------------------------------------------------------

#: Every restore stage is a qcow2 image, written and read back as such.
_RESTORE_IMAGE_FORMAT = "qcow2"
#: Review actions that write archive content onto the disk.
_ACTIONABLE_REVIEW_ACTIONS = frozenset({"create", "replace"})
#: Every action a review entry may carry.
_KNOWN_REVIEW_ACTIONS = frozenset({"create", "replace", "unchanged", "disk_only"})


@dataclass(frozen=True)
class StagedRestore:
    """A verified, caller-owned staged disk awaiting publication (#767, task 9).

    ``stage`` is the engine-private disk the writer ran on and the
    independent read-back verified; ``target`` is the node's effective disk
    the publisher (Task 7) will eventually rename it over; ``files`` is the
    resolved provenance of every created/replaced configuration file. The
    caller owns the stage: publishing or discarding it is the caller's job.
    """

    work_dir: Path
    target: Path
    stage: Path
    files: tuple[ResolvedRestoreFile, ...]

    def cleanup(self) -> None:
        """Best-effort removal of the stage — the target and base are never touched."""
        try:
            self.stage.unlink(missing_ok=True)
        except OSError:
            pass


def _default_overlay_copier(stage: Path, base: Path) -> None:
    """Create a fresh copy-on-write qcow2 overlay of ``base`` at ``stage``.

    The local import mirrors the backup engine's cycle avoidance
    (:mod:`app.services.node_runtime_service` reaches into this package
    lazily too). The base is only ever opened read-only — ``qemu-img
    create -b`` consults it to link the backing chain.
    """
    from app.services.node_runtime_service import NodeRuntimeService

    NodeRuntimeService()._create_qemu_overlay(stage, base)


def _fsync_directory(path: Path) -> None:
    """Best-effort directory fsync so a preceding rename/create is durable."""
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


def _fresh_stage_path(root: Path) -> Path:
    """A unique private stage name directly inside the work directory."""
    candidate = root / f".config-restore-stage-{uuid.uuid4().hex}"
    while candidate.exists() or candidate.is_symlink():
        candidate = root / f".config-restore-stage-{uuid.uuid4().hex}"
    return candidate


def _write_host_payload(root: Path, payload: bytes) -> Path:
    """Materialize one verified payload into a private ``0600`` host temp.

    Self-cleans like the overlay clone: the caller registers the path in
    its scratch list only after this returns, so a failed write or fsync
    must remove the partial temp here, before the original error
    propagates. ``os.open`` stays outside the ``try``: an ``O_EXCL``
    collision means someone else owns the name and it is never unlinked.
    """
    path = root / f".config-restore-payload-{uuid.uuid4().hex}"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _clone_stopped_overlay(source: Path, stage: Path) -> None:
    """Copy the stopped overlay's bytes onto the stage; never touch the source.

    The stage lives in the same directory, so a backing reference stored
    relative to the overlay keeps resolving after the copy. The write is
    exclusive, private (``0600``) and fsynced — including its directory —
    before the caller proceeds.
    """
    fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            with open(source, "rb") as inp:
                shutil.copyfileobj(inp, out, 1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        stage.unlink(missing_ok=True)
        raise
    _fsync_directory(stage.parent)


def _plan_review_actions(
    review: Any, backup: VerifiedBackup
) -> list[tuple[str, str]]:
    """Validate the review; return its ``(path, action)`` writes in review order.

    Runs before anything touches the disk: every ``create``/``replace``
    entry must name a path the verified backup contains, with an archive
    side whose sha256 equals the backup's own record — the bytes about to
    be staged are then exactly the bytes the operator reviewed.
    ``unchanged``/``disk_only`` never write and are only shape-checked.
    Error messages name paths and reasons, never payload text.
    """
    if not isinstance(review, dict) or not isinstance(review.get("files"), list):
        raise ConfigBackupError(
            "invalid_review",
            "The restore review is malformed: it must be an object with a files list.",
            status=400,
        )
    actions: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in review["files"]:
        if not isinstance(entry, dict):
            raise ConfigBackupError(
                "invalid_review",
                "The restore review is malformed: a file entry is not an object.",
                status=400,
            )
        path = entry.get("path")
        action = entry.get("action")
        if not isinstance(path, str) or not isinstance(action, str):
            raise ConfigBackupError(
                "invalid_review",
                "The restore review is malformed: every entry needs a path and an action.",
                status=400,
            )
        if action not in _KNOWN_REVIEW_ACTIONS:
            raise ConfigBackupError(
                "invalid_review",
                f"The restore review names an unknown action for {path}.",
                status=400,
            )
        if path in seen:
            raise ConfigBackupError(
                "invalid_review",
                f"The restore review lists {path} more than once.",
                status=400,
            )
        seen.add(path)
        if action not in _ACTIONABLE_REVIEW_ACTIONS:
            continue
        archive = entry.get("archive")
        digest = archive.get("sha256") if isinstance(archive, dict) else None
        verified = backup.files.get(path)
        if verified is None:
            raise ConfigBackupError(
                "invalid_review",
                f"The restore review would write {path}, which the verified "
                "backup does not contain.",
                status=400,
            )
        if not isinstance(digest, str) or digest != verified.sha256:
            raise ConfigBackupError(
                "invalid_review",
                f"The restore review's digest for {path} does not match the "
                "verified backup.",
                status=400,
            )
        actions.append((path, action))
    return actions


class ConfigRestoreEngine:
    """Stage, write and verify a config restore before it is ever published.

    ``writer`` (a :class:`GuestfishRestoreRunner`), ``reader`` — an
    independent read-only :class:`GuestfishRunner` — and ``overlay_copier``
    (mapping ``(stage, base)`` to a new qcow2 overlay) are injectable for
    tests; the defaults are the real runners and a copier built on the
    runtime service's own overlay creation. Nothing here publishes, drives
    QMP, runs guest commands or logs configuration content — a successful
    result is a caller-owned :class:`StagedRestore` for the Task 7
    publisher.
    """

    def __init__(
        self,
        writer: GuestfishRestoreRunner | None = None,
        reader: GuestfishRunner | None = None,
        overlay_copier: Callable[[Path, Path], None] | None = None,
    ) -> None:
        self._writer = writer if writer is not None else GuestfishRestoreProcessRunner()
        self._reader = reader if reader is not None else GuestfishProcessRunner()
        self._overlay_copier = (
            overlay_copier if overlay_copier is not None else _default_overlay_copier
        )

    def stage(
        self,
        work_dir: Path,
        target: Path,
        base_image: Path | None,
        backup: VerifiedBackup,
        review: dict[str, Any],
    ) -> StagedRestore:
        """Build and verify one staged restore disk.

        ``target`` is the node's current overlay data path, or the overlay
        path a restore would create; ``base_image`` is only consulted when
        no target exists yet and is never opened writable. On success the
        caller owns the returned stage (publish it via Task 7, or
        :meth:`StagedRestore.cleanup`). On any failure the target and base
        are byte-identical to before the call and every scratch byte —
        stage, payload temps, extraction directory — is removed.
        """
        root = self._validated_work_dir(work_dir)
        actions = _plan_review_actions(review, backup)
        target = Path(target)
        base_image = Path(base_image) if base_image is not None else None
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ConfigBackupError(
                "invalid_restore_target",
                f"The restore target ({target.name}) is a symlink or not a "
                "regular file.",
                status=400,
            )
        target_exists = target.is_file()
        if not target_exists:
            if base_image is None:
                raise ConfigBackupError(
                    "invalid_restore_base",
                    "A restore with no existing overlay requires the node's "
                    "base image.",
                    status=400,
                )
            if base_image.is_symlink() or not base_image.is_file():
                raise ConfigBackupError(
                    "invalid_restore_base",
                    f"The restore base image ({base_image.name}) is a symlink, "
                    "missing or not a regular file.",
                    status=400,
                )
        # The recipe travels in the verified manifest; re-validating it
        # yields the current spec set the independent read-back extracts.
        recipe, _entries = _backup._validate_backup_manifest(backup.manifest, backup.name)
        actionable = {path for path, _ in actions}
        specs = [spec for spec in recipe.files if spec.path in actionable]

        stage_path = _fresh_stage_path(root)
        host_temps: list[Path] = []
        extraction: Path | None = None
        try:
            if target_exists:
                _clone_stopped_overlay(target, stage_path)
            else:
                self._overlay_copier(stage_path, base_image)
            writes = []
            for path, action in actions:
                payload_temp = _write_host_payload(root, backup.files[path].payload)
                host_temps.append(payload_temp)
                writes.append(
                    RestoreWrite(
                        path=path,
                        payload=payload_temp,
                        exists=action == "replace",
                    )
                )
            # The writable session runs on the stage only and has closed
            # (the runner's sessions end with ``exit``) before this returns.
            resolved = self._writer.write(stage_path, _RESTORE_IMAGE_FORMAT, writes)
            ordered = self._verified_resolved(actions, resolved)
            for temp in host_temps:
                temp.unlink(missing_ok=True)
            host_temps.clear()
            extraction = Path(
                tempfile.mkdtemp(prefix=".config-restore-extract-", dir=root)
            )
            extracted, _sources = self._reader.extract(
                stage_path, _RESTORE_IMAGE_FORMAT, specs, extraction
            )
            self._verify_readback(actions, backup, extracted)
            shutil.rmtree(extraction, ignore_errors=True)
            extraction = None
            return StagedRestore(
                work_dir=root,
                target=target,
                stage=stage_path,
                files=tuple(ordered),
            )
        except BaseException:
            stage_path.unlink(missing_ok=True)
            for temp in host_temps:
                temp.unlink(missing_ok=True)
            if extraction is not None:
                shutil.rmtree(extraction, ignore_errors=True)
            raise

    @staticmethod
    def _validated_work_dir(work_dir: Path) -> Path:
        """The work directory must be a real directory; staging lives inside it."""
        work_dir = Path(work_dir)
        if work_dir.is_symlink() or not work_dir.is_dir():
            raise ConfigBackupError(
                "invalid_work_dir",
                "The node's work directory is a symlink or not a directory.",
                status=400,
            )
        return work_dir.resolve()

    @staticmethod
    def _verified_resolved(
        actions: list[tuple[str, str]],
        resolved: Sequence[ResolvedRestoreFile],
    ) -> list[ResolvedRestoreFile]:
        """The writer must account for exactly the actionable writes, each
        with concrete provenance — nothing missing, nothing extra, nothing
        unresolved."""
        by_path: dict[str, ResolvedRestoreFile] = {}
        for entry in resolved:
            if entry.path in by_path:
                raise ConfigBackupError(
                    "verification_failed",
                    f"The restore writer resolved {entry.path} more than once "
                    "on the staged disk.",
                    status=500,
                )
            by_path[entry.path] = entry
        expected = {path for path, _ in actions}
        if set(by_path) != expected:
            missing = sorted(expected - set(by_path))
            raise ConfigBackupError(
                "verification_failed",
                (
                    "The restore writer resolved no destination on the staged "
                    "disk for " + ", ".join(missing) + "."
                    if missing
                    else "The restore writer resolved files the review never "
                    "asked to write."
                ),
                status=500,
            )
        ordered = []
        for path, _ in actions:
            entry = by_path[path]
            if not entry.fs or not entry.disk_path:
                raise ConfigBackupError(
                    "verification_failed",
                    f"The restore of {path} resolved no provenance on the "
                    "staged disk.",
                    status=500,
                )
            ordered.append(entry)
        return ordered

    @staticmethod
    def _verify_readback(
        actions: list[tuple[str, str]],
        backup: VerifiedBackup,
        extracted: dict[str, Path],
    ) -> None:
        """Every written path must read back from the stage as the verified
        archive bytes: same size, same SHA-256. Content never reaches the
        error — paths and digests only."""
        for path, _action in actions:
            verified = backup.files[path]
            host_path = extracted.get(path)
            payload = b""
            if host_path is not None:
                try:
                    payload = host_path.read_bytes()
                except OSError:
                    payload = b""
            if host_path is None or len(payload) != verified.size:
                raise ConfigBackupError(
                    "verification_failed",
                    f"The restored file {path} could not be read back from "
                    "the staged disk at its verified size.",
                    status=500,
                )
            if hashlib.sha256(payload).hexdigest() != verified.sha256:
                raise ConfigBackupError(
                    "verification_failed",
                    f"The restored file {path} does not match the verified "
                    "backup on read-back.",
                    status=500,
                )
