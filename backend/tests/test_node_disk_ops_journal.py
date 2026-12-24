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
    DiskOpError,
    NodeDiskOperations,
    publish_config_restore,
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
    _running,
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


# ---- #767 task 7: publishing a restored boot disk, crash-safely ---------------
#
# A config restore republishes the node's one effective disk from a verified
# staged file. The journal is a ``config-restore`` kind: confined relative
# names only, no payload. These tests stop the publication at every crash
# point and demand the documented convergence, for the pure helper, the
# engine method and the common QEMU start path.


def _restore_journal(work: Path, target: str, stage: str, rollback: str, phase="publish") -> dict:
    journal = {
        "kind": "config-restore",
        "phase": phase,
        "target": target,
        "stage": stage,
        "rollback": rollback,
    }
    _write_journal(work, journal)
    return journal


def _rollback_names(work: Path) -> list[str]:
    return [p.name for p in work.iterdir() if p.name.startswith(".config-restore-rollback-")]


def test_publish_config_restore_replaces_an_existing_target_and_cleans_up(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    target = work / "virtioa.qcow2"
    target.write_bytes(b"ORIGINAL")
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED")

    outcome = publish_config_restore(work, target, staged)

    assert outcome["outcome"] == "restored"
    assert target.read_bytes() == b"RESTORED"
    assert not staged.exists()
    assert _rollback_names(work) == []
    assert not (work / DISKS_JOURNAL).exists()


def test_publish_config_restore_creates_the_target_when_none_exists(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    target = work / "virtioa.qcow2"
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED")

    outcome = publish_config_restore(work, target, staged)

    assert outcome["outcome"] == "restored"
    assert target.read_bytes() == b"RESTORED"
    assert not (work / DISKS_JOURNAL).exists()


def test_publish_config_restore_refuses_traversal_symlinks_and_nonregular_files(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "escape.qcow2"
    outside.write_bytes(b"OUTSIDE")
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED")

    with pytest.raises(DiskOpError):
        publish_config_restore(work, work / ".." / "escape.qcow2", staged)
    with pytest.raises(DiskOpError):
        publish_config_restore(work, outside, staged)
    with pytest.raises(DiskOpError):
        publish_config_restore(work, work / "virtioa.qcow2", outside)
    os.symlink("escape.qcow2", work / "linked-target.qcow2")
    with pytest.raises(DiskOpError):
        publish_config_restore(work, work / "linked-target.qcow2", staged)
    os.symlink(".restore-stage", work / "linked-stage.qcow2")
    with pytest.raises(DiskOpError):
        publish_config_restore(work, work / "virtioa.qcow2", work / "linked-stage.qcow2")
    # A symlinked work directory is an escape in itself.
    symlinked = tmp_path / "linked-work"
    os.symlink(work, symlinked)
    with pytest.raises(DiskOpError):
        publish_config_restore(symlinked, symlinked / "virtioa.qcow2", symlinked / ".restore-stage")
    # A directory is never a valid stage or target.
    (work / "a-directory").mkdir()
    with pytest.raises(DiskOpError):
        publish_config_restore(work, work / "virtioa.qcow2", work / "a-directory")
    # Nothing was published and nothing was deleted.
    assert outside.read_bytes() == b"OUTSIDE"
    assert staged.read_bytes() == b"RESTORED"
    assert not (work / DISKS_JOURNAL).exists()


def test_publish_config_restore_allows_symlinked_ancestors_above_the_work_dir(tmp_path):
    # TMP_DIR parents may be symlinks (macOS /var -> /private/var, a data-volume
    # mount): only symlinks at or below the work directory are an escape.
    real = tmp_path / "real-storage"
    work = real / "work"
    work.mkdir(parents=True)
    link = tmp_path / "linked-tmp"
    os.symlink(real, link)
    linked_work = link / "work"

    target = linked_work / "virtioa.qcow2"
    staged = linked_work / ".restore-stage"
    staged.write_bytes(b"RESTORED")

    outcome = publish_config_restore(linked_work, target, staged)

    assert outcome["outcome"] == "restored"
    assert (work / "virtioa.qcow2").read_bytes() == b"RESTORED"

    # A symlink at or below the work directory is still refused, for both the
    # target and the stage, even when it only carries an ancestor segment.
    os.symlink(tmp_path, work / "linked-subdir")
    staged2 = linked_work / ".restore-stage-2"
    staged2.write_bytes(b"RESTORED")
    with pytest.raises(DiskOpError):
        publish_config_restore(
            linked_work, linked_work / "linked-subdir" / "escape.qcow2", staged2
        )
    with pytest.raises(DiskOpError):
        publish_config_restore(
            linked_work, linked_work / "virtioa.qcow2", linked_work / "linked-subdir" / "stage.qcow2"
        )
    assert (work / "virtioa.qcow2").read_bytes() == b"RESTORED"
    assert staged2.read_bytes() == b"RESTORED"


def test_publish_config_restore_crashing_before_the_first_rename_leaves_the_original(
    tmp_path, monkeypatch,
):
    import app.services.node_disk_ops as disk_ops

    work = tmp_path / "work"
    work.mkdir()
    target = work / "virtioa.qcow2"
    target.write_bytes(b"ORIGINAL")
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED")

    real_replace = os.replace
    calls = []

    def crash_on_first_rename(src, dst, *args, **kwargs):
        if not calls and Path(dst).name != DISKS_JOURNAL:
            calls.append((src, dst))
            raise OSError("injected crash")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(disk_ops.os, "replace", crash_on_first_rename)

    with pytest.raises(DiskOpError) as err:
        publish_config_restore(work, target, staged)
    assert err.value.reason == "restore_publish_failed"
    # The failure converged before reporting: the original is exactly where
    # it was, the leftover stage and the journal are gone, no success was
    # reported, and no rollback file was left behind.
    assert target.read_bytes() == b"ORIGINAL"
    assert not staged.exists()
    assert _rollback_names(work) == []
    assert not (work / DISKS_JOURNAL).exists()

    # Startup recovery has nothing left to do and changes nothing.
    monkeypatch.setattr(disk_ops.os, "replace", real_replace)
    recover_disks_journal(work)
    assert target.read_bytes() == b"ORIGINAL"


def test_a_failed_rollback_keeps_recovery_from_publishing_the_stage(tmp_path, monkeypatch):
    """Stage rename AND rollback rename both fail: the journal must go durable
    at the rollback phase so recovery boots the ORIGINAL, never the stage."""
    import app.services.node_disk_ops as disk_ops

    work = tmp_path / "work"
    work.mkdir()
    target = work / "virtioa.qcow2"
    target.write_bytes(b"ORIGINAL")
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED")

    real_replace = os.replace
    renames = []

    def flaky_rename(src, dst, *args, **kwargs):
        if Path(dst).name == DISKS_JOURNAL:
            return real_replace(src, dst, *args, **kwargs)
        renames.append((Path(src).name, Path(dst).name))
        if len(renames) in (2, 3):  # stage->target, then rollback->target
            raise OSError(f"injected failure at rename {len(renames)}")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(disk_ops.os, "replace", flaky_rename)

    with pytest.raises(DiskOpError) as err:
        publish_config_restore(work, target, staged)
    assert err.value.reason == "restore_publish_failed"

    # The rollback intent is durable and every byte is where it belongs.
    journal = _read_journal(work)
    assert journal["kind"] == "config-restore"
    assert journal["phase"] == "rollback"
    assert _rollback_names(work) == [journal["rollback"]]
    assert journal["rollback"].startswith(".config-restore-rollback-")
    for name in (journal["target"], journal["stage"], journal["rollback"]):
        assert not Path(name).is_absolute()
        assert ".." not in Path(name).parts
    assert "payload" not in journal
    assert (work / journal["rollback"]).read_bytes() == b"ORIGINAL"
    assert staged.read_bytes() == b"RESTORED"
    assert not target.exists()

    # The next start boots the ORIGINAL; the stage is never published and the
    # original is never deleted in its favor.
    monkeypatch.setattr(disk_ops.os, "replace", real_replace)
    recover_disks_journal(work)

    assert target.read_bytes() == b"ORIGINAL"
    assert _rollback_names(work) == []
    assert not staged.exists()
    assert not (work / DISKS_JOURNAL).exists()


def test_a_crash_between_the_rollback_phase_and_the_rollback_rename(tmp_path, monkeypatch):
    """The process dies after the rollback phase landed but before the
    rollback rename ran: recovery still boots the ORIGINAL."""
    import app.services.node_disk_ops as disk_ops

    work = tmp_path / "work"
    work.mkdir()
    target = work / "virtioa.qcow2"
    target.write_bytes(b"ORIGINAL")
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED")

    real_replace = os.replace
    renames = []

    def crashing_rename(src, dst, *args, **kwargs):
        if Path(dst).name == DISKS_JOURNAL:
            return real_replace(src, dst, *args, **kwargs)
        renames.append((Path(src).name, Path(dst).name))
        if len(renames) == 2:
            raise OSError("injected stage rename failure")
        if len(renames) == 3:
            raise KeyboardInterrupt  # the process dies mid-converge
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(disk_ops.os, "replace", crashing_rename)

    with pytest.raises(KeyboardInterrupt):
        publish_config_restore(work, target, staged)

    journal = _read_journal(work)
    assert journal["phase"] == "rollback"
    assert (work / journal["rollback"]).read_bytes() == b"ORIGINAL"
    assert staged.read_bytes() == b"RESTORED"
    assert not target.exists()

    monkeypatch.setattr(disk_ops.os, "replace", real_replace)
    recover_disks_journal(work)

    assert target.read_bytes() == b"ORIGINAL"
    assert _rollback_names(work) == []
    assert not staged.exists()
    assert not (work / DISKS_JOURNAL).exists()


def test_recovery_after_the_first_rename_publishes_the_verified_stage(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".config-restore-rollback-deadbeef").write_bytes(b"ORIGINAL")
    (work / ".restore-stage").write_bytes(b"RESTORED")
    _restore_journal(work, "virtioa.qcow2", ".restore-stage", ".config-restore-rollback-deadbeef")

    recover_disks_journal(work)

    assert (work / "virtioa.qcow2").read_bytes() == b"RESTORED"
    assert not (work / ".restore-stage").exists()
    assert _rollback_names(work) == []
    assert not (work / DISKS_JOURNAL).exists()


def test_recovery_after_the_second_rename_keeps_the_new_target(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "virtioa.qcow2").write_bytes(b"RESTORED")
    (work / ".config-restore-rollback-deadbeef").write_bytes(b"ORIGINAL")
    _restore_journal(work, "virtioa.qcow2", ".restore-stage", ".config-restore-rollback-deadbeef", phase="cleanup")

    recover_disks_journal(work)

    assert (work / "virtioa.qcow2").read_bytes() == b"RESTORED"
    assert _rollback_names(work) == []
    assert not (work / DISKS_JOURNAL).exists()


def test_recovery_with_no_stage_and_no_target_restores_the_rollback(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".config-restore-rollback-deadbeef").write_bytes(b"ORIGINAL")
    _restore_journal(work, "virtioa.qcow2", ".restore-stage", ".config-restore-rollback-deadbeef")

    recover_disks_journal(work)

    assert (work / "virtioa.qcow2").read_bytes() == b"ORIGINAL"
    assert _rollback_names(work) == []
    assert not (work / DISKS_JOURNAL).exists()


def test_a_cleanup_failure_reports_pending_and_startup_recovery_finishes(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    target = work / "virtioa.qcow2"
    target.write_bytes(b"ORIGINAL")
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED")

    real_unlink = Path.unlink
    fail_cleanup = {"on": True}

    def flaky_unlink(self, *args, **kwargs):
        if fail_cleanup["on"] and self.name.startswith(".config-restore-rollback-"):
            raise OSError("injected cleanup failure")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)

    outcome = publish_config_restore(work, target, staged)

    # The restore is published; the journal stays for the cleanup that failed.
    assert outcome["outcome"] == "restored_cleanup_pending"
    assert target.read_bytes() == b"RESTORED"
    assert _rollback_names(work) != []
    journal = _read_journal(work)
    assert journal["kind"] == "config-restore"
    assert journal["phase"] == "cleanup"

    fail_cleanup["on"] = False
    recover_disks_journal(work)

    assert _rollback_names(work) == []
    assert not (work / DISKS_JOURNAL).exists()


def test_recovery_of_a_corrupt_config_restore_journal_preserves_everything(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "virtioa.qcow2").write_bytes(b"ONLY-DISK")
    _restore_journal(work, "../escape.qcow2", ".restore-stage", ".config-restore-rollback-x")

    with pytest.raises(DiskOpError):
        recover_disks_journal(work)

    # Nothing was unlinked; the journal is preserved as the recovery record.
    assert (work / "virtioa.qcow2").read_bytes() == b"ONLY-DISK"
    assert (work / DISKS_JOURNAL).exists()

    # A journal naming no remaining disk fails the same safe way.
    (work / "virtioa.qcow2").unlink()
    _restore_journal(work, "virtioa.qcow2", ".restore-stage", ".config-restore-rollback-x")
    with pytest.raises(DiskOpError):
        recover_disks_journal(work)
    assert (work / DISKS_JOURNAL).exists()


def test_the_engine_recovery_completes_a_config_restore_journal(tmp_path):
    ops = NodeDiskOperations.__new__(NodeDiskOperations)
    from types import SimpleNamespace

    ops.runtime = SimpleNamespace(settings=SimpleNamespace(IMAGES_DIR=tmp_path / "images"))
    work = tmp_path / "work"
    work.mkdir()
    (work / ".config-restore-rollback-deadbeef").write_bytes(b"ORIGINAL")
    _restore_journal(work, "virtioa.qcow2", ".restore-stage", ".config-restore-rollback-deadbeef")

    completed = ops._recover(work)

    assert completed == {"kind": "config-restore", "completed": True}
    assert (work / "virtioa.qcow2").read_bytes() == b"ORIGINAL"
    assert not (work / DISKS_JOURNAL).exists()


# ---- the engine method: resolution, refusals, lock ----------------------------


async def test_publish_config_restore_targets_the_managed_data_file_behind_the_link(
    client, lab_root, monkeypatch
):
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"LEGACY-DATA")
    migrate = await client.post(MIGRATE.format(node_id=1), json={})
    assert migrate.status_code == 200, migrate.text
    disk_id = migrate.json()["data"]["attached"][0]["id"]
    layout_before = _layout_of(lab_root)
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED-DATA")

    outcome = NodeDiskOperations().publish_config_restore(_saved(lab_root), 1, staged)

    # The #701 data file carries the restored bytes; the presentation link is
    # untouched and still resolves to it; the layout never changed.
    assert outcome["outcome"] == "restored"
    assert (work / f"{disk_id}.qcow2").read_bytes() == b"RESTORED-DATA"
    assert os.readlink(work / "virtioa.qcow2") == f"{disk_id}.qcow2"
    assert _layout_of(lab_root) == layout_before
    assert not (work / DISKS_JOURNAL).exists()
    assert _rollback_names(work) == []


async def test_publish_config_restore_on_a_legacy_node_targets_the_overlay(client, lab_root):
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"ORIGINAL")
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED-DATA")

    outcome = NodeDiskOperations().publish_config_restore(_saved(lab_root), 1, staged)

    assert outcome["outcome"] == "restored"
    assert (work / "virtioa.qcow2").read_bytes() == b"RESTORED-DATA"
    assert _layout_of(lab_root) is None
    assert not (work / DISKS_JOURNAL).exists()


async def test_publish_config_restore_lands_on_the_new_overlay_when_only_the_base_exists(
    client, lab_root
):
    # Legacy: the base image is the effective disk, so the restore creates the
    # overlay the node would have started with — never writing the base image.
    write_lab(lab_root)
    work = _work(lab_root)
    staged = work / ".restore-stage"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"RESTORED-DATA")

    outcome = NodeDiskOperations().publish_config_restore(_saved(lab_root), 1, staged)

    assert outcome["outcome"] == "restored"
    assert (work / "virtioa.qcow2").read_bytes() == b"RESTORED-DATA"
    image = lab_root.parent / "images_dir" / "qemu" / "router-1.0" / "hda.qcow2"
    assert image.read_bytes() == b"test-image"

    # Managed: same, with the disk-id data file the layout already names.
    migrate = await client.post(MIGRATE.format(node_id=1), json={})
    assert migrate.status_code == 200, migrate.text
    disk_id = migrate.json()["data"]["attached"][0]["id"]
    staged2 = work / ".restore-stage-2"
    staged2.write_bytes(b"RESTORED-AGAIN")

    outcome = NodeDiskOperations().publish_config_restore(_saved(lab_root), 1, staged2)

    assert outcome["outcome"] == "restored"
    assert (work / f"{disk_id}.qcow2").read_bytes() == b"RESTORED-AGAIN"
    assert os.readlink(work / "virtioa.qcow2") == f"{disk_id}.qcow2"


async def test_a_new_restore_converges_the_journal_a_crashed_restore_left(
    client, lab_root, monkeypatch
):
    import app.services.node_disk_ops as disk_ops

    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"ORIGINAL")
    staged_a = work / ".restore-stage-a"
    staged_a.write_bytes(b"RESTORED-A")

    # Restore A crashes at the stage rename: the journal stays at publish,
    # the original sits in the rollback, the stage survived.
    real_replace = os.replace
    renames = []

    def crash_stage_rename(src, dst, *args, **kwargs):
        if Path(dst).name == DISKS_JOURNAL:
            return real_replace(src, dst, *args, **kwargs)
        renames.append(1)
        if len(renames) == 2:
            raise KeyboardInterrupt  # the process dies mid-publish
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(disk_ops.os, "replace", crash_stage_rename)
    with pytest.raises(KeyboardInterrupt):
        NodeDiskOperations().publish_config_restore(_saved(lab_root), 1, staged_a)
    monkeypatch.setattr(disk_ops.os, "replace", real_replace)

    assert (work / DISKS_JOURNAL).exists()
    assert _rollback_names(work) != []
    assert staged_a.exists()
    assert not (work / "virtioa.qcow2").exists()

    # Restore B, without any start in between: A's journal converges first.
    staged_b = work / ".restore-stage-b"
    staged_b.write_bytes(b"RESTORED-B")
    outcome = NodeDiskOperations().publish_config_restore(_saved(lab_root), 1, staged_b)

    assert outcome["outcome"] == "restored"
    assert (work / "virtioa.qcow2").read_bytes() == b"RESTORED-B"
    assert _rollback_names(work) == []
    assert not staged_a.exists()
    assert not staged_b.exists()
    assert not (work / DISKS_JOURNAL).exists()


async def test_publish_config_restore_refuses_while_a_disk_operation_journal_is_pending(
    client, lab_root, monkeypatch
):
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"LEGACY-DATA")
    migrate = await client.post(MIGRATE.format(node_id=1), json={})
    assert migrate.status_code == 200, migrate.text
    disk_id = migrate.json()["data"]["attached"][0]["id"]
    layout = _layout_of(lab_root)
    final, removed = _layout_without(layout, "virtioa.qcow2")

    # A delete that crashed after its file steps, before the metadata write:
    # the journal still holds the cleanup that only the metadata authorizes.
    journal_bytes = json.dumps(
        {
            "op": "delete", "node_id": 1, "phase": "metadata", "layout": final,
            "delete_files": [f"{removed['id']}.qcow2"], "cleanup_links": ["virtioa.qcow2"],
            "create_blank": [], "resize": [],
        },
        indent=2, sort_keys=True,
    )
    (work / DISKS_JOURNAL).write_text(journal_bytes)
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED")

    with pytest.raises(DiskOpError) as err:
        NodeDiskOperations().publish_config_restore(_saved(lab_root), 1, staged)

    assert err.value.code == 409
    assert err.value.reason == "disk_op_pending"
    # The original journal is byte-for-byte intact and nothing was renamed.
    assert (work / DISKS_JOURNAL).read_text() == journal_bytes
    assert (work / f"{disk_id}.qcow2").read_bytes() == b"LEGACY-DATA"
    assert os.readlink(work / "virtioa.qcow2") == f"{disk_id}.qcow2"
    assert staged.read_bytes() == b"RESTORED"
    assert _rollback_names(work) == []

    # The disks API's finish later performs the recorded cleanup exactly.
    NodeDiskOperations().finish(_saved(lab_root), 1)
    assert not (work / f"{disk_id}.qcow2").exists()
    assert not (work / "virtioa.qcow2").exists()
    assert not (work / DISKS_JOURNAL).exists()


async def test_publish_config_restore_proceeds_once_a_disk_operation_journal_completed(
    client, lab_root, monkeypatch
):
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"LEGACY-DATA")
    migrate = await client.post(MIGRATE.format(node_id=1), json={})
    assert migrate.status_code == 200, migrate.text
    disk_id = migrate.json()["data"]["attached"][0]["id"]
    layout = _layout_of(lab_root)
    final, removed = _layout_without(layout, "virtioa.qcow2")

    # Crash after the metadata authorized the destructive steps: recovery
    # completes the journal, and the restore publishes normally afterwards.
    _write_journal(work, {
        "op": "delete", "node_id": 1, "phase": "cleanup", "layout": final,
        "delete_files": [f"{removed['id']}.qcow2"], "cleanup_links": ["virtioa.qcow2"],
        "create_blank": [], "resize": [],
    })
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED")

    outcome = NodeDiskOperations().publish_config_restore(_saved(lab_root), 1, staged)

    assert outcome["outcome"] == "restored"
    assert (work / f"{disk_id}.qcow2").read_bytes() == b"RESTORED"
    assert not (work / "virtioa.qcow2").exists()  # the recorded cleanup ran
    assert not (work / DISKS_JOURNAL).exists()
    assert _rollback_names(work) == []


async def test_publish_config_restore_refuses_a_running_node(client, lab_root, monkeypatch):
    write_lab(lab_root)
    _running(monkeypatch)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"ORIGINAL")
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED-DATA")

    with pytest.raises(DiskOpError) as err:
        NodeDiskOperations().publish_config_restore(_saved(lab_root), 1, staged)

    assert err.value.code == 409
    assert err.value.reason == "node_running"
    assert (work / "virtioa.qcow2").read_bytes() == b"ORIGINAL"
    assert staged.exists()
    assert not (work / DISKS_JOURNAL).exists()


async def test_publish_config_restore_refuses_a_node_on_another_compute_host(
    client, lab_root, monkeypatch
):
    from app.services.cluster.registry import cluster_registry

    write_lab(lab_root)
    monkeypatch.setattr(cluster_registry, "remote", lambda lab_id, node_id: {"host_id": "other-host"})
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"ORIGINAL")
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED-DATA")

    with pytest.raises(DiskOpError) as err:
        NodeDiskOperations().publish_config_restore(_saved(lab_root), 1, staged)

    assert err.value.code == 409
    assert err.value.reason == "cluster_managed"
    assert (work / "virtioa.qcow2").read_bytes() == b"ORIGINAL"


# ---- #767 task 10: the publication confirmation callback ----------------------
#
# The restore executor (task 10) revalidates its review digest under the same
# publication lock, after journal convergence, the running check and the
# target resolution, and before the pure publisher's first rename. The
# callback receives the resolved target and aborts the publication by raising.


async def test_publish_config_restore_confirms_with_the_resolved_target(
    client, lab_root
):
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"ORIGINAL")
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED-DATA")
    confirmed = []

    outcome = NodeDiskOperations().publish_config_restore(
        _saved(lab_root), 1, staged, confirm=confirmed.append
    )

    assert outcome["outcome"] == "restored"
    assert confirmed == [work / "virtioa.qcow2"]
    assert (work / "virtioa.qcow2").read_bytes() == b"RESTORED-DATA"


async def test_publish_config_restore_confirms_after_journal_convergence(
    client, lab_root
):
    """A crashed restore's journal converges BEFORE the callback runs."""
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"ORIGINAL")
    # A crash after the stage rename: the target exists, so recovery only
    # drops the rollback and the leftover stage and removes the journal.
    _restore_journal(
        work, "virtioa.qcow2", ".restore-stage-leftover", ".config-restore-rollback-x"
    )
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED-DATA")
    seen = []

    def confirm(target):
        seen.append((target, (work / DISKS_JOURNAL).exists()))

    outcome = NodeDiskOperations().publish_config_restore(
        _saved(lab_root), 1, staged, confirm=confirm
    )

    assert outcome["outcome"] == "restored"
    assert seen == [(work / "virtioa.qcow2", False)]
    assert (work / "virtioa.qcow2").read_bytes() == b"RESTORED-DATA"
    assert not (work / ".restore-stage-leftover").exists()
    assert _rollback_names(work) == []


async def test_publish_config_restore_aborts_before_any_rename_when_the_confirmation_refuses(
    client, lab_root
):
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"ORIGINAL")
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED-DATA")

    def refuse(target):
        raise DiskOpError(409, "The review is stale.", reason="stale_review")

    with pytest.raises(DiskOpError) as err:
        NodeDiskOperations().publish_config_restore(
            _saved(lab_root), 1, staged, confirm=refuse
        )

    assert err.value.code == 409
    assert err.value.reason == "stale_review"
    # Nothing was renamed or journaled; the stage is the caller's to clean.
    assert (work / "virtioa.qcow2").read_bytes() == b"ORIGINAL"
    assert staged.read_bytes() == b"RESTORED-DATA"
    assert not (work / DISKS_JOURNAL).exists()
    assert _rollback_names(work) == []


async def test_publish_config_restore_skips_the_confirmation_for_a_running_node(
    client, lab_root, monkeypatch
):
    write_lab(lab_root)
    _running(monkeypatch)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"ORIGINAL")
    staged = work / ".restore-stage"
    staged.write_bytes(b"RESTORED-DATA")
    confirmed = []

    with pytest.raises(DiskOpError) as err:
        NodeDiskOperations().publish_config_restore(
            _saved(lab_root), 1, staged, confirm=confirmed.append
        )

    assert err.value.reason == "node_running"
    assert confirmed == []
    assert (work / "virtioa.qcow2").read_bytes() == b"ORIGINAL"


# ---- the common QEMU start path converges a config restore --------------------


async def test_the_common_start_path_recovers_a_config_restore_for_a_legacy_node(
    client, lab_root, monkeypatch
):
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / ".config-restore-rollback-deadbeef").write_bytes(b"ORIGINAL")
    (work / ".restore-stage").write_bytes(b"RESTORED")
    _restore_journal(work, "virtioa.qcow2", ".restore-stage", ".config-restore-rollback-deadbeef")
    revision = _saved(lab_root)["meta"]["revision"]

    from app.services.node_runtime_service import discover_qemu_media

    runtime = NodeRuntimeService()
    node = _saved(lab_root)["nodes"]["1"]
    disks, isos = discover_qemu_media(runtime.settings.IMAGES_DIR, node["image"])
    runtime._ensure_qemu_overlays(work, node, disks, isos)

    assert (work / "virtioa.qcow2").read_bytes() == b"RESTORED"
    assert _rollback_names(work) == []
    assert not (work / DISKS_JOURNAL).exists()
    assert _saved(lab_root)["meta"]["revision"] == revision


async def test_the_common_start_path_recovers_a_config_restore_for_a_managed_node(
    client, lab_root, monkeypatch
):
    write_lab(lab_root)
    work = _work(lab_root)
    work.mkdir(parents=True)
    (work / "virtioa.qcow2").write_bytes(b"LEGACY-DATA")
    migrate = await client.post(MIGRATE.format(node_id=1), json={})
    assert migrate.status_code == 200, migrate.text
    disk_id = migrate.json()["data"]["attached"][0]["id"]
    # The crash: the original data file is the rollback, the stage survived.
    (work / f"{disk_id}.qcow2").rename(work / ".config-restore-rollback-deadbeef")
    (work / ".restore-stage").write_bytes(b"RESTORED")
    _restore_journal(
        work, f"{disk_id}.qcow2", ".restore-stage", ".config-restore-rollback-deadbeef"
    )
    revision = _saved(lab_root)["meta"]["revision"]

    runtime = NodeRuntimeService()
    node = _saved(lab_root)["nodes"]["1"]
    runtime._ensure_qemu_overlays(work, node, [], [])

    assert (work / f"{disk_id}.qcow2").read_bytes() == b"RESTORED"
    assert os.readlink(work / "virtioa.qcow2") == f"{disk_id}.qcow2"
    assert _rollback_names(work) == []
    assert not (work / DISKS_JOURNAL).exists()
    assert _saved(lab_root)["meta"]["revision"] == revision
