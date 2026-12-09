# SPDX-License-Identifier: Apache-2.0
"""Health polls stay current while slower cluster work is blocked (#436)."""

import asyncio
import threading
from collections import Counter
from types import SimpleNamespace

import pytest

from app.services.cluster import hosts as host_rules
from app.services.cluster import service as service_module
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service
from tests.cluster_fakes import (  # noqa: F401 - fixture
    LAB_ID,
    cluster_env,
    join,
    node,
    write_lab,
)

KEY = (LAB_ID, 1)


class Gate:
    """Holds a host call in its worker thread until released."""

    def __init__(self, function):
        self.function = function
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        self.entered.set()
        assert self.release.wait(30), "the gate was never released"
        return self.function(*args, **kwargs)


@pytest.fixture
def fast_polls(cluster_env, monkeypatch):
    monkeypatch.setattr(cluster_env.settings, "CLUSTER_POLL_SECONDS", 0.02)
    monkeypatch.setattr(service_module, "async_session_maker", cluster_env.sessions)
    return cluster_env


async def until(condition, timeout=5.0):
    async def wait():
        while not condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), timeout)


def count_polls(env):
    polls = Counter()
    for host_id, host in env.hosts.items():
        def status(host_id=host_id, real=host.status):
            polls[host_id] += 1
            return real()

        host.status = status
    return polls


async def advanced(polls, host_ids, by=3):
    seen = {h: polls[h] for h in host_ids}
    await until(lambda: all(polls[h] >= seen[h] + by for h in host_ids))


def status_of(host_id):
    return host_rules.status_of(cluster_registry.hosts[host_id])


def run(env, scenario, gates):
    async def main():
        async with env.sessions() as db:
            try:
                await scenario(db)
            finally:
                for gate in gates:
                    gate.release.set()
                await cluster_service.stop_background()

    asyncio.run(main())


def spanning_lab(env, first, second):
    return write_lab(
        env,
        [node(1, placement_host_id=first), node(2, placement_host_id=second)],
        networks={"1": {"id": 1, "name": "lan", "type": "linux_bridge", "config": {},
                        "runtime": {"bridge_name": "novabr1"}}},
        links=[
            {"id": f"l{i}", "from": {"node_id": i, "interface_index": 0}, "to": {"network_id": 1}}
            for i in (1, 2)
        ],
    )


async def start(db, lab, node_id=1):
    return await cluster_service.start_node(db, lab, node_id, lab_path="demo.json", quota=None)


def test_blocked_convergence_does_not_stall_health_and_loss_becomes_unknown(fast_polls):
    env, gates = fast_polls, []

    async def scenario(db):
        b = await join(env, db, "b")
        c = await join(env, db, "c")
        lab = spanning_lab(env, b, c)
        await start(db, lab, 1)
        await start(db, lab, 2)
        gate = Gate(env.hosts[c].network)
        gates.append(gate)
        env.hosts[c].network = gate
        polls = count_polls(env)
        everyone = list(cluster_registry.hosts)

        cluster_service.start_background()
        cluster_service.start_background()
        await until(gate.entered.is_set)
        for host_id in everyone:
            cluster_registry.hosts[host_id]["last_seen"] = 1
        await advanced(polls, everyone, by=5)
        assert [status_of(h) for h in everyone] == ["ready"] * 3
        assert cluster_registry.get(*KEY)["state"] == "running"
        # Many ticks later there is still one blocked pass and no task pile-up.
        assert gate.calls == 1
        live = [t for t in asyncio.all_tasks() if t.get_coro().__name__ == "_converge_once"]
        assert len(live) == 1
        assert len(cluster_service._tasks) <= 2 * len(everyone) + 2

        env.hosts[b].reachable = False
        await until(lambda: cluster_registry.get(*KEY)["state"] == "unknown")
        assert status_of(b) == "unreachable"
        assert cluster_registry.get(*KEY)["host_id"] == b
        assert cluster_registry.get(LAB_ID, 2)["state"] == "running"

        env.hosts[b].reachable = True
        await until(lambda: cluster_registry.get(*KEY)["state"] == "running")
        assert gate.calls == 1 and env.hosts[b].starts == 1

        tasks = [cluster_service._task, *cluster_service._tasks.values()]
        await asyncio.wait_for(cluster_service.stop_background(), 2)
        assert all(task.done() for task in tasks) and not cluster_service._tasks

    run(env, scenario, gates)


def test_a_hung_agent_delays_only_its_own_polls(fast_polls, monkeypatch):
    env, gates = fast_polls, []

    async def scenario(db):
        b = await join(env, db, "b")
        c = await join(env, db, "c")
        polls = count_polls(env)
        gate = Gate(env.hosts[c].inventory)
        gates.append(gate)
        env.hosts[c].inventory = gate
        others = [cluster_registry.local_id, b]

        cluster_service.start_background()
        await until(gate.entered.is_set)
        await advanced(polls, others, by=5)
        assert gate.calls == 1 and polls[c] == 1
        assert [status_of(h) for h in others] == ["ready"] * 2
        # No answer is not a healthy answer: the hung host's sample ages out.
        cluster_registry.hosts[c]["last_seen"] -= env.settings.CLUSTER_STALE_SECONDS + 1
        await advanced(polls, others)
        assert status_of(c) == "unreachable"

    run(env, scenario, gates)


def test_blocked_recovery_cannot_override_a_later_host_loss(fast_polls):
    env, gates = fast_polls, []

    async def scenario(db):
        peer = await join(env, db)
        lab = write_lab(env, [node(1, placement_host_id=peer)])
        host = env.hosts[peer]
        host.lose_reply = True
        with pytest.raises(service_module.ClusterError):
            await start(db, lab)
        # The agent has no trace of the start, which recovery must ask about.
        host.reset_data()
        cluster_registry.update(KEY, reserved_at=0)
        gate = Gate(lambda operation_id: {"operation_id": operation_id, "state": "unknown"})
        gates.append(gate)
        host.operation = gate
        polls = count_polls(env)

        cluster_service.start_background()
        await until(gate.entered.is_set)
        await advanced(polls, [peer], by=5)
        assert gate.calls == 1 and status_of(peer) == "ready"
        host.reachable = False
        await until(lambda: status_of(peer) == "unreachable")
        recovery = cluster_service._tasks[("recover", peer)]
        gate.release.set()
        await asyncio.wait_for(recovery, 2)
        # The late answer releases nothing and sends nothing.
        assert cluster_registry.get(*KEY)["state"] == "unknown"
        assert [r["action"] for r in host.requests] == ["start"]

    run(env, scenario, gates)


def test_an_older_poll_never_overrides_a_newer_failure(cluster_env):
    async def scenario(db):
        peer = await join(cluster_env, db)
        await start(db, write_lab(cluster_env, [node(1, placement_host_id=peer)]))
        older = await cluster_service._sample(peer)
        cluster_env.hosts[peer].reachable = False
        await cluster_service.refresh_host(db, peer)
        await cluster_service._apply_sample(db, peer, older)
        assert status_of(peer) == "unreachable"
        assert cluster_registry.get(*KEY)["state"] == "unknown"
        await cluster_service.set_drained(db, peer, True, actor="admin")
        assert status_of(peer) == "unreachable"

    run(cluster_env, scenario, [])


def test_a_blocked_subscriber_cannot_hold_a_host_lock(cluster_env, monkeypatch):
    """Publishing a loss waits for the lock to be released, on request paths too."""
    unblock = asyncio.Event()
    sent, blocking = [], []

    async def blocked_publish(_path, _event, payload, *, identity):
        assert identity == LAB_ID
        sent.append(payload)
        if blocking:
            await unblock.wait()

    monkeypatch.setattr(service_module.ws_hub, "publish", blocked_publish)

    async def scenario(db):
        peer = await join(cluster_env, db)
        await start(db, write_lab(cluster_env, [node(1, placement_host_id=peer)]))
        sent.clear()
        blocking.append(True)
        cluster_env.hosts[peer].reachable = False
        await asyncio.wait_for(cluster_service.refresh_host(db, peer), 2)
        assert status_of(peer) == "unreachable"
        assert cluster_registry.get(*KEY)["state"] == "unknown"
        # The host lock is free, so draining is not held behind the subscriber.
        await asyncio.wait_for(cluster_service.set_drained(db, peer, True, actor="admin"), 2)
        # The loss is still announced, once the subscriber returns.
        unblock.set()
        await asyncio.wait_for(cluster_service._announce_pending(), 2)
        assert any(p["state"] == "unknown" for p in sent)

    run(cluster_env, scenario, [SimpleNamespace(release=unblock)])


def test_a_host_removed_during_adoption_gets_no_placement(cluster_env, monkeypatch):
    """An unrecorded runtime is adopted only while its host is still enrolled."""
    reading, resume = asyncio.Event(), asyncio.Event()
    real_lookup = service_module.find_runtime_lab_path

    async def slow_lookup(*args):
        reading.set()
        await resume.wait()
        return await real_lookup(*args)

    monkeypatch.setattr(service_module, "find_runtime_lab_path", slow_lookup)

    async def scenario(_db):
        async with cluster_env.sessions() as polling, cluster_env.sessions() as admin:
            peer = await join(cluster_env, polling)
            write_lab(cluster_env, [node(1, placement_host_id=peer)])
            cluster_env.hosts[peer].running[KEY] = "generation"
            cluster_env.hosts[peer].known.add(KEY)
            assert cluster_registry.get(*KEY) is None
            poll = asyncio.create_task(cluster_service.refresh_host(polling, peer))
            await asyncio.wait_for(reading.wait(), 2)
            await cluster_service.remove_host(admin, peer, actor="admin")
            resume.set()
            await asyncio.wait_for(poll, 2)
            assert peer not in cluster_registry.hosts
            assert cluster_registry.get(*KEY) is None
            await cluster_service.flush(polling)
            assert not [k for k, e in cluster_registry.placements.items() if e["host_id"] == peer]

    run(cluster_env, scenario, [SimpleNamespace(release=resume)])


def test_a_failed_flush_does_not_lose_the_host_loss_event(cluster_env, monkeypatch):
    """The placement is already unknown in memory, so nothing would announce it again."""
    sent = []

    async def publish(_path, _event, payload, *, identity):
        assert identity == LAB_ID
        sent.append(payload)

    monkeypatch.setattr(service_module.ws_hub, "publish", publish)

    async def scenario(db):
        peer = await join(cluster_env, db)
        await start(db, write_lab(cluster_env, [node(1, placement_host_id=peer)]))
        sent.clear()

        async def broken(_db):
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(cluster_service, "flush", broken)
        cluster_env.hosts[peer].reachable = False
        with pytest.raises(RuntimeError, match="database unavailable"):
            await cluster_service.refresh_host(db, peer)
        assert cluster_registry.get(*KEY)["state"] == "unknown"
        await asyncio.wait_for(cluster_service._announce_pending(), 2)
        assert [p["state"] for p in sent] == ["unknown"]

    run(cluster_env, scenario, [])
