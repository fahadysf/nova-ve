import hashlib
import io
import json
import os
import shutil
import tarfile
import types

import pytest

from app.services.runtime.nvram_recovery import (
    NvramRecoveryError,
    NvramRecoveryStore,
    NativeComponent,
    validate_manifest,
    validate_point_name,
)


def iol_manifest():
    return {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": "20261224T120000Z-base.tar",
        "label": "base",
        "captured_at": "2026-12-24T12:00:00Z",
        "legacy_source": False,
        "lab_id": "lab-a",
        "node": {"id": 1, "name": "R1", "type": "iol", "template": "iol", "image": "iol.bin"},
        "runtime": {"platform": None, "application_id": 1, "vm_name": None, "vm_id": None},
        "files": [{
            "name": "nvram_00001", "member": "files/nvram_00001", "component": "nvram",
            "bytes": 4, "sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        }],
    }


def dynamips_manifest():
    return {
        "version": 1,
        "kind": "nvram-recovery-point",
        "name": "20261224T120000Z-dyn-base.tar",
        "label": "dyn-base",
        "captured_at": "2026-12-24T12:00:00Z",
        "legacy_source": False,
        "lab_id": "lab-a",
        "node": {"id": 2, "name": "R2", "type": "dynamips", "template": "c3725", "image": "c3725.image"},
        "runtime": {"platform": "c3725", "application_id": None, "vm_name": "nv_lab-a_n2", "vm_id": 2},
        "files": [
            {
                "name": "c3725_nv_lab-a_n2_nvram", "member": "files/c3725_nv_lab-a_n2_nvram",
                "component": "nvram",
                "bytes": 4, "sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
            },
            {
                "name": "c3725_i2_rom", "member": "files/c3725_i2_rom",
                "component": "rom",
                "bytes": 4, "sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
            },
        ],
    }


SHA_TEST = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"


def test_iol_manifest_and_name_validate():
    manifest = iol_manifest()
    validate_point_name(manifest["name"])
    validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


def test_iou_manifest_validates():
    manifest = {**iol_manifest(), "node": {**iol_manifest()["node"], "type": "iou"}}
    validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


def test_dynamips_manifest_validates():
    manifest = dynamips_manifest()
    validate_manifest(manifest, (
        NativeComponent("c3725_nv_lab-a_n2_nvram", "nvram", b"test"),
        NativeComponent("c3725_i2_rom", "rom", b"test"),
    ))


def test_dynamips_manifest_without_vm_id_validates():
    manifest = dynamips_manifest()
    manifest["runtime"]["vm_id"] = None
    manifest["files"] = [manifest["files"][0]]
    validate_manifest(manifest, (NativeComponent("c3725_nv_lab-a_n2_nvram", "nvram", b"test"),))


@pytest.mark.parametrize("name", ["../a.tar", "a/b.tar", "20261224T120000Z Base.tar", "iol-snapshot.tar"])
def test_unsafe_or_legacy_names_are_refused(name):
    with pytest.raises(NvramRecoveryError):
        validate_point_name(name)


@pytest.mark.parametrize("name", [None, 123, "", "base.tar", "20261224T120000.tar", "20261224T120000Z-Base.tar"])
def test_malformed_point_names_are_refused(name):
    with pytest.raises(NvramRecoveryError):
        validate_point_name(name)


def test_unknown_manifest_key_is_refused():
    manifest = {**iol_manifest(), "payload": "not-allowed"}
    with pytest.raises(NvramRecoveryError, match="unknown manifest keys"):
        validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


def test_missing_manifest_key_is_refused():
    manifest = iol_manifest()
    del manifest["label"]
    with pytest.raises(NvramRecoveryError, match="unknown manifest keys"):
        validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


@pytest.mark.parametrize("key,value", [
    ("version", True),
    ("version", 2),
    ("kind", "snapshot"),
    ("name", "iol-snapshot.tar"),
    ("label", ""),
    ("label", "   "),
    ("label", "base\nlabel"),
    ("label", "x" * 65),
    ("label", 7),
    ("captured_at", "not-a-timestamp"),
    ("captured_at", "2026-12-24 12:00:00"),
    ("legacy_source", "yes"),
    ("legacy_source", 1),
    ("lab_id", ""),
    ("lab_id", None),
])
def test_malformed_manifest_scalars_are_refused(key, value):
    manifest = {**iol_manifest(), key: value}
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


@pytest.mark.parametrize("label", [
    "Legacy snapshot",
    "Before Upgrade",
    "before.upgrade_1-test",
    "a" * 64,
    " base ",
])
def test_optional_labels_are_accepted(label):
    manifest = {**iol_manifest(), "label": label}
    validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


@pytest.mark.parametrize("label", [None, "9", "x" * 63])
def test_label_boundaries_are_accepted(label):
    manifest = {**iol_manifest(), "label": label}
    validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


@pytest.mark.parametrize("key,value", [
    ("id", "1"),
    ("id", 0),
    ("id", -1),
    ("id", None),
    ("name", ""),
    ("name", None),
    ("type", ""),
    ("type", None),
    ("template", ""),
    ("template", None),
    ("image", ""),
    ("image", None),
])
def test_malformed_node_identity_is_refused(key, value):
    manifest = iol_manifest()
    manifest["node"] = {**manifest["node"], key: value}
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


@pytest.mark.parametrize("key,value", [
    ("name", "R 1"),
    ("template", "c3725 adventerprise"),
    ("image", "c3725 image.bin"),
])
def test_node_metadata_with_spaces_is_accepted(key, value):
    manifest = iol_manifest()
    manifest["node"] = {**manifest["node"], key: value}
    validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


def test_lab_uuid_identity_is_accepted():
    manifest = {**iol_manifest(), "lab_id": "3f6f8f2e-3f0b-4b6e-9f6a-2f1c4a7d9e01"}
    validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


def test_unknown_node_key_is_refused():
    manifest = iol_manifest()
    manifest["node"] = {**manifest["node"], "extra": "x"}
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


@pytest.mark.parametrize("components", [(), (NativeComponent("nvram_00001", "nvram", b""),)])
def test_empty_components_are_refused(components):
    manifest = iol_manifest()
    manifest["files"] = [] if not components else manifest["files"]
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, components)


def test_component_count_mismatch_is_refused():
    manifest = iol_manifest()
    manifest["files"] = manifest["files"] * 2
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


def test_duplicate_components_are_refused():
    manifest = dynamips_manifest()
    manifest["files"] = [manifest["files"][0], dict(manifest["files"][0], name="c3725_i2_nvram")]
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, (
            NativeComponent("c3725_nv_lab-a_n2_nvram", "nvram", b"test"),
            NativeComponent("c3725_i2_nvram", "nvram", b"test"),
        ))


@pytest.mark.parametrize("field,value", [
    ("name", "nvram_00002"),
    ("member", "nvram_00001"),
    ("component", "rom"),
    ("bytes", 5),
    ("bytes", "4"),
    ("sha256", "0" * 64),
    ("sha256", "not-hex"),
    ("sha256", "AB" * 32),
])
def test_component_metadata_mismatch_is_refused(field, value):
    manifest = iol_manifest()
    manifest["files"] = [dict(manifest["files"][0], **{field: value})]
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


def test_unknown_file_key_is_refused():
    manifest = iol_manifest()
    manifest["files"] = [dict(manifest["files"][0], extra="x")]
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


def test_oversized_component_is_refused():
    manifest = iol_manifest()
    manifest["files"] = [dict(manifest["files"][0], bytes=32 * 1024 * 1024 + 1,
                              sha256="0" * 64)]
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"x" * (32 * 1024 * 1024 + 1)),))


@pytest.mark.parametrize("runtime_override,node_type,files,names", [
    ({"application_id": 0}, "iol", None, None),
    ({"application_id": 100000}, "iol", None, None),
    ({"application_id": "1"}, "iol", None, None),
    ({"application_id": 1.0}, "iol", None, None),
    ({"application_id": None}, "iol", None, None),
    ({"platform": "c3725"}, "iol", None, None),
    ({"vm_name": "nv_a_n1"}, "iol", None, None),
    ({"vm_id": 1}, "iol", None, None),
    (None, "iou", [0, 1], ["nvram_00001", "nvram_00002"]),
])
def test_iol_runtime_identity_is_refused(runtime_override, node_type, files, names):
    manifest = iol_manifest()
    manifest["node"] = {**manifest["node"], "type": node_type}
    if runtime_override:
        manifest["runtime"] = {**manifest["runtime"], **runtime_override}
    if files is not None:
        manifest["files"] = [
            {"name": name, "member": f"files/{name}", "component": "nvram",
             "bytes": 4, "sha256": SHA_TEST}
            for name in names
        ]
    with pytest.raises(NvramRecoveryError):
        natives = (NativeComponent(n, "nvram", b"test") for n in (names or ()))
        validate_manifest(manifest, tuple(natives))


def test_iol_native_name_must_match_application_id():
    manifest = iol_manifest()
    manifest["files"] = [dict(manifest["files"][0], name="nvram_00002", member="files/nvram_00002")]
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, (NativeComponent("nvram_00002", "nvram", b"test"),))


@pytest.mark.parametrize("runtime_override", [
    {"platform": None},
    {"platform": "C3725"},
    {"platform": ""},
    {"platform": 3725},
    {"vm_name": None},
    {"vm_name": "nv bad_n1"},
    {"vm_name": "lab_n1"},
    {"vm_id": 0},
    {"vm_id": "2"},
    {"application_id": 1},
])
def test_dynamips_runtime_identity_is_refused(runtime_override):
    manifest = dynamips_manifest()
    manifest["runtime"] = {**manifest["runtime"], **runtime_override}
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, (
            NativeComponent("c3725_nv_lab-a_n2_nvram", "nvram", b"test"),
            NativeComponent("c3725_i2_rom", "rom", b"test"),
        ))


def test_dynamips_unsupported_component_is_refused():
    manifest = dynamips_manifest()
    manifest["files"] = [dict(manifest["files"][0], component="rommon_vars",
                              name="c3725_nv_lab-a_n2_rommon_vars",
                              member="files/c3725_nv_lab-a_n2_rommon_vars")]
    manifest["runtime"]["vm_id"] = None
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, (NativeComponent("c3725_nv_lab-a_n2_rommon_vars", "rommon_vars", b"test"),))


def test_dynamips_rommon_vars_only_is_refused():
    manifest = dynamips_manifest()
    manifest["files"] = [dict(manifest["files"][0], component="rommon_vars",
                              name="c3725_nv_lab-a_n2_rommon_vars",
                              member="files/c3725_nv_lab-a_n2_rommon_vars")]
    manifest["runtime"]["vm_id"] = None
    components = (NativeComponent("c3725_nv_lab-a_n2_rommon_vars", "rommon_vars", b"test"),)
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, components)


def test_dynamips_native_name_must_match_owners():
    manifest = dynamips_manifest()
    manifest["files"] = [dict(manifest["files"][0], name="c3725_nv_other_n2_nvram",
                              member="files/c3725_nv_other_n2_nvram")]
    manifest["runtime"]["vm_id"] = None
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, (NativeComponent("c3725_nv_other_n2_nvram", "nvram", b"test"),))


def test_unsupported_node_type_is_refused():
    manifest = iol_manifest()
    manifest["node"] = {**manifest["node"], "type": "qemu"}
    with pytest.raises(NvramRecoveryError, match="unsupported"):
        validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


def test_error_exposes_code_and_status():
    error = NvramRecoveryError("invalid_archive", "broken")
    assert error.code == "invalid_archive"
    assert error.status == 400
    assert str(error) == "broken"
    assert isinstance(error, RuntimeError)


def test_legacy_source_must_be_boolean():
    manifest = iol_manifest()
    manifest["legacy_source"] = "false"
    with pytest.raises(NvramRecoveryError):
        validate_manifest(manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


# --- Task 2: store lifecycle, pointer, and deletion ---


def publish(store, name="20261224T120000Z-base.tar"):
    manifest = iol_manifest()
    manifest["name"] = name
    return store.publish(name, manifest, (NativeComponent("nvram_00001", "nvram", b"test"),))


def manifest_bytes(manifest):
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()


def raw_archive(manifest_payload=None, members=()):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:") as archive:
        if manifest_payload is not None:
            info = tarfile.TarInfo("manifest.json")
            info.size = len(manifest_payload)
            info.mode = 0o600
            info.mtime = 0
            archive.addfile(info, io.BytesIO(manifest_payload))
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o600
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def drop_point(tmp_path, name, payload, mode=0o600):
    points = tmp_path / "nvram-recovery" / "points"
    points.mkdir(parents=True, exist_ok=True)
    target = points / name
    target.write_bytes(payload)
    os.chmod(target, mode)
    return target


def write_pointer(tmp_path, payload):
    pointer = tmp_path / "nvram-recovery" / "active.json"
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(pointer, 0o600)
    return pointer


def test_publish_read_activate_list_and_delete(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    assert store.selection() is None
    with store.read(published["name"]) as point:
        assert point.components[0]["sha256"] == published["files"][0]["sha256"]
        assert point.handle.read(1)
    active = store.activate(published["name"])
    assert active["active"] is True
    assert store.selection()["sha256"] == published["sha256"]
    assert store.list()[0]["active"] is True


def test_active_delete_is_refused_and_inactive_delete_works(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    first = publish(store)
    store.activate(first["name"])
    second = iol_manifest()
    second["name"] = "20261224T120100Z-next.tar"
    second["files"][0]["sha256"] = hashlib.sha256(b"next").hexdigest()
    store.publish(second["name"], second, (NativeComponent("nvram_00001", "nvram", b"next"),))
    with pytest.raises(NvramRecoveryError, match="active"):
        store.delete(first["name"])
    store.delete(second["name"])
    assert [item["name"] for item in store.list()] == [first["name"]]


def test_pointer_corruption_does_not_fallback(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    store.activate(published["name"])
    (tmp_path / "nvram-recovery" / "active.json").write_text("{}", encoding="utf-8")
    with pytest.raises(NvramRecoveryError):
        store.open_active()


def test_publish_summary_fields_and_private_layout(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    assert published["name"] == "20261224T120000Z-base.tar"
    assert published["label"] == "base"
    assert published["captured_at"] == "2026-12-24T12:00:00Z"
    assert published["legacy_source"] is False
    assert published["legacy"] is False
    assert published["valid"] is True
    assert published["active"] is False
    assert len(published["sha256"]) == 64
    assert len(published["manifest_sha256"]) == 64
    assert published["files"][0]["sha256"] == SHA_TEST
    assert published["bytes"] == (tmp_path / "nvram-recovery" / "points" / published["name"]).stat().st_size
    assert (tmp_path / "nvram-recovery").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "nvram-recovery" / "points").stat().st_mode & 0o777 == 0o700
    archive_path = tmp_path / "nvram-recovery" / "points" / published["name"]
    assert archive_path.stat().st_mode & 0o777 == 0o600
    with tarfile.open(archive_path, mode="r:") as archive:
        members = archive.getmembers()
        assert [member.name for member in members] == ["manifest.json", "files/nvram_00001"]
        assert all(member.isreg() for member in members)
        assert all(member.mode == 0o600 for member in members)
        assert all(member.mtime == 0 for member in members)


def test_publish_refuses_overwrite(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    first = publish(store)
    with pytest.raises(NvramRecoveryError, match="exist") as excinfo:
        publish(store)
    assert excinfo.value.code == "point_exists"
    assert excinfo.value.status == 409
    with store.read(first["name"]) as point:
        assert point.archive_sha256 == first["sha256"]


def test_publish_refuses_symlink_target(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"victim")
    points = tmp_path / "nvram-recovery" / "points"
    points.mkdir(parents=True)
    os.symlink(victim, points / "20261224T120000Z-base.tar")
    with pytest.raises(NvramRecoveryError, match="exist"):
        publish(store)
    assert victim.read_bytes() == b"victim"


def test_publish_cleans_up_temporary_files_on_readback_failure(tmp_path, monkeypatch):
    store = NvramRecoveryStore(tmp_path)

    def broken_read(name):
        raise RuntimeError("read-back failed")

    monkeypatch.setattr(store, "read", broken_read)
    with pytest.raises(RuntimeError, match="read-back"):
        publish(store)
    points = tmp_path / "nvram-recovery" / "points"
    assert list(points.iterdir()) == []


def test_publish_keeps_existing_points_on_failure(tmp_path, monkeypatch):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)

    def broken_read(name):
        raise RuntimeError("read-back failed")

    monkeypatch.setattr(store, "read", broken_read)
    with pytest.raises(RuntimeError):
        store.publish("20261224T120100Z-next.tar", iol_manifest(), (NativeComponent("nvram_00001", "nvram", b"next"),))
    monkeypatch.undo()
    assert [item["name"] for item in store.list()] == [published["name"]]
    assert store.open_active() is None
    assert list((tmp_path / "nvram-recovery" / "points").glob(".*.tmp")) == []


def test_read_rejects_archive_name_manifest_name_mismatch(tmp_path):
    """A validly signed, hash-consistent archive whose manifest name differs
    from the filename it is read under is refused (#796 spec §4)."""
    manifest = iol_manifest()
    payload = raw_archive(manifest_bytes(manifest), [("files/nvram_00001", b"test")])
    planted = "20261224T120100Z-imposter.tar"
    drop_point(tmp_path, planted, payload)
    store = NvramRecoveryStore(tmp_path)
    with pytest.raises(NvramRecoveryError, match="name") as excinfo:
        store.read(planted)
    assert excinfo.value.code == "invalid_archive"


def test_publish_binds_manifest_name_to_the_filename(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    manifest = iol_manifest()
    manifest["name"] = "20261224T120100Z-other.tar"
    published = store.publish(
        "20261224T120000Z-base.tar",
        manifest,
        (NativeComponent("nvram_00001", "nvram", b"test"),),
    )
    assert published["name"] == "20261224T120000Z-base.tar"
    with store.read(published["name"]) as point:
        assert point.manifest["name"] == published["name"]


def test_read_rejects_payload_before_manifest_member_order(tmp_path):
    manifest = iol_manifest()
    payload = raw_archive(
        None, [("files/nvram_00001", b"test"), ("manifest.json", manifest_bytes(manifest))])
    drop_point(tmp_path, manifest["name"], payload)
    store = NvramRecoveryStore(tmp_path)
    with pytest.raises(NvramRecoveryError, match="member"):
        store.read(manifest["name"])


def test_read_rejects_member_order_mismatch_against_manifest(tmp_path):
    manifest = dynamips_manifest()
    payload = raw_archive(manifest_bytes(manifest), [
        ("files/c3725_i2_rom", b"test"),
        ("files/c3725_nv_lab-a_n2_nvram", b"test"),
    ])
    drop_point(tmp_path, manifest["name"], payload)
    store = NvramRecoveryStore(tmp_path)
    with pytest.raises(NvramRecoveryError, match="invalid"):
        store.read(manifest["name"])


def test_read_rejects_extra_members(tmp_path):
    manifest = iol_manifest()
    payload = raw_archive(manifest_bytes(manifest), [
        ("files/nvram_00001", b"test"),
        ("files/nvram_00002", b"extra"),
    ])
    drop_point(tmp_path, manifest["name"], payload)
    store = NvramRecoveryStore(tmp_path)
    with pytest.raises(NvramRecoveryError):
        store.read(manifest["name"])


def test_read_rejects_non_regular_members(tmp_path):
    manifest = iol_manifest()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:") as archive:
        info = tarfile.TarInfo("manifest.json")
        raw = manifest_bytes(manifest)
        info.size = len(raw)
        archive.addfile(info, io.BytesIO(raw))
        link = tarfile.TarInfo("files/nvram_00001")
        link.type = tarfile.SYMTYPE
        link.linkname = "nvram_00001"
        archive.addfile(link)
    drop_point(tmp_path, manifest["name"], buffer.getvalue())
    store = NvramRecoveryStore(tmp_path)
    with pytest.raises(NvramRecoveryError, match="non-regular"):
        store.read(manifest["name"])


def test_read_rejects_member_digest_mismatch(tmp_path):
    manifest = iol_manifest()
    payload = raw_archive(manifest_bytes(manifest), [("files/nvram_00001", b"evil")])
    drop_point(tmp_path, manifest["name"], payload)
    store = NvramRecoveryStore(tmp_path)
    with pytest.raises(NvramRecoveryError, match="digest|invalid"):
        store.read(manifest["name"])


def test_read_rejects_whole_archive_tampering(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    target = tmp_path / "nvram-recovery" / "points" / published["name"]
    with tarfile.open(target, mode="r:") as archive:
        offset = archive.getmember("files/nvram_00001").offset_data
    tampered = bytearray(target.read_bytes())
    tampered[offset] ^= 0xFF
    target.write_bytes(bytes(tampered))
    with pytest.raises(NvramRecoveryError):
        store.read(published["name"])


def test_read_rejects_oversized_archive(tmp_path):
    drop_point(tmp_path, "20261224T120000Z-base.tar", b"x" * (100 * 1024 * 1024 + 1))
    store = NvramRecoveryStore(tmp_path)
    with pytest.raises(NvramRecoveryError, match="invalid"):
        store.read("20261224T120000Z-base.tar")


def test_read_rejects_oversized_manifest_member(tmp_path):
    payload = raw_archive(b" " * (64 * 1024 + 1), [("files/nvram_00001", b"test")])
    drop_point(tmp_path, "20261224T120000Z-base.tar", payload)
    store = NvramRecoveryStore(tmp_path)
    with pytest.raises(NvramRecoveryError):
        store.read("20261224T120000Z-base.tar")


def test_read_rejects_oversized_component_member(tmp_path):
    manifest = iol_manifest()
    big = b"x" * (32 * 1024 * 1024 + 1)
    manifest["files"] = [dict(manifest["files"][0], bytes=len(big), sha256=hashlib.sha256(big).hexdigest())]
    payload = raw_archive(manifest_bytes(manifest), [("files/nvram_00001", big)])
    drop_point(tmp_path, manifest["name"], payload)
    store = NvramRecoveryStore(tmp_path)
    with pytest.raises(NvramRecoveryError, match="large|size"):
        store.read(manifest["name"])


def test_read_rejects_group_readable_archive(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    os.chmod(tmp_path / "nvram-recovery" / "points" / published["name"], 0o640)
    with pytest.raises(NvramRecoveryError, match="invalid"):
        store.read(published["name"])


def test_read_rejects_symlink_point(tmp_path):
    publish(NvramRecoveryStore(tmp_path))
    points = tmp_path / "nvram-recovery" / "points"
    link = points / "20261224T120100Z-link.tar"
    os.symlink(points / "20261224T120000Z-base.tar", link)
    base_mtime = (0, 1_700_000_000)
    link_mtime = (0, 1_700_000_100)
    os.utime(points / "20261224T120000Z-base.tar", base_mtime)
    os.utime(link, link_mtime, follow_symlinks=False)
    store = NvramRecoveryStore(tmp_path)
    with pytest.raises(NvramRecoveryError):
        store.read("20261224T120100Z-link.tar")
    assert [item["name"] for item in store.list()] == ["20261224T120100Z-link.tar", "20261224T120000Z-base.tar"]
    assert store.list()[0]["valid"] is False


@pytest.mark.parametrize("payload", [
    {"version": 1, "name": "20261224T120000Z-base.tar", "sha256": SHA_TEST, "extra": True},
    {"version": 1, "name": "20261224T120000Z-base.tar"},
    {"version": 2, "name": "20261224T120000Z-base.tar", "sha256": SHA_TEST},
    {"version": 1, "name": "../evil.tar", "sha256": SHA_TEST},
    {"version": 1, "name": "20261224T120000Z-base.tar", "sha256": "zz"},
    {"version": 1, "name": "20261224T120000Z-base.tar", "sha256": SHA_TEST.upper()},
    {"version": 1, "name": 7, "sha256": SHA_TEST},
])
def test_pointer_payloads_are_rejected(tmp_path, payload):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    store.activate(published["name"])
    write_pointer(tmp_path, payload)
    with pytest.raises(NvramRecoveryError, match="selection|invalid"):
        store.open_active()


def test_pointer_symlink_is_rejected(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    store.activate(published["name"])
    pointer = tmp_path / "nvram-recovery" / "active.json"
    pointer.unlink()
    os.symlink(published["name"], pointer)
    with pytest.raises(NvramRecoveryError):
        store.open_active()


def test_pointer_permissive_mode_is_rejected(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    store.activate(published["name"])
    os.chmod(tmp_path / "nvram-recovery" / "active.json", 0o644)
    with pytest.raises(NvramRecoveryError, match="selection|invalid"):
        store.open_active()


def test_pointer_is_private_regular_file(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    store.activate(published["name"])
    pointer = tmp_path / "nvram-recovery" / "active.json"
    info = pointer.lstat()
    assert info.st_mode & 0o777 == 0o600
    assert pointer.read_text(encoding="utf-8") == json.dumps(
        {"version": 1, "name": published["name"], "sha256": published["sha256"]}, sort_keys=True)


def test_active_digest_mismatch_raises(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    store.activate(published["name"])
    replacement = iol_manifest()
    replacement["files"] = [dict(replacement["files"][0], sha256=hashlib.sha256(b"next").hexdigest())]
    drop_point(tmp_path, published["name"], raw_archive(
        manifest_bytes(replacement), [("files/nvram_00001", b"next")]))
    with pytest.raises(NvramRecoveryError, match="digest"):
        store.open_active()


def test_activate_rejects_invalid_point_without_pointer(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    manifest = iol_manifest()
    drop_point(tmp_path, manifest["name"], raw_archive(
        manifest_bytes(manifest), [("files/nvram_00001", b"evil")]))
    with pytest.raises(NvramRecoveryError):
        store.activate(manifest["name"])
    assert not (tmp_path / "nvram-recovery" / "active.json").exists()
    assert store.open_active() is None


def test_list_marks_invalid_points_without_hiding_valid_history(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    drop_point(tmp_path, "20261224T120100Z-corrupt.tar", b"not a tar archive")
    summaries = store.list()
    assert [item["name"] for item in summaries] == ["20261224T120100Z-corrupt.tar", published["name"]]
    assert summaries[1]["valid"] is True
    assert summaries[0]["valid"] is False
    assert summaries[0]["active"] is False
    assert summaries[0]["error"]


def test_list_is_newest_first(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    publish(store)
    second = iol_manifest()
    second["name"] = "20261224T120100Z-next.tar"
    second["files"][0]["sha256"] = hashlib.sha256(b"next").hexdigest()
    store.publish(second["name"], second, (NativeComponent("nvram_00001", "nvram", b"next"),))
    assert [item["name"] for item in store.list()] == [second["name"], "20261224T120000Z-base.tar"]


def test_list_ignores_temporary_and_unrelated_files(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    points = tmp_path / "nvram-recovery" / "points"
    (points / ".20261224T120100Z-next.tar.tmp").write_bytes(b"partial")
    (points / "random-notes.txt").write_bytes(b"notes")
    assert [item["name"] for item in store.list()] == [published["name"]]


def test_read_missing_point_is_point_not_found(tmp_path):
    """A well-formed name with no archive behind it is a 404, not a corrupt
    archive — the reader must not translate the open's FileNotFoundError into
    invalid_archive (#796 final review)."""
    store = NvramRecoveryStore(tmp_path)
    publish(store)
    with pytest.raises(NvramRecoveryError) as excinfo:
        store.read("20261224T120100Z-missing.tar")
    assert excinfo.value.code == "point_not_found"
    assert excinfo.value.status == 404


def test_delete_missing_point_raises(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    publish(store)
    with pytest.raises(NvramRecoveryError) as excinfo:
        store.delete("20261224T120100Z-missing.tar")
    assert excinfo.value.code == "point_not_found"
    assert excinfo.value.status == 404
    assert [item["name"] for item in store.list()] == ["20261224T120000Z-base.tar"]


def test_delete_invalid_point_raises_and_preserves_file(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    manifest = iol_manifest()
    target = drop_point(tmp_path, "20261224T120100Z-bad.tar", raw_archive(
        manifest_bytes(manifest), [("files/nvram_00001", b"evil")]))
    with pytest.raises(NvramRecoveryError):
        store.delete("20261224T120100Z-bad.tar")
    assert target.exists()


def test_delete_refuses_when_pointer_is_corrupt(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    first = publish(store)
    store.activate(first["name"])
    second = iol_manifest()
    second["name"] = "20261224T120100Z-next.tar"
    second["files"][0]["sha256"] = hashlib.sha256(b"next").hexdigest()
    store.publish(second["name"], second, (NativeComponent("nvram_00001", "nvram", b"next"),))
    (tmp_path / "nvram-recovery" / "active.json").write_text("{}", encoding="utf-8")
    with pytest.raises(NvramRecoveryError):
        store.delete(second["name"])
    assert (tmp_path / "nvram-recovery" / "points" / second["name"]).exists()


def test_read_handle_is_owned_and_context_manager_closes_it(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    with store.read(published["name"]) as point:
        assert point.handle.tell() == 0
        assert point.handle.read() != b""
        assert point.handle.tell() != 0
    with pytest.raises(ValueError):
        point.handle.read(1)


def test_point_close_is_idempotent(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    point = store.read(published["name"])
    point.close()
    point.close()
    with pytest.raises(ValueError):
        point.handle.read(1)


def test_selection_returns_verified_active_summary(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    store.activate(published["name"])
    selection = store.selection()
    assert selection["active"] is True
    assert selection["valid"] is True
    assert selection["name"] == published["name"]
    assert selection["sha256"] == published["sha256"]
    assert selection["manifest_sha256"] == published["manifest_sha256"]


# --- Task 2 quality review: typed errors for hostile store state ---


def test_publish_points_symlink_is_typed_and_preserves_target(tmp_path):
    target_dir = tmp_path / "elsewhere"
    target_dir.mkdir()
    (target_dir / "keep.bin").write_bytes(b"keep")
    root = tmp_path / "nvram-recovery"
    root.mkdir()
    os.symlink(target_dir, root / "points", target_is_directory=True)
    store = NvramRecoveryStore(tmp_path)
    with pytest.raises(NvramRecoveryError) as excinfo:
        publish(store)
    assert excinfo.value.code == "store_unavailable"
    assert excinfo.value.status == 409
    assert (target_dir / "keep.bin").read_bytes() == b"keep"
    assert list(target_dir.iterdir()) == [target_dir / "keep.bin"]


def test_publish_stale_temp_collision_is_typed_and_preserves_archive(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    stale = tmp_path / "nvram-recovery" / "points" / ".20261224T120100Z-next.tar.tmp"
    stale.write_bytes(b"stale")
    manifest = iol_manifest()
    manifest["name"] = "20261224T120100Z-next.tar"
    manifest["files"] = [dict(manifest["files"][0], sha256=hashlib.sha256(b"next").hexdigest())]
    with pytest.raises(NvramRecoveryError) as excinfo:
        store.publish(manifest["name"], manifest, (NativeComponent("nvram_00001", "nvram", b"next"),))
    assert excinfo.value.code == "point_exists"
    assert excinfo.value.status == 409
    assert stale.read_bytes() == b"stale"
    assert [item["name"] for item in store.list()] == [published["name"]]


def test_activate_root_symlink_is_typed_and_preserves_pointer(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    root = tmp_path / "nvram-recovery"
    real_root = tmp_path / "real-root"
    os.rename(root, real_root)
    os.symlink(real_root, root, target_is_directory=True)
    with pytest.raises(NvramRecoveryError) as excinfo:
        store.activate(published["name"])
    assert excinfo.value.code == "store_unavailable"
    assert excinfo.value.status == 409
    assert not (real_root / "active.json").exists()
    assert (real_root / "points" / published["name"]).exists()


def test_activate_stale_pointer_temp_collision_is_typed_and_preserves_pointer(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    stale = tmp_path / "nvram-recovery" / ".active.json.tmp"
    stale.write_bytes(b"stale")
    with pytest.raises(NvramRecoveryError) as excinfo:
        store.activate(published["name"])
    assert excinfo.value.code == "store_busy"
    assert excinfo.value.status == 409
    assert stale.read_bytes() == b"stale"
    assert not (tmp_path / "nvram-recovery" / "active.json").exists()
    assert store.selection() is None


def test_pointer_read_cap_cannot_be_bypassed_by_racing_append(tmp_path, monkeypatch):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    payload = json.dumps(
        {"version": 1, "name": published["name"], "sha256": published["sha256"]},
        sort_keys=True) + " " * 5000
    pointer = tmp_path / "nvram-recovery" / "active.json"
    pointer.write_text(payload, encoding="utf-8")
    os.chmod(pointer, 0o600)
    real_fstat = os.fstat

    def racing_fstat(fd):
        info = real_fstat(fd)
        return types.SimpleNamespace(st_mode=info.st_mode, st_size=100)

    monkeypatch.setattr("app.services.runtime.nvram_recovery.os.fstat", racing_fstat)
    with pytest.raises(NvramRecoveryError, match="selection"):
        store.open_active()


def test_list_orders_same_second_points_by_publication_time(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    first = iol_manifest()
    first["name"] = "20261224T120000Z-bbb.tar"
    store.publish(first["name"], first, (NativeComponent("nvram_00001", "nvram", b"test"),))
    second = iol_manifest()
    second["name"] = "20261224T120000Z-aaa.tar"
    store.publish(second["name"], second, (NativeComponent("nvram_00001", "nvram", b"test"),))
    points = tmp_path / "nvram-recovery" / "points"
    older = 1_600_000_000_000_000_000
    os.utime(points / first["name"], ns=(older, older))
    assert [item["name"] for item in store.list()] == [second["name"], first["name"]]


def test_list_orders_equal_mtime_collisions_by_numeric_suffix_newest_first(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    names = []
    for index in range(1, 11):
        data = f"data-{index}".encode()
        manifest = iol_manifest()
        name = "20261224T120000Z-dup.tar" if index == 1 else f"20261224T120000Z-dup-{index}.tar"
        manifest["name"] = name
        manifest["files"] = [dict(
            manifest["files"][0], bytes=len(data), sha256=hashlib.sha256(data).hexdigest()
        )]
        store.publish(name, manifest, (NativeComponent("nvram_00001", "nvram", data),))
        names.append(name)
    points = tmp_path / "nvram-recovery" / "points"
    fixed = 1_700_000_000_000_000_000
    for path in points.iterdir():
        os.utime(path, ns=(fixed, fixed))
    stat_before = {path.name: path.lstat() for path in points.iterdir()}
    summaries = store.list()
    assert [item["name"] for item in summaries] == list(reversed(names))
    for path in points.iterdir():
        info = path.lstat()
        before = stat_before[path.name]
        assert (info.st_mtime_ns, info.st_size) == (before.st_mtime_ns, before.st_size)


# --- Task 13: artifact summaries and temporary-file cleanup (#796) ---------


def test_artifact_summaries_return_one_payload_free_entry_per_point(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    first = publish(store)
    second = iol_manifest()
    second["name"] = "20261224T120100Z-next.tar"
    second["files"][0]["sha256"] = hashlib.sha256(b"next").hexdigest()
    store.publish(second["name"], second, (NativeComponent("nvram_00001", "nvram", b"next"),))

    summaries = store.artifact_summaries()

    assert [item["kind"] for item in summaries] == ["nvram-recovery-point"] * 2
    assert [item["name"] for item in summaries] == [second["name"], first["name"]]
    for item in summaries:
        assert item["valid"] is True
        assert item["bytes"] == (tmp_path / "nvram-recovery" / "points" / item["name"]).stat().st_size
        assert len(item["sha256"]) == 64
        assert set(item) == {"kind", "name", "bytes", "sha256", "valid"}


def test_artifact_summaries_enumerate_without_any_pointer(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    first = publish(store)
    second = iol_manifest()
    second["name"] = "20261224T120100Z-next.tar"
    second["files"][0]["sha256"] = hashlib.sha256(b"next").hexdigest()
    store.publish(second["name"], second, (NativeComponent("nvram_00001", "nvram", b"next"),))

    assert {item["name"] for item in store.artifact_summaries()} == {
        first["name"], second["name"]
    }


def test_artifact_summaries_survive_corrupt_pointer(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    store.activate(published["name"])
    (tmp_path / "nvram-recovery" / "active.json").write_text("{}", encoding="utf-8")

    summaries = store.artifact_summaries()

    assert [item["name"] for item in summaries] == [published["name"]]
    assert summaries[0]["valid"] is True


def test_artifact_summaries_mark_invalid_point_without_hiding_valid(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    corrupt_name = "20261224T120100Z-corrupt.tar"
    target = drop_point(tmp_path, corrupt_name, b"garbage")

    summaries = store.artifact_summaries()

    by_name = {item["name"]: item for item in summaries}
    assert set(by_name) == {published["name"], corrupt_name}
    assert by_name[published["name"]]["valid"] is True
    assert by_name[corrupt_name]["valid"] is False
    assert by_name[corrupt_name]["sha256"] is None
    assert by_name[corrupt_name]["bytes"] == target.stat().st_size
    assert by_name[corrupt_name]["kind"] == "nvram-recovery-point"


def test_artifact_summaries_ignore_unrelated_and_temporary_files(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    points = tmp_path / "nvram-recovery" / "points"
    (points / "notes.txt").write_bytes(b"keep")
    (points / ".20261224T120200Z-stale.tar.tmp").write_bytes(b"partial")
    hidden = points / ".hidden"
    hidden.mkdir()
    (hidden / "20261224T120000Z-base.tar").write_bytes(b"keep")

    summaries = store.artifact_summaries()

    assert [item["name"] for item in summaries] == [published["name"]]


def test_artifact_summaries_return_empty_for_missing_or_symlinked_points(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    assert store.artifact_summaries() == []
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "nvram-recovery"
    root.symlink_to(outside, target_is_directory=True)
    assert store.artifact_summaries() == []


def test_remove_temporary_files_removes_only_exact_recognized_temps(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    published = publish(store)
    root = tmp_path / "nvram-recovery"
    capture_tmp = root / "points" / ".20261224T120200Z-stale.tar.tmp"
    capture_tmp.write_bytes(b"partial")
    pointer_tmp = root / ".active.json.tmp"
    pointer_tmp.write_bytes(b"{}")
    # Same names at the wrong level, non-exact suffixes, and unknown files stay.
    root_level = root / ".20261224T120200Z-stale.tar.tmp"
    root_level.write_bytes(b"keep")
    suffix_x = root / "points" / ".20261224T120200Z-stale.tar.tmpx"
    suffix_x.write_bytes(b"keep")
    unrelated = root / "points" / ".other.tmp"
    unrelated.write_bytes(b"keep")
    nested_dir = root / "scratch"
    nested_dir.mkdir()
    nested_tmp = nested_dir / ".20261224T120200Z-stale.tar.tmp"
    nested_tmp.write_bytes(b"keep")

    removed = store.remove_temporary_files()

    assert set(removed) == {
        f"points/{capture_tmp.name}",
        ".active.json.tmp",
    }
    assert not capture_tmp.exists()
    assert not pointer_tmp.exists()
    assert root_level.read_bytes() == b"keep"
    assert suffix_x.read_bytes() == b"keep"
    assert unrelated.read_bytes() == b"keep"
    assert nested_tmp.read_bytes() == b"keep"
    assert [item["name"] for item in store.list()] == [published["name"]]


def test_remove_temporary_files_leaves_symlinked_temps_and_ignores_symlink_root(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    publish(store)
    root = tmp_path / "nvram-recovery"
    target = tmp_path / "outside-target"
    target.write_bytes(b"keep-me")
    temp_symlink = root / "points" / ".20261224T120200Z-stale.tar.tmp"
    temp_symlink.symlink_to(target)
    assert store.remove_temporary_files() == []
    assert temp_symlink.is_symlink()
    assert target.read_bytes() == b"keep-me"

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".active.json.tmp").write_bytes(b"keep-me")
    shutil.rmtree(root)
    root.symlink_to(outside, target_is_directory=True)
    assert store.remove_temporary_files() == []
    assert (outside / ".active.json.tmp").read_bytes() == b"keep-me"


def test_remove_temporary_files_without_store_is_a_noop(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    assert store.remove_temporary_files() == []
    (tmp_path / "nvram-recovery").write_bytes(b"junk")
    assert store.remove_temporary_files() == []


def test_list_returns_empty_only_when_points_is_absent(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    assert store.list() == []


def test_list_refuses_regular_file_points_path(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    (tmp_path / "nvram-recovery").mkdir(mode=0o700)
    store.points.write_bytes(b"junk-not-a-directory")
    with pytest.raises(NvramRecoveryError) as excinfo:
        store.list()
    assert excinfo.value.code in ("invalid_archive", "store_unavailable")


def test_list_refuses_symlinked_points_path(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    real_points = tmp_path / "real-points"
    real_points.mkdir()
    (tmp_path / "nvram-recovery").mkdir(mode=0o700)
    store.points.symlink_to(real_points)
    with pytest.raises(NvramRecoveryError) as excinfo:
        store.list()
    assert excinfo.value.code in ("invalid_archive", "store_unavailable")


def test_list_refuses_dangling_symlink_points_path(tmp_path):
    store = NvramRecoveryStore(tmp_path)
    (tmp_path / "nvram-recovery").mkdir(mode=0o700)
    store.points.symlink_to(tmp_path / "missing-target")
    with pytest.raises(NvramRecoveryError) as excinfo:
        store.list()
    assert excinfo.value.code in ("invalid_archive", "store_unavailable")
