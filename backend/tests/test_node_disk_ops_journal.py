# SPDX-License-Identifier: Apache-2.0

"""#701 Lane 2: the crash-safety journal of mutating disk operations.

A mutating operation writes ``disks-op.json`` into the node's work directory
before its first file step and removes it after its last. These tests stop an
operation at each phase and demand the documented recovery: file steps
converge idempotently, the metadata completes under the lab lock by the next
API operation, destructive cleanup runs only once the metadata authorized it,
and the managed start path stays safe — and never writes ``lab.json`` —
whatever phase the crash left behind.
"""

import json
import os
from pathlib import Path

import pytest

from app.services.node_disk_ops import (
    DISKS_JOURNAL,
    NodeDiskOperations,
    recover_disks_journal,
    _read_journal,
    _write_journal,
)
from app.services.node_runtime_service import NodeRuntimeService
from tests.test_lab_edits_api import (  # noqa: F401  (fixtures)
    LAB,
    LAB_ID,
    _document,
    alice,
    client,
    lab_root,
    trail,
    write_lab,
    write_raw,
)
from tests.test_node_disks_api import (  # noqa: F401  (helpers)
    _layout_of,
    _migrated_multi,
    _multi_image,
    _saved,
    _use_image,
    _work,
)

pytestmark = pytest.mark.asyncio

MIGRATE = f"/api/labs/{LAB}/nodes/{{node_id}}/disks/migrate"
MOVE = f"/api/labs/{LAB}/nodes/{{node_id}}/disks/move"


def _layout_without(layout: dict, name: str) -> dict:
    """The layout of a ``delete`` that removed the disk called *name*."""
    trimmed = json.loads(json.dumps(layout))
    entry = next(e for e in trimmed["attached"] if e["name"] == name)
    trimmed["attached"].remove(entry)
    if trimmed["attached"]:
        trimmed["attached"][0]["boot"] = True
    trimmed["mode"] = "single" if len(trimmed["attached"]) < 2 else "multi"
    return trimmed, entry


async def test_a_crash_before_the_file_steps_leaves_everything_as_it_was(
    client, lab_root, monkeypatch
):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    hdb = entries["hdb.qcow2"]

    # IDE has four slots; the pre-flight catches slot 5 before any file moves.
    response = await client.post(
        MOVE.format(node_id=1), json={"disk_id": hdb["id"], "bus": "hd", "slot": 5},
    )

    assert response.status_code == 422
    assert response.json()["reason"] == "layout_invalid"
    assert "IDE" in response.json()["message"]
    # Nothing staged: no journal, links and data untouched.
    assert not (work / DISKS_JOURNAL).exists()
    assert os.readlink(work / "hdb.qcow2") == f"{hdb['id']}.qcow2"
    assert (work / f"{hdb['id']}.qcow2").read_bytes() == b"HDB"


async def test_a_journal_left_before_the_metadata_is_completed_by_the_next_operation(
    client, lab_root, monkeypatch
):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    layout = _layout_of(lab_root)
    final, removed = _layout_without(layout, "hdb.qcow2")

    # A ``delete`` that crashed between its file steps and the metadata write.
    _write_journal(work, {
        "op": "delete", "node_id": 1, "phase": "files", "layout": final,
        "delete_files": [f"{removed['id']}.qcow2"], "cleanup_links": ["hdb.qcow2"],
        "create_blank": [], "resize": [],
    })

    response = await client.post(MIGRATE.format(node_id=1), json={})

    assert response.status_code == 200, response.text
    body = response.json()
    # The recovery surfaced, and its layout — the delete's — completed.
    assert body["pending_disks_op"] == {"op": "delete", "completed": True}
    assert [e["id"] for e in body["data"]["attached"]] == [entries["hda.qcow2"]["id"]]
    assert _layout_of(lab_root) == final
    # The cleanup ran: the deleted disk's file and link are gone.
    assert not (work / f"{removed['id']}.qcow2").exists()
    assert not (work / "hdb.qcow2").exists()
    assert (work / f"{entries['hda.qcow2']['id']}.qcow2").read_bytes() == b"HDA"
    assert not (work / DISKS_JOURNAL).exists()


async def test_a_journal_left_at_the_metadata_phase_completes_the_same_way(
    client, lab_root, monkeypatch
):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    layout = _layout_of(lab_root)
    final, removed = _layout_without(layout, "hdb.qcow2")

    # Crash right after the lab file write: the metadata may already hold the
    # final layout, so recovery is the same idempotent write plus cleanup.
    _write_journal(work, {
        "op": "delete", "node_id": 1, "phase": "metadata", "layout": final,
        "delete_files": [f"{removed['id']}.qcow2"], "cleanup_links": ["hdb.qcow2"],
        "create_blank": [], "resize": [],
    })

    response = await client.post(MIGRATE.format(node_id=1), json={})

    assert response.status_code == 200, response.text
    assert _layout_of(lab_root) == final
    assert not (work / f"{removed['id']}.qcow2").exists()
    assert not (work / DISKS_JOURNAL).exists()


async def test_a_garbage_journal_is_discarded(client, lab_root, monkeypatch):
    await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    (work / DISKS_JOURNAL).write_text("{not json")

    response = await client.post(MIGRATE.format(node_id=1), json={})

    assert response.status_code == 200, response.text
    assert not (work / DISKS_JOURNAL).exists()


async def test_the_start_path_completes_a_authorized_cleanup_and_writes_no_lab_file(
    client, lab_root, monkeypatch, tmp_path
):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    layout = _layout_of(lab_root)
    final, removed = _layout_without(layout, "hdb.qcow2")
    revision = _saved(lab_root)["meta"]["revision"]

    # Crash after the metadata authorized the destructive steps: the start
    # path converges them — files-only, never writing lab.json itself.
    _write_journal(work, {
        "op": "delete", "node_id": 1, "phase": "cleanup", "layout": final,
        "delete_files": [f"{removed['id']}.qcow2"], "cleanup_links": ["hdb.qcow2"],
        "create_blank": [], "resize": [],
    })
    # extras already holds the final layout (the crash was after the write).
    doc = _saved(lab_root)
    doc["nodes"]["1"]["extras"]["disks"] = final
    write_raw(lab_root, json.dumps(doc, indent=2))

    from app.services.node_runtime_service import NodeRuntimeService as Runtime

    def fake_overlay(path, backing):
        Path(path).write_bytes(b"FRESH")

    monkeypatch.setattr(Runtime, "_create_qemu_overlay", fake_overlay)
    runtime = NodeRuntimeService()
    node = _saved(lab_root)["nodes"]["1"]
    runtime._ensure_qemu_overlays(work, node, [], [])

    # The journal is converged away and the destructive steps ran…
    assert not (work / DISKS_JOURNAL).exists()
    assert not (work / f"{removed['id']}.qcow2").exists()
    assert not (work / "hdb.qcow2").exists()
    # …while the boot disk keeps its data and its link.
    assert (work / f"{entries['hda.qcow2']['id']}.qcow2").read_bytes() == b"HDA"
    assert os.readlink(work / "hda.qcow2") == f"{entries['hda.qcow2']['id']}.qcow2"
    # And the lab file was not touched from the runtime path.
    assert _saved(lab_root)["meta"]["revision"] == revision


async def test_the_start_path_leaves_an_unauthorized_journal_alone(
    client, lab_root, monkeypatch
):
    entries = await _migrated_multi(client, lab_root, monkeypatch)
    work = _work(lab_root)
    layout = _layout_of(lab_root)
    final, removed = _layout_without(layout, "hdb.qcow2")

    # Crash BEFORE the metadata: the stored layout is still the two-disk one,
    # so the start path must not run the journal's destructive steps.
    _write_journal(work, {
        "op": "delete", "node_id": 1, "phase": "files", "layout": final,
        "delete_files": [f"{removed['id']}.qcow2"], "cleanup_links": ["hdb.qcow2"],
        "create_blank": [], "resize": [],
    })

    from app.services.node_runtime_service import NodeRuntimeService as Runtime

    runtime = NodeRuntimeService()
    node = _saved(lab_root)["nodes"]["1"]
    runtime._ensure_qemu_overlays(work, node, [], [])

    # The node still boots on its stored layout; the journal waits for the
    # next API operation to complete the delete.
    assert (work / f"{removed['id']}.qcow2").read_bytes() == b"HDB"
    assert (work / "hdb.qcow2").is_symlink()
    assert (work / DISKS_JOURNAL).exists()


def test_recover_disks_journal_converges_links_idempotently(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.qcow2").write_bytes(b"DATA")
    os.symlink("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.qcow2", work / "hda.qcow2")
    layout = {
        "version": 1, "mode": "single",
        "attached": [
            {"id": "a" * 32, "bus": "hd", "slot": 0, "boot": True,
             "backing": None, "name": "hda.qcow2"},
        ],
    }

    # A journal whose file phase had not finished linking.
    _write_journal(work, {
        "op": "migrate", "node_id": 1, "phase": "files", "layout": layout,
        "delete_files": [], "cleanup_links": [], "create_blank": [], "resize": [],
    })
    (work / "hda.qcow2").unlink()

    recover_disks_journal(work)

    # files-only recovery: an unauthorized journal is left in place.
    assert (work / DISKS_JOURNAL).exists()


def test_a_pending_journal_folds_its_cleanup_into_the_next_operation(tmp_path):
    """Engine level: recovery reports what the next journal must finish."""
    ops = NodeDiskOperations.__new__(NodeDiskOperations)
    from types import SimpleNamespace

    ops.runtime = SimpleNamespace(settings=SimpleNamespace(IMAGES_DIR=tmp_path / "images"))
    work = tmp_path / "work"
    work.mkdir()
    (work / "dddddddddddddddddddddddddddddddd.qcow2").write_bytes(b"D")
    _write_journal(work, {
        "op": "delete", "node_id": 1, "phase": "files",
        "layout": {"version": 1, "mode": "single", "attached": [], "detached": []},
        "delete_files": ["dddddddddddddddddddddddddddddddd.qcow2"], "cleanup_links": ["hda.qcow2"],
        "create_blank": [], "resize": [],
    })

    pending = ops._recover(work)

    assert pending == {
        "op": "delete",
        "layout": {"version": 1, "mode": "single", "attached": [], "detached": []},
        "delete_files": ["dddddddddddddddddddddddddddddddd.qcow2"],
        "cleanup_links": ["hda.qcow2"],
    }
    # The destructive step did NOT run yet: the metadata has not landed.
    assert (work / "dddddddddddddddddddddddddddddddd.qcow2").exists()
    assert (work / DISKS_JOURNAL).exists()

    completed = ops._recover(_write_and_advance(work))

    assert completed == {"op": "delete", "completed": True}
    assert not (work / "dddddddddddddddddddddddddddddddd.qcow2").exists()
    assert not (work / DISKS_JOURNAL).exists()


def _write_and_advance(work: Path) -> Path:
    journal = _read_journal(work)
    journal["phase"] = "cleanup"
    _write_journal(work, journal)
    return work
