# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Portable lab bundles carrying platform-held configuration artifacts (#696).

A bundle is one ``.tar.gz`` holding ``bundle.json``, ``lab.json`` and the
platform's own configuration records for each node:

* IOL/IOU and Dynamips NVRAM snapshots (``iol-snapshot.tar``,
  ``dynamips-snapshot.tar``);
* every published #428 disk configuration backup (``config-backups/*.tar``);
* finished #438 startup-config console read/save run records and captures.

Live guest state (running disks, overlays, RAM) is never captured. Import
creates a fresh lab identity so re-importing alongside the source lab never
overwrites its runtime state, verifies every outer and inner hash before
publishing anything, and reports per-node mapping and template/image drift.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import tarfile
import tempfile
import uuid
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from app.services.console_snippets import (
    RUN_ID_RE,
    RUN_RECORD_NAME,
    RUN_SCHEMA,
    STATUS_RUNNING,
    runs_root,
    run_directories,
)
from app.services.lab_startup_config import READ_SNIPPET_ID, SAVE_SNIPPET_ID
from app.services.node_config_backup import (
    ConfigBackupError,
    list_config_backup_archives,
    open_config_backup_archive,
)
from app.services.runtime.dynamips_snapshot import (
    DynamipsSnapshotError,
    DynamipsSnapshotStore,
)
from app.services.runtime.iol import IolError, IolLauncher
from app.services.snippet_definitions import capture_filename
from app.services.template_service import TemplateService

BUNDLE_VERSION = 1
BUNDLE_KIND = "nova-ve-lab-bundle"
BUNDLE_MANIFEST = "bundle.json"
BUNDLE_LAB = "lab.json"
MAX_BUNDLE_BYTES = 512 * 1024 * 1024
MAX_MEMBER_BYTES = 256 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024
MAX_MEMBERS = 512
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
_CHUNK = 1024 * 1024
_BACKUP_NAME_RE = re.compile(r"^\d{8}T\d{6}Z-(?:stopped|running)(?:-\d+)?\.tar$")


class LabBundleError(RuntimeError):
    """A user-facing bundle refusal with an HTTP status."""

    def __init__(self, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class _Artifact:
    node_id: int
    kind: str
    name: str
    member: str
    data: bytes
    meta: dict[str, Any]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_capped(handle: BinaryIO, limit: int, label: str) -> bytes:
    data = handle.read(limit + 1)
    if len(data) > limit:
        raise LabBundleError(f"{label} exceeds the size limit.")
    return data


def _read_path_capped(path: Path, limit: int, label: str) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise LabBundleError(f"{label} is not a regular file.")
    with path.open("rb") as handle:
        return _read_capped(handle, limit, label)


def _add_bytes(archive: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o600
    info.mtime = 0
    archive.addfile(info, io.BytesIO(data))


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _read_stream(handle: BinaryIO) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := handle.read(_CHUNK):
        total += len(chunk)
        if total > MAX_MEMBER_BYTES:
            raise LabBundleError("A configuration artifact exceeds the bundle member limit.")
        chunks.append(chunk)
    return b"".join(chunks)


def _collect_console_runs(lab_file: Path, lab_id: str, node_id: int) -> list[_Artifact]:
    try:
        root = runs_root(lab_file, lab_id)
    except ValueError:
        return []
    artifacts: list[_Artifact] = []
    for directory in run_directories(root):
        try:
            record = json.loads((directory / RUN_RECORD_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            not isinstance(record, dict)
            or record.get("schema") != RUN_SCHEMA
            or record.get("snippet_id") not in {READ_SNIPPET_ID, SAVE_SNIPPET_ID}
            or record.get("status") == STATUS_RUNNING
            or record.get("node_id") != node_id
        ):
            continue
        buffer = io.BytesIO()
        entries: list[tuple[str, bytes]] = []
        for item in record.get("artifacts") or []:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            try:
                filename = capture_filename(item["name"])
            except ValueError:
                continue
            if item.get("filename") != filename:
                continue
            capture_path = directory / filename
            try:
                data = _read_path_capped(capture_path, MAX_MEMBER_BYTES, f"capture {filename}")
            except LabBundleError:
                continue
            entries.append((filename, data))
        with tarfile.open(fileobj=buffer, mode="w:") as archive:
            raw_meta = json.dumps(record, ensure_ascii=False, indent=2).encode("utf-8")
            _add_bytes(archive, RUN_RECORD_NAME, raw_meta)
            for filename, data in entries:
                _add_bytes(archive, filename, data)
        run_id = str(record.get("id") or directory.name)
        data = buffer.getvalue()
        artifacts.append(_Artifact(
            node_id=node_id,
            kind="console-run",
            name=run_id,
            member=f"artifacts/{node_id}/console-runs/{run_id}.tar",
            data=data,
            meta={
                "method": "console-read" if record.get("snippet_id") == READ_SNIPPET_ID else "console-save",
                "status": record.get("status"),
                "snippet_id": record.get("snippet_id"),
            },
        ))
    return artifacts


def _local_native_nvram_archive(
    service: Any, lab_data: dict[str, Any], node_id: int, lab_id: str
) -> bytes | None:
    """Runtime-native active archive for a local node without a legacy snapshot.

    Nodes captured after #796 keep versioned recovery history instead of the
    legacy ``iol-snapshot.tar``/``dynamips-snapshot.tar``; export the active
    point in the same runtime-native format. Absent history means no artifact.
    """
    from app.services.node_runtime_service import NodeRuntimeError
    from app.services.runtime.nvram_recovery import NvramRecoveryError

    try:
        with service._node_lifecycle_lock(lab_id, node_id):
            handle = service._local_nvram_engine(lab_data, node_id).open_legacy_active()
        with handle:
            return _read_stream(handle)
    except (NvramRecoveryError, NodeRuntimeError):
        return None


def _collect_node_artifacts(
    lab_data: dict[str, Any], node_id: int, node: dict[str, Any], *, service: Any, lab_file: Path
) -> list[_Artifact]:
    lab_id = str(lab_data.get("id") or lab_file.name)
    entry = service._routed(lab_data, node_id)
    artifacts: list[_Artifact] = []
    if entry is not None:
        # Remote-placed node: stream its validated artifacts through the agent.
        if node.get("type") in ("iol", "iou"):
            from app.services.cluster.protocol import ClusterError

            try:
                with service._cluster().open_iol_snapshot(lab_data, entry) as handle:
                    data = _read_stream(handle)
            except ClusterError as exc:
                if exc.status != 400:
                    raise
            else:
                artifacts.append(_Artifact(
                    node_id, "iol-snapshot", "iol-snapshot.tar",
                    f"artifacts/{node_id}/iol-snapshot.tar", data,
                    {"method": "native-nvram", "consistency": "stopped"},
                ))
        elif node.get("type") == "dynamips":
            try:
                with service._cluster().open_config_snapshot(lab_data, entry) as handle:
                    data = _read_stream(handle)
            except Exception as exc:
                from app.services.cluster.protocol import ClusterError

                if not isinstance(exc, ClusterError) or exc.status != 400:
                    raise
            else:
                artifacts.append(_Artifact(
                    node_id, "dynamips-snapshot", "dynamips-snapshot.tar",
                    f"artifacts/{node_id}/dynamips-snapshot.tar", data,
                    {"method": "dynamips-nvram", "consistency": "stopped"},
                ))
        if node.get("type") == "qemu":
            from app.services.cluster.protocol import ClusterError
            from app.services.node_runtime_service import NodeRuntimeError

            try:
                for summary in service.list_config_backups(lab_data, node_id):
                    with service.open_config_backup(lab_data, node_id, summary["name"]) as handle:
                        data = _read_stream(handle)
                    artifacts.append(_Artifact(
                        node_id, "config-backup", summary["name"],
                        f"artifacts/{node_id}/{summary['name']}", data,
                        {"method": summary.get("method"), "consistency": summary.get("consistency")},
                    ))
            except NodeRuntimeError as exc:
                if isinstance(exc.__cause__, ClusterError):
                    raise exc.__cause__
                raise
    else:
        work_dir = service._work_dir(lab_id, node_id)
        if node.get("type") in ("iol", "iou"):
            try:
                iol_handle, _ = IolLauncher.open_snapshot(work_dir)
                with iol_handle as handle:
                    data = _read_stream(handle)
            except IolError:
                data = None
            if data is None:
                data = _local_native_nvram_archive(service, lab_data, node_id, lab_id)
            if data is not None:
                artifacts.append(_Artifact(
                    node_id, "iol-snapshot", "iol-snapshot.tar",
                    f"artifacts/{node_id}/iol-snapshot.tar", data,
                    {"method": "native-nvram", "consistency": "stopped"},
                ))
        elif node.get("type") == "dynamips":
            try:
                with DynamipsSnapshotStore.open_snapshot(work_dir) as handle:
                    data = _read_stream(handle)
            except DynamipsSnapshotError:
                data = None
            if data is None:
                data = _local_native_nvram_archive(service, lab_data, node_id, lab_id)
            if data is not None:
                artifacts.append(_Artifact(
                    node_id, "dynamips-snapshot", "dynamips-snapshot.tar",
                    f"artifacts/{node_id}/dynamips-snapshot.tar", data,
                    {"method": "dynamips-nvram", "consistency": "stopped"},
                ))
        if node.get("type") == "qemu":
            for summary in list_config_backup_archives(work_dir):
                try:
                    with open_config_backup_archive(work_dir, summary["name"]) as handle:
                        data = _read_stream(handle)
                except ConfigBackupError as exc:
                    raise LabBundleError(f"Configuration backup {summary['name']} is unreadable: {exc}") from exc
                artifacts.append(_Artifact(
                    node_id, "config-backup", summary["name"],
                    f"artifacts/{node_id}/{summary['name']}", data,
                    {"method": summary.get("method"), "consistency": summary.get("consistency")},
                ))
    artifacts.extend(_collect_console_runs(lab_file, lab_id, node_id))
    return artifacts


def export_lab_bundle(lab_path: str, lab_data: dict[str, Any], *, service: Any, lab_file: Path) -> tuple[Path, dict[str, Any]]:
    """Write the lab + validated platform config records to a temporary ``.tar.gz``."""
    artifacts: list[_Artifact] = []
    total_bytes = 0
    nodes = lab_data.get("nodes") or {}
    for raw_id, node in sorted(nodes.items(), key=lambda kv: int(kv[0])):
        node_id = int(raw_id)
        if not isinstance(node, dict):
            continue
        artifacts.extend(_collect_node_artifacts(lab_data, node_id, node, service=service, lab_file=lab_file))
        total_bytes = sum(len(item.data) for item in artifacts)
        if total_bytes > MAX_TOTAL_UNCOMPRESSED_BYTES:
            raise LabBundleError("This lab's configuration artifacts exceed the bundle size limit.", status=413)
    if len(artifacts) + 2 > MAX_MEMBERS:
        raise LabBundleError("This lab has too many configuration artifacts to bundle.", status=413)
    if sum(len(item.data) for item in artifacts) > MAX_TOTAL_UNCOMPRESSED_BYTES:
        raise LabBundleError("This lab's configuration artifacts exceed the bundle size limit.", status=413)

    lab_bytes = json.dumps(lab_data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    manifest = {
        "version": BUNDLE_VERSION,
        "kind": BUNDLE_KIND,
        "exported_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "source_path": lab_path,
        "lab": {
            "id": lab_data.get("id"),
            "name": (lab_data.get("meta") or {}).get("name"),
            "sha256": _sha256(lab_bytes),
            "nodes": len(nodes),
        },
        "artifacts": [
            {
                "node_id": item.node_id,
                "node_name": (nodes.get(str(item.node_id)) or {}).get("name"),
                "template": (nodes.get(str(item.node_id)) or {}).get("template"),
                "image": (nodes.get(str(item.node_id)) or {}).get("image"),
                "kind": item.kind,
                "name": item.name,
                "member": item.member,
                "bytes": len(item.data),
                "sha256": _sha256(item.data),
                **({"platform": ((nodes.get(str(item.node_id)) or {}).get("extras") or {}).get("platform")} if item.kind == "dynamips-snapshot" else {}),
                **item.meta,
            }
            for item in artifacts
        ],
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    handle = tempfile.NamedTemporaryFile(prefix=".lab-bundle-", suffix=".tar.gz", delete=False)
    tmp_path = Path(handle.name)
    try:
        with handle, tarfile.open(fileobj=handle, mode="w:gz") as archive:
            _add_bytes(archive, BUNDLE_MANIFEST, manifest_bytes)
            _add_bytes(archive, BUNDLE_LAB, lab_bytes)
            for item in artifacts:
                _add_bytes(archive, item.member, item.data)
        return tmp_path, manifest
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _validate_member_name(name: str) -> None:
    path = PurePosixPath(name)
    if (
        path.is_absolute()
        or not path.parts
        or any(part in {"", ".", ".."} for part in path.parts)
        or "\\" in name
        or len(path.parts) > 5
    ):
        raise LabBundleError(f"Unsafe bundle member path: {name!r}.")


def _validate_and_stage(
    archive_path: Path, staging: Path
) -> tuple[dict[str, Any], dict[str, Any], list[tuple[dict[str, Any], Path]]]:
    """Verify outer structure, every hash, and every inner archive before import."""
    if archive_path.stat().st_size > MAX_BUNDLE_BYTES:
        raise LabBundleError("The bundle exceeds the maximum upload size.", status=413)
    try:
        with tarfile.open(archive_path, mode="r:*") as archive:
            members = archive.getmembers()
            if not 2 <= len(members) <= MAX_MEMBERS:
                raise LabBundleError("The bundle has an invalid number of members.")
            if sum(m.size for m in members) > MAX_TOTAL_UNCOMPRESSED_BYTES:
                raise LabBundleError("The bundle expands beyond the maximum allowed size.", status=413)
            by_name: dict[str, tarfile.TarInfo] = {}
            for member in members:
                _validate_member_name(member.name)
                if not member.isreg() or member.size > MAX_MEMBER_BYTES or member.name in by_name:
                    raise LabBundleError(f"Unsupported or oversized bundle member: {member.name}.")
                by_name[member.name] = member
            if BUNDLE_MANIFEST not in by_name or BUNDLE_LAB not in by_name:
                raise LabBundleError("The bundle is missing bundle.json or lab.json.")
            if by_name[BUNDLE_MANIFEST].size > MAX_MANIFEST_BYTES:
                raise LabBundleError("bundle.json is too large.")

            def extract(member_name: str) -> bytes:
                extracted = archive.extractfile(by_name[member_name])
                if extracted is None:
                    raise LabBundleError(f"Could not read bundle member {member_name}.")
                with extracted:
                    return _read_capped(extracted, by_name[member_name].size, member_name)

            manifest_raw = extract(BUNDLE_MANIFEST)
            lab_raw = extract(BUNDLE_LAB)
            try:
                manifest = json.loads(manifest_raw.decode("utf-8"))
                lab_doc = json.loads(lab_raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise LabBundleError("bundle.json or lab.json is not valid JSON.") from exc
            if (
                not isinstance(manifest, dict)
                or manifest.get("version") != BUNDLE_VERSION
                or manifest.get("kind") != BUNDLE_KIND
                or not isinstance(manifest.get("artifacts"), list)
                or not isinstance(lab_doc, dict)
                or not isinstance(lab_doc.get("nodes"), dict)
            ):
                raise LabBundleError("The bundle manifest or lab document is not supported.")
            lab_meta = manifest.get("lab")
            if not isinstance(lab_meta, dict) or lab_meta.get("sha256") != _sha256(lab_raw):
                raise LabBundleError("The lab document does not match its bundle manifest hash.")

            staged: list[tuple[dict[str, Any], Path]] = []
            seen_targets: set[Path] = set()
            seen_members: set[str] = set()
            for entry in manifest["artifacts"]:
                if (
                    not isinstance(entry, dict)
                    or type(entry.get("node_id")) is not int
                    or entry["node_id"] <= 0
                    or not isinstance(entry.get("name"), str)
                    or not isinstance(entry.get("member"), str)
                    or not isinstance(entry.get("sha256"), str)
                ):
                    raise LabBundleError("The bundle manifest contains an invalid artifact entry.")
                node_id = entry["node_id"]
                if str(node_id) not in lab_doc["nodes"]:
                    raise LabBundleError(f"Bundle artifact {entry['name']} references unknown node {node_id}.")
                member_name = entry["member"]
                if member_name in seen_members:
                    raise LabBundleError(f"Bundle member {member_name} is listed more than once.")
                seen_members.add(member_name)
                if member_name not in by_name or by_name[member_name].size != entry.get("bytes"):
                    raise LabBundleError(f"Bundle artifact {member_name} is missing or has the wrong size.")
                kind = entry.get("kind")
                name = entry["name"]
                if (kind == "iol-snapshot" and name == "iol-snapshot.tar") or (
                    kind == "dynamips-snapshot" and name == "dynamips-snapshot.tar"
                ):
                    target = staging / str(node_id) / name
                elif kind == "config-backup":
                    if not _BACKUP_NAME_RE.fullmatch(name):
                        raise LabBundleError(f"Invalid configuration backup name in bundle: {name}.")
                    target = staging / str(node_id) / "config-backups" / name
                elif kind == "console-run":
                    if not RUN_ID_RE.fullmatch(name):
                        raise LabBundleError(f"Invalid console run id in bundle: {name}.")
                    target = staging / "console-runs" / name
                else:
                    raise LabBundleError(f"Unknown or mismatched bundle artifact kind/name: {kind!r}/{name!r}.")
                if target in seen_targets:
                    raise LabBundleError(f"Duplicate bundle artifact target: {target.relative_to(staging)}.")
                seen_targets.add(target)
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = archive.extractfile(by_name[member_name])
                if extracted is None:
                    raise LabBundleError(f"Could not read bundle member {member_name}.")
                digest = hashlib.sha256()
                with extracted, target.open("wb") as out:
                    while chunk := extracted.read(_CHUNK):
                        digest.update(chunk)
                        out.write(chunk)
                if digest.hexdigest() != entry["sha256"]:
                    raise LabBundleError(f"Bundle artifact {member_name} failed its SHA-256 check.")
                target.chmod(0o600)
                _validate_inner_artifact(kind, target, node_id, name)
                staged.append((entry, target))
    except LabBundleError:
        raise
    except (OSError, EOFError, zlib.error, tarfile.TarError) as exc:
        raise LabBundleError("The uploaded bundle is truncated or corrupt.") from exc

    # Only bundle.json, lab.json and the manifest's artifact members are allowed.
    if set(by_name) != {BUNDLE_MANIFEST, BUNDLE_LAB, *(e["member"] for e in manifest["artifacts"])}:
        raise LabBundleError("The bundle contains unlisted members.")
    return manifest, lab_doc, staged


def _validate_inner_artifact(kind: str, path: Path, node_id: int, name: str) -> None:
    try:
        if kind == "iol-snapshot":
            handle, _ = IolLauncher.open_snapshot(path.parent)
            with handle:
                handle.read(1)
        elif kind == "dynamips-snapshot":
            with DynamipsSnapshotStore.open_snapshot(path.parent) as handle:
                handle.read(1)
        elif kind == "config-backup":
            with open_config_backup_archive(path.parents[1], name) as handle:
                handle.read(1)
        elif kind == "console-run":
            with tarfile.open(path, mode="r:") as inner:
                inner_members = inner.getmembers()
                if not 1 <= len(inner_members) <= 64:
                    raise ValueError("invalid console run member count")
                names: set[str] = set()
                for item in inner_members:
                    _validate_member_name(item.name)
                    if not item.isreg() or item.size > MAX_MEMBER_BYTES or len(PurePosixPath(item.name).parts) != 1:
                        raise ValueError("invalid console run member")
                    names.add(item.name)
                if RUN_RECORD_NAME not in names:
                    raise ValueError("missing run.meta")
                record = json.loads(inner.extractfile(RUN_RECORD_NAME).read().decode("utf-8"))  # type: ignore[union-attr]
                if (
                    not isinstance(record, dict)
                    or record.get("schema") != RUN_SCHEMA
                    or record.get("id") != name
                    or record.get("node_id") != node_id
                    or record.get("snippet_id") not in {READ_SNIPPET_ID, SAVE_SNIPPET_ID}
                    or record.get("status") == STATUS_RUNNING
                ):
                    raise ValueError("console run record mismatch")
                expected = {RUN_RECORD_NAME}
                for artifact in record.get("artifacts") or []:
                    if isinstance(artifact, dict) and isinstance(artifact.get("name"), str):
                        filename = capture_filename(artifact["name"])
                        if artifact.get("filename") == filename:
                            expected.add(filename)
                if names != expected:
                    raise ValueError("console run members do not match its manifest")
    except (IolError, DynamipsSnapshotError, ConfigBackupError, OSError, ValueError, tarfile.TarError) as exc:
        raise LabBundleError(f"Bundle artifact {name} is corrupt or invalid: {exc}") from exc


def _publish_staged(
    staged: list[tuple[dict[str, Any], Path]], *, lab_id: str, lab_file: Path, work_dir_for: Any
) -> None:
    published: list[Path] = []
    try:
        for entry, staged_path in staged:
            node_id = entry["node_id"]
            kind = entry["kind"]
            if kind == "console-run":
                target_dir = runs_root(lab_file, lab_id) / entry["name"]
                target_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
                published.append(target_dir)
                with tarfile.open(staged_path, mode="r:") as inner:
                    for item in inner.getmembers():
                        data = inner.extractfile(item).read()  # type: ignore[union-attr]
                        if item.name == RUN_RECORD_NAME:
                            record = json.loads(data.decode("utf-8"))
                            record["lab_id"] = lab_id
                            record["lab_file"] = lab_file.name
                            data = json.dumps(record, ensure_ascii=False, indent=2).encode("utf-8")
                        out = target_dir / item.name
                        out.write_bytes(data)
                        out.chmod(0o600)
            else:
                work_dir = work_dir_for(lab_id, node_id)
                work_dir.mkdir(parents=True, exist_ok=True)
                published.append(work_dir)
                target = work_dir / staged_path.relative_to(staged_path.parents[1] if kind == "config-backup" else staged_path.parent)
                if kind == "config-backup":
                    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                # /tmp and TMP_DIR can be separate mounts (e.g. Docker volumes).
                shutil.move(str(staged_path), str(target))
                target.chmod(0o600)
    except Exception:
        for path in reversed(published):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
        raise


def _mapping_report(manifest: dict[str, Any], lab_doc: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = lab_doc.get("nodes") or {}
    templates = TemplateService()
    reports: dict[int, dict[str, Any]] = {}
    for entry in manifest["artifacts"]:
        node_id = entry["node_id"]
        node = nodes.get(str(node_id))
        report = reports.setdefault(node_id, {
            "node_id": node_id,
            "node_name": (node or {}).get("name") or entry.get("node_name"),
            "status": "restored" if isinstance(node, dict) else "skipped_missing_node",
            "artifacts": [],
            "warnings": [],
        })
        if not isinstance(node, dict):
            continue
        warnings: list[str] = []
        if entry.get("template") and entry["template"] != node.get("template"):
            warnings.append(f"template_changed:{entry['template']}->{node.get('template')}")
        if entry.get("image") and entry["image"] != node.get("image"):
            warnings.append("image_changed")
        caps = templates.config_capabilities_for_node(node)
        if entry["kind"] in ("iol-snapshot", "dynamips-snapshot") and caps.snapshot != "nvram":
            warnings.append("template_does_not_declare_nvram_snapshot")
        if entry["kind"] == "dynamips-snapshot" and entry.get("platform"):
            current_platform = str((node.get("extras") or {}).get("platform") or "c7200")
            if entry["platform"] != current_platform:
                warnings.append(f"platform_changed:{entry['platform']}->{current_platform}")
        if entry["kind"] == "config-backup":
            recipe = templates.config_backup_recipe("qemu", str(node.get("template") or ""))
            if recipe is None:
                warnings.append("template_has_no_config_backup_recipe")
        report["artifacts"].append({"kind": entry["kind"], "name": entry["name"], "status": "restored", "warnings": warnings})
        for warning in warnings:
            if warning not in report["warnings"]:
                report["warnings"].append(warning)
    return [reports[key] for key in sorted(reports)]


async def import_lab_bundle(
    archive_path: Path,
    *,
    db: Any,
    user: Any,
    destination_path: str,
    name: str | None = None,
    allow_external: bool = True,
    preflight: Any = None,
) -> dict[str, Any]:
    """Validate a bundle and publish it as a fresh lab with its config artifacts."""
    from app.services.lab_authoring import AuthoringError, build_clone
    from app.services.lab_build_store import persist_lab_build
    from app.services.lab_paths import lab_identity
    from app.services.lab_service import _lab_file_path, _normalize_relative_lab_path
    from app.services.node_runtime_service import NodeRuntimeService

    destination = _normalize_relative_lab_path(destination_path)
    with tempfile.TemporaryDirectory(prefix=".bundle-import-") as tmp:
        staging = Path(tmp)
        manifest, source_doc, staged = _validate_and_stage(archive_path, staging)
        base_name = name or f"{(source_doc.get('meta') or {}).get('name') or 'Imported lab'}"
        new_lab_id = str(uuid.uuid4())
        try:
            cloned_doc, _ = build_clone(
                source_doc, lab_id=new_lab_id, name=base_name, user=user, allow_external=allow_external,
            )
        except AuthoringError as exc:
            raise LabBundleError(str(exc), status=exc.status) from exc
        except Exception as exc:
            raise LabBundleError(f"The bundle's lab document could not be imported: {exc}") from exc
        node_mapping = _mapping_report(manifest, cloned_doc)
        digest = hashlib.sha256(
            f"bundle:{_hash_file(archive_path)}:{destination}:{base_name}".encode()
        ).hexdigest()

        def assemble() -> tuple[dict, dict]:
            return cloned_doc, {
                "name": base_name,
                "source": {
                    "path": manifest.get("source_path"),
                    "lab_id": lab_identity(source_doc),
                    "exported_at": manifest.get("exported_at"),
                },
                "artifact_count": len(staged),
                "node_mapping": node_mapping,
            }

        try:
            result, _ = await persist_lab_build(
                db,
                owner=user.username,
                filename=destination,
                request_digest=digest,
                idempotency_key=None,
                assemble=assemble,
                preflight=preflight,
            )
        except FileExistsError as exc:
            raise LabBundleError("A lab already exists at the destination path.", status=409) from exc

        new_lab_file = _lab_file_path(destination)
        try:
            _publish_staged(
                staged,
                lab_id=new_lab_id,
                lab_file=new_lab_file,
                work_dir_for=lambda lid, nid: NodeRuntimeService()._work_dir(lid, nid),
            )
        except Exception as exc:
            from sqlalchemy import delete as sql_delete

            from app.models.lab import LabBuildReceipt, LabMeta
            from app.services.lab_service import LabService, lab_membership_lock

            async with lab_membership_lock(destination):
                row = await db.get(LabMeta, uuid.UUID(new_lab_id))
                if row is not None:
                    await LabService(db).delete_lab(row, locked=True)
                await db.execute(sql_delete(LabBuildReceipt).where(LabBuildReceipt.id == uuid.UUID(new_lab_id)))
                await db.commit()
            shutil.rmtree(new_lab_file.parent / ".recordings" / new_lab_file.name / new_lab_id, ignore_errors=True)
            raise LabBundleError(f"Could not publish the bundle's configuration artifacts: {exc}", status=500) from exc

        return {
            "lab": {
                "id": result["id"],
                "filename": destination,
                "path": "/" + destination,
                "name": base_name,
                "revision": result["revision"],
            },
            "artifact_count": len(staged),
            "node_mapping": node_mapping,
        }
