import hashlib
import io
import json
import os
import tarfile
from datetime import datetime, timezone

import pytest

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
