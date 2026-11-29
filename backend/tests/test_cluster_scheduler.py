# SPDX-License-Identifier: Apache-2.0
"""Enrollment, placement, recovery and maintenance (#436)."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select

from app.models.cluster import (
    ClusterEnrollment,
    ClusterNetworkRecord,
    ClusterNetworkRevision,
    ClusterPlacement,
)
from app.routers import labs
from app.schemas.user import UserRead
from app.services.cluster import artifacts, networks
from app.services.cluster.agent_core import AgentCore
from app.services.cluster.protocol import ClusterError, enrollment_proof, token_key
from app.services.cluster.registry import cluster_registry
from app.services.cluster.relay import console_relay
from app.services.cluster.service import StartView, cluster_service
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.resource_quota import ResourceQuotaContext
from app.services.ws_hub import ws_hub
from tests.cluster_fakes import (  # noqa: F401 - fixture
    LAB_ID,
    cluster_env,
    enrollment_request,
    join,
    node,
    report,
    token_of,
    write_lab,
)

KEY = (LAB_ID, 1)
ADMIN = UserRead(username="admin", role="admin", email="admin@example.com", name="Admin")


def run(env, scenario):
    async def main():
        async with env.sessions() as db:
            return await scenario(db)

    return asyncio.run(main())


async def start(db, lab, node_id=1, quota=None):
    return await cluster_service.start_node(db, lab, node_id, lab_path="demo.json", quota=quota)


async def refused(awaitable, reason):
    with pytest.raises(ClusterError) as caught:
        await awaitable
    assert caught.value.reason == reason, caught.value.message
    return caught.value


def signed(command, request):
    secret = token_of(command)[1]
    return {**request, "proof": enrollment_proof(token_key(secret), request)}


async def command_for(db):
    return await cluster_service.create_enrollment(db, actor="admin", name="", controller_url="http://c")


def test_three_host_limit_counts_pending_commands(cluster_env):
    async def scenario(db):
        await join(cluster_env, db)
        await command_for(db)
        error = await refused(command_for(db), "host_limit")
        assert "at most 3 compute hosts" in error.message

    run(cluster_env, scenario)


def test_enrollment_token_is_single_use_authenticated_and_expiring(cluster_env):
    async def scenario(db):
        command = await command_for(db)
        request = enrollment_request(command)
        forged = {**signed(command, request), "address": "192.0.2.99"}
        await refused(cluster_service.complete_enrollment(db, forged), "enrollment_token_invalid")
        await cluster_service.complete_enrollment(db, signed(command, request))
        await refused(
            cluster_service.complete_enrollment(db, signed(command, request)), "enrollment_token_used"
        )
        second = await command_for(db)
        row = await db.get(ClusterEnrollment, second["enrollment_id"])
        assert token_of(second)[1] not in row.token_hash
        row.expires_at = 1
        await db.commit()
        late = enrollment_request(second, address="192.0.2.20")
        await refused(
            cluster_service.complete_enrollment(db, signed(second, late)), "enrollment_token_expired"
        )

    run(cluster_env, scenario)


def test_automatic_placement_reserves_capacity_atomically(cluster_env):
    lab = write_lab(cluster_env, [node(i, placement_host_id=None, cpu=2, ram=9000) for i in (1, 2, 3)])

    async def scenario(db):
        await join(cluster_env, db)

        async def one(node_id):
            async with cluster_env.sessions() as session:
                return await start(session, lab, node_id)

        results = await asyncio.gather(one(1), one(2), one(3), return_exceptions=True)
        placed = [r for r in results if isinstance(r, dict)]
        failed = [r for r in results if isinstance(r, ClusterError)]
        # Two hosts with 15360 MB allocatable each take one 9000 MB node each.
        assert len({r["host_id"] for r in placed}) == 2 and len(placed) == 2
        assert [f.reason for f in failed] == ["insufficient_ram"]
        rows = (await db.execute(select(ClusterPlacement))).scalars().all()
        assert sorted(r.state for r in rows) == ["running", "running"]

    run(cluster_env, scenario)


def test_repeated_start_returns_one_runtime_and_allocation(cluster_env):
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer)])
        first = await start(db, lab)
        again = await start(db, lab)
        assert first["operation_id"] == again["operation_id"]
        assert cluster_env.hosts[peer].starts == 1

    run(cluster_env, scenario)


def test_lost_reply_keeps_reservation_and_retry_finds_the_runtime(cluster_env):
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer)])
        host = cluster_env.hosts[peer]
        host.lose_reply = True
        await refused(start(db, lab), "operation_pending")
        entry = cluster_registry.get(*KEY)
        assert entry["state"] == "unknown"
        assert (await start(db, lab))["state"] == "running"
        assert host.starts == 1

    run(cluster_env, scenario)


def test_unreachable_host_never_gets_a_second_copy(cluster_env):
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=None)])
        local = cluster_registry.local_id
        cluster_env.hosts[local].report = report(capabilities={"runtimes": {}})
        await cluster_service.refresh_host(db, local)
        assert (await start(db, lab))["host_id"] == peer
        cluster_env.hosts[peer].reachable = False
        cluster_env.hosts[local].report = report()
        await cluster_service.run_cycle(db)
        assert cluster_registry.get(*KEY)["state"] == "unknown"
        await refused(start(db, lab), "host_unknown_state")
        assert cluster_env.hosts[local].starts == 0
        with pytest.raises(NodeRuntimeError, match="unknown"):
            NodeRuntimeService().stop_node(lab, 1)
        assert cluster_registry.get(*KEY)["state"] == "unknown"
        # Recovery: the guest kept running and is observed again.
        cluster_env.hosts[peer].reachable = True
        await cluster_service.run_cycle(db)
        assert cluster_registry.get(*KEY)["state"] == "running"

    run(cluster_env, scenario)


def test_start_releases_lab_and_quota_locks_before_slow_work(cluster_env, monkeypatch):
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer)])
        locked, events = [], []

        @asynccontextmanager
        async def admission():
            locked.append(True)

            def assign(host_id):
                # The reservation is already committed when the file is written.
                events.append((cluster_registry.get(*KEY)["state"], host_id))

            try:
                yield StartView(lab, "demo.json", None, assign)
            finally:
                locked.pop()

        async def slow(host_id, node_data, publish):
            row = await db.get(ClusterPlacement, KEY)
            events.append((bool(locked), row.state, cluster_service.is_starting(*KEY)))
            # Deletion must not interleave with the unlocked part of a start.
            await refused(cluster_service.exclusive(LAB_ID, [1]).__aenter__(), "operation_pending")

        monkeypatch.setattr(cluster_service, "_transfer", slow)
        await cluster_service.start_node(
            db, lab, 1, lab_path="demo.json", quota=None, admission=admission
        )
        assert events == [("reserved", peer), (False, "reserved", True)]

    run(cluster_env, scenario)


@pytest.mark.parametrize("change", ["stop", "delete_node", "edit"])
def test_a_start_is_not_dispatched_after_the_node_changed_during_transfer(
    cluster_env, monkeypatch, change,
):
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer)])

        async def interfere(*_args):
            if change == "stop":
                NodeRuntimeService().stop_node(lab, 1)
            elif change == "delete_node":
                write_lab(cluster_env, [])
            else:
                write_lab(cluster_env, [node(1, placement_host_id=peer, ram=4096)])

        monkeypatch.setattr(cluster_service, "_transfer", interfere)
        await refused(start(db, lab), "operation_superseded")
        host = cluster_env.hosts[peer]
        assert host.starts == 0
        assert cluster_registry.get(*KEY)["state"] == ("stopped" if change == "stop" else "failed")

    run(cluster_env, scenario)


def test_pending_local_starts_count_against_the_owner_quota(cluster_env):
    quota = ResourceQuotaContext("alice", 3, -1, {LAB_ID: "alice"}, {LAB_ID: "demo.json"})

    async def scenario(db):
        await join(cluster_env, db)
        cluster_registry.put({
            "lab_id": LAB_ID, "node_id": 2, "lab_path": "demo.json", "owner": "alice",
            "host_id": cluster_registry.local_id, "state": "reserved", "cpu": 2, "ram_mb": 2048,
            "operation_id": "x", "revision": 1,
        })
        with pytest.raises(NodeRuntimeError, match="2 in use plus 2 requested"):
            NodeRuntimeService()._enforce_node_quota(quota, 2, 2048)

    run(cluster_env, scenario)


def test_remote_captures_are_limited_on_the_controller(cluster_env, monkeypatch):
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer)])
        await start(db, lab)
        release = asyncio.Event()

        async def capture(*_args):
            await release.wait()
            return {}

        cluster_env.hosts[peer].capture = capture
        first = asyncio.create_task(cluster_service.capture(lab, 1, 0, {}))
        await asyncio.sleep(0)
        await refused(cluster_service.capture(lab, 1, 0, {}), "capture_busy")
        release.set()
        assert await first == {}
        assert await cluster_service.capture(lab, 1, 0, {}) == {}

    run(cluster_env, scenario)


def test_image_transfer_reports_percentages(cluster_env, monkeypatch):
    events = []

    async def scenario(db):
        peer = await join(cluster_env, db)
        host = cluster_env.hosts[peer]
        host.has_image = False

        def sync(entries, progress=None):
            if progress:
                for sent in (1, 50, 100):
                    progress(sent, 100)

        host.sync_artifacts = sync
        monkeypatch.setattr(artifacts, "image_files", lambda node_data: ["qemu/img/hda.qcow2"])
        monkeypatch.setattr(artifacts, "manifest", lambda files: [])

        async def publish(path, event_type, payload, **_):
            if "percent" in payload:
                events.append(payload["percent"])

        monkeypatch.setattr(ws_hub, "publish", publish)
        await start(db, write_lab(cluster_env, [node(1, placement_host_id=peer)]))
        await asyncio.sleep(0.05)
        assert events == [1, 50, 100]

    run(cluster_env, scenario)


def test_console_relays_close_when_reconciliation_finds_a_node_stopped(cluster_env, monkeypatch):
    closed = []

    async def scenario(db):
        peer = await join(cluster_env, db)
        await start(db, write_lab(cluster_env, [node(1, placement_host_id=peer)]))
        monkeypatch.setattr(console_relay, "close", closed.append)
        cluster_env.hosts[peer].running.clear()
        await cluster_service.run_cycle(db)
        assert cluster_registry.get(*KEY)["state"] == "stopped" and KEY in closed

    run(cluster_env, scenario)


def test_paired_nodes_follow_their_partner_and_refuse_to_split(cluster_env):
    async def scenario(db):
        peer = await join(cluster_env, db)
        pair = [node(i, placement_group="g", placement_host_id=None) for i in (1, 2)]
        lab = write_lab(cluster_env, pair)
        first = await start(db, lab, 1)
        # Alone, the second node would rank the other, emptier host first.
        assert (await start(db, lab, 2))["host_id"] == first["host_id"]
        NodeRuntimeService().stop_node(lab, 2)
        NodeRuntimeService().wipe_node(lab, 2)
        elsewhere = ({peer, cluster_registry.local_id} - {first["host_id"]}).pop()
        lab["nodes"]["2"]["placement_host_id"] = elsewhere
        write_lab(cluster_env, list(lab["nodes"].values()))
        error = await refused(start(db, lab, 2), "pinned_host_unavailable")
        assert "partner" in error.message

    run(cluster_env, scenario)


@pytest.mark.parametrize("lack", ["overlay", "disk"])
def test_eligibility_covers_overlay_support_and_room_for_the_image(cluster_env, lack):
    async def scenario(db):
        peer = await join(cluster_env, db)
        host = cluster_env.hosts[peer]
        lab = write_lab(
            cluster_env, [node(1, placement_host_id=peer)],
            networks={"1": {"id": 1, "name": "lan", "type": "linux_bridge", "config": {},
                            "runtime": {"bridge_name": "novabr1"}}},
            links=[{"id": "l", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 1}}],
        )
        if lack == "overlay":
            host.report["capabilities"]["overlay"] = False
            expected = "overlay"
        else:
            image = cluster_env.settings.IMAGES_DIR / "qemu/img/hda.qcow2"
            image.parent.mkdir(parents=True)
            with image.open("wb") as handle:
                handle.truncate(200 * 1048576)
            cluster_env.hosts[cluster_registry.local_id].resolve_image = lambda _node: {
                "present": True, "files": ["qemu/img/hda.qcow2"],
            }
            host.has_image = False
            host.report["resources"]["disk_free_mb"] = 2100
            expected = "copy the image"
        await cluster_service.refresh_host(db, peer)
        error = await refused(start(db, lab), "pinned_host_unavailable")
        assert expected in error.message and host.starts == 0

    run(cluster_env, scenario)


def test_confirmed_failure_releases_capacity(cluster_env):
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer)])
        cluster_env.hosts[peer].fail_start = "boom"
        error = await refused(start(db, lab), "operation_failed")
        assert "boom" in error.message
        row = await db.get(ClusterPlacement, KEY)
        assert row.state == "failed" and row.data_host_id is None

    run(cluster_env, scenario)


def test_interrupted_reservation_is_fenced_then_released(cluster_env):
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer)])
        cluster_env.hosts[peer].lose_reply = True
        await refused(start(db, lab), "operation_pending")
        host = cluster_env.hosts[peer]
        # The request never reached the host.
        host.reset_data()
        cluster_registry.update(KEY, reserved_at=0)
        await cluster_service.run_cycle(db)
        assert cluster_registry.get(*KEY)["state"] == "failed"
        assert host.requests[-1]["action"] == "stop"
        assert host.requests[-1]["revision"] > host.requests[0]["revision"]

    run(cluster_env, scenario)


def test_stopped_node_stays_with_its_disk_until_wiped(cluster_env):
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer)])
        await start(db, lab)
        runtime = NodeRuntimeService()
        assert runtime.is_node_running(*KEY)
        assert runtime.read_logs(*KEY) == f"log from {peer}\n"
        enriched = runtime.enrich_node(LAB_ID, 1, lab["nodes"]["1"])
        assert (enriched["status"], enriched["assigned_host_id"]) == (2, peer)
        runtime.stop_node(lab, 1)
        assert not runtime.is_node_running(*KEY)
        lab["nodes"]["1"]["placement_host_id"] = cluster_registry.local_id
        await refused(start(db, lab), "data_pinned")
        cluster_env.hosts[peer].report = report(resources={**report()["resources"], "disk_free_mb": 1})
        await cluster_service.refresh_host(db, peer)
        lab["nodes"]["1"]["placement_host_id"] = None
        write_lab(cluster_env, list(lab["nodes"].values()))
        await refused(start(db, lab), "insufficient_disk")
        assert cluster_env.hosts[cluster_registry.local_id].starts == 0
        runtime.wipe_node(lab, 1)
        assert (await start(db, lab))["host_id"] == cluster_registry.local_id

    run(cluster_env, scenario)


def test_missing_sample_and_missing_image_are_refusals(cluster_env):
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer)])
        host = cluster_env.hosts[peer]
        host.reachable = False
        await cluster_service.refresh_host(db, peer)
        await refused(start(db, lab), "pinned_host_unavailable")
        host.reachable = True
        host.has_image = False
        cluster_env.hosts[cluster_registry.local_id].has_image = False
        error = await refused(start(db, lab), "pinned_host_unavailable")
        assert error.data["reasons"][0]["reason"] == "missing_image"
        assert host.starts == 0

    run(cluster_env, scenario)


def test_owner_quota_includes_other_hosts(cluster_env):
    quota = ResourceQuotaContext("alice", 3, -1, {LAB_ID: "alice"}, {LAB_ID: "demo.json"})

    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(i, placement_host_id=peer) for i in (1, 2)])
        await start(db, lab, 1, quota)
        error = await refused(start(db, lab, 2, quota), "quota_exceeded")
        assert "2 in use plus 2 requested" in error.message

    run(cluster_env, scenario)


def test_drain_lists_dependencies_and_removal_requires_resolution(cluster_env):
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer), node(2, placement_host_id=peer)])
        await start(db, lab, 1)
        drained = await cluster_service.set_drained(db, peer, True, actor="admin")
        assert drained["dependencies"]["running_nodes"][0]["node_id"] == 1
        await refused(start(db, lab, 2), "pinned_host_unavailable")
        await refused(cluster_service.remove_host(db, peer, actor="admin"), "host_has_dependencies")
        NodeRuntimeService().wipe_node(lab, 1)
        await cluster_service.remove_host(db, peer, actor="admin")
        assert peer not in cluster_registry.hosts
        await refused(
            cluster_service.remove_host(db, cluster_registry.local_id, actor="admin"),
            "local_host_required",
        )

    run(cluster_env, scenario)


def test_state_survives_a_controller_restart(cluster_env):
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer)])
        await start(db, lab)
        hosts = dict(cluster_env.hosts)
        cluster_registry.reset()
        with pytest.raises(NodeRuntimeError, match="not loaded"):
            NodeRuntimeService().stop_node(
                {**lab, "nodes": {"1": {**lab["nodes"]["1"], "assigned_host_id": peer}}}, 1
            )
        await cluster_service.run_cycle(db)
        assert cluster_registry.remote(*KEY)["state"] == "running"
        assert hosts[peer].starts == 1

    run(cluster_env, scenario)


@pytest.mark.parametrize("lose_reply", [False, True])
def test_a_reset_agent_keeps_the_reservation_of_a_node_seen_running(cluster_env, lose_reply):
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer)])
        host = cluster_env.hosts[peer]
        if lose_reply:
            host.lose_reply = True
            await refused(start(db, lab), "operation_pending")
            await cluster_service.run_cycle(db)
        else:
            await start(db, lab)
        assert cluster_registry.get(*KEY)["state"] == "running"
        host.reset_data()
        for _ in range(2):
            await cluster_service.run_cycle(db)
            assert cluster_registry.get(*KEY)["state"] == "unknown"
        await refused(start(db, lab), "host_unknown_state")
        for _ in range(2):
            with pytest.raises(NodeRuntimeError):
                NodeRuntimeService().stop_node(lab, 1)
        await cluster_service.run_cycle(db)
        assert cluster_registry.get(*KEY)["state"] == "unknown"
        assert host.starts == 1
        await refused(cluster_service.remove_host(db, peer, actor="admin"), "host_has_dependencies")

    run(cluster_env, scenario)


def _spanning_lab(env, first, second, config=None):
    network = {"id": 1, "name": "lan", "type": "linux_bridge", "config": config or {},
               "runtime": {"bridge_name": "novabr1"}}
    return write_lab(
        env,
        [node(1, placement_host_id=first), node(2, placement_host_id=second)],
        networks={"1": network},
        links=[
            {"id": f"l{i}", "from": {"node_id": i, "interface_index": 0}, "to": {"network_id": 1}}
            for i in (1, 2)
        ],
    )


def cluster_service_lab(env):
    return json.loads((env.settings.LABS_DIR / "demo.json").read_text())


def test_network_spanning_hosts_keeps_identity_and_releases_after_cleanup(cluster_env):
    async def scenario(db):
        b = await join(cluster_env, db, "b")
        c = await join(cluster_env, db, "c")
        lab = _spanning_lab(cluster_env, b, c, {"dhcp": True})
        await start(db, lab, 1)
        await start(db, lab, 2)
        record = (await db.execute(select(ClusterNetworkRecord))).scalars().one()
        await db.refresh(record)
        local = cluster_registry.local_id
        # The managed service host stays in the overlay with no local guests.
        assert record.service_host_id == local
        assert set(record.participants) == {local, b, c}
        assert record.bridge == "novabr1" and record.mtu == 1500
        vni = record.vni
        sent = cluster_env.hosts[c].requests[-1]["lab"]["networks"]["1"]["runtime"]["bridge_name"]
        assert sent == "novabr1"
        counter = await db.get(ClusterNetworkRevision, record.network_uid)
        await db.refresh(counter)
        settled = counter.revision
        await cluster_service.converge_networks(db)
        await db.refresh(record)
        await db.refresh(counter)
        assert record.vni == vni and counter.revision == settled
        lab["networks"]["1"]["config"] = {"dhcp": False}
        write_lab(cluster_env, list(lab["nodes"].values()), networks=lab["networks"], links=lab["links"])
        await cluster_service.converge_networks(db)
        await db.refresh(counter)
        assert counter.revision == settled + 1
        action, sent_intent, _ = cluster_env.hosts[b].network_calls[-1]
        # A switched-off service stays described so its host tears it down.
        assert sent_intent["service"]["config"] == {"dhcp": False}
        assert sent_intent["revision"] == settled + 1

        del lab["networks"]["1"]
        write_lab(cluster_env, list(lab["nodes"].values()))
        # Attached nodes hold the network until their links are reconciled.
        await cluster_service.converge_networks(db)
        await db.refresh(record)
        assert not record.deleting
        await cluster_service.sync_lab(db, "demo.json")
        cluster_env.hosts[c].reachable = False
        await cluster_service.converge_networks(db)
        await db.refresh(record)
        assert record.deleting and record.participants == [c]
        await db.refresh(counter)
        removal = counter.revision
        assert removal == settled + 2
        cluster_env.hosts[c].reachable = True
        await cluster_service.converge_networks(db)
        assert (await db.execute(select(ClusterNetworkRecord))).scalars().all() == []
        action, sent_intent, release = cluster_env.hosts[c].network_calls[-1]
        assert (action, release, sent_intent["revision"]) == ("remove", True, removal)
        # The counter outlives the record: the identity never counts backwards.
        write_lab(
            cluster_env, list(lab["nodes"].values()),
            networks={"1": {"id": 1, "name": "lan", "type": "linux_bridge", "config": {},
                            "runtime": {"bridge_name": "novabr1"}}},
            links=lab["links"],
        )
        await networks.converge(
            db, record.network_uid, {b, c},
            lab=cluster_service_lab(cluster_env), network_id=1,
        )
        await db.refresh(counter)
        assert counter.revision == removal + 1

    run(cluster_env, scenario)


def test_reservation_lists_every_network_before_any_host_is_touched(cluster_env, monkeypatch):
    seen = []

    async def scenario(db):
        b = await join(cluster_env, db, "b")
        lab = _spanning_lab(cluster_env, b, b)
        uid = networks.network_uid(LAB_ID, 1, lab["networks"]["1"])[0]

        async def ensure(session, data, node_id, host_id, guests_for):
            row = await session.get(ClusterPlacement, (LAB_ID, node_id))
            await session.refresh(row)
            # Committed, and visible to another node's membership computation.
            seen.append((row.state, row.networks, guests_for(uid, data, 1)))
            seen.append(cluster_service._network_guests((LAB_ID, 2))(uid, data, 1))
            raise ClusterError("network_unavailable", "stop here")

        monkeypatch.setattr(networks, "ensure_for_node", ensure)
        await refused(start(db, lab, 1), "network_unavailable")
        assert seen == [("reserved", [uid], set()), {b}]
        assert cluster_registry.get(*KEY)["networks"] == []

    run(cluster_env, scenario)


@pytest.mark.parametrize("damage", ["unreadable", "duplicated", "missing"])
def test_an_unresolved_lab_never_removes_its_networks(cluster_env, damage):
    async def scenario(db):
        b = await join(cluster_env, db, "b")
        lab = _spanning_lab(cluster_env, b, cluster_registry.local_id, {"dhcp": True})
        await start(db, lab, 1)
        NodeRuntimeService().stop_node(lab, 1)
        path = cluster_env.settings.LABS_DIR / "demo.json"
        if damage == "unreadable":
            path.write_text("{")
        elif damage == "duplicated":
            (path.parent / "copy.json").write_text(path.read_text())
        else:
            path.unlink()
        calls = len(cluster_env.hosts[b].network_calls)
        await cluster_service.converge_networks(db)
        [record] = (await db.execute(select(ClusterNetworkRecord))).scalars().all()
        await db.refresh(record)
        assert not record.deleting and len(cluster_env.hosts[b].network_calls) == calls
        assert record.observed[b]["reason"] == "lab_unresolved"
        # An explicit deletion is proof.
        await cluster_service.tombstone_lab(db, LAB_ID)
        await cluster_service.converge_networks(db)
        assert (await db.execute(select(ClusterNetworkRecord))).scalars().all() == []

    run(cluster_env, scenario)


def test_one_broken_network_does_not_stop_convergence_of_the_next(cluster_env, monkeypatch):
    attempted = []

    async def scenario(db):
        b = await join(cluster_env, db, "b")
        lab = _spanning_lab(cluster_env, b, b, {"dhcp": True})
        lab["networks"]["2"] = {**lab["networks"]["1"], "id": 2, "runtime": {"bridge_name": "novabr2"}}
        lab["links"].append({"id": "x", "from": {"node_id": 1, "interface_index": 1}, "to": {"network_id": 2}})
        write_lab(cluster_env, list(lab["nodes"].values()), networks=lab["networks"], links=lab["links"])
        await start(db, lab, 1)

        async def broken(session, uid, *_args, **_kwargs):
            attempted.append(uid)
            raise RuntimeError("helper exploded")

        monkeypatch.setattr(networks, "converge", broken)
        await cluster_service.converge_networks(db)
        assert len(attempted) == 2

    run(cluster_env, scenario)


def test_mtu_failure_blocks_the_start(cluster_env):
    async def scenario(db):
        b = await join(cluster_env, db, "b")
        lab = _spanning_lab(cluster_env, b, cluster_registry.local_id or None)
        host = cluster_env.hosts[b]
        host.network = lambda action, intent, **_: {
            "overlay": {"state": "ready"},
            "peers": [{"host_id": cluster_registry.local_id, "state": "mtu_failure"}],
        }
        await refused(start(db, lab, 1), "mtu_failure")
        assert host.starts == 0
        assert cluster_registry.get(*KEY)["state"] == "failed"

    run(cluster_env, scenario)


def test_host_bound_networks_stay_on_the_controller_host(cluster_env):
    async def scenario(db):
        b = await join(cluster_env, db, "b")
        lab = write_lab(
            cluster_env, [node(1, placement_host_id=b)],
            networks={"1": {"id": 1, "name": "wan", "type": "bridge_cloud", "config": {}, "runtime": {}}},
            links=[{"id": "l", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 1}}],
        )
        error = await refused(start(db, lab), "pinned_host_unavailable")
        assert "bound to the controller" in error.message
        assert cluster_env.hosts[b].starts == 0

    run(cluster_env, scenario)


def test_local_placement_uses_the_runtime_through_the_same_contract(cluster_env, monkeypatch):
    running = set()
    monkeypatch.setattr(
        NodeRuntimeService, "start_node", lambda self, lab, node_id, **_: running.add(node_id)
    )
    monkeypatch.setattr(
        NodeRuntimeService, "_stop_node",
        lambda self, lab, lab_id, node_id, **_: running.discard(node_id),
    )
    monkeypatch.setattr(
        NodeRuntimeService, "is_node_running", lambda self, lab_id, node_id: node_id in running
    )
    monkeypatch.setattr(AgentCore, "status", lambda self: report())
    monkeypatch.setattr(AgentCore, "inventory", lambda self: [
        {"lab_id": LAB_ID, "node_id": n, "running": True} for n in running
    ])
    monkeypatch.setattr(AgentCore, "resolve_image", lambda self, node: {"present": True})
    monkeypatch.setattr(cluster_registry, "agent_factory", cluster_registry._default_agent)

    async def scenario(db):
        lab = write_lab(cluster_env, [node(1, placement_host_id=None)])
        entry = await start(db, lab)
        assert entry["host_id"] == cluster_registry.local_id and running == {1}
        # The authoritative lab file is never replaced by an agent copy.
        assert not (cluster_env.settings.LABS_DIR / f"{LAB_ID}.json").exists()
        NodeRuntimeService().stop_node(lab, 1)
        await cluster_service.flush(db)
        row = await db.get(ClusterPlacement, KEY)
        await db.refresh(row)
        assert row.state == "stopped" and not running

    run(cluster_env, scenario)


@pytest.mark.parametrize("held", ["during_teardown", "at_the_final_write"])
def test_a_start_queued_during_node_delete_launches_nothing(cluster_env, monkeypatch, held):
    """The node lock covers the lab write, so a queued start finds no node."""
    async def scenario(db):
        peer = await join(cluster_env, db)
        lab = write_lab(cluster_env, [node(1, placement_host_id=peer)])
        host = cluster_env.hosts[peer]
        await start(db, lab)
        queued = []

        @asynccontextmanager
        async def admission():
            yield StartView(
                json.loads((cluster_env.settings.LABS_DIR / "demo.json").read_text()),
                "demo.json", None,
            )

        def begin_start():
            queued.append(asyncio.ensure_future(cluster_service.start_node(
                db, lab, 1, lab_path="demo.json", quota=None, admission=admission,
            )))

        locked_lab = labs._locked_lab

        @asynccontextmanager
        async def contended(path):
            if held == "at_the_final_write":
                begin_start()
            # The lab lock is slow to arrive: the queued start gets every
            # chance to finish first. It can only if the node lock is free.
            await asyncio.wait(queued, timeout=0.5)
            async with locked_lab(path) as found:
                yield found

        remove_runtime = labs._remove_runtime

        async def teardown(*args):
            if held == "during_teardown":
                begin_start()
                await asyncio.sleep(0)  # it reaches the node lock
            return await remove_runtime(*args)

        monkeypatch.setattr(labs, "_locked_lab", contended)
        monkeypatch.setattr(labs, "_remove_runtime", teardown)
        response = await labs.delete_node("demo.json", 1, current_user=ADMIN, db=db)
        assert response["code"] == 200, response
        await asyncio.wait(queued)
        # Only the start made before the delete ever reached the host.
        assert [r["action"] for r in host.requests].count("start") == 1
        assert not host.running
        await refused(queued[0], "node_missing")
        entry = cluster_registry.get(*KEY)
        assert entry["state"] not in ("reserved", "running", "unknown")

    run(cluster_env, scenario)
