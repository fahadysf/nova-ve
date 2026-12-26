import hashlib
import io
import json
import os
import tarfile
from datetime import UTC, datetime, timezone

import pytest

from app.services.node_nvram_recovery import NvramRecoveryEngine
from app.services.runtime.dynamips_snapshot import (
    DynamipsSnapshotError,
    DynamipsSnapshotStore,
    DynamipsSource,
)
from app.services.runtime.dynamips_nvram_adapter import DynamipsNvramAdapter
from app.services.runtime.iol import IolLauncher, IolSource
from app.services.runtime.iol_nvram_adapter import IolNvramAdapter
from app.services.runtime.nvram_recovery import (
    MAX_ARCHIVE_BYTES,
    MAX_COMPONENT_BYTES,
    NativeCapture,
    NativeComponent,
    NvramRecoveryError,
    NvramRecoveryStore,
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
