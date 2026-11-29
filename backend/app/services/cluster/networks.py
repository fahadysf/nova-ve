# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Persistent identity and convergence of cross-host networks (#436).

Host-level work lives in ``app.services.cluster_network`` and runs on each
agent. This module decides who participates, keeps each network's VNI and
bridge name stable, and releases them only after every participant confirms
removal.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import socket
import time
import uuid
from typing import Any, Iterable

import psutil
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.cluster import ClusterNetworkRecord, ClusterNetworkRevision
from app.services import host_net
from app.services.cluster.agent_core import cluster_network_module
from app.services.cluster.protocol import ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.lab_paths import find_runtime_lab_path
from app.services.lab_service import LabService
from app.services.network_service import NAT_CLOUD_TYPE
from app.services.shared_network_service import bridge_identity

_logger = logging.getLogger("nova-ve.cluster.networks")

_guard: asyncio.Lock | None = None
_guard_loop = None


def _lock() -> asyncio.Lock:
    global _guard, _guard_loop
    loop = asyncio.get_running_loop()
    if _guard_loop is not loop:
        _guard, _guard_loop = asyncio.Lock(), loop
    return _guard


async def _stamp(db: AsyncSession, wire: dict[str, Any], state: str) -> dict[str, Any]:
    """Give ``wire`` the durable revision of its desired state, and commit it.

    The revision rises whenever membership, settings or existence change, and
    is on disk before any host sees it. Observed runtime does not count.
    """
    desired = {k: v for k, v in wire.items() if k not in ("revision", "operation_id")}
    if desired.get("service"):
        desired["service"] = {k: v for k, v in desired["service"].items() if k != "runtime"}
    digest = hashlib.sha256(
        json.dumps([state, desired], sort_keys=True, default=list).encode()
    ).hexdigest()
    counter = await db.get(ClusterNetworkRevision, wire["network_uid"])
    if counter is None:
        counter = ClusterNetworkRevision(
            network_uid=wire["network_uid"], revision=0, digest="", hosts=[]
        )
        db.add(counter)
    if counter.digest != digest:
        counter.revision += 1
        counter.digest = digest
    counter.hosts = sorted(set(counter.hosts or []) | {h["host_id"] for h in wire["hosts"]})
    await db.commit()
    return {**wire, "revision": counter.revision, "operation_id": str(uuid.uuid4())}


def node_network_ids(lab: dict[str, Any], node_id: int) -> set[int]:
    """Networks a node's interfaces are linked to."""
    found: set[int] = set()
    node = (lab.get("nodes") or {}).get(str(node_id)) or {}
    for interface in node.get("interfaces") or []:
        if isinstance(interface, dict) and interface.get("network_id"):
            found.add(int(interface["network_id"]))
    for link in lab.get("links") or []:
        ends = [link.get("from") or {}, link.get("to") or {}]
        if any("node_id" in end and int(end["node_id"]) == int(node_id) for end in ends):
            found.update(int(end["network_id"]) for end in ends if end.get("network_id"))
    return {item for item in found if str(item) in (lab.get("networks") or {})}


def host_bound(network: dict[str, Any]) -> bool:
    """Attached to one host's physical networking."""
    kind = str(network.get("type") or "linux_bridge")
    return kind == "bridge_cloud" or kind.startswith("pnet")


def support() -> list[dict[str, Any]]:
    """Which network types can span hosts, for editors to explain."""
    spanning = {"scope": "cross_host", "runtimes": ["qemu", "docker", "iol", "dynamips"]}
    bound = {"scope": "controller_host", "runtimes": ["qemu", "docker", "iol", "dynamips"]}
    return [
        {"type": "linux_bridge", "managed_dhcp": True, **spanning},
        {"type": NAT_CLOUD_TYPE, "managed_dhcp": True, **spanning},
        {"type": "bridge_cloud", "managed_dhcp": False, **bound},
        {"type": "pnet", "managed_dhcp": False, **bound},
    ]


def managed_kind(network: dict[str, Any]) -> str | None:
    if str(network.get("type") or "") == NAT_CLOUD_TYPE:
        return "nat_cloud"
    if (network.get("config") or {}).get("dhcp") is True:
        return "isolated_dhcp"
    return None


def network_uid(lab_id: str, network_id: int, network: dict[str, Any]) -> tuple[str, str, int]:
    owner_lab, owner_network = bridge_identity(lab_id, network_id, network)
    return f"{owner_lab}.{owner_network}", owner_lab, owner_network


def _local_address(peer: str) -> str:
    configured = get_settings().CLUSTER_ADVERTISE_ADDRESS.strip()
    if configured:
        return configured
    # IPv4 underlay: the source address of the route towards a peer.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((peer, 4789))
        return probe.getsockname()[0]


def _interface_of(address: str) -> str:
    for name, entries in psutil.net_if_addrs().items():
        if any(entry.address == address for entry in entries):
            return name
    return ""


def _underlay(host_ids: Iterable[str]) -> list[dict[str, Any]]:
    """Address, interface and MTU of each participant."""
    result = []
    remotes = [h for h in cluster_registry.hosts.values() if not h["is_local"]]
    for host_id in host_ids:
        host = cluster_registry.hosts.get(host_id)
        if host is None:
            raise ClusterError("network_unavailable", "A participating host is no longer enrolled.")
        try:
            if host["is_local"]:
                address = _local_address(socket.gethostbyname(remotes[0]["address"])) if remotes else "127.0.0.1"
                interface = _interface_of(address)
            else:
                address = socket.gethostbyname(host["address"])
                interface = host.get("underlay_interface") or ""
        except OSError as exc:
            raise ClusterError(
                "network_unavailable", f"No IPv4 underlay address for host {host['name']}."
            ) from exc
        mtu = ((host.get("report") or {}).get("underlay_mtu") or {}).get(interface)
        if not interface or not mtu:
            raise ClusterError(
                "network_unavailable",
                f"The underlay interface of host {host['name']} is unknown.",
            )
        result.append({"host_id": host_id, "address": address, "interface": interface, "mtu": int(mtu)})
    return result


async def _owner_record(lab: dict[str, Any], network_id: int, owner_lab: str, owner_network: int) -> dict:
    network = (lab.get("networks") or {}).get(str(network_id)) or {}
    if owner_lab == str(lab.get("id")):
        return network
    path = await find_runtime_lab_path(get_settings().LABS_DIR, owner_lab)
    if not path:
        raise ClusterError("network_unavailable", "The lab that owns a shared network was not found.")
    data = await asyncio.to_thread(LabService.read_lab_json_static, path)
    return (data.get("networks") or {}).get(str(owner_network)) or network


def _service_config(source: dict[str, Any]) -> dict[str, Any]:
    """The owner's settings, without the sharing markers of this lab file."""
    return {
        key: value for key, value in (source.get("config") or {}).items()
        if key not in ("shared_network_id", "shared_reference", "shared_cloud_id")
    }


def _bridge_for(network: dict[str, Any], owner_lab: str, owner_network: int) -> str:
    return (network.get("runtime") or {}).get("bridge_name") or host_net.bridge_name(owner_lab, owner_network)


async def converge(
    db: AsyncSession, uid: str, guests: set[str], *,
    lab: dict[str, Any] | None = None, network_id: int | None = None,
) -> ClusterNetworkRecord | None:
    """Bring one network's participants to the wanted set.

    ``lab``/``network_id`` identify a lab referencing the network: required to
    create the record, and used to pick up edited service settings. Returns the
    record with fresh observations, or ``None`` when the network stays local.
    """
    local = cluster_registry.local_id
    async with _lock():
        record = await db.get(ClusterNetworkRecord, uid)
        if record is not None and record.deleting:
            return record
        if record is None:
            if lab is None or network_id is None:
                return None
            _uid, owner_lab, owner_network = network_uid(str(lab["id"]), network_id, lab["networks"][str(network_id)])
            source = await _owner_record(lab, network_id, owner_lab, owner_network)
            kind = managed_kind(source)
            # A managed network's service stays on the host that created it.
            service_host = local if kind else None
            wanted = guests | ({service_host} if service_host else set())
            # Standalone paths keep owning networks that never leave this host.
            if not wanted - {local}:
                return None
            module = cluster_network_module()
            underlay = _underlay(sorted(wanted))
            used = (await db.execute(select(ClusterNetworkRecord.vni))).scalars().all()
            record = ClusterNetworkRecord(
                network_uid=uid, lab_id=owner_lab, network_id=owner_network,
                bridge=_bridge_for(source, owner_lab, owner_network),
                vni=module.allocate_vni(uid, used),
                mtu=module.effective_mtu(
                    [item["mtu"] for item in underlay], get_settings().CLUSTER_NETWORK_MTU
                ),
                service_host_id=service_host,
                intent={}, service_runtime=dict(source.get("runtime") or {}) if kind else {},
                participants=[], observed={}, deleting=False, updated_at=int(time.time()),
            )
            record.intent = {"service": {"kind": kind, "config": _service_config(source)} if kind else None}
            db.add(record)
            # The identity is durable before any host learns it.
            await db.commit()

        elif lab is not None and network_id is not None:
            _uid, owner_lab, owner_network = network_uid(
                str(lab["id"]), network_id, lab["networks"][str(network_id)]
            )
            source = await _owner_record(lab, network_id, owner_lab, owner_network)
            previous = (record.intent or {}).get("service")
            # A service stays described after it is switched off; that is how
            # the owning host learns to tear it down.
            kind = managed_kind(source) or (previous or {}).get("kind")
            if kind:
                record.service_host_id = record.service_host_id or local
                record.intent = {
                    **(record.intent or {}),
                    "service": {"kind": kind, "config": _service_config(source)},
                }

        wanted = set(guests) | ({record.service_host_id} if record.service_host_id else set())
        if not wanted:
            wanted = {local}
        module = cluster_network_module()
        underlay = _underlay(sorted(wanted))
        service = (record.intent or {}).get("service")
        intent = module.NetworkIntent(
            network_uid=uid, lab_id=record.lab_id, network_id=record.network_id,
            bridge=record.bridge, vni=record.vni, mtu=record.mtu, revision=1,
            hosts=tuple(
                module.OverlayHost(item["host_id"], item["address"], item["interface"])
                for item in underlay
            ),
            service_host_id=record.service_host_id,
            service=module.ManagedService(
                kind=service["kind"], config=service["config"], runtime=dict(record.service_runtime or {})
            ) if service else None,
        ).to_dict()
        leaving = set(record.participants or []) - wanted
        # Record newcomers before touching them so cleanup can never miss one.
        record.participants = sorted(set(record.participants or []) | wanted)
        intent = await _stamp(db, intent, "active")
        record.intent = {"service": service, "wire": intent}
        await db.commit()

        async def call(host_id: str, action: str) -> tuple[str, dict[str, Any]]:
            try:
                agent = cluster_registry.agent(host_id)
                return host_id, await asyncio.to_thread(agent.network, action, intent)
            except ClusterError as exc:
                return host_id, {"ready": False, "removed": False, "reason": exc.reason, "error": exc.message}

        results = await asyncio.gather(
            *(call(h, "reconcile") for h in sorted(wanted)),
            *(call(h, "remove") for h in sorted(leaving)),
        )
        observed = dict(record.observed or {})
        participants = set(record.participants)
        for host_id, observation in results:
            if host_id in leaving:
                if observation.get("removed"):
                    participants.discard(host_id)
                    observed.pop(host_id, None)
                else:
                    observed[host_id] = {**observation, "leaving": True}
                continue
            observed[host_id] = {**observation, "observed_at": time.time()}
            service_view = observation.get("service") or {}
            if service_view.get("role") == "owner" and service_view.get("runtime"):
                record.service_runtime = service_view["runtime"]
        record.observed = observed
        record.participants = sorted(participants)
        record.updated_at = int(time.time())
        await db.commit()
        return record


async def remove(db: AsyncSession, uid: str) -> bool:
    """Delete a network's host state everywhere, then release its VNI.

    Every host that may hold state, and every enrolled host that ever took
    part, must confirm. An unreachable or unresolved host keeps the identity
    reserved.
    """
    async with _lock():
        record = await db.get(ClusterNetworkRecord, uid)
        if record is None:
            return True
        record.deleting = True
        await db.commit()
        wire = (record.intent or {}).get("wire")
        counter = await db.get(ClusterNetworkRevision, uid)
        former = set(counter.hosts or []) if counter else set()
        targets = set(record.participants or []) | (former & set(cluster_registry.hosts))
        if wire is not None:
            wire = await _stamp(db, wire, "removed")
        remaining = []
        for host_id in sorted(targets):
            if wire is None:
                # Nothing to prove removal with: keep the identity reserved.
                remaining.append(host_id)
                continue
            try:
                agent = cluster_registry.agent(host_id)
                result = await asyncio.to_thread(agent.network, "remove", wire, release=True)
                if not result.get("removed"):
                    remaining.append(host_id)
            except ClusterError as exc:
                _logger.info("network %s cleanup pending on %s: %s", uid, host_id, exc.message)
                remaining.append(host_id)
        if remaining:
            record.participants = remaining
            record.updated_at = int(time.time())
        else:
            if counter is not None:
                counter.hosts = []
            await db.delete(record)
        await db.commit()
        return not remaining


async def ensure_for_node(
    db: AsyncSession, lab: dict[str, Any], node_id: int, host_id: str,
    guests_for,
) -> tuple[dict[str, Any], list[str]]:
    """Prepare every network a node needs on ``host_id`` before it starts.

    Returns lab data carrying the cluster-wide bridge names, and the network
    identities the node is attached to.
    """
    prepared = copy.deepcopy(lab)
    attached: list[str] = []
    for network_id in sorted(node_network_ids(lab, node_id)):
        network = lab["networks"][str(network_id)]
        if host_bound(network):
            if host_id != cluster_registry.local_id:
                raise ClusterError(
                    "network_unavailable",
                    f"Network {network.get('name')} is bound to the controller's physical "
                    f"networking and cannot reach {cluster_registry.host_name(host_id)}.",
                )
            continue
        uid = network_uid(str(lab["id"]), network_id, network)[0]
        attached.append(uid)
        guests = guests_for(uid, lab, network_id) | {host_id}
        record = await converge(db, uid, guests, lab=lab, network_id=network_id)
        if record is None:
            continue
        observation = (record.observed or {}).get(host_id) or {}
        name = cluster_registry.host_name(host_id)
        if observation.get("reason") or observation.get("error"):
            raise ClusterError(
                observation.get("reason") or "network_unavailable",
                f"Network {network.get('name')}: {name}: {observation.get('error')}",
            )
        # Readiness is bidirectional: a failure seen by any peer counts.
        peers = list(observation.get("peers") or [])
        for other_id, other in (record.observed or {}).items():
            if other_id != host_id:
                peers += [p for p in other.get("peers") or [] if p.get("host_id") == host_id]
        if any(peer.get("state") == "mtu_failure" for peer in peers):
            raise ClusterError(
                "mtu_failure",
                f"Network {network.get('name')}: the underlay between {name} and a peer cannot "
                f"carry the required MTU.",
            )
        if (observation.get("overlay") or {}).get("state") not in ("ready", "sandbox"):
            issues = "; ".join((observation.get("overlay") or {}).get("issues") or []) or "not ready"
            raise ClusterError(
                "network_unavailable", f"Network {network.get('name')} on {name}: {issues}"
            )
        runtime = prepared["networks"][str(network_id)].setdefault("runtime", {})
        runtime["bridge_name"] = record.bridge
    return prepared, attached
