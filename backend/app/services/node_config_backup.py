# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""The node configuration backup engine (#428, tier T3).

Backs up the persisted configuration files declared by a template's
``config_backup`` recipe, from a QEMU node's disks:

* **Stopped node** — read-only extraction of the effective disk (the node's
  qcow2 overlay, or the resolved base image when no overlay exists) with a
  single read-only guestfish session. Labelled ``stopped-clean``.
* **Running node, no guest agent** — a point-in-time ``blockdev-backup`` of
  the live overlay driven over QMP into a detached temporary raw target,
  which is then read with the same read-only extraction. Labelled
  ``crash-consistent``: the guest was never quiesced.

Every captured archive carries a manifest with the node/template/image
identity, the method and consistency labels, and a sha256 per file, so a
restore can be verified. There is **no write path**: nothing here ever
issues a guest command, mounts a writable disk, or writes to the node.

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
from typing import Any, BinaryIO, Protocol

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
    "list_config_backup_archives",
    "open_config_backup_archive",
]

#: Per-node overlay filename as created by the QEMU launch path.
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


def _qemu_img_info(disk: Path) -> dict[str, Any]:
    """``qemu-img info`` for the live overlay, before the point-in-time copy."""
    binary = get_settings().QEMU_IMG_BINARY
    try:
        result = subprocess.run(
            [binary, "info", "--output=json", str(disk)],
            capture_output=True, text=True, timeout=60, check=True,
        )
        info = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ConfigBackupError(
            "image_info_failed",
            "The node's live disk could not be inspected before the backup "
            f"({binary} info failed: {exc}).",
            status=500,
        ) from exc
    return info if isinstance(info, dict) else {}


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


class GuestfishRunner(Protocol):
    """Extract guest files from a disk image without a writable path."""

    def extract(
        self,
        disk: Path,
        image_format: str,
        files: Sequence[ConfigBackupFileSpec],
        staging_dir: Path,
    ) -> dict[str, Path]:
        """Download each recipe file into ``staging_dir/<i>/<basename>``.

        A session reading commands from stdin exits at the first command
        that fails, so optional files are requested with guestfish's
        ignore-errors prefix (``-download``); required downloads stay plain
        so a genuinely unreadable disk fails fast. Returns
        ``{guest_path: host_path}`` for the files that landed. A file that
        does not exist in the guest simply does not appear; deciding whether
        that is fatal is the engine's job (it knows the recipe).
        """
        ...


class GuestfishProcessRunner:
    """The default :class:`GuestfishRunner`: one ``guestfish --ro`` session.

    One appliance boot per capture; the ``download`` commands are fed on
    stdin so the (expensive) boot cost is paid once for the whole recipe.
    """

    def extract(
        self,
        disk: Path,
        image_format: str,
        files: Sequence[ConfigBackupFileSpec],
        staging_dir: Path,
    ) -> dict[str, Path]:
        binary = _guestfish_binary()
        if not binary:
            raise ConfigBackupError(
                "guestfish_missing",
                "Read-only disk extraction requires the guestfish tool from the "
                "libguestfs-tools package, which is not installed on this host.",
                status=503,
            )
        staging_dir.mkdir(parents=True, exist_ok=True)
        script: list[str] = []
        for index, spec in enumerate(files):
            guest_path = spec.path
            host_path = staging_dir / str(index) / Path(guest_path).name
            # A missing OPTIONAL file must not abort the session: guestfish
            # exits at the first failed command in a script, so the `-`
            # (ignore-errors) prefix lets later required downloads still run.
            marker = "-" if spec.optional else ""
            script.append(f"{marker}download {guest_path} {host_path}")
        script.append("exit")
        # The equals form is required: guestfish (observed on 1.58.1) parses
        # the space-separated ``--format qcow2`` as a command.
        command = [binary, "--ro", f"--format={image_format}", "-a", str(disk), "-i"]
        try:
            result = subprocess.run(
                command,
                input="\n".join(script) + "\n",
                capture_output=True,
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

        extracted: dict[str, Path] = {}
        for index, spec in enumerate(files):
            host_path = staging_dir / str(index) / Path(spec.path).name
            if host_path.is_file():
                extracted[spec.path] = host_path
        if result.returncode != 0 and not extracted:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            raise ConfigBackupError(
                "guestfish_failed",
                "Reading the node's disks failed"
                + (f": {detail[-1]}" if detail else " (guestfish reported an error)"),
            )
        return extracted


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

    def _find_source_node(self, overlay_basename: str) -> str:
        response = self._call("query-named-block-nodes")
        nodes = response.get("return")
        if not isinstance(nodes, list):
            raise ConfigBackupError(
                "qmp_error", "The live disk backup could not discover the node's disks."
            )
        # The overlay is launched as a qcow2 drive, so the node with the
        # overlay's path and the qcow2 format driver is the virtual disk.
        # The protocol node underneath reports the same filename; copying
        # that one would duplicate the file, not the disk.
        names = [
            str(entry["node-name"])
            for entry in nodes
            if isinstance(entry, dict)
            and entry.get("node-name")
            and str(entry.get("drv") or "") == "qcow2"
            and str(entry.get("file") or "").endswith("/" + overlay_basename)
        ]
        if len(names) != 1:
            raise ConfigBackupError(
                "qmp_disk_not_found",
                f"The node's active disk ({overlay_basename}) could not be identified "
                "uniquely among the running disks.",
                status=502,
            )
        return names[0]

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
        self, socket_path: str | Path, overlay_basename: str, target_dir: Path,
        *, size_bytes: int,
    ) -> Path:
        """Copy the live overlay into a detached raw target; return its path.

        The target file is pre-created host-side at the source disk's virtual
        size — QEMU's file-posix driver does not create missing files, and
        ``blockdev-backup`` refuses a target smaller than the source. The
        caller owns the returned file. On any failure the target file is
        deleted and the QMP job/node are released best-effort.
        """
        source_node = self._find_source_node(overlay_basename)
        if not isinstance(size_bytes, int) or size_bytes <= 0:
            raise ConfigBackupError(
                "image_info_failed",
                "The source disk has no usable virtual size for the backup target.",
                status=500,
            )
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = _utc_now().strftime("%Y%m%dT%H%M%S") + f"-{uuid.uuid4().hex[:8]}"
        target = target_dir / f".qmp-target-{stamp}.raw.tmp"
        if target.exists():
            raise ConfigBackupError(
                "qmp_target_exists",
                "The temporary backup target already exists.",
                status=500,
            )
        target_node = f"config-backup-{stamp}"
        job_id = f"config-backup-{stamp}"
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
            # Concluded: dismiss the job, then release the target node so
            # the file stands alone and readable.
            self._call("job-dismiss", {"id": job_id})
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
        image_info: Callable[[Path], dict[str, Any]] | None = None,
    ) -> None:
        self._guestfish = guestfish_runner or GuestfishProcessRunner()
        self._qmp_transport_factory = qmp_transport or (
            lambda socket_path: QmpSocketTransport(socket_path)
        )
        self._image_info = image_info or _qemu_img_info

    def _source_size(self, overlay: Path) -> int:
        """The live overlay's virtual size, for the point-in-time target."""
        info = self._image_info(overlay)
        size = info.get("virtual-size") if isinstance(info, dict) else None
        if not isinstance(size, int) or size <= 0:
            raise ConfigBackupError(
                "image_info_failed",
                "The node's live disk could not be measured before the backup.",
                status=500,
            )
        return size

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
            if running:
                overlay = work_dir / _OVERLAY_NAME
                if not overlay.is_file():
                    raise ConfigBackupError("no_disk", "The running node has no disk to back up.")
                size_bytes = self._source_size(overlay)
                transport = self._qmp_transport_factory(str(work_dir / "qmp.sock"))
                qmp_target = QmpBlockBackup(transport).capture_disk(
                    str(work_dir / "qmp.sock"), overlay.name, backups_dir,
                    size_bytes=size_bytes,
                )
                disk, image_format, source_disk = qmp_target, "raw", overlay.name
            else:
                overlay = work_dir / _OVERLAY_NAME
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
                extracted = self._guestfish.extract(
                    disk, image_format, recipe.files, staging
                )
                manifest, file_payloads = self._build_manifest(
                    lab_dir, node, recipe, captured_at, state, source_disk, extracted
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
            files.append(
                {
                    "guest_path": spec.path,
                    "member": member,
                    "bytes": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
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


def _manifest_of(path: Path) -> dict[str, Any] | None:
    try:
        with tarfile.open(path, "r:") as archive:
            member = archive.extractfile(_MANIFEST_MEMBER)
            if member is None:
                return None
            manifest = json.loads(member.read())
        return manifest if isinstance(manifest, dict) else None
    except (OSError, ValueError, tarfile.TarError):
        return None


def list_config_backup_archives(work_dir: Path) -> list[dict[str, Any]]:
    """Every published archive of a node, newest first, with a summary."""
    directory = work_dir / _BACKUP_DIR_NAME
    if not directory.is_dir():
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
    """Open one archive for streaming after validating it end to end.

    The name must be a published archive name (no traversal), and the tar
    must contain exactly the manifest plus the recipe's file members. The
    caller owns the returned handle.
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
    handle = None
    try:
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise ValueError("invalid archive permissions")
        handle = open(path, "rb")
        with tarfile.open(fileobj=handle, mode="r:") as archive:
            members = archive.getmembers()
            manifest_members = [m for m in members if m.name == _MANIFEST_MEMBER]
            if len(manifest_members) != 1 or not manifest_members[0].isreg():
                raise ValueError("invalid manifest member")
            for member in members:
                if member.name == _MANIFEST_MEMBER:
                    continue
                if not member.isreg() or not _ARCHIVE_MEMBER_RE.fullmatch(member.name):
                    raise ValueError("invalid archive member")
            manifest_file = archive.extractfile(manifest_members[0])
            if manifest_file is None:
                raise ValueError("missing manifest payload")
            manifest = json.loads(manifest_file.read())
            if not isinstance(manifest, dict) or manifest.get("version") != 1:
                raise ValueError("invalid manifest version")
            declared = {
                str(entry.get("member"))
                for entry in manifest.get("files") or []
                if isinstance(entry, dict)
            }
            present = {m.name for m in members} - {_MANIFEST_MEMBER}
            if declared != present:
                raise ValueError("manifest does not match archive members")
        handle.seek(0)
        result, handle = handle, None
        return result
    except OSError as exc:
        raise ConfigBackupError(
            "backup_not_found",
            f"No configuration backup named {name} is available for this node.",
            status=404,
        ) from exc
    except (ValueError, tarfile.TarError) as exc:
        raise ConfigBackupError(
            "invalid_backup",
            f"The configuration backup {name} is not a valid archive.",
        ) from exc
    finally:
        if handle is not None:
            handle.close()
