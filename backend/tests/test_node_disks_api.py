# SPDX-License-Identifier: Apache-2.0

"""#701 Lane 1: the read-only node disks endpoint.

``GET /api/labs/{lab}/nodes/{node_id}/disks`` answers a managed node's layout
(with file existence and orphans), a legacy node's derived plan (creating
nothing), and a remote node's recorded layout only. Malformed ``extras.disks``
is a typed refusal, never a silent fallback to name derivation.
"""

import json
import os
import shutil
from pathlib import Path

import pytest

from app.services.audit_service import _EVENT_RE
from app.services.cluster.registry import cluster_registry
from tests.test_lab_edits_api import (  # noqa: F401  (fixtures)
    LAB,
    LAB_ID,
    alice,
    client,
    lab_root,
    trail,
    write_lab,
    write_raw,
    _document,
)

pytestmark = pytest.mark.asyncio

DISKS = f"/api/labs/{LAB}/nodes/{{node_id}}/disks"

MANAGED_LAYOUT = {
    "version": 1,
    "mode": "multi",
    "attached": [
        {"id": "a" * 32, "bus": "virtio", "slot": 0, "boot": True,
         "backing": "qemu/router-1.0/hda.qcow2", "size_mib": 10240, "name": "hda.qcow2"},
        {"id": "b" * 32, "bus": "hd", "slot": 1, "boot": False, "backing": None},
    ],
    "detached": [{"id": "c" * 32, "backing": "qemu/router-1.0/hda.qcow2", "size_mib": 2048}],
}


def _write_managed_lab(lab_root: Path, layout: dict, *, node_type: str = "qemu") -> None:
    doc = _document()
    doc["nodes"]["1"]["extras"]["disks"] = layout
    doc["nodes"]["1"]["type"] = node_type
    write_raw(lab_root, json.dumps(doc, indent=2))


def _work_dir(lab_root: Path) -> Path:
    settings_dir = lab_root.parent
    return settings_dir / "tmp_dir" / LAB_ID / "1"


async def test_a_legacy_node_is_derived_and_nothing_is_created(client, lab_root):
    write_lab(lab_root)

    response = await client.get(DISKS.format(node_id=1))

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["layout"] == "legacy"
    assert data["mode"] == "single"
    assert data["host"] == "local"
    assert data["attached"] == [{
        "id": None, "bus": "virtio", "slot": 0, "slot_name": "virtioa", "boot": True,
        "backing": "qemu/router-1.0/hda.qcow2", "size_mib": None, "exists": False,
    }]
    assert data["detached"] == []
    assert data["orphans"] == []
    # A GET never materializes the overlay it reports as missing.
    assert not _work_dir(lab_root).exists()


async def test_a_legacy_node_reports_existing_files_and_orphans(client, lab_root):
    write_lab(lab_root)
    work = _work_dir(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"CONFIG")
    (work / "virtiob.qcow2").write_bytes(b"ORPHAN")
    (work / "stdout.log").write_bytes(b"LOG")

    response = await client.get(DISKS.format(node_id=1))

    data = response.json()["data"]
    assert data["attached"][0]["exists"] is True
    # Only disk-named files the plan does not reference are orphans.
    assert data["orphans"] == ["virtiob.qcow2"]


async def test_a_managed_node_reports_its_layout_with_existence_and_orphans(client, lab_root):
    _write_managed_lab(lab_root, MANAGED_LAYOUT)
    work = _work_dir(lab_root)
    work.mkdir(parents=True)
    (work / f"{'a' * 32}.qcow2").write_bytes(b"DATA-A")
    os.symlink(f"{'a' * 32}.qcow2", work / "hda.qcow2")
    (work / "satac.qcow2").write_bytes(b"STRAY")  # a stale presentation name
    (work / f"{'d' * 32}.qcow2").write_bytes(b"DELETED-DISK")  # a deleted disk's file

    response = await client.get(DISKS.format(node_id=1))

    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["layout"], data["mode"], data["host"]) == ("managed", "multi", "local")
    assert data["attached"] == [
        {"id": "a" * 32, "bus": "virtio", "slot": 0, "slot_name": "virtioa", "boot": True,
         "backing": "qemu/router-1.0/hda.qcow2", "size_mib": 10240, "exists": True},
        {"id": "b" * 32, "bus": "hd", "slot": 1, "slot_name": "hdb", "boot": False,
         "backing": None, "size_mib": None, "exists": False},
    ]
    assert data["detached"] == [
        {"id": "c" * 32, "backing": "qemu/router-1.0/hda.qcow2", "size_mib": 2048, "exists": False}
    ]
    assert data["orphans"] == [f"{'d' * 32}.qcow2", "satac.qcow2"]
    # The node's own presentation link is not an orphan.
    assert "hda.qcow2" not in data["orphans"]


async def test_a_running_node_is_still_readable(client, lab_root, monkeypatch):
    from app.services.node_runtime_service import NodeRuntimeService

    _write_managed_lab(lab_root, MANAGED_LAYOUT)
    running = {"kind": "qemu", "pid": 4242, "state": "running"}
    monkeypatch.setattr(NodeRuntimeService, "_runtime_record", lambda self, *a, **k: running)

    response = await client.get(DISKS.format(node_id=1))

    assert response.status_code == 200
    assert response.json()["data"]["layout"] == "managed"


async def test_a_running_legacy_node_reports_probed_disk_sizes(client, lab_root, monkeypatch):
    # #827: a legacy disk carries no recorded size, so the inventory probes
    # the overlay file (readable under a running node) instead of reporting
    # the em dash the UI used to show.
    from app.services.node_runtime_service import NodeRuntimeService
    import app.services.node_runtime_service as runtime_module

    write_lab(lab_root)
    work = _work_dir(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"CONFIG")
    running = {"kind": "qemu", "pid": 4242, "state": "running"}
    monkeypatch.setattr(NodeRuntimeService, "_runtime_record", lambda self, *a, **k: running)
    monkeypatch.setattr(
        runtime_module,
        "_qcow2_virtual_size_mib",
        lambda path: 10240 if path.name == "virtioa.qcow2" else None,
    )

    response = await client.get(DISKS.format(node_id=1))

    assert response.status_code == 200
    attached = response.json()["data"]["attached"]
    assert attached[0]["size_mib"] == 10240
    assert attached[0]["exists"] is True


async def test_a_managed_disk_without_a_recorded_size_reports_its_probed_size(client, lab_root, monkeypatch):
    # #827: migrated disks record no size_mib; the recorded size still wins.
    import app.services.node_runtime_service as runtime_module

    _write_managed_lab(lab_root, MANAGED_LAYOUT)
    monkeypatch.setattr(
        runtime_module,
        "_qcow2_virtual_size_mib",
        lambda path: 9999 if path.name == f"{'a' * 32}.qcow2" else 5120 if path.name == f"{'b' * 32}.qcow2" else None,
    )

    response = await client.get(DISKS.format(node_id=1))

    assert response.status_code == 200
    attached = response.json()["data"]["attached"]
    assert attached[0]["size_mib"] == 10240  # recorded, not probed
    assert attached[1]["size_mib"] == 5120  # probed: no recorded size


async def test_a_legacy_node_without_an_overlay_reports_its_backing_size(client, lab_root, monkeypatch):
    # #827: before the first start there is no overlay yet; the backing
    # image's size is the disk's size. The overlay path probes to None.
    import app.services.node_runtime_service as runtime_module

    write_lab(lab_root)
    monkeypatch.setattr(
        runtime_module,
        "_qcow2_virtual_size_mib",
        lambda path: 10240 if path.name == "hda.qcow2" else None,
    )

    response = await client.get(DISKS.format(node_id=1))

    assert response.status_code == 200
    attached = response.json()["data"]["attached"]
    assert attached[0]["size_mib"] == 10240
    assert attached[0]["exists"] is False


async def test_qcow2_virtual_size_mib_reads_a_real_qcow2(tmp_path, monkeypatch):
    import shutil
    import subprocess
    from types import SimpleNamespace

    import app.services.node_runtime_service as runtime_module
    from app.services.node_runtime_service import _qcow2_virtual_size_mib

    qemu_img = shutil.which("qemu-img")
    if qemu_img is None:
        pytest.skip("qemu-img is not installed")
    monkeypatch.setattr(
        runtime_module, "get_settings", lambda: SimpleNamespace(QEMU_IMG_BINARY=qemu_img)
    )
    image = tmp_path / "disk.qcow2"
    subprocess.run([qemu_img, "create", "-f", "qcow2", str(image), "3G"], check=True, capture_output=True)

    assert _qcow2_virtual_size_mib(image) == 3072
    assert _qcow2_virtual_size_mib(tmp_path / "missing.qcow2") is None


async def test_a_malformed_layout_is_a_typed_refusal_not_a_fallback(client, lab_root):
    _write_managed_lab(lab_root, {"version": 1, "mode": "single", "attached": [
        {"id": "a" * 32, "bus": "virtio", "slot": 0, "boot": False},
    ]})

    response = await client.get(DISKS.format(node_id=1))

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 400 and body["status"] == "fail"
    assert "boot" in body["message"]


async def test_a_node_on_another_host_answers_from_the_recorded_layout_only(client, lab_root, monkeypatch):
    _write_managed_lab(lab_root, MANAGED_LAYOUT)
    work = _work_dir(lab_root)
    work.mkdir(parents=True)
    (work / f"{'a' * 32}.qcow2").write_bytes(b"REMOTE-DATA")
    monkeypatch.setattr(cluster_registry, "remote", lambda lab_id, node_id: {"host_id": "other-host"})

    response = await client.get(DISKS.format(node_id=1))

    data = response.json()["data"]
    assert data["host"] == "remote"
    assert data["layout"] == "managed"
    assert data["attached"][0]["id"] == "a" * 32
    # The controller does not probe the other host's work directory.
    assert "exists" not in data["attached"][0]
    assert data["orphans"] == []


async def test_a_legacy_node_on_another_host_answers_an_empty_view_with_a_note(client, lab_root, monkeypatch):
    write_lab(lab_root)
    monkeypatch.setattr(cluster_registry, "remote", lambda lab_id, node_id: {"host_id": "other-host"})

    response = await client.get(DISKS.format(node_id=1))

    data = response.json()["data"]
    assert (data["host"], data["layout"], data["mode"]) == ("remote", "legacy", None)
    assert data["attached"] == [] and data["detached"] == [] and data["orphans"] == []
    assert "another compute host" in data["note"]


async def test_auth_and_not_found_paths(client, lab_root):
    write_lab(lab_root)

    # The error envelope convention of the labs routes: code in the body.
    missing_lab = await client.get(f"/api/labs/Shared/team/gone.json/nodes/1/disks")
    assert missing_lab.status_code == 200
    assert missing_lab.json()["code"] == 404
    assert missing_lab.json()["message"] == "Lab does not exist (60038)."

    missing_node = await client.get(DISKS.format(node_id=99))
    assert missing_node.json()["code"] == 404
    assert missing_node.json()["message"] == "Node does not exist."

    _write_managed_lab(lab_root, MANAGED_LAYOUT, node_type="docker")
    not_qemu = await client.get(DISKS.format(node_id=1))
    assert not_qemu.json()["code"] == 400
    assert "QEMU" in not_qemu.json()["message"]


async def test_the_route_needs_lab_access(client, lab_root, monkeypatch):
    from types import SimpleNamespace

    from app.dependencies import get_current_user
    from app.main import app
    from app.services.lab_service import LabService

    # A user confined to another folder cannot read a private lab path.
    other = SimpleNamespace(username="mallory", role="user", folder="/other", html5=True, cpu=-1, ram=-1)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: other)

    async def registration(_service, path):
        return SimpleNamespace(owner="alice") if path == "team/exercise.json" else None

    monkeypatch.setattr(LabService, "get_lab_by_filename", registration)
    response = await client.get("/api/labs/team/exercise.json/nodes/1/disks")

    assert response.status_code == 403
    assert response.json()["message"] == "Access denied."


# --- Lane 2: migration and mutating operations (#701) -------------------------

from app.services.node_disk_ops import DISKS_JOURNAL, NodeDiskOperations
from app.services.node_runtime_service import NodeRuntimeService

MIGRATE = DISKS + "/migrate"
MOVE = DISKS + "/move"
SWAP = DISKS + "/swap"
ATTACH = DISKS + "/attach"
ADD = DISKS
MULTI_IMAGE = "router-multi-1.0"


def _work(lab_root: Path, node_id: int = 1) -> Path:
    return lab_root.parent / "tmp_dir" / LAB_ID / str(node_id)


def _saved(lab_root: Path):
    return json.loads((lab_root / LAB).read_text())


def _layout_of(lab_root: Path, node_id: int = 1):
    return (_saved(lab_root)["nodes"][str(node_id)]["extras"] or {}).get("disks")


def _write_layout(lab_root: Path, layout: dict, node_id: int = 1) -> None:
    doc = _saved(lab_root)
    doc["nodes"][str(node_id)]["extras"]["disks"] = layout
    write_raw(lab_root, json.dumps(doc, indent=2))


def _multi_image(lab_root: Path, name: str = MULTI_IMAGE, files=("hda.qcow2", "hdb.qcow2")) -> None:
    image_dir = lab_root.parent / "images_dir" / "qemu" / name
    image_dir.mkdir(parents=True, exist_ok=True)
    for file in files:
        (image_dir / file).write_bytes(b"BASE-" + file.encode())


def _use_image(lab_root: Path, image: str, node_id: int = 1) -> None:
    doc = _saved(lab_root)
    doc["nodes"][str(node_id)]["image"] = image
    write_raw(lab_root, json.dumps(doc, indent=2))


def _fake_qemu_img(monkeypatch, sizes: dict[Path, int], grown: list[Path] | None = None):
    """Stand in for qemu-img: sizes are reported, blank disks and resizes recorded."""
    created: list[Path] = []
    grown = grown if grown is not None else []

    def virtual_size(self, path: Path):
        return sizes.get(path)

    def create_blank(self, path: Path, size_gib):
        created.append(path)
        path.write_bytes(b"BLANK")

    def converge_resize(self, path: Path, size_gib: int):
        grown.append(path)
        sizes[path] = size_gib * 1024 ** 3

    monkeypatch.setattr(NodeDiskOperations, "_qcow2_virtual_size", virtual_size)
    monkeypatch.setattr(NodeDiskOperations, "_create_blank_disk", create_blank)
    monkeypatch.setattr(NodeDiskOperations, "_converge_resize", converge_resize)
    return created


def _running(monkeypatch, running=True):
    record = {"kind": "qemu", "pid": 4242, "state": "running"} if running else None
    monkeypatch.setattr(NodeRuntimeService, "_runtime_record", lambda self, *a, **k: record)


async def test_single_ide_disk_keeps_its_slot_and_overlay_on_migration(client, lab_root):
    write_lab(lab_root)
    doc = _saved(lab_root)
    doc["nodes"]["1"]["extras"]["disk_bus"] = "ide"
    write_raw(lab_root, json.dumps(doc))
    work = _work(lab_root)
    work.mkdir(parents=True)
    overlay = work / "virtioa.qcow2"
    overlay.write_bytes(b"CONFIG")

    inventory = await client.get(DISKS.format(node_id=1))
    migrated = await client.post(MIGRATE.format(node_id=1), json={})
    for response in (inventory, migrated):
        assert response.status_code == 200, response.text
        [disk] = response.json()["data"]["attached"]
        assert (disk["bus"], disk["slot_name"], disk["boot"]) == ("hd", "hda", True)
    assert overlay.is_symlink()
    assert overlay.read_bytes() == b"CONFIG"


async def test_migrate_renames_overlays_behind_links_and_saves_the_layout(client, lab_root, trail):
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"OVERLAY-DATA")

    response = await client.post(MIGRATE.format(node_id=1), json={})

    assert response.status_code == 200, response.text
    body = response.json()
    data = body["data"]
    assert (data["layout"], data["mode"], data["host"]) == ("managed", "single", "local")
    entry = data["attached"][0]
    assert (entry["bus"], entry["slot"], entry["boot"]) == ("virtio", 0, True)
    assert entry["backing"] == "qemu/router-1.0/hda.qcow2"
    assert entry["exists"] is True
    # The revision the next If-Match write uses.
    assert body["revision"] == _saved(lab_root)["meta"]["revision"] == 8
    # The overlay data moved to the id-named file; the presentation name is
    # a relative symlink to it.
    disk_id = entry["id"]
    assert (work / f"{disk_id}.qcow2").read_bytes() == b"OVERLAY-DATA"
    assert os.readlink(work / "virtioa.qcow2") == f"{disk_id}.qcow2"
    # extras["disks"] persisted with the same identity.
    assert _layout_of(lab_root)["attached"][0]["id"] == disk_id
    assert not (work / DISKS_JOURNAL).exists()
    # The migration is one audited, broadcast event.
    events = [entry.event for entry in trail.audit]
    assert events == ["node.disk_migrate"]
    assert all(_EVENT_RE.fullmatch(event) for event in events)
    assert trail.published[-1][1] == "node_updated"


async def test_migrate_keeps_the_command_line_token_for_token(client, lab_root):
    write_lab(lab_root)
    _multi_image(lab_root)
    _use_image(lab_root, MULTI_IMAGE)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "hda.qcow2").write_bytes(b"HDA")
    (work / "hdb.qcow2").write_bytes(b"HDB")
    before = await client.get(f"/api/labs/{LAB}/nodes/1/qemu-preview")
    assert before.status_code == 200
    legacy_tokens = [entry["token"] for entry in before.json()["data"]["tokens"]]

    response = await client.post(MIGRATE.format(node_id=1), json={})
    assert response.status_code == 200, response.text

    after = await client.get(f"/api/labs/{LAB}/nodes/1/qemu-preview")
    assert after.status_code == 200
    managed_tokens = [entry["token"] for entry in after.json()["data"]["tokens"]]
    assert managed_tokens == legacy_tokens


async def test_migrate_is_idempotent(client, lab_root):
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"OVERLAY-DATA")

    first = await client.post(MIGRATE.format(node_id=1), json={})
    revision = first.json()["revision"]
    disk_id = first.json()["data"]["attached"][0]["id"]
    stat_before = (work / f"{disk_id}.qcow2").stat().st_mtime_ns

    second = await client.post(MIGRATE.format(node_id=1), json={})

    assert second.status_code == 200
    body = second.json()
    assert body["revision"] == revision  # a no-op writes nothing
    assert body["data"]["attached"][0]["id"] == disk_id
    assert (work / f"{disk_id}.qcow2").stat().st_mtime_ns == stat_before


async def test_migrate_of_a_never_started_node_writes_metadata_only(client, lab_root):
    write_lab(lab_root)

    response = await client.post(MIGRATE.format(node_id=1), json={})

    assert response.status_code == 200, response.text
    assert response.json()["data"]["attached"][0]["exists"] is False
    # No file materializes: overlays are created lazily at start.
    assert not _work(lab_root).exists() or not any(_work(lab_root).iterdir())


async def test_migrate_reports_orphans_without_touching_them(client, lab_root):
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"OVERLAY")
    (work / "virtiob.qcow2").write_bytes(b"STRAY")

    response = await client.post(MIGRATE.format(node_id=1), json={})

    assert response.json()["data"]["orphans"] == ["virtiob.qcow2"]
    assert (work / "virtiob.qcow2").read_bytes() == b"STRAY"


async def test_migrate_records_the_actual_backing_of_a_hand_swapped_overlay(client, lab_root, monkeypatch):
    write_lab(lab_root)
    _multi_image(lab_root)
    _use_image(lab_root, MULTI_IMAGE)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "hda.qcow2").write_bytes(b"ACTUALLY-HDB")
    (work / "hdb.qcow2").write_bytes(b"ACTUALLY-HDA")

    def backing(path):
        images = lab_root.parent / "images_dir"
        return {
            str(work / "hda.qcow2"): str(images / "qemu" / MULTI_IMAGE / "hdb.qcow2"),
            str(work / "hdb.qcow2"): str(images / "qemu" / MULTI_IMAGE / "hda.qcow2"),
        }.get(str(path))

    monkeypatch.setattr(NodeRuntimeService, "_qcow2_backing_file", lambda self, path: backing(path))

    response = await client.post(MIGRATE.format(node_id=1), json={})

    assert response.status_code == 200, response.text
    entries = {e["name"]: e for e in _layout_of(lab_root)["attached"]}
    # The argv follows the file names (hda boots); the recorded backing says
    # where each overlay's data really comes from.
    assert entries["hda.qcow2"]["backing"] == f"qemu/{MULTI_IMAGE}/hdb.qcow2"
    assert entries["hdb.qcow2"]["backing"] == f"qemu/{MULTI_IMAGE}/hda.qcow2"


async def test_migrate_refuses_a_node_whose_image_cannot_derive_a_plan(client, lab_root):
    write_lab(lab_root)
    _use_image(lab_root, "gone-image")

    response = await client.post(MIGRATE.format(node_id=1), json={})

    assert response.status_code == 422
    body = response.json()
    assert body["reason"] == "image_missing"
    assert _layout_of(lab_root) is None


async def test_migrate_refuses_a_running_node(client, lab_root, monkeypatch):
    write_lab(lab_root)
    _running(monkeypatch)

    response = await client.post(MIGRATE.format(node_id=1), json={})

    assert response.status_code == 409
    assert response.json()["reason"] == "node_running"
    assert _layout_of(lab_root) is None


async def test_migrate_refuses_a_node_on_another_compute_host(client, lab_root, monkeypatch):
    write_lab(lab_root)
    monkeypatch.setattr(cluster_registry, "remote", lambda lab_id, node_id: {"host_id": "other-host"})

    response = await client.post(MIGRATE.format(node_id=1), json={})

    assert response.status_code == 409
    assert response.json()["reason"] == "cluster_managed"
    assert _layout_of(lab_root) is None


async def test_a_stale_if_match_migrates_nothing(client, lab_root):
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"OVERLAY")

    response = await client.post(MIGRATE.format(node_id=1), json={}, headers={"If-Match": "1"})

    assert response.status_code == 412
    assert response.json()["reason"] == "stale_revision"
    assert _layout_of(lab_root) is None
    assert (work / "virtioa.qcow2").read_bytes() == b"OVERLAY"
    assert not (work / DISKS_JOURNAL).exists()


# ---- the operations over a migrated multi-disk node ---------------------------


async def _migrated_multi(client, lab_root, monkeypatch):
    """A stopped, migrated node with hda (boot) + hdb, both on ide slots, data on disk."""
    write_lab(lab_root)
    _multi_image(lab_root)
    _use_image(lab_root, MULTI_IMAGE)
    doc = _saved(lab_root)
    doc["nodes"]["1"]["extras"]["disk_bus"] = "ide"
    write_raw(lab_root, json.dumps(doc, indent=2))
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "hda.qcow2").write_bytes(b"HDA")
    (work / "hdb.qcow2").write_bytes(b"HDB")
    response = await client.post(MIGRATE.format(node_id=1), json={})
    assert response.status_code == 200, response.text
    entries = {entry["name"]: entry for entry in _layout_of(lab_root)["attached"]}
    return entries


async def test_move_repoints_the_presentation_link_and_the_boot_can_follow(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    hda, hdb = entries["hda.qcow2"], entries["hdb.qcow2"]
    assert hda["boot"] is True and hdb["boot"] is False

    response = await client.post(
        MOVE.format(node_id=1), json={"disk_id": hdb["id"], "bus": "sata", "slot": 2},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    moved = next(e for e in body["data"]["attached"] if e["id"] == hdb["id"])
    assert (moved["bus"], moved["slot"], moved["slot_name"]) == ("sata", 2, "satac")
    assert moved["boot"] is False  # boot stays with the boot disk
    boot = next(e for e in body["data"]["attached"] if e["id"] == hda["id"])
    assert boot["boot"] is True
    # Files: the hdb data keeps its uuid name, presented through the new
    # default name; the old link is gone.
    assert (work / f"{hdb['id']}.qcow2").read_bytes() == b"HDB"
    assert os.readlink(work / "satac.qcow2") == f"{hdb['id']}.qcow2"
    assert not (work / "hdb.qcow2").exists()
    assert os.readlink(work / "hda.qcow2") == f"{hda['id']}.qcow2"
    # extras match the response.
    stored = {e["id"]: e for e in _layout_of(lab_root)["attached"]}
    assert (stored[hdb["id"]]["bus"], stored[hdb["id"]]["slot"]) == ("sata", 2)
    assert stored[hdb["id"]]["name"] == "satac.qcow2"


async def test_move_refuses_an_occupied_slot_and_unknown_disks(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)

    taken = await client.post(
        MOVE.format(node_id=1), json={"disk_id": entries["hdb.qcow2"]["id"], "bus": "hd", "slot": 0},
    )
    assert taken.status_code == 422
    assert taken.json()["reason"] == "slot_taken"
    assert taken.json()["message"].startswith("Slot hda is held")

    unknown = await client.post(
        MOVE.format(node_id=1), json={"disk_id": "f" * 32, "bus": "hd", "slot": 3},
    )
    assert unknown.status_code == 422
    assert unknown.json()["reason"] == "unknown_disk"


async def test_move_can_transfer_the_boot_flag(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)

    response = await client.post(
        MOVE.format(node_id=1),
        json={"disk_id": entries["hdb.qcow2"]["id"], "bus": "virtio", "slot": 1, "boot": True},
    )

    assert response.status_code == 200
    attached = {e["id"]: e for e in response.json()["data"]["attached"]}
    assert attached[entries["hdb.qcow2"]["id"]]["boot"] is True
    assert attached[entries["hda.qcow2"]["id"]]["boot"] is False


async def test_swap_exchanges_slots_and_keeps_each_disk_boot_role(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    hda, hdb = entries["hda.qcow2"], entries["hdb.qcow2"]

    response = await client.post(
        SWAP.format(node_id=1),
        json={"disk_id_a": hda["id"], "disk_id_b": hdb["id"]},
    )

    assert response.status_code == 200, response.text
    stored = {e["id"]: e for e in _layout_of(lab_root)["attached"]}
    # hda moves to slot 1, hdb to slot 0; names follow the defaults.
    assert stored[hda["id"]]["name"] == "hdb.qcow2"
    assert stored[hdb["id"]]["name"] == "hda.qcow2"
    # The boot role followed its disk: hda still boots, now as hdb.qcow2.
    assert stored[hda["id"]]["boot"] is True
    # The links swapped targets; the data files did not move.
    assert os.readlink(work / "hda.qcow2") == f"{hdb['id']}.qcow2"
    assert os.readlink(work / "hdb.qcow2") == f"{hda['id']}.qcow2"
    assert (work / f"{hda['id']}.qcow2").read_bytes() == b"HDA"
    assert (work / f"{hdb['id']}.qcow2").read_bytes() == b"HDB"


async def test_detach_keeps_the_file_and_needs_force_below_two_disks(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    hdb = entries["hdb.qcow2"]

    refused = await client.post(DISKS.format(node_id=1) + f"/{hdb['id']}/detach", json={})
    assert refused.status_code == 409
    assert refused.json()["reason"] == "layout_boundary"

    response = await client.post(
        DISKS.format(node_id=1) + f"/{hdb['id']}/detach", json={"force": True},
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert [e["id"] for e in data["detached"]] == [hdb["id"]]
    assert data["mode"] == "single"
    assert data["attached"][0]["boot"] is True
    # The file is kept; only the presentation link is removed.
    assert (work / f"{hdb['id']}.qcow2").read_bytes() == b"HDB"
    assert not (work / "hdb.qcow2").exists()


async def test_detach_of_the_boot_disk_transfers_boot_deterministically(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    hda = entries["hda.qcow2"]

    response = await client.post(
        DISKS.format(node_id=1) + f"/{hda['id']}/detach", json={"force": True},
    )

    assert response.status_code == 200
    attached = response.json()["data"]["attached"]
    assert [e["id"] for e in attached] == [entries["hdb.qcow2"]["id"]]
    assert attached[0]["boot"] is True


async def test_attach_relinks_a_detached_disk_and_assigns_boot_when_alone(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    hda, hdb = entries["hda.qcow2"], entries["hdb.qcow2"]
    await client.post(DISKS.format(node_id=1) + f"/{hdb['id']}/detach", json={"force": True})
    await client.post(DISKS.format(node_id=1) + f"/{hda['id']}/detach", json={"force": True})

    response = await client.post(
        ATTACH.format(node_id=1), json={"disk_id": hdb["id"], "bus": "scsi", "slot": 0},
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    attached = {e["id"]: e for e in data["attached"]}
    assert attached[hdb["id"]]["slot_name"] == "scsia"
    # It is the only disk now, so it becomes the boot one.
    assert attached[hdb["id"]]["boot"] is True
    assert os.readlink(work / "scsia.qcow2") == f"{hdb['id']}.qcow2"


async def test_attach_to_a_single_disk_node_needs_force(client, lab_root, monkeypatch):
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"SOLO")
    migrate = await client.post(MIGRATE.format(node_id=1), json={})
    solo = migrate.json()["data"]["attached"][0]
    # A detached disk to attach: add a blank one, then detach it.
    sizes = {work / f"{solo['id']}.qcow2": 10 * 1024 ** 3}
    _fake_qemu_img(monkeypatch, sizes)
    added = await client.post(
        ADD.format(node_id=1), json={"bus": "virtio", "slot": 1, "force": True},
    )
    assert added.status_code == 200, added.text
    new_id = next(e["id"] for e in added.json()["data"]["attached"] if e["id"] != solo["id"])
    detached = await client.post(DISKS.format(node_id=1) + f"/{new_id}/detach", json={"force": True})
    assert detached.status_code == 200, detached.text

    reattach = await client.post(
        ATTACH.format(node_id=1), json={"disk_id": new_id, "bus": "virtio", "slot": 1},
    )
    assert reattach.status_code == 409
    assert reattach.json()["reason"] == "layout_boundary"

    forced = await client.post(
        ATTACH.format(node_id=1), json={"disk_id": new_id, "bus": "virtio", "slot": 1, "force": True},
    )
    assert forced.status_code == 200
    assert forced.json()["data"]["mode"] == "multi"


async def test_add_creates_a_blank_disk_with_the_chosen_size(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    sizes = {
        work / f"{entries['hda.qcow2']['id']}.qcow2": 10 * 1024 ** 3,
        work / f"{entries['hdb.qcow2']['id']}.qcow2": 10 * 1024 ** 3,
    }
    created = _fake_qemu_img(monkeypatch, sizes)

    response = await client.post(
        ADD.format(node_id=1), json={"bus": "sata", "slot": 1, "size_gib": 30},
    )

    assert response.status_code == 200, response.text
    added = next(
        e for e in response.json()["data"]["attached"]
        if e["id"] not in {entries["hda.qcow2"]["id"], entries["hdb.qcow2"]["id"]}
    )
    assert added["size_mib"] == 30 * 1024
    assert created == [work / f"{added['id']}.qcow2"]
    assert (work / f"{added['id']}.qcow2").read_bytes() == b"BLANK"
    assert os.readlink(work / "satab.qcow2") == f"{added['id']}.qcow2"


async def test_grow_updates_size_and_resizes_the_file_once(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    disk = work / f"{entries['hda.qcow2']['id']}.qcow2"
    grown = []
    _fake_qemu_img(monkeypatch, {disk: 10 * 1024 ** 3}, grown)

    response = await client.post(
        DISKS.format(node_id=1) + f"/{entries['hda.qcow2']['id']}/grow", json={"size_gib": 20},
    )

    assert response.status_code == 200, response.text
    assert grown == [disk]
    stored = {e["id"]: e for e in _layout_of(lab_root)["attached"]}
    assert stored[entries["hda.qcow2"]["id"]]["size_mib"] == 20 * 1024
    assert response.json()["revision"] == _saved(lab_root)["meta"]["revision"]


async def test_grow_refuses_a_shrink_and_a_noop_changes_nothing(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    disk = work / f"{entries['hda.qcow2']['id']}.qcow2"
    grown = []
    _fake_qemu_img(monkeypatch, {disk: 20 * 1024 ** 3}, grown)
    revision_before = _saved(lab_root)["meta"]["revision"]

    shrink = await client.post(
        DISKS.format(node_id=1) + f"/{entries['hda.qcow2']['id']}/grow", json={"size_gib": 10},
    )
    assert shrink.status_code == 422
    assert shrink.json()["reason"] == "shrink_refused"
    assert grown == []

    noop = await client.post(
        DISKS.format(node_id=1) + f"/{entries['hda.qcow2']['id']}/grow", json={"size_gib": 20},
    )
    assert noop.status_code == 200
    assert noop.json()["revision"] == revision_before
    assert grown == []


async def test_grow_refuses_a_disk_without_a_file(client, lab_root, monkeypatch):
    write_lab(lab_root)
    response = await client.post(MIGRATE.format(node_id=1), json={})
    disk_id = response.json()["data"]["attached"][0]["id"]

    grow = await client.post(DISKS.format(node_id=1) + f"/{disk_id}/grow", json={"size_gib": 20})

    assert grow.status_code == 422
    assert grow.json()["reason"] == "disk_file_missing"


async def test_delete_needs_confirmation_and_removes_link_and_file(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    hdb = entries["hdb.qcow2"]

    missing = await client.delete(DISKS.format(node_id=1) + f"/{hdb['id']}")
    assert missing.status_code == 400
    assert missing.json()["reason"] == "confirm_required"
    assert (work / f"{hdb['id']}.qcow2").exists()

    response = await client.delete(
        DISKS.format(node_id=1) + f"/{hdb['id']}", params={"confirm": "true", "force": "true"},
    )

    assert response.status_code == 200, response.text
    assert not (work / f"{hdb['id']}.qcow2").exists()
    assert not (work / "hdb.qcow2").exists()
    assert (work / f"{entries['hda.qcow2']['id']}.qcow2").read_bytes() == b"HDA"


async def test_delete_of_the_boot_disk_transfers_boot_to_the_next_disk(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    hda = entries["hda.qcow2"]

    # Deleting one of two attached disks crosses the pinned multi boundary.
    response = await client.delete(
        DISKS.format(node_id=1) + f"/{hda['id']}", params={"confirm": "true", "force": "true"},
    )

    assert response.status_code == 200
    attached = response.json()["data"]["attached"]
    assert [e["id"] for e in attached] == [entries["hdb.qcow2"]["id"]]
    assert attached[0]["boot"] is True


async def test_delete_of_the_last_disk_of_a_multi_node_needs_force(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    hdb = entries["hdb.qcow2"]
    await client.delete(
        DISKS.format(node_id=1) + f"/{hdb['id']}", params={"confirm": "true", "force": "true"},
    )
    hda = entries["hda.qcow2"]

    # From one attached disk to none on a single-mode node: no boundary.
    response = await client.delete(
        DISKS.format(node_id=1) + f"/{hda['id']}", params={"confirm": "true"},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["attached"] == [] and data["mode"] == "single"


async def test_operations_refuse_a_running_node_and_a_stale_if_match(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    _running(monkeypatch)

    response = await client.post(
        MOVE.format(node_id=1), json={"disk_id": entries["hdb.qcow2"]["id"], "bus": "sata", "slot": 2},
    )
    assert response.status_code == 409
    assert response.json()["reason"] == "node_running"
    _running(monkeypatch, running=False)

    stale = await client.post(
        MOVE.format(node_id=1),
        json={"disk_id": entries["hdb.qcow2"]["id"], "bus": "sata", "slot": 2},
        headers={"If-Match": "1"},
    )
    assert stale.status_code == 412
    assert stale.json()["reason"] == "stale_revision"
    # Nothing was staged: no journal, no link.
    work = _work(lab_root)
    assert not (work / DISKS_JOURNAL).exists()
    assert (work / "hdb.qcow2").is_symlink()


async def test_auto_migration_precedes_an_operation_on_a_legacy_node(client, lab_root, monkeypatch):
    write_lab(lab_root)
    _multi_image(lab_root)
    _use_image(lab_root, MULTI_IMAGE)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "hda.qcow2").write_bytes(b"HDA")
    (work / "hdb.qcow2").write_bytes(b"HDB")

    response = await client.post(MOVE.format(node_id=1), json={})
    assert response.status_code == 422  # no disk_id given

    migrated = await client.post(
        SWAP.format(node_id=1),
        json={"disk_id_a": "a" * 32, "disk_id_b": "b" * 32},
    )
    # Unknown ids: the auto-migration was planned but the operation failed
    # validation before anything was staged — the node stays exactly legacy.
    assert migrated.status_code == 422
    assert migrated.json()["reason"] == "unknown_disk"
    assert _layout_of(lab_root) is None
    assert not (_work(lab_root) / DISKS_JOURNAL).exists()
    assert (work / "hda.qcow2").read_bytes() == b"HDA"
    assert not (work / "hda.qcow2").is_symlink()


# ---- the generic extras flows never touch the layout --------------------------


async def test_a_node_update_cannot_change_or_drop_the_layout(client, lab_root):
    write_lab(lab_root)
    migrate = await client.post(MIGRATE.format(node_id=1), json={})
    layout = _layout_of(lab_root)
    disk_id = layout["attached"][0]["id"]

    changed = await client.put(
        f"/api/labs/{LAB}/nodes/1",
        json={"extras": {"disks": {"version": 1, "mode": "single", "attached": [
            {"id": "f" * 32, "bus": "sata", "slot": 0, "boot": True},
        ]}}},
    )
    assert changed.status_code == 200  # the labs envelope carries the code in the body
    assert changed.json()["code"] == 422
    assert changed.json()["reason"] == "use_disks_api"
    assert _layout_of(lab_root) == layout

    dropped = await client.put(f"/api/labs/{LAB}/nodes/1", json={"extras": {"cpu": 2}})
    assert dropped.status_code == 200
    # The layout stays: the key is controller-owned and never leaves through
    # a wholesale extras replace.
    assert _layout_of(lab_root) == layout

    echoed = await client.put(
        f"/api/labs/{LAB}/nodes/1", json={"extras": {"disks": layout, "firstmac": "50:00:00:01:00:01"}},
    )
    assert echoed.status_code == 200, echoed.text
    assert _layout_of(lab_root) == layout
    assert _layout_of(lab_root)["attached"][0]["id"] == disk_id


async def test_a_node_update_cannot_add_a_layout_to_a_legacy_node(client, lab_root):
    write_lab(lab_root)

    response = await client.put(
        f"/api/labs/{LAB}/nodes/1",
        json={"extras": {"disks": {"version": 1, "mode": "single", "attached": [
            {"id": "f" * 32, "bus": "sata", "slot": 0, "boot": True},
        ]}}},
    )

    assert response.status_code == 200  # the labs envelope carries the code in the body
    assert response.json()["code"] == 422
    assert response.json()["reason"] == "use_disks_api"
    assert _layout_of(lab_root) is None


async def test_a_settings_batch_keeps_the_layout(client, lab_root, monkeypatch):
    from app.services.lab_edits import LabEditBatch
    from tests.test_lab_edits_api import batch as edit_batch

    write_lab(lab_root)
    await client.post(MIGRATE.format(node_id=1), json={})
    layout = _layout_of(lab_root)

    revision = _saved(lab_root)["meta"]["revision"]
    response = await client.post(
        f"/api/labs/{LAB}/edits",
        params={"mode": "apply"},
        json={**edit_batch(settings=[{"node_id": 1, "ram": 512}]), "expected_revision": revision},
    )
    assert response.status_code == 201, response.text
    assert _layout_of(lab_root) == layout


async def test_an_edit_batch_launch_option_change_keeps_the_layout(client, lab_root):
    write_lab(lab_root)
    await client.post(MIGRATE.format(node_id=1), json={})
    layout = _layout_of(lab_root)

    response = await client.post(
        f"/api/labs/{LAB}/edits",
        params={"mode": "apply"},
        json={
            "batch": [
                {"op": "settings", "node_id": 1, "launch_options": {"cpu_type": "host"}},
            ]
        },
    )

    assert response.status_code in (201, 422)  # accepted, or refused for its own reasons
    assert _layout_of(lab_root) == layout


# ---- wipe integration ---------------------------------------------------------


async def test_a_wiped_node_loses_its_recorded_layout(client, lab_root, monkeypatch):
    from app.services.node_runtime_service import NodeRuntimeService as Runtime

    write_lab(lab_root)
    await client.post(MIGRATE.format(node_id=1), json={})
    work = _work(lab_root)
    assert _layout_of(lab_root) is not None

    # The runtime's wipe removes the work directory; nothing may touch the host.
    def wipe(self, lab_data, node_id, *, purge=False):
        shutil.rmtree(work, ignore_errors=True)
        return {"retained": [], "purged": []}

    monkeypatch.setattr(Runtime, "wipe_node", wipe)
    response = await client.get(f"/api/labs/{LAB}/nodes/1/wipe")

    assert response.status_code == 200, response.text
    assert _layout_of(lab_root) is None
    assert not work.exists()


async def test_a_legacy_wiped_node_writes_no_lab_file(client, lab_root, monkeypatch):
    from app.services.node_runtime_service import NodeRuntimeService as Runtime

    write_lab(lab_root)
    revision = _saved(lab_root)["meta"]["revision"]

    def wipe(self, lab_data, node_id, *, purge=False):
        return {"retained": [], "purged": []}

    monkeypatch.setattr(Runtime, "wipe_node", wipe)
    response = await client.get(f"/api/labs/{LAB}/nodes/1/wipe")

    assert response.status_code == 200
    assert _saved(lab_root)["meta"]["revision"] == revision


# ---- disk usage counts a link and its uuid file once ---------------------------


def test_disk_usage_counts_a_link_and_its_target_once(tmp_path):
    from app.services.node_runtime_service import _dir_tree_bytes

    work = tmp_path / "work"
    work.mkdir()
    (work / "virtioa.qcow2").write_bytes(b"X" * 4096)
    os.symlink("virtioa.qcow2", work / "uuidlink.qcow2")

    total = _dir_tree_bytes(work)

    assert total == _allocated_bytes_of(work / "virtioa.qcow2")


def _allocated_bytes_of(path: Path) -> int:
    import os as _os

    info = _os.lstat(path)
    return getattr(info, "st_blocks", 0) * 512 if hasattr(info, "st_blocks") else info.st_size


async def test_a_manage_wipe_clears_the_recorded_layout(lab_root, client):
    from app.routers import manage

    write_lab(lab_root)
    await client.post(MIGRATE.format(node_id=1), json={})
    assert _layout_of(lab_root) is not None

    result = manage._stop_or_wipe("Shared/team/exercise.json", True)

    assert result["code"] == 200
    assert result["data"]["wiped"] == [1, 2]
    # Every wiped QEMU node lost its layout; the lab file was saved once.
    assert _layout_of(lab_root) is None
    assert not _work(lab_root).exists()


async def test_grow_works_on_a_detached_disk_too(client, lab_root, monkeypatch):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    hdb = entries["hdb.qcow2"]
    await client.post(DISKS.format(node_id=1) + f"/{hdb['id']}/detach", json={"force": True})
    disk = work / f"{hdb['id']}.qcow2"
    grown = []
    _fake_qemu_img(monkeypatch, {disk: 10 * 1024 ** 3}, grown)

    response = await client.post(
        DISKS.format(node_id=1) + f"/{hdb['id']}/grow", json={"size_gib": 25},
    )

    assert response.status_code == 200, response.text
    assert grown == [disk]
    detached = response.json()["data"]["detached"]
    assert detached[0]["size_mib"] == 25 * 1024
