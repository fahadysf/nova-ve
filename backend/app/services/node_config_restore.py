# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""The staged-disk configuration writer (#767, task 8).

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
* Read-back verification of the stage is deliberately not done here; that
  is the caller's job before the stage is ever published.

Errors are :class:`ConfigBackupError` with the same typed reasons the
capture uses: ``guestfish_missing`` (503), ``path_resolution_failed``
(400) and ``restore_write_failed`` (500, first appliance output line only,
never configuration payload text).
"""

from __future__ import annotations

import re
import stat
import subprocess
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, Protocol

from app.services import node_config_backup as _backup
from app.services.node_config_backup import (
    ConfigBackupError,
    GuestfishProcessRunner,
    _Candidate,
    _split_on_markers,
    _wildcard_segments,
)

__all__ = [
    "GuestfishRestoreProcessRunner",
    "GuestfishRestoreRunner",
    "ResolvedRestoreFile",
    "RestoreWrite",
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
