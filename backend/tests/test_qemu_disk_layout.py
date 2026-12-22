# SPDX-License-Identifier: Apache-2.0

"""#701 Lane 1: the managed disk layout — data model, planners, and argv equality.

A node's ``extras.disks`` is the single source of truth for its disks: bus,
slot and the bootindex holder come from that data, never from file names. The
acceptance tests at the bottom build a legacy node, compute its preview
command line, construct the managed layout equivalent to that plan and demand
the very same tokens, path placeholders included: every existing node keeps
its command line after migration.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.schemas.node import (
    DISK_ID_RE,
    QEMU_DISK_BUSES,
    QEMU_DISK_NAME_RE,
    validate_disks,
)
from app.services.node_runtime_service import (
    _QEMU_DISK_ID_FILE_RE,
    _QEMU_DISK_PATTERN,
    NodeRuntimeError,
    NodeRuntimeService,
    disk_layout_from_extras,
    disk_link_name,
    discover_qemu_media,
    plan_disks_from_layout,
    plan_qemu_disks,
    qemu_boot_disk_overlay,
    _qemu_first_disk,
)
from app.schemas.node import validate_node_extras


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


def _disk(**overrides) -> dict:
    entry = {"id": uuid.uuid4().hex, "bus": "virtio", "slot": 0, "boot": True, "backing": None}
    entry.update(overrides)
    return entry


def _layout(**overrides) -> dict:
    layout = {"version": 1, "mode": "single", "attached": [_disk()], "detached": []}
    layout.update(overrides)
    return layout


# --- validation matrix ------------------------------------------------------


def test_a_valid_layout_normalizes_and_fills_defaults():
    layout = validate_disks(
        {
            "version": 1,
            "mode": "multi",
            "attached": [
                {"id": "a" * 32, "bus": "hd", "slot": 0, "boot": True, "backing": "qemu/img/hda.qcow2", "size_mib": 10240},
                {"id": "b" * 32, "bus": "virtio", "slot": 1, "boot": False, "backing": None, "name": "virtiob.qcow2"},
            ],
            "detached": [{"id": "c" * 32, "backing": "qemu/img/old.qcow2", "size_mib": 8192}],
        }
    )
    assert layout == {
        "version": 1,
        "mode": "multi",
        "attached": [
            {"id": "a" * 32, "bus": "hd", "slot": 0, "boot": True, "backing": "qemu/img/hda.qcow2", "size_mib": 10240},
            {"id": "b" * 32, "bus": "virtio", "slot": 1, "boot": False, "backing": None, "name": "virtiob.qcow2"},
        ],
        "detached": [{"id": "c" * 32, "backing": "qemu/img/old.qcow2", "size_mib": 8192}],
    }


def test_an_iso_only_single_layout_with_no_disks_is_valid():
    assert validate_disks({"version": 1, "mode": "single", "attached": []}) == {
        "version": 1, "mode": "single", "attached": [], "detached": [],
    }


def test_a_presentation_name_is_lowercased():
    layout = validate_disks(
        {"version": 1, "mode": "single", "attached": [_disk(name="HDA.qcow2")]}
    )
    assert layout["attached"][0]["name"] == "hda.qcow2"


@pytest.mark.parametrize(
    "payload",
    [
        "nope",
        [],
        {"version": 1, "mode": "single", "unexpected": []},
        {"version": 2, "mode": "single"},
        {"version": "1", "mode": "single"},
        {"mode": "single"},
        {"version": 1, "mode": "both"},
        {"version": 1},
        {"version": 1, "mode": "single", "attached": {}},
        {"version": 1, "mode": "single", "detached": {}},
        {"version": 1, "mode": "single", "attached": ["nope"]},
        {"version": 1, "mode": "single", "attached": [{"id": "short"}]},
        {"version": 1, "mode": "single", "attached": [{"id": "A" * 32, "bus": "virtio", "slot": 0, "boot": True}]},
        {"version": 1, "mode": "single", "attached": [{"id": "z" * 32, "bus": "virtio", "slot": 0, "boot": True}]},
        {"version": 1, "mode": "single", "attached": [_disk(bus="ide")]},
        {"version": 1, "mode": "single", "attached": [_disk(bus="VIRTIO")]},
        {"version": 1, "mode": "single", "attached": [_disk(slot=26)]},
        {"version": 1, "mode": "single", "attached": [_disk(slot=-1)]},
        {"version": 1, "mode": "single", "attached": [_disk(slot="a")]},
        {"version": 1, "mode": "single", "attached": [_disk(slot=True)]},
        {"version": 1, "mode": "single", "attached": [_disk(boot="yes")]},
        {"version": 1, "mode": "single", "attached": [_disk(backing="/abs/hda.qcow2")]},
        {"version": 1, "mode": "single", "attached": [_disk(backing="../escape.qcow2")]},
        {"version": 1, "mode": "single", "attached": [_disk(backing="a//b.qcow2")]},
        {"version": 1, "mode": "single", "attached": [_disk(backing="")]},
        {"version": 1, "mode": "single", "attached": [_disk(backing=7)]},
        {"version": 1, "mode": "single", "attached": [_disk(size_mib=0)]},
        {"version": 1, "mode": "single", "attached": [_disk(size_mib=-5)]},
        {"version": 1, "mode": "single", "attached": [_disk(size_mib=True)]},
        {"version": 1, "mode": "single", "attached": [_disk(size_mib=10.5)]},
        {"version": 1, "mode": "single", "attached": [_disk(name="system.qcow2")]},
        {"version": 1, "mode": "single", "attached": [_disk(name="virtioaa.qcow2")]},
        {"version": 1, "mode": "single", "attached": [_disk(name="virtioa.qcow") ]},
        {"version": 1, "mode": "single", "attached": [_disk(unknown_field=1)]},
        # single/multi boundary
        {"version": 1, "mode": "single", "attached": [_disk(), _disk(bus="hd", slot=1, boot=False)]},
        {"version": 1, "mode": "multi", "attached": [_disk()]},
        {"version": 1, "mode": "multi", "attached": []},
        # cross-entry rules
        {"version": 1, "mode": "multi", "attached": [_disk(), _disk(boot=True)]},
        {"version": 1, "mode": "multi", "attached": [_disk(boot=False), _disk(bus="hd", slot=1, boot=False)]},
        # duplicate (bus, slot) — valid mode, clashing slots
        {"version": 1, "mode": "multi", "attached": [_disk(), _disk(id="x" * 32, boot=False)]},
        # duplicate disk id across attached and detached
        {"version": 1, "mode": "multi", "attached": [_disk(id="a" * 32), _disk(bus="hd", slot=1, boot=False)],
         "detached": [{"id": "a" * 32, "backing": None}]},
        {"version": 1, "mode": "multi", "attached": [_disk(name="hda.qcow2"), _disk(bus="hd", slot=1, boot=False, name="hda.qcow2")]},
        {"version": 1, "mode": "single", "detached": [{"id": "a" * 32, "bus": "virtio", "slot": 0, "boot": True}]},
        {"version": 1, "mode": "single", "detached": [{"id": "a" * 32, "size_mib": 0}]},
    ],
)
def test_invalid_payloads_are_refused(payload):
    with pytest.raises(ValueError):
        validate_disks(payload)


def test_the_schema_and_runtime_name_patterns_agree():
    for bus in QEMU_DISK_BUSES:
        for slot in range(26):
            name = disk_link_name(bus, slot)
            assert QEMU_DISK_NAME_RE.fullmatch(name), name
            assert _QEMU_DISK_PATTERN.fullmatch(name), name
    # A disk-id file can never be a presentation name and the other way around.
    assert not any(_QEMU_DISK_PATTERN.fullmatch(f"{c * 32}.qcow2") for c in "0123456789abcdef")
    assert not any(_QEMU_DISK_ID_FILE_RE.fullmatch(disk_link_name(bus, slot))
                   for bus in QEMU_DISK_BUSES for slot in range(26))
    assert DISK_ID_RE.fullmatch("0" * 32)


def test_node_extras_validation_normalizes_and_type_checks():
    disk_id = uuid.uuid4().hex
    extras = {"disks": {"version": 1, "mode": "single", "attached": [_disk(id=disk_id)]}}
    validate_node_extras(extras, node_type="qemu")
    assert extras["disks"]["attached"][0]["id"] == disk_id
    with pytest.raises(ValueError):
        validate_node_extras({"disks": _layout()}, node_type="docker")
    # Absent or null means a legacy node, like port_forwards.
    legacy: dict = {}
    validate_node_extras(legacy, node_type="qemu")
    assert "disks" not in legacy
    null_disks: dict = {"disks": None}
    validate_node_extras(null_disks, node_type="qemu")
    assert null_disks["disks"] is None


# --- disk_layout_from_extras ------------------------------------------------


def test_disk_layout_from_extras_distinguishes_legacy_managed_and_malformed():
    assert disk_layout_from_extras({"extras": {}}) is None
    assert disk_layout_from_extras({"extras": {"disks": None}}) is None
    assert disk_layout_from_extras({}) is None
    layout = _layout()
    assert disk_layout_from_extras({"extras": {"disks": layout}})["mode"] == "single"
    with pytest.raises(NodeRuntimeError, match="Invalid extras.disks"):
        disk_layout_from_extras({"extras": {"disks": {"version": 1, "mode": "nope"}}})
    with pytest.raises(NodeRuntimeError, match="Invalid extras.disks"):
        disk_layout_from_extras({"extras": {"disks": "nope"}})


# --- plan_disks_from_layout -------------------------------------------------


def test_plan_takes_bus_slot_and_boot_from_data_never_from_the_name():
    disk_id = uuid.uuid4().hex
    layout = _layout(attached=[_disk(id=disk_id, bus="virtio", slot=0, boot=True, name="hda.qcow2", backing="qemu/i/hda.qcow2")])
    plan = plan_disks_from_layout(layout, Path("/work"), Path("/images"))
    (disk,) = plan
    # The name is only the file name; the bus and slot are data.
    assert (disk.spec.bus, disk.spec.slot_index, disk.spec.slot_letter) == ("virtio", 0, "a")
    assert disk.spec.filename == "hda.qcow2"
    assert disk.link_path == Path("/work/hda.qcow2")
    assert disk.file_path == Path(f"/work/{disk_id}.qcow2")
    assert disk.boot is True
    assert disk.spec.base_path == Path("/images") / "qemu/i/hda.qcow2"


def test_plan_defaults_the_link_name_to_bus_and_slot_letter_and_blanks_have_no_backing():
    plan = plan_disks_from_layout(_layout(), Path("/work"), Path("/images"))
    assert plan[0].spec.filename == "virtioa.qcow2"
    assert plan[0].link_path == Path("/work/virtioa.qcow2")
    assert plan[0].spec.base_path == plan[0].file_path  # a blank disk's own file


def test_plan_excludes_detached_disks_and_sorts_like_discovery():
    boot = _disk(id="a" * 32, bus="hd", slot=0, boot=True, name="hda.qcow2", backing="qemu/i/hda.qcow2")
    second = _disk(id="b" * 32, bus="virtio", slot=0, boot=False, name="virtioa.qcow2")
    layout = {
        "version": 1, "mode": "multi",
        "attached": [second, boot],
        "detached": [{"id": "c" * 32, "backing": "qemu/i/old.qcow2", "size_mib": 2048}],
    }
    plan = plan_disks_from_layout(layout, Path("/work"), Path("/images"))
    assert [disk.disk_id for disk in plan] == ["a" * 32, "b" * 32]
    assert all(disk.disk_id != "c" * 32 for disk in plan)


def test_plan_orders_disks_the_way_discovery_orders_image_files():
    # The boot disk's effective bus (virtio) differs from its name's bus (hd);
    # the emission order still follows the names, like a legacy plan.
    layout = {
        "version": 1, "mode": "multi",
        "attached": [
            _disk(id="a" * 32, bus="virtio", slot=0, boot=True, name="hda.qcow2"),
            _disk(id="b" * 32, bus="hd", slot=1, boot=False, name="hdb.qcow2"),
        ],
    }
    plan = plan_disks_from_layout(layout, Path("/work"), Path("/images"))
    assert [disk.spec.filename for disk in plan] == ["hda.qcow2", "hdb.qcow2"]


def test_plan_of_an_empty_single_layout_is_empty():
    assert plan_disks_from_layout(
        {"version": 1, "mode": "single", "attached": []}, Path("/work"), Path("/images")
    ) == []


def test_plan_refuses_a_malformed_layout():
    with pytest.raises(NodeRuntimeError):
        plan_disks_from_layout({"version": 1, "mode": "multi", "attached": [_disk()]}, Path("/w"), Path("/i"))


# --- qemu_boot_disk_overlay -------------------------------------------------


def test_boot_disk_overlay_managed_legacy_single_and_legacy_multi(tmp_path: Path):
    images = tmp_path / "images"
    _touch_qcow2(images / "qemu" / "solo" / "system.qcow2")
    _touch_qcow2(images / "qemu" / "r" / "hda.qcow2")
    _touch_qcow2(images / "qemu" / "r" / "hdb.qcow2")
    work = tmp_path / "work"

    managed = _layout(
        attached=[_disk(bus="sata", slot=0, boot=True, name="virtioa.qcow2", backing="qemu/solo/system.qcow2")]
    )
    assert qemu_boot_disk_overlay({"extras": {"disks": managed}}, work, images) == work / "virtioa.qcow2"

    # A managed node without attached disks has no boot disk.
    assert qemu_boot_disk_overlay(
        {"extras": {"disks": {"version": 1, "mode": "single", "attached": []}}}, work, images
    ) is None

    single = {"image": "solo", "extras": {}}
    assert qemu_boot_disk_overlay(single, work, images) == work / "virtioa.qcow2"

    disks, _ = discover_qemu_media(images, "r")
    multi = {"image": "r", "extras": {"disk_bus": "virtio"}}
    plan = plan_qemu_disks(multi, disks)
    first = _qemu_first_disk(plan)
    expected = work / next(name for spec, name in plan if spec == first)
    assert qemu_boot_disk_overlay(multi, work, images) == expected
    assert expected.name == "hda.qcow2"


# --- argv equality acceptance -----------------------------------------------


def _lab(node: dict) -> dict:
    return {
        "id": "lab-disk-layout",
        "nodes": {"1": node},
        "networks": {},
        "links": [],
    }


def _node(image: str, extras: dict) -> dict:
    return {
        "id": 1, "name": "FW1", "type": "qemu", "image": image,
        "console": "telnet", "ethernet": 0, "extras": extras,
    }


def _preview_tokens(svc: NodeRuntimeService, lab_data: dict) -> list[str]:
    with patch(
        "app.services.node_runtime_service.get_settings", return_value=svc.settings
    ), patch(
        "app.services.node_runtime_service.qemu_versions.default_version", return_value="11.1.3"
    ), patch(
        "app.services.node_runtime_service.qemu_versions._cached_binary_version", return_value="11.1.3"
    ):
        preview = svc.qemu_command_preview(lab_data, 1)
    return [entry["token"] for entry in preview["tokens"]]


def _managed_layout_equivalent_to(node: dict, images: Path) -> dict:
    """The layout migration would record for *node*: the legacy plan as data.

    Buses, slots and presentation names come from today's plan; the ``boot``
    flag marks the disk today's argv builder gives the bootindex to.
    """
    disks, _ = discover_qemu_media(images, str(node.get("image") or ""))
    plan = plan_qemu_disks(node, disks)
    first = _qemu_first_disk(plan)
    attached = []
    for spec, overlay_name in plan:
        try:
            backing = str(spec.base_path.resolve().relative_to(images.resolve()))
        except (OSError, ValueError):
            backing = None
        attached.append(
            {
                "id": uuid.uuid4().hex,
                "bus": spec.bus,
                "slot": spec.slot_index,
                "name": overlay_name,
                "boot": spec == first,
                "backing": backing,
            }
        )
    return {"version": 1, "mode": "single" if len(plan) < 2 else "multi", "attached": attached}


def _assert_managed_matches_legacy(tmp_path: Path, image_files: list[str], extras: dict) -> None:
    svc = _service(tmp_path)
    image = "fixture"
    for file in image_files:
        _touch_qcow2(svc.settings.IMAGES_DIR / "qemu" / image / file)
    images = svc.settings.IMAGES_DIR

    legacy_node = _node(image, dict(extras))
    legacy_tokens = _preview_tokens(svc, _lab(legacy_node))

    layout = _managed_layout_equivalent_to(legacy_node, images)
    # The managed node keeps every extra (disk_bus included): the layout is
    # authoritative and the extra must be ignored.
    managed_node = _node(image, {**extras, "disks": layout})
    managed_tokens = _preview_tokens(svc, _lab(managed_node))

    assert managed_tokens == legacy_tokens, (
        "managed preview differs from legacy:\n"
        f"legacy:  {' '.join(legacy_tokens)}\n"
        f"managed: {' '.join(managed_tokens)}"
    )
    return layout


def test_acceptance_single_virtio_disk(tmp_path: Path):
    _assert_managed_matches_legacy(tmp_path, ["hda.qcow2"], {})


@pytest.mark.parametrize("bus", ["auto", "ide"])
def test_single_ide_disk_keeps_its_drive_on_migration(tmp_path: Path, bus: str):
    svc = _service(tmp_path)
    images = svc.settings.IMAGES_DIR
    _touch_qcow2(images / "qemu" / "router" / "hda.qcow2")
    node = _node("router", {"disk_bus": bus})
    lab = _lab(node)
    before = _preview_tokens(svc, lab)
    assert "file=<work-dir>/virtioa.qcow2,if=ide,cache=writeback,format=qcow2" in before

    node["extras"]["disks"] = _managed_layout_equivalent_to(node, images)
    assert _preview_tokens(svc, lab) == before


def test_filename_buses_keep_firmware_priority_on_migration(tmp_path: Path):
    _assert_managed_matches_legacy(tmp_path, ["sataa.qcow2", "virtioa.qcow2"], {"disk_bus": "auto"})


def test_acceptance_single_disk_on_sata_bus(tmp_path: Path):
    # A single-disk node's overlay is always virtioa.qcow2 whatever the bus;
    # the layout's presentation name keeps that argv exactly.
    _assert_managed_matches_legacy(tmp_path, ["hda.qcow2"], {"disk_bus": "sata"})


@pytest.mark.parametrize("disk_bus", ["virtio", "scsi", "ide"])
def test_acceptance_multi_hda_hdb_with_disk_bus_override(tmp_path: Path, disk_bus: str):
    # The boot disk (hda) runs on the overridden bus under its own file name.
    _assert_managed_matches_legacy(tmp_path, ["hda.qcow2", "hdb.qcow2"], {"disk_bus": disk_bus})


def test_acceptance_mixed_bus_where_bootindex_holder_is_not_the_boot_disk(tmp_path: Path):
    # sataa + virtioa with disk_bus sata: _qemu_boot_disk picks sataa, but the
    # bootindex goes to virtioa (min slot, then bus rank). The layout's boot
    # flag marks the bootindex holder, so the argv stays the same.
    _assert_managed_matches_legacy(tmp_path, ["sataa.qcow2", "virtioa.qcow2"], {"disk_bus": "sata"})


def test_acceptance_hand_disagreeing_backing_keeps_the_name(tmp_path: Path):
    svc = _service(tmp_path)
    image = "handswap"
    _touch_qcow2(svc.settings.IMAGES_DIR / "qemu" / image / "hda.qcow2")
    _touch_qcow2(svc.settings.IMAGES_DIR / "qemu" / image / "hdb.qcow2")

    legacy_node = _node(image, {})
    legacy_tokens = _preview_tokens(svc, _lab(legacy_node))
    layout = _managed_layout_equivalent_to(legacy_node, svc.settings.IMAGES_DIR)
    # Someone swapped the overlays by hand: the file names and the backing
    # files disagree. The layout records the actual backing; the argv follows
    # the presentation name, exactly as the node runs today.
    for entry in layout["attached"]:
        entry["backing"] = "qemu/handswap/hdb.qcow2" if entry["name"] == "hda.qcow2" else "qemu/handswap/hda.qcow2"
    managed_tokens = _preview_tokens(svc, _lab(_node(image, {"disks": layout})))
    assert managed_tokens == legacy_tokens


def test_managed_disk_bus_extra_is_ignored_when_a_layout_exists(tmp_path: Path):
    svc = _service(tmp_path)
    _touch_qcow2(svc.settings.IMAGES_DIR / "qemu" / "one" / "hda.qcow2")
    layout = _layout(attached=[_disk(bus="virtio", slot=0, boot=True, name="virtioa.qcow2", backing="qemu/one/hda.qcow2")])
    tokens = _preview_tokens(svc, _lab(_node("one", {"disk_bus": "scsi", "disks": layout})))
    joined = " ".join(tokens)
    assert "file=<work-dir>/virtioa.qcow2,if=virtio" in joined
    assert "scsi" not in joined


def test_an_iso_only_managed_node_has_no_drive_argument(tmp_path: Path):
    svc = _service(tmp_path)
    iso_dir = svc.settings.IMAGES_DIR / "qemu" / "installer"
    iso_dir.mkdir(parents=True)
    (iso_dir / "setup.iso").write_bytes(b"ISO")
    layout = {"version": 1, "mode": "single", "attached": []}
    tokens = _preview_tokens(svc, _lab(_node("installer", {"disks": layout})))
    joined = " ".join(tokens)
    assert "-drive" not in joined
    assert "-cdrom" in joined and "setup.iso" in joined
    assert f"-boot order=cd" in joined


def test_a_malformed_layout_refuses_the_preview(tmp_path: Path):
    svc = _service(tmp_path)
    _touch_qcow2(svc.settings.IMAGES_DIR / "qemu" / "one" / "hda.qcow2")
    node = _node("one", {"disks": {"version": 1, "mode": "single", "attached": [_disk(), _disk(id="b" * 32)]}})
    with pytest.raises(NodeRuntimeError, match="Invalid extras.disks"):
        _preview_tokens(svc, _lab(node))


def test_preview_and_start_path_agree_on_link_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # The start path plans the same (spec, link path) pairs the preview shows.
    import os

    svc = _service(tmp_path)
    _touch_qcow2(svc.settings.IMAGES_DIR / "qemu" / "one" / "hda.qcow2")

    def fake_run(cmd, **_kwargs):
        Path(cmd[-1]).write_bytes(b"FRESH-OVERLAY")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(svc, "_resolve_binary", lambda b: b)
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", fake_run)
    layout = {
        "version": 1, "mode": "multi",
        "attached": [
            _disk(id="a" * 32, bus="hd", slot=0, boot=True, name="hda.qcow2", backing="qemu/one/hda.qcow2"),
            _disk(id="b" * 32, bus="virtio", slot=0, boot=False, name="virtioa.qcow2", backing="qemu/one/hda.qcow2"),
        ],
    }
    work = tmp_path / "work"
    work.mkdir()
    overlays = svc._ensure_qemu_overlays(work, _node("one", {"disks": layout}), [], [])
    assert [(spec.filename, path) for spec, path in overlays] == [
        ("hda.qcow2", work / "hda.qcow2"),
        ("virtioa.qcow2", work / "virtioa.qcow2"),
    ]
    # Relative link targets, one real file per disk id.
    assert os.readlink(work / "hda.qcow2") == "a" * 32 + ".qcow2"
    assert os.readlink(work / "virtioa.qcow2") == "b" * 32 + ".qcow2"
    assert (work / f"{'a' * 32}.qcow2").read_bytes() == b"FRESH-OVERLAY"
    assert (work / f"{'b' * 32}.qcow2").is_file()


def test_the_json_layout_round_trips_through_validation():
    # The layout as it is stored in lab.json survives validation unchanged.
    layout = {
        "version": 1,
        "mode": "multi",
        "attached": [
            {"id": "1f" * 16, "bus": "virtio", "slot": 0, "boot": True,
             "backing": "qemu/pan/hda.qcow2", "size_mib": 10240, "name": "hda.qcow2"},
            {"id": "2e" * 16, "bus": "sata", "slot": 1, "boot": False, "backing": None},
        ],
        "detached": [{"id": "3d" * 16, "backing": "qemu/pan/old.qcow2", "size_mib": 8192}],
    }
    assert validate_disks(json.loads(json.dumps(layout))) == layout
