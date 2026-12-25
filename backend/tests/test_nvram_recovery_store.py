import pytest

from app.services.runtime.nvram_recovery import (
    NvramRecoveryError,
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
