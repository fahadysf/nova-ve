# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Runtime-neutral NVRAM recovery history engine.

Owns versioned capture, lazy legacy import, listing, download, comparison,
review, and digest-bound restore selection of NVRAM recovery points for one
node. All runtime-specific state access goes through the :class:`NvramAdapter`
protocol.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import re
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Protocol, Sequence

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
NEXT_BOOT_SAVED = "Saved"
DOWNTIME_EXPLANATION = (
    "Keep the node stopped while the selection changes; the selected recovery "
    "point is applied on the next Saved boot."
)
FAMILY_BY_NODE_TYPE = {"iol": "iol", "iou": "iol", "dynamips": "dynamips"}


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


def compare_component_sets(
    left: Sequence[dict[str, Any]], right: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Diff two component metadata sets by component key, hash-only.

    left-only components are ``removed``, right-only are ``added``, matching
    SHA-256 means ``unchanged``, anything else is ``changed``. Every entry
    carries per-side ``left``/``right`` objects with that side's name,
    component, byte count and SHA-256 — ``None`` for the absent side. Payload
    never appears.
    """

    def side(item: dict[str, Any] | None) -> dict[str, Any] | None:
        if item is None:
            return None
        return {
            "name": item.get("name"),
            "component": item["component"],
            "bytes": item["bytes"],
            "sha256": item["sha256"],
        }

    left_by_component = {item["component"]: item for item in left}
    right_by_component = {item["component"]: item for item in right}
    compared = []
    for component in sorted(set(left_by_component) | set(right_by_component)):
        left_item = left_by_component.get(component)
        right_item = right_by_component.get(component)
        if left_item is None:
            status = "added"
        elif right_item is None:
            status = "removed"
        elif left_item["sha256"] == right_item["sha256"]:
            status = "unchanged"
        else:
            status = "changed"
        compared.append(
            {
                "component": component,
                "status": status,
                "left": side(left_item),
                "right": side(right_item),
            }
        )
    return compared


def review_digest(projection: dict[str, Any]) -> str:
    """SHA-256 over the canonical JSON projection (sort keys, compact, UTF-8)."""
    canonical = json.dumps(projection, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class _PointSource:
    """A resolved recovery point: verified summary plus review provenance."""

    summary: dict[str, Any]
    node: dict[str, Any] | None
    runtime: dict[str, Any]
    lab_id: str | None
    synthetic_legacy: bool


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
    """Capture, list, download, compare, review, and select recovery points."""

    def __init__(
        self,
        work_dir: Path,
        lab_id: str,
        node: dict[str, Any],
        adapter: NvramAdapter,
        lab_revision: int | str | None = None,
    ) -> None:
        self.work_dir = Path(work_dir)
        self.store = NvramRecoveryStore(self.work_dir)
        if not isinstance(lab_id, str) or not lab_id.strip():
            raise NvramRecoveryError("invalid_lab", "The lab identity is invalid.")
        self.lab_id = lab_id
        self.lab_revision = lab_revision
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

    def compare(self, left_name: str, right_name: str) -> dict[str, Any]:
        """Compare two recovery points by verified component metadata only."""
        left = self._resolve_point(left_name)
        right = self._resolve_point(right_name)
        return {
            "left": self._compare_meta(left.summary),
            "right": self._compare_meta(right.summary),
            "components": compare_component_sets(
                left.summary["files"], right.summary["files"]
            ),
        }

    def review(self, name: str, acknowledge_mismatch: bool = False) -> dict[str, Any]:
        """Project the restore outcome for a point without mutating anything.

        The response carries the digest-bound projection plus
        ``acknowledge_required`` (kept outside the digest) and the digest
        itself. A missing native state is treated as an empty component set.
        """
        source = self._resolve_point(name)
        self._check_compatible(source)
        mismatches = self._mismatches(source)
        current = self.adapter.current()
        current_files = (
            [component_metadata(item) for item in current.components] if current else []
        )
        active_summary = self._active_summary()
        if source.synthetic_legacy and active_summary is None:
            active_summary = source.summary
        projection = {
            "lab_id": self.lab_id,
            "lab_revision": self.lab_revision,
            "node": dict(self.node),
            "selected": self._point_meta(source.summary),
            "active": self._point_meta(active_summary) if active_summary else None,
            "current_files": current_files,
            "components": self._restore_effects(source.summary["files"], current_files),
            "mismatches": mismatches,
            "provenance": self._provenance(source),
            "acknowledged": bool(acknowledge_mismatch),
            "next_boot": NEXT_BOOT_SAVED,
            "downtime": DOWNTIME_EXPLANATION,
        }
        return {
            **projection,
            "acknowledge_required": bool(mismatches),
            "review_digest": review_digest(projection),
        }

    def restore(
        self, name: str, digest: str, acknowledge_mismatch: bool = False
    ) -> dict[str, Any]:
        """Select a reviewed recovery point, digest-bound and verified.

        Recomputes the entire review before touching the active pointer; any
        drift in current state, active selection, selected archive, identity,
        or acknowledgement fails as ``stale_review`` before mutation.
        """
        projection = self.review(name, acknowledge_mismatch=acknowledge_mismatch)
        if not isinstance(digest, str) or not hmac.compare_digest(
            digest, projection["review_digest"]
        ):
            raise NvramRecoveryError(
                "stale_review",
                "The reviewed state is stale; run the review again.",
                status=409,
            )
        if projection["acknowledge_required"] and not acknowledge_mismatch:
            raise NvramRecoveryError(
                "mismatch_ack_required",
                "Review the mismatches and restore with acknowledgement.",
                status=409,
            )
        active = projection["active"]
        if (
            active is not None
            and active["name"] == projection["selected"]["name"]
            and active["sha256"] == projection["selected"]["sha256"]
        ):
            return {
                "outcome": "already_selected",
                "active": {**projection["selected"], "active": True},
                "next_boot": NEXT_BOOT_SAVED,
            }
        self.store.activate(name)
        return {
            "outcome": "selected",
            "active": {**projection["selected"], "active": True},
            "next_boot": NEXT_BOOT_SAVED,
        }

    def _resolve_point(self, name: str) -> _PointSource:
        """Resolve a legacy or versioned point through verified reads."""
        if name == self.adapter.legacy_name and self._active_summary() is None:
            legacy = self.adapter.legacy()
            if legacy is not None:
                return _PointSource(
                    summary=self._legacy_summary(legacy),
                    node=None,
                    runtime=dict(legacy.runtime),
                    lab_id=None,
                    synthetic_legacy=True,
                )
        try:
            (self.store.points / name).lstat()
        except FileNotFoundError as exc:
            raise NvramRecoveryError(
                "point_not_found", "The NVRAM recovery point is unknown.", status=404
            ) from exc
        with self.store.read(name) as point:
            summary = self.store.summary(point)
            manifest = point.manifest
        return _PointSource(
            summary=summary,
            node=dict(manifest["node"]),
            runtime=dict(manifest["runtime"]),
            lab_id=manifest["lab_id"],
            synthetic_legacy=False,
        )

    def _check_compatible(self, source: _PointSource) -> None:
        if source.node is not None:
            family = FAMILY_BY_NODE_TYPE.get(source.node["type"])
            current_family = FAMILY_BY_NODE_TYPE.get(self.node["type"])
            if family is None or current_family is None or family != current_family:
                raise NvramRecoveryError(
                    "incompatible",
                    "The recovery point belongs to a different runtime family.",
                    status=422,
                )
        platform = source.runtime.get("platform")
        if (
            platform is not None
            and self.adapter.platform is not None
            and platform != self.adapter.platform
        ):
            raise NvramRecoveryError(
                "incompatible",
                "The recovery point platform does not match this node.",
                status=422,
            )

    def _mismatches(self, source: _PointSource) -> list[dict[str, Any]]:
        if source.node is None:
            return []
        return [
            {"kind": key, "archive": source.node[key], "current": self.node[key]}
            for key in ("template", "image")
            if source.node[key] != self.node[key]
        ]

    def _provenance(self, source: _PointSource) -> dict[str, Any]:
        """Informational origin differences that do not block a restore."""
        provenance: dict[str, Any] = {}
        if source.lab_id is not None and source.lab_id != self.lab_id:
            provenance["lab_id"] = source.lab_id
        if source.node is not None:
            node_provenance = {}
            if source.node["id"] != self.node["id"]:
                node_provenance["id"] = source.node["id"]
            if source.node["name"] != self.node["name"]:
                node_provenance["name"] = source.node["name"]
            if node_provenance:
                provenance["node"] = node_provenance
        return provenance

    @staticmethod
    def _restore_effects(
        selected_files: list[dict[str, Any]], current_files: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        current_by_component = {item["component"]: item for item in current_files}
        selected_components = {item["component"] for item in selected_files}
        effects = []
        for entry in selected_files:
            current = current_by_component.get(entry["component"])
            if current is None:
                action = "create"
            elif current["sha256"] == entry["sha256"]:
                action = "unchanged"
            else:
                action = "replace"
            effects.append({**entry, "action": action, "omitted": False})
        for entry in current_files:
            if entry["component"] not in selected_components:
                effects.append({**entry, "action": "replace", "omitted": True})
        return effects

    @staticmethod
    def _point_meta(summary: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": summary["name"],
            "label": summary["label"],
            "captured_at": summary["captured_at"],
            "bytes": summary["bytes"],
            "sha256": summary["sha256"],
            "manifest_sha256": summary["manifest_sha256"],
            "legacy_source": summary["legacy_source"],
        }

    @staticmethod
    def _compare_meta(summary: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": summary["name"],
            "sha256": summary["sha256"],
            "manifest_sha256": summary["manifest_sha256"],
        }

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
