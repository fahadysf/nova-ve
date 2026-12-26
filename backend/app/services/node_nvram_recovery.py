# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Runtime-neutral NVRAM recovery history engine.

Owns versioned capture, lazy legacy import, listing, download, and deletion
of NVRAM recovery points for one node. All runtime-specific state access
goes through the :class:`NvramAdapter` protocol; comparison, review, and
restore build on this engine in a later change.
"""

from __future__ import annotations

import hashlib
import io
import re
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Protocol

from app.services.runtime.nvram_recovery import (
    MAX_COMPONENT_BYTES,
    MAX_LABEL_CHARS,
    NativeCapture,
    NativeComponent,
    NvramRecoveryError,
    NvramRecoveryStore,
    VerifiedRecoveryPoint,
)

MAX_RECOVERY_POINTS = 64
LABEL_RE = re.compile(r"[A-Za-z0-9 ._-]+")
NODE_IDENTITY_KEYS = ("id", "name", "type", "template", "image")
LEGACY_IMPORT_LABEL = "Legacy snapshot"


class NvramAdapter(Protocol):
    """Runtime bridge between native/legacy NVRAM state and the common store."""

    legacy_name: str
    platform: str | None

    def capture(self) -> NativeCapture: ...
    def current(self) -> NativeCapture | None: ...
    def legacy(self) -> NativeCapture | None: ...
    @staticmethod
    def native_archive(capture: NativeCapture) -> BinaryIO: ...


def component_metadata(component: NativeComponent) -> dict[str, Any]:
    return {
        "name": component.name,
        "member": f"files/{component.name}",
        "component": component.component,
        "bytes": len(component.data),
        "sha256": hashlib.sha256(component.data).hexdigest(),
    }


def validate_label(label: str | None) -> str | None:
    if label is None:
        return None
    if not isinstance(label, str):
        raise NvramRecoveryError(
            "invalid_label", "Use 1-64 letters, digits, spaces, dots, underscores, or hyphens."
        )
    trimmed = label.strip()
    if not 1 <= len(trimmed) <= MAX_LABEL_CHARS or not LABEL_RE.fullmatch(trimmed):
        raise NvramRecoveryError(
            "invalid_label", "Use 1-64 letters, digits, spaces, dots, underscores, or hyphens."
        )
    return trimmed


def slugify(label: str | None) -> str:
    if not label:
        return ""
    slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", label.lower())).strip("-")
    return slug[:32].strip("-")


def unique_point_name(store: NvramRecoveryStore, slug: str = "") -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    base = f"{stamp}-{slug}" if slug else stamp
    existing = {item["name"] for item in store.list()}
    for index in range(1, 1000):
        name = f"{base}.tar" if index == 1 else f"{base}-{index}.tar"
        if name not in existing:
            return name
    raise NvramRecoveryError(
        "point_limit", "Could not allocate a recovery point name.", status=409
    )


class NvramRecoveryEngine:
    """Capture, list, download, and delete NVRAM recovery points for one node."""

    def __init__(
        self, work_dir: Path, lab_id: str, node: dict[str, Any], adapter: NvramAdapter
    ) -> None:
        self.work_dir = Path(work_dir)
        self.store = NvramRecoveryStore(self.work_dir)
        if not isinstance(lab_id, str) or not lab_id.strip():
            raise NvramRecoveryError("invalid_lab", "The lab identity is invalid.")
        self.lab_id = lab_id
        self.node = self._node_identity(node)
        self.adapter = adapter

    def manifest(
        self, name: str, capture: NativeCapture, label: str | None, legacy: bool
    ) -> dict[str, Any]:
        return {
            "version": 1,
            "kind": "nvram-recovery-point",
            "name": name,
            "label": label,
            "captured_at": capture.captured_at
            or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "legacy_source": legacy,
            "lab_id": self.lab_id,
            "node": dict(self.node),
            "runtime": dict(capture.runtime),
            "files": [component_metadata(item) for item in capture.components],
        }

    def capture(self, label: str | None = None) -> dict[str, Any]:
        label = validate_label(label)
        point_count = len(self.store.list())
        if point_count >= MAX_RECOVERY_POINTS:
            raise NvramRecoveryError(
                "point_limit",
                "Delete an inactive recovery point before capturing another.",
                status=409,
            )
        if self._active_summary() is None:
            legacy = self.adapter.legacy()
            if legacy is not None and point_count == 0:
                name = unique_point_name(self.store, "legacy")
                self.store.publish(
                    name,
                    self.manifest(name, legacy, LEGACY_IMPORT_LABEL, True),
                    legacy.components,
                )
                point_count += 1
        if point_count >= MAX_RECOVERY_POINTS:
            raise NvramRecoveryError(
                "point_limit",
                "Delete an inactive recovery point before capturing another.",
                status=409,
            )
        native = self.adapter.capture()
        name = unique_point_name(self.store, slugify(label))
        summary = self.store.publish(
            name, self.manifest(name, native, label, False), native.components
        )
        try:
            return self.store.activate(summary["name"])
        except NvramRecoveryError:
            raise
        except OSError as exc:
            raise NvramRecoveryError(
                "selection_failed",
                "The recovery point was captured but could not be selected.",
                status=409,
            ) from exc

    def list(self) -> list[dict[str, Any]]:
        points = self.store.list()
        if self._active_summary() is None:
            legacy = self.adapter.legacy()
            if legacy is not None:
                points.append(self._legacy_summary(legacy))
        return points

    def open(self, name: str) -> BinaryIO:
        if name == self.adapter.legacy_name and self._active_summary() is None:
            legacy = self.adapter.legacy()
            if legacy is not None:
                if legacy.archive_data is not None:
                    return io.BytesIO(legacy.archive_data)
                try:
                    return (self.work_dir / self.adapter.legacy_name).open("rb")
                except OSError as exc:
                    raise NvramRecoveryError(
                        "invalid_archive", "The legacy NVRAM archive is unavailable."
                    ) from exc
        return self.store.read(name)

    def open_legacy_active(self) -> BinaryIO:
        point = self._open_active_point()
        if point is not None:
            try:
                capture = NativeCapture(
                    runtime=point.manifest["runtime"],
                    components=self._verified_components(point),
                    captured_at=point.manifest["captured_at"],
                )
                return self.adapter.native_archive(capture)
            finally:
                point.close()
        legacy = self.adapter.legacy()
        if legacy is None:
            raise NvramRecoveryError(
                "point_not_found", "No active NVRAM recovery point is available.", status=404
            )
        if legacy.archive_data is not None:
            return io.BytesIO(legacy.archive_data)
        return self.adapter.native_archive(legacy)

    def delete(self, name: str) -> None:
        if name == self.adapter.legacy_name and self._active_summary() is None:
            if self.adapter.legacy() is not None:
                raise NvramRecoveryError(
                    "active_point",
                    "The active legacy recovery point can only be removed by purge.",
                    status=409,
                )
        self.store.delete(name)

    def _node_identity(self, node: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(node, dict) or any(key not in node for key in NODE_IDENTITY_KEYS):
            raise NvramRecoveryError("invalid_node", "The node identity is incomplete.")
        identity = {key: node[key] for key in NODE_IDENTITY_KEYS}
        if type(identity["id"]) is not int or identity["id"] <= 0:
            raise NvramRecoveryError("invalid_node", "The node identity is invalid.")
        for key in ("name", "type", "template", "image"):
            if not isinstance(identity[key], str) or not identity[key].strip():
                raise NvramRecoveryError("invalid_node", "The node identity is invalid.")
        return identity

    def _active_summary(self) -> dict[str, Any] | None:
        """Return the active selection, or None when no pointer exists.

        Avoids creating store state when the store root is absent; a corrupt
        pointer still raises its typed error.
        """
        if not self.store.root.is_dir():
            return None
        return self.store.selection()

    def _open_active_point(self) -> VerifiedRecoveryPoint | None:
        if not self.store.root.is_dir():
            return None
        return self.store.open_active()

    def _legacy_summary(self, capture: NativeCapture) -> dict[str, Any]:
        return {
            "name": capture.archive_name,
            "label": LEGACY_IMPORT_LABEL,
            "captured_at": capture.captured_at,
            "bytes": capture.archive_bytes,
            "sha256": capture.archive_sha256,
            "manifest_sha256": capture.archive_sha256,
            "files": [component_metadata(item) for item in capture.components],
            "legacy_source": True,
            "legacy": True,
            "valid": True,
            "active": True,
        }

    @staticmethod
    def _verified_components(point: VerifiedRecoveryPoint) -> tuple[NativeComponent, ...]:
        components = []
        with tarfile.open(fileobj=point.handle, mode="r:") as archive:
            for entry in point.components:
                extracted = archive.extractfile(entry["member"])
                if extracted is None:
                    raise NvramRecoveryError(
                        "invalid_archive", "The recovery archive member is missing."
                    )
                with extracted:
                    data = extracted.read(MAX_COMPONENT_BYTES + 1)
                if len(data) > MAX_COMPONENT_BYTES or len(data) != entry["bytes"]:
                    raise NvramRecoveryError(
                        "invalid_archive", "The recovery archive component is invalid."
                    )
                components.append(NativeComponent(entry["name"], entry["component"], data))
        return tuple(components)
