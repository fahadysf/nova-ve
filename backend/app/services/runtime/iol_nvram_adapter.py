"""IOL adapter exposing native and legacy NVRAM state as recovery captures."""

from __future__ import annotations

import hashlib
import io
import os
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from .iol import IolError, IolLauncher, IolSource
from .nvram_recovery import (
    MAX_ARCHIVE_BYTES,
    MAX_COMPONENT_BYTES,
    NativeCapture,
    NativeComponent,
    NvramRecoveryError,
)


class IolNvramAdapter:
    """Reads IOL NVRAM from the native workspace file or the legacy snapshot."""

    legacy_name = "iol-snapshot.tar"
    platform = None

    def __init__(self, work_dir: Path, source: IolSource) -> None:
        self.work_dir = work_dir
        self.source = source

    def capture(self) -> NativeCapture:
        return self._read_native()

    def current(self) -> NativeCapture | None:
        try:
            return self._read_native()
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
            raise NvramRecoveryError(
                "invalid_archive", "The legacy IOL NVRAM archive is invalid."
            ) from exc
        try:
            handle, application_id = IolLauncher.open_snapshot(self.work_dir)
        except IolError as exc:
            raise NvramRecoveryError(
                "invalid_archive", "The legacy IOL NVRAM archive is invalid."
            ) from exc
        with handle:
            try:
                info = os.fstat(handle.fileno())
                raw = handle.read(MAX_ARCHIVE_BYTES + 1)
            except OSError as exc:
                raise NvramRecoveryError(
                    "invalid_archive", "The legacy IOL NVRAM archive is invalid."
                ) from exc
        if len(raw) > MAX_ARCHIVE_BYTES:
            raise NvramRecoveryError(
                "invalid_archive", "The legacy IOL NVRAM archive exceeds the size limit."
            )
        try:
            name, data = self._extract_member(raw)
        except (ValueError, tarfile.TarError) as exc:
            raise NvramRecoveryError(
                "invalid_archive", "The legacy IOL NVRAM archive is invalid."
            ) from exc
        captured_at = datetime.fromtimestamp(int(info.st_mtime), tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        return NativeCapture(
            runtime=self._runtime(application_id),
            components=(NativeComponent(name, "nvram", data),),
            captured_at=captured_at,
            archive_name=self.legacy_name,
            archive_sha256=hashlib.sha256(raw).hexdigest(),
            archive_bytes=len(raw),
            archive_data=raw,
        )

    @staticmethod
    def native_archive(capture: NativeCapture) -> BinaryIO:
        """Build the legacy single-member IOL tar for an active-point download."""
        handle = io.BytesIO()
        with tarfile.open(fileobj=handle, mode="w:") as archive:
            for component in capture.components:
                member = tarfile.TarInfo(component.name)
                member.size = len(component.data)
                member.mode = 0o600
                member.mtime = 0
                archive.addfile(member, io.BytesIO(component.data))
        handle.seek(0)
        return handle

    def _read_native(self) -> NativeCapture:
        try:
            source_dir = IolLauncher.source_directory(self.work_dir, self.source)
            native = IolLauncher._open_native_file(source_dir, nonempty=False)
        except IolError as exc:
            raise NvramRecoveryError(
                "native_unavailable", "The native IOL NVRAM file is unavailable."
            ) from exc
        if native is None:
            raise NvramRecoveryError("nvram_missing", "The native IOL NVRAM file is missing.")
        native_file, native_path, application_id = native
        with native_file:
            self._check_application_id(application_id)
            try:
                size_before = os.fstat(native_file.fileno()).st_size
                if size_before == 0:
                    raise NvramRecoveryError(
                        "native_empty", "The native IOL NVRAM file is empty."
                    )
                data = native_file.read(MAX_COMPONENT_BYTES + 1)
                size_after = os.fstat(native_file.fileno()).st_size
            except OSError as exc:
                raise NvramRecoveryError(
                    "native_unavailable", "The native IOL NVRAM file is unavailable."
                ) from exc
        if len(data) > MAX_COMPONENT_BYTES:
            raise NvramRecoveryError(
                "native_too_large", "The native IOL NVRAM file exceeds the size limit."
            )
        if size_before != size_after:
            raise NvramRecoveryError(
                "source_changed", "The native IOL NVRAM file changed while it was being read."
            )
        return NativeCapture(
            runtime=self._runtime(application_id),
            components=(NativeComponent(native_path.name, "nvram", data),),
        )

    def _check_application_id(self, application_id: int) -> None:
        if self.source.application_id is not None and self.source.application_id != application_id:
            raise NvramRecoveryError(
                "source_mismatch",
                "The IOL NVRAM application ID does not match the last launch.",
            )

    @staticmethod
    def _runtime(application_id: int) -> dict:
        return {"platform": None, "application_id": application_id, "vm_name": None, "vm_id": None}

    @staticmethod
    def _extract_member(raw: bytes) -> tuple[str, bytes]:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            member = archive.next()
            if member is None or not member.isreg():
                raise tarfile.TarError("invalid legacy archive member")
            if member.size > MAX_COMPONENT_BYTES:
                raise tarfile.TarError("legacy archive member exceeds the size limit")
            extracted = archive.extractfile(member)
            if extracted is None:
                raise tarfile.TarError("missing legacy archive payload")
            with extracted:
                data = extracted.read(MAX_COMPONENT_BYTES + 1)
            if len(data) != member.size:
                raise tarfile.TarError("legacy archive payload size mismatch")
        return member.name, data
