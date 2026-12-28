# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""The node configuration backup engine (#428, tier T3).

Backs up the persisted configuration files declared by a template's
``config_backup`` recipe, from a QEMU node's disks:

* **Stopped node** — read-only extraction of the effective disk (the node's
  qcow2 overlay, or the resolved base image when no overlay exists) with
  read-only guestfish sessions. Labelled ``stopped-clean``.
* **Running node, no guest agent** — a point-in-time ``blockdev-backup`` of
  the live overlay driven over QMP into a detached temporary raw target,
  which is then read with the same read-only extraction. Labelled
  ``crash-consistent``: the guest was never quiesced.

Recipe paths are **filesystem-relative** (#704): each one names a path on
whichever filesystem of the node's disk holds it, with an optional single
``*`` segment that the capture expands against the directory's entries. No
guestfish ``-i`` inspection is used — live-boot disks have no inspectable
operating system — the disk's partitions are walked directly.

Every captured archive carries a manifest with the node/template/image
identity, the method and consistency labels, a sha256 per file, and where
each file came from (filesystem device and path on the disk), so a restore
can be verified. There is **no write path**: nothing here ever issues a
guest command, mounts a writable disk, or writes to the node.

The two host dependencies (guestfish, the QMP socket) are injected as
callables so the whole engine is testable without libguestfs or a
hypervisor.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import tarfile
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple, Protocol

from app.config import get_settings

__all__ = [
    "ConfigBackupError",
    "ConfigBackupFileSpec",
    "ConfigBackupRecipe",
    "ConfigBackupEngine",
    "GuestfishRunner",
    "GuestfishProcessRunner",
    "QmpBlockBackup",
    "QmpSocketTransport",
    "VerifiedBackup",
    "VerifiedBackupFile",
    "list_config_backup_archives",
    "open_config_backup_archive",
    "read_config_backup_archive",
    "resolve_single_effective_disk",
]

#: Fallback overlay name for legacy single-disk nodes; a node's real boot disk
#: (managed layout, or a multi-disk node's bootindex holder) is resolved by the
#: planner (``_node_boot_disk``).
_OVERLAY_NAME = "virtioa.qcow2"
#: Directory under a node's work directory holding the backups.
_BACKUP_DIR_NAME = "config-backups"
#: Template recipes may declare at most this many files.
MAX_RECIPE_FILES = 16

#: One guestfish appliance boot per capture, bounded overall.
_GUESTFISH_TIMEOUT_S = 600
#: The QMP backup job poll window.
_QMP_JOB_TIMEOUT_S = 1800.0
_QMP_POLL_INITIAL_S = 0.25
_QMP_POLL_MAX_S = 5.0
#: Socket timeout for one QMP request on the persistent session.
_QMP_SOCKET_TIMEOUT_S = 60.0

#: Archive names are ``<UTC stamp>-<method>.tar``; the ``-<n>`` disambiguator
#: is appended by the capture when the same second already holds an archive.
#: A full match of this pattern can never contain a path separator.
_ARCHIVE_NAME_RE = re.compile(r"\d{8}T\d{6}Z-(stopped|running)(-\d+)?\.tar")
#: Members of a published archive: the manifest plus the captured files.
_ARCHIVE_MEMBER_RE = re.compile(r"files/\d+/[A-Za-z0-9][A-Za-z0-9._-]*")
_MANIFEST_MEMBER = "manifest.json"

#: Verified-reading caps (#767): one captured file, the whole payload set and
#: the raw manifest may never exceed these. Declared sizes are checked
#: before any payload byte is read, so a tampered archive cannot make the
#: loader allocate (or hash) an unchecked giant member.
MAX_BACKUP_FILE_BYTES = 16 * 1024 * 1024
MAX_BACKUP_PAYLOAD_BYTES = 64 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024


class ConfigBackupError(Exception):
    """A refusal with a machine-readable reason and an HTTP status."""

    def __init__(self, reason: str, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.status = status


def _utc_now() -> datetime:
    """UTC clock, injectable so tests can pin the capture stamp."""
    return datetime.now(timezone.utc)


def _sleep(seconds: float) -> None:
    """Injectable pause between QMP job polls."""
    time.sleep(seconds)


def _resolve_node_image(node: dict[str, Any]) -> Path | None:
    """The node's declared base image, resolved under the images directory."""
    from app.services.node_runtime_service import iter_qemu_media_candidates  # local: avoid cycles

    name = str(node.get("image") or "").strip()
    if not name:
        return None
    return next(iter_qemu_media_candidates(get_settings().IMAGES_DIR, name), None)


def _node_boot_disk(node: dict[str, Any], work_dir: Path) -> Path | None:
    """The disk the node boots from, as its QEMU argv names it (#701).

    A node with a managed ``extras.disks`` layout yields its ``boot: true``
    disk (the presentation path QEMU runs). A legacy node yields today's
    planner choice: ``virtioa.qcow2`` for a single-disk node — unchanged —
    and, for a multi-disk node, the overlay that actually holds the bootindex
    instead of a ``virtioa.qcow2`` that never exists there.
    """
    from app.services.node_runtime_service import qemu_boot_disk_overlay  # local: avoid cycles

    return qemu_boot_disk_overlay(node, work_dir, get_settings().IMAGES_DIR)


def resolve_single_effective_disk(node: dict[str, Any], work_dir: Path) -> Path:
    """The one attached disk a restore may target (#767, task 6).

    A managed ``extras.disks`` layout must have exactly one attached disk; a
    legacy node's image media must plan exactly one. Zero attached disks
    raise ``no_disk``; more than one refuses with ``multi_disk_unsupported``
    (422): a restore writes one boot disk and never guesses which. With
    exactly one, the effective disk mirrors capture and diff: the boot
    overlay/presentation file when it exists, else the resolved base image,
    else ``no_disk``. The read-only diff of a stopped multi-disk node stays
    supported; only restore is restricted to a single disk. Factored here so
    the restore execution path can reuse the exact same resolution.
    """
    from app.services.node_runtime_service import (  # local: avoid cycles
        discover_qemu_media,
        disk_layout_from_extras,
        plan_disks_from_layout,
        plan_qemu_disks,
    )

    images_dir = get_settings().IMAGES_DIR
    layout = disk_layout_from_extras(node)
    if layout is not None:
        attached = len(plan_disks_from_layout(layout, work_dir, images_dir))
    else:
        image_name = str(node.get("image", "")).strip()
        disks, _ = discover_qemu_media(images_dir, image_name)
        attached = len(plan_qemu_disks(node, disks))
    if attached == 0:
        raise ConfigBackupError(
            "no_disk", "The node has no disk to restore its configuration onto."
        )
    if attached > 1:
        raise ConfigBackupError(
            "multi_disk_unsupported",
            f"The node has {attached} attached disks; restoring a "
            "configuration backup writes exactly one boot disk.",
            status=422,
        )

    overlay = _node_boot_disk(node, work_dir) or work_dir / _OVERLAY_NAME
    image = _resolve_node_image(node)
    if overlay.is_file():
        return overlay
    if image is not None and image.is_file():
        return image
    raise ConfigBackupError(
        "no_disk", "The node has no disk to restore its configuration onto."
    )


# ---------------------------------------------------------------------------
# Recipe data (validated by the template service)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConfigBackupFileSpec:
    """One guest file a recipe wants captured."""

    path: str
    optional: bool = False

    def as_declared(self) -> dict[str, Any]:
        return {"path": self.path, "optional": self.optional}


@dataclass(frozen=True)
class ConfigBackupRecipe:
    """A template's declared backup recipe: what to capture, and why."""

    notes: str | None
    files: tuple[ConfigBackupFileSpec, ...] = field(default_factory=tuple)

    def as_declared(self) -> dict[str, Any]:
        return {
            "notes": self.notes,
            "files": [entry.as_declared() for entry in self.files],
        }


# ---------------------------------------------------------------------------
# Read-only guestfish extraction
# ---------------------------------------------------------------------------


def _guestfish_binary() -> str | None:
    return shutil.which("guestfish")


#: The one wildcard segment a recipe path may declare (#704).
_WILDCARD_SEGMENT = "*"
#: A directory entry a wildcard may expand to: the same charset as literal
#: recipe segments, so resolved names stay command-stream-safe and can
#: never collide with a marker (they cannot contain ``@``).
_ENTRY_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
#: A partition device as printed by ``list-partitions`` (one per line).
_DEVICE_RE = re.compile(r"/dev/[A-Za-z0-9/._-]+")
#: Filesystem types that can never hold a readable file.
_UNMOUNTABLE_TYPES = frozenset({"", "swap", "unknown"})


def _wildcard_segments(path: str) -> tuple[list[str], list[str]] | None:
    """Split a validated recipe path around its ``*`` segment.

    Returns ``(segments_before, segments_after)`` — both relative to a
    filesystem root, the leading ``/`` already dropped — or ``None`` for
    a plain path.
    """
    segments = path[1:].split("/")
    for index, segment in enumerate(segments):
        if segment == _WILDCARD_SEGMENT:
            return segments[:index], segments[index + 1:]
    return None


def _mountpoint(index: int) -> str:
    """The guestfish mountpoint of the n-th mountable filesystem (1-based).

    Nothing is ever mounted at ``/`` itself: the first filesystem mounted
    there would shadow every sibling mountpoint (``mount`` resolves ``/2``
    inside the filesystem mounted at ``/``, and a read-only mount cannot
    create the directory), so each filesystem gets its own pre-created
    numbered mountpoint — guestfish's documented pattern for mixing
    unrelated read-only filesystems. Mountpoint numbers are internal:
    provenance is recorded against the filesystem, never the mountpoint.
    """
    return f"/{index}"


def _split_on_markers(output: str, markers: list[str]) -> list[str]:
    """Split one session's combined output stream on its marker lines.

    Marker ``k`` is echoed right after the ``ls`` it closes, so the text
    between marker ``k-1`` and marker ``k`` is that ``ls``'s output (the
    text before the first marker also carries the session's earlier
    output — anything that is not a plain entry name is filtered by the
    caller). Text after the last marker is dropped.
    """
    parts: list[list[str]] = [[] for _ in markers]
    index = 0
    for line in output.splitlines():
        if index < len(markers) and line.strip() == markers[index]:
            index += 1
            continue
        if index < len(markers):
            parts[index].append(line)
    return ["\n".join(part) for part in parts]


class _Candidate(NamedTuple):
    """One downloadable occurrence of a recipe file.

    ``appliance_path`` is what the ``download`` command takes (the guestfish
    mountpoint joined onto the file's path); ``device`` and ``disk_path``
    record where the file lives on the disk — the mountpoint stripped, so
    the provenance names the filesystem and the path inside it.
    """

    appliance_path: str
    device: str
    disk_path: str


class GuestfishRunner(Protocol):
    """Extract guest files from a disk image without a writable path."""

    def extract(
        self,
        disk: Path,
        image_format: str,
        files: Sequence[ConfigBackupFileSpec],
        staging_dir: Path,
    ) -> tuple[dict[str, Path], dict[str, tuple[str, str]]]:
        """Download each recipe file into ``staging_dir/<i>/<attempt>/<name>``.

        Recipe paths are relative to a filesystem root on the disk, so the
        runner mounts every mountable partition read-only, resolves each
        path's single wildcard segment (if any) against the directory's
        entries, and downloads the candidates in order — the first one
        that lands wins. Returns ``(extracted, sources)``: the declared
        path of every file that landed, mapped to its staging path, and
        the declared path mapped to ``(filesystem device, path inside
        that filesystem)`` for the manifest's provenance. A file that
        does not exist on the disk simply does not appear; deciding
        whether that is fatal is the engine's job (it knows the recipe).
        """
        ...


class GuestfishProcessRunner:
    """The default :class:`GuestfishRunner`: read-only ``guestfish`` sessions.

    No ``-i`` inspection — live-boot disks have no inspectable operating
    system (#704) — so each capture walks the disk itself, in one-shot
    sessions whose scripts are fully built before the appliance boots (a
    prebuilt script cannot react to output, and interactive driving is
    off the table): one boot enumerates the partitions and their
    filesystem types; a second boot (only when a recipe declares a
    wildcard) mounts every filesystem read-only and lists the wildcard
    directories, unique ``echo`` markers separating the listings in the
    combined stdout/stderr stream; a final boot mounts them again and
    downloads every candidate. The restore writer subclasses this runner
    and reuses the enumeration, session and resolution machinery; its
    writable sessions live in :mod:`app.services.node_config_restore`.
    """

    def extract(
        self,
        disk: Path,
        image_format: str,
        files: Sequence[ConfigBackupFileSpec],
        staging_dir: Path,
    ) -> tuple[dict[str, Path], dict[str, tuple[str, str]]]:
        binary = _guestfish_binary()
        if not binary:
            raise ConfigBackupError(
                "guestfish_missing",
                "Read-only disk extraction requires the guestfish tool from the "
                "libguestfs-tools package, which is not installed on this host.",
                status=503,
            )
        staging_dir.mkdir(parents=True, exist_ok=True)
        # The equals form is required: guestfish (observed on 1.58.1) parses
        # the space-separated ``--format qcow2`` as a command.
        command = [binary, "--ro", f"--format={image_format}", "-a", str(disk)]
        mounts = self._enumerate_mounts(command)
        candidates: dict[str, list[_Candidate]] = {}
        if any(_wildcard_segments(spec.path) is not None for spec in files):
            candidates = self._resolve_wildcards(command, mounts, files)
        return self._download(command, mounts, files, candidates, staging_dir)

    def _session(
        self, command: list[str], script: list[str]
    ) -> subprocess.CompletedProcess[str]:
        """Run one one-shot session; stderr merges into stdout.

        Merging avoids pipe deadlocks (the error output of ``-``-prefixed
        failures would otherwise fill the stderr pipe) and lets the caller
        split the single stream on its markers.
        """
        try:
            return subprocess.run(
                command,
                input="\n".join(script) + "\n",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=_GUESTFISH_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            raise ConfigBackupError(
                "guestfish_timeout",
                "Reading the node's configuration files timed out.",
                status=504,
            ) from exc
        except OSError as exc:
            raise ConfigBackupError(
                "guestfish_failed",
                f"Running guestfish failed: {exc}",
            ) from exc

    @staticmethod
    def _session_failure(result: subprocess.CompletedProcess[str]) -> ConfigBackupError:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        return ConfigBackupError(
            "guestfish_failed",
            "Reading the node's disks failed"
            + (f": {detail[0]}" if detail else " (guestfish reported an error)"),
        )

    def _enumerate_mounts(self, command: list[str]) -> list[tuple[str, str]]:
        """One session: which partitions exist and what they hold.

        Returns the mountable partitions as ``(device, mountpoint)`` in
        partition order. ``list-filesystems`` reports every device's type
        in one command — the per-partition ``vfs-type`` probe would need
        its own appliance boot, because a prebuilt script cannot name
        devices before ``list-partitions`` output has been parsed. Swap,
        unknown and empty types are never mounted.
        """
        result = self._session(
            command, ["run", "list-partitions", "list-filesystems", "exit"]
        )
        if result.returncode != 0:
            # An unreadable disk fails the first session that touches it.
            raise self._session_failure(result)
        devices: list[str] = []
        types: dict[str, str] = {}
        for raw in (result.stdout or "").splitlines():
            line = raw.strip()
            if not line.startswith("/dev/"):
                continue  # appliance/noise lines from the merged stderr
            if ":" in line:
                device, _, fs_type = line.partition(":")
                types[device.strip()] = fs_type.strip()
            elif _DEVICE_RE.fullmatch(line):
                devices.append(line)
        mounts: list[tuple[str, str]] = []
        for device in devices:
            if types.get(device, "").lower() in _UNMOUNTABLE_TYPES:
                continue
            mounts.append((device, _mountpoint(len(mounts) + 1)))
        return mounts

    @staticmethod
    def _mount_script(
        mounts: list[tuple[str, str]], read_only: bool = True
    ) -> list[str]:
        """The mount prologue shared by the resolve, download and write sessions.

        Every command carries guestfish's ignore-errors prefix (``-``): a
        swap partition that slipped through, an unreadable filesystem or
        a failed mount must never abort the session. The capture always
        mounts read-only; the restore writer (#767) passes
        ``read_only=False`` to mount its target filesystems writable.
        """
        verb = "mount-ro" if read_only else "mount"
        return [f"-mkmountpoint {mountpoint}" for _, mountpoint in mounts] + [
            f"-{verb} {device} {mountpoint}" for device, mountpoint in mounts
        ]

    def _resolve_wildcards(
        self,
        command: list[str],
        mounts: list[tuple[str, str]],
        files: Sequence[ConfigBackupFileSpec],
    ) -> dict[str, list[_Candidate]]:
        """One session: expand every wildcard path against the disk.

        Mounts every filesystem read-only and lists the parent directory
        of each wildcard segment; a unique marker (echoed with a per-run
        uuid) closes every ``ls`` so the listings can be split out of the
        combined output stream. Only entries whose names fit the recipe
        charset are kept — ``.``, ``..`` and error lines never match —
        sorted, in mountpoint order: the order the download session tries
        them in.
        """
        token = uuid.uuid4().hex
        markers: list[str] = []
        planned: list[tuple[ConfigBackupFileSpec, str, str, list[str], list[str]]] = []
        script: list[str] = ["run", *self._mount_script(mounts)]
        for spec in files:
            split = _wildcard_segments(spec.path)
            if split is None:
                continue
            prefix, suffix = split
            for device, mountpoint in mounts:
                script.append(f"-ls {mountpoint}" + (f"/{'/'.join(prefix)}" if prefix else ""))
                marker = f"@CFGPAUSE-{token}-{len(markers)}@"
                script.append(f"echo {marker}")
                markers.append(marker)
                planned.append((spec, device, mountpoint, prefix, suffix))
        script.append("exit")
        result = self._session(command, script)
        if result.returncode != 0:
            raise self._session_failure(result)
        parts = _split_on_markers(result.stdout or "", markers)
        candidates: dict[str, list[_Candidate]] = {}
        for index, (spec, device, mountpoint, prefix, suffix) in enumerate(planned):
            entries = sorted(
                stripped
                for line in parts[index].splitlines()
                if _ENTRY_NAME_RE.fullmatch(stripped := line.strip())
            )
            for entry in entries:
                relative = "/" + "/".join([*prefix, entry, *suffix])
                candidates.setdefault(spec.path, []).append(
                    _Candidate(mountpoint + relative, device, relative)
                )
        return candidates

    def _download(
        self,
        command: list[str],
        mounts: list[tuple[str, str]],
        files: Sequence[ConfigBackupFileSpec],
        candidates: dict[str, list[_Candidate]],
        staging_dir: Path,
    ) -> tuple[dict[str, Path], dict[str, tuple[str, str]]]:
        """One session: download every candidate, keep the first that lands.

        Every download carries the ignore-errors prefix, so a missing
        candidate never aborts the session, and each candidate gets its
        own staging slot (``<spec index>/<attempt>/<name>``) so a later
        failure cannot overwrite an earlier success. Plain paths are
        tried at every filesystem root in order; wildcard paths try the
        resolved candidates in mountpoint-then-sorted order.
        """
        script: list[str] = ["run", *self._mount_script(mounts)]
        plan: list[list[tuple[_Candidate, Path]]] = []
        for index, spec in enumerate(files):
            if _wildcard_segments(spec.path) is not None:
                spec_candidates = candidates.get(spec.path, [])
            else:
                spec_candidates = [
                    _Candidate(f"{mountpoint}{spec.path}", device, spec.path)
                    for device, mountpoint in mounts
                ]
            row: list[tuple[_Candidate, Path]] = []
            for attempt, candidate in enumerate(spec_candidates):
                host_path = (
                    staging_dir / str(index) / str(attempt)
                    / Path(candidate.appliance_path).name
                )
                # guestfish's download opens the host file with open(2): it
                # never creates missing parent directories, so every staging
                # slot's directory must exist before the session runs — a
                # failure here is silent (the download is `-`-prefixed).
                host_path.parent.mkdir(parents=True, exist_ok=True)
                script.append(f"-download {candidate.appliance_path} {host_path}")
                row.append((candidate, host_path))
            plan.append(row)
        script.append("exit")
        result = self._session(command, script)
        extracted: dict[str, Path] = {}
        sources: dict[str, tuple[str, str]] = {}
        for spec, row in zip(files, plan):
            for candidate, host_path in row:
                if host_path.is_file():
                    extracted[spec.path] = host_path
                    sources[spec.path] = (candidate.device, candidate.disk_path)
                    break
        if result.returncode != 0 and not extracted:
            raise self._session_failure(result)
        return extracted, sources


# ---------------------------------------------------------------------------
# QMP block backup (the running-node point-in-time view)
# ---------------------------------------------------------------------------

QmpTransport = Callable[[str, dict[str, Any] | None], dict[str, Any]]


class QmpSocketTransport:
    """One persistent QMP session: greeting, ``qmp_capabilities``, execute.

    Speaks the same line protocol as the runtime service's one-shot client,
    but keeps the socket open so a capture can issue many commands (job
    polling) on one connection. Events observed between commands are
    collected on ``events`` for the caller to inspect.
    """

    def __init__(self, socket_path: str | Path, *, timeout: float = _QMP_SOCKET_TIMEOUT_S) -> None:
        self.socket_path = str(socket_path)
        self._timeout = timeout
        self._sock: socket.socket | None = None
        self._buffer = b""
        self.events: list[dict[str, Any]] = []

    def _read_line(self) -> dict[str, Any]:
        assert self._sock is not None
        while b"\n" not in self._buffer:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise OSError("qmp socket closed during read")
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return json.loads(line.decode("utf-8"))

    def _connect(self) -> None:
        if not Path(self.socket_path).exists():
            raise FileNotFoundError(f"qmp socket not found: {self.socket_path}")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self._timeout)
        try:
            sock.connect(self.socket_path)
            self._sock = sock
            greeting = self._read_line()  # the QMP banner
            if not isinstance(greeting, dict) or "QMP" not in greeting:
                raise OSError("qmp socket sent no greeting")
            sock.sendall(json.dumps({"execute": "qmp_capabilities"}).encode("utf-8") + b"\n")
            self._await_response()
        except BaseException:
            self.close()
            raise

    def _await_response(self) -> dict[str, Any]:
        assert self._sock is not None
        while True:
            message = self._read_line()
            if not isinstance(message, dict):
                continue
            if "return" in message or "error" in message:
                return message
            self.events.append(message)

    def __call__(self, command: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._sock is None:
            self._connect()
        assert self._sock is not None
        payload: dict[str, Any] = {"execute": command}
        if arguments is not None:
            payload["arguments"] = arguments
        self._sock.sendall(json.dumps(payload).encode("utf-8") + b"\n")
        return self._await_response()

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _qmp_error(command: str, response: dict[str, Any]) -> ConfigBackupError:
    detail = ""
    error = response.get("error")
    if isinstance(error, dict):
        detail = str(error.get("desc") or error.get("class") or "")
    return ConfigBackupError(
        "qmp_error",
        "The live disk backup could not be driven over QMP ("
        + (f"{command}: {detail})" if detail else f"{command} failed)"),
        status=502,
    )


class QmpBlockBackup:
    """Drive a ``blockdev-backup`` job over an injectable QMP transport.

    The target of a ``blockdev-backup`` must be an existing block node, and
    QEMU's file driver never creates the backing file, so the helper first
    creates the target host-side (sparse, at the source disk's virtual size)
    and attaches it as a raw node via ``blockdev-add``, copies the live node
    into it with ``sync: "full"``, waits for the job to conclude, and
    releases the node again. The left-behind file is a standalone raw image
    of the node's whole backing chain as of the moment the job started.
    """

    def __init__(self, transport: QmpTransport) -> None:
        self._transport = transport

    def _call(self, command: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            response = self._transport(command, arguments)
        except (OSError, ValueError) as exc:
            # The hypervisor or its socket failed mid-conversation.
            raise ConfigBackupError(
                "qmp_unreachable", f"The node's QMP control socket failed: {exc}", status=502
            ) from exc
        if isinstance(response, dict) and "error" in response:
            raise _qmp_error(command, response)
        return response if isinstance(response, dict) else {}

    def _best_effort(self, command: str, arguments: dict[str, Any]) -> None:
        try:
            self._call(command, arguments)
        except (ConfigBackupError, OSError):
            pass

    def _job_error_event(self, job_id: str) -> str | None:
        events = getattr(self._transport, "events", None)
        if not isinstance(events, list):
            return None
        for event in reversed(events):
            if not isinstance(event, dict) or event.get("event") != "BLOCK_JOB_ERROR":
                continue
            data = event.get("data")
            if not isinstance(data, dict):
                continue
            if data.get("id") == job_id or data.get("device") == job_id:
                return str(data.get("error") or "the live disk backup job failed")
        return None

    def _find_source(self, overlay: Path) -> tuple[str, int]:
        response = self._call("query-named-block-nodes")
        nodes = response.get("return")
        if not isinstance(nodes, list):
            raise ConfigBackupError(
                "qmp_error", "The live disk backup could not discover the node's disks.",
                status=502,
            )
        # The overlay is launched as a qcow2 drive, but the query walks the
        # whole graph: the backing IMAGE node is qcow2 too and its file ends
        # with the same basename, so a suffix match would see two candidates.
        # Match the node whose file IS the node's overlay (exact path). The
        # same query carries the image's virtual size, which sizes the backup
        # target: reading it over QMP avoids a ``qemu-img info`` that would
        # fight the hypervisor's exclusive image lock on a running node.
        expected = overlay.resolve()
        matches: list[tuple[str, Any]] = []
        for entry in nodes:
            if not isinstance(entry, dict) or not entry.get("node-name"):
                continue
            if str(entry.get("drv") or "") != "qcow2":
                continue
            if Path(str(entry.get("file") or "")).resolve() != expected:
                continue
            matches.append((str(entry["node-name"]), (entry.get("image") or {}).get("virtual-size")))
        if len(matches) != 1:
            raise ConfigBackupError(
                "qmp_disk_not_found",
                f"The node's active disk ({overlay.name}) could not be identified "
                "uniquely among the running disks.",
                status=502,
            )
        name, size = matches[0]
        if not isinstance(size, int) or size <= 0:
            raise ConfigBackupError(
                "qmp_size_unknown",
                "The running disk's size could not be read from the hypervisor.",
                status=502,
            )
        return name, size

    def _await_job(self, job_id: str) -> None:
        deadline = time.monotonic() + _QMP_JOB_TIMEOUT_S
        delay = _QMP_POLL_INITIAL_S
        while True:
            jobs = self._call("query-jobs").get("return") or []
            job = next(
                (entry for entry in jobs if isinstance(entry, dict) and entry.get("id") == job_id),
                None,
            )
            if job is None:
                # A concluded job with auto-dismiss removes itself from
                # query-jobs; a failure announces itself as an event.
                failure = self._job_error_event(job_id)
                if failure:
                    raise ConfigBackupError(
                        "qmp_backup_failed", f"The live disk backup job failed: {failure}", status=502
                    )
                return
            if str(job.get("status") or "") == "concluded":
                error = job.get("error")
                if error:
                    raise ConfigBackupError(
                        "qmp_backup_failed", f"The live disk backup job failed: {error}", status=502
                    )
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ConfigBackupError(
                    "qmp_backup_timeout",
                    "The live disk backup did not finish in time.",
                    status=504,
                )
            _sleep(min(delay, remaining))
            delay = min(delay * 2, _QMP_POLL_MAX_S)

    def capture_disk(
        self, socket_path: str | Path, overlay: Path, target_dir: Path,
    ) -> Path:
        """Copy the live overlay into a detached raw target; return its path.

        The target file is pre-created host-side at the source disk's virtual
        size — QEMU's file-posix driver does not create missing files, and
        ``blockdev-backup`` refuses a target smaller than the source. The
        caller owns the returned file. On any failure the target file is
        deleted and the QMP job/node are released best-effort.
        """
        source_node, size_bytes = self._find_source(overlay)
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = _utc_now().strftime("%Y%m%dT%H%M%S") + f"-{uuid.uuid4().hex[:8]}"
        target = target_dir / f".qmp-target-{stamp}.raw.tmp"
        if target.exists():
            raise ConfigBackupError(
                "qmp_target_exists",
                "The temporary backup target already exists.",
                status=500,
            )
        # QEMU rejects block node names over 31 characters, so the internal
        # node/job names stay short; only the host-side file name carries the
        # full stamp.
        target_node = f"cfgbk-{uuid.uuid4().hex[:12]}"
        job_id = target_node
        try:
            # QEMU's file driver opens but never creates the file: make the
            # target host-side, sparse and exactly the source's virtual size,
            # so the raw node over it reports the right geometry.
            try:
                target.touch()
                os.truncate(target, size_bytes)
            except OSError as exc:
                raise ConfigBackupError(
                    "qmp_target_create_failed",
                    f"Creating the temporary backup target failed: {exc}",
                    status=500,
                ) from exc
            self._call(
                "blockdev-add",
                {
                    "driver": "raw",
                    # ``size`` is the raw driver's option (the assumed size
                    # of the device); the file driver below has no such
                    # member, and passing it there is refused by QEMU.
                    "size": size_bytes,
                    "node-name": target_node,
                    "file": {"driver": "file", "filename": str(target)},
                },
            )
            self._call(
                "blockdev-backup",
                {
                    "device": source_node,
                    "target": target_node,
                    "sync": "full",
                    "job-id": job_id,
                },
            )
            self._await_job(job_id)
            # Concluded: release the job (QEMU's default auto-dismiss may
            # already have removed it) and then the target node, so the file
            # stands alone and readable.
            self._best_effort("job-dismiss", {"id": job_id})
            self._call("blockdev-del", {"node-name": target_node})
            return target
        except BaseException:
            self._best_effort("job-dismiss", {"id": job_id})
            self._best_effort("blockdev-del", {"node-name": target_node})
            target.unlink(missing_ok=True)
            raise


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------


class ConfigBackupEngine:
    """Capture one configuration backup archive from a node's disk.

    ``guestfish_runner`` (a :class:`GuestfishRunner`) and ``qmp_transport``
    (a factory mapping the QMP socket path to a
    ``Callable[[command, arguments], response]`` transport) are injectable
    for tests.
    """

    def __init__(
        self,
        guestfish_runner: GuestfishRunner | None = None,
        qmp_transport: Callable[[str], QmpTransport] | None = None,
    ) -> None:
        self._guestfish = guestfish_runner or GuestfishProcessRunner()
        self._qmp_transport_factory = qmp_transport or (
            lambda socket_path: QmpSocketTransport(socket_path)
        )

    def capture(
        self,
        lab_dir: Path,
        work_dir: Path,
        node: dict[str, Any],
        recipe: ConfigBackupRecipe,
        running: bool,
    ) -> dict[str, Any]:
        """Capture one archive; returns its manifest plus ``name``/``digest``.

        ``lab_dir`` is the lab's runtime directory (its name is the lab id);
        ``work_dir`` the node's. The archive lands in
        ``<work_dir>/config-backups/<stamp>-(stopped|running).tar``.
        """
        backups_dir = work_dir / _BACKUP_DIR_NAME
        backups_dir.mkdir(parents=True, exist_ok=True)
        # Secret-bearing configuration: keep the directory private.
        backups_dir.chmod(0o700)
        captured_at = _utc_now()
        stamp = captured_at.strftime("%Y%m%dT%H%M%SZ")
        state = "running" if running else "stopped"

        qmp_target: Path | None = None
        transport: Any = None
        try:
            boot_disk = _node_boot_disk(node, work_dir)
            if running:
                overlay = boot_disk or work_dir / _OVERLAY_NAME
                if not overlay.is_file():
                    raise ConfigBackupError("no_disk", "The running node has no disk to back up.")
                transport = self._qmp_transport_factory(str(work_dir / "qmp.sock"))
                qmp_target = QmpBlockBackup(transport).capture_disk(
                    str(work_dir / "qmp.sock"), overlay, backups_dir,
                )
                disk, image_format, source_disk = qmp_target, "raw", overlay.name
            else:
                overlay = boot_disk or work_dir / _OVERLAY_NAME
                image = _resolve_node_image(node)
                if overlay.is_file():
                    disk, source_disk = overlay, overlay.name
                elif image is not None and image.is_file():
                    disk, source_disk = image, image.name
                else:
                    raise ConfigBackupError("no_disk", "The node has no disk to back up.")
                image_format = "qcow2"

            staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=backups_dir))
            try:
                extracted, sources = self._guestfish.extract(
                    disk, image_format, recipe.files, staging
                )
                manifest, file_payloads = self._build_manifest(
                    lab_dir, node, recipe, captured_at, state, source_disk,
                    extracted, sources,
                )
                archive_path, digest = self._publish(
                    backups_dir, stamp, state, manifest, file_payloads
                )
            finally:
                shutil.rmtree(staging, ignore_errors=True)
            return {**manifest, "name": archive_path.name, "digest": digest}
        finally:
            if qmp_target is not None:
                qmp_target.unlink(missing_ok=True)
            close = getattr(transport, "close", None)
            if callable(close):
                close()

    def _build_manifest(
        self,
        lab_dir: Path,
        node: dict[str, Any],
        recipe: ConfigBackupRecipe,
        captured_at: datetime,
        state: str,
        source_disk: str,
        extracted: dict[str, Path],
        sources: dict[str, tuple[str, str]],
    ) -> tuple[dict[str, Any], list[tuple[str, bytes]]]:
        files: list[dict[str, Any]] = []
        payloads: list[tuple[str, bytes]] = []
        notes: list[str] = []
        for index, spec in enumerate(recipe.files):
            host_path = extracted.get(spec.path)
            if host_path is None:
                if spec.optional:
                    notes.append(f"skipped optional file {spec.path}: not present on the disk")
                    continue
                raise ConfigBackupError(
                    "file_missing",
                    f"The required configuration file {spec.path} was not found on the node's disk.",
                )
            payload = host_path.read_bytes()
            member = f"files/{index}/{host_path.name}"
            # Provenance: which filesystem of the disk held the file, and
            # the path inside it (wildcards resolved). Informational — a
            # runner that cannot know reports ("unknown", "").
            device, disk_path = sources.get(spec.path, ("unknown", ""))
            files.append(
                {
                    "path": spec.path,
                    "member": member,
                    "bytes": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "fs": device,
                    "disk_path": disk_path,
                }
            )
            payloads.append((member, payload))
        manifest = {
            "version": 1,
            "lab": lab_dir.name,
            "node_id": node.get("id"),
            "node_name": node.get("name"),
            "template": node.get("template"),
            "image": node.get("image"),
            "method": "qmp-blockdev-backup" if state == "running" else "guestfish-ro",
            "consistency": "crash-consistent" if state == "running" else "stopped-clean",
            "source_disk": source_disk,
            "captured_at": captured_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "recipe": recipe.as_declared(),
            "files": files,
            "notes": notes,
        }
        return manifest, payloads

    def _publish(
        self,
        backups_dir: Path,
        stamp: str,
        state: str,
        manifest: dict[str, Any],
        file_payloads: list[tuple[str, bytes]],
    ) -> tuple[Path, str]:
        """Write the tar atomically; never overwrite an existing name."""
        manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
        digest = hashlib.sha256(manifest_bytes).hexdigest()

        final = backups_dir / f"{stamp}-{state}.tar"
        counter = 2
        while final.exists():
            final = backups_dir / f"{stamp}-{state}-{counter}.tar"
            counter += 1
        temporary = backups_dir / f".{final.name}.tmp"
        try:
            with tarfile.open(temporary, "w") as archive:
                member = tarfile.TarInfo(_MANIFEST_MEMBER)
                member.size = len(manifest_bytes)
                member.mode = 0o600
                member.mtime = 0
                archive.addfile(member, io.BytesIO(manifest_bytes))
                for name, payload in file_payloads:
                    member = tarfile.TarInfo(name)
                    member.size = len(payload)
                    member.mode = 0o600
                    member.mtime = 0
                    archive.addfile(member, io.BytesIO(payload))
            temporary.chmod(0o600)
            os.replace(temporary, final)
        except (OSError, tarfile.TarError) as exc:
            temporary.unlink(missing_ok=True)
            raise ConfigBackupError(
                "archive_failed",
                "The configuration backup archive could not be written.",
            ) from exc
        return final, digest


# ---------------------------------------------------------------------------
# Listing and safe opening
# ---------------------------------------------------------------------------


def _published_archive_path(work_dir: Path, name: str) -> Path:
    """Resolve a published archive name to its file, applying the name,
    symlink and permission rules shared by every reader.

    Raises :class:`ConfigBackupError` ``invalid_backup_name`` for names
    outside the published pattern and ``backup_not_found`` (404) for a
    missing archive; a permission violation raises ``ValueError`` for the
    caller to map.
    """
    if not isinstance(name, str) or not _ARCHIVE_NAME_RE.fullmatch(name):
        raise ConfigBackupError(
            "invalid_backup_name", "Invalid configuration backup name."
        )
    path = work_dir / _BACKUP_DIR_NAME / name
    if path.is_symlink() or not path.is_file():
        raise ConfigBackupError(
            "backup_not_found",
            f"No configuration backup named {name} is available for this node.",
            status=404,
        )
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ValueError("invalid archive permissions")
    return path


def _manifest_of(path: Path) -> dict[str, Any] | None:
    try:
        with tarfile.open(path, "r:") as archive:
            member = archive.extractfile(_MANIFEST_MEMBER)
            if member is None:
                return None
            manifest = json.loads(member.read())
        return manifest if isinstance(manifest, dict) else None
    except (OSError, ValueError, RecursionError, tarfile.TarError):
        return None


def list_config_backup_archives(work_dir: Path) -> list[dict[str, Any]]:
    """Every published archive of a node, newest first, with a summary."""
    directory = work_dir / _BACKUP_DIR_NAME
    if directory.is_symlink() or not directory.is_dir():
        return []
    try:
        entries = sorted(directory.iterdir(), key=lambda path: path.name)
    except OSError:
        return []
    summaries: list[dict[str, Any]] = []
    for path in entries:
        if not _ARCHIVE_NAME_RE.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        summary: dict[str, Any] = {
            "name": path.name,
            "bytes": path.stat().st_size,
            "captured_at": None,
            "method": None,
            "consistency": None,
            "files": None,
        }
        manifest = _manifest_of(path)
        if manifest is not None:
            summary.update(
                captured_at=manifest.get("captured_at"),
                method=manifest.get("method"),
                consistency=manifest.get("consistency"),
                files=len(manifest.get("files") or []),
            )
        summaries.append(summary)
    summaries.sort(key=lambda entry: entry["name"], reverse=True)
    return summaries


def open_config_backup_archive(work_dir: Path, name: str) -> BinaryIO:
    """Open one archive for streaming after verifying it end to end.

    The published-name, symlink and permission rules apply, and the same
    full verification as :func:`read_config_backup_archive` — manifest
    contract, member set, per-file byte counts and SHA-256 digests — runs
    before anything streams: a payload tampered after publication raises
    ``invalid_backup`` instead of reaching the caller. The returned handle
    is caller-owned and rewound to offset 0.
    """
    handle = None
    try:
        path = _published_archive_path(work_dir, name)
        handle = open(path, "rb")
        with tarfile.open(fileobj=handle, mode="r:") as archive:
            _read_verified_members(archive, archive.getmembers(), name)
        handle.seek(0)
        result, handle = handle, None
        return result
    except ConfigBackupError:
        raise
    except OSError as exc:
        raise ConfigBackupError(
            "backup_not_found",
            f"No configuration backup named {name} is available for this node.",
            status=404,
        ) from exc
    except (ValueError, RecursionError, tarfile.TarError) as exc:
        raise ConfigBackupError(
            "invalid_backup",
            f"The configuration backup {name} is not a valid archive.",
        ) from exc
    finally:
        if handle is not None:
            handle.close()


# ---------------------------------------------------------------------------
# Verified reading (the strict loader for diff and restore, #767)
# ---------------------------------------------------------------------------

#: Capture labels a published archive can carry; anything else means the
#: manifest did not come from this engine.
_BACKUP_METHODS = frozenset({"guestfish-ro", "qmp-blockdev-backup"})
_BACKUP_CONSISTENCIES = frozenset({"stopped-clean", "crash-consistent"})
#: The capture stamps ``captured_at`` in strict UTC form.
_CAPTURED_AT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
#: The manifest the capture writes, key for key: unknown or missing fields
#: mean the archive was not produced by this engine (or was tampered with).
_MANIFEST_KEYS = frozenset(
    {
        "version", "lab", "node_id", "node_name", "template", "image",
        "method", "consistency", "source_disk", "captured_at", "recipe",
        "files", "notes",
    }
)
_FILE_ENTRY_KEYS = frozenset({"path", "member", "bytes", "sha256", "fs", "disk_path"})


@dataclass(frozen=True)
class VerifiedBackupFile:
    """One verified file of a configuration backup archive.

    ``path`` is the declared recipe path, ``member`` the archive member it
    was read from, and ``fs``/``disk_path`` the provenance recorded at
    capture time (the disk's filesystem device and the path inside it).
    ``payload`` is only present after every check passed: the byte count
    and SHA-256 recorded in the manifest were re-computed over it.
    """

    path: str
    member: str
    fs: str
    disk_path: str
    payload: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.payload).hexdigest()

    @property
    def size(self) -> int:
        return len(self.payload)


@dataclass(frozen=True)
class VerifiedBackup:
    """A fully verified configuration backup, ready for diff or restore.

    ``files`` is keyed by the declared recipe path. ``manifest_sha256``
    is the digest over the raw manifest bytes, as published by the capture.
    """

    name: str
    manifest: dict[str, Any]
    manifest_sha256: str
    files: dict[str, VerifiedBackupFile]


def _validate_backup_manifest(manifest: Any, name: str) -> tuple[ConfigBackupRecipe, list[dict[str, Any]]]:
    """Validate the parsed manifest against the capture's contract.

    Returns ``(recipe, entries)`` — the recipe re-validated through the
    template service's own rules (a local import: that module already
    imports this one) and the normalized file entries. Every failure is a
    ``ValueError`` naming the problem, never a payload.
    """
    if not isinstance(manifest, dict) or set(manifest) != _MANIFEST_KEYS:
        raise ValueError("manifest fields do not match the published shape")
    if manifest["version"] != 1:
        raise ValueError("unsupported manifest version")
    for key in ("lab", "node_name", "template", "image", "source_disk"):
        if not isinstance(manifest[key], str) or not manifest[key]:
            raise ValueError(f"manifest field {key} is not a non-empty string")
    if not isinstance(manifest["node_id"], int) or isinstance(manifest["node_id"], bool):
        raise ValueError("manifest field node_id is not an integer")
    if manifest["method"] not in _BACKUP_METHODS:
        raise ValueError("manifest field method is not a capture method")
    if manifest["consistency"] not in _BACKUP_CONSISTENCIES:
        raise ValueError("manifest field consistency is not a capture consistency")
    captured_at = manifest["captured_at"]
    if not isinstance(captured_at, str) or not _CAPTURED_AT_RE.fullmatch(captured_at):
        raise ValueError("manifest field captured_at is not a UTC stamp")
    notes = manifest["notes"]
    if not isinstance(notes, list) or any(not isinstance(note, str) for note in notes):
        raise ValueError("manifest field notes is not a list of strings")

    from app.services.template_service import (  # local: avoid cycles
        TemplateError,
        _validate_config_backup,
    )

    try:
        recipe = _validate_config_backup(manifest["recipe"], source=f"config backup {name}")
    except TemplateError as exc:
        raise ValueError(f"manifest recipe is invalid: {exc}") from exc
    if recipe is None:
        raise ValueError("manifest carries no recipe")

    raw_entries = manifest["files"]
    if not isinstance(raw_entries, list):
        raise ValueError("manifest field files is not a list")
    declared_paths = {spec.path for spec in recipe.files}
    entries: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    seen_members: set[str] = set()
    for raw in raw_entries:
        if not isinstance(raw, dict) or set(raw) != _FILE_ENTRY_KEYS:
            raise ValueError("a manifest file entry has unexpected fields")
        path = raw["path"]
        if not isinstance(path, str) or path not in declared_paths or path in seen_paths:
            raise ValueError("a manifest file entry declares an unknown or duplicate path")
        seen_paths.add(path)
        member = raw["member"]
        if (
            not isinstance(member, str)
            or not _ARCHIVE_MEMBER_RE.fullmatch(member)
            or member in seen_members
        ):
            raise ValueError("a manifest file entry declares an invalid or duplicate member")
        seen_members.add(member)
        size = raw["bytes"]
        if (
            not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
            or size > MAX_BACKUP_FILE_BYTES
        ):
            raise ValueError("a manifest file entry declares an invalid size")
        digest = raw["sha256"]
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise ValueError("a manifest file entry declares an invalid digest")
        fs, disk_path = raw["fs"], raw["disk_path"]
        if not isinstance(fs, str) or not fs or not isinstance(disk_path, str):
            raise ValueError("a manifest file entry declares invalid provenance")
        entries.append(
            {
                "path": path,
                "member": member,
                "bytes": size,
                "sha256": digest,
                "fs": fs,
                "disk_path": disk_path,
            }
        )
    for spec in recipe.files:
        if not spec.optional and spec.path not in seen_paths:
            raise ValueError("a required recipe file is missing from the manifest")
    return recipe, entries


def _read_verified_members(
    archive: tarfile.TarFile, members: list[tarfile.TarInfo], name: str
) -> VerifiedBackup:
    """Read and verify every member of an already-open archive."""
    if len(members) > MAX_RECIPE_FILES + 1:
        raise ValueError("the archive declares too many members")
    by_name: dict[str, tarfile.TarInfo] = {}
    manifest_member: tarfile.TarInfo | None = None
    for member in members:
        if member.name in by_name:
            raise ValueError("the archive declares a member more than once")
        by_name[member.name] = member
        if member.name == _MANIFEST_MEMBER:
            if not member.isreg():
                raise ValueError("the manifest member is not a regular file")
            manifest_member = member
            continue
        if not member.isreg() or not _ARCHIVE_MEMBER_RE.fullmatch(member.name):
            raise ValueError("the archive declares a member outside the allowlist")
    if manifest_member is None:
        raise ValueError("the archive has no manifest")

    # The manifest itself is bounded before a single byte is read.
    if manifest_member.size > MAX_MANIFEST_BYTES:
        raise ValueError("the manifest is larger than the published limit")
    manifest_handle = archive.extractfile(manifest_member)
    if manifest_handle is None:
        raise ValueError("the manifest payload cannot be read")
    raw_manifest = manifest_handle.read(MAX_MANIFEST_BYTES + 1)
    if len(raw_manifest) > MAX_MANIFEST_BYTES:
        raise ValueError("the manifest is larger than the published limit")
    try:
        manifest = json.loads(raw_manifest)
    except ValueError as exc:
        raise ValueError("the manifest is not valid JSON") from exc
    _recipe, entries = _validate_backup_manifest(manifest, name)

    declared_members = {entry["member"] for entry in entries}
    if declared_members != set(by_name) - {_MANIFEST_MEMBER}:
        raise ValueError("the manifest does not match the archive members")
    if sum(entry["bytes"] for entry in entries) > MAX_BACKUP_PAYLOAD_BYTES:
        raise ValueError("the declared payloads exceed the published limit")

    files: dict[str, VerifiedBackupFile] = {}
    for entry in entries:
        member = by_name[entry["member"]]
        # The tar header's size is checked against the manifest before the
        # payload is read: a tampered member can never make the loader
        # allocate (or hash) more than the verified cap.
        if member.size != entry["bytes"]:
            raise ValueError("a member's size does not match the manifest")
        payload_handle = archive.extractfile(member)
        if payload_handle is None:
            raise ValueError("a member payload cannot be read")
        payload = payload_handle.read(MAX_BACKUP_FILE_BYTES + 1)
        if len(payload) != entry["bytes"]:
            raise ValueError("a payload's byte count does not match the manifest")
        if hashlib.sha256(payload).hexdigest() != entry["sha256"]:
            raise ValueError("a payload's digest does not match the manifest")
        files[entry["path"]] = VerifiedBackupFile(
            path=entry["path"],
            member=entry["member"],
            fs=entry["fs"],
            disk_path=entry["disk_path"],
            payload=payload,
        )
    return VerifiedBackup(
        name=name,
        manifest=manifest,
        manifest_sha256=hashlib.sha256(raw_manifest).hexdigest(),
        files=files,
    )


def read_config_backup_archive(work_dir: Path, name: str) -> VerifiedBackup:
    """Read one archive into memory, verifying every byte before returning it.

    Beyond the published-name, symlink and permission rules, the tar must
    hold exactly one regular manifest and the manifest's declared members
    — no more, no duplicates — the manifest must match the capture's
    contract (identity, method, consistency, a recipe that passes the
    template service's own validation, per-file provenance), every payload
    must fit the per-file and aggregate caps with byte counts and SHA-256
    digests matching the manifest, and every required recipe file must be
    present. The result is what a diff or a restore may consume.

    Failures are :class:`ConfigBackupError` ``invalid_backup`` naming the
    archive (missing archives stay 404, invalid names keep their own
    reason); no error message ever carries configuration payload text.
    """
    try:
        path = _published_archive_path(work_dir, name)
        with tarfile.open(path, "r:") as archive:
            return _read_verified_members(archive, archive.getmembers(), name)
    except ConfigBackupError:
        raise
    except OSError as exc:
        raise ConfigBackupError(
            "backup_not_found",
            f"No configuration backup named {name} is available for this node.",
            status=404,
        ) from exc
    except (ValueError, RecursionError, tarfile.TarError) as exc:
        raise ConfigBackupError(
            "invalid_backup",
            f"The configuration backup {name} failed verification: {exc}",
        ) from exc
