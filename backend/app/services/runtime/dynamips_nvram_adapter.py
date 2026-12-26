"""Dynamips adapter exposing native and legacy NVRAM state as recovery captures."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from .dynamips_snapshot import (
    MANIFEST_NAME,
    MAX_ARCHIVE_BYTES as DYNAMIPS_MAX_ARCHIVE_BYTES,
    DynamipsSnapshotError,
    DynamipsSnapshotStateError,
    DynamipsSnapshotStore,
    DynamipsSource,
)
from .nvram_recovery import (
    CAPTURED_AT_RE,
    MAX_COMPONENT_BYTES,
    NativeCapture,
    NativeComponent,
    NvramRecoveryError,
    _add_member,
)

_STATE_MESSAGES = {
    "nvram_missing": "The native Dynamips NVRAM state is missing.",
    "native_empty": "The native Dynamips NVRAM state is empty.",
    "native_too_large": "The native Dynamips NVRAM state exceeds the size limit.",
    "source_changed": "The native Dynamips NVRAM state changed while it was being read.",
    "native_unavailable": "The native Dynamips NVRAM state is unavailable.",
}


class DynamipsNvramAdapter:
    """Reads Dynamips NVRAM from the native VM workspace or the legacy snapshot."""

    legacy_name = "dynamips-snapshot.tar"

    def __init__(self, work_dir: Path, vm_root: Path, source: DynamipsSource) -> None:
        self.work_dir = work_dir
        self.vm_root = vm_root
        self.source = source
        self.platform = source.platform

    def capture(self) -> NativeCapture:
        source_dir, vm_id = self._resolve_source_dir()
        components = self._read_components(source_dir, vm_id)
        return NativeCapture(runtime=self._runtime(vm_id), components=components)

    def current(self) -> NativeCapture | None:
        try:
            return self.capture()
        except NvramRecoveryError as exc:
            if exc.code == "nvram_missing":
                return None
            raise

    def legacy(self) -> NativeCapture | None:
        snapshot_path = self.work_dir / self.legacy_name
        try:
            snapshot_path.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise self._invalid_archive() from exc
        try:
            handle, archive, specs, manifest = DynamipsSnapshotStore._open_archive(self.work_dir)
        except DynamipsSnapshotError as exc:
            raise self._invalid_archive() from exc
        try:
            try:
                raw = handle.read(DYNAMIPS_MAX_ARCHIVE_BYTES + 1)
            except OSError as exc:
                raise self._invalid_archive() from exc
            if len(raw) > DYNAMIPS_MAX_ARCHIVE_BYTES:
                raise NvramRecoveryError(
                    "invalid_archive", "The legacy Dynamips NVRAM archive exceeds the size limit."
                )
            components: list[NativeComponent] = []
            try:
                for spec in specs:
                    extracted = archive.extractfile(spec.member_name)
                    if extracted is None:
                        raise tarfile.TarError("missing legacy archive payload")
                    with extracted:
                        data = extracted.read(MAX_COMPONENT_BYTES + 1)
                    if len(data) != spec.size:
                        raise tarfile.TarError("legacy archive payload size mismatch")
                    components.append(
                        NativeComponent(spec.member_name.removeprefix("files/"), spec.suffix, data)
                    )
            except (OSError, tarfile.TarError) as exc:
                raise self._invalid_archive() from exc
            captured_at = manifest.get("captured_at")
            if not isinstance(captured_at, str) or not CAPTURED_AT_RE.fullmatch(captured_at):
                raise self._invalid_archive()
        finally:
            archive.close()
            handle.close()
        return NativeCapture(
            runtime={
                "platform": manifest["platform"],
                "application_id": None,
                "vm_name": manifest["vm_name"],
                "vm_id": self._resolved_vm_id(),
            },
            components=tuple(components),
            captured_at=captured_at,
            archive_name=self.legacy_name,
            archive_sha256=hashlib.sha256(raw).hexdigest(),
            archive_bytes=len(raw),
            archive_data=raw,
        )

    @staticmethod
    def native_archive(capture: NativeCapture) -> BinaryIO:
        """Build the legacy-format Dynamips snapshot tar for an active-point download."""
        captured_at = capture.captured_at or datetime.now(UTC).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        )
        file_entries = [
            {
                "name": component.name,
                "member": f"files/{component.name}",
                "role": "rommon-vars" if component.component == "rommon_vars" else "nvram",
                "bytes": len(component.data),
                "sha256": hashlib.sha256(component.data).hexdigest(),
            }
            for component in capture.components
        ]
        manifest = {
            "version": 1,
            "kind": "dynamips-nvram-snapshot",
            "platform": capture.runtime["platform"],
            "vm_name": capture.runtime["vm_name"],
            "captured_at": captured_at,
            "files": file_entries,
        }
        handle = io.BytesIO()
        with tarfile.open(fileobj=handle, mode="w:") as archive:
            _add_member(
                archive,
                MANIFEST_NAME,
                json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8"),
            )
            for component in capture.components:
                _add_member(archive, f"files/{component.name}", component.data)
        handle.seek(0)
        return handle

    def _resolve_source_dir(self) -> tuple[Path, int | None]:
        try:
            recorded = DynamipsSnapshotStore.read_source(self.work_dir)
        except DynamipsSnapshotError as exc:
            raise NvramRecoveryError(
                "native_unavailable", _STATE_MESSAGES["native_unavailable"]
            ) from exc
        if recorded is None:
            return self.vm_root, self.source.vm_id
        if recorded.platform != self.source.platform or recorded.vm_name != self.source.vm_name:
            raise NvramRecoveryError(
                "source_mismatch", "The Dynamips launch source does not match the last launch."
            )
        try:
            source_dir = DynamipsSnapshotStore.source_directory(
                self.work_dir, recorded, vm_root=self.vm_root
            )
        except DynamipsSnapshotError as exc:
            raise NvramRecoveryError(
                "native_unavailable", _STATE_MESSAGES["native_unavailable"]
            ) from exc
        return source_dir, self._vm_id_from(recorded)

    def _resolved_vm_id(self) -> int | None:
        """Resolve the launch vm_id the way capture() does; the archive has none."""
        try:
            recorded = DynamipsSnapshotStore.read_source(self.work_dir)
        except DynamipsSnapshotError:
            recorded = None
        return self._vm_id_from(recorded)

    def _vm_id_from(self, recorded: DynamipsSource | None) -> int | None:
        if recorded is None or recorded.vm_id is None:
            return self.source.vm_id
        return recorded.vm_id

    def _read_components(
        self, source_dir: Path, vm_id: int | None
    ) -> tuple[NativeComponent, ...]:
        try:
            return DynamipsSnapshotStore.read_components(
                source_dir, self.source.platform, self.source.vm_name, vm_id
            )
        except DynamipsSnapshotStateError as exc:
            raise NvramRecoveryError(exc.code, _STATE_MESSAGES[exc.code]) from exc
        except DynamipsSnapshotError as exc:
            raise NvramRecoveryError(
                "native_unavailable", _STATE_MESSAGES["native_unavailable"]
            ) from exc

    def _runtime(self, vm_id: int | None) -> dict:
        return {
            "platform": self.source.platform,
            "application_id": None,
            "vm_name": self.source.vm_name,
            "vm_id": vm_id,
        }

    @staticmethod
    def _invalid_archive() -> NvramRecoveryError:
        return NvramRecoveryError(
            "invalid_archive", "The legacy Dynamips NVRAM archive is invalid."
        )
