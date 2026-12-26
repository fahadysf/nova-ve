# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Explicit NVRAM snapshots for Dynamips nodes (#695).

The guest stays authoritative: the operator saves with ``write memory`` in
the console, and Dynamips flushes NVRAM into the VM's ``<platform>_<vm>_rom``
(c3725) or ``<platform>_<vm>_nvram`` (c7200) file. While the node is stopped,
the operator can capture that state as a single ``dynamips-snapshot.tar`` in
the node's work directory; a node whose ``config`` extra is ``Saved``
materializes the archive into a private workspace on its next start instead
of touching the base files.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from .nvram_recovery import (
    MAX_COMPONENT_BYTES,
    NativeComponent,
    NvramRecoveryError,
    NvramRecoveryStore,
)


_logger = logging.getLogger("nova-ve.runtime.dynamips_snapshot")

SNAPSHOT_NAME = "dynamips-snapshot.tar"
SOURCE_NAME = ".dynamips-source.json"
SAVED_WORK_PREFIX = ".dynamips-saved-"
MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1
MAX_MEMBER_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_BYTES = 3 * MAX_MEMBER_BYTES + 1024 * 1024
#: Suffixes captured alongside the required ``_rom`` (or ``_nvram``) store.
OPTIONAL_SUFFIXES = ("nvram", "rommon_vars")
_VM_NAME_RE = r"nv_[A-Za-z0-9][A-Za-z0-9_.-]*_n[0-9]+"
_MEMBER_RE = re.compile(
    rf"^files/(?P<platform>[a-z0-9]+)_(?P<owner>{_VM_NAME_RE}|i[0-9]+)_(?P<suffix>rom|nvram|rommon_vars)$"
)


class DynamipsSnapshotError(RuntimeError):
    """Raised when a Dynamips snapshot cannot be captured, read or applied."""


class DynamipsSnapshotStateError(DynamipsSnapshotError):
    """Component state failure carrying a stable code for typed error translation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class DynamipsSource:
    workspace: str = "."
    platform: str = ""
    vm_name: str = ""
    vm_id: int | None = None
    hypervisor_port: int | None = None
    hypervisor_pid: int | None = None


@dataclass(frozen=True)
class _MemberSpec:
    member_name: str
    suffix: str
    size: int
    sha256: str


def _atomic_private_write(path: Path, payload: bytes) -> None:
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}-", suffix=".tmp", dir=path.parent
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except OSError as exc:
        raise DynamipsSnapshotError(f"could not publish {path.name}") from exc
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _valid_workspace(workspace: str) -> bool:
    return workspace == "." or (
        Path(workspace).name == workspace and workspace.startswith(SAVED_WORK_PREFIX)
    )


def _valid_platform(platform: Any) -> bool:
    return isinstance(platform, str) and bool(re.fullmatch(r"[a-z0-9]+", platform))


def _valid_vm_name(vm_name: Any) -> bool:
    return isinstance(vm_name, str) and bool(re.fullmatch(_VM_NAME_RE, vm_name))


def _validate_source(data: Any) -> DynamipsSource:
    if not isinstance(data, dict):
        raise ValueError("invalid source marker")
    workspace = data.get("workspace")
    platform = data.get("platform")
    vm_name = data.get("vm_name")
    vm_id = data.get("vm_id")
    port = data.get("hypervisor_port")
    pid = data.get("hypervisor_pid")
    if (
        not isinstance(workspace, str)
        or not _valid_workspace(workspace)
        or not _valid_platform(platform)
        or not _valid_vm_name(vm_name)
        or (vm_id is not None and (type(vm_id) is not int or vm_id <= 0))
        or (port is not None and (type(port) is not int or not 1 <= port <= 65535))
        or (pid is not None and (type(pid) is not int or pid <= 0))
    ):
        raise ValueError("invalid source marker")
    return DynamipsSource(
        workspace=workspace,
        platform=platform,
        vm_name=vm_name,
        vm_id=vm_id,
        hypervisor_port=port,
        hypervisor_pid=pid,
    )


def _open_dir_no_follow(path: str | Path, *, dir_fd: int | None = None) -> int:
    return os.open(
        path,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=dir_fd,
    )


class DynamipsSnapshotStore:
    """Reads and publishes Dynamips NVRAM snapshots under a node work dir."""

    @classmethod
    def source_directory(cls, work_dir: Path, source: DynamipsSource, *, vm_root: Path) -> Path:
        if source.workspace == ".":
            return vm_root
        source_dir = work_dir / source.workspace
        try:
            if (
                not _valid_workspace(source.workspace)
                or source_dir.parent != work_dir
                or not stat.S_ISDIR(source_dir.lstat().st_mode)
            ):
                raise DynamipsSnapshotError("managed Dynamips source must be a real contained directory")
        except OSError as exc:
            raise DynamipsSnapshotError("could not inspect the managed Dynamips source directory") from exc
        return source_dir

    @classmethod
    def read_source(cls, work_dir: Path) -> DynamipsSource | None:
        path = work_dir / SOURCE_NAME
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise DynamipsSnapshotError("could not read the last Dynamips launch source") from exc
        try:
            if not stat.S_ISREG(mode):
                raise ValueError("invalid source marker")
            return _validate_source(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise DynamipsSnapshotError("could not read the last Dynamips launch source") from exc

    @classmethod
    def publish_source(cls, work_dir: Path, source: DynamipsSource) -> DynamipsSource | None:
        try:
            validated = _validate_source(source.__dict__)
        except (ValueError, TypeError) as exc:
            raise DynamipsSnapshotError("invalid Dynamips launch source") from exc
        try:
            previous = cls.read_source(work_dir)
        except DynamipsSnapshotError:
            previous = None
        _atomic_private_write(
            work_dir / SOURCE_NAME,
            json.dumps(validated.__dict__, separators=(",", ":")).encode("utf-8"),
        )
        return previous

    @classmethod
    def cleanup_superseded_work(
        cls, work_dir: Path, previous: DynamipsSource | None, current_workspace: str
    ) -> None:
        if previous is None or previous.workspace == "." or previous.workspace == current_workspace:
            return
        cls.discard_work(work_dir, previous.workspace)

    @staticmethod
    def discard_work(work_dir: Path, workspace: str) -> None:
        if not _valid_workspace(workspace) or workspace == ".":
            return
        path = work_dir / workspace
        try:
            if stat.S_ISDIR(path.lstat().st_mode) and not path.is_symlink():
                shutil.rmtree(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            _logger.warning("could not remove superseded Dynamips Saved work %r: %s", path.name, exc)

    @staticmethod
    def _find_artifact(
        directory: Path, platform: str, vm_name: str, vm_id: int | None, suffix: str
    ) -> tuple[Path, str] | None:
        names = [f"{platform}_{vm_name}_{suffix}"]
        if vm_id is not None:
            names.append(f"{platform}_i{vm_id}_{suffix}")
        for name in names:
            candidate = directory / name
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise DynamipsSnapshotError(f"could not inspect Dynamips artifact {name}") from exc
            detail = f"Dynamips artifact {name} must be a regular nonempty file within the size limit"
            if not stat.S_ISREG(info.st_mode):
                raise DynamipsSnapshotStateError("native_unavailable", detail)
            if info.st_size <= 0:
                raise DynamipsSnapshotStateError("native_empty", detail)
            if info.st_size > MAX_MEMBER_BYTES:
                raise DynamipsSnapshotStateError("native_too_large", detail)
            return candidate, suffix
        return None

    @classmethod
    def read_components(
        cls, source_dir: Path, platform: str, vm_name: str, vm_id: int | None = None
    ) -> tuple[NativeComponent, ...]:
        """Read the native NVRAM component files without modifying them."""
        if not _valid_platform(platform) or not _valid_vm_name(vm_name):
            raise DynamipsSnapshotError("invalid Dynamips platform or VM name")
        rom = cls._find_artifact(source_dir, platform, vm_name, vm_id, "rom")
        nvram = cls._find_artifact(source_dir, platform, vm_name, vm_id, "nvram")
        primary = rom or nvram
        if primary is None:
            raise DynamipsSnapshotStateError(
                "nvram_missing",
                "no Dynamips NVRAM state is available to capture. "
                "Start and stop the node once so the emulator writes its NVRAM file, then retry.",
            )
        primary_suffix = primary[1]
        artifacts = [primary]
        for suffix in OPTIONAL_SUFFIXES:
            if suffix == primary_suffix:
                continue
            extra = cls._find_artifact(source_dir, platform, vm_name, vm_id, suffix)
            if extra is not None:
                artifacts.append(extra)

        if source_dir.is_symlink():
            raise DynamipsSnapshotError("Dynamips source directory must not be a symlink")
        try:
            directory_fd = _open_dir_no_follow(source_dir)
        except OSError as exc:
            raise DynamipsSnapshotError("could not open the Dynamips source directory") from exc
        components: list[NativeComponent] = []
        total_bytes = 0
        try:
            for artifact, suffix in artifacts:
                if artifact.parent != source_dir:
                    raise DynamipsSnapshotError("Dynamips artifact escaped its source directory")
                try:
                    fd = os.open(
                        artifact.name,
                        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK,
                        dir_fd=directory_fd,
                    )
                except OSError as exc:
                    raise DynamipsSnapshotError(
                        f"could not read Dynamips artifact {artifact.name}"
                    ) from exc
                with os.fdopen(fd, "rb") as handle:
                    try:
                        info = os.fstat(handle.fileno())
                        if (
                            not stat.S_ISREG(info.st_mode)
                            or info.st_size <= 0
                            or info.st_size > MAX_MEMBER_BYTES
                        ):
                            raise DynamipsSnapshotStateError(
                                "source_changed", "Dynamips artifact changed while capturing"
                            )
                        data = handle.read(MAX_MEMBER_BYTES + 1)
                        if len(data) != info.st_size or not data:
                            raise DynamipsSnapshotStateError(
                                "source_changed", "Dynamips artifact changed while capturing"
                            )
                    except OSError as exc:
                        raise DynamipsSnapshotError(
                            f"could not read Dynamips artifact {artifact.name}"
                        ) from exc
                total_bytes += len(data)
                if total_bytes > MAX_ARCHIVE_BYTES - 64 * 1024:
                    raise DynamipsSnapshotStateError(
                        "native_too_large", "Dynamips artifacts exceed the snapshot size limit"
                    )
                components.append(NativeComponent(artifact.name, suffix, data))
        finally:
            os.close(directory_fd)
        return tuple(components)

    @classmethod
    def capture(
        cls,
        work_dir: Path,
        *,
        vm_root: Path,
        platform: str,
        vm_name: str,
        vm_id: int | None = None,
    ) -> dict[str, Any]:
        if not _valid_platform(platform) or not _valid_vm_name(vm_name):
            raise DynamipsSnapshotError("invalid Dynamips platform or VM name")
        try:
            source = cls.read_source(work_dir)
        except DynamipsSnapshotError as exc:
            raise DynamipsSnapshotError(
                "could not read the last Dynamips launch source; restore it or wipe the node before capturing"
            ) from exc
        if source is not None:
            if source.platform != platform or source.vm_name != vm_name:
                raise DynamipsSnapshotError("the Dynamips launch source does not match this node")
            vm_id = source.vm_id if source.vm_id is not None else vm_id
            source_dir = cls.source_directory(work_dir, source, vm_root=vm_root)
        else:
            source_dir = vm_root

        components = cls.read_components(source_dir, platform, vm_name, vm_id)

        captured_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        snapshot_path = work_dir / SNAPSHOT_NAME
        tmp_path: Path | None = None
        try:
            work_dir.mkdir(parents=True, exist_ok=True)
            payloads = [(item.name, item.data, item.component) for item in components]
            with tempfile.NamedTemporaryFile(
                prefix=".dynamips-snapshot-", suffix=".tmp", dir=work_dir, delete=False
            ) as raw_tmp:
                tmp_path = Path(raw_tmp.name)
            file_entries = [
                {
                    "name": name,
                    "member": f"files/{name}",
                    "role": "rommon-vars" if suffix == "rommon_vars" else "nvram",
                    "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
                for name, data, suffix in payloads
            ]
            manifest_bytes = json.dumps(
                {
                    "version": MANIFEST_VERSION,
                    "kind": "dynamips-nvram-snapshot",
                    "platform": platform,
                    "vm_name": vm_name,
                    "captured_at": captured_at,
                    "files": file_entries,
                },
                indent=2,
                sort_keys=True,
            ).encode("utf-8")
            with tarfile.open(tmp_path, mode="w:") as archive:
                cls._add_bytes(archive, MANIFEST_NAME, manifest_bytes)
                for entry in file_entries:
                    data = next(d for name, d, _ in payloads if name == entry["name"])
                    cls._add_bytes(archive, entry["member"], data)
            with tmp_path.open("rb") as handle:
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, snapshot_path)
            return {
                "name": SNAPSHOT_NAME,
                "bytes": snapshot_path.stat().st_size,
                "captured_at": captured_at,
                "platform": platform,
                "files": len(components),
            }
        except DynamipsSnapshotError:
            raise
        except (OSError, tarfile.TarError) as exc:
            raise DynamipsSnapshotError(
                "could not publish the Dynamips snapshot; the previous snapshot was retained"
            ) from exc
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    @staticmethod
    def _add_bytes(archive: tarfile.TarFile, name: str, payload: bytes) -> None:
        member = tarfile.TarInfo(name)
        member.size = len(payload)
        member.mode = 0o600
        member.mtime = 0
        archive.addfile(member, io.BytesIO(payload))

    @staticmethod
    def _invalid_snapshot() -> DynamipsSnapshotError:
        return DynamipsSnapshotError(
            "No valid Dynamips snapshot is available. Capture a snapshot while the node is stopped."
        )

    @classmethod
    def _open_archive(
        cls, work_dir: Path
    ) -> tuple[BinaryIO, tarfile.TarFile, list[_MemberSpec], dict[str, Any]]:
        handle = None
        try:
            lab_fd = _open_dir_no_follow(work_dir.parent)
            try:
                work_fd = _open_dir_no_follow(work_dir.name, dir_fd=lab_fd)
                try:
                    handle = open(
                        SNAPSHOT_NAME,
                        "rb",
                        opener=lambda name, flags: os.open(
                            name, flags | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK, dir_fd=work_fd
                        ),
                    )
                finally:
                    os.close(work_fd)
            finally:
                os.close(lab_fd)
            info = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or stat.S_IMODE(info.st_mode) & 0o077
                or info.st_size <= 0
                or info.st_size > MAX_ARCHIVE_BYTES
            ):
                raise ValueError("invalid snapshot file")
            archive = tarfile.open(fileobj=handle, mode="r:")
            try:
                members = archive.getmembers()
                if not 2 <= len(members) <= 4 or members[0].name != MANIFEST_NAME:
                    raise ValueError("invalid snapshot member count")
                if not members[0].isreg() or members[0].size > 64 * 1024:
                    raise ValueError("invalid snapshot manifest")
                manifest_raw = archive.extractfile(members[0]).read()  # type: ignore[union-attr]
                manifest = json.loads(manifest_raw.decode("utf-8"))
                if (
                    not isinstance(manifest, dict)
                    or manifest.get("version") != MANIFEST_VERSION
                    or manifest.get("kind") != "dynamips-nvram-snapshot"
                    or not _valid_platform(manifest.get("platform"))
                    or not _valid_vm_name(manifest.get("vm_name"))
                    or not isinstance(manifest.get("files"), list)
                ):
                    raise ValueError("invalid snapshot manifest")
                specs: list[_MemberSpec] = []
                seen_suffixes: set[str] = set()
                for member, entry in zip(members[1:], manifest["files"], strict=True):
                    if not member.isreg() or member.size <= 0 or member.size > MAX_MEMBER_BYTES:
                        raise ValueError("invalid snapshot member")
                    match = _MEMBER_RE.fullmatch(member.name)
                    if (
                        match is None
                        or match.group("platform") != manifest["platform"]
                        or (match.group("owner").startswith("nv_") and match.group("owner") != manifest["vm_name"])
                    ):
                        raise ValueError("invalid snapshot member name")
                    suffix = match.group("suffix")
                    if suffix in seen_suffixes or not isinstance(entry, dict) or entry.get("member") != member.name:
                        raise ValueError("duplicate or mismatched snapshot member")
                    seen_suffixes.add(suffix)
                    sha = entry.get("sha256")
                    if entry.get("bytes") != member.size or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
                        raise ValueError("invalid snapshot manifest entry")
                    extracted = archive.extractfile(member)
                    if extracted is None:
                        raise ValueError("missing snapshot payload")
                    digest = hashlib.sha256()
                    size = 0
                    with extracted:
                        while chunk := extracted.read(1024 * 1024):
                            digest.update(chunk)
                            size += len(chunk)
                    if size != member.size or digest.hexdigest() != sha:
                        raise ValueError("snapshot payload digest mismatch")
                    specs.append(_MemberSpec(member.name, suffix, member.size, sha))
                if "rom" not in seen_suffixes and "nvram" not in seen_suffixes:
                    raise ValueError("snapshot has no NVRAM payload")
                handle.seek(0)
                result = handle, archive, specs, manifest
                handle = None
                return result
            except Exception:
                archive.close()
                raise
        except (OSError, ValueError, tarfile.TarError, RecursionError) as exc:
            if handle is not None:
                handle.close()
            raise cls._invalid_snapshot() from exc
        finally:
            if handle is not None:
                handle.close()

    @classmethod
    def open_snapshot(cls, work_dir: Path) -> BinaryIO:
        """Open and validate the node's snapshot; the caller owns the handle."""
        handle, archive, _, _ = cls._open_archive(work_dir)
        archive.close()
        handle.seek(0)
        return handle

    @staticmethod
    def _saved_mode_requirement() -> DynamipsSnapshotError:
        return DynamipsSnapshotError(
            "Saved mode requires a valid explicitly captured Dynamips snapshot. "
            "Capture a snapshot while the node is stopped, then retry."
        )

    @classmethod
    def _read_common_point(
        cls, store: NvramRecoveryStore, platform: str
    ) -> list[tuple[str, bytes]] | None:
        """Resolve the selected common recovery point into Dynamips payloads.

        Returns ``None`` when no point is active; any invalid selection or
        identity mismatch fails closed. The verified point handle is always
        closed before returning.
        """
        try:
            point = store.open_active()
        except (NvramRecoveryError, OSError) as exc:
            raise cls._saved_mode_requirement() from exc
        if point is None:
            return None
        try:
            manifest = point.manifest
            node = manifest.get("node") if isinstance(manifest, dict) else None
            runtime = manifest.get("runtime") if isinstance(manifest, dict) else None
            if not isinstance(node, dict) or node.get("type") != "dynamips":
                raise ValueError("the selected recovery point is not a Dynamips NVRAM capture")
            if not isinstance(runtime, dict) or runtime.get("application_id") is not None:
                raise ValueError("the selected recovery point runtime identity is invalid")
            captured_platform = runtime.get("platform")
            if captured_platform != platform:
                raise DynamipsSnapshotError(
                    f"The selected NVRAM recovery point was captured for platform "
                    f"{captured_platform}, not {platform}. "
                    "Select a recovery point for this platform, then retry."
                )
            members: list[tuple[str, str, int]] = []
            seen: set[str] = set()
            for entry in point.components:
                if not isinstance(entry, dict):
                    raise ValueError("the selected recovery point component identity is invalid")
                component = entry.get("component")
                member = entry.get("member")
                size = entry.get("bytes")
                if (
                    component not in ("rom", "nvram", "rommon_vars")
                    or component in seen
                    or not isinstance(member, str)
                    or not member.startswith("files/")
                    or type(size) is not int
                    or not 0 < size <= MAX_COMPONENT_BYTES
                ):
                    raise ValueError("the selected recovery point component identity is invalid")
                seen.add(component)
                members.append((component, member, size))
            if not seen & {"rom", "nvram"}:
                raise ValueError("the selected recovery point has no NVRAM payload")
            point.handle.seek(0)
            with tarfile.open(fileobj=point.handle, mode="r:") as archive:
                payloads: list[tuple[str, bytes]] = []
                for component, member, size in members:
                    extracted = archive.extractfile(member)
                    if extracted is None:
                        raise ValueError("the selected recovery point payload is missing")
                    with extracted:
                        data = extracted.read(MAX_COMPONENT_BYTES + 1)
                    if len(data) != size:
                        raise ValueError("the selected recovery point payload size is invalid")
                    payloads.append((component, bytes(data)))
            return payloads
        except DynamipsSnapshotError:
            raise
        except (KeyError, TypeError, ValueError, OSError, tarfile.TarError) as exc:
            raise cls._saved_mode_requirement() from exc
        finally:
            point.close()

    @classmethod
    def _materialize_common(
        cls, work_dir: Path, *, platform: str, vm_name: str, payloads: list[tuple[str, bytes]]
    ) -> Path:
        saved_work: Path | None = None
        try:
            saved_work = Path(tempfile.mkdtemp(prefix=SAVED_WORK_PREFIX, dir=work_dir))
            os.chmod(saved_work, 0o700)
            for component, data in payloads:
                target = saved_work / f"{platform}_{vm_name}_{component}"
                descriptor = os.open(
                    target,
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
            return saved_work
        except Exception as exc:
            if saved_work is not None:
                cls.discard_work(work_dir, saved_work.name)
            raise cls._invalid_snapshot() from exc

    @classmethod
    def materialize(cls, work_dir: Path, *, platform: str, vm_name: str) -> Path:
        """Extract the snapshot into a fresh private workspace for a Saved start."""
        if not _valid_platform(platform) or not _valid_vm_name(vm_name):
            raise cls._invalid_snapshot()
        store = NvramRecoveryStore(work_dir)
        try:
            root_stat = store.root.lstat()
        except FileNotFoundError:
            root_stat = None
        if root_stat is not None:
            if not stat.S_ISDIR(root_stat.st_mode):
                raise cls._saved_mode_requirement()
            payloads = cls._read_common_point(store, platform)
            if payloads is not None:
                return cls._materialize_common(
                    work_dir, platform=platform, vm_name=vm_name, payloads=payloads
                )
        try:
            handle, archive, specs, manifest = cls._open_archive(work_dir)
        except DynamipsSnapshotError as exc:
            raise cls._saved_mode_requirement() from exc
        if manifest["platform"] != platform:
            handle.close()
            archive.close()
            raise DynamipsSnapshotError(
                f"The saved Dynamips snapshot was captured for platform {manifest['platform']}, "
                f"not {platform}. Capture a snapshot for this platform, then retry."
            )
        saved_work: Path | None = None
        try:
            with handle, archive:
                saved_work = Path(tempfile.mkdtemp(prefix=SAVED_WORK_PREFIX, dir=work_dir))
                os.chmod(saved_work, 0o700)
                for spec in specs:
                    target = saved_work / f"{platform}_{vm_name}_{spec.suffix}"
                    extracted = archive.extractfile(spec.member_name)
                    if extracted is None:
                        raise ValueError("missing snapshot payload")
                    with extracted, target.open("xb") as out:
                        os.chmod(target, 0o600)
                        shutil.copyfileobj(extracted, out)
                        if out.tell() != spec.size:
                            raise ValueError("snapshot payload size mismatch")
            return saved_work
        except Exception as exc:
            if saved_work is not None:
                cls.discard_work(work_dir, saved_work.name)
            raise cls._invalid_snapshot() from exc
