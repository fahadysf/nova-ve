# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""#782: a lab is moved or renamed only while every node is proven stopped,
and the placements of a relocated lab follow its path. The real routes, locks,
runtime records and cluster registry run; databases and docker are faked."""

import asyncio
import json
import os
import subprocess
from types import SimpleNamespace

import psutil
import pytest

from app.routers import folders, labs
from app.schemas.folder import FolderRenameRequest
from app.schemas.lab import LabMetaUpdate, LabMoveRequest
from app.services.cluster.protocol import ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service
from app.services.lab_service import LabService, lab_membership_lock, read_folder_labs
from app.services.node_runtime_service import NodeRuntimeService
from app.services.runtime import dynamips

LOCAL, REMOTE = "host-local", "host-remote"
ADMIN = SimpleNamespace(username="admin", role="admin", folder="/", html5=True)
DEAD_PID = 2**22 + 12345


class _Db:
    """The session surface of the routes and of the placement flush."""

    def __init__(self, fail_flush=False):
        self.added = []
        self.commits = 0
        self.fail_flush = fail_flush

    async def get(self, *_args, **_kwargs):
        return None

    def add(self, row):
        self.added.append(row)

    async def commit(self):
        if self.fail_flush and self.added:
            raise RuntimeError("flush boom")
        self.commits += 1

    async def refresh(self, _obj):
        return None

    async def rollback(self):
        return None


@pytest.fixture()
def env(tmp_path, monkeypatch):
    settings = SimpleNamespace(
        LABS_DIR=tmp_path / "labs",
        TMP_DIR=tmp_path / "tmp",
        IMAGES_DIR=tmp_path / "images",
        DOCKER_HOST="unix:///mock-docker.sock",
    )
    settings.LABS_DIR.mkdir()
    settings.TMP_DIR.mkdir()
    for module in (
        "app.routers.labs",
        "app.services.folder_service",
        "app.services.lab_service",
        "app.services.node_runtime_service",
    ):
        monkeypatch.setattr(f"{module}.get_settings", lambda: settings)
    rows = []

    async def list_labs(_service):
        return list(rows)

    async def get_lab(_service, filename):
        return next((row for row in rows if row.filename == filename), None)

    monkeypatch.setattr(LabService, "list_labs", list_labs)
    monkeypatch.setattr(LabService, "get_lab_by_filename", get_lab)
    NodeRuntimeService.reset_registry()
    cluster_registry.local_id = LOCAL
    cluster_service._starting.clear()

    def lab(filename, lab_id="lab-1", nodes=("R1",), owner="admin", row_id=None):
        path = settings.LABS_DIR / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "schema": 2,
            "meta": {"name": path.stem, "revision": 0},
            "nodes": {str(i): {"id": i, "name": name, "type": "qemu"} for i, name in enumerate(nodes, 1)},
            "networks": {},
            "links": [],
        }
        if lab_id:
            data["id"] = lab_id
        path.write_text(json.dumps(data))
        row = SimpleNamespace(
            id=row_id or lab_id, filename=filename, path=f"/{filename}", owner=owner,
            name=path.stem, description="",
        )
        rows.append(row)
        return row

    yield SimpleNamespace(settings=settings, labs=settings.LABS_DIR, lab=lab, rows=rows)
    NodeRuntimeService.reset_registry()
    cluster_service._starting.clear()


def _record(lab_id="lab-1", node_id=1, **fields):
    runtime = NodeRuntimeService()
    runtime._persist_runtime({"lab_id": lab_id, "node_id": node_id, "kind": "qemu", **fields})


def _live(lab_id="lab-1", node_id=1):
    _record(lab_id, node_id, pid=os.getpid(), pid_create_time=psutil.Process().create_time())


def _placement(state, host_id=LOCAL, *, lab_id="lab-1", path="team/a.json", data_host_id=None):
    cluster_registry.put(
        {
            "lab_id": lab_id, "node_id": 1, "lab_path": path, "state": state, "host_id": host_id,
            "data_host_id": data_host_id, "kind": "qemu", "revision": 1,
        },
        dirty=False,
    )


async def _move(path="team/a.json", db=None):
    return await labs.move_lab(
        path, LabMoveRequest(target_folder="/archive"), current_user=ADMIN, db=db or _Db(),
    )


async def _refused(env, awaitable, reason="lab_running") -> ClusterError:
    with pytest.raises(ClusterError) as caught:
        await awaitable
    assert (caught.value.reason, caught.value.status) == (reason, 409)
    assert (env.labs / "team/a.json").exists()
    assert not (env.labs / "archive").exists()
    return caught.value


@pytest.mark.asyncio
async def test_a_live_node_refuses_the_move_and_is_named(env):
    env.lab("team/a.json")
    _live()

    error = await _refused(env, _move())

    assert "R1 (/team/a.json)" in error.message
    assert error.data == {"nodes": [{"lab": "/team/a.json", "node_id": 1, "name": "R1"}]}
    assert env.rows[0].filename == "team/a.json"


@pytest.mark.asyncio
async def test_a_record_whose_process_is_gone_does_not_refuse(env):
    env.lab("team/a.json")
    _record(pid=DEAD_PID)

    assert (await _move())["code"] == 200
    assert (env.labs / "archive/a.json").is_file()


@pytest.mark.asyncio
async def test_the_message_names_ten_nodes_and_counts_the_rest(env):
    env.lab("team/a.json", nodes=[f"N{i}" for i in range(1, 13)])
    for node_id in range(1, 13):
        _live(node_id=node_id)

    error = await _refused(env, _move())

    assert "N10 (" in error.message and "N11" not in error.message and "and 2 more" in error.message
    assert len(error.data["nodes"]) == 12


@pytest.mark.asyncio
async def test_a_running_node_that_left_the_topology_still_refuses(env):
    env.lab("team/a.json", nodes=())
    _live(node_id=7)

    error = await _refused(env, _move())

    assert "node 7" in error.message


@pytest.mark.asyncio
@pytest.mark.parametrize("state, host", [("running", REMOTE), ("unknown", REMOTE), ("reserved", LOCAL)])
async def test_an_active_placement_without_local_proof_refuses(env, state, host):
    env.lab("team/a.json")
    _placement(state, host)

    await _refused(env, _move())


@pytest.mark.asyncio
async def test_a_node_being_started_refuses(env):
    env.lab("team/a.json", nodes=())
    cluster_service._starting.add(("lab-1", 1))

    await _refused(env, _move())


@pytest.mark.asyncio
async def test_a_stopped_placement_passes_and_follows_the_lab(env):
    env.lab("team/a.json")
    _placement("stopped", REMOTE, data_host_id=REMOTE)
    db = _Db()

    assert (await _move(db=db))["code"] == 200

    assert cluster_registry.get("lab-1", 1)["lab_path"] == "archive/a.json"
    assert cluster_registry.holds_lab_path("archive/a.json")
    assert [row.lab_path for row in db.added] == ["archive/a.json"]
    assert not cluster_registry.dirty


@pytest.mark.asyncio
async def test_a_failed_placement_flush_does_not_fail_the_move(env):
    env.lab("team/a.json")
    _placement("stopped", REMOTE, data_host_id=REMOTE)

    assert (await _move(db=_Db(fail_flush=True)))["code"] == 200

    assert (env.labs / "archive/a.json").is_file()
    assert cluster_registry.dirty == {("lab-1", 1)}


@pytest.mark.asyncio
async def test_a_file_without_an_id_is_checked_by_the_row_id(env):
    env.lab("team/a.json", lab_id=None, row_id="row-7")
    _live(lab_id="row-7")

    await _refused(env, _move())


@pytest.mark.asyncio
async def test_an_unreadable_file_with_a_placement_and_no_id_is_refused(env):
    env.lab("team/a.json")
    env.rows.clear()
    (env.labs / "team/a.json").write_text("not json")
    _placement("stopped", REMOTE, data_host_id=REMOTE)

    await _refused(env, _move(), "host_unknown_state")


@pytest.mark.asyncio
@pytest.mark.parametrize("state, refused", [(False, False), (None, True), (True, True)])
async def test_dynamips_passes_only_when_the_hypervisor_confirms_stopped(env, monkeypatch, state, refused):
    env.lab("team/a.json")
    _record(kind="dynamips", vm_name="vm-1", hypervisor_port=7200, hypervisor_pid=DEAD_PID)
    asked = []

    def vm_running_state(_launcher, *args):
        asked.append(args)
        return state

    monkeypatch.setattr(dynamips.DynamipsLauncher, "vm_running_state", vm_running_state)

    if refused:
        await _refused(env, _move())
    else:
        assert (await _move())["code"] == 200
    assert asked == [("vm-1", 7200, DEAD_PID)]


@pytest.mark.asyncio
async def test_dynamips_with_a_dead_hypervisor_process_passes(env):
    env.lab("team/a.json")
    _record(kind="dynamips", vm_name="vm-1", hypervisor_port=1, hypervisor_pid=DEAD_PID)

    assert (await _move())["code"] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("returncode, stdout, stderr, refused", [
    (0, "false\n", "", False),
    (0, "true\n", "", True),
    (1, "", "Error: No such object: c1\n", False),
    (1, "", "error: no such object: c1\n", False),
    (1, "", "Cannot connect to the Docker daemon\n", True),
])
async def test_docker_is_stopped_only_when_inspect_proves_it(
    env, monkeypatch, returncode, stdout, stderr, refused,
):
    env.lab("team/a.json")
    _record(kind="docker", container_name="c1")
    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", lambda *_: "/usr/bin/docker")
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        lambda args, **_: subprocess.CompletedProcess(args, returncode, stdout, stderr),
    )

    if refused:
        await _refused(env, _move())
    else:
        assert (await _move())["code"] == 200


@pytest.mark.asyncio
async def test_a_malformed_runtime_record_refuses(env):
    env.lab("team/a.json")
    NodeRuntimeService()._state_path("lab-1", 1).write_text("{")

    await _refused(env, _move())


@pytest.mark.asyncio
async def test_a_record_written_while_the_move_waits_for_the_lock_is_seen(env):
    env.lab("team/a.json")

    async with lab_membership_lock("team/a.json"):
        pending = asyncio.create_task(_move())
        await asyncio.sleep(0.05)
        assert not pending.done()
        _live()

    await _refused(env, asyncio.wait_for(pending, timeout=5))


def _meta(update, db=None):
    return labs.update_lab(
        "team/a.json", update, current_user=ADMIN, db=db or _Db(), expected_lab_id=None,
    )


@pytest.mark.asyncio
async def test_renaming_a_running_lab_through_meta_is_refused(env):
    row = env.lab("team/a.json")
    _live()
    before = (env.labs / "team/a.json").read_bytes()

    await _refused(env, _meta(LabMetaUpdate(name="other")))

    assert row.name == "a"
    assert (env.labs / "team/a.json").read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("update", [{"description": "new"}, {"name": "a", "description": "new"}])
async def test_meta_updates_that_keep_the_name_pass_on_a_running_lab(env, update):
    row = env.lab("team/a.json")
    for field in ("author", "body", "version", "scripttimeout", "countdown", "linkwidth", "grid", "lock"):
        setattr(row, field, "")
    _live()

    response = await _meta(LabMetaUpdate(**update))

    assert response["code"] == 200
    assert row.description == "new"


async def _rename_folder(user=ADMIN, db=None):
    return await folders.rename_folder(
        "team", FolderRenameRequest(path="/archive"), current_user=user, db=db or _Db(),
    )


@pytest.mark.asyncio
async def test_folder_rename_is_refused_while_a_lab_in_it_runs(env):
    env.lab("team/a.json", lab_id="lab-0")
    env.lab("team/deep/b.json", nodes=("SW1",))
    _live()

    error = await _refused(env, _rename_folder())

    assert "SW1 (/team/deep/b.json)" in error.message
    assert [row.filename for row in env.rows] == ["team/a.json", "team/deep/b.json"]


@pytest.mark.asyncio
async def test_folder_rename_takes_placements_along(env):
    env.lab("team/a.json", lab_id=None, row_id="row-7")
    env.lab("team/deep/b.json", lab_id="lab-2")
    _placement("stopped", REMOTE, lab_id="row-7", data_host_id=REMOTE)
    _placement("stopped", REMOTE, lab_id="lab-2", path="team/deep/b.json", data_host_id=REMOTE)
    db = _Db()

    assert (await _rename_folder(db=db))["code"] == 200

    assert cluster_registry.get("row-7", 1)["lab_path"] == "archive/a.json"
    assert cluster_registry.get("lab-2", 1)["lab_path"] == "archive/deep/b.json"
    assert sorted(row.lab_path for row in db.added) == ["archive/a.json", "archive/deep/b.json"]


@pytest.mark.asyncio
async def test_a_non_owner_learns_no_node_names_from_a_folder_rename(env):
    env.lab("team/a.json", owner="someone-else")
    _live()
    user = SimpleNamespace(username="alice", role="user", folder="/")

    response = await _rename_folder(user=user)

    assert response == {"code": 403, "status": "fail", "message": "Access denied."}


@pytest.mark.asyncio
async def test_recording_sidecars_are_not_labs_and_duplicate_ids_can_still_be_renamed(env):
    env.lab("team/a.json")
    env.lab("team/copy.json")
    (env.labs / "team/.recordings/a.json/lab-1").mkdir(parents=True)

    with pytest.raises(ValueError, match="share the id"):
        read_folder_labs("team")
    assert [name for name, _ in read_folder_labs("team", unique_ids=False)] == [
        "team/a.json", "team/copy.json",
    ]
    assert (await _rename_folder())["code"] == 200
