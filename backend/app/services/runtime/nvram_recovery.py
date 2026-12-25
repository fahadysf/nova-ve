"""Versioned NVRAM recovery-point archive model and strict validation."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

POINT_NAME_RE = re.compile(r"^\d{8}T\d{6}Z(?:-[a-z0-9]+(?:-[a-z0-9]+)*)?\.tar$")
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
