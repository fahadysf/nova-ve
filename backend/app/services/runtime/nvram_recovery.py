"""Versioned NVRAM recovery-point archive model, store, and strict validation."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

POINT_NAME_RE = re.compile(r"^\d{8}T\d{6}Z(?:-[a-z0-9]+(?:-[a-z0-9]+)*)?\.tar$")
POINT_STAMP_LEN = len("20000101T000000Z")
POINT_TEMP_RE = re.compile(r"^\.\d{8}T\d{6}Z(?:-[a-z0-9]+(?:-[a-z0-9]+)*)?\.tar\.tmp$")
POINTER_TEMP_NAME = ".active.json.tmp"
HEX_RE = re.compile(r"^[0-9a-f]{64}$")
LABEL_RE = re.compile(r"[A-Za-z0-9 ._-]+")
CAPTURED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
MAX_LABEL_CHARS = 64
MANIFEST_KEYS = {
    "version", "kind", "name", "label", "captured_at", "legacy_source", "lab_id",
    "node", "runtime", "files",
}
NODE_KEYS = {"id", "name", "type", "template", "image"}
RUNTIME_KEYS = {"platform", "application_id", "vm_name", "vm_id"}
FILE_KEYS = {"name", "member", "component", "bytes", "sha256"}
MAX_COMPONENT_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024
MAX_POINTER_BYTES = 4096


class NvramRecoveryError(RuntimeError):
    def __init__(self, code: str, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class NativeComponent:
    name: str
    component: str
    data: bytes


@dataclass(frozen=True)
class NativeCapture:
    runtime: dict[str, Any]
    components: tuple[NativeComponent, ...]
    captured_at: str | None = None
    archive_name: str | None = None
    archive_sha256: str | None = None
    archive_bytes: int | None = None
    archive_data: bytes | None = None


@dataclass(frozen=True)
class VerifiedRecoveryPoint:
    name: str
    path: Path
    manifest: dict[str, Any]
    archive_sha256: str
    manifest_sha256: str
    components: tuple[dict[str, Any], ...]
    handle: BinaryIO

    def close(self) -> None:
        self.handle.close()

    def read(self, size: int = -1) -> bytes:
        return self.handle.read(size)

    def __enter__(self) -> "VerifiedRecoveryPoint":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


def validate_point_name(name: str) -> None:
    if not isinstance(name, str) or not POINT_NAME_RE.fullmatch(name):
        raise NvramRecoveryError("invalid_point_name", "Invalid NVRAM recovery point name.")


def _invalid(message: str) -> NvramRecoveryError:
    return NvramRecoveryError("invalid_archive", message)


def validate_manifest(manifest: Any, components: tuple[NativeComponent, ...]) -> None:
    if not isinstance(manifest, dict) or set(manifest) != MANIFEST_KEYS:
        raise _invalid("The recovery point has unknown manifest keys or is incomplete.")
    if (
        type(manifest["version"]) is not int or manifest["version"] != 1
        or manifest["kind"] != "nvram-recovery-point"
    ):
        raise _invalid("The recovery point schema is unsupported.")
    validate_point_name(manifest["name"])
    _validate_label(manifest["label"])
    if not isinstance(manifest["captured_at"], str) or not CAPTURED_AT_RE.fullmatch(manifest["captured_at"]):
        raise _invalid("The recovery point capture timestamp is invalid.")
    if type(manifest["legacy_source"]) is not bool:
        raise _invalid("The recovery point legacy source flag is invalid.")
    if not isinstance(manifest["lab_id"], str) or not manifest["lab_id"].strip():
        raise _invalid("The recovery point lab identity is invalid.")
    _validate_node(manifest["node"])
    if not isinstance(manifest["runtime"], dict) or set(manifest["runtime"]) != RUNTIME_KEYS:
        raise _invalid("The recovery point runtime identity is invalid.")
    if not isinstance(manifest["files"], list) or len(manifest["files"]) != len(components):
        raise _invalid("The recovery point component list is invalid.")
    seen: set[str] = set()
    for entry, native in zip(manifest["files"], components, strict=True):
        if not isinstance(entry, dict) or set(entry) != FILE_KEYS:
            raise _invalid("The recovery point component metadata is invalid.")
        if not isinstance(native.data, bytes) or not native.data:
            raise _invalid("The recovery point component digest, size, or name is invalid.")
        if len(native.data) > MAX_COMPONENT_BYTES:
            raise _invalid("The recovery point component exceeds the size limit.")
        expected = {
            "name": native.name,
            "member": f"files/{native.name}",
            "component": native.component,
            "bytes": len(native.data),
            "sha256": hashlib.sha256(native.data).hexdigest(),
        }
        if (
            entry != expected
            or native.component in seen
            or not isinstance(entry["sha256"], str)
            or not HEX_RE.fullmatch(entry["sha256"])
        ):
            raise _invalid("The recovery point component digest, size, or name is invalid.")
        seen.add(native.component)
    _validate_runtime(manifest)


def _validate_label(label: Any) -> None:
    if label is None:
        return
    if not isinstance(label, str):
        raise _invalid("The recovery point label is invalid.")
    trimmed = label.strip()
    if not 1 <= len(trimmed) <= MAX_LABEL_CHARS or not LABEL_RE.fullmatch(trimmed):
        raise _invalid("The recovery point label is invalid.")


def _validate_node(node: Any) -> None:
    if not isinstance(node, dict) or set(node) != NODE_KEYS:
        raise _invalid("The recovery point node identity is invalid.")
    if type(node["id"]) is not int or node["id"] <= 0:
        raise _invalid("The recovery point node identity is invalid.")
    for key in ("name", "type", "template", "image"):
        if not isinstance(node[key], str) or not node[key].strip():
            raise _invalid("The recovery point node identity is invalid.")


def _validate_runtime(manifest: dict[str, Any]) -> None:
    node_type = manifest["node"]["type"]
    runtime = manifest["runtime"]
    files = manifest["files"]
    components = {item["component"] for item in files}
    if node_type in ("iol", "iou"):
        application_id = runtime["application_id"]
        if (
            type(application_id) is not int or not 1 <= application_id <= 99999
            or len(files) != 1 or components != {"nvram"}
            or files[0]["name"] != f"nvram_{application_id:05d}"
            or any(runtime[key] is not None for key in ("platform", "vm_name", "vm_id"))
        ):
            raise _invalid("The IOL recovery point runtime identity is invalid.")
        return
    if node_type != "dynamips":
        raise _invalid("The recovery point node type is unsupported.")
    platform = runtime["platform"]
    vm_name = runtime["vm_name"]
    vm_id = runtime["vm_id"]
    if (
        not isinstance(platform, str) or not re.fullmatch(r"[a-z0-9]+", platform)
        or not isinstance(vm_name, str)
        or not re.fullmatch(r"nv_[A-Za-z0-9][A-Za-z0-9_.-]*_n[0-9]+", vm_name)
        or (vm_id is not None and (type(vm_id) is not int or vm_id <= 0))
        or runtime["application_id"] is not None
        or not components <= {"rom", "nvram", "rommon_vars"}
        or not components & {"rom", "nvram"}
    ):
        raise _invalid("The Dynamips recovery point runtime identity is invalid.")
    owners = {vm_name}
    if vm_id is not None:
        owners.add(f"i{vm_id}")
    for entry in files:
        expected_names = {f"{platform}_{owner}_{entry['component']}" for owner in owners}
        if entry["name"] not in expected_names:
            raise _invalid("The Dynamips native component name is invalid.")


def _open_dir_no_follow(path: Path, *, dir_fd: int | None = None) -> int:
    return os.open(
        path,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=dir_fd,
    )


def _open_private_dir(path: Path) -> int:
    try:
        directory_fd = _open_dir_no_follow(path)
    except FileNotFoundError:
        try:
            path.mkdir(mode=0o700)
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(path.parent, 0o700)
            path.mkdir(mode=0o700)
        directory_fd = _open_dir_no_follow(path)
    info = os.fstat(directory_fd)
    if not stat.S_ISDIR(info.st_mode):
        os.close(directory_fd)
        raise _invalid("The NVRAM recovery store directory is invalid.")
    if stat.S_IMODE(info.st_mode) & 0o077:
        os.fchmod(directory_fd, 0o700)
    return directory_fd


def _unlink_regular_no_follow(dir_fd: int, name: str) -> bool:
    """Unlink ``name`` below ``dir_fd`` when it is a real regular file.

    Symlinks are never followed, so a planted symlink at a recognized
    temporary name is left for the operator instead of being unlinked.
    """
    try:
        descriptor = os.open(
            name,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK,
            dir_fd=dir_fd,
        )
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return False
    finally:
        os.close(descriptor)
    try:
        os.unlink(name, dir_fd=dir_fd)
    except OSError:
        return False
    return True


def manifest_bytes(manifest: dict[str, Any]) -> bytes:
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()


def _add_member(archive: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o600
    info.mtime = 0
    archive.addfile(info, io.BytesIO(data))


def _atomic_private_write(path: Path, payload: bytes) -> None:
    try:
        directory_fd = _open_private_dir(path.parent)
    except NvramRecoveryError:
        raise
    except OSError as exc:
        raise NvramRecoveryError(
            "store_unavailable", "The NVRAM recovery store is unavailable.", status=409
        ) from exc
    temporary = f".{path.name}.tmp"
    created = False
    try:
        try:
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=directory_fd,
            )
        except FileExistsError as exc:
            raise NvramRecoveryError(
                "store_busy", "The NVRAM recovery selection is being updated.", status=409
            ) from exc
        created = True
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    finally:
        if created:
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
        os.close(directory_fd)


def _read_pointer(path: Path) -> dict[str, Any] | None:
    try:
        directory_fd = _open_private_dir(path.parent)
    except (OSError, NvramRecoveryError) as exc:
        raise NvramRecoveryError(
            "invalid_selection", "The active NVRAM recovery selection is invalid."
        ) from exc
    handle = None
    try:
        try:
            descriptor = os.open(
                path.name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
        except FileNotFoundError:
            return None
        handle = os.fdopen(descriptor, "rb")
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
            raise NvramRecoveryError(
                "invalid_selection", "The active NVRAM recovery selection is invalid."
            )
        if not 0 < info.st_size <= MAX_POINTER_BYTES:
            raise NvramRecoveryError(
                "invalid_selection", "The active NVRAM recovery selection is invalid."
            )
        try:
            payload = handle.read(MAX_POINTER_BYTES + 1)
        except OSError as exc:
            raise NvramRecoveryError(
                "invalid_selection", "The active NVRAM recovery selection is invalid."
            ) from exc
        if len(payload) > MAX_POINTER_BYTES:
            raise NvramRecoveryError(
                "invalid_selection", "The active NVRAM recovery selection is invalid."
            )
        try:
            value = json.loads(payload.decode("utf-8"))
        except (UnicodeError, ValueError) as exc:
            raise NvramRecoveryError(
                "invalid_selection", "The active NVRAM recovery selection is invalid."
            ) from exc
        if not isinstance(value, dict) or set(value) != {"version", "name", "sha256"}:
            raise NvramRecoveryError(
                "invalid_selection", "The active NVRAM recovery selection is invalid."
            )
        if type(value["version"]) is not int or value["version"] != 1:
            raise NvramRecoveryError(
                "invalid_selection", "The active NVRAM recovery selection is invalid."
            )
        try:
            validate_point_name(value["name"])
        except NvramRecoveryError as exc:
            raise NvramRecoveryError(
                "invalid_selection", "The active NVRAM recovery selection is invalid."
            ) from exc
        if not isinstance(value["sha256"], str) or not HEX_RE.fullmatch(value["sha256"]):
            raise NvramRecoveryError(
                "invalid_selection", "The active NVRAM recovery selection is invalid."
            )
        return value
    except OSError as exc:
        raise NvramRecoveryError(
            "invalid_selection", "The active NVRAM recovery selection is invalid."
        ) from exc
    finally:
        if handle is not None:
            handle.close()
        os.close(directory_fd)


def _list_order_key(path: Path) -> tuple[int, int, str]:
    """Newest-first ordering key: publication mtime, collision suffix, then name.

    Point names only carry one-second timestamps, so the persistent file
    metadata is the primary key. The numeric collision suffix and the name
    keep the order deterministic when mtimes tie (for example after a
    bundle import or on coarse-mtime filesystems).
    """
    try:
        mtime_ns = path.lstat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    stem = path.name[: -len(".tar")]
    suffix = stem[POINT_STAMP_LEN:]
    tail = suffix.rsplit("-", 1)[-1] if suffix else ""
    number = int(tail) if tail.isdigit() else 1
    return (-mtime_ns, -number, path.name)


class NvramRecoveryStore:
    """Publishes, verifies, selects, lists, and deletes versioned recovery points."""

    def __init__(self, work_dir: Path) -> None:
        self.work_dir = work_dir
        self.root = work_dir / "nvram-recovery"
        self.points = self.root / "points"
        self.pointer = self.root / "active.json"

    def publish(
        self, name: str, manifest: dict[str, Any], components: tuple[NativeComponent, ...]
    ) -> dict[str, Any]:
        validate_point_name(name)
        manifest = {**manifest, "name": name}
        validate_manifest(manifest, components)
        try:
            directory_fd = _open_private_dir(self.points)
        except NvramRecoveryError:
            raise
        except OSError as exc:
            raise NvramRecoveryError(
                "store_unavailable", "The NVRAM recovery store is unavailable.", status=409
            ) from exc
        temporary = f".{name}.tmp"
        created = False
        try:
            try:
                descriptor = os.open(
                    temporary,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=directory_fd,
                )
            except FileExistsError as exc:
                raise NvramRecoveryError(
                    "point_exists",
                    "The NVRAM recovery point already exists or is being published.",
                    status=409,
                ) from exc
            created = True
            with os.fdopen(descriptor, "wb") as raw:
                with tarfile.open(fileobj=raw, mode="w:") as archive:
                    _add_member(archive, "manifest.json", manifest_bytes(manifest))
                    for component in components:
                        _add_member(archive, f"files/{component.name}", component.data)
                raw.flush()
                os.fsync(raw.fileno())
            try:
                os.link(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            except FileExistsError as exc:
                raise NvramRecoveryError(
                    "point_exists", "The NVRAM recovery point already exists.", status=409
                ) from exc
            os.unlink(temporary, dir_fd=directory_fd)
            try:
                with self.read(name) as verified:
                    return self.summary(verified)
            except Exception:
                try:
                    os.unlink(name, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass
                raise
        finally:
            if created:
                try:
                    os.unlink(temporary, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass
            os.close(directory_fd)

    def read(self, name: str) -> VerifiedRecoveryPoint:
        validate_point_name(name)
        handle = None
        try:
            directory_fd = _open_dir_no_follow(self.points)
            try:
                handle = open(
                    name,
                    "rb",
                    opener=lambda _name, flags: os.open(
                        _name,
                        flags | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK,
                        dir_fd=directory_fd,
                    ),
                )
            finally:
                os.close(directory_fd)
            info = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or stat.S_IMODE(info.st_mode) & 0o077
                or not 0 < info.st_size <= MAX_ARCHIVE_BYTES
            ):
                raise _invalid("The NVRAM recovery archive is invalid.")
            raw = handle.read(MAX_ARCHIVE_BYTES + 1)
            if len(raw) > MAX_ARCHIVE_BYTES:
                raise _invalid("The NVRAM recovery archive exceeds the size limit.")
            archive_sha256 = hashlib.sha256(raw).hexdigest()
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
                members = archive.getmembers()
                if (
                    not 2 <= len(members) <= 4
                    or members[0].name != "manifest.json"
                    or members[0].size > MAX_MANIFEST_BYTES
                ):
                    raise _invalid("The NVRAM recovery archive members are invalid.")
                if any(not member.isreg() for member in members):
                    raise _invalid("The NVRAM recovery archive contains a non-regular member.")
                manifest_file = archive.extractfile(members[0])
                if manifest_file is None:
                    raise _invalid("The NVRAM recovery archive manifest is missing.")
                with manifest_file:
                    manifest_bytes_read = manifest_file.read()
                manifest = json.loads(manifest_bytes_read.decode("utf-8"))
                natives: list[NativeComponent] = []
                for member in members[1:]:
                    if member.size > MAX_COMPONENT_BYTES:
                        raise _invalid("The NVRAM recovery component exceeds the size limit.")
                    extracted = archive.extractfile(member)
                    if extracted is None:
                        raise _invalid("The NVRAM recovery archive member is missing.")
                    with extracted:
                        data = extracted.read()
                    natives.append(
                        NativeComponent(member.name.removeprefix("files/"), "", data)
                    )
                entries = manifest.get("files") if isinstance(manifest, dict) else None
                if not isinstance(entries, list) or len(entries) != len(natives):
                    raise _invalid("The NVRAM recovery component list is invalid.")
                components = tuple(
                    NativeComponent(
                        native.name,
                        entries[index].get("component") if isinstance(entries[index], dict) else None,
                        native.data,
                    )
                    for index, native in enumerate(natives)
                )
                validate_manifest(manifest, components)
                if manifest["name"] != name:
                    raise _invalid(
                        "The recovery point name does not match the archive filename."
                    )
                if [member.name for member in members[1:]] != [entry["member"] for entry in entries]:
                    raise _invalid("The NVRAM recovery member order is invalid.")
            handle.seek(0)
            point = VerifiedRecoveryPoint(
                name,
                self.points / name,
                manifest,
                archive_sha256,
                hashlib.sha256(manifest_bytes_read).hexdigest(),
                tuple(manifest["files"]),
                handle,
            )
            handle = None
            return point
        except NvramRecoveryError:
            raise
        except FileNotFoundError as exc:
            # A well-formed name with no archive behind it is unknown, not
            # corrupt — every caller (open, delete, compare, review, restore)
            # shares the 404 instead of the archive-reader's invalid_archive.
            raise NvramRecoveryError(
                "point_not_found", "The NVRAM recovery point is unknown.", status=404
            ) from exc
        except (OSError, ValueError, UnicodeError, tarfile.TarError, RecursionError) as exc:
            raise _invalid("The NVRAM recovery archive is invalid.") from exc
        finally:
            if handle is not None:
                handle.close()

    def activate(self, name: str) -> dict[str, Any]:
        with self.read(name) as point:
            payload = json.dumps(
                {"version": 1, "name": name, "sha256": point.archive_sha256}, sort_keys=True
            ).encode()
            _atomic_private_write(self.pointer, payload)
            return {**self.summary(point), "active": True}

    def open_active(self) -> VerifiedRecoveryPoint | None:
        pointer = _read_pointer(self.pointer)
        if pointer is None:
            return None
        point = self.read(pointer["name"])
        if point.archive_sha256 != pointer["sha256"]:
            point.close()
            raise NvramRecoveryError(
                "invalid_selection",
                "The active NVRAM recovery archive digest does not match.",
            )
        return point

    def selection(self) -> dict[str, Any] | None:
        point = self.open_active()
        if point is None:
            return None
        with point:
            return {**self.summary(point), "active": True}

    def summary(self, point: VerifiedRecoveryPoint) -> dict[str, Any]:
        return {
            "name": point.name,
            "label": point.manifest["label"],
            "captured_at": point.manifest["captured_at"],
            "bytes": os.fstat(point.handle.fileno()).st_size,
            "sha256": point.archive_sha256,
            "manifest_sha256": point.manifest_sha256,
            "files": list(point.components),
            "legacy_source": point.manifest["legacy_source"],
            "legacy": False,
            "valid": True,
            "active": False,
        }

    def list(self) -> list[dict[str, Any]]:
        try:
            points_info = self.points.lstat()
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise NvramRecoveryError(
                "store_unavailable", "The NVRAM recovery store is unavailable.", status=409
            ) from exc
        if not stat.S_ISDIR(points_info.st_mode):
            raise _invalid("The NVRAM recovery points path is not a directory.")
        selected = self.selection()
        active_name = selected["name"] if selected else None
        summaries = []
        paths = [
            path
            for path in self.points.iterdir()
            if not path.name.startswith(".") and POINT_NAME_RE.fullmatch(path.name)
        ]
        for path in sorted(paths, key=_list_order_key):
            try:
                with self.read(path.name) as point:
                    summaries.append({**self.summary(point), "active": path.name == active_name})
            except (OSError, ValueError, UnicodeError, tarfile.TarError, NvramRecoveryError) as exc:
                summaries.append({"name": path.name, "valid": False, "active": False, "error": str(exc)})
        return summaries

    # -- wipe/purge retention accounting (#796, task 13) -------------------

    def artifact_summaries(self) -> list[dict[str, Any]]:
        """One payload-free metadata entry per versioned point.

        Enumerates and verifies points without consulting the active pointer,
        so a corrupt pointer can neither hide history nor break wipe
        retention. Invalid points still get an entry with ``valid=False`` so
        wipe keeps them (and their bytes) for explicit operator deletion.
        """
        try:
            directory_fd = _open_dir_no_follow(self.points)
        except OSError:
            return []
        try:
            names = [
                name
                for name in os.listdir(directory_fd)
                if not name.startswith(".") and POINT_NAME_RE.fullmatch(name)
            ]
        finally:
            os.close(directory_fd)
        summaries: list[dict[str, Any]] = []
        for name in sorted(names, key=lambda item: _list_order_key(self.points / item)):
            try:
                with self.read(name) as point:
                    summaries.append({
                        "kind": "nvram-recovery-point",
                        "name": point.name,
                        "bytes": os.fstat(point.handle.fileno()).st_size,
                        "sha256": point.archive_sha256,
                        "valid": True,
                    })
            except (OSError, ValueError, UnicodeError, tarfile.TarError, NvramRecoveryError):
                entry: dict[str, Any] = {
                    "kind": "nvram-recovery-point",
                    "name": name,
                    "bytes": None,
                    "sha256": None,
                    "valid": False,
                }
                try:
                    info = (self.points / name).lstat()
                    if stat.S_ISREG(info.st_mode):
                        entry["bytes"] = info.st_size
                except OSError:
                    pass
                summaries.append(entry)
        return summaries

    def remove_temporary_files(self) -> list[str]:
        """Remove recognized private temporary files below the store root.

        Only exact capture temps (``.<point>.tmp`` in ``points/``) and the
        pointer temp (``.active.json.tmp`` at the root) are candidates.
        Unknown names, symlinks, and directories are left alone, nothing below
        unknown directories is touched, and a symlinked store root is never
        traversed. Returns the removed names relative to the store root.
        """
        removed: list[str] = []
        try:
            root_fd = _open_dir_no_follow(self.root)
        except OSError:
            return removed
        try:
            if _unlink_regular_no_follow(root_fd, POINTER_TEMP_NAME):
                removed.append(POINTER_TEMP_NAME)
            try:
                points_fd = _open_dir_no_follow("points", dir_fd=root_fd)
            except OSError:
                points_fd = None
            if points_fd is not None:
                try:
                    for name in os.listdir(points_fd):
                        if POINT_TEMP_RE.fullmatch(name) and _unlink_regular_no_follow(
                            points_fd, name
                        ):
                            removed.append(f"points/{name}")
                finally:
                    os.close(points_fd)
        finally:
            os.close(root_fd)
        return removed

    def delete(self, name: str) -> None:
        selected = self.selection()
        if selected and selected["name"] == name:
            raise NvramRecoveryError(
                "active_point",
                "The recovery point is active; select another recovery point before deleting this one.",
                status=409,
            )
        with self.read(name):
            pass
        directory_fd = _open_dir_no_follow(self.points)
        try:
            try:
                os.unlink(name, dir_fd=directory_fd)
            except FileNotFoundError as exc:
                # The archive vanished between verification and unlink.
                raise NvramRecoveryError(
                    "point_not_found", "The NVRAM recovery point is unknown.", status=404
                ) from exc
        finally:
            os.close(directory_fd)
