# SPDX-License-Identifier: Apache-2.0

"""Tests for QEMU 7-bus multi-disk discovery, slot pools, overlay migration, and bootindex."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services.image_library_service import ImageLibraryService
from app.services.node_runtime_service import (
    NodeRuntimeError,
    NodeRuntimeService,
    _dir_tree_bytes,
    discover_qemu_media,
    has_valid_qemu_media,
)
from app.services.template_service import TemplateService


def _touch_qcow2(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"QFI\xfb" + b"\x00" * 64)


def _service(tmp_path: Path) -> NodeRuntimeService:
    svc = NodeRuntimeService.__new__(NodeRuntimeService)
    svc.settings = SimpleNamespace(
        IMAGES_DIR=tmp_path / "images",
        TMP_DIR=tmp_path / "tmp",
        LABS_DIR=tmp_path / "labs",
        TEMPLATES_DIR=tmp_path / "templates",
        USER_TEMPLATES_DIR=None,
        QEMU_BINARY="qemu-system-x86_64",
        QEMU_IMG_BINARY="qemu-img",
        DOCKER_HOST="unix:///var/run/docker.sock",
    )
    svc.runtime_dir = svc.settings.TMP_DIR / "node-runtime"
    svc.runtime_dir.mkdir(parents=True, exist_ok=True)
    return svc


def test_discover_ignores_nonstandard_multiletter_and_all_symlinks(tmp_path: Path) -> None:
    img_dir = tmp_path / "qemu" / "multi"
    _touch_qcow2(img_dir / "hda.qcow2")
    _touch_qcow2(img_dir / "virtioa.qcow2")
    _touch_qcow2(img_dir / "a.qcow2")
    _touch_qcow2(img_dir / "boot.qcow2")
    _touch_qcow2(img_dir / "virtioaa.qcow2")
    (img_dir / "cdrom.iso").symlink_to(img_dir / "hda.qcow2")
    (img_dir / "virtiob.qcow2").symlink_to(img_dir / "hda.qcow2")
    (img_dir / "real.iso").write_bytes(b"\x00" * 16)

    disks, isos = discover_qemu_media(tmp_path, "multi")
    assert [d.filename for d in disks] == ["hda.qcow2", "virtioa.qcow2"]
    assert [p.name for p in isos] == ["real.iso"]


def test_discover_sorts_all_seven_buses_deterministically(tmp_path: Path) -> None:
    img_dir = tmp_path / "qemu" / "all7"
    for name in (
        "megasasa.qcow2",
        "lsib.qcow2",
        "lsia.qcow2",
        "scsia.qcow2",
        "satab.qcow2",
        "sataa.qcow2",
        "virtioa.qcow2",
        "virtidea.qcow2",
        "hdb.qcow2",
        "hda.qcow2",
    ):
        _touch_qcow2(img_dir / name)

    disks, _ = discover_qemu_media(tmp_path, "all7")
    assert [d.filename for d in disks] == [
        "hda.qcow2",
        "hdb.qcow2",
        "virtidea.qcow2",
        "virtioa.qcow2",
        "sataa.qcow2",
        "satab.qcow2",
        "scsia.qcow2",
        "lsia.qcow2",
        "lsib.qcow2",
        "megasasa.qcow2",
    ]


def test_discover_case_collision_raises_listing_both_filenames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    img_dir = tmp_path / "qemu" / "case-clash"
    img_dir.mkdir(parents=True)

    class _FakeEntry:
        def __init__(self, name: str) -> None:
            self.name = name

        def is_symlink(self) -> bool:
            return False

        def is_file(self) -> bool:
            return True

    orig_iterdir = Path.iterdir

    def _mock_iterdir(self: Path):
        if self == img_dir:
            return iter([_FakeEntry("hda.qcow2"), _FakeEntry("HDA.qcow2")])
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _mock_iterdir)
    with pytest.raises(NodeRuntimeError) as exc_info:
        discover_qemu_media(tmp_path, "case-clash")
    msg = str(exc_info.value)
    assert "hda.qcow2" in msg
    assert "HDA.qcow2" in msg


def test_pc_and_q35_sata_7_disks_chunk_6_plus_1_and_q35_never_emits_unit_1(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "sata7"
    for letter in "abcdefg":
        _touch_qcow2(img_dir / f"sata{letter}.qcow2")
    disks, _ = discover_qemu_media(tmp_path / "images", "sata7")
    overlays = [(d, tmp_path / "work" / d.filename) for d in disks]

    pc_args = svc._build_qemu_storage_args(
        machine="pc",
        qemu_version="11.1.3",
        disk_overlays=overlays,
        isos=[],
        effective_boot_order="c",
    )
    pc_joined = " ".join(pc_args)
    assert "ahci,id=ahci0,bus=pci.0,addr=0x10" in pc_joined
    assert "ahci,id=ahci1" in pc_joined
    assert "bus=ahci0.5" in pc_joined
    assert "bus=ahci1.0" in pc_joined
    assert "bootindex=1" in pc_joined

    q35_args = svc._build_qemu_storage_args(
        machine="q35",
        qemu_version="11.1.3",
        disk_overlays=overlays,
        isos=[],
        effective_boot_order="c",
    )
    q35_joined = " ".join(q35_args)
    assert "bus=ide.0,unit=0" in q35_joined
    assert "bus=ide.5,unit=0" in q35_joined
    assert "ahci,id=ahci0" in q35_joined
    assert "bus=ahci0.0,unit=0" in q35_joined
    assert "unit=1" not in q35_joined


def test_q35_hd_sata_and_iso_share_ich9_and_overflow_to_ahci_with_unit_0(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "q35full"
    for name in ("hda.qcow2", "sataa.qcow2", "satab.qcow2", "satac.qcow2", "satad.qcow2", "satae.qcow2"):
        _touch_qcow2(img_dir / name)
    iso = img_dir / "install.iso"
    iso.write_bytes(b"\x00" * 16)
    disks, isos = discover_qemu_media(tmp_path / "images", "q35full")
    overlays = [(d, tmp_path / "work" / d.filename) for d in disks]

    args = svc._build_qemu_storage_args(
        machine="q35",
        qemu_version="11.1.3",
        disk_overlays=overlays,
        isos=isos,
        effective_boot_order="cd",
    )
    joined = " ".join(args)
    assert "ide-hd,bus=ide.0,unit=0" in joined
    assert "ide-hd,bus=ide.1,unit=0" in joined
    assert "ide-hd,bus=ide.5,unit=0" in joined
    assert "ahci,id=ahci0" in joined
    assert "ide-cd,bus=ahci0.0,unit=0,drive=drive-cd-0,id=cd-0,bootindex=2" in joined
    assert "unit=1" not in joined


def test_lsi_8_disks_chunk_7_plus_1_using_scsi_hd_and_skipping_id_7(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "lsi8"
    for letter in "abcdefgh":
        _touch_qcow2(img_dir / f"lsi{letter}.qcow2")
    disks, _ = discover_qemu_media(tmp_path / "images", "lsi8")
    overlays = [(d, tmp_path / "work" / d.filename) for d in disks]

    args = svc._build_qemu_storage_args(
        machine="pc",
        qemu_version="11.1.3",
        disk_overlays=overlays,
        isos=[],
        effective_boot_order="c",
    )
    joined = " ".join(args)
    assert "scsi-disk" not in joined
    assert "lsi,id=lsi0" in joined
    assert "lsi,id=lsi1" in joined
    assert "scsi-hd,bus=lsi0.0,scsi-id=6" in joined
    assert "scsi-hd,bus=lsi1.0,scsi-id=0" in joined
    assert "scsi-id=7" not in joined


def test_scsi_and_megasas_use_scsi_hd(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "scsimega"
    _touch_qcow2(img_dir / "scsia.qcow2")
    _touch_qcow2(img_dir / "megasasb.qcow2")
    disks, _ = discover_qemu_media(tmp_path / "images", "scsimega")
    overlays = [(d, tmp_path / "work" / d.filename) for d in disks]

    args = svc._build_qemu_storage_args(
        machine="pc",
        qemu_version="11.1.3",
        disk_overlays=overlays,
        isos=[],
        effective_boot_order="c",
    )
    joined = " ".join(args)
    assert "virtio-scsi-pci,id=vscsi0" in joined
    assert "scsi-hd,bus=vscsi0.0,scsi-id=0,drive=drive-scsi-0,id=scsi-0,bootindex=1" in joined
    assert "megasas,id=megasas0" in joined
    assert "scsi-hd,bus=megasas0.0,scsi-id=1,drive=drive-megasas-1,id=megasas-1" in joined


def test_virtide_omits_scsi_off_on_qemu_5_plus_and_unknown_only_keeps_on_lt_5(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "vid"
    _touch_qcow2(img_dir / "virtidea.qcow2")
    disks, _ = discover_qemu_media(tmp_path / "images", "vid")
    overlays = [(d, tmp_path / "work" / d.filename) for d in disks]

    assert "scsi=off" not in " ".join(
        svc._build_qemu_storage_args(
            machine="pc", qemu_version="11.1.3", disk_overlays=overlays, isos=[], effective_boot_order="c"
        )
    )
    assert "scsi=off" not in " ".join(
        svc._build_qemu_storage_args(
            machine="pc", qemu_version="unknown", disk_overlays=overlays, isos=[], effective_boot_order="c"
        )
    )
    assert "virtio-blk-pci,scsi=off," in " ".join(
        svc._build_qemu_storage_args(
            machine="pc", qemu_version="4.1.0", disk_overlays=overlays, isos=[], effective_boot_order="c"
        )
    )


def test_hd_slot_above_3_and_pc_ide_pool_full_raise(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "hd5"
    _touch_qcow2(img_dir / "hde.qcow2")
    disks, _ = discover_qemu_media(tmp_path / "images", "hd5")
    with pytest.raises(NodeRuntimeError, match="slot"):
        svc._build_qemu_storage_args(
            machine="pc",
            qemu_version="11.1.3",
            disk_overlays=[(disks[0], tmp_path / "work" / "hde.qcow2")],
            isos=[],
            effective_boot_order="c",
        )

    img_dir2 = tmp_path / "images" / "qemu" / "pcfull"
    for letter in "abcd":
        _touch_qcow2(img_dir2 / f"hd{letter}.qcow2")
    (img_dir2 / "install.iso").write_bytes(b"\x00" * 16)
    disks2, isos2 = discover_qemu_media(tmp_path / "images", "pcfull")
    with pytest.raises(NodeRuntimeError, match="IDE"):
        svc._build_qemu_storage_args(
            machine="pc",
            qemu_version="11.1.3",
            disk_overlays=[(d, tmp_path / "work" / d.filename) for d in disks2],
            isos=isos2,
            effective_boot_order="cd",
        )


def test_bootindex_respects_dc_vs_cd_effective_order(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "iso-test"
    _touch_qcow2(img_dir / "sataa.qcow2")
    iso = img_dir / "install.iso"
    iso.write_bytes(b"\x00" * 64)
    disks, isos = discover_qemu_media(tmp_path / "images", "iso-test")
    overlays = [(d, tmp_path / "work" / d.filename) for d in disks]

    dc_joined = " ".join(
        svc._build_qemu_storage_args(
            machine="pc", qemu_version="11.1.3", disk_overlays=overlays, isos=isos, effective_boot_order="dc"
        )
    )
    assert "ide-cd,bus=ide.1,unit=0,drive=drive-cd-0,id=cd-0,bootindex=1" in dc_joined
    assert "ide-hd,bus=ahci0.0,drive=drive-sata-0,id=sata-0,bootindex=2" in dc_joined

    cd_joined = " ".join(
        svc._build_qemu_storage_args(
            machine="pc", qemu_version="11.1.3", disk_overlays=overlays, isos=isos, effective_boot_order="cd"
        )
    )
    assert "ide-hd,bus=ahci0.0,drive=drive-sata-0,id=sata-0,bootindex=1" in cd_joined
    assert "ide-cd,bus=ide.1,unit=0,drive=drive-cd-0,id=cd-0,bootindex=2" in cd_joined


def test_legacy_single_disk_virtioa_overlay_migrates_atomically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "router"
    base = img_dir / "hda.qcow2"
    _touch_qcow2(base)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    legacy = work_dir / "virtioa.qcow2"
    legacy.write_bytes(b"LEGACY-CONFIG")

    monkeypatch.setattr(svc, "_qcow2_backing_file", lambda _p: str(base))
    disks, isos = discover_qemu_media(tmp_path / "images", "router")
    result = svc._ensure_qemu_overlays(work_dir, {"extras": {}}, disks, isos)
    assert result[0][1] == work_dir / "hda.qcow2"
    assert (work_dir / "hda.qcow2").read_bytes() == b"LEGACY-CONFIG"
    assert not legacy.exists()


@pytest.mark.parametrize(
    ("disk_bus", "expected_filename"),
    [
        ("virtio", "virtioa.qcow2"),
        ("sata", "sataa.qcow2"),
        ("ide", "hda.qcow2"),
        ("scsi", "scsia.qcow2"),
        ("lsi", "lsia.qcow2"),
        ("megasas", "megasasa.qcow2"),
        ("virtide", "virtidea.qcow2"),
    ],
)
def test_pure_iso_blank_install_disk_supports_all_7_buses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk_bus: str, expected_filename: str
) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / f"iso-{disk_bus}"
    img_dir.mkdir(parents=True)
    (img_dir / "setup.iso").write_bytes(b"ISO")
    work_dir = tmp_path / "work" / disk_bus
    work_dir.mkdir(parents=True)

    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)

    def fake_run(cmd, **_kwargs):
        Path(cmd[-2]).write_bytes(b"BLANK-QCOW2")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", fake_run)
    disks, isos = discover_qemu_media(tmp_path / "images", f"iso-{disk_bus}")
    result = svc._ensure_qemu_overlays(work_dir, {"extras": {"disk_bus": disk_bus}}, disks, isos)
    assert len(result) == 1
    assert result[0][0].filename == expected_filename
    assert result[0][1] == work_dir / expected_filename
    assert result[0][1].exists()


def test_filename_bus_ignores_extras_disk_bus_and_preview_is_dry_run(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "pan"
    _touch_qcow2(img_dir / "virtioa.qcow2")
    _touch_qcow2(img_dir / "satab.qcow2")

    lab_data = {
        "id": "lab-preview-multi",
        "nodes": {
            "1": {
                "id": 1,
                "name": "FW1",
                "type": "qemu",
                "image": "pan",
                "console": "telnet",
                "ethernet": 0,
                "extras": {"disk_bus": "ide"},
            }
        },
        "networks": {},
        "links": [],
    }
    with patch("app.services.node_runtime_service.get_settings", return_value=svc.settings), patch(
        "app.services.node_runtime_service.qemu_versions.default_version", return_value="11.1.3"
    ), patch("app.services.node_runtime_service.qemu_versions._cached_binary_version", return_value="11.1.3"):
        preview = svc.qemu_command_preview(lab_data, 1)

    tokens = [entry["token"] for entry in preview["tokens"]]
    joined = " ".join(tokens)
    assert "if=none,id=drive-virtio-0" in joined
    assert "virtio-blk-pci,drive=drive-virtio-0,id=virtioa,bootindex=1" in joined
    assert "ahci,id=ahci0,bus=pci.0,addr=0x10" in joined
    assert "ide-hd,bus=ahci0.1,drive=drive-sata-1,id=sata-1" in joined
    assert not (svc.settings.TMP_DIR / "lab-preview-multi" / "1").exists()


def test_has_valid_qemu_media_and_template_scope_do_not_break_iol_or_dynamips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    images_dir = tmp_path / "images"
    templates_dir = tmp_path / "templates"
    for sub in ("qemu/bad", "qemu/good", "iol/i86bi", "dynamips/c7200"):
        (images_dir / sub).mkdir(parents=True)
    (templates_dir / "qemu").mkdir(parents=True)
    (templates_dir / "iol").mkdir(parents=True)
    (templates_dir / "dynamips").mkdir(parents=True)

    (images_dir / "qemu" / "bad" / "a.qcow2").write_bytes(b"bad")
    (images_dir / "qemu" / "good" / "hda.qcow2").write_bytes(b"good")
    (images_dir / "iol" / "i86bi" / "i86bi.bin").write_bytes(b"iol")
    (images_dir / "dynamips" / "c7200" / "c7200.image").write_bytes(b"dyn")

    assert has_valid_qemu_media(images_dir / "qemu" / "bad") is False
    assert has_valid_qemu_media(images_dir / "qemu" / "good") is True

    settings = SimpleNamespace(
        IMAGES_DIR=images_dir,
        TEMPLATES_DIR=templates_dir,
        USER_TEMPLATES_DIR=None,
        LABS_DIR=tmp_path / "labs",
        TMP_DIR=tmp_path / "tmp",
    )
    settings.LABS_DIR.mkdir()
    settings.TMP_DIR.mkdir()
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.image_library_service.get_settings", lambda: settings)

    tsvc = TemplateService()
    assert tsvc._image_info(images_dir / "qemu" / "bad", template_type="qemu") is None
    assert tsvc._image_info(images_dir / "qemu" / "good", template_type="qemu") is not None
    assert tsvc._image_info(images_dir / "iol" / "i86bi", template_type="iol") is not None
    assert tsvc._image_info(images_dir / "dynamips" / "c7200", template_type="dynamips") is not None

    inv = {item["name"]: item for item in ImageLibraryService()._scan_filesystem_images()}
    assert inv["bad"]["state"] == "missing"
    assert inv["good"]["state"] == "available"
    assert inv["i86bi"]["state"] == "available"
    assert inv["c7200"]["state"] == "available"


def test_disk_usage_aggregates_all_qcow2_and_runtime_recovers_overlay_paths_and_cdrom(tmp_path: Path) -> None:
    work_dir = tmp_path / "tmp" / "lab-du" / "1"
    work_dir.mkdir(parents=True)
    (work_dir / "hda.qcow2").write_bytes(b"x" * (1024 * 1024))
    (work_dir / "satab.qcow2").write_bytes(b"y" * (2 * 1024 * 1024))
    assert _dir_tree_bytes(work_dir) == 3 * 1024 * 1024

    recovered = NodeRuntimeService._runtime_from_qemu_cmdline(
        lab_id="lab-du",
        node_id=1,
        node={"name": "R1", "console": "telnet", "ethernet": 1},
        cmdline=[
            "qemu-system-x86_64",
            "-machine", "type=q35,accel=tcg",
            "-drive", f"file={work_dir / 'hda.qcow2'},if=none,id=drive-hd-0,format=qcow2,cache=writeback",
            "-drive", f"file={work_dir / 'satab.qcow2'},if=none,id=drive-sata-1,format=qcow2,cache=writeback",
            "-drive", "file=/images/qemu/r1/install.iso,if=none,id=drive-cd-0,media=cdrom,readonly=on",
            "-serial", "telnet:0.0.0.0:15000,server,nowait",
            "-qmp", f"unix:{work_dir / 'qmp.sock'},server,nowait",
        ],
        pid=1234,
        create_time=1.0,
    )
    assert recovered["overlay_path"] == str(work_dir / "hda.qcow2")
    assert recovered["overlay_paths"] == [str(work_dir / "hda.qcow2"), str(work_dir / "satab.qcow2")]
    assert recovered["cdrom_path"] == "/images/qemu/r1/install.iso"


def test_legacy_migration_relative_backing_mismatch_and_no_qemu_img_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "router"
    base = img_dir / "hda.qcow2"
    other_base = img_dir / "other.qcow2"
    _touch_qcow2(base)
    _touch_qcow2(other_base)
    disks, isos = discover_qemu_media(tmp_path / "images", "router")

    # 1. Relative backing-filename resolved relative to legacy.parent (work_dir), NOT cwd.
    work_rel = tmp_path / "tmp" / "lab-rel" / "1"
    work_rel.mkdir(parents=True)
    legacy_rel = work_rel / "virtioa.qcow2"
    legacy_rel.write_bytes(b"REL-OVERLAY")
    rel_backing = "../../../images/qemu/router/hda.qcow2"
    monkeypatch.setattr(svc, "_qcow2_backing_file", lambda _p: rel_backing)
    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    monkeypatch.chdir(tmp_path)
    res_rel = svc._ensure_qemu_overlays(work_rel, {"extras": {}}, disks, isos)
    assert res_rel[0][1] == work_rel / "hda.qcow2"
    assert (work_rel / "hda.qcow2").read_bytes() == b"REL-OVERLAY"
    assert not legacy_rel.exists()

    # 2. Mismatched backing file must NOT migrate legacy virtioa.qcow2.
    work_mis = tmp_path / "tmp" / "lab-mis" / "1"
    work_mis.mkdir(parents=True)
    legacy_mis = work_mis / "virtioa.qcow2"
    legacy_mis.write_bytes(b"FOREIGN-OVERLAY")
    monkeypatch.setattr(svc, "_qcow2_backing_file", lambda _p: str(other_base))
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        lambda cmd, **_kw: (Path(cmd[-1]).write_bytes(b"FRESH"), SimpleNamespace(returncode=0, stdout="", stderr=""))[1],
    )
    res_mis = svc._ensure_qemu_overlays(work_mis, {"extras": {}}, disks, isos)
    assert res_mis[0][1] == work_mis / "hda.qcow2"
    assert (work_mis / "hda.qcow2").read_bytes() == b"FRESH"
    assert legacy_mis.exists()

    # 3. No qemu-img fallback: migrates only when no other .qcow2 exists in work_dir.
    monkeypatch.setattr(svc, "_resolve_binary", lambda _b: None)
    monkeypatch.setattr(svc, "_qcow2_backing_file", lambda _p: None)

    work_blocked = tmp_path / "tmp" / "lab-noimg-blocked" / "1"
    work_blocked.mkdir(parents=True)
    (work_blocked / "virtioa.qcow2").write_bytes(b"KEEP-ME")
    (work_blocked / "EXTRA.QCOW2").write_bytes(b"OTHER")
    svc._ensure_qemu_overlays(work_blocked, {"extras": {}}, disks, isos)
    assert (work_blocked / "virtioa.qcow2").exists()

    work_ok = tmp_path / "tmp" / "lab-noimg-ok" / "1"
    work_ok.mkdir(parents=True)
    (work_ok / "virtioa.qcow2").write_bytes(b"MIGRATE-NOIMG")
    svc._ensure_qemu_overlays(work_ok, {"extras": {}}, disks, isos)
    assert (work_ok / "hda.qcow2").read_bytes() == b"MIGRATE-NOIMG"
    assert not (work_ok / "virtioa.qcow2").exists()


def test_effective_boot_order_precedence_and_last_wins() -> None:
    assert NodeRuntimeService._effective_boot_order(
        {"qemu_options": "-boot order=dc", "boot_order": "cd"}, has_iso=True
    ) == "dc"
    assert NodeRuntimeService._effective_boot_order(
        {"qemu_options": "-boot=dc", "boot_order": "cd"}, has_iso=True
    ) == "dc"
    assert NodeRuntimeService._effective_boot_order(
        {"qemu_options": "-boot order=cd -boot order=dc", "boot_order": "cd"}, has_iso=True
    ) == "dc"
    assert NodeRuntimeService._effective_boot_order(
        {"qemu_options": "-boot d", "boot_order": "c"}, has_iso=True
    ) == "d"
    assert NodeRuntimeService._effective_boot_order(
        {"boot_order": "dc"}, has_iso=True
    ) == "dc"
    assert NodeRuntimeService._effective_boot_order({}, has_iso=True) == "cd"
    assert NodeRuntimeService._effective_boot_order({}, has_iso=False) == "c"


def test_ensure_qemu_overlays_empty_media_raises(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    work_dir = tmp_path / "tmp" / "empty"
    work_dir.mkdir(parents=True)
    with pytest.raises(NodeRuntimeError, match="QEMU base image not found"):
        svc._ensure_qemu_overlays(work_dir, {"image": "missing"}, [], [])


def test_runtime_from_qemu_cmdline_recovers_cdrom_arbitrary_key_order() -> None:
    for drive_arg in (
        "if=none,id=drive-cd-0,media=cdrom,readonly=on,file=/images/qemu/r1/boot.iso",
        "media=cdrom,file=/images/qemu/r1/boot.iso,if=none",
    ):
        recovered = NodeRuntimeService._runtime_from_qemu_cmdline(
            lab_id="lab-cd",
            node_id=1,
            node={"name": "R1", "console": "telnet", "ethernet": 0},
            cmdline=["qemu-system-x86_64", "-drive", drive_arg],
            pid=100,
            create_time=1.0,
        )
        assert recovered["cdrom_path"] == "/images/qemu/r1/boot.iso"
        assert recovered["overlay_paths"] == []

    legacy = NodeRuntimeService._runtime_from_qemu_cmdline(
        lab_id="lab-cd",
        node_id=1,
        node={"name": "R1", "console": "telnet", "ethernet": 0},
        cmdline=["qemu-system-x86_64", "-cdrom", "/images/qemu/r1/legacy.iso"],
        pid=100,
        create_time=1.0,
    )
    assert legacy["cdrom_path"] == "/images/qemu/r1/legacy.iso"

    non_drive = NodeRuntimeService._runtime_from_qemu_cmdline(
        lab_id="lab-cd",
        node_id=1,
        node={"name": "R1", "console": "telnet", "ethernet": 0},
        cmdline=[
            "qemu-system-x86_64",
            "-chardev", "file,id=char0,path=/tmp/ignore.qcow2",
            "-object", "secret,id=sec0,file=/tmp/secret.qcow2",
            "-drive=if=none,id=drive-hd-0,file=/tmp/real.qcow2,format=qcow2",
        ],
        pid=100,
        create_time=1.0,
    )
    assert non_drive["overlay_paths"] == ["/tmp/real.qcow2"]
    assert non_drive["cdrom_path"] is None

def test_virtide_uses_passed_qemu_binary_and_rejects_malformed_version_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "vid-bin"
    _touch_qcow2(img_dir / "virtidea.qcow2")
    disks, _ = discover_qemu_media(tmp_path / "images", "vid-bin")
    overlays = [(d, tmp_path / "work" / d.filename) for d in disks]

    seen_binaries: list[str] = []

    def fake_cached_ver(binary: str) -> str:
        seen_binaries.append(binary)
        if binary == "/opt/nova-ve/qemu/4.1.0/bin/qemu-system-x86_64":
            return "4.1.0"
        return "11.1.3"

    monkeypatch.setattr(
        "app.services.node_runtime_service.qemu_versions._cached_binary_version",
        fake_cached_ver,
    )

    args = svc._build_qemu_storage_args(
        machine="pc",
        qemu_version="",
        disk_overlays=overlays,
        isos=[],
        effective_boot_order="c",
        qemu_binary="/opt/nova-ve/qemu/4.1.0/bin/qemu-system-x86_64",
    )
    assert seen_binaries == ["/opt/nova-ve/qemu/4.1.0/bin/qemu-system-x86_64"]
    assert "virtio-blk-pci,scsi=off," in " ".join(args)

    # Non-ASCII / malformed version string must safely yield None (omit scsi=off) instead of raising ValueError
    args_malformed = svc._build_qemu_storage_args(
        machine="pc",
        qemu_version="৪.1.0",
        disk_overlays=overlays,
        isos=[],
        effective_boot_order="c",
    )
    assert "scsi=off" not in " ".join(args_malformed)


def test_mixed_bus_bootindex_prefers_lowest_slot_a_over_higher_slot_earlier_bus(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "dellos10"
    _touch_qcow2(img_dir / "sataa.qcow2")
    _touch_qcow2(img_dir / "virtiob.qcow2")
    _touch_qcow2(img_dir / "virtioc.qcow2")
    disks, _ = discover_qemu_media(tmp_path / "images", "dellos10")
    overlays = [(d, tmp_path / "work" / d.filename) for d in disks]

    pc_joined = " ".join(
        svc._build_qemu_storage_args(
            machine="pc",
            qemu_version="11.1.3",
            disk_overlays=overlays,
            isos=[],
            effective_boot_order="cd",
        )
    )
    assert "ide-hd,bus=ahci0.0,drive=drive-sata-0,id=sata-0,bootindex=1" in pc_joined
    assert "virtiob.qcow2,if=virtio,index=1" in pc_joined
    assert "virtioc.qcow2,if=virtio,index=2" in pc_joined
    assert "id=virtiob,bootindex=" not in pc_joined

    q35_joined = " ".join(
        svc._build_qemu_storage_args(
            machine="q35",
            qemu_version="11.1.3",
            disk_overlays=overlays,
            isos=[],
            effective_boot_order="c",
        )
    )
    assert "ide-hd,bus=ide.0,unit=0,drive=drive-sata-0,id=sata-0,bootindex=1" in q35_joined
    assert "id=virtiob,bootindex=" not in q35_joined
