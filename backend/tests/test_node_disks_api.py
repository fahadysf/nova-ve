# SPDX-License-Identifier: Apache-2.0

"""#701 Lane 1: the read-only node disks endpoint.

``GET /api/labs/{lab}/nodes/{node_id}/disks`` answers a managed node's layout
(with file existence and orphans), a legacy node's derived plan (creating
nothing), and a remote node's recorded layout only. Malformed ``extras.disks``
is a typed refusal, never a silent fallback to name derivation.
"""

import json
import os
from pathlib import Path

import pytest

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
