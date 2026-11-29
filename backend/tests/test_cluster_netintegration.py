# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0
"""Controller and agent network integration (#436).

The controller, the real ``cluster_network`` module, ``host_net`` and the
privileged helper run unmodified. Only the hosts are simulated: each has its
own in-memory kernel, fence records and bridge fingerprints.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import threading

import pytest
from sqlalchemy import select

import app.services as services_package
import app.services.cluster_network as real_cluster_network
from app.models.cluster import ClusterNetworkRecord, ClusterNetworkRevision, ClusterPlacement
from app.routers import networks as networks_router
from app.schemas.network import NetworkCreate, NetworkUpdate
from app.schemas.user import UserRead
from app.services import host_net
from app.services.cluster import networks
from app.services.cluster.protocol import ClusterError, HostUnreachable
from app.services.cluster.registry import cluster_registry
from app.services.network_service import (
    NetworkServiceError,
    network_service,
    remote_service_owner,
)
from app.services.node_runtime_service import NodeRuntimeService
from tests import overlay_fake_kernel
from tests.cluster_fakes import (  # noqa: F401 - fixture
    LAB_ID,
    FakeHost,
    cluster_env,
    join,
    node,
    report,
    write_lab,
)
from tests.test_nova_ve_net_helper import helper  # noqa: F401 - fixture

OTHER_LAB = "22222222-2222-2222-2222-222222222222"
ADMIN = UserRead(username="admin", role="admin", email="admin@example.com", name="Admin")


class Fleet:
    """Compute hosts sharing one helper module, switched under a lock."""

    def __init__(self, helper, monkeypatch, tmp_path):
        self.helper = helper
        self.monkeypatch = monkeypatch
        self.tmp = tmp_path
        self.lock = threading.RLock()
        self.hosts: dict[str, "SimHost"] = {}
        self.current: SimHost | None = None
        self.log: list[tuple[str, str, bool]] = []

    def add(self, host: "SimHost") -> None:
        root = self.tmp / "hosts" / str(len(self.hosts))
        root.mkdir(parents=True)
        host.root = root
        host.kernel = overlay_fake_kernel.install(self.helper, self.monkeypatch, root)
        host.attributes = dict(vars(self.helper))
        self.hosts[host.host_id] = host

    def activate(self, host: "SimHost") -> None:
        vars(self.helper).update(host.attributes)
        os.environ["NOVA_VE_OVERLAY_STATE_DIR"] = str(self.helper.OVERLAY_STATE_DIR)
        os.environ["NOVA_VE_BRIDGE_FINGERPRINT_ROOT"] = str(host.root / "fingerprints")
        self.current = host

    @contextlib.contextmanager
    def on(self, host: "SimHost"):
        with self.lock:
            previous = self.current
            self.activate(host)
            try:
                yield host.kernel
            finally:
                self.activate(previous)


class SimHost(FakeHost):
    def __init__(self, fleet: Fleet, host_id: str):
        super().__init__(host_id)
        self.fleet = fleet
        self.report = report(underlay_mtu={"eth0": 1500})
        self.fail_actions: set[str] = set()

    def network(self, action, intent, *, release=False):
        if not self.reachable:
            raise HostUnreachable("The compute host did not answer.")
        with self.fleet.on(self):
            self.fleet.log.append((self.host_id, action, release))
            self.network_calls.append((action, intent, release))
            if action in self.fail_actions:
                raise ClusterError("host_network_failed", f"simulated {action} failure")
            return cluster_registry.local_core.network(action, intent, self.host_id, release=release)

    def claim(self, bridge):
        with self.fleet.on(self):
            return host_net.cluster_claim(bridge)

    def serves(self, bridge):
        return bridge in self.kernel.servers

    def reboot(self):
        with self.fleet.on(self):
            for name in [n for n in self.kernel.links if n != "eth0"]:
                self.kernel.delete_link(name)
            self.kernel.chains.clear()
            self.kernel.servers.clear()


@pytest.fixture
def fleet(cluster_env, helper, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setitem(sys.modules, "app.services.cluster_network", real_cluster_network)
    monkeypatch.setattr(services_package, "cluster_network", real_cluster_network, raising=False)
    monkeypatch.delenv("NOVA_VE_SANDBOX_MODE", raising=False)
    (tmp_path / "instance_id").write_text("test-instance-436")
    monkeypatch.setenv("NOVA_VE_INSTANCE_ID_FILE", str(tmp_path / "instance_id"))
    monkeypatch.setenv("NOVA_VE_OVERLAY_STATE_DIR", "")
    monkeypatch.setenv("NOVA_VE_BRIDGE_FINGERPRINT_ROOT", "")
    value = Fleet(helper, monkeypatch, tmp_path)

    def run(argv, *, input_text=None):
        argv = list(argv)
        host = value.current
        if argv[1:2] != ["-n"]:
            return host.kernel.run(argv)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = helper.main(argv[3:])
        return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())

    def vxlan_probe(local_ip, peer_ip, *_args):
        # A datagram is counted only by a peer that already built its overlay.
        for host in value.hosts.values():
            if host.kernel.addresses["eth0"][0].startswith(f"{peer_ip}/") and any(
                name.startswith("novx") for name in host.kernel.links
            ):
                host.kernel.received[local_ip] = host.kernel.received.get(local_ip, 0) + 1
        return True

    def links():
        return value.current.kernel.links

    monkeypatch.setattr(host_net, "_run", run)
    monkeypatch.setattr(host_net, "_ip_bin", lambda: "ip")
    monkeypatch.setattr(
        host_net, "is_overlay_bridge",
        lambda name: str(links().get(name, {}).get("ifalias", "")).startswith("nova-ve-"),
    )
    monkeypatch.setattr(host_net, "bridge_exists", lambda name: name in links())
    monkeypatch.setattr(host_net, "host_iface_exists", lambda name: name in links())
    monkeypatch.setattr(host_net, "underlay_probe", lambda *args: "ok")
    monkeypatch.setattr(host_net, "vxlan_probe", vxlan_probe)
    monkeypatch.setattr(
        "app.services.network_info_service.dhcp_server_pid",
        lambda bridge: 4321 if bridge in value.current.kernel.servers else None,
    )
    monkeypatch.setattr(
        "app.services.network_info_service.dhcp_server_layout", lambda bridge: "current"
    )

    def factory(host):
        found = value.hosts.get(host["id"])
        if found is None:
            found = SimHost(value, host["id"])
            value.add(found)
            if host["is_local"]:
                value.activate(found)
            address = "192.0.2.1" if host["is_local"] else host["address"]
            found.kernel.addresses["eth0"] = [f"{address}/24"]
            if value.current is not None:
                value.activate(value.current)
        return found

    monkeypatch.setattr(cluster_registry, "agent_factory", factory)
    value.env = cluster_env
    return value


def run(env, scenario):
    import asyncio

    async def main():
        async with env.sessions() as db:
            return await scenario(db)

    return asyncio.run(main())


async def cluster(fleet, db, *names):
    """Enroll ``names``; return the controller host followed by the new ones."""
    ids = [await join(fleet.env, db, name) for name in names]
    return [fleet.hosts[cluster_registry.local_id], *(fleet.hosts[i] for i in ids)]


def body(response):
    return json.loads(response.body) if hasattr(response, "body") else response


async def api_create(db, name="lan", network_type="linux_bridge", config=None, path="demo.json"):
    return body(await networks_router.create_network(
        path, NetworkCreate(name=name, type=network_type, config=config), current_user=ADMIN, db=db,
    ))


async def api_patch(db, network_id, config, path="demo.json"):
    return body(await networks_router.patch_network(
        path, network_id, NetworkUpdate(config=config), current_user=ADMIN, db=db,
    ))


def stored(env, path="demo.json"):
    return json.loads((env.settings.LABS_DIR / path).read_text())


async def record_of(db, uid):
    return (await db.execute(
        select(ClusterNetworkRecord).where(ClusterNetworkRecord.network_uid == uid)
        .execution_options(populate_existing=True)
    )).scalars().first()


async def reserve(db, host_id, uid, node_id=1, lab_id=LAB_ID, state="reserved"):
    """What the start path commits before any network work."""
    db.add(ClusterPlacement(
        lab_id=lab_id, node_id=node_id, lab_path="demo.json", host_id=host_id, state=state,
        kind="qemu", operation_id="op", revision=1, link_digest="", networks=[uid], updated_at=1,
    ))
    await db.commit()


DHCP = {"cidr": "10.98.0.0/24", "dhcp": True}
NAT = {"cidr": "10.99.0.0/24", "dhcp": True, "egress_interface": "eth0"}
UID = f"{LAB_ID}.1"


@pytest.mark.parametrize(
    ("network_type", "config"), [("nat_cloud", NAT), ("linux_bridge", DHCP)], ids=["nat", "dhcp"]
)
def test_remote_service_owner_serves_alone_from_creation(fleet, network_type, config):
    write_lab(fleet.env, [])

    async def scenario(db):
        local, b = await cluster(fleet, db, "b")
        fleet.log.clear()
        result = await api_create(db, network_type=network_type,
                                  config={**config, "service_host_id": b.host_id})
        assert result["code"] == 201, result
        assert result["network"]["config"]["service_host_id"] == b.host_id
        assert result["cluster"]["applied"] and result["cluster"]["ready"], result["cluster"]
        bridge = result["network"]["runtime"]["bridge_name"]
        # Preflight, then the controller fence, then the owner.
        actions = [(host, action) for host, action, _ in fleet.log if action != "observe"]
        assert actions == [
            (b.host_id, "preflight"), (local.host_id, "remove"), (b.host_id, "reconcile")
        ]
        assert b.serves(bridge) and not local.serves(bridge)
        assert bridge not in local.kernel.links
        assert local.claim(bridge)["state"] == "left"
        record = await record_of(db, UID)
        assert record.service_host_id == b.host_id and record.participants == [b.host_id]

        # Opening the lab on the controller provisions nothing for it.
        summary = network_service.ensure_lab_bridges("demo.json")
        assert summary["cluster_managed"] == [bridge] and not local.serves(bridge)

    run(fleet.env, scenario)


def test_unclaimed_remote_network_gets_no_local_service(fleet):
    write_lab(fleet.env, [])

    async def scenario(db):
        local, b = await cluster(fleet, db, "b")
        payload = network_service._create_network_locked(
            "demo.json", {"name": "lan", "type": "nat_cloud",
                          "config": {**NAT, "service_host_id": b.host_id}},
        )
        bridge = payload["runtime"]["bridge_name"]
        assert local.claim(bridge) is None
        network_service.ensure_lab_bridges("demo.json")
        network_service._patch_network_locked("demo.json", 1, {"config": {"dhcp": False}})
        network_service._patch_network_locked("demo.json", 1, {"config": {"dhcp": True}})
        assert not local.kernel.servers and bridge not in local.kernel.links

    run(fleet.env, scenario)


def test_remote_owned_bridge_without_dhcp_is_still_provisioned(fleet):
    write_lab(fleet.env, [])

    async def scenario(db):
        local, b = await cluster(fleet, db, "b")
        payload = network_service._create_network_locked(
            "demo.json", {"name": "lan", "type": "linux_bridge",
                          "config": {**DHCP, "service_host_id": b.host_id}},
        )
        bridge = payload["runtime"]["bridge_name"]
        network_service._patch_network_locked("demo.json", 1, {"config": {"dhcp": False}})
        network_service.ensure_lab_bridges("demo.json")
        assert bridge in local.kernel.links and not local.kernel.servers

    run(fleet.env, scenario)


def test_service_host_is_validated_and_never_moves(fleet):
    write_lab(fleet.env, [])

    async def scenario(db):
        local, b = await cluster(fleet, db, "b")
        unknown = await api_create(db, config={**DHCP, "service_host_id": "nope"})
        assert unknown["code"] == 422 and unknown["field"] == "config.service_host_id"
        plain = await api_create(db, config={"service_host_id": b.host_id})
        assert plain["code"] == 422
        bad = await api_create(db, network_type="nat_cloud", config={
            **NAT, "egress_interface": "eth9", "service_host_id": b.host_id})
        assert (bad["code"], bad["reason"]) == (409, "uplink_unavailable"), bad
        b.reachable = False
        down = await api_create(db, config={**DHCP, "service_host_id": b.host_id})
        assert (down["code"], down["reason"]) == (503, "service_host_unreachable"), down
        assert stored(fleet.env)["networks"] == {}
        b.reachable = True

        # The controller's host is the stored default.
        created = await api_create(db, config=DHCP)
        assert created["network"]["config"]["service_host_id"] == local.host_id
        assert "cluster" not in created  # stays a standalone network
        network_id = created["network"]["id"]
        moved = await api_patch(db, network_id, {"service_host_id": b.host_id})
        assert (moved["code"], moved["reason"]) == (409, "service_host_immutable")
        # Turning DHCP off and on keeps the owner.
        for dhcp in (False, True):
            edited = await api_patch(db, network_id, {"dhcp": dhcp, "service_host_id": None})
            assert edited["network"]["config"]["service_host_id"] == local.host_id, edited
        with pytest.raises(NetworkServiceError):
            network_service._patch_network_locked(
                "demo.json", network_id, {"config": {"dhcp": False, "service_host_id": b.host_id}}
            )

    run(fleet.env, scenario)


def test_single_host_networks_are_unchanged(fleet):
    write_lab(fleet.env, [])

    async def scenario(db):
        from app.services.cluster.service import cluster_service

        await cluster_service.ensure_local_host(db)
        local = fleet.hosts[cluster_registry.local_id]
        created = await api_create(db, network_type="nat_cloud", config=NAT)
        assert "service_host_id" not in created["network"]["config"] and "cluster" not in created
        bridge = created["network"]["runtime"]["bridge_name"]
        assert local.serves(bridge) and local.claim(bridge) is None
        assert not fleet.log

    run(fleet.env, scenario)


def test_failed_controller_fence_blocks_every_other_host(fleet):
    write_lab(fleet.env, [])

    async def scenario(db):
        local, b = await cluster(fleet, db, "b")
        local.fail_actions = {"remove"}
        result = await api_create(db, config={**DHCP, "service_host_id": b.host_id})
        assert result["code"] == 201 and not result["cluster"]["applied"]
        assert not [c for c in b.network_calls if c[0] == "reconcile"]
        record = await record_of(db, UID)
        assert "could not be fenced" in record.observed[b.host_id]["error"]
        assert record.participants == sorted([local.host_id, b.host_id])
        local.fail_actions = set()
        lab = stored(fleet.env)
        record = await networks.converge(db, UID, set(), lab=lab, network_id=1)
        assert record.participants == [b.host_id]
        assert b.serves(record.bridge)

    run(fleet.env, scenario)


def test_second_pass_reports_ready_and_reboot_recovers_at_the_same_revision(fleet):
    write_lab(fleet.env, [])

    async def scenario(db):
        local, b, c = await cluster(fleet, db, "b", "c")
        await api_create(db, config={**DHCP, "service_host_id": b.host_id})
        await reserve(db, c.host_id, UID)
        lab = stored(fleet.env)
        record = await networks.converge(db, UID, set(), lab=lab, network_id=1)
        actions = [action for host, action, _ in fleet.log if host == c.host_id]
        assert actions[0] == "reconcile" and "observe" in actions
        assert all(record.observed[h.host_id]["ready"] for h in (b, c)), record.observed
        revision = c.network_calls[-1][1]["revision"]

        b.reboot()
        assert not b.serves(record.bridge)
        record = await networks.converge(db, UID, set(), lab=lab, network_id=1)
        assert b.serves(record.bridge) and record.observed[b.host_id]["ready"]
        assert b.network_calls[-1][1]["revision"] == revision
        assert not local.serves(record.bridge) and not c.serves(record.bridge)

    run(fleet.env, scenario)


def test_edit_converges_and_removal_releases_the_controller_last(fleet):
    write_lab(fleet.env, [])

    async def scenario(db):
        local, b = await cluster(fleet, db, "b")
        created = await api_create(db, config={**DHCP, "service_host_id": b.host_id})
        bridge = created["network"]["runtime"]["bridge_name"]
        edited = await api_patch(db, 1, {"dhcp": False})
        assert edited["cluster"]["applied"], edited
        assert not b.serves(bridge)
        await api_patch(db, 1, {"dhcp": True})
        assert b.serves(bridge) and not local.serves(bridge)

        b.reachable = False
        fleet.log.clear()
        deleted = body(await networks_router.delete_network(
            "demo.json", 1, current_user=ADMIN, db=db))
        assert deleted["code"] == 200 and not deleted["cluster"]["applied"]
        assert (await record_of(db, UID)).participants == [b.host_id]
        assert local.claim(bridge)["state"] == "left"  # still fenced

        b.reachable = True
        fleet.log.clear()
        assert await networks.remove(db, UID)
        assert [(h, release) for h, _a, release in fleet.log] == [
            (b.host_id, True), (local.host_id, True)
        ]
        assert local.claim(bridge) is None and b.claim(bridge) is None
        assert bridge not in b.kernel.links and await record_of(db, UID) is None

    run(fleet.env, scenario)


def test_last_remote_host_gone_returns_the_network_to_standalone(fleet):
    write_lab(fleet.env, [node(1)])

    async def scenario(db):
        local, b = await cluster(fleet, db, "b")
        created = await api_create(db, network_type="nat_cloud", config=NAT)
        bridge = created["network"]["runtime"]["bridge_name"]
        await reserve(db, b.host_id, UID)
        lab = stored(fleet.env)
        record = await networks.converge(db, UID, set(), lab=lab, network_id=1)
        assert record.service_host_id == local.host_id and local.claim(bridge)
        placement = await db.get(ClusterPlacement, (LAB_ID, 1))
        placement.state, placement.networks = "stopped", []
        await db.commit()
        await networks.converge(db, UID, set(), lab=lab, network_id=1)
        assert (await record_of(db, UID)).participants == [local.host_id]

        del cluster_registry.hosts[b.host_id]  # removed once nothing depended on it
        assert await networks.converge(db, UID, set(), lab=lab, network_id=1) is None
        assert await record_of(db, UID) is None
        assert local.claim(bridge) is None and local.serves(bridge)

    run(fleet.env, scenario)


def test_membership_is_read_fresh_under_the_lock(fleet):
    write_lab(fleet.env, [])

    async def scenario(db):
        local, b, c = await cluster(fleet, db, "b", "c")
        await api_create(db, config={**DHCP, "service_host_id": b.host_id})
        cached = await db.get(ClusterNetworkRecord, UID)
        assert cached.participants == [b.host_id]
        async with fleet.env.sessions() as other:
            await reserve(other, c.host_id, UID)
            await networks.converge(other, UID, set(), lab=stored(fleet.env), network_id=1)
            await networks.converge(other, UID, set(), lab=stored(fleet.env), network_id=1)
        # A caller with an old guest list and a cached record drops nobody.
        stale_lab = stored(fleet.env)
        stale_lab["networks"]["1"]["config"]["dhcp"] = False
        record = await networks.converge(db, UID, set(), lab=stale_lab, network_id=1)
        assert record.participants == sorted([b.host_id, c.host_id])
        # The saved settings win over the caller's snapshot.
        assert b.serves(record.bridge)
        assert not [x for x in c.network_calls if x[0] == "remove"]

    run(fleet.env, scenario)


def test_shared_joiner_uses_the_owner_and_detaching_keeps_it(fleet, monkeypatch):
    write_lab(fleet.env, [])
    other = write_lab(fleet.env, [node(5)], path="other.json")
    other["id"] = OTHER_LAB
    (fleet.env.settings.LABS_DIR / "other.json").write_text(json.dumps(other))
    running: set = set()
    monkeypatch.setattr(
        NodeRuntimeService, "is_node_running", lambda self, lab, node_id: (lab, node_id) in running
    )

    async def scenario(db):
        local, b = await cluster(fleet, db, "b")
        created = await api_create(db, config={**DHCP, "service_host_id": b.host_id})
        bridge = created["network"]["runtime"]["bridge_name"]
        network_service._set_sharing_locked("demo.json", 1, True)
        refused = await api_create(db, "join", config={
            "shared_network_id": f"shared-net:{LAB_ID}:1", "service_host_id": local.host_id}, path="other.json")
        assert refused["code"] == 422, refused
        joined = await api_create(
            db, "join", config={"shared_network_id": f"shared-net:{LAB_ID}:1"}, path="other.json")
        assert joined["code"] == 201, joined
        assert joined["network"]["config"]["service_host_id"] == b.host_id
        assert joined["cluster"]["network_uid"] == UID
        assert bridge not in local.kernel.links

        # A running node of the joining lab keeps the controller's host in.
        lab = stored(fleet.env, "other.json")
        lab["links"] = [{"id": "l", "from": {"node_id": 5, "interface_index": 0},
                         "to": {"network_id": 1}}]
        (fleet.env.settings.LABS_DIR / "other.json").write_text(json.dumps(lab))
        running.add((OTHER_LAB, 5))
        record = await networks.converge(db, UID, set(), lab=stored(fleet.env), network_id=1)
        assert record.participants == sorted([local.host_id, b.host_id])
        assert not local.serves(bridge) and b.serves(bridge)

        running.clear()
        lab["links"] = []
        (fleet.env.settings.LABS_DIR / "other.json").write_text(json.dumps(lab))
        detached = body(await networks_router.delete_network(
            "other.json", 1, current_user=ADMIN, db=db))
        assert detached["code"] == 200, detached
        record = await record_of(db, UID)
        assert not record.deleting and record.participants == [b.host_id]
        assert b.serves(bridge)

    run(fleet.env, scenario)


@pytest.mark.parametrize("state", ["stopped", "running"], ids=["stale-placement", "adopted"])
def test_linked_running_guests_keep_their_host_in(fleet, monkeypatch, state):
    """A placement's network list can be empty or inactive while a guest runs."""
    lab = _linked_lab(fleet.env, {})
    monkeypatch.setattr(NodeRuntimeService, "is_node_running", lambda self, *key: True)

    async def scenario(db):
        local, b, c = await cluster(fleet, db, "b", "c")
        host = local if state == "stopped" else c
        cluster_registry.put({
            "lab_id": LAB_ID, "node_id": 1, "host_id": host.host_id, "data_host_id": host.host_id,
            "state": state, "networks": [], "revision": 1,
        }, dirty=False)
        record = await networks.converge(db, UID, {b.host_id}, lab=lab, network_id=1)
        assert record.participants == sorted([b.host_id, host.host_id])

    run(fleet.env, scenario)


def test_delete_before_cluster_state_loads_cleans_this_host(fleet):
    write_lab(fleet.env, [])

    async def scenario(db):
        from app.services.cluster.service import cluster_service

        await cluster_service.ensure_local_host(db)
        local = fleet.hosts[cluster_registry.local_id]
        created = await api_create(db, network_type="nat_cloud", config={
            **NAT, "service_host_id": local.host_id})
        bridge = created["network"]["runtime"]["bridge_name"]
        assert local.serves(bridge)
        cluster_registry.reset()
        network_service._delete_network_locked("demo.json", 1)
        assert not local.serves(bridge) and bridge not in local.kernel.links

    run(fleet.env, scenario)


def test_an_owner_that_is_not_enrolled_can_be_replaced(fleet):
    lab = _linked_lab(fleet.env, {**DHCP, "dhcp_server": "10.98.0.254",
                                  "dhcp_start": "10.98.0.128", "dhcp_end": "10.98.0.253",
                                  "service_host_id": "from-another-cluster"})
    assert lab

    async def scenario(db):
        local, _b = await cluster(fleet, db, "b")
        payload, _event = network_service._patch_network_locked(
            "demo.json", 1, {"config": {"service_host_id": local.host_id}})
        assert payload["config"]["service_host_id"] == local.host_id

    run(fleet.env, scenario)


def _linked_lab(env, config):
    return write_lab(
        env, [node(1)],
        networks={"1": {"id": 1, "name": "lan", "type": "linux_bridge", "config": config,
                        "runtime": {"bridge_name": "noveabcdn1"}}},
        links=[{"id": "l", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 1}}],
    )


@pytest.mark.parametrize(
    ("underlay", "reason"),
    [({"eth0": 600}, "mtu_failure"), ({}, "network_unavailable")],
    ids=["tiny-mtu", "unknown-underlay"],
)
def test_controller_side_failures_are_structured(fleet, underlay, reason):
    lab = _linked_lab(fleet.env, {})

    async def scenario(db):
        _local, b = await cluster(fleet, db, "b")
        cluster_registry.hosts[b.host_id]["report"]["underlay_mtu"] = underlay
        with pytest.raises(ClusterError) as caught:
            await networks.ensure_for_node(db, lab, 1, b.host_id, lambda *a: set())
        assert caught.value.reason == reason, caught.value.message
        assert await record_of(db, UID) is None

    run(fleet.env, scenario)


def test_rejected_intent_leaves_no_record(fleet):
    lab = _linked_lab(fleet.env, {"dhcp": True})  # DHCP without a subnet

    async def scenario(db):
        _local, b = await cluster(fleet, db, "b")
        with pytest.raises(ClusterError) as caught:
            await networks.ensure_for_node(db, lab, 1, b.host_id, lambda *a: set())
        assert caught.value.reason == "invalid_intent"
        assert await record_of(db, UID) is None and not b.network_calls

    run(fleet.env, scenario)


def test_underlay_mtu_fault_blocks_the_start(fleet):
    lab = _linked_lab(fleet.env, {})

    async def scenario(db):
        local, b = await cluster(fleet, db, "b")
        await reserve(db, local.host_id, UID, node_id=2)
        prepared, attached = await networks.ensure_for_node(
            db, lab, 1, b.host_id, lambda *a: set())
        assert attached == [UID]
        assert b.claim(prepared["networks"]["1"]["runtime"]["bridge_name"])["mtu"] == 1446
        b.kernel.links["eth0"]["mtu"] = 1400
        with pytest.raises(ClusterError) as caught:
            await networks.ensure_for_node(db, lab, 1, b.host_id, lambda *a: set())
        assert caught.value.reason == "mtu_failure", caught.value.message

    run(fleet.env, scenario)


@pytest.mark.parametrize(
    ("model", "claim", "expected"),
    [("virtio-net-pci", 1446, 1446), ("e1000", 1446, None), ("virtio-net-pci", None, None)],
)
def test_qemu_boot_nics_advertise_the_cluster_mtu(monkeypatch, model, claim, expected):
    monkeypatch.setattr(host_net, "cluster_guest_mtu", lambda bridge: claim)
    command = NodeRuntimeService()._build_qemu_base_cmd(
        node={"id": 1, "name": "n", "type": "qemu", "ethernet": 2, "interfaces": [],
              "firstmac": "52:54:00:00:00:00"},
        extras={"qemu_nic": model}, lab_id=LAB_ID, qemu_binary="qemu", console_port=5900,
        overlay_path="/o", qmp_path="/q", tap_names={0: "t0", 1: "t1"},
        attachment_by_index={0: {"interface_index": 0, "bridge_name": "noveabcdn1"}},
    )
    devices = {arg.split("netdev=")[1].split(",")[0]: arg for arg in command if "netdev=net" in arg}
    assert ("host_mtu=" in devices["net0"]) == (expected is not None)
    if expected:
        assert f",host_mtu={expected}" in devices["net0"]
    assert "host_mtu" not in devices["net1"]  # not on a network at boot


# -- imported service hosts and unapplied networks ----------------------------

FOREIGN = "from-another-cluster"


async def standalone(fleet, db, *, clustered_before):
    """This host alone, with or without a local host record."""
    from app.services.cluster.service import cluster_service

    if clustered_before:
        await cluster_service.ensure_local_host(db)
        return fleet.hosts[cluster_registry.local_id]
    host = SimHost(fleet, "standalone")
    fleet.add(host)
    host.kernel.addresses["eth0"] = ["192.0.2.1/24"]
    fleet.activate(host)
    await cluster_service.load(db)
    assert cluster_registry.local_id is None
    return host


@pytest.mark.parametrize("clustered_before", [False, True], ids=["fresh", "former-cluster"])
@pytest.mark.parametrize(
    ("network_type", "config"), [("nat_cloud", NAT), ("linux_bridge", DHCP)], ids=["nat", "dhcp"]
)
def test_standalone_import_rebinds_a_foreign_service_host(
    fleet, clustered_before, network_type, config,
):
    async def scenario(db):
        local = await standalone(fleet, db, clustered_before=clustered_before)
        write_lab(fleet.env, [])
        created = await api_create(db, network_type=network_type, config=config)
        assert created["code"] == 201, created
        bridge = created["network"]["runtime"]["bridge_name"]
        # The same lab, as exported by another installation.
        lab = stored(fleet.env)
        lab["networks"]["1"]["config"]["service_host_id"] = FOREIGN
        (fleet.env.settings.LABS_DIR / "demo.json").write_text(json.dumps(lab))
        local.reboot()

        summary = network_service.ensure_lab_bridges("demo.json")
        assert bridge in summary["ensured"] + summary["created"], summary
        assert local.serves(bridge), summary
        assert "service_host_id" not in stored(fleet.env)["networks"]["1"]["config"]
        # The check a node start makes on its attachment bridges.
        NodeRuntimeService()._ensure_attachment_bridges(
            stored(fleet.env), [{"bridge_name": bridge, "network_id": 1}]
        )

    run(fleet.env, scenario)


@pytest.mark.parametrize("requested", [None, FOREIGN], ids=["omitted", "resubmitted"])
def test_standalone_edit_drops_a_foreign_service_host(fleet, requested):
    async def scenario(db):
        await standalone(fleet, db, clustered_before=False)
        _linked_lab(fleet.env, {**DHCP, "service_host_id": FOREIGN})
        config = {"dhcp": False, **({"service_host_id": requested} if requested else {})}
        edited = await api_patch(db, 1, config)
        assert edited["code"] == 200, edited
        assert "service_host_id" not in stored(fleet.env)["networks"]["1"]["config"]

    run(fleet.env, scenario)


def test_standalone_refuses_an_explicit_unenrolled_service_host(fleet):
    async def scenario(db):
        await standalone(fleet, db, clustered_before=False)
        write_lab(fleet.env, [])
        refused = await api_create(db, config={**DHCP, "service_host_id": FOREIGN})
        assert (refused["code"], refused["field"]) == (422, "config.service_host_id"), refused
        assert stored(fleet.env)["networks"] == {}

    run(fleet.env, scenario)


def test_standalone_keeps_its_own_binding(fleet):
    async def scenario(db):
        local = await standalone(fleet, db, clustered_before=True)
        write_lab(fleet.env, [])
        await api_create(db, config={**DHCP, "service_host_id": local.host_id})
        network_service.ensure_lab_bridges("demo.json")
        config = stored(fleet.env)["networks"]["1"]["config"]
        assert config["service_host_id"] == local.host_id

    run(fleet.env, scenario)


def test_foreign_binding_is_untouched_before_cluster_state_loads(fleet):
    _linked_lab(fleet.env, {**DHCP, "service_host_id": FOREIGN})
    network = stored(fleet.env)["networks"]["1"]
    assert not cluster_registry.loaded
    assert remote_service_owner(network)


def test_unresolved_service_host_in_a_cluster_is_refused_and_kept(fleet):
    lab = _linked_lab(fleet.env, {**DHCP, "service_host_id": FOREIGN})

    async def scenario(db):
        local, b = await cluster(fleet, db, "b")
        fleet.log.clear()
        network_service.ensure_lab_bridges("demo.json")
        with pytest.raises(ClusterError) as caught:
            await networks.ensure_for_node(db, lab, 1, b.host_id, lambda *_: set())
        assert caught.value.reason == "service_host_unreachable"
        assert "Choose a service host" in caught.value.message
        assert await record_of(db, UID) is None and fleet.log == []
        assert not local.kernel.servers and not b.kernel.servers
        assert stored(fleet.env)["networks"]["1"]["config"]["service_host_id"] == FOREIGN

    run(fleet.env, scenario)


def test_a_failed_first_apply_is_retried_without_guests(fleet, monkeypatch):
    write_lab(fleet.env, [])
    preflight = networks.preflight_service_host

    async def scenario(db):
        from app.services.cluster.service import cluster_service

        _local, b = await cluster(fleet, db, "b")
        host = cluster_registry.hosts[b.host_id]
        mtu = host["report"]["underlay_mtu"]

        async def then_lose_the_report(*args):
            # The host stops reporting its MTU between preflight and apply.
            await preflight(*args)
            host["report"].pop("underlay_mtu")

        monkeypatch.setattr(networks, "preflight_service_host", then_lose_the_report)
        created = await api_create(db, config={**DHCP, "service_host_id": b.host_id})
        assert created["code"] == 201 and not created["cluster"]["applied"], created
        assert await record_of(db, UID) is None
        await cluster_service.converge_networks(db)  # still failing: no residue
        assert await record_of(db, UID) is None
        host["report"]["underlay_mtu"] = mtu
        await cluster_service.converge_networks(db)
        record = await record_of(db, UID)
        assert record.participants == [b.host_id]
        assert b.serves(created["network"]["runtime"]["bridge_name"])

    run(fleet.env, scenario)


def test_a_retry_never_revives_a_lab_deleted_after_the_scan(fleet, monkeypatch):
    _linked_lab(fleet.env, {**DHCP})
    scan = networks.unapplied_remote_networks

    async def scenario(db):
        from app.services.cluster.service import cluster_service

        _local, b = await cluster(fleet, db, "b")
        lab = stored(fleet.env)
        lab["networks"]["1"]["config"]["service_host_id"] = b.host_id
        path = fleet.env.settings.LABS_DIR / "demo.json"
        path.write_text(json.dumps(lab))

        async def then_delete(recorded):
            found = await scan(recorded)
            assert [uid for uid, *_ in found] == [UID]
            path.unlink()
            return found

        monkeypatch.setattr(networks, "unapplied_remote_networks", then_delete)
        fleet.log.clear()
        await cluster_service.converge_networks(db)
        assert await record_of(db, UID) is None and fleet.log == []

    run(fleet.env, scenario)


def test_a_failed_convergence_withdraws_an_earlier_ready(fleet):
    write_lab(fleet.env, [])

    async def scenario(db):
        from app.routers import capture
        from app.services.cluster.service import cluster_service

        _local, b = await cluster(fleet, db, "b")
        await api_create(db, config={**DHCP, "service_host_id": b.host_id})
        assert (await record_of(db, UID)).observed[b.host_id]["ready"]
        mtu = cluster_registry.hosts[b.host_id]["report"].pop("underlay_mtu")

        async def health():
            response = await capture.network_runtime("demo.json", current_user=ADMIN, db=db)
            return body(response)["data"]["networks"][0]["hosts"][b.host_id]["health"]

        await cluster_service.converge_networks(db)
        assert not (await record_of(db, UID)).observed[b.host_id]["ready"]
        assert await health() == "unknown"
        cluster_registry.hosts[b.host_id]["report"]["underlay_mtu"] = mtu
        await cluster_service.converge_networks(db)
        assert await health() == "ready"

    run(fleet.env, scenario)
