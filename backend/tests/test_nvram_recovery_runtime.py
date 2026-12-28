import hashlib
import hmac
import io
import json
import os
import stat
import tarfile
from datetime import UTC, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.node_nvram_recovery import (
    NvramRecoveryEngine,
    compare_component_sets,
    review_digest,
)
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.runtime.dynamips_snapshot import (
    DynamipsSnapshotError,
    DynamipsSnapshotStore,
    DynamipsSource,
)
from app.services.runtime.dynamips_nvram_adapter import DynamipsNvramAdapter
from app.services.runtime.iol import IolError, IolLauncher, IolSource
from app.services.runtime.iol_nvram_adapter import IolNvramAdapter
from app.services.runtime.nvram_recovery import (
    MAX_ARCHIVE_BYTES,
    MAX_COMPONENT_BYTES,
    NativeCapture,
    NativeComponent,
    NvramRecoveryError,
    NvramRecoveryStore,
)
from tests.iol_fakes import console_reports, image_command
from tests.test_dynamips_saved_snapshot import saved_dyn_runtime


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


def test_dynamips_adapter_reads_components_and_legacy(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    (vm_root / f"c3725_{vm_name}_rommon_vars").write_bytes(b"vars-a")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    native = adapter.capture()
    assert [item.component for item in native.components] == ["rom", "rommon_vars"]
    DynamipsSnapshotStore.capture(tmp_path, vm_root=vm_root, platform="c3725", vm_name=vm_name)
    legacy = adapter.legacy()
    assert legacy is not None
    assert [(item.component, item.data) for item in legacy.components] == [("rom", b"rom-a"), ("rommon_vars", b"vars-a")]


def test_dynamips_legacy_export_retains_platform_manifest(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    capture = DynamipsNvramAdapter(tmp_path, vm_root, source).capture()
    with DynamipsNvramAdapter.native_archive(capture) as handle:
        assert handle.read(1)


def test_dynamips_adapter_c7200_nvram_primary_and_runtime(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c7200_{vm_name}_nvram").write_bytes(b"nvram-c")
    (vm_root / f"c7200_{vm_name}_rommon_vars").write_bytes(b"vars-c")
    source = DynamipsSource(platform="c7200", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    native = adapter.capture()
    assert native.runtime == {"platform": "c7200", "application_id": None, "vm_name": vm_name, "vm_id": None}
    assert [item.component for item in native.components] == ["nvram", "rommon_vars"]
    assert [item.name for item in native.components] == [
        f"c7200_{vm_name}_nvram",
        f"c7200_{vm_name}_rommon_vars",
    ]


def test_dynamips_adapter_optional_components_follow_store_order(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    (vm_root / f"c3725_{vm_name}_nvram").write_bytes(b"nvram-a")
    (vm_root / f"c3725_{vm_name}_rommon_vars").write_bytes(b"vars-a")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    native = DynamipsNvramAdapter(tmp_path, vm_root, source).capture()
    assert [item.component for item in native.components] == ["rom", "nvram", "rommon_vars"]


def test_dynamips_adapter_marker_vm_id_fills_runtime(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    DynamipsSnapshotStore.publish_source(
        tmp_path, DynamipsSource(platform="c3725", vm_name=vm_name, vm_id=3)
    )
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, DynamipsSource(platform="c3725", vm_name=vm_name))
    native = adapter.capture()
    assert native.runtime == {"platform": "c3725", "application_id": None, "vm_name": vm_name, "vm_id": 3}


def test_dynamips_adapter_capture_missing_native_source_is_typed(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    source = DynamipsSource(platform="c3725", vm_name="nv_lab_n1")
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.capture()
    assert excinfo.value.code == "nvram_missing"
    assert adapter.current() is None


def test_dynamips_adapter_empty_native_is_typed(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.capture()
    assert excinfo.value.code == "native_empty"
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.current()
    assert excinfo.value.code == "native_empty"


def test_dynamips_adapter_oversized_native_is_typed(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    with (vm_root / f"c3725_{vm_name}_rom").open("wb") as handle:
        handle.truncate(MAX_COMPONENT_BYTES + 1)
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.capture()
    assert excinfo.value.code == "native_too_large"


def test_dynamips_adapter_source_change_during_read_is_typed(tmp_path, monkeypatch):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    rom_path = vm_root / f"c3725_{vm_name}_rom"
    rom_path.write_bytes(b"rom-a")
    real_fstat = os.fstat
    triggered = {"value": False}

    def fake_fstat(fd):
        info = real_fstat(fd)
        if not triggered["value"]:
            triggered["value"] = True
            with rom_path.open("ab") as appender:
                appender.write(b"x")
        return info

    monkeypatch.setattr(os, "fstat", fake_fstat)
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.capture()
    assert excinfo.value.code == "source_changed"


def test_dynamips_adapter_reads_private_saved_workspace(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"base-rom")
    saved = tmp_path / ".dynamips-saved-abc"
    saved.mkdir()
    (saved / f"c3725_{vm_name}_rom").write_bytes(b"saved-rom")
    DynamipsSnapshotStore.publish_source(
        tmp_path, DynamipsSource(workspace=".dynamips-saved-abc", platform="c3725", vm_name=vm_name)
    )
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    native = adapter.capture()
    assert [item.data for item in native.components] == [b"saved-rom"]
    assert (saved / f"c3725_{vm_name}_rom").read_bytes() == b"saved-rom"
    assert (vm_root / f"c3725_{vm_name}_rom").read_bytes() == b"base-rom"


def test_dynamips_adapter_source_platform_mismatch_is_typed(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    DynamipsSnapshotStore.publish_source(
        tmp_path, DynamipsSource(platform="c7200", vm_name=vm_name)
    )
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.capture()
    assert excinfo.value.code == "source_mismatch"
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.current()
    assert excinfo.value.code == "source_mismatch"


def test_dynamips_adapter_missing_legacy_returns_none(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    source = DynamipsSource(platform="c3725", vm_name="nv_lab_n1")
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    assert adapter.legacy() is None


def test_dynamips_adapter_corrupt_legacy_raises_invalid_archive(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    (tmp_path / "dynamips-snapshot.tar").write_bytes(b"not a tar archive")
    source = DynamipsSource(platform="c3725", vm_name="nv_lab_n1")
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.legacy()
    assert excinfo.value.code == "invalid_archive"


def test_dynamips_adapter_oversized_legacy_archive_is_typed(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    DynamipsSnapshotStore.capture(tmp_path, vm_root=vm_root, platform="c3725", vm_name=vm_name)
    with (tmp_path / "dynamips-snapshot.tar").open("ab") as handle:
        handle.truncate(MAX_ARCHIVE_BYTES + 1)
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.legacy()
    assert excinfo.value.code == "invalid_archive"


def test_dynamips_adapter_legacy_reports_archive_metadata(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    (vm_root / f"c3725_{vm_name}_rommon_vars").write_bytes(b"vars-a")
    DynamipsSnapshotStore.capture(tmp_path, vm_root=vm_root, platform="c3725", vm_name=vm_name)
    with tarfile.open(tmp_path / "dynamips-snapshot.tar", "r:") as archive:
        manifest = json.loads(archive.extractfile("manifest.json").read())
    raw = (tmp_path / "dynamips-snapshot.tar").read_bytes()
    source = DynamipsSource(platform="c3725", vm_name=vm_name, vm_id=7)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    legacy = adapter.legacy()
    assert legacy is not None
    assert legacy.archive_name == "dynamips-snapshot.tar"
    assert legacy.archive_sha256 == hashlib.sha256(raw).hexdigest()
    assert legacy.archive_bytes == len(raw)
    assert legacy.captured_at == manifest["captured_at"]
    assert legacy.runtime == {"platform": "c3725", "application_id": None, "vm_name": vm_name, "vm_id": 7}
    assert [(item.component, item.data) for item in legacy.components] == [("rom", b"rom-a"), ("rommon_vars", b"vars-a")]


def test_dynamips_adapter_native_export_manifest_members_hashes_and_modes(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    (vm_root / f"c3725_{vm_name}_rommon_vars").write_bytes(b"vars-a")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    capture = DynamipsNvramAdapter(tmp_path, vm_root, source).capture()
    handle = DynamipsNvramAdapter.native_archive(capture)
    with handle, tarfile.open(fileobj=handle, mode="r:") as archive:
        members = archive.getmembers()
        assert [member.name for member in members] == [
            "manifest.json",
            f"files/c3725_{vm_name}_rom",
            f"files/c3725_{vm_name}_rommon_vars",
        ]
        for member in members:
            assert member.mode == 0o600
            assert member.mtime == 0
        manifest = json.loads(archive.extractfile(members[0]).read())
        assert manifest["version"] == 1
        assert manifest["kind"] == "dynamips-nvram-snapshot"
        assert manifest["platform"] == "c3725"
        assert manifest["vm_name"] == vm_name
        assert manifest["captured_at"]
        assert [entry["role"] for entry in manifest["files"]] == ["nvram", "rommon-vars"]
        for entry, member in zip(manifest["files"], members[1:], strict=True):
            assert set(entry) == {"name", "member", "role", "bytes", "sha256"}
            assert entry["member"] == f"files/{entry['name']}"
            assert member.name == entry["member"]
            data = archive.extractfile(member).read()
            assert entry["bytes"] == len(data)
            assert entry["sha256"] == hashlib.sha256(data).hexdigest()


def test_dynamips_adapter_native_export_round_trips_through_legacy(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    capture = adapter.capture()
    with DynamipsNvramAdapter.native_archive(capture) as handle:
        exported = handle.read()
    other_work = tmp_path / "other"
    other_work.mkdir()
    archive_path = other_work / "dynamips-snapshot.tar"
    archive_path.write_bytes(exported)
    archive_path.chmod(0o600)
    legacy = DynamipsNvramAdapter(other_work, vm_root, source).legacy()
    assert legacy is not None
    assert [(item.component, item.data) for item in legacy.components] == [
        (item.component, item.data) for item in capture.components
    ]


def test_dynamips_adapter_component_open_oserror_maps_to_native_unavailable(tmp_path, monkeypatch):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    real_open = os.open

    def fake_open(path, flags, mode=0o777, *, dir_fd=None):
        if dir_fd is not None:
            raise PermissionError(13, "denied")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", fake_open)
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.current()
    assert excinfo.value.code == "native_unavailable"
    with pytest.raises(DynamipsSnapshotError):
        DynamipsSnapshotStore.capture(tmp_path, vm_root=vm_root, platform="c3725", vm_name=vm_name)


def test_dynamips_adapter_component_read_oserror_maps_to_native_unavailable(tmp_path, monkeypatch):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")

    def fake_fstat(fd):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(os, "fstat", fake_fstat)
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.current()
    assert excinfo.value.code == "native_unavailable"
    with pytest.raises(DynamipsSnapshotError):
        DynamipsSnapshotStore.capture(tmp_path, vm_root=vm_root, platform="c3725", vm_name=vm_name)


def test_dynamips_adapter_legacy_resolves_recorded_vm_id(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    DynamipsSnapshotStore.capture(tmp_path, vm_root=vm_root, platform="c3725", vm_name=vm_name)
    source = DynamipsSource(platform="c3725", vm_name=vm_name, vm_id=7)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    assert adapter.legacy().runtime["vm_id"] == 7
    DynamipsSnapshotStore.publish_source(
        tmp_path, DynamipsSource(platform="c3725", vm_name=vm_name)
    )
    assert adapter.legacy().runtime["vm_id"] == 7
    DynamipsSnapshotStore.publish_source(
        tmp_path, DynamipsSource(platform="c3725", vm_name=vm_name, vm_id=3)
    )
    assert adapter.legacy().runtime["vm_id"] == 3
    assert adapter.capture().runtime["vm_id"] == 3


def test_dynamips_adapter_legacy_rejects_malformed_captured_at(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    DynamipsSnapshotStore.capture(tmp_path, vm_root=vm_root, platform="c3725", vm_name=vm_name)
    snapshot = tmp_path / "dynamips-snapshot.tar"
    with tarfile.open(snapshot, "r:") as src:
        members = src.getmembers()
        manifest = json.loads(src.extractfile("manifest.json").read())
        payloads = [(member.name, src.extractfile(member).read()) for member in members]
    manifest["captured_at"] = "not-a-timestamp"
    payloads[0] = ("manifest.json", json.dumps(manifest, indent=2, sort_keys=True).encode())
    with tarfile.open(snapshot, "w:") as dst:
        for name, data in payloads:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o600
            info.mtime = 0
            dst.addfile(info, io.BytesIO(data))
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.legacy()
    assert excinfo.value.code == "invalid_archive"


def test_dynamips_adapter_legacy_rejects_permissive_archive_mode(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    DynamipsSnapshotStore.capture(tmp_path, vm_root=vm_root, platform="c3725", vm_name=vm_name)
    snapshot = tmp_path / "dynamips-snapshot.tar"
    snapshot.chmod(0o644)
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    with pytest.raises(NvramRecoveryError) as excinfo:
        adapter.legacy()
    assert excinfo.value.code == "invalid_archive"


def engine_for(tmp_path, adapter, node_type="iol", template="router", image="router.bin"):
    node = {"id": 1, "name": "R1", "type": node_type, "template": template, "image": image}
    return NvramRecoveryEngine(tmp_path, "lab-a", node, adapter)


class FrozenDateTime:
    fixed = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        return cls.fixed


def freeze_clock(monkeypatch):
    monkeypatch.setattr("app.services.node_nvram_recovery.datetime", FrozenDateTime)


def test_capture_imports_legacy_and_selects_new_point(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    before = (tmp_path / "iol-snapshot.tar").read_bytes()
    (tmp_path / "nvram_00001").write_bytes(b"b")
    engine = engine_for(tmp_path, adapter)
    captured = engine.capture("after change")
    history = engine.list()
    assert captured["active"] is True
    assert captured["legacy_source"] is False
    assert len(history) == 2
    assert sum(bool(item["legacy_source"]) for item in history) == 1
    imported = next(item for item in history if item["legacy_source"])
    assert imported["active"] is False
    assert imported["label"] == "Legacy snapshot"
    assert imported["name"].endswith("-legacy.tar")
    assert (tmp_path / "iol-snapshot.tar").read_bytes() == before


def test_multiple_captures_keep_newest_first_and_only_latest_active(tmp_path, monkeypatch):
    freeze_clock(monkeypatch)
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    first = engine.capture("first")
    second = engine.capture("second")
    third = engine.capture("third")
    history = engine.list()
    assert [item["name"] for item in history] == [third["name"], second["name"], first["name"]]
    assert [item["active"] for item in history] == [True, False, False]
    assert [item["label"] for item in history] == ["third", "second", "first"]


def test_legacy_list_is_read_only(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    before = (tmp_path / "iol-snapshot.tar").read_bytes()
    engine = engine_for(tmp_path, adapter)
    listed = engine.list()
    assert listed[0]["name"] == "iol-snapshot.tar"
    assert listed[0]["active"] is True
    assert listed[0]["legacy"] is True
    assert listed[0]["captured_at"]
    assert listed[0]["sha256"] == hashlib.sha256(before).hexdigest()
    assert not (tmp_path / "nvram-recovery").exists()
    assert (tmp_path / "iol-snapshot.tar").read_bytes() == before


def test_list_without_pointer_keeps_legacy_active_beside_inactive_points(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    store = NvramRecoveryStore(tmp_path)
    manifest = {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": "20261224T120000Z-base.tar",
        "label": "base",
        "captured_at": "2026-12-24T12:00:00Z",
        "legacy_source": False,
        "lab_id": "lab-a",
        "node": {"id": 1, "name": "R1", "type": "iol", "template": "router", "image": "router.bin"},
        "runtime": {"platform": None, "application_id": 1, "vm_name": None, "vm_id": None},
        "files": [{
            "name": "nvram_00001",
            "member": "files/nvram_00001",
            "component": "nvram",
            "bytes": 1,
            "sha256": hashlib.sha256(b"b").hexdigest(),
        }],
    }
    store.publish(manifest["name"], manifest, (NativeComponent("nvram_00001", "nvram", b"b"),))
    engine = engine_for(tmp_path, adapter)
    listed = engine.list()
    assert [item["name"] for item in listed] == ["20261224T120000Z-base.tar", "iol-snapshot.tar"]
    assert listed[0]["active"] is False
    assert listed[1]["active"] is True
    assert listed[1]["legacy"] is True
    assert "native_capture" not in listed[1]


def test_corrupt_pointer_fails_closed_and_never_falls_back_to_legacy(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    first = engine.capture("first")
    pointer = tmp_path / "nvram-recovery" / "active.json"
    pointer.write_text("{}", encoding="utf-8")
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.list()
    assert excinfo.value.code == "invalid_selection"
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.capture("second")
    assert excinfo.value.code == "invalid_selection"
    with pytest.raises(NvramRecoveryError) as excinfo:
        NvramRecoveryStore(tmp_path).list()
    assert excinfo.value.code == "invalid_selection"
    assert (tmp_path / "nvram-recovery" / "points" / first["name"]).exists()
    assert (tmp_path / "iol-snapshot.tar").exists()


def test_label_is_trimmed_and_slugified_for_the_point_name(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    point = engine.capture("  Base Config_1. ")
    assert point["label"] == "Base Config_1."
    assert point["name"].endswith("-base-config-1.tar")


def test_none_label_means_no_label_and_empty_or_whitespace_labels_are_rejected(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    assert engine.capture(None)["label"] is None
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.capture("")
    assert excinfo.value.code == "invalid_label"
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.capture("   ")
    assert excinfo.value.code == "invalid_label"


@pytest.mark.parametrize("label", ["bad/slash", "bad:colon", "x" * 65])
def test_invalid_label_characters_and_length_are_refused(tmp_path, label):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.capture(label)
    assert excinfo.value.code == "invalid_label"


def test_slug_is_limited_to_32_characters(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    point = engine.capture("A" * 40)
    slug = point["name"].split("-", 1)[1].removesuffix(".tar")
    assert slug == "a" * 32


def test_timestamp_name_collisions_get_numeric_suffixes_without_overwrite(tmp_path, monkeypatch):
    freeze_clock(monkeypatch)
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    first = engine.capture("dup")
    (tmp_path / "nvram_00001").write_bytes(b"b")
    second = engine.capture("dup")
    (tmp_path / "nvram_00001").write_bytes(b"c")
    third = engine.capture("dup")
    assert [first["name"], second["name"], third["name"]] == [
        "20261224T120000Z-dup.tar",
        "20261224T120000Z-dup-2.tar",
        "20261224T120000Z-dup-3.tar",
    ]

    def member_bytes(name):
        with engine.open(name) as handle:
            raw = handle.read()
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            return archive.extractfile("files/nvram_00001").read()

    assert member_bytes(first["name"]) == b"a"
    assert member_bytes(third["name"]) == b"c"


def test_capture_refuses_beyond_point_limit_without_mutation(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    for _ in range(64):
        engine.capture()
    selected = NvramRecoveryStore(tmp_path).selection()["name"]
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.capture()
    assert excinfo.value.code == "point_limit"
    assert excinfo.value.status == 409
    history = engine.list()
    assert len(history) == 64
    assert sum(1 for item in history if item["active"]) == 1
    assert next(item for item in history if item["active"])["name"] == selected
    assert NvramRecoveryStore(tmp_path).selection()["name"] == selected


def test_native_capture_failure_leaves_history_and_pointer_unchanged(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    first = engine.capture("first")
    (tmp_path / "nvram_00001").unlink()
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.capture("second")
    assert excinfo.value.code == "nvram_missing"
    history = engine.list()
    assert [item["name"] for item in history] == [first["name"]]
    assert history[0]["active"] is True


def test_pointer_publication_failure_keeps_new_point_inactive(tmp_path, monkeypatch):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    first = engine.capture("first")
    (tmp_path / "nvram_00001").write_bytes(b"b")

    def fail_write(path, payload):
        raise NvramRecoveryError("store_busy", "The selection is being updated.", status=409)

    monkeypatch.setattr("app.services.runtime.nvram_recovery._atomic_private_write", fail_write)
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.capture("second")
    assert excinfo.value.code == "store_busy"
    history = {item["name"]: item for item in engine.list()}
    assert history[first["name"]]["active"] is True
    new_name = next(name for name in history if name != first["name"])
    assert history[new_name]["active"] is False
    assert history[new_name]["label"] == "second"


def test_open_returns_verified_common_archive(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    point = engine.capture("base")
    with engine.open(point["name"]) as handle:
        assert handle.name == point["name"]
        raw = handle.read()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        assert archive.getnames() == ["manifest.json", "files/nvram_00001"]
        manifest = json.loads(archive.extractfile("manifest.json").read())
        assert manifest["label"] == "base"
        assert archive.extractfile("files/nvram_00001").read() == b"a"


def test_open_synthetic_legacy_download_returns_original_native_archive(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    original = (tmp_path / "iol-snapshot.tar").read_bytes()
    engine = engine_for(tmp_path, adapter)
    with engine.open("iol-snapshot.tar") as handle:
        raw = handle.read()
    assert raw == original
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        assert archive.extractfile("nvram_00001").read() == b"a"


@pytest.mark.parametrize("name", ["missing.tar", "../escape.tar", "iol-snapshot.tar"])
def test_open_unknown_or_hidden_names_fail_closed(tmp_path, name):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    engine.capture("base")
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.open(name)
    assert excinfo.value.code == "invalid_point_name"


def test_open_legacy_active_exports_selected_point_in_native_format(tmp_path, monkeypatch):
    freeze_clock(monkeypatch)
    (tmp_path / "nvram_00001").write_bytes(b"config-a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    point = engine.capture("base")
    (tmp_path / "nvram_00001").write_bytes(b"config-b")
    with engine.open_legacy_active() as handle:
        raw = handle.read()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        assert archive.getnames() == ["nvram_00001"]
        assert archive.extractfile("nvram_00001").read() == b"config-a"
    assert point["captured_at"] == "2026-12-24T12:00:00Z"


def test_open_legacy_active_without_pointer_returns_legacy_native_archive(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    with engine.open_legacy_active() as handle:
        raw = handle.read()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        assert archive.extractfile("nvram_00001").read() == b"a"
    assert not (tmp_path / "nvram-recovery").exists()


def test_open_legacy_active_without_any_point_is_not_found(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.open_legacy_active()
    assert excinfo.value.code == "point_not_found"
    assert excinfo.value.status == 404


def test_delete_inactive_point_and_refuse_active_or_unknown(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    first = engine.capture("first")
    second = engine.capture("second")
    engine.delete(first["name"])
    assert [item["name"] for item in engine.list()] == [second["name"]]
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.delete(second["name"])
    assert excinfo.value.code == "active_point"
    assert excinfo.value.status == 409
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.delete("missing.tar")
    assert excinfo.value.code == "invalid_point_name"


def test_delete_synthetic_legacy_point_is_refused(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.delete("iol-snapshot.tar")
    assert excinfo.value.code == "active_point"
    assert (tmp_path / "iol-snapshot.tar").exists()


def test_delete_corrupt_point_fails_closed(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    engine.capture("first")
    second = engine.capture("second")
    corrupt = tmp_path / "nvram-recovery" / "points" / second["name"]
    corrupt.write_bytes(b"garbage")
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.delete(second["name"])
    assert excinfo.value.code == "invalid_archive"
    assert corrupt.exists()


def test_dynamips_capture_imports_legacy_once_and_selects_native(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    DynamipsSnapshotStore.capture(tmp_path, vm_root=vm_root, platform="c3725", vm_name=vm_name)
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-b")
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    engine = engine_for(tmp_path, adapter, node_type="dynamips", template="c3725", image="c3725.bin")
    captured = engine.capture("after change")
    history = engine.list()
    assert captured["active"] is True
    assert len(history) == 2
    assert sum(bool(item["legacy_source"]) for item in history) == 1
    engine.capture("again")
    assert sum(bool(item["legacy_source"]) for item in engine.list()) == 1
    assert (tmp_path / "dynamips-snapshot.tar").exists()


def test_dynamips_open_legacy_active_preserves_captured_at_and_components(tmp_path, monkeypatch):
    freeze_clock(monkeypatch)
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    (vm_root / f"c3725_{vm_name}_rommon_vars").write_bytes(b"vars-a")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    engine = engine_for(tmp_path, adapter, node_type="dynamips", template="c3725", image="c3725.bin")
    point = engine.capture("base")
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-b")
    with engine.open_legacy_active() as handle:
        raw = handle.read()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        manifest = json.loads(archive.extractfile("manifest.json").read())
        assert manifest["kind"] == "dynamips-nvram-snapshot"
        assert manifest["platform"] == "c3725"
        assert manifest["vm_name"] == vm_name
        assert manifest["captured_at"] == point["captured_at"] == "2026-12-24T12:00:00Z"
        assert archive.extractfile(f"files/c3725_{vm_name}_rom").read() == b"rom-a"
        assert archive.extractfile(f"files/c3725_{vm_name}_rommon_vars").read() == b"vars-a"


def test_dynamips_open_legacy_active_without_pointer_returns_legacy_archive(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    DynamipsSnapshotStore.capture(tmp_path, vm_root=vm_root, platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    engine = engine_for(tmp_path, adapter, node_type="dynamips", template="c3725", image="c3725.bin")
    with engine.open_legacy_active() as handle:
        raw = handle.read()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        manifest = json.loads(archive.extractfile("manifest.json").read())
        assert manifest["kind"] == "dynamips-nvram-snapshot"
        assert archive.extractfile(f"files/c3725_{vm_name}_rom").read() == b"rom-a"
    assert not (tmp_path / "nvram-recovery").exists()


def test_capture_history_is_newest_first_within_one_timestamp_second(tmp_path, monkeypatch):
    freeze_clock(monkeypatch)
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    older = engine.capture("bbb")
    newer = engine.capture("aaa")
    history = engine.list()
    assert [item["name"] for item in history] == [newer["name"], older["name"]]
    assert [item["label"] for item in history] == ["aaa", "bbb"]


def test_open_synthetic_legacy_returns_validated_bytes_after_late_corruption(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    original = (tmp_path / "iol-snapshot.tar").read_bytes()
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    real_legacy = adapter.legacy
    validated = {}

    def corrupting_legacy():
        capture = real_legacy()
        validated["sha256"] = capture.archive_sha256
        (tmp_path / "iol-snapshot.tar").write_bytes(b"corrupted after validation")
        return capture

    adapter.legacy = corrupting_legacy
    engine = engine_for(tmp_path, adapter)
    with engine.open("iol-snapshot.tar") as handle:
        raw = handle.read()
    assert (tmp_path / "iol-snapshot.tar").read_bytes() != original
    assert raw == original
    assert hashlib.sha256(raw).hexdigest() == validated["sha256"]


def test_comparison_is_component_hash_only():
    left = ({"component": "nvram", "bytes": 1, "sha256": "a" * 64},)
    right = (
        {"component": "nvram", "bytes": 1, "sha256": "b" * 64},
        {"component": "rommon_vars", "bytes": 2, "sha256": "c" * 64},
    )
    result = compare_component_sets(left, right)
    assert [(item["component"], item["status"]) for item in result] == [
        ("nvram", "changed"), ("rommon_vars", "added"),
    ]
    for item in result:
        assert set(item) == {"component", "status", "left", "right"}
    changed, added = result
    assert changed["left"]["sha256"] == "a" * 64
    assert changed["right"]["sha256"] == "b" * 64
    assert added["left"] is None
    assert added["right"]["sha256"] == "c" * 64


def test_compare_iol_points_reports_change_without_payload(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    first = engine.capture("first")
    (tmp_path / "nvram_00001").write_bytes(b"b")
    second = engine.capture("second")
    result = engine.compare(first["name"], second["name"])
    assert set(result) == {"left", "right", "components"}
    assert set(result["left"]) == {"name", "sha256", "manifest_sha256"}
    assert set(result["right"]) == {"name", "sha256", "manifest_sha256"}
    assert result["left"] == {
        "name": first["name"],
        "sha256": first["sha256"],
        "manifest_sha256": first["manifest_sha256"],
    }
    assert result["right"]["name"] == second["name"]
    assert [(item["component"], item["status"]) for item in result["components"]] == [
        ("nvram", "changed")
    ]
    entry = result["components"][0]
    assert entry["left"]["sha256"] == hashlib.sha256(b"a").hexdigest()
    assert entry["right"]["sha256"] == hashlib.sha256(b"b").hexdigest()
    assert entry["left"]["bytes"] == entry["right"]["bytes"] == 1


def test_compare_legacy_vs_versioned_iol_archives(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    original = (tmp_path / "iol-snapshot.tar").read_bytes()
    engine = engine_for(tmp_path, adapter)
    store = NvramRecoveryStore(tmp_path)
    manifest = {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": "20261224T120000Z-base.tar",
        "label": "base",
        "captured_at": "2026-12-24T12:00:00Z",
        "legacy_source": False,
        "lab_id": "lab-a",
        "node": {"id": 1, "name": "R1", "type": "iol", "template": "router", "image": "router.bin"},
        "runtime": {"platform": None, "application_id": 1, "vm_name": None, "vm_id": None},
        "files": [{
            "name": "nvram_00001",
            "member": "files/nvram_00001",
            "component": "nvram",
            "bytes": 2,
            "sha256": hashlib.sha256(b"bb").hexdigest(),
        }],
    }
    store.publish(manifest["name"], manifest, (NativeComponent("nvram_00001", "nvram", b"bb"),))
    result = engine.compare("iol-snapshot.tar", manifest["name"])
    assert result["left"]["name"] == "iol-snapshot.tar"
    assert result["left"]["sha256"] == hashlib.sha256(original).hexdigest()
    assert result["left"]["manifest_sha256"] == result["left"]["sha256"]
    assert result["right"]["name"] == manifest["name"]
    assert result["right"]["manifest_sha256"] == store.read(manifest["name"]).manifest_sha256
    assert [(item["component"], item["status"]) for item in result["components"]] == [
        ("nvram", "changed")
    ]
    assert (tmp_path / "iol-snapshot.tar").read_bytes() == original
    assert not (tmp_path / "nvram-recovery" / "active.json").exists()


def test_compare_dynamips_points_marks_added_removed_and_unchanged(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    (vm_root / f"c3725_{vm_name}_rommon_vars").write_bytes(b"vars-a")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    engine = engine_for(tmp_path, adapter, node_type="dynamips", template="c3725", image="c3725.bin")
    both = engine.capture("both")
    (vm_root / f"c3725_{vm_name}_rommon_vars").unlink()
    rom_only = engine.capture("rom only")
    result = engine.compare(both["name"], rom_only["name"])
    assert [(item["component"], item["status"]) for item in result["components"]] == [
        ("rom", "unchanged"), ("rommon_vars", "removed")
    ]
    removed = result["components"][1]
    assert removed["left"] is not None and removed["left"]["component"] == "rommon_vars"
    assert removed["right"] is None
    reverse = engine.compare(rom_only["name"], both["name"])
    assert [(item["component"], item["status"]) for item in reverse["components"]] == [
        ("rom", "unchanged"), ("rommon_vars", "added")
    ]
    added = reverse["components"][1]
    assert added["left"] is None
    assert added["right"] is not None and added["right"]["component"] == "rommon_vars"


def iol_node(**overrides):
    node = {"id": 1, "name": "R1", "type": "iol", "template": "router", "image": "router.bin"}
    node.update(overrides)
    return node


def test_review_projection_covers_identity_state_and_effects(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = NvramRecoveryEngine(tmp_path, "lab-a", iol_node(), adapter, lab_revision=7)
    point = engine.capture("base")
    review = engine.review(point["name"])
    assert review["lab_id"] == "lab-a"
    assert review["lab_revision"] == 7
    assert review["node"] == iol_node()
    assert review["selected"]["name"] == point["name"]
    assert review["selected"]["label"] == "base"
    assert review["selected"]["sha256"] == point["sha256"]
    assert review["selected"]["manifest_sha256"] == point["manifest_sha256"]
    assert review["active"]["name"] == point["name"]
    assert review["active"]["sha256"] == point["sha256"]
    assert review["current_files"] == [{
        "name": "nvram_00001",
        "member": "files/nvram_00001",
        "component": "nvram",
        "bytes": 1,
        "sha256": hashlib.sha256(b"a").hexdigest(),
    }]
    assert review["components"] == [{
        "name": "nvram_00001",
        "member": "files/nvram_00001",
        "component": "nvram",
        "bytes": 1,
        "sha256": hashlib.sha256(b"a").hexdigest(),
        "action": "unchanged",
        "omitted": False,
    }]
    assert review["mismatches"] == []
    assert review["acknowledged"] is False
    assert review["acknowledge_required"] is False
    assert review["next_boot"] == "Saved"
    assert review["downtime"]
    assert len(review["review_digest"]) == 64


def test_review_dynamips_reports_replace_create_and_omit_effects(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    (vm_root / f"c3725_{vm_name}_rommon_vars").write_bytes(b"vars-a")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    engine = engine_for(tmp_path, adapter, node_type="dynamips", template="c3725", image="c3725.bin")
    base = engine.capture("base")
    (vm_root / f"c3725_{vm_name}_rommon_vars").unlink()
    review = engine.review(base["name"])
    effects = {item["component"]: item for item in review["components"]}
    assert effects["rom"]["action"] == "unchanged"
    assert effects["rommon_vars"]["action"] == "create"
    assert effects["rommon_vars"]["omitted"] is False
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-b")
    review = engine.review(base["name"])
    effects = {item["component"]: item for item in review["components"]}
    assert effects["rom"]["action"] == "replace"
    assert effects["rom"]["omitted"] is False
    assert effects["rommon_vars"]["action"] == "create"
    rom_only = engine.capture("rom only")
    (vm_root / f"c3725_{vm_name}_rommon_vars").write_bytes(b"vars-b")
    review = engine.review(rom_only["name"])
    effects = {item["component"]: item for item in review["components"]}
    assert effects["rom"]["action"] == "unchanged"
    assert effects["rommon_vars"]["action"] == "replace"
    assert effects["rommon_vars"]["omitted"] is True
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-c")
    review = engine.review(rom_only["name"])
    effects = {item["component"]: item for item in review["components"]}
    assert effects["rom"]["action"] == "replace"
    assert effects["rommon_vars"]["action"] == "replace"
    assert effects["rommon_vars"]["omitted"] is True


def test_restore_rejects_stale_current_state(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    point = engine.capture("a")
    (tmp_path / "nvram_00001").write_bytes(b"b")
    review = engine.review(point["name"])
    (tmp_path / "nvram_00001").write_bytes(b"c")
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.restore(point["name"], review["review_digest"])
    assert excinfo.value.code == "stale_review"
    assert excinfo.value.status == 409
    assert engine.store.selection()["name"] == point["name"]


def test_restore_rejects_lab_revision_drift(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = NvramRecoveryEngine(tmp_path, "lab-a", iol_node(), adapter, lab_revision=1)
    point = engine.capture("base")
    review = engine.review(point["name"])
    bumped = NvramRecoveryEngine(tmp_path, "lab-a", iol_node(), adapter, lab_revision=2)
    with pytest.raises(NvramRecoveryError) as excinfo:
        bumped.restore(point["name"], review["review_digest"])
    assert excinfo.value.code == "stale_review"
    assert excinfo.value.status == 409
    assert engine.store.selection()["name"] == point["name"]


def test_restore_outcomes_share_active_summary_schema(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    point = engine.capture("base")
    review = engine.review(point["name"])
    already = engine.restore(point["name"], review["review_digest"])
    (tmp_path / "nvram_00001").write_bytes(b"b")
    newer = engine.capture("newer")
    review = engine.review(point["name"])
    selected = engine.restore(point["name"], review["review_digest"])
    assert already["outcome"] == "already_selected"
    assert selected["outcome"] == "selected"
    assert set(already) == set(selected) == {"outcome", "active", "next_boot"}
    assert set(already["active"]) == set(selected["active"])
    assert already["active"]["active"] is True
    assert selected["active"]["active"] is True
    assert already["active"]["name"] == point["name"]
    assert selected["active"]["name"] == point["name"]
    assert selected["active"]["sha256"] == point["sha256"]
    assert selected["active"]["label"] == "base"
    assert engine.store.selection()["name"] == point["name"]
    assert newer["name"] != point["name"]


def test_restore_rejects_identity_drift(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    point = engine.capture("base")
    review = engine.review(point["name"])
    renumbered = NvramRecoveryEngine(tmp_path, "lab-a", iol_node(id=2, name="R2"), adapter)
    with pytest.raises(NvramRecoveryError) as excinfo:
        renumbered.restore(point["name"], review["review_digest"])
    assert excinfo.value.code == "stale_review"
    assert excinfo.value.status == 409
    assert engine.store.selection()["name"] == point["name"]


def test_restore_rejects_acknowledgement_drift(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    point = engine.capture("base")
    (tmp_path / "nvram_00001").write_bytes(b"b")
    newer = engine.capture("newer")
    drifted = NvramRecoveryEngine(
        tmp_path, "lab-a", iol_node(template="switch", image="switch.bin"), adapter
    )
    review = drifted.review(point["name"], acknowledge_mismatch=True)
    assert review["acknowledged"] is True
    with pytest.raises(NvramRecoveryError) as excinfo:
        drifted.restore(point["name"], review["review_digest"])
    assert excinfo.value.code == "stale_review"
    assert excinfo.value.status == 409
    assert engine.store.selection()["name"] == newer["name"]


def test_restore_rejects_stale_after_active_selection_change(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    first = engine.capture("first")
    (tmp_path / "nvram_00001").write_bytes(b"b")
    second = engine.capture("second")
    review = engine.review(first["name"])
    NvramRecoveryStore(tmp_path).activate(first["name"])
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.restore(first["name"], review["review_digest"])
    assert excinfo.value.code == "stale_review"
    assert excinfo.value.status == 409
    assert engine.store.selection()["name"] == first["name"]
    assert second["name"] != first["name"]


def test_restore_fails_when_selected_archive_is_deleted(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    first = engine.capture("first")
    (tmp_path / "nvram_00001").write_bytes(b"b")
    second = engine.capture("second")
    review = engine.review(first["name"])
    (tmp_path / "nvram-recovery" / "points" / first["name"]).unlink()
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.restore(first["name"], review["review_digest"])
    assert excinfo.value.code == "point_not_found"
    assert excinfo.value.status == 404
    assert engine.store.selection()["name"] == second["name"]


def test_restore_is_stale_when_selected_archive_is_replaced(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    first = engine.capture("first")
    (tmp_path / "nvram_00001").write_bytes(b"b")
    second = engine.capture("second")
    review = engine.review(first["name"])
    points = tmp_path / "nvram-recovery" / "points"
    # Replace the first point's bytes with a re-signed copy of the second
    # point's archive, rebound to the first point's name so the archive stays
    # internally valid while its whole-archive digest no longer matches the
    # reviewed point.
    replaced = {}
    with tarfile.open(points / second["name"], mode="r:") as archive:
        for member in archive.getmembers():
            data = archive.extractfile(member).read()
            if member.name == "manifest.json":
                manifest = json.loads(data)
                manifest["name"] = first["name"]
                data = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
            replaced[member.name] = data
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:") as archive:
        for member_name, data in replaced.items():
            info = tarfile.TarInfo(member_name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    (points / first["name"]).write_bytes(buffer.getvalue())
    (points / first["name"]).chmod(0o600)
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.restore(first["name"], review["review_digest"])
    assert excinfo.value.code == "stale_review"
    assert engine.store.selection()["name"] == second["name"]


def test_restore_fails_when_selected_archive_is_corrupt(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    first = engine.capture("first")
    (tmp_path / "nvram_00001").write_bytes(b"b")
    second = engine.capture("second")
    review = engine.review(first["name"])
    (tmp_path / "nvram-recovery" / "points" / first["name"]).write_bytes(b"garbage")
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.restore(first["name"], review["review_digest"])
    assert excinfo.value.code == "invalid_archive"
    assert engine.store.selection()["name"] == second["name"]
    assert (tmp_path / "nvram-recovery" / "points" / first["name"]).exists()


def test_restore_unknown_point_is_not_found(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    engine.capture("base")
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.restore("20200101T000000Z.tar", "0" * 64)
    assert excinfo.value.code == "point_not_found"
    assert excinfo.value.status == 404


def test_restore_rejects_wrong_digest_with_constant_time_compare(tmp_path, monkeypatch):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    point = engine.capture("base")
    review = engine.review(point["name"])
    calls = []
    real_compare = hmac.compare_digest

    def spy_compare(left, right):
        calls.append((left, right))
        return real_compare(left, right)

    monkeypatch.setattr(hmac, "compare_digest", spy_compare)
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.restore(point["name"], "0" * 64)
    assert excinfo.value.code == "stale_review"
    assert excinfo.value.status == 409
    assert len(calls) == 1
    assert calls[0][1] == review["review_digest"]


def test_review_digest_is_stable_across_key_insertion_order():
    first = {"lab_id": "lab-a", "node": {"id": 1, "name": "R1"}, "acknowledged": False}
    second = {"acknowledged": False, "node": {"name": "R1", "id": 1}, "lab_id": "lab-a"}
    assert review_digest(first) == review_digest(second)
    assert review_digest(first) == hashlib.sha256(
        json.dumps(first, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def test_template_image_drift_requires_acknowledgement(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    point = engine.capture("base")
    (tmp_path / "nvram_00001").write_bytes(b"b")
    engine.capture("newer")
    drifted = NvramRecoveryEngine(
        tmp_path, "lab-a", iol_node(template="switch", image="switch.bin"), adapter
    )
    review = drifted.review(point["name"])
    assert review["acknowledge_required"] is True
    assert review["acknowledged"] is False
    assert {item["kind"] for item in review["mismatches"]} == {"template", "image"}
    with pytest.raises(NvramRecoveryError) as excinfo:
        drifted.restore(point["name"], review["review_digest"])
    assert excinfo.value.code == "mismatch_ack_required"
    assert excinfo.value.status == 409
    review = drifted.review(point["name"], acknowledge_mismatch=True)
    assert review["acknowledged"] is True
    result = drifted.restore(point["name"], review["review_digest"], acknowledge_mismatch=True)
    assert result["outcome"] == "selected"
    assert result["next_boot"] == "Saved"


def test_provenance_differences_do_not_require_acknowledgement(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    store = NvramRecoveryStore(tmp_path)
    manifest = {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": "20261224T120000Z-bundle.tar",
        "label": "bundle",
        "captured_at": "2026-12-24T12:00:00Z",
        "legacy_source": False,
        "lab_id": "original-lab",
        "node": {"id": 9, "name": "R9", "type": "iol", "template": "router", "image": "router.bin"},
        "runtime": {"platform": None, "application_id": 1, "vm_name": None, "vm_id": None},
        "files": [{
            "name": "nvram_00001",
            "member": "files/nvram_00001",
            "component": "nvram",
            "bytes": 1,
            "sha256": hashlib.sha256(b"a").hexdigest(),
        }],
    }
    store.publish(
        manifest["name"], manifest, (NativeComponent("nvram_00001", "nvram", b"a"),)
    )
    review = engine.review(manifest["name"])
    assert review["acknowledge_required"] is False
    assert review["mismatches"] == []
    assert review["provenance"]["lab_id"] == "original-lab"
    assert review["provenance"]["node"] == {"id": 9, "name": "R9"}
    result = engine.restore(manifest["name"], review["review_digest"])
    assert result["outcome"] == "selected"


def publish_iol_point(tmp_path, name, node, application_id, data, label="point"):
    store = NvramRecoveryStore(tmp_path)
    component_name = f"nvram_{application_id:05d}"
    manifest = {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": name,
        "label": label,
        "captured_at": "2026-12-24T12:00:00Z",
        "legacy_source": False,
        "lab_id": "lab-a",
        "node": node,
        "runtime": {
            "platform": None,
            "application_id": application_id,
            "vm_name": None,
            "vm_id": None,
        },
        "files": [{
            "name": component_name,
            "member": f"files/{component_name}",
            "component": "nvram",
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }],
    }
    store.publish(name, manifest, (NativeComponent(component_name, "nvram", data),))
    return manifest


def test_runtime_family_mismatch_is_hard_422(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    dynamips_node = {"id": 1, "name": "R1", "type": "dynamips", "template": "c3725", "image": "c3725.bin"}
    manifest = {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": "20261224T120000Z-dynamips.tar",
        "label": "dynamips",
        "captured_at": "2026-12-24T12:00:00Z",
        "legacy_source": False,
        "lab_id": "lab-a",
        "node": dynamips_node,
        "runtime": {"platform": "c3725", "application_id": None, "vm_name": "nv_lab_n1", "vm_id": None},
        "files": [{
            "name": "c3725_nv_lab_n1_rom",
            "member": "files/c3725_nv_lab_n1_rom",
            "component": "rom",
            "bytes": 1,
            "sha256": hashlib.sha256(b"r").hexdigest(),
        }],
    }
    NvramRecoveryStore(tmp_path).publish(
        manifest["name"], manifest, (NativeComponent("c3725_nv_lab_n1_rom", "rom", b"r"),)
    )
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.review(manifest["name"])
    assert excinfo.value.code == "incompatible"
    assert excinfo.value.status == 422
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.review(manifest["name"], acknowledge_mismatch=True)
    assert excinfo.value.code == "incompatible"
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.restore(manifest["name"], "0" * 64, acknowledge_mismatch=True)
    assert excinfo.value.code == "incompatible"


def test_iol_iou_aliases_and_application_id_differences_are_compatible(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    iou_node = {"id": 1, "name": "R1", "type": "iou", "template": "router", "image": "router.bin"}
    publish_iol_point(tmp_path, "20261224T120000Z-iou.tar", iou_node, 7, b"g")
    review = engine.review("20261224T120000Z-iou.tar")
    assert review["acknowledge_required"] is False
    assert review["mismatches"] == []
    result = engine.restore("20261224T120000Z-iou.tar", review["review_digest"])
    assert result["outcome"] == "selected"


def test_dynamips_platform_mismatch_is_hard_422(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(b"rom-a")
    source = DynamipsSource(platform="c3725", vm_name=vm_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    engine = engine_for(tmp_path, adapter, node_type="dynamips", template="c3725", image="c3725.bin")
    manifest = {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": "20261224T120000Z-c7200.tar",
        "label": "c7200",
        "captured_at": "2026-12-24T12:00:00Z",
        "legacy_source": False,
        "lab_id": "lab-a",
        "node": {"id": 1, "name": "R1", "type": "dynamips", "template": "c3725", "image": "c3725.bin"},
        "runtime": {"platform": "c7200", "application_id": None, "vm_name": vm_name, "vm_id": None},
        "files": [{
            "name": "c7200_nv_lab_n1_rom",
            "member": "files/c7200_nv_lab_n1_rom",
            "component": "rom",
            "bytes": 1,
            "sha256": hashlib.sha256(b"r").hexdigest(),
        }],
    }
    NvramRecoveryStore(tmp_path).publish(
        manifest["name"], manifest, (NativeComponent("c7200_nv_lab_n1_rom", "rom", b"r"),)
    )
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.review(manifest["name"])
    assert excinfo.value.code == "incompatible"
    assert excinfo.value.status == 422
    with pytest.raises(NvramRecoveryError) as excinfo:
        engine.review(manifest["name"], acknowledge_mismatch=True)
    assert excinfo.value.code == "incompatible"


def test_restore_synthetic_active_legacy_is_already_selected_without_mutation(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    original = (tmp_path / "iol-snapshot.tar").read_bytes()
    engine = engine_for(tmp_path, adapter)
    review = engine.review("iol-snapshot.tar")
    assert review["selected"]["name"] == "iol-snapshot.tar"
    assert review["active"]["sha256"] == review["selected"]["sha256"]
    result = engine.restore("iol-snapshot.tar", review["review_digest"])
    assert result["outcome"] == "already_selected"
    assert result["next_boot"] == "Saved"
    assert not (tmp_path / "nvram-recovery").exists()
    assert (tmp_path / "iol-snapshot.tar").read_bytes() == original
    assert (tmp_path / "nvram_00001").read_bytes() == b"a"


def test_restore_active_versioned_point_is_already_selected_without_pointer_rewrite(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    point = engine.capture("base")
    review = engine.review(point["name"])
    pointer = tmp_path / "nvram-recovery" / "active.json"
    before_stat = pointer.lstat()
    before_bytes = pointer.read_bytes()
    result = engine.restore(point["name"], review["review_digest"])
    assert result["outcome"] == "already_selected"
    assert result["active"]["name"] == point["name"]
    assert result["next_boot"] == "Saved"
    assert pointer.read_bytes() == before_bytes
    assert pointer.lstat().st_mtime_ns == before_stat.st_mtime_ns


def test_restore_selects_verified_point_atomically(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    first = engine.capture("first")
    (tmp_path / "nvram_00001").write_bytes(b"b")
    second = engine.capture("second")
    assert engine.store.selection()["name"] == second["name"]
    review = engine.review(first["name"])
    result = engine.restore(first["name"], review["review_digest"])
    assert result["outcome"] == "selected"
    assert result["next_boot"] == "Saved"
    assert result["active"]["name"] == first["name"]
    selection = engine.store.selection()
    assert selection["name"] == first["name"]
    assert selection["sha256"] == first["sha256"]


def test_review_list_compare_responses_contain_no_capture_payload(tmp_path):
    (tmp_path / "nvram_00001").write_bytes(b"a")
    adapter = IolNvramAdapter(tmp_path, IolSource(application_id=1))
    IolLauncher.capture_snapshot(tmp_path, IolSource(application_id=1))
    engine = engine_for(tmp_path, adapter)
    point = engine.capture("base")
    listed = engine.list()
    review = engine.review(point["name"])
    comparison = engine.compare(point["name"], point["name"])
    for payload in (listed, review, comparison):
        text = json.dumps(payload, sort_keys=True)
        assert "NativeCapture" not in text
        assert "archive_data" not in text
    for item in listed:
        for entry in item["files"]:
            assert "data" not in entry
    for entry in review["current_files"] + review["components"] + comparison["components"]:
        assert "data" not in entry


@pytest.fixture
def saved_runtime(tmp_path):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    source = IolSource()
    node = {"id": 1, "name": "R1", "type": "iol", "template": "router", "image": "router.bin"}
    return work_dir, source, node


def _iol_launch_fixture(monkeypatch, tmp_path):
    image = tmp_path / "iol-fixture.bin"
    image.write_bytes(b"not an emulator")
    ubridge = tmp_path / "ubridge-fixture"
    ubridge.write_bytes(b"not a helper")
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    preferred_id = IolLauncher.application_id("lab-saved-common", 7, set())
    native_path = work_dir / f"nvram_{preferred_id:05d}"
    popen_calls = []

    def fake_popen(command, **kwargs):
        popen_calls.append((list(command), kwargs))
        process = SimpleNamespace(pid=7000 + len(popen_calls), poll=lambda: None, wait=lambda timeout=None: 0)
        if "--" in command:  # the console process, which reports the image's PID
            process.stdout = console_reports({"pid": process.pid + 1000}, {"ready": True})
        return process

    class FakeUbridgeClient:
        def __init__(self, port):
            self.port = port

        def request(self, command):
            return None

        def close(self):
            return None

    def unexpected_signal(*args):
        raise AssertionError(f"unexpected process signal: {args}")

    monkeypatch.setattr("app.services.runtime.iol._UBRIDGE_BINARY", str(ubridge))
    monkeypatch.setattr("app.services.runtime.iol.subprocess.Popen", fake_popen)
    monkeypatch.setattr(IolLauncher, "_terminate_pid", staticmethod(lambda pid: None))
    monkeypatch.setattr("app.services.runtime.iol.os.killpg", unexpected_signal)
    monkeypatch.setattr("app.services.runtime.iol.os.kill", unexpected_signal)
    monkeypatch.setattr("app.services.runtime.iol._UbridgeClient", FakeUbridgeClient)
    monkeypatch.setattr(IolLauncher, "_free_tcp_port", staticmethod(lambda: 18000))
    monkeypatch.setattr(IolLauncher, "resolve_iourc", staticmethod(lambda image_path: None))
    monkeypatch.setattr("app.services.runtime.iol.time.sleep", lambda seconds: None)
    monkeypatch.setattr(
        "psutil.Process", lambda pid: SimpleNamespace(create_time=lambda: 1000.0 + pid)
    )
    monkeypatch.setattr(IolLauncher, "_processes", {})
    monkeypatch.setattr(IolLauncher, "_console_parents", {})

    def start(active_ids, config=None):
        extras = {"nvram": 1024}
        if config is not None:
            extras["config"] = config
        return IolLauncher.start_node(
            lab_id="lab-saved-common",
            node_id=7,
            node={
                "id": 7,
                "type": "iol",
                "image": str(image),
                "ethernet": 4,
                "ram": 1024,
                "extras": extras,
            },
            images_root=tmp_path,
            work_dir=work_dir,
            console_port=15000,
            attachments=[],
            tap_factory=lambda *_: pytest.fail("unexpected TAP setup"),
            active_application_ids=active_ids,
        )

    return SimpleNamespace(
        image=image,
        native_path=native_path,
        popen_calls=popen_calls,
        preferred_id=preferred_id,
        start=start,
        work_dir=work_dir,
    )


def _capture_iol_point(work_dir, source, node, label):
    adapter = IolNvramAdapter(work_dir, source)
    return NvramRecoveryEngine(work_dir, "lab-a", node, adapter).capture(label)


def test_iol_saved_start_materializes_selected_common_archive(saved_runtime):
    work_dir, source, node = saved_runtime
    (work_dir / "nvram_00001").write_bytes(b"config-a")
    _capture_iol_point(work_dir, source, node, "a")
    saved = IolLauncher._read_saved_snapshot(work_dir, set())
    assert saved.application_id == 1
    assert saved.nvram == b"config-a"
    materialized = IolLauncher._materialize_saved_work(work_dir, saved)
    native = materialized / "nvram_00001"
    assert native.read_bytes() == b"config-a"
    assert stat.S_IMODE(native.stat().st_mode) == 0o600


def test_iol_saved_start_boots_selected_older_point_after_a_b_captures(saved_runtime):
    work_dir, source, node = saved_runtime
    native = work_dir / "nvram_00001"
    native.write_bytes(b"config-a")
    point_a = _capture_iol_point(work_dir, source, node, "a")
    native.write_bytes(b"config-b")
    _capture_iol_point(work_dir, source, node, "b")
    NvramRecoveryStore(work_dir).activate(point_a["name"])

    saved = IolLauncher._read_saved_snapshot(work_dir, set())

    assert saved.application_id == 1
    assert saved.nvram == b"config-a"
    materialized = IolLauncher._materialize_saved_work(work_dir, saved)
    assert (materialized / "nvram_00001").read_bytes() == b"config-a"
    assert native.read_bytes() == b"config-b"


def test_iol_saved_start_rejects_active_point_with_wrong_runtime_family(saved_runtime):
    work_dir, source, node = saved_runtime
    (work_dir / "nvram_00001").write_bytes(b"legacy")
    IolLauncher.capture_snapshot(work_dir, source)
    dynamips_node = {"id": 1, "name": "R1", "type": "dynamips", "template": "c3725", "image": "c3725.bin"}
    manifest = {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": "20261224T120000Z-dynamips.tar",
        "label": "dynamips",
        "captured_at": "2026-12-24T12:00:00Z",
        "legacy_source": False,
        "lab_id": "lab-a",
        "node": dynamips_node,
        "runtime": {"platform": "c3725", "application_id": None, "vm_name": "nv_lab_n1", "vm_id": None},
        "files": [{
            "name": "c3725_nv_lab_n1_rom",
            "member": "files/c3725_nv_lab_n1_rom",
            "component": "rom",
            "bytes": 1,
            "sha256": hashlib.sha256(b"r").hexdigest(),
        }],
    }
    store = NvramRecoveryStore(work_dir)
    store.publish(
        manifest["name"], manifest, (NativeComponent("c3725_nv_lab_n1_rom", "rom", b"r"),)
    )
    store.activate(manifest["name"])

    with pytest.raises(IolError, match="Saved mode"):
        IolLauncher._read_saved_snapshot(work_dir, set())


def test_iol_saved_start_rejects_active_point_with_malformed_iol_identity(saved_runtime):
    work_dir, source, node = saved_runtime
    (work_dir / "nvram_00001").write_bytes(b"legacy")
    IolLauncher.capture_snapshot(work_dir, source)
    oversized = dict(node, type="iou")
    manifest = {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": "20261224T120000Z-iou.tar",
        "label": "iou",
        "captured_at": "2026-12-24T12:00:00Z",
        "legacy_source": False,
        "lab_id": "lab-a",
        "node": oversized,
        "runtime": {"platform": None, "application_id": 99999, "vm_name": None, "vm_id": None},
        "files": [{
            "name": "nvram_99999",
            "member": "files/nvram_99999",
            "component": "nvram",
            "bytes": 1,
            "sha256": hashlib.sha256(b"g").hexdigest(),
        }],
    }
    store = NvramRecoveryStore(work_dir)
    store.publish(manifest["name"], manifest, (NativeComponent("nvram_99999", "nvram", b"g"),))
    store.activate(manifest["name"])

    with pytest.raises(IolError, match="Saved mode"):
        IolLauncher._read_saved_snapshot(work_dir, set())


def test_iol_invalid_active_pointer_never_uses_legacy(saved_runtime):
    work_dir, source, node = saved_runtime
    (work_dir / "nvram_00001").write_bytes(b"legacy")
    IolLauncher.capture_snapshot(work_dir, source)
    store = NvramRecoveryStore(work_dir)
    store.root.mkdir(parents=True)
    store.pointer.write_text("{}", encoding="utf-8")
    with pytest.raises(IolError, match="Saved mode"):
        IolLauncher._read_saved_snapshot(work_dir, set())


def test_iol_invalid_active_archive_never_uses_legacy(saved_runtime):
    work_dir, source, node = saved_runtime
    (work_dir / "nvram_00001").write_bytes(b"legacy")
    IolLauncher.capture_snapshot(work_dir, source)
    point = _capture_iol_point(work_dir, source, node, "a")
    store = NvramRecoveryStore(work_dir)
    (store.points / point["name"]).write_bytes(b"garbage")

    with pytest.raises(IolError, match="Saved mode"):
        IolLauncher._read_saved_snapshot(work_dir, set())


def test_iol_saved_start_active_id_conflict_keeps_specific_error(saved_runtime):
    work_dir, source, node = saved_runtime
    (work_dir / "nvram_00007").write_bytes(b"config-a")
    _capture_iol_point(work_dir, source, node, "a")

    with pytest.raises(IolError, match="application ID 7, which is in use"):
        IolLauncher._read_saved_snapshot(work_dir, {7})


def test_iol_saved_start_read_closes_verified_point_handle(saved_runtime, monkeypatch):
    work_dir, source, node = saved_runtime
    (work_dir / "nvram_00001").write_bytes(b"config-a")
    _capture_iol_point(work_dir, source, node, "a")
    opened = []
    original = NvramRecoveryStore.open_active

    def tracking_open_active(self):
        point = original(self)
        if point is not None:
            opened.append(point)
        return point

    monkeypatch.setattr(NvramRecoveryStore, "open_active", tracking_open_active)

    saved = IolLauncher._read_saved_snapshot(work_dir, set())

    assert saved.nvram == b"config-a"
    assert opened
    assert all(point.handle.closed for point in opened)


def test_iol_saved_start_materialize_failure_cleans_private_workspace(saved_runtime, monkeypatch):
    work_dir, source, node = saved_runtime
    (work_dir / "nvram_00001").write_bytes(b"config-a")
    _capture_iol_point(work_dir, source, node, "a")
    saved = IolLauncher._read_saved_snapshot(work_dir, set())
    real_open = os.open

    def refuse_native_write(path, flags, *args, **kwargs):
        if Path(path).name.startswith("nvram_") and flags & os.O_WRONLY:
            raise OSError("native write refused")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", refuse_native_write)

    with pytest.raises(OSError, match="native write refused"):
        IolLauncher._materialize_saved_work(work_dir, saved)
    assert list(work_dir.glob(".saved-*")) == []


def test_iol_legacy_only_saved_start_keeps_legacy_behavior(saved_runtime):
    work_dir, source, node = saved_runtime
    (work_dir / "nvram_00001").write_bytes(b"legacy")
    IolLauncher.capture_snapshot(work_dir, source)

    saved = IolLauncher._read_saved_snapshot(work_dir, set())
    materialized = IolLauncher._materialize_saved_work(work_dir, saved)

    assert saved.application_id == 1
    assert saved.nvram is None
    assert (materialized / "nvram_00001").read_bytes() == b"legacy"
    assert not (work_dir / "nvram-recovery").exists()


def test_iol_saved_start_boots_selected_common_point_end_to_end(monkeypatch, tmp_path):
    fixture = _iol_launch_fixture(monkeypatch, tmp_path)
    selected = fixture.work_dir / "nvram_00007"
    selected.write_bytes(b"selected-a")
    node = {"id": 1, "name": "R1", "type": "iol", "template": "router", "image": "router.bin"}
    _capture_iol_point(fixture.work_dir, IolSource(), node, "a")
    selected.unlink()

    record = fixture.start(set(), config="Saved")

    assert record.application_id == 7
    assert record.owned_work
    assert image_command(fixture.popen_calls[1][0])[-1] == "7"
    work = Path(record.work_dir)
    assert work.parent == fixture.work_dir
    assert work != fixture.work_dir
    assert (work / "nvram_00007").read_bytes() == b"selected-a"
    assert not (fixture.work_dir / "iol-snapshot.tar").exists()


def test_iol_ordinary_start_never_opens_recovery_store(monkeypatch, tmp_path):
    fixture = _iol_launch_fixture(monkeypatch, tmp_path)
    fixture.native_path.write_bytes(b"native-state")
    instantiations = []
    real_store = NvramRecoveryStore

    class SpyStore(real_store):
        def __init__(self, work_dir):
            instantiations.append(Path(work_dir))
            super().__init__(work_dir)

    monkeypatch.setattr("app.services.runtime.iol.NvramRecoveryStore", SpyStore)

    record = fixture.start(set())

    assert record.application_id == fixture.preferred_id
    assert Path(record.work_dir) == fixture.work_dir
    assert instantiations == []


def test_iol_saved_start_fails_closed_when_store_root_is_a_regular_file(saved_runtime):
    work_dir, source, node = saved_runtime
    (work_dir / "nvram_00001").write_bytes(b"legacy")
    IolLauncher.capture_snapshot(work_dir, source)
    (work_dir / "nvram-recovery").write_bytes(b"junk")

    with pytest.raises(IolError, match="Saved mode"):
        IolLauncher._read_saved_snapshot(work_dir, set())
    assert list(work_dir.glob(".saved-*")) == []


def test_iol_saved_start_falls_back_to_legacy_when_store_root_has_no_pointer(saved_runtime):
    work_dir, source, node = saved_runtime
    (work_dir / "nvram_00001").write_bytes(b"legacy")
    IolLauncher.capture_snapshot(work_dir, source)
    NvramRecoveryStore(work_dir).root.mkdir(mode=0o700)

    saved = IolLauncher._read_saved_snapshot(work_dir, set())
    materialized = IolLauncher._materialize_saved_work(work_dir, saved)

    assert saved.application_id == 1
    assert saved.nvram is None
    assert (materialized / "nvram_00001").read_bytes() == b"legacy"


_DYNAMIPS_NODE = {
    "id": 1,
    "name": "R1",
    "type": "dynamips",
    "template": "c3725",
    "image": "c3725.bin",
}


def _dynamips_capture(work_dir, vm_root, vm_name, node, label, vm_id=None):
    source = DynamipsSource(platform="c3725", vm_name=vm_name, vm_id=vm_id)
    adapter = DynamipsNvramAdapter(work_dir, vm_root, source)
    return NvramRecoveryEngine(work_dir, "lab-a", node, adapter).capture(label)


def _write_dynamips_native(vm_root, vm_name, rom=b"rom-a", nvram=None, rommon_vars=None):
    (vm_root / f"c3725_{vm_name}_rom").write_bytes(rom)
    if nvram is not None:
        (vm_root / f"c3725_{vm_name}_nvram").write_bytes(nvram)
    if rommon_vars is not None:
        (vm_root / f"c3725_{vm_name}_rommon_vars").write_bytes(rommon_vars)


def test_dynamips_materialize_uses_selected_components_under_current_vm_name(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    old_name = "nv_oldlab_n1"
    (vm_root / f"c3725_{old_name}_rom").write_bytes(b"rom-a")
    source = DynamipsSource(platform="c3725", vm_name=old_name)
    adapter = DynamipsNvramAdapter(tmp_path, vm_root, source)
    node = {"id": 1, "name": "R1", "type": "dynamips", "template": "c3725", "image": "c3725.bin"}
    NvramRecoveryEngine(tmp_path, "lab-a", node, adapter).capture("a")
    saved = DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name="nv_newlab_n1")
    assert (saved / "c3725_nv_newlab_n1_rom").read_bytes() == b"rom-a"


def test_dynamips_materialize_carries_all_components_to_current_vm_name(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    old_name = "nv_oldlab_n1"
    _write_dynamips_native(
        vm_root, old_name, rom=b"rom-a", nvram=b"nvram-a", rommon_vars=b"vars-a"
    )
    _dynamips_capture(tmp_path, vm_root, old_name, _DYNAMIPS_NODE, "a")

    saved = DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name="nv_newlab_n1")

    assert saved.parent == tmp_path
    assert saved.name.startswith(".dynamips-saved-")
    for suffix, payload in (("rom", b"rom-a"), ("nvram", b"nvram-a"), ("rommon_vars", b"vars-a")):
        target = saved / f"c3725_nv_newlab_n1_{suffix}"
        assert target.read_bytes() == payload
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    # The archived source files keep their original identity and bytes.
    assert (vm_root / f"c3725_{old_name}_rom").read_bytes() == b"rom-a"
    assert (tmp_path / "nvram-recovery").is_dir()


def test_dynamips_materialize_boots_selected_older_point_after_a_b_captures(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    _write_dynamips_native(vm_root, vm_name, rom=b"rom-a")
    point_a = _dynamips_capture(tmp_path, vm_root, vm_name, _DYNAMIPS_NODE, "a")
    _write_dynamips_native(vm_root, vm_name, rom=b"rom-b")
    _dynamips_capture(tmp_path, vm_root, vm_name, _DYNAMIPS_NODE, "b")
    NvramRecoveryStore(tmp_path).activate(point_a["name"])

    saved = DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name=vm_name)

    assert (saved / f"c3725_{vm_name}_rom").read_bytes() == b"rom-a"
    # The current native state is neither read nor rewritten.
    assert (vm_root / f"c3725_{vm_name}_rom").read_bytes() == b"rom-b"


def test_dynamips_materialize_rejects_selected_platform_mismatch(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    _write_dynamips_native(vm_root, vm_name, rom=b"rom-a")
    _dynamips_capture(tmp_path, vm_root, vm_name, _DYNAMIPS_NODE, "a")
    # A legacy snapshot for the requested platform must not bypass the mismatch.
    other_root = tmp_path / "vm-c7200"
    other_root.mkdir()
    (other_root / f"c7200_{vm_name}_nvram").write_bytes(b"nvram-c")
    DynamipsSnapshotStore.capture(
        tmp_path, vm_root=other_root, platform="c7200", vm_name=vm_name
    )

    with pytest.raises(
        DynamipsSnapshotError, match="captured for platform c3725, not c7200"
    ):
        DynamipsSnapshotStore.materialize(tmp_path, platform="c7200", vm_name=vm_name)

    assert list(tmp_path.glob(".dynamips-saved-*")) == []
    assert (vm_root / f"c3725_{vm_name}_rom").read_bytes() == b"rom-a"


def _publish_iol_point(work_dir, node):
    manifest = {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": "20261224T120000Z-iol.tar",
        "label": "iol",
        "captured_at": "2026-12-24T12:00:00Z",
        "legacy_source": False,
        "lab_id": "lab-a",
        "node": node,
        "runtime": {"platform": None, "application_id": 1, "vm_name": None, "vm_id": None},
        "files": [{
            "name": "nvram_00001",
            "member": "files/nvram_00001",
            "component": "nvram",
            "bytes": 1,
            "sha256": hashlib.sha256(b"g").hexdigest(),
        }],
    }
    store = NvramRecoveryStore(work_dir)
    store.publish(manifest["name"], manifest, (NativeComponent("nvram_00001", "nvram", b"g"),))
    store.activate(manifest["name"])
    return store


def _capture_legacy_dynamips_snapshot(work_dir, vm_root, vm_name):
    _write_dynamips_native(vm_root, vm_name, rom=b"legacy-rom")
    DynamipsSnapshotStore.capture(work_dir, vm_root=vm_root, platform="c3725", vm_name=vm_name)


def test_dynamips_materialize_rejects_wrong_runtime_family(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    _capture_legacy_dynamips_snapshot(tmp_path, vm_root, vm_name)
    iol_node = {"id": 1, "name": "R1", "type": "iol", "template": "router", "image": "router.bin"}
    _publish_iol_point(tmp_path, iol_node)

    with pytest.raises(DynamipsSnapshotError, match="Saved mode"):
        DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name=vm_name)

    assert list(tmp_path.glob(".dynamips-saved-*")) == []
    assert (vm_root / f"c3725_{vm_name}_rom").read_bytes() == b"legacy-rom"


def test_dynamips_materialize_rejects_malformed_component_identity(tmp_path, monkeypatch):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    _capture_legacy_dynamips_snapshot(tmp_path, vm_root, vm_name)
    # Relax the store-side runtime check so the malformed identity reaches
    # the Saved materialization, which must refuse it on its own.
    monkeypatch.setattr(
        "app.services.runtime.nvram_recovery._validate_runtime", lambda manifest: None
    )
    manifest = {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": "20261224T120000Z-dynamips.tar",
        "label": "bad",
        "captured_at": "2026-12-24T12:00:00Z",
        "legacy_source": False,
        "lab_id": "lab-a",
        "node": dict(_DYNAMIPS_NODE),
        "runtime": {"platform": "c3725", "application_id": None, "vm_name": vm_name, "vm_id": None},
        "files": [{
            "name": f"c3725_{vm_name}_disk0",
            "member": f"files/c3725_{vm_name}_disk0",
            "component": "disk0",
            "bytes": 1,
            "sha256": hashlib.sha256(b"d").hexdigest(),
        }],
    }
    store = NvramRecoveryStore(tmp_path)
    store.publish(
        manifest["name"],
        manifest,
        (NativeComponent(f"c3725_{vm_name}_disk0", "disk0", b"d"),),
    )
    store.activate(manifest["name"])

    with pytest.raises(DynamipsSnapshotError, match="Saved mode"):
        DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name=vm_name)

    assert list(tmp_path.glob(".dynamips-saved-*")) == []
    assert (vm_root / f"c3725_{vm_name}_rom").read_bytes() == b"legacy-rom"


def test_dynamips_materialize_invalid_pointer_never_uses_legacy(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    _capture_legacy_dynamips_snapshot(tmp_path, vm_root, vm_name)
    store = NvramRecoveryStore(tmp_path)
    store.root.mkdir(parents=True)
    store.pointer.write_text("{}", encoding="utf-8")

    with pytest.raises(DynamipsSnapshotError, match="Saved mode"):
        DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name=vm_name)

    assert list(tmp_path.glob(".dynamips-saved-*")) == []
    assert (vm_root / f"c3725_{vm_name}_rom").read_bytes() == b"legacy-rom"


def test_dynamips_materialize_corrupt_archive_never_uses_legacy(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    _capture_legacy_dynamips_snapshot(tmp_path, vm_root, vm_name)
    point = _dynamips_capture(tmp_path, vm_root, vm_name, _DYNAMIPS_NODE, "a")
    store = NvramRecoveryStore(tmp_path)
    (store.points / point["name"]).write_bytes(b"garbage")

    with pytest.raises(DynamipsSnapshotError, match="Saved mode"):
        DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name=vm_name)

    assert list(tmp_path.glob(".dynamips-saved-*")) == []
    assert (vm_root / f"c3725_{vm_name}_rom").read_bytes() == b"legacy-rom"


def test_dynamips_materialize_fails_closed_when_store_root_is_not_a_directory(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    _capture_legacy_dynamips_snapshot(tmp_path, vm_root, vm_name)
    (tmp_path / "nvram-recovery").write_bytes(b"junk")

    with pytest.raises(DynamipsSnapshotError, match="Saved mode"):
        DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name=vm_name)

    assert list(tmp_path.glob(".dynamips-saved-*")) == []
    assert (vm_root / f"c3725_{vm_name}_rom").read_bytes() == b"legacy-rom"


def test_dynamips_materialize_absent_store_root_uses_legacy_without_creating_store(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    _capture_legacy_dynamips_snapshot(tmp_path, vm_root, vm_name)

    saved = DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name=vm_name)

    assert (saved / f"c3725_{vm_name}_rom").read_bytes() == b"legacy-rom"
    assert not (tmp_path / "nvram-recovery").exists()


def test_dynamips_materialize_root_without_pointer_falls_back_to_legacy(tmp_path):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    _capture_legacy_dynamips_snapshot(tmp_path, vm_root, vm_name)
    NvramRecoveryStore(tmp_path).root.mkdir(mode=0o700)

    saved = DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name=vm_name)

    assert (saved / f"c3725_{vm_name}_rom").read_bytes() == b"legacy-rom"


def test_dynamips_materialize_closes_verified_point_handle(tmp_path, monkeypatch):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    _write_dynamips_native(vm_root, vm_name, rom=b"rom-a")
    _dynamips_capture(tmp_path, vm_root, vm_name, _DYNAMIPS_NODE, "a")
    opened = []
    original = NvramRecoveryStore.open_active

    def tracking_open_active(self):
        point = original(self)
        if point is not None:
            opened.append(point)
        return point

    monkeypatch.setattr(NvramRecoveryStore, "open_active", tracking_open_active)

    saved = DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name=vm_name)

    assert (saved / f"c3725_{vm_name}_rom").read_bytes() == b"rom-a"
    assert opened
    assert all(point.handle.closed for point in opened)


def test_dynamips_materialize_write_failure_removes_partial_workspace(tmp_path, monkeypatch):
    vm_root = tmp_path / "vm"
    vm_root.mkdir()
    vm_name = "nv_lab_n1"
    _write_dynamips_native(vm_root, vm_name, rom=b"rom-a", nvram=b"nvram-a")
    _dynamips_capture(tmp_path, vm_root, vm_name, _DYNAMIPS_NODE, "a")
    real_open = os.open

    def refuse_component_write(path, flags, *args, **kwargs):
        if Path(path).name.startswith("c3725_") and flags & os.O_WRONLY:
            raise OSError("component write refused")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", refuse_component_write)

    with pytest.raises(DynamipsSnapshotError, match="No valid Dynamips snapshot"):
        DynamipsSnapshotStore.materialize(tmp_path, platform="c3725", vm_name=vm_name)
    assert list(tmp_path.glob(".dynamips-saved-*")) == []
    # The current native source is unchanged.
    assert (vm_root / f"c3725_{vm_name}_rom").read_bytes() == b"rom-a"
    assert (vm_root / f"c3725_{vm_name}_nvram").read_bytes() == b"nvram-a"


# -- NodeRuntimeService local orchestration (#796 task 9) -------------------


@pytest.fixture()
def iol_service_env(monkeypatch, tmp_path):
    labs_dir = tmp_path / "labs"
    images_dir = tmp_path / "images"
    runtime_dir = tmp_path / "runtime"
    for directory in (labs_dir, images_dir, runtime_dir):
        directory.mkdir()
    settings = SimpleNamespace(
        LABS_DIR=labs_dir,
        IMAGES_DIR=images_dir,
        TMP_DIR=runtime_dir,
        DOCKER_HOST="unix:///unused",
    )
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.html5_service.get_settings", lambda: settings)
    image = tmp_path / "iol-fixture.bin"
    image.write_bytes(b"not an emulator")
    lab_data = {
        "schema": 2,
        "id": "lab-nvram-service",
        "meta": {"name": "svc", "revision": 11},
        "nodes": {
            "7": {
                "id": 7,
                "name": "iol-7",
                "type": "iol",
                "template": "iol-router",
                "image": str(image),
                "console": "telnet",
                "ram": 1024,
                "ethernet": 4,
                "interfaces": [],
                "extras": {"nvram": 1024},
            }
        },
        "networks": {},
        "links": [],
    }
    work_dir = runtime_dir / lab_data["id"] / "7"
    work_dir.mkdir(parents=True)
    application_id = IolLauncher.application_id(lab_data["id"], 7, set())
    native_path = work_dir / f"nvram_{application_id:05d}"
    native_path.write_bytes(b"config-a")
    NodeRuntimeService.reset_registry()
    service = NodeRuntimeService()
    yield SimpleNamespace(
        application_id=application_id,
        lab_data=lab_data,
        native_path=native_path,
        service=service,
        settings=settings,
        work_dir=work_dir,
    )
    NodeRuntimeService.reset_registry()


def _service_tar_single_payload(handle) -> bytes:
    with tarfile.open(fileobj=handle, mode="r:") as archive:
        member = next(m for m in archive.getmembers() if m.name != "manifest.json")
        return archive.extractfile(member).read()


def _service_dyn_rom_payload(handle) -> bytes:
    with tarfile.open(fileobj=handle, mode="r:") as archive:
        member = next(m for m in archive.getmembers() if m.name.endswith("_rom"))
        return archive.extractfile(member).read()


def test_local_service_iol_capture_list_compare_review_restore_open_delete(iol_service_env):
    fx = iol_service_env
    first = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "a")
    fx.native_path.write_bytes(b"config-b")
    second = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "b")

    points = fx.service.list_nvram_recovery_points(fx.lab_data, 7)
    assert [point["name"] for point in points] == [second["name"], first["name"]]
    assert points[0]["active"] is True

    comparison = fx.service.compare_nvram_recovery_points(
        fx.lab_data, 7, first["name"], second["name"]
    )
    assert [(item["component"], item["status"]) for item in comparison["components"]] == [
        ("nvram", "changed")
    ]

    review = fx.service.review_nvram_recovery_restore(fx.lab_data, 7, first["name"])
    assert review["lab_revision"] == 11
    assert review["acknowledge_required"] is False
    restored = fx.service.restore_nvram_recovery_point(
        fx.lab_data, 7, first["name"], review["review_digest"]
    )
    assert restored["outcome"] == "selected"
    assert restored["active"]["name"] == first["name"]

    handle, filename = fx.service.open_nvram_recovery_point(fx.lab_data, 7, first["name"])
    assert filename == f"node-7-nvram-recovery-{first['name']}"
    assert not handle.closed
    with handle:
        assert _service_tar_single_payload(handle) == b"config-a"
    assert handle.closed

    fx.service.delete_nvram_recovery_point(fx.lab_data, 7, second["name"])
    assert [
        point["name"] for point in fx.service.list_nvram_recovery_points(fx.lab_data, 7)
    ] == [first["name"]]


def test_local_service_legacy_capture_creates_versioned_active_point_iol(iol_service_env):
    fx = iol_service_env
    assert fx.service.capture_iol_snapshot(fx.lab_data, 7) is None
    points = fx.service.list_nvram_recovery_points(fx.lab_data, 7)
    assert len(points) == 1
    assert points[0]["active"] is True
    assert points[0]["legacy_source"] is False
    # The stopped-node capture reconciles nothing and publishes no marker.
    assert not (fx.work_dir / ".iol-source.json").exists()

    handle = fx.service.open_iol_snapshot(fx.lab_data, 7)
    with handle:
        assert _service_tar_single_payload(handle) == b"config-a"
    assert not (fx.work_dir / "iol-snapshot.tar").exists()


def test_local_service_running_iol_capture_review_restore_refused_before_mutation(
    iol_service_env, monkeypatch
):
    fx = iol_service_env
    first = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "a")
    monkeypatch.setattr(
        NodeRuntimeService,
        "_cleanup_process",
        staticmethod(lambda pid, expected=None: SimpleNamespace(pid=pid) if pid else None),
    )
    fx.service._registry[fx.service._key(fx.lab_data["id"], 7)] = {
        "lab_id": fx.lab_data["id"],
        "node_id": 7,
        "kind": "iol",
        "state": "running",
        "pid": 4321,
        "pid_create_time": 5.0,
    }

    with pytest.raises(NvramRecoveryError) as excinfo:
        fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "b")
    assert excinfo.value.code == "node_running"
    with pytest.raises(NvramRecoveryError) as excinfo:
        fx.service.review_nvram_recovery_restore(fx.lab_data, 7, first["name"])
    assert excinfo.value.code == "node_running"
    with pytest.raises(NvramRecoveryError) as excinfo:
        fx.service.restore_nvram_recovery_point(fx.lab_data, 7, first["name"], "digest")
    assert excinfo.value.code == "node_running"

    points = fx.service.list_nvram_recovery_points(fx.lab_data, 7)
    assert [point["name"] for point in points] == [first["name"]]
    assert points[0]["active"] is True


@pytest.mark.parametrize("flag", ["lab_cleanup_pending", "iol_start_incomplete"])
def test_local_service_iol_pending_cleanup_and_incomplete_start_refused(iol_service_env, flag):
    fx = iol_service_env
    first = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "a")
    fx.service._registry[fx.service._key(fx.lab_data["id"], 7)] = {
        "lab_id": fx.lab_data["id"],
        "node_id": 7,
        "kind": "iol",
        "state": "stopped",
        "pid": None,
        flag: True,
    }

    with pytest.raises(NvramRecoveryError):
        fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "b")
    with pytest.raises(NvramRecoveryError):
        fx.service.review_nvram_recovery_restore(fx.lab_data, 7, first["name"])

    points = fx.service.list_nvram_recovery_points(fx.lab_data, 7)
    assert [point["name"] for point in points] == [first["name"]]
    assert points[0]["active"] is True


def test_local_service_iol_capture_publishes_reconciled_source(iol_service_env, monkeypatch):
    fx = iol_service_env
    saved = fx.work_dir / ".saved-abc"
    saved.mkdir()
    (saved / fx.native_path.name).write_bytes(b"saved-config")
    monkeypatch.setattr(NodeRuntimeService, "_cleanup_process", staticmethod(lambda *a: None))
    fx.service._registry[fx.service._key(fx.lab_data["id"], 7)] = {
        "lab_id": fx.lab_data["id"],
        "node_id": 7,
        "kind": "iol",
        "state": "stopped",
        "work_dir": str(saved),
        "application_id": fx.application_id,
        "pid": 4321,
        "pid_create_time": 5.0,
    }

    fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "saved")
    marker = json.loads((fx.work_dir / ".iol-source.json").read_text(encoding="utf-8"))
    assert marker["workspace"] == ".saved-abc"
    assert marker["application_id"] == fx.application_id


def test_local_service_iol_read_operations_never_publish_source(iol_service_env, monkeypatch):
    fx = iol_service_env
    saved = fx.work_dir / ".saved-abc"
    saved.mkdir()
    (saved / fx.native_path.name).write_bytes(b"saved-config")
    monkeypatch.setattr(NodeRuntimeService, "_cleanup_process", staticmethod(lambda *a: None))
    fx.service._registry[fx.service._key(fx.lab_data["id"], 7)] = {
        "lab_id": fx.lab_data["id"],
        "node_id": 7,
        "kind": "iol",
        "state": "stopped",
        "work_dir": str(saved),
        "application_id": fx.application_id,
        "pid": 4321,
        "pid_create_time": 5.0,
    }

    fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "saved")
    marker_before = (fx.work_dir / ".iol-source.json").read_bytes()
    points = fx.service.list_nvram_recovery_points(fx.lab_data, 7)
    review = fx.service.review_nvram_recovery_restore(fx.lab_data, 7, points[0]["name"])
    handle, _ = fx.service.open_nvram_recovery_point(fx.lab_data, 7, points[0]["name"])
    with handle:
        handle.read(1)

    assert (fx.work_dir / ".iol-source.json").read_bytes() == marker_before
    restored = fx.service.restore_nvram_recovery_point(
        fx.lab_data, 7, points[0]["name"], review["review_digest"]
    )
    assert restored["outcome"] == "already_selected"
    assert (fx.work_dir / ".iol-source.json").read_bytes() == marker_before


def test_local_service_restore_selection_does_not_touch_extras_or_markers(iol_service_env):
    fx = iol_service_env
    first = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "a")
    fx.native_path.write_bytes(b"config-b")
    second = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "b")
    extras_before = json.loads(json.dumps(fx.lab_data["nodes"]["7"]["extras"]))

    review = fx.service.review_nvram_recovery_restore(fx.lab_data, 7, first["name"])
    restored = fx.service.restore_nvram_recovery_point(
        fx.lab_data, 7, first["name"], review["review_digest"]
    )
    assert restored["outcome"] == "selected"

    assert fx.lab_data["nodes"]["7"]["extras"] == extras_before
    assert not (fx.work_dir / ".iol-source.json").exists()
    handle, _ = fx.service.open_nvram_recovery_point(fx.lab_data, 7, second["name"])
    with handle:
        handle.read(1)


@pytest.mark.parametrize("node_type", ["qemu", "docker"])
def test_local_service_unsupported_node_types_fail_clearly(iol_service_env, node_type):
    fx = iol_service_env
    fx.lab_data["nodes"]["7"]["type"] = node_type
    with pytest.raises(NvramRecoveryError, match="only for IOL/IOU or Dynamips"):
        fx.service.capture_nvram_recovery_point(fx.lab_data, 7)
    with pytest.raises(NodeRuntimeError, match="only for IOL/IOU nodes"):
        fx.service.capture_iol_snapshot(fx.lab_data, 7)


def test_local_service_remote_history_routes_through_the_cluster(iol_service_env, monkeypatch):
    """A placed node's history executes on its host; the service forwards the
    exact arguments and returns the remote results untouched."""
    fx = iol_service_env
    first = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "a")
    calls = []

    class FakeCluster:
        def nvram_recovery_operation(self, lab_data, entry, action, **kwargs):
            calls.append((action, dict(kwargs)))
            if action == "list":
                return {"points": [{"name": "remote.tar"}]}
            if action == "capture":
                return {"name": "remote.tar"}
            if action == "compare":
                return {"components": []}
            if action == "review":
                return {"review_digest": "f" * 64}
            if action == "restore":
                return {"outcome": "selected"}
            return {"deleted": kwargs["name"]}

        def open_nvram_recovery_point(self, lab_data, entry, name):
            calls.append(("open", {"name": name}))
            return io.BytesIO(b"remote-archive"), f"node-7-nvram-recovery-{name}"

    monkeypatch.setattr(
        NodeRuntimeService,
        "_routed",
        lambda self, lab_data, node_id: {"host_id": "host-1"},
    )
    monkeypatch.setattr(fx.service, "_cluster", lambda: FakeCluster())

    assert fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "b") == {"name": "remote.tar"}
    assert fx.service.list_nvram_recovery_points(fx.lab_data, 7) == [{"name": "remote.tar"}]
    handle, filename = fx.service.open_nvram_recovery_point(fx.lab_data, 7, first["name"])
    with handle:
        assert handle.read() == b"remote-archive"
    assert filename == f"node-7-nvram-recovery-{first['name']}"
    assert fx.service.delete_nvram_recovery_point(fx.lab_data, 7, first["name"]) is None
    assert fx.service.compare_nvram_recovery_points(fx.lab_data, 7, "l", "r") == {"components": []}
    assert fx.service.review_nvram_recovery_restore(fx.lab_data, 7, first["name"]) == {
        "review_digest": "f" * 64
    }
    assert fx.service.restore_nvram_recovery_point(fx.lab_data, 7, first["name"], "f" * 64) == {
        "outcome": "selected"
    }

    assert calls == [
        ("capture", {"label": "b"}),
        ("list", {}),
        ("open", {"name": first["name"]}),
        ("delete", {"name": first["name"]}),
        ("compare", {"left": "l", "right": "r"}),
        ("review", {"name": first["name"], "acknowledge_mismatch": False}),
        ("restore", {
            "name": first["name"], "review_digest": "f" * 64, "acknowledge_mismatch": False,
        }),
    ]


def test_local_service_dynamips_capture_review_restore_open_delete(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.lab_data["meta"]["revision"] = 4
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    first = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "base")
    fx.rom_path.write_bytes(b"changed-state")
    second = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "changed")

    points = fx.service.list_nvram_recovery_points(fx.lab_data, 7)
    assert [point["name"] for point in points] == [second["name"], first["name"]]

    comparison = fx.service.compare_nvram_recovery_points(
        fx.lab_data, 7, first["name"], second["name"]
    )
    assert any(item["status"] == "changed" for item in comparison["components"])

    review = fx.service.review_nvram_recovery_restore(fx.lab_data, 7, first["name"])
    assert review["lab_revision"] == 4
    restored = fx.service.restore_nvram_recovery_point(
        fx.lab_data, 7, first["name"], review["review_digest"]
    )
    assert restored["outcome"] == "selected"

    handle, filename = fx.service.open_nvram_recovery_point(fx.lab_data, 7, first["name"])
    assert filename == f"node-7-nvram-recovery-{first['name']}"
    assert not handle.closed
    with handle:
        assert _service_dyn_rom_payload(handle) == b"default-nvram-state"
    assert handle.closed

    fx.service.delete_nvram_recovery_point(fx.lab_data, 7, second["name"])
    assert [
        point["name"] for point in fx.service.list_nvram_recovery_points(fx.lab_data, 7)
    ] == [first["name"]]


def test_local_service_legacy_dynamips_capture_creates_versioned_active_point(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    assert fx.service.capture_config_snapshot(fx.lab_data, 7) is None

    points = fx.service.list_nvram_recovery_points(fx.lab_data, 7)
    assert len(points) == 1
    assert points[0]["active"] is True
    assert not (fx.work_dir / "dynamips-snapshot.tar").exists()

    handle, filename = fx.service.open_config_snapshot(fx.lab_data, 7)
    assert filename == "node-7-dynamips-snapshot.tar"
    with handle:
        assert _service_dyn_rom_payload(handle) == b"default-nvram-state"


def test_local_service_dynamips_running_capture_refused_before_mutation(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    with pytest.raises(NvramRecoveryError, match="must be stopped"):
        fx.service.capture_nvram_recovery_point(fx.lab_data, 7)
    with pytest.raises(NodeRuntimeError, match="must be stopped"):
        fx.service.capture_config_snapshot(fx.lab_data, 7)
    assert not (fx.work_dir / "nvram-recovery").exists()


def test_local_service_dynamips_read_operations_never_publish_source(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "base")
    marker = fx.work_dir / ".dynamips-source.json"
    assert marker.exists()
    marker_before = marker.read_bytes()

    points = fx.service.list_nvram_recovery_points(fx.lab_data, 7)
    review = fx.service.review_nvram_recovery_restore(fx.lab_data, 7, points[0]["name"])
    handle, _ = fx.service.open_nvram_recovery_point(fx.lab_data, 7, points[0]["name"])
    with handle:
        handle.read(1)

    assert marker.read_bytes() == marker_before
    restored = fx.service.restore_nvram_recovery_point(
        fx.lab_data, 7, points[0]["name"], review["review_digest"]
    )
    assert restored["outcome"] == "already_selected"
    assert marker.read_bytes() == marker_before
    assert fx.lab_data["nodes"]["7"]["extras"] == {
        "platform": "c3725",
        "idlepc": "0x60c09320",
    }


def test_local_service_iol_process_verification_errors_propagate_unchanged(
    iol_service_env, monkeypatch
):
    fx = iol_service_env

    def fail_verify(pid, expected=None):
        raise NodeRuntimeError("Could not verify the node process during cleanup.")

    monkeypatch.setattr(NodeRuntimeService, "_cleanup_process", staticmethod(fail_verify))
    fx.service._registry[fx.service._key(fx.lab_data["id"], 7)] = {
        "lab_id": fx.lab_data["id"],
        "node_id": 7,
        "kind": "iol",
        "state": "running",
        "pid": 4321,
        "pid_create_time": 5.0,
    }

    with pytest.raises(NodeRuntimeError, match="Could not verify the node process"):
        fx.service.capture_nvram_recovery_point(fx.lab_data, 7)
    with pytest.raises(NodeRuntimeError, match="Could not verify the node process"):
        fx.service.capture_iol_snapshot(fx.lab_data, 7)


def test_local_service_dynamips_read_only_operations_make_zero_hypervisor_probes(
    saved_dyn_runtime, monkeypatch
):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    first = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "base")
    fx.rom_path.write_bytes(b"changed-state")
    second = fx.service.capture_nvram_recovery_point(fx.lab_data, 7, "changed")

    probes = []
    monkeypatch.setattr(
        fx.launcher,
        "vm_running_state",
        lambda *args, **kwargs: probes.append(args) or False,
    )

    points = fx.service.list_nvram_recovery_points(fx.lab_data, 7)
    handle, _ = fx.service.open_nvram_recovery_point(fx.lab_data, 7, first["name"])
    with handle:
        handle.read(1)
    comparison = fx.service.compare_nvram_recovery_points(
        fx.lab_data, 7, first["name"], second["name"]
    )
    assert any(item["status"] == "changed" for item in comparison["components"])
    assert [point["name"] for point in points] == [second["name"], first["name"]]
    assert probes == []

    review = fx.service.review_nvram_recovery_restore(fx.lab_data, 7, first["name"])
    assert review["lab_revision"] == 0
    assert probes, "review must still probe the hypervisor liveness"


def test_local_service_legacy_open_messages_preserve_pre_796_wording(iol_service_env):
    fx = iol_service_env
    with pytest.raises(
        NodeRuntimeError,
        match="No valid IOL snapshot is available. Capture a snapshot while the node is stopped",
    ):
        fx.service.open_iol_snapshot(fx.lab_data, 7)


def test_local_service_legacy_dynamips_open_message_preserved(saved_dyn_runtime):
    fx = saved_dyn_runtime
    with pytest.raises(
        NodeRuntimeError,
        match="No valid Dynamips snapshot is available. Capture a snapshot while the node is stopped",
    ):
        fx.service.open_config_snapshot(fx.lab_data, 7)
