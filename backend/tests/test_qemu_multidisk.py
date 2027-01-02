# SPDX-License-Identifier: Apache-2.0

"""Tests for QEMU 7-bus multi-disk discovery, slot pools, overlay migration, and bootindex."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services.image_library_service import ImageLibraryService
from app.services.node_runtime_service import (
    NodeRuntimeError,
    NodeRuntimeService,
    _dir_tree_bytes,
    _without_boot_option,
    discover_qemu_media,
    has_valid_qemu_media,
    iter_qemu_media_candidates,
    plan_qemu_disks,
)
from app.services.template_service import TemplateService
from tests.conftest import _stub_host_net_for_qemu_start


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


def test_discover_takes_bus_and_slot_from_file_names_and_follows_symlinks(tmp_path: Path) -> None:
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

    assert [(d.bus, d.slot_letter, d.filename) for d in disks] == [
        ("hd", "a", "hda.qcow2"),
        ("virtio", "a", "virtioa.qcow2"),
        ("virtio", "b", "virtiob.qcow2"),
    ]
    # The cdrom.iso link to a disk is left out: that disk is attached as a disk.
    assert [p.name for p in isos] == ["real.iso"]


def test_an_image_without_a_bus_named_disk_has_one_disk_whose_bus_comes_from_the_node(tmp_path: Path) -> None:
    img_dir = tmp_path / "qemu" / "plain"
    _touch_qcow2(img_dir / "zeta.qcow2")
    _touch_qcow2(img_dir / "alpha.qcow2")

    disks, _ = discover_qemu_media(tmp_path, "plain")

    assert [(d.bus, d.slot_letter, d.filename) for d in disks] == [("virtio", "a", "alpha.qcow2")]
    assert plan_qemu_disks({"extras": {"disk_bus": "ide"}}, disks)[0][0].bus == "hd"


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
        suffix = ".qcow2"

        def __init__(self, name: str) -> None:
            self.name = name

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
    assert [path.name for path in iter_qemu_media_candidates(tmp_path, "case-clash")] == ["hda.qcow2", "HDA.qcow2"]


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
    with pytest.raises(NodeRuntimeError) as exc_info:
        svc._build_qemu_storage_args(
            machine="pc",
            qemu_version="11.1.3",
            disk_overlays=[(d, tmp_path / "work" / d.filename) for d in disks2],
            isos=isos2,
            effective_boot_order="cd",
        )
    # #700: the refusal names the ISO to drop and the files holding the four IDE slots.
    message = str(exc_info.value)
    assert "no free slot for ISO install.iso" in message
    assert "occupied by hda.qcow2, hdb.qcow2, hdc.qcow2, hdd.qcow2" in message
    assert "remove one of these files or change Disk bus" in message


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


@pytest.mark.parametrize(
    ("filename", "bus"),
    [
        ("hda.qcow2", "hd"),
        ("virtioa.qcow2", "virtio"),
        ("sataa.qcow2", "sata"),
        ("virtidea.qcow2", "virtide"),
        ("scsia.qcow2", "scsi"),
        ("lsia.qcow2", "lsi"),
        ("megasasa.qcow2", "megasas"),
        ("other.qcow2", "virtio"),
    ],
)
def test_single_disk_from_image_keeps_overlay_name(tmp_path: Path, filename: str, bus: str) -> None:
    _touch_qcow2(tmp_path / "qemu" / "router" / filename)
    disks, _ = discover_qemu_media(tmp_path, "router")
    [(spec, overlay)] = plan_qemu_disks({"extras": {"disk_bus": "auto"}}, disks)
    assert (spec.bus, spec.slot_index, overlay) == (bus, 0, "virtioa.qcow2")


def test_a_single_disk_keeps_the_virtioa_overlay_and_takes_its_bus_from_the_node(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    base = tmp_path / "images" / "qemu" / "router" / "hda.qcow2"
    _touch_qcow2(base)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "virtioa.qcow2").write_bytes(b"EXISTING-CONFIG")
    disks, isos = discover_qemu_media(tmp_path / "images", "router")

    result = svc._ensure_qemu_overlays(work_dir, {"extras": {"disk_bus": "ide"}}, disks, isos)

    assert [(spec.bus, path) for spec, path in result] == [("hd", work_dir / "virtioa.qcow2")]
    assert (work_dir / "virtioa.qcow2").read_bytes() == b"EXISTING-CONFIG"


@pytest.mark.parametrize("disk_bus", ["auto", "virtio", "sata", "ide", "scsi", "lsi", "megasas", "virtide"])
def test_an_iso_only_image_gets_a_blank_virtioa_overlay_on_the_configured_bus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk_bus: str
) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "installer"
    img_dir.mkdir(parents=True)
    (img_dir / "setup.iso").write_bytes(b"ISO")
    work_dir = tmp_path / "work" / disk_bus
    work_dir.mkdir(parents=True)

    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)

    def fake_run(cmd, **_kwargs):
        Path(cmd[-2]).write_bytes(b"BLANK-QCOW2")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", fake_run)
    disks, isos = discover_qemu_media(tmp_path / "images", "installer")

    result = svc._ensure_qemu_overlays(work_dir, {"extras": {"disk_bus": disk_bus}}, disks, isos)

    expected_bus = {"ide": "hd", "auto": "virtio"}.get(disk_bus, disk_bus)
    assert [(spec.bus, path) for spec, path in result] == [(expected_bus, work_dir / "virtioa.qcow2")]
    assert (work_dir / "virtioa.qcow2").read_bytes() == b"BLANK-QCOW2"


def test_a_multi_disk_image_takes_buses_from_file_names_and_preview_is_dry_run(tmp_path: Path) -> None:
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
                "extras": {},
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

    (images_dir / "qemu" / "bad" / "notes.txt").write_bytes(b"no disk and no ISO")
    (images_dir / "qemu" / "good" / "hda.qcow2").write_bytes(b"good")
    (images_dir / "qemu" / "linked").mkdir()
    (images_dir / "qemu" / "linked" / "hda.qcow2").symlink_to(images_dir / "qemu" / "good" / "hda.qcow2")
    (images_dir / "iol" / "i86bi" / "i86bi.bin").write_bytes(b"iol")
    (images_dir / "dynamips" / "c7200" / "c7200.image").write_bytes(b"dyn")

    assert has_valid_qemu_media(images_dir / "qemu" / "bad") is False
    assert has_valid_qemu_media(images_dir / "qemu" / "good") is True
    assert has_valid_qemu_media(images_dir / "qemu" / "linked") is True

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
    assert tsvc._image_info(images_dir / "qemu" / "linked", template_type="qemu") is not None
    assert tsvc._image_info(images_dir / "iol" / "i86bi", template_type="iol") is not None
    assert tsvc._image_info(images_dir / "dynamips" / "c7200", template_type="dynamips") is not None

    inv = {item["name"]: item for item in ImageLibraryService()._scan_filesystem_images()}
    assert inv["bad"]["state"] == "missing"
    assert inv["linked"]["state"] == "available"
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


def _image_with_two_disks(tmp_path: Path) -> tuple[NodeRuntimeService, list, list]:
    img_dir = tmp_path / "images" / "qemu" / "router"
    _touch_qcow2(img_dir / "hda.qcow2")
    _touch_qcow2(img_dir / "hdb.qcow2")
    disks, isos = discover_qemu_media(tmp_path / "images", "router")
    return _service(tmp_path), disks, isos


def _fake_qemu_img(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd, **_kwargs):
        Path(cmd[-1]).write_bytes(b"FRESH")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", fake_run)


def test_an_image_that_gained_disks_adopts_the_single_overlay_by_backing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, disks, isos = _image_with_two_disks(tmp_path)
    node = {"image": "router", "extras": {}}
    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    _fake_qemu_img(monkeypatch)
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"KEPT-CONFIG")
    monkeypatch.setattr(svc, "_qcow2_backing_file", lambda _p: "../../../images/qemu/router/hda.qcow2")
    monkeypatch.chdir(tmp_path)

    result = svc._ensure_qemu_overlays(work, node, disks, isos)

    assert [(path.name, path.read_bytes()) for _, path in result] == [
        ("hda.qcow2", b"KEPT-CONFIG"),
        ("hdb.qcow2", b"FRESH"),
    ]


def test_auto_adopts_ide_overlay_when_image_gains_a_virtio_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _service(tmp_path)
    image_dir = svc.settings.IMAGES_DIR / "qemu" / "router"
    for name in ("hda.qcow2", "virtioa.qcow2"):
        _touch_qcow2(image_dir / name)
    disks, isos = discover_qemu_media(svc.settings.IMAGES_DIR, "router")
    work = tmp_path / "work"
    work.mkdir()
    (work / "virtioa.qcow2").write_bytes(b"KEPT-CONFIG")
    monkeypatch.setattr(svc, "_qcow2_backing_file", lambda _: str(image_dir / "hda.qcow2"))
    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    _fake_qemu_img(monkeypatch)

    result = svc._ensure_qemu_overlays(work, {"image": "router", "extras": {"disk_bus": "auto"}}, disks, isos)

    assert [(spec.bus, path.name, path.read_bytes()) for spec, path in result] == [
        ("hd", "hda.qcow2", b"KEPT-CONFIG"),
        ("virtio", "virtioa.qcow2", b"FRESH"),
    ]


def test_a_single_overlay_backed_by_no_disk_of_the_image_stops_the_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, disks, isos = _image_with_two_disks(tmp_path)
    other = tmp_path / "images" / "qemu" / "elsewhere" / "other.qcow2"
    _touch_qcow2(other)
    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    monkeypatch.setattr(svc, "_qcow2_backing_file", lambda _p: str(other))
    _fake_qemu_img(monkeypatch)
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"FOREIGN-CONFIG")

    with pytest.raises(NodeRuntimeError, match="not a disk of the image"):
        svc._ensure_qemu_overlays(work, {"image": "router", "extras": {}}, disks, isos)

    assert sorted(path.name for path in work.iterdir()) == ["virtioa.qcow2"]
    assert (work / "virtioa.qcow2").read_bytes() == b"FOREIGN-CONFIG"


def test_a_single_overlay_with_an_unreadable_backing_file_stops_the_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, disks, isos = _image_with_two_disks(tmp_path)
    monkeypatch.setattr(svc, "_resolve_binary", lambda _b: None)
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"UNVERIFIED-CONFIG")

    with pytest.raises(NodeRuntimeError, match="could not read"):
        svc._ensure_qemu_overlays(work, {"image": "router", "extras": {}}, disks, isos)

    assert (work / "virtioa.qcow2").read_bytes() == b"UNVERIFIED-CONFIG"


def test_a_node_that_already_ran_with_several_disks_keeps_its_overlays(tmp_path: Path) -> None:
    svc, disks, isos = _image_with_two_disks(tmp_path)
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"LEFT-OVER")
    (work / "hda.qcow2").write_bytes(b"CONFIG-A")
    (work / "hdb.qcow2").write_bytes(b"CONFIG-B")

    result = svc._ensure_qemu_overlays(work, {"image": "router", "extras": {}}, disks, isos)

    assert [(path.name, path.read_bytes()) for _, path in result] == [
        ("hda.qcow2", b"CONFIG-A"),
        ("hdb.qcow2", b"CONFIG-B"),
    ]
    assert (work / "virtioa.qcow2").read_bytes() == b"LEFT-OVER"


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


def test_without_boot_option_removes_only_the_boot_order() -> None:
    # #700: a multi-disk command orders boot with bootindex, so only the order leaves.
    assert _without_boot_option("-boot order=cd") == ""
    assert _without_boot_option("-no-reboot -boot order=dc") == "-no-reboot"
    # The legacy bare spelling is an order too.
    assert _without_boot_option("-boot d -no-reboot") == "-no-reboot"
    # Other -boot keys survive, in both the -boot and -boot= spellings.
    assert (
        _without_boot_option("-boot order=dc,menu=on,reboot-timeout=3000 -no-reboot")
        == "-boot menu=on,reboot-timeout=3000 -no-reboot"
    )
    assert _without_boot_option("-boot=order=dc,menu=on -no-reboot") == "-boot=menu=on -no-reboot"
    assert _without_boot_option("-boot menu=on,strict=on") == "-boot menu=on,strict=on"
    # Arguments without -boot pass through unchanged, quoting included.
    assert _without_boot_option("-serial telnet:0.0.0.0:15000,server -boot order=dc") == (
        "-serial telnet:0.0.0.0:15000,server"
    )
    assert _without_boot_option("") == ""
    assert _without_boot_option("-m 1024") == "-m 1024"
    # A -boot without a value is malformed; the flag drops instead of eating the next one.
    assert _without_boot_option("-boot -no-reboot") == "-no-reboot"


@pytest.mark.parametrize(
    ("machine", "nic_count", "expected"),
    [
        ("pc", 0, "ahci,id=ahci0,bus=pci.0,addr=0x10"),
        ("pc", 13, "ahci,id=ahci0,bus=pci.0,addr=0x10"),
        ("pc", 14, "ahci,id=ahci0,bus=pci.0"),
        ("pc", 16, "ahci,id=ahci0,bus=pci.0"),
        ("q35", 0, "ahci,id=ahci0"),
        ("q35", 16, "ahci,id=ahci0"),
    ],
)
def test_qemu_ahci0_device_pins_pc_slot_16_only_while_the_nics_leave_it_free(
    machine: str, nic_count: int, expected: str
) -> None:
    # #700: pc NIC devices auto-place from slot 0x03, so the fixed 0x10 pin holds up to
    # 13 of them; q35 has no pci.0 bus at all.
    assert NodeRuntimeService._qemu_ahci0_device(machine, nic_count) == expected


def test_qemu_nic_device_count_counts_the_emitted_nic_devices() -> None:
    node = {"ethernet": 3}
    assert NodeRuntimeService._qemu_nic_device_count(node, None) == 3
    # A management NIC inside the range replaces the regular device at its index.
    assert NodeRuntimeService._qemu_nic_device_count(node, 1) == 3
    # One declared beyond the ethernets adds a device.
    assert NodeRuntimeService._qemu_nic_device_count(node, 3) == 4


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


def test_adopted_qemu_runtime_recovers_the_guest_agent_socket() -> None:
    runtime = NodeRuntimeService._runtime_from_qemu_cmdline(
        lab_id="lab-qga",
        node_id=1,
        node={"name": "R1", "console": "telnet", "ethernet": 0},
        cmdline=[
            "qemu-system-x86_64",
            "-chardev", "socket,id=nova_ve_qga,path=/tmp/qga.sock,server=on,wait=off",
            "-device", "virtserialport,chardev=nova_ve_qga,name=org.qemu.guest_agent.0",
        ],
        pid=100,
        create_time=1.0,
    )

    assert runtime["qga_socket"] == "/tmp/qga.sock"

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


def _preview_tokens(svc: NodeRuntimeService, node: dict, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    _stub_host_net_for_qemu_start(monkeypatch)
    monkeypatch.setattr(svc, "_qemu_host_mtu", lambda nic_model, bridge: None)
    lab_data = {"id": "lab-preview", "nodes": {"1": {**node, "id": 1, "type": "qemu"}}, "networks": {}, "links": []}
    with patch("app.services.node_runtime_service.get_settings", return_value=svc.settings), patch(
        "app.services.node_runtime_service.qemu_versions.default_version", return_value="11.1.3"
    ), patch("app.services.node_runtime_service.qemu_versions._cached_binary_version", return_value="11.1.3"):
        preview = svc.qemu_command_preview(lab_data, 1)
    return [entry["token"] for entry in preview["tokens"]]


@pytest.mark.parametrize("machine", ["pc", "q35"])
def test_a_single_disk_node_keeps_its_drive_and_boot_order_argv(
    tmp_path: Path, machine: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "plain"
    _touch_qcow2(img_dir / "virtioa.qcow2")
    (img_dir / "install.iso").write_bytes(b"ISO")
    node = {
        "name": "R1", "image": "plain", "console": "telnet", "ethernet": 3,
        "firstmac": "00:50:00:00:00:00", "machine_override": machine,
    }

    tokens = _preview_tokens(svc, node, monkeypatch)

    drive = tokens.index("-drive")
    assert tokens[drive : drive + 2] == [
        "-drive", "file=<work-dir>/virtioa.qcow2,if=virtio,cache=writeback,format=qcow2",
    ]
    # QEMU creates the device of a -drive if=virtio after every -device, so the drive stays ahead of the NICs.
    assert drive < tokens.index("-netdev")
    assert tokens.count("-drive") == 1
    assert not any("virtio-blk-pci" in token or "bootindex" in token for token in tokens)
    assert tokens[tokens.index("-cdrom") + 1] == str(img_dir / "install.iso")
    assert tokens[tokens.index("-boot") + 1] == "order=cd"


@pytest.mark.parametrize(
    ("disk_bus", "controller_token"),
    [
        ("scsi", "virtio-scsi-pci,id=vscsi0"),
        ("lsi", "lsi,id=lsi0"),
        ("megasas", "megasas,id=megasas0"),
        ("virtide", "virtio-blk-pci,drive=drive-virtide-0,id=virtidea"),
        ("sata", "ahci,id=ahci0,bus=pci.0,addr=0x10"),
    ],
)
def test_single_disk_controller_storage_follows_the_nics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk_bus: str, controller_token: str
) -> None:
    # #700: a single-disk controller -device emitted before the NIC loop would take the
    # PCI slots the NICs auto-place into on pc, renumbering a stopped node's interfaces
    # when its Disk bus changes. Only ide/virtio (-drive if=) stay ahead of the NICs.
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "one"
    _touch_qcow2(img_dir / "disk.qcow2")
    node = {
        "name": "R1", "image": "one", "console": "telnet", "ethernet": 3,
        "firstmac": "00:50:00:00:00:00", "machine_override": "pc",
        "extras": {"disk_bus": disk_bus},
    }

    tokens = _preview_tokens(svc, node, monkeypatch)

    last_nic = max(index for index, token in enumerate(tokens) if token.startswith("e1000,netdev=net"))
    assert tokens.index(controller_token) > last_nic
    assert tokens.index("-drive") > last_nic


def test_single_disk_sata_drops_the_pc_ahci_pin_from_the_14th_nic_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #700: pc NIC devices auto-place from slot 0x03, so the 14th holds the fixed 0x10
    # slot of the first AHCI controller; the controller then auto-places after the NICs.
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "one"
    _touch_qcow2(img_dir / "disk.qcow2")
    node = {
        "name": "R1", "image": "one", "console": "telnet", "ethernet": 14,
        "firstmac": "00:50:00:00:00:00", "machine_override": "pc",
        "extras": {"disk_bus": "sata"},
    }

    tokens = _preview_tokens(svc, node, monkeypatch)

    assert "ahci,id=ahci0,bus=pci.0" in tokens
    assert "ahci,id=ahci0,bus=pci.0,addr=0x10" not in tokens
    assert not any("addr=0x10" in token for token in tokens)
    # The QGA controller and guest-agent port add two devices after the existing layout.
    assert tokens.count("-device") == 18
    assert "ide-hd,bus=ahci0.0,drive=drive-sata-disk0,id=drive-sata-disk0,bootindex=1" in tokens


def test_single_disk_sata_on_q35_uses_an_unpinned_ahci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # q35 has no pci.0 bus to pin, so the controller auto-places; the NICs sit on root
    # ports and never share its address space.
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "one"
    _touch_qcow2(img_dir / "disk.qcow2")
    node = {
        "name": "R1", "image": "one", "console": "telnet", "ethernet": 3,
        "firstmac": "00:50:00:00:00:00", "machine_override": "q35",
        "extras": {"disk_bus": "sata"},
    }

    tokens = _preview_tokens(svc, node, monkeypatch)

    assert "ahci,id=ahci0" in tokens
    assert not any("pci.0" in token for token in tokens)
    assert "ide-hd,bus=ahci0.0,drive=drive-sata-disk0,id=drive-sata-disk0,bootindex=1" in tokens


@pytest.mark.parametrize(
    ("qemu_options", "expected_boot"),
    [
        ("-boot order=dc -no-reboot", ""),
        ("-boot order=dc,menu=on,reboot-timeout=3000 -no-reboot", "-boot menu=on,reboot-timeout=3000"),
    ],
)
def test_multi_disk_storage_follows_the_nics_and_bootindex_replaces_only_the_boot_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qemu_options: str, expected_boot: str
) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "pair"
    _touch_qcow2(img_dir / "virtioa.qcow2")
    _touch_qcow2(img_dir / "satab.qcow2")
    (img_dir / "install.iso").write_bytes(b"ISO")
    node = {
        "name": "R1", "image": "pair", "console": "telnet", "ethernet": 3,
        "firstmac": "00:50:00:00:00:00", "machine_override": "pc",
        "extras": {"qemu_options": qemu_options},
    }

    tokens = _preview_tokens(svc, node, monkeypatch)

    last_nic = max(index for index, token in enumerate(tokens) if token.startswith("e1000,netdev=net"))
    assert tokens.index("-drive") > last_nic
    assert "virtio-blk-pci,drive=drive-virtio-0,id=virtioa,bootindex=2" in tokens
    assert "ide-cd,bus=ide.1,unit=0,drive=drive-cd-0,id=cd-0,bootindex=1" in tokens
    # #700: the order= is what bootindex replaces; the other -boot keys survive.
    joined = " ".join(tokens)
    assert "order=" not in joined
    if expected_boot:
        assert expected_boot in joined
    else:
        assert "-boot" not in tokens
    assert "-no-reboot" in tokens


def test_pc_multi_disk_sata_keeps_the_ahci0_pin_with_few_nics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #700: while no NIC device holds pc slot 0x10, the first AHCI controller stays pinned
    # there and a guest keeps the address it was installed with.
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "sata-pair"
    _touch_qcow2(img_dir / "sataa.qcow2")
    _touch_qcow2(img_dir / "satab.qcow2")
    node = {
        "name": "SW1", "image": "sata-pair", "console": "telnet", "ethernet": 3,
        "firstmac": "00:50:00:00:00:00", "machine_override": "pc",
    }

    tokens = _preview_tokens(svc, node, monkeypatch)

    assert "ahci,id=ahci0,bus=pci.0,addr=0x10" in tokens
    last_nic = max(index for index, token in enumerate(tokens) if token.startswith("e1000,netdev=net"))
    assert tokens.index("ahci,id=ahci0,bus=pci.0,addr=0x10") > last_nic


def test_pc_multi_disk_sata_with_16_nics_auto_places_the_ahci0_controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #700 (Dell OS10 layout): with 16 e1000 NICs on pc, NIC 14 owns slot 0x10, so the
    # pinned AHCI controller would make QEMU exit. The pin drops and the controller
    # auto-places after the NICs, leaving every NIC address unchanged.
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "sata16"
    _touch_qcow2(img_dir / "sataa.qcow2")
    _touch_qcow2(img_dir / "satab.qcow2")
    node = {
        "name": "SW1", "image": "sata16", "console": "telnet", "ethernet": 16,
        "firstmac": "00:50:00:00:00:00", "machine_override": "pc",
    }

    tokens = _preview_tokens(svc, node, monkeypatch)

    assert "ahci,id=ahci0,bus=pci.0" in tokens
    assert not any("addr=0x10" in token for token in tokens)
    assert sum(1 for token in tokens if token.startswith("e1000,netdev=net")) == 16
    last_nic = max(index for index, token in enumerate(tokens) if token.startswith("e1000,netdev=net"))
    assert tokens.index("ahci,id=ahci0,bus=pci.0") > last_nic


def test_guest_agent_controller_does_not_shift_pc_13_nic_sata_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "sata13"
    _touch_qcow2(img_dir / "sataa.qcow2")
    node = {
        "name": "SW1", "image": "sata13", "console": "telnet", "ethernet": 13,
        "firstmac": "00:50:00:00:00:00", "machine_override": "pc",
        "extras": {"disk_bus": "sata"},
    }

    tokens = _preview_tokens(svc, node, monkeypatch)

    nic_indices = [
        index for index, token in enumerate(tokens)
        if token.startswith("e1000,netdev=net")
    ]
    ahci_index = next(
        index for index, token in enumerate(tokens) if token.startswith("ahci,id=ahci0")
    )
    guest_agent_controller_index = tokens.index("virtio-serial-pci,bus=pci.0,addr=0x1f")
    assert len(nic_indices) == 13
    assert max(nic_indices) < ahci_index < guest_agent_controller_index


def test_guest_agent_controller_uses_reserved_q35_root_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    node = {
        "name": "R1", "image": "missing", "console": "telnet", "ethernet": 1,
        "firstmac": "00:50:00:00:00:00", "machine_override": "q35",
    }

    tokens = _preview_tokens(svc, node, monkeypatch)

    assert "virtio-serial-pci,bus=pcie.0,addr=0x1e" in tokens


def test_custom_chardev_options_do_not_remove_the_managed_guest_agent_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    node = {
        "name": "R1", "image": "missing", "console": "telnet", "ethernet": 1,
        "machine_override": "pc", "extras": {"qemu_options": "-chardev null,id=aux"},
    }

    tokens = _preview_tokens(svc, node, monkeypatch)

    assert "null,id=aux" in tokens
    assert any(
        token.startswith("socket,id=nova_ve_qga,path=<work-dir>/qga.sock") for token in tokens
    )
    assert "virtserialport,chardev=nova_ve_qga,name=org.qemu.guest_agent.0" in tokens


@pytest.mark.parametrize(
    ("machine", "device", "expected"),
    [
        ("type=q35,accel=kvm", "e1000,addr=0x1f.0", "virtio-serial-pci,bus=pcie.0,addr=0x1e"),
        ("pc", "e1000,addr=1f", "virtio-serial-pci,bus=pci.0,addr=0x1e"),
        ("pc-1.0", "e1000,addr=1f", "virtio-serial-pci,bus=pci.0,addr=0x1e"),
    ],
)
def test_guest_agent_uses_effective_machine_and_parses_pci_address_forms(
    machine: str, device: str, expected: str
) -> None:
    base = ["-machine", machine, "-device", device]

    args = NodeRuntimeService._qemu_guest_agent_args("/tmp/qmp.sock", "pc", base)

    assert expected in args


def test_existing_guest_agent_chardev_is_reused_without_adding_a_duplicate() -> None:
    command = [
        "-chardev", "socket,id=manual,path=manual-qga.sock,server,nowait",
        "-device", "driver=virtserialport,chardev=manual,name=org.qemu.guest_agent.0",
    ]

    assert NodeRuntimeService._qemu_guest_agent_args("/tmp/qmp.sock", "pc", command) == []
    assert NodeRuntimeService._qga_socket_from_command(command, Path("/work/node")) == (
        "/work/node/manual-qga.sock"
    )


def test_qga_chardev_id_avoids_operator_defined_id() -> None:
    args = NodeRuntimeService._qemu_guest_agent_args(
        "/tmp/qga.sock", "pc", ["-chardev", "null,id=nova_ve_qga"]
    )

    assert "socket,id=nova_ve_qga_1,path=/tmp/qga.sock,server=on,wait=off" in args


def test_qga_socket_path_avoids_operator_defined_socket_path() -> None:
    args = NodeRuntimeService._qemu_guest_agent_args(
        "/tmp/qga.sock",
        "pc",
        ["-chardev", "socket,id=aux,path=/tmp/qga.sock,server=on,wait=off"],
    )

    assert "socket,id=nova_ve_qga,path=/tmp/qga-1.sock,server=on,wait=off" in args


def test_qmp_listener_path_tracks_custom_unix_listener() -> None:
    path = NodeRuntimeService._qmp_socket_from_command(
        ["-qmp", "unix:custom/qmp.sock,server,nowait"], Path("/work/node")
    )

    assert path == "/work/node/custom/qmp.sock"


def test_managed_qmp_listener_is_kept_alongside_a_custom_tcp_monitor() -> None:
    args = NodeRuntimeService._managed_qmp_args(
        ["-qmp", "tcp:127.0.0.1:4444,server,nowait"], Path("/work/node")
    )

    assert args == ["-qmp", "unix:/work/node/qmp.sock,server,nowait"]


def test_managed_qmp_listener_uses_alternate_path_when_default_is_a_client() -> None:
    args = NodeRuntimeService._managed_qmp_args(
        ["-qmp", "unix:/work/node/qmp.sock,client,nowait"], Path("/work/node")
    )

    assert args == ["-qmp", "unix:/work/node/qmp-control.sock,server,nowait"]


def test_guest_agent_slot_is_omitted_when_pc_root_bus_is_full() -> None:
    command = ["-machine", "pc", "-netdev", "user,id=net0"]
    for index in range(29):
        command += ["-device", f"e1000,id=nic{index}"]

    assert NodeRuntimeService._qemu_guest_agent_args("/tmp/qmp.sock", "pc", command) == []


def test_guest_agent_slot_is_omitted_when_implicit_virtio_drive_fills_pc_bus() -> None:
    command = ["-machine", "pc", "-netdev", "user,id=net0"]
    for index in range(28):
        command += ["-device", f"e1000,id=nic{index}"]
    command += ["-drive", "if=virtio,file=null-co://,format=raw"]

    assert NodeRuntimeService._qemu_guest_agent_args("/tmp/qmp.sock", "pc", command) == []


def test_guest_agent_slot_is_omitted_at_q35_root_port_and_disk_limit() -> None:
    command = ["-machine", "q35", "-netdev", "user,id=net0"]
    for index in range(25):
        command += [
            "-device",
            f"pcie-root-port,id=rp{index},chassis={index + 1},slot={index + 1}",
        ]
    command += ["-device", "e1000,netdev=net0,bus=rp0"]
    for index in range(4):
        command += ["-device", f"virtio-blk-pci,id=disk{index}"]

    assert NodeRuntimeService._qemu_guest_agent_args("/tmp/qmp.sock", "q35", command) == []


def test_guest_agent_slot_ignores_addresses_on_a_child_pci_bus() -> None:
    command = ["-machine", "pc", "-device", "pci-bridge,id=bridge0,chassis_nr=1"]
    for index, slot in enumerate(range(17, 32)):
        command += ["-device", f"virtio-rng-pci,id=rng{index},bus=bridge0,addr={slot:x}"]

    args = NodeRuntimeService._qemu_guest_agent_args("/tmp/qmp.sock", "pc", command)

    assert "virtio-serial-pci,bus=pci.0,addr=0x1f" in args


def test_guest_agent_slot_counts_q35_root_port_addr_not_downstream_slot() -> None:
    command = [
        "-machine", "q35",
        "-device", "pcie-root-port,id=rp0,chassis=1,slot=3,addr=0x1e",
    ]

    args = NodeRuntimeService._qemu_guest_agent_args("/tmp/qga.sock", "pc", command)

    assert "virtio-serial-pci,bus=pcie.0,addr=0x1d" in args


@pytest.mark.parametrize(
    ("disk_bus", "expected"),
    [(None, ["virtio", "hd"]), ("virtio", ["virtio", "hd"]), ("sata", ["sata", "hd"]), ("ide", ["hd", "hd"])],
)
def test_the_boot_disk_of_several_disks_keeps_the_disk_bus_of_the_node(
    tmp_path: Path, disk_bus: str | None, expected: list[str]
) -> None:
    img_dir = tmp_path / "qemu" / "pair"
    _touch_qcow2(img_dir / "hda.qcow2")
    _touch_qcow2(img_dir / "hdb.qcow2")
    disks, _ = discover_qemu_media(tmp_path, "pair")
    extras = {} if disk_bus is None else {"disk_bus": disk_bus}

    plan = plan_qemu_disks({"extras": extras}, disks)

    assert [spec.bus for spec, _ in plan] == expected
    assert [name for _, name in plan] == ["hda.qcow2", "hdb.qcow2"]


def test_an_overlay_is_not_moved_to_another_bus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "clash"
    _touch_qcow2(img_dir / "hda.qcow2")
    _touch_qcow2(img_dir / "virtioa.qcow2")
    disks, isos = discover_qemu_media(tmp_path / "images", "clash")
    monkeypatch.setattr(svc, "_qcow2_backing_file", lambda _p: str(img_dir / "hda.qcow2"))
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"CONFIG")

    with pytest.raises(NodeRuntimeError, match="holds the slot"):
        svc._ensure_qemu_overlays(work, {"image": "clash", "extras": {"disk_bus": "virtio"}}, disks, isos)

    assert sorted(path.name for path in work.iterdir()) == ["virtioa.qcow2"]
    assert (work / "virtioa.qcow2").read_bytes() == b"CONFIG"


def test_the_boot_disk_bus_clash_refuses_a_new_node_before_any_file_is_touched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #700: hda.qcow2 + virtioa.qcow2 with disk_bus virtio — the plan itself refuses, so
    # preview, start and overlay creation fail identically, new node or not.
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "clash"
    _touch_qcow2(img_dir / "hda.qcow2")
    _touch_qcow2(img_dir / "virtioa.qcow2")
    disks, isos = discover_qemu_media(tmp_path / "images", "clash")
    node = {"image": "clash", "extras": {"disk_bus": "virtio"}}

    with pytest.raises(NodeRuntimeError, match="holds the slot") as plan_exc:
        plan_qemu_disks(node, disks)
    message = str(plan_exc.value)
    assert "virtioa.qcow2" in message and "hda.qcow2" in message
    assert "virtio bus" in message
    assert "Change Disk bus or remove/rename one of the image files" in message

    preview_node = {
        "name": "R1", "image": "clash", "console": "telnet", "ethernet": 1,
        "firstmac": "00:50:00:00:00:00", "machine_override": "pc",
        "extras": {"disk_bus": "virtio"},
    }
    with pytest.raises(NodeRuntimeError, match="holds the slot"):
        _preview_tokens(svc, preview_node, monkeypatch)

    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    with pytest.raises(NodeRuntimeError, match="holds the slot"):
        svc._ensure_qemu_overlays(work, node, disks, isos)
    assert sorted(path.name for path in work.iterdir()) == []


def test_the_adopt_backstop_still_refuses_when_the_backed_disk_changed_bus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The plan of hda + satab on disk_bus virtio has no clash; the single-disk overlay
    # backed by satab would silently change bus, which _adopt_single_disk_overlay refuses.
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "grew"
    _touch_qcow2(img_dir / "hda.qcow2")
    _touch_qcow2(img_dir / "satab.qcow2")
    disks, isos = discover_qemu_media(tmp_path / "images", "grew")
    monkeypatch.setattr(svc, "_qcow2_backing_file", lambda _p: str(img_dir / "satab.qcow2"))
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"CONFIG")

    with pytest.raises(NodeRuntimeError, match="holds the slot"):
        svc._ensure_qemu_overlays(work, {"image": "grew", "extras": {"disk_bus": "virtio"}}, disks, isos)

    assert sorted(path.name for path in work.iterdir()) == ["virtioa.qcow2"]
    assert (work / "virtioa.qcow2").read_bytes() == b"CONFIG"


def test_an_impossible_slot_layout_leaves_the_overlay_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "full"
    for letter in "abcd":
        _touch_qcow2(img_dir / f"hd{letter}.qcow2")
    (img_dir / "install.iso").write_bytes(b"ISO")
    node = {
        "id": 1, "type": "qemu", "name": "R1", "image": "full", "console": "telnet", "ethernet": 0,
        "machine_override": "pc", "extras": {"disk_bus": "ide"},
    }
    lab_data = {"id": "lab", "nodes": {"1": node}, "networks": {}, "links": []}
    work = svc._work_dir("lab", 1)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"CONFIG")
    _stub_host_net_for_qemu_start(monkeypatch)
    monkeypatch.setattr(svc, "_resolve_qemu_binary", lambda architecture, version="": "qemu-system-x86_64")

    with pytest.raises(NodeRuntimeError, match="no free slot") as exc_info:
        svc._start_qemu_node(lab_data, node)
    # #700: the message says which file to remove.
    message = str(exc_info.value)
    assert "no free slot for ISO install.iso" in message
    assert "hda.qcow2" in message and "hdd.qcow2" in message

    assert sorted(path.name for path in work.iterdir()) == ["virtioa.qcow2"]


# --- managed disk layout (#701) ------------------------------------------------


def _managed_node(disks: dict, *, image: str = "router") -> dict:
    return {"image": image, "extras": {"disks": disks}}


def test_managed_overlays_create_the_uuid_file_and_the_presentation_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, disks, isos = _image_with_two_disks(tmp_path)
    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    _fake_qemu_img(monkeypatch)
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    layout = {
        "version": 1, "mode": "multi",
        "attached": [
            {"id": "a" * 32, "bus": "virtio", "slot": 0, "boot": True,
             "backing": "qemu/router/hda.qcow2", "name": "hda.qcow2"},
            {"id": "b" * 32, "bus": "hd", "slot": 1, "boot": False,
             "backing": "qemu/router/hdb.qcow2", "name": "hdb.qcow2"},
        ],
    }

    result = svc._ensure_qemu_overlays(work, _managed_node(layout), disks, isos)

    assert [(spec.bus, path) for spec, path in result] == [
        ("virtio", work / "hda.qcow2"),
        ("hd", work / "hdb.qcow2"),
    ]
    # The data files carry the disk ids; the argv names are relative symlinks to them.
    assert (work / f"{'a' * 32}.qcow2").read_bytes() == b"FRESH"
    assert (work / f"{'b' * 32}.qcow2").read_bytes() == b"FRESH"
    assert (work / "hda.qcow2").is_symlink() and os.readlink(work / "hda.qcow2") == f"{'a' * 32}.qcow2"
    assert (work / "hdb.qcow2").is_symlink() and os.readlink(work / "hdb.qcow2") == f"{'b' * 32}.qcow2"


def test_a_managed_blank_disk_gets_no_backing_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, disks, isos = _image_with_two_disks(tmp_path)
    commands: list[list[str]] = []
    blank_file = work_path = tmp_path / "tmp" / "lab" / "1" / f"{'b' * 32}.qcow2"

    def fake_run(cmd, **_kwargs):
        commands.append(list(cmd))
        overlay = next(part for part in cmd[4:] if part.endswith(".qcow2"))
        Path(overlay).write_bytes(b"BLANK")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", fake_run)
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    layout = {
        "version": 1, "mode": "multi",
        "attached": [
            {"id": "a" * 32, "bus": "virtio", "slot": 0, "boot": True, "backing": "qemu/router/hda.qcow2"},
            {"id": "b" * 32, "bus": "virtio", "slot": 1, "boot": False, "backing": None},
        ],
    }

    svc._ensure_qemu_overlays(work, _managed_node(layout), disks, isos)

    blank_commands = [cmd for cmd in commands if str(blank_file) in cmd]
    assert blank_commands == [
        ["qemu-img", "create", "-f", "qcow2", str(work_path), "10G"]
    ]
    assert blank_file.read_bytes() == b"BLANK"


def test_managed_overlays_reuse_an_existing_uuid_file_and_correct_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, disks, isos = _image_with_two_disks(tmp_path)
    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    _fake_qemu_img(monkeypatch)
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    (work / f"{'a' * 32}.qcow2").write_bytes(b"KEPT-CONFIG")
    os.symlink(f"{'a' * 32}.qcow2", work / "virtioa.qcow2")
    layout = {
        "version": 1, "mode": "single",
        "attached": [{"id": "a" * 32, "bus": "virtio", "slot": 0, "boot": True,
                      "backing": "qemu/router/hda.qcow2"}],
    }

    result = svc._ensure_qemu_overlays(work, _managed_node(layout), disks, isos)

    assert [(spec.bus, path) for spec, path in result] == [("virtio", work / "virtioa.qcow2")]
    assert (work / f"{'a' * 32}.qcow2").read_bytes() == b"KEPT-CONFIG"
    assert os.readlink(work / "virtioa.qcow2") == f"{'a' * 32}.qcow2"


def test_a_managed_wrong_or_missing_link_is_recreated_without_touching_the_disk_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, disks, isos = _image_with_two_disks(tmp_path)
    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    _fake_qemu_img(monkeypatch)
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    (work / f"{'a' * 32}.qcow2").write_bytes(b"KEPT-CONFIG")
    # A plain file squatting on the presentation name: the disk's data is safe
    # at its id-named file, so the link replaces it.
    (work / "virtioa.qcow2").write_bytes(b"STALE-FILE")
    layout = {
        "version": 1, "mode": "single",
        "attached": [{"id": "a" * 32, "bus": "virtio", "slot": 0, "boot": True,
                      "backing": "qemu/router/hda.qcow2"}],
    }

    svc._ensure_qemu_overlays(work, _managed_node(layout), disks, isos)

    assert (work / f"{'a' * 32}.qcow2").read_bytes() == b"KEPT-CONFIG"
    assert (work / "virtioa.qcow2").is_symlink()
    assert os.readlink(work / "virtioa.qcow2") == f"{'a' * 32}.qcow2"


def test_a_managed_plain_file_at_the_presentation_name_without_the_disk_file_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An overlay that was never moved to its disk-id name: replacing it with a
    # link would discard the node's data, so nothing is touched instead.
    svc, disks, isos = _image_with_two_disks(tmp_path)
    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    _fake_qemu_img(monkeypatch)
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"UNMIGRATED-CONFIG")
    layout = {
        "version": 1, "mode": "single",
        "attached": [{"id": "a" * 32, "bus": "virtio", "slot": 0, "boot": True,
                      "backing": "qemu/router/hda.qcow2"}],
    }

    with pytest.raises(NodeRuntimeError, match="Complete the disk migration"):
        svc._ensure_qemu_overlays(work, _managed_node(layout), disks, isos)

    assert sorted(path.name for path in work.iterdir()) == ["virtioa.qcow2"]
    assert (work / "virtioa.qcow2").read_bytes() == b"UNMIGRATED-CONFIG"


def test_a_managed_layout_refuses_a_directory_at_the_disk_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, disks, isos = _image_with_two_disks(tmp_path)
    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    (work / f"{'a' * 32}.qcow2").mkdir()
    layout = {
        "version": 1, "mode": "single",
        "attached": [{"id": "a" * 32, "bus": "virtio", "slot": 0, "boot": True, "backing": None}],
    }

    with pytest.raises(NodeRuntimeError, match="not a regular file"):
        svc._ensure_qemu_overlays(work, _managed_node(layout), disks, isos)


def test_a_malformed_managed_layout_is_refused_before_any_file_is_touched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, disks, isos = _image_with_two_disks(tmp_path)
    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    _fake_qemu_img(monkeypatch)
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    # Two attached disks on mode single, and no boot flag: both refusals must
    # happen before qemu-img or a link is touched.
    layout = {
        "version": 1, "mode": "single",
        "attached": [
            {"id": "a" * 32, "bus": "virtio", "slot": 0, "boot": True, "backing": None},
            {"id": "b" * 32, "bus": "hd", "slot": 1, "boot": False, "backing": None},
        ],
    }

    with pytest.raises(NodeRuntimeError, match="Invalid extras.disks"):
        svc._ensure_qemu_overlays(work, _managed_node(layout), disks, isos)

    assert sorted(path.name for path in work.iterdir()) == []


def test_an_iso_only_managed_node_gets_no_implicit_blank_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Called-out difference from the legacy path: 0 attached disks means no
    # -drive at all, not a blank virtioa.qcow2.
    svc = _service(tmp_path)
    img_dir = tmp_path / "images" / "qemu" / "installer"
    img_dir.mkdir(parents=True)
    (img_dir / "setup.iso").write_bytes(b"ISO")
    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    _fake_qemu_img(monkeypatch)
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    disks, isos = discover_qemu_media(tmp_path / "images", "installer")
    layout = {"version": 1, "mode": "single", "attached": []}

    assert svc._ensure_qemu_overlays(work, _managed_node(layout, image="installer"), disks, isos) == []
    assert sorted(path.name for path in work.iterdir()) == []


def test_managed_adopt_never_runs_and_disk_bus_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The legacy single-overlay adoption is name-derived and must not run for a
    # managed node, whatever sits in the work directory; the layout also wins
    # over extras.disk_bus.
    svc, disks, isos = _image_with_two_disks(tmp_path)
    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    _fake_qemu_img(monkeypatch)
    work = tmp_path / "tmp" / "lab" / "1"
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"LEGACY-LEFTOVER")
    layout = {
        "version": 1, "mode": "single",
        "attached": [{"id": "a" * 32, "bus": "sata", "slot": 0, "boot": True,
                      "backing": "qemu/router/hda.qcow2", "name": "sataa.qcow2"}],
    }
    node = _managed_node(layout)
    node["extras"]["disk_bus"] = "scsi"

    result = svc._ensure_qemu_overlays(work, node, disks, isos)

    assert [(spec.bus, path) for spec, path in result] == [("sata", work / "sataa.qcow2")]
    assert (work / "virtioa.qcow2").read_bytes() == b"LEGACY-LEFTOVER"
    assert os.readlink(work / "sataa.qcow2") == f"{'a' * 32}.qcow2"


def test_runtime_recovery_from_the_command_line_reads_link_paths(tmp_path: Path) -> None:
    # A managed node's argv carries the presentation links; recovery parses
    # them exactly like any other -drive file.
    work_dir = tmp_path / "tmp" / "lab-ml" / "1"
    work_dir.mkdir(parents=True)
    (work_dir / f"{'a' * 32}.qcow2").write_bytes(b"DATA")
    os.symlink(f"{'a' * 32}.qcow2", work_dir / "virtioa.qcow2")

    recovered = NodeRuntimeService._runtime_from_qemu_cmdline(
        lab_id="lab-ml",
        node_id=1,
        node={"name": "R1", "console": "telnet", "ethernet": 1},
        cmdline=[
            "qemu-system-x86_64",
            "-machine", "type=pc,accel=tcg",
            "-drive", f"file={work_dir / 'virtioa.qcow2'},if=virtio,index=0,format=qcow2,cache=writeback",
            "-serial", "telnet:0.0.0.0:15000,server,nowait",
            "-qmp", f"unix:{work_dir / 'qmp.sock'},server,nowait",
        ],
        pid=1234,
        create_time=1.0,
    )
    assert recovered["overlay_path"] == str(work_dir / "virtioa.qcow2")
    assert recovered["overlay_paths"] == [str(work_dir / "virtioa.qcow2")]
