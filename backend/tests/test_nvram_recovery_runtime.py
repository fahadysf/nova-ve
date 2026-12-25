import hashlib
import io
import os
import tarfile
from datetime import datetime, timezone

import pytest

from app.services.runtime.iol import IolLauncher, IolSource
from app.services.runtime.iol_nvram_adapter import IolNvramAdapter
from app.services.runtime.nvram_recovery import (
    MAX_ARCHIVE_BYTES,
    MAX_COMPONENT_BYTES,
    NativeCapture,
    NvramRecoveryError,
)


def test_iol_adapter_reads_native_and_legacy_without_writing_source(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"config-a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    native = adapter.capture()
    assert native.runtime["application_id"] == 1
    assert native.components[0].data == b"config-a"
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    legacy = adapter.legacy()
    assert legacy is not None
    assert legacy.components[0].data == b"config-a"
    assert (tmp_path / "nvram_00001").read_bytes() == b"config-a"


def test_iol_adapter_exports_legacy_archive(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"config-a")
    native = IolNvramAdapter(tmp_path, IolSource(application_id=1)).capture()
    handle = IolNvramAdapter.native_archive(native)
    with handle, tarfile.open(fileobj=handle, mode="r:") as archive:
        assert archive.getnames() == ["nvram_00001"]
        assert archive.extractfile("nvram_00001").read() == b"config-a"


def test_iol_adapter_capture_missing_native_source_is_typed(tmp_path):
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.capture()
    assert excinfo.value.code == "nvram_missing"
    assert adapter.current() is None


def test_iol_adapter_current_returns_none_only_for_missing_native(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"config-a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=2))
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.current()
    assert excinfo.value.code == "source_mismatch"


def test_iol_adapter_application_id_mismatch_is_typed(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"config-a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=7))
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.capture()
    assert excinfo.value.code == "source_mismatch"


def test_iol_adapter_empty_native_data_is_typed(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.capture()
    assert excinfo.value.code == "native_empty"


def test_iol_adapter_oversized_native_data_is_typed(tmp_path):
    with (tmp_path / "nvram_00001").open("wb") as handle:
        handle.truncate(MAX_COMPONENT_BYTES + 1)
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.capture()
    assert excinfo.value.code == "native_too_large"


def test_iol_adapter_source_size_change_during_read_is_typed(tmp_path, monkeypatch):
    native_path = tmp_path / "nvram_00001"
    native_path.write_bytes(b"config-a")
    real_open = IolLauncher._open_native_file
    triggered = {"value": False}

    def fake_open(cls, work_dir, *, nonempty=False):
        native = real_open(work_dir, nonempty=nonempty)
        if native is None:
            return native
        native_file, native_name, application_id = native

        class GrowingFile:
            def __init__(self, handle):
                self._handle = handle

            def __getattr__(self, item):
                return getattr(self._handle, item)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self._handle.close()
                return False

            def read(self, size=-1):
                data = self._handle.read(size)
                if not triggered["value"] and data:
                    triggered["value"] = True
                    with native_path.open("ab") as appender:
                        appender.write(b"x")
                return data

        return GrowingFile(native_file), native_name, application_id

    monkeypatch.setattr(IolLauncher, "_open_native_file", classmethod(fake_open))
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.capture()
    assert excinfo.value.code == "source_changed"


def test_iol_adapter_reads_private_saved_workspace_source(tmp_path):
    saved = tmp_path / ".saved-launch"
    saved.mkdir()
    (saved / "nvram_00001").write_bytes(b"saved-config")
    (tmp_path / "nvram_00002").write_bytes(b"other-config")
    adapter = IolNvramAdapter(tmp_path, IolSource(workspace=".saved-launch", application_id=1))
    native = adapter.capture()
    assert native.components[0].data == b"saved-config"
    assert (saved / "nvram_00001").read_bytes() == b"saved-config"


def test_iol_adapter_missing_legacy_returns_none(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"config-a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    assert adapter.legacy() is None


def test_iol_adapter_corrupt_legacy_raises_invalid_archive(tmp_path):
    (tmp_path / "iol-snapshot.tar").write_bytes(b"not a tar archive")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.legacy()
    assert excinfo.value.code == "invalid_archive"


def test_iol_adapter_legacy_keeps_archive_application_id(tmp_path):
    saved = tmp_path / ".saved-launch"
    saved.mkdir()
    (saved / "nvram_00001").write_bytes(b"config-a")
    IolLauncher.capture_snapshot(tmp_path, IolSource(workspace=".saved-launch", application_id=1))
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=2))
    legacy = adapter.legacy()
    assert legacy is not None
    assert legacy.runtime["application_id"] == 1
    assert legacy.components[0].name == "nvram_00001"
    assert legacy.components[0].data == b"config-a"


def test_iol_adapter_oversized_legacy_member_is_typed(tmp_path):
    with tarfile.open(tmp_path / "iol-snapshot.tar", "w:") as archive:
        member = tarfile.TarInfo("nvram_00001")
        member.size = MAX_COMPONENT_BYTES + 1
        member.mode = 0o600
        archive.addfile(member, io.BytesIO(b"\0" * (MAX_COMPONENT_BYTES + 1)))
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.legacy()
    assert excinfo.value.code == "invalid_archive"


def test_iol_adapter_oversized_legacy_archive_is_typed(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"config-a")
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    with (tmp_path / "iol-snapshot.tar").open("ab") as handle:
        handle.truncate(MAX_ARCHIVE_BYTES + 1)
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.legacy()
    assert excinfo.value.code == "invalid_archive"


def test_iol_adapter_legacy_reports_archive_metadata(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"config-a")
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    mtime = 1_700_000_000.75
    os.utime(tmp_path / "iol-snapshot.tar", (mtime, mtime))
    raw = (tmp_path / "iol-snapshot.tar").read_bytes()
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    legacy = adapter.legacy()
    assert legacy is not None
    assert legacy.archive_name == "iol-snapshot.tar"
    assert legacy.archive_sha256 == hashlib.sha256(raw).hexdigest()
    assert legacy.archive_bytes == len(raw)
    expected_at = datetime.fromtimestamp(int(mtime), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert legacy.captured_at == expected_at
    assert legacy.runtime == {"platform": None, "application_id": 1, "vm_name": None, "vm_id": None}
    assert legacy.components[0].name == "nvram_00001"
    assert legacy.components[0].component == "nvram"


def test_iol_adapter_native_export_member_mode_and_mtime(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"config-a")
    native = IolNvramAdapter(tmp_path, IolSource(application_id=1)).capture()
    handle = IolNvramAdapter.native_archive(native)
    with handle, tarfile.open(fileobj=handle, mode="r:") as archive:
        member = archive.getmembers()[0]
        assert member.name == "nvram_00001"
        assert member.mode == 0o600
        assert member.mtime == 0
        assert member.size == len(b"config-a")
