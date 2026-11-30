# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""#438: a queued start or stop never lands on a moved, replaced or edited target.

The real handlers, lab lock and cluster reservation run here; only the node
runtime (and, for placed nodes, the compute host) is faked.
"""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from app.routers import lab_operations as ops
from app.routers import labs
from app.schemas.user import UserRead
from app.services import lifecycle_operations
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service
from app.services.lab_service import locked_lab_async
from app.services.node_runtime_service import NodeRuntimeService
from tests.cluster_fakes import LAB_ID, cluster_env, join, node, write_lab  # noqa: F401 - fixture

LAB = "demo.json"
KEY = (LAB_ID, 1)
ADMIN = UserRead(username="admin", role="admin", email="admin@example.com", name="Admin")


@pytest.fixture
def runtime_calls(monkeypatch):
    """Every node the local runtime was asked to start or stop, with its snapshot."""
    calls = []

    def start(self, lab_data, node_id, **_):
        calls.append(("start", node_id, lab_data))
        return {}

    def stop(self, lab_data, node_id, **_):
        calls.append(("stop", node_id, lab_data))

    monkeypatch.setattr(NodeRuntimeService, "start_node", start)
    monkeypatch.setattr(NodeRuntimeService, "stop_node", stop)
    return calls


def _rewrite(env, change: str) -> None:
    path = env.settings.LABS_DIR / LAB
    if change == "moved":
        path.rename(path.with_name("moved.json"))
        return
    data = json.loads(path.read_text())
    if change == "lab_replaced":
        data["id"] = "another-lab"
    elif change == "node_removed":
        del data["nodes"]["1"]
    elif change == "node_replaced":
        data["nodes"]["1"].update(type="docker", name="intruder", image="other")
    elif change == "node_edited":
        data["nodes"]["1"]["image"] = "other"
    path.write_text(json.dumps(data))


def _selected(lab: dict, operation: str):
    """What the durable runner holds for node 1 once it has checked it."""
    target = {"node_id": 1, "identity": labs._node_fingerprint(lab["nodes"]["1"])}
    live = lifecycle_operations._Live(
        id="op", owner="admin", credential=lifecycle_operations.RunnerCredential("session"),
        lab_path=LAB, lab_id=LAB_ID, lab_name="demo", operation=operation, targets=[target],
    )
    return live, target


@asynccontextmanager
async def _lab_lock_held():
    """Hold the real lab lock from another task, as a concurrent writer would."""
    held, release = asyncio.Event(), asyncio.Event()

    async def writer():
        async with locked_lab_async(LAB):
            held.set()
            await release.wait()

    task = asyncio.create_task(writer())
    await held.wait()
    try:
        yield
    finally:
        release.set()
        await task


@pytest.mark.parametrize("placed", [False, True], ids=["local", "cluster"])
@pytest.mark.parametrize("change, codes", [
    ("none", {None}),
    ("lab_replaced", {"lab_changed"}),
    ("node_replaced", {"node_changed"}),
    ("node_edited", {"node_changed"}),
    ("node_removed", {"node_missing"}),
    # The cluster admission reports a vanished file under its existing reason.
    ("moved", {"lab_missing", "node_missing"}),
])
def test_start_rechecks_the_selection_under_the_admission_lock(
    cluster_env, runtime_calls, monkeypatch, placed, change, codes,
):
    async def main():
        async with cluster_env.sessions() as db:
            extra = {"placement_host_id": await join(cluster_env, db)} if placed else {}
        lab = write_lab(cluster_env, [node(1, **extra)])
        live, target = _selected(lab, "start")
        service = lifecycle_operations.LifecycleOperationService(cluster_env.sessions)
        at_lock = asyncio.Event()
        locked = labs._locked_lab

        def observed(path):
            at_lock.set()
            return locked(path)

        monkeypatch.setattr(labs, "_locked_lab", observed)
        async with _lab_lock_held():
            running = asyncio.create_task(service._execute(live, target, ADMIN))
            # The handler has read the selected node and now waits for the lock.
            await asyncio.wait_for(at_lock.wait(), 5)
            assert not running.done()
            if change != "none":
                _rewrite(cluster_env, change)
            path = cluster_env.settings.LABS_DIR / LAB
            written = path.read_bytes() if path.exists() else None
        return await asyncio.wait_for(running, 10), written

    outcome, written = asyncio.run(main())

    assert outcome.get("code") in codes, outcome
    hosts_started = sum(host.starts for host in cluster_env.hosts.values())
    if change == "none":
        assert outcome["status"] == "applied" or outcome["status"] == "unchanged", outcome
        assert (hosts_started, len(runtime_calls)) == ((1, 0) if placed else (0, 1))
        return
    assert outcome["status"] == "failed"
    assert hosts_started == 0 and runtime_calls == []
    assert cluster_registry.get(*KEY) is None  # nothing reserved
    path = cluster_env.settings.LABS_DIR / LAB
    assert (path.read_bytes() if path.exists() else None) == written  # nothing assigned


@pytest.mark.parametrize("change", ["lab_replaced", "node_replaced"])
def test_cluster_start_does_not_touch_a_target_replaced_before_the_handler_read(
    cluster_env, runtime_calls, monkeypatch, change,
):
    async def main():
        async with cluster_env.sessions() as db:
            peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer)])
        live, target = _selected(lab, "start")
        snapshot = ops._snapshot

        async def replace_first(*args):
            monkeypatch.setattr(ops, "_snapshot", snapshot)
            result = await snapshot(*args)
            _rewrite(cluster_env, change)
            return result

        async def never(*_args, **_kwargs):
            raise AssertionError("the cluster start was entered")

        monkeypatch.setattr(ops, "_snapshot", replace_first)
        monkeypatch.setattr(cluster_service, "start_node", never)
        service = lifecycle_operations.LifecycleOperationService(cluster_env.sessions)
        return await service._execute(live, target, ADMIN)

    outcome = asyncio.run(main())

    assert outcome["code"] == ("lab_changed" if change == "lab_replaced" else "node_changed")
    assert runtime_calls == []


@pytest.mark.parametrize("change, code", [
    ("lab_replaced", "lab_changed"),
    ("node_replaced", "node_changed"),
    ("node_edited", "node_changed"),
    ("node_removed", "node_missing"),
    ("moved", "lab_missing"),
])
def test_stop_refuses_a_snapshot_that_no_longer_matches(
    cluster_env, runtime_calls, monkeypatch, change, code,
):
    lab = write_lab(cluster_env, [node(1)])
    live, target = _selected(lab, "stop")
    snapshot = ops._snapshot

    async def replace_after_runner_check(*args):
        monkeypatch.setattr(ops, "_snapshot", snapshot)
        result = await snapshot(*args)
        _rewrite(cluster_env, change)
        return result

    monkeypatch.setattr(ops, "_snapshot", replace_after_runner_check)
    service = lifecycle_operations.LifecycleOperationService(cluster_env.sessions)

    outcome = asyncio.run(service._execute(live, target, ADMIN))

    assert (outcome["status"], outcome["code"]) == ("failed", code), outcome
    assert runtime_calls == []


def test_stop_dispatches_the_snapshot_it_verified(cluster_env, runtime_calls, monkeypatch):
    lab = write_lab(cluster_env, [node(1)])
    live, target = _selected(lab, "stop")
    require_state = cluster_service.require_state

    async def replace_after_verification(db):
        _rewrite(cluster_env, "node_replaced")
        await require_state(db)

    monkeypatch.setattr(cluster_service, "require_state", replace_after_verification)
    service = lifecycle_operations.LifecycleOperationService(cluster_env.sessions)

    asyncio.run(service._execute(live, target, ADMIN))

    ((action, node_id, dispatched),) = runtime_calls
    assert (action, node_id, dispatched["id"]) == ("stop", 1, LAB_ID)
    assert labs._node_fingerprint(dispatched["nodes"]["1"]) == target["identity"]


@pytest.mark.parametrize("operation", ["start", "stop"])
def test_bulk_request_refuses_a_node_replaced_while_it_waited(cluster_env, monkeypatch, operation):
    write_lab(cluster_env, [node(1), node(2)])
    calls = []

    def run(self, lab_data, node_id, **_):
        calls.append(node_id)
        path = cluster_env.settings.LABS_DIR / LAB
        data = json.loads(path.read_text())
        data["nodes"]["2"]["name"] = "intruder"
        path.write_text(json.dumps(data))
        return {}

    monkeypatch.setattr(NodeRuntimeService, f"{operation}_node", run)

    async def main():
        async with cluster_env.sessions() as db:
            response = await ops.run_lifecycle(operation, LAB, None, "all", ADMIN, db)
            assert labs._selection.get() is None  # nothing outlives the call
            # A plain route call selects by path and id, as before.
            direct = await getattr(labs, f"{operation}_node")(LAB, 2, current_user=ADMIN, db=db)
            return response, direct

    response, direct = asyncio.run(main())

    second = response.data.results[1]
    assert (second.outcome, second.code) == ("failed", "node_changed")
    assert direct["code"] == 200
    assert calls == [1, 2]
