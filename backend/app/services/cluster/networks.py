# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Persistent identity and convergence of cross-host networks (#436).

Host-level work lives in ``app.services.cluster_network`` and runs on each
agent. This module decides who participates, keeps each network's VNI and
bridge name stable, and releases them only after every participant confirms
removal.

Ordering that keeps one DHCP/NAT owner per network: a controller host that
does not participate is fenced before any other host is asked to serve, and on
removal it is released only after every other host confirmed.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import logging
import socket
import time
import uuid
from typing import Any, Callable, Iterable, Iterator

import psutil
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.cluster import ClusterNetworkRecord, ClusterNetworkRevision, ClusterPlacement
from app.services import host_net
from app.services.cluster.agent_core import cluster_network_module
from app.services.cluster.protocol import ACTIVE_STATES, ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.lab_paths import find_runtime_lab_path, runtime_lab_paths
from app.services.lab_service import LabService
from app.services.network_service import (
    NAT_CLOUD_TYPE,
    NetworkService,
    declared_service_host,
    managed_kind,
)
from app.services.node_runtime_service import NodeRuntimeService
from app.services.shared_network_service import bridge_identity, members_of

_logger = logging.getLogger("nova-ve.cluster.networks")

# Observation passes after a reconcile: the first one's probes are what the
# peers count, so inbound proof can lag by one pass.
_OBSERVE_PASSES = 2

_locks: dict[str, asyncio.Lock] = {}
_locks_loop = None


def _lock(name: str) -> asyncio.Lock:
    """One lock per network identity (and ``""`` for VNI allocation)."""
    global _locks, _locks_loop
    loop = asyncio.get_running_loop()
    if _locks_loop is not loop:
        _locks, _locks_loop = {}, loop
    return _locks.setdefault(name, asyncio.Lock())


@contextlib.contextmanager
def _structured(module: Any) -> Iterator[None]:
    """Turn host-module and input failures into controller refusals."""
    try:
        yield
    except ClusterError:
        raise
    except module.ClusterNetworkError as exc:
        reason = "mtu_failure" if exc.reason == "mtu_too_large" else exc.reason
        raise ClusterError(reason, exc.message) from exc
    except (host_net.HostNetError, OSError, ValueError, TypeError, KeyError) as exc:
        raise ClusterError("network_unavailable", f"The network cannot be prepared: {exc}") from exc


async def _load(db: AsyncSession, model: Any, uid: str) -> Any:
    """The committed row, never a copy this session cached earlier."""
    row = (await db.execute(
        select(model).where(model.network_uid == uid).execution_options(populate_existing=True)
    )).scalars().first()
    if row is None:
        # Deleted by another session: forget the cached object before re-adding.
        cached = await db.get(model, uid)
        expunge = getattr(db, "expunge", None)
        if cached is not None and expunge is not None:
            expunge(cached)
    return row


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
    counter = await _load(db, ClusterNetworkRevision, wire["network_uid"])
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
                if not remotes and not get_settings().CLUSTER_ADVERTISE_ADDRESS.strip():
                    raise ClusterError(
                        "network_unavailable", "No second compute host is enrolled to span to."
                    )
                address = _local_address(
                    socket.gethostbyname(remotes[0]["address"]) if remotes else ""
                )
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


async def _read_lab(path: str) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(LabService.read_lab_json_static, path)
    except (OSError, ValueError) as exc:
        raise ClusterError("network_unavailable", f"A lab using the network is unreadable: {exc}") from exc


async def _owner_record(
    lab: dict[str, Any] | None, owner_lab: str, owner_network: int,
) -> dict[str, Any] | None:
    """The owner's current record, read from disk; ``None`` once it is deleted.

    ``lab`` stands in only when its own file cannot be located: a caller's
    snapshot must not undo an edit saved after it was read.
    """
    path = await find_runtime_lab_path(get_settings().LABS_DIR, owner_lab)
    if path:
        data = await _read_lab(path)
    elif lab is not None and str(lab.get("id")) == owner_lab:
        data = lab
    else:
        raise ClusterError("network_unavailable", "The lab that owns a shared network was not found.")
    return (data.get("networks") or {}).get(str(owner_network))


def _service_config(source: dict[str, Any]) -> dict[str, Any]:
    """The owner's settings, without the sharing markers of this lab file."""
    return {
        key: value for key, value in (source.get("config") or {}).items()
        if key not in ("shared_network_id", "shared_reference", "shared_cloud_id", "service_host_id")
    }


def _bridge_for(network: dict[str, Any], owner_lab: str, owner_network: int) -> str:
    return (network.get("runtime") or {}).get("bridge_name") or host_net.bridge_name(owner_lab, owner_network)


def _linked_guest_hosts(lab_ids: list[tuple[str, int]], paths: dict[str, str]) -> set[str]:
    """Hosts running a node that the lab files link to the network.

    This covers what a placement's network list can miss: nodes started
    without placement, running here behind a stopped placement, or adopted
    from a host's inventory.
    """
    runtime = NodeRuntimeService()
    found: set[str] = set()
    for lab_id, network_id in lab_ids:
        try:
            data = LabService.read_lab_json_static(paths[lab_id])
        except (KeyError, OSError, ValueError):
            continue
        for node_id in data.get("nodes") or {}:
            if network_id not in node_network_ids(data, int(node_id)):
                continue
            entry = cluster_registry.get(lab_id, int(node_id))
            if entry and entry["state"] in ACTIVE_STATES:
                found.add(entry["host_id"])
            elif cluster_registry.remote(lab_id, int(node_id)) is None and runtime.is_node_running(
                lab_id, int(node_id)
            ):
                found.add(cluster_registry.local_id)
    return found


async def _members(db: AsyncSession, uid: str, owner_lab: str, owner_network: int) -> set[str]:
    """Hosts with guests on the network now, across the owner and joining labs.

    Reservations count: the database and the registry mirror are both read, and
    either one naming a host keeps it in.
    """
    rows = (await db.execute(
        select(ClusterPlacement.host_id, ClusterPlacement.state, ClusterPlacement.networks)
    )).all()
    with cluster_registry.lock:
        rows = [*rows, *(
            (e["host_id"], e["state"], e.get("networks"))
            for e in cluster_registry.placements.values()
        )]
    found = {
        host_id for host_id, state, uids in rows
        if state in ACTIVE_STATES and uid in (uids or [])
    }
    joined = await asyncio.to_thread(members_of, f"{owner_lab}:{owner_network}")
    users = [(item.lab_id, int(item.network_id)) for item in joined]
    paths = {item.lab_id: item.lab_path for item in joined}
    path = await find_runtime_lab_path(get_settings().LABS_DIR, owner_lab)
    if path:
        users.append((owner_lab, owner_network))
        paths[owner_lab] = path
    return found | await asyncio.to_thread(_linked_guest_hosts, users, paths)


async def _call(host_id: str, action: str, intent: dict[str, Any], **kwargs: Any) -> tuple[str, dict[str, Any]]:
    try:
        agent = cluster_registry.agent(host_id)
        return host_id, await asyncio.to_thread(agent.network, action, intent, **kwargs)
    except ClusterError as exc:
        return host_id, {"ready": False, "removed": False, "reason": exc.reason, "error": exc.message}
    except Exception as exc:  # noqa: BLE001 - one host must not abort the others
        _logger.warning("network %s on %s failed", action, host_id, exc_info=True)
        return host_id, {
            "ready": False, "removed": False, "reason": "network_unavailable",
            "error": str(exc) or type(exc).__name__,
        }


def _failed(observation: dict[str, Any]) -> bool:
    return bool(observation.get("reason") or observation.get("error"))


async def converge(
    db: AsyncSession, uid: str, guests: set[str] | Callable[[], set[str]], *,
    lab: dict[str, Any] | None = None, network_id: int | None = None, saved_only: bool = False,
) -> ClusterNetworkRecord | None:
    """Bring one network's participants to the wanted set.

    ``lab``/``network_id`` identify a lab referencing the network: required to
    create the record, and used to pick up edited service settings. Membership
    is read under the network's lock; ``guests`` (a set, or a callable run
    under the lock) can only add to it. With ``saved_only`` the owner lab must
    still be on disk, so a stale ``lab`` cannot revive a deleted one. Returns
    the record with fresh observations, or ``None`` when the network stays or
    becomes local.
    """
    local = cluster_registry.local_id
    if local is None:
        raise ClusterError("host_unknown_state", "Cluster state is not loaded yet.", status=503)
    async with _lock(uid):
        record = await _load(db, ClusterNetworkRecord, uid)
        if record is not None and record.deleting:
            return record
        source = None
        if lab is not None and network_id is not None:
            referenced = (lab.get("networks") or {}).get(str(network_id))
            if referenced is None:
                raise ClusterError("network_unavailable", "The network no longer exists.")
            _uid, owner_lab, owner_network = network_uid(str(lab["id"]), network_id, referenced)
            source = await _owner_record(
                None if saved_only else lab, owner_lab, owner_network
            )
            if source is None:
                raise ClusterError("network_unavailable", "The network no longer exists in its lab.")
        elif record is None:
            return None
        else:
            owner_lab, owner_network = record.lab_id, record.network_id

        members = set(guests() if callable(guests) else guests)
        members |= await _members(db, uid, owner_lab, owner_network)
        module = cluster_network_module()

        created = record is None
        if created:
            kind = managed_kind(source)
            # A managed network's service stays on the host chosen for it.
            service_host = (declared_service_host(source) or local) if kind else None
            wanted = members | ({service_host} if service_host else set())
            # Standalone paths keep owning networks that never leave this host.
            if not wanted - {local}:
                return None
            if service_host and service_host not in cluster_registry.hosts:
                raise ClusterError(
                    "service_host_unreachable",
                    f"Network {source.get('name')}: its service host is not enrolled here. "
                    "Choose a service host in the network settings.",
                )
            async with _lock(""):
                with _structured(module):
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
                        intent={"service": {"kind": kind, "config": _service_config(source)} if kind else None},
                        service_runtime=dict(source.get("runtime") or {}) if kind else {},
                        participants=[], observed={}, deleting=False, updated_at=int(time.time()),
                    )
                db.add(record)
                # The identity is durable before any host learns it.
                await db.commit()
        elif source is not None:
            previous = (record.intent or {}).get("service")
            # A service stays described after it is switched off; that is how
            # the owning host learns to tear it down.
            kind = managed_kind(source) or (previous or {}).get("kind")
            if kind:
                # Ownership is persistent: a later setting never moves it.
                record.service_host_id = (
                    record.service_host_id or declared_service_host(source) or local
                )
                record.intent = {
                    **(record.intent or {}),
                    "service": {"kind": kind, "config": _service_config(source)},
                }

        wanted = members | ({record.service_host_id} if record.service_host_id else set())
        if wanted <= {local} and not cluster_registry.enabled:
            # No second host is left to span to: hand the bridge back.
            await db.commit()
            return None if await _remove_locked(db, uid) else await _load(db, ClusterNetworkRecord, uid)
        wanted = wanted or {local}

        service = (record.intent or {}).get("service")
        try:
            with _structured(module):
                underlay = _underlay(sorted(wanted))
                intent = module.NetworkIntent(
                    network_uid=uid, lab_id=record.lab_id, network_id=record.network_id,
                    bridge=record.bridge, vni=record.vni, mtu=record.mtu, revision=1,
                    hosts=tuple(
                        module.OverlayHost(item["host_id"], item["address"], item["interface"])
                        for item in underlay
                    ),
                    service_host_id=record.service_host_id if service else None,
                    service=module.ManagedService(
                        kind=service["kind"], config=service["config"],
                        runtime=dict(record.service_runtime or {}),
                    ) if service else None,
                ).to_dict()
        except ClusterError:
            if created:
                # No host has heard of it: do not keep a VNI or a dependency.
                await db.delete(record)
                await db.commit()
            raise
        leaving = set(record.participants or []) - wanted
        # Record newcomers before touching them so cleanup can never miss one.
        record.participants = sorted(set(record.participants or []) | wanted)
        intent = await _stamp(db, intent, "active")
        record.intent = {"service": service, "wire": intent}
        await db.commit()

        observed = dict(record.observed or {})
        participants = set(record.participants)
        results: dict[str, dict[str, Any]] = {}
        fence_error: dict[str, Any] | None = None
        if local not in wanted:
            # Before any other host serves: standalone paths here must be barred
            # from the bridge, and anything they already serve on it stopped.
            _host, fence = await _call(local, "remove", intent)
            if fence.get("removed"):
                participants.discard(local)
                observed.pop(local, None)
            else:
                fence_error = fence
                participants.add(local)
                observed[local] = {**fence, "leaving": True}
            leaving.discard(local)

        async def reconcile() -> list[tuple[str, dict[str, Any]]]:
            if fence_error is None:
                return await asyncio.gather(*(_call(h, "reconcile", intent) for h in sorted(wanted)))
            message = (
                "The controller's host could not be fenced, so no host was reconfigured: "
                f"{fence_error.get('error') or 'removal not confirmed'}"
            )
            return [
                (h, {"ready": False, "reason": fence_error.get("reason") or "network_unavailable",
                     "error": message})
                for h in sorted(wanted)
            ]

        removals, reconciled = await asyncio.gather(
            asyncio.gather(*(_call(h, "remove", intent) for h in sorted(leaving))), reconcile(),
        )
        for host_id, observation in removals:
            if observation.get("removed"):
                participants.discard(host_id)
                observed.pop(host_id, None)
            else:
                observed[host_id] = {**observation, "leaving": True}
        for host_id, observation in reconciled:
            results[host_id] = observation
            view = observation.get("service") or {}
            if host_id == record.service_host_id and view.get("role") == "owner" and view.get("runtime"):
                record.service_runtime = view["runtime"]

        # Second pass: a peer proves inbound traffic only after every host has
        # its overlay and has sent probes.
        reachable = [h for h, item in results.items() if not _failed(item)]
        if reachable and intent.get("service"):
            intent = {
                **intent,
                "service": {**intent["service"], "runtime": dict(record.service_runtime or {})},
            }
            record.intent = {"service": service, "wire": intent}
        for _pass in range(_OBSERVE_PASSES):
            if not reachable:
                break
            for host_id, observation in await asyncio.gather(
                *(_call(h, "observe", intent) for h in reachable)
            ):
                if _failed(observation):
                    results[host_id] = {
                        **results[host_id], "ready": False,
                        "observe_error": observation.get("error") or observation.get("reason"),
                    }
                else:
                    results[host_id] = observation
            if all(results[h].get("ready") for h in reachable):
                break

        now = time.time()
        for host_id, observation in results.items():
            observed[host_id] = {**observation, "observed_at": now}
        record.observed = observed
        record.participants = sorted(participants)
        record.updated_at = int(now)
        await db.commit()
        return record


async def remove(db: AsyncSession, uid: str) -> bool:
    """Delete a network's host state everywhere, then release its VNI.

    Every host that may hold state, and every enrolled host that ever took
    part, must confirm. An unreachable or unresolved host keeps the identity
    reserved, and keeps the controller's host fenced.
    """
    async with _lock(uid):
        return await _remove_locked(db, uid)


async def _remove_locked(db: AsyncSession, uid: str) -> bool:
    record = await _load(db, ClusterNetworkRecord, uid)
    if record is None:
        return True
    record.deleting = True
    await db.commit()
    wire = (record.intent or {}).get("wire")
    counter = await _load(db, ClusterNetworkRevision, uid)
    owner_lab, owner_network = record.lab_id, record.network_id
    remaining: list[str] = []
    # Without a stored intent no host was ever asked to hold state.
    if wire is not None:
        local = cluster_registry.local_id
        former = set(counter.hosts or []) if counter else set()
        remotes = (set(record.participants or []) | (former & set(cluster_registry.hosts))) - {local}
        wire = await _stamp(db, wire, "removed")
        for host_id, result in await asyncio.gather(
            *(_call(h, "remove", wire, release=True) for h in sorted(remotes))
        ):
            if not result.get("removed"):
                _logger.info("network %s cleanup pending on %s: %s", uid, host_id, result.get("error"))
                remaining.append(host_id)
        # The controller's host is released last. While another host may still
        # serve, it stays fenced so nothing here can start a second server.
        _host, result = await _call(local, "remove", wire, release=not remaining)
        if not result.get("removed"):
            _logger.info("network %s cleanup pending on %s: %s", uid, local, result.get("error"))
            remaining.append(local)
    if remaining:
        record.participants = sorted(remaining)
        record.updated_at = int(time.time())
    else:
        if counter is not None:
            counter.hosts = []
        await db.delete(record)
    await db.commit()
    if not remaining and not cluster_registry.enabled:
        await _restore_standalone(owner_lab, owner_network)
    return not remaining


async def _restore_standalone(owner_lab: str, owner_network: int) -> None:
    """Give a network that still exists back to the single-host lifecycle."""
    try:
        path = await find_runtime_lab_path(get_settings().LABS_DIR, owner_lab)
        if not path:
            return
        data = await asyncio.to_thread(LabService.read_lab_json_static, path)
        if str(owner_network) not in (data.get("networks") or {}):
            return
        await asyncio.to_thread(NetworkService().ensure_lab_bridges, path)
    except Exception:  # noqa: BLE001 - reopening the lab repeats this
        _logger.warning("could not restore standalone network %s.%s", owner_lab, owner_network, exc_info=True)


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
        label = f"Network {network.get('name')}"
        if host_bound(network):
            if host_id != cluster_registry.local_id:
                raise ClusterError(
                    "network_unavailable",
                    f"{label} is bound to the controller's physical "
                    f"networking and cannot reach {cluster_registry.host_name(host_id)}.",
                )
            continue
        uid = network_uid(str(lab["id"]), network_id, network)[0]
        attached.append(uid)

        def guests(uid=uid, network_id=network_id) -> set[str]:
            return guests_for(uid, lab, network_id) | {host_id}

        record = await converge(db, uid, guests, lab=lab, network_id=network_id)
        if record is None:
            continue
        name = cluster_registry.host_name(host_id)
        if record.deleting:
            raise ClusterError(
                "network_unavailable", f"{label} is still being removed from its hosts. Retry shortly."
            )
        observation = (record.observed or {}).get(host_id) or {}
        if _failed(observation):
            reason = observation.get("reason") or "network_unavailable"
            raise ClusterError(
                "mtu_failure" if reason == "mtu_too_large" else reason,
                f"{label}: {name}: {observation.get('error')}",
            )
        overlay = observation.get("overlay") or {}
        # Readiness is bidirectional: a failure seen by any peer counts.
        peers = list(observation.get("peers") or [])
        for other_id, other in (record.observed or {}).items():
            if other_id != host_id and not other.get("leaving"):
                peers += [p for p in other.get("peers") or [] if p.get("host_id") == host_id]
        if overlay.get("fault") == "mtu" or any(p.get("state") == "mtu_failure" for p in peers):
            raise ClusterError(
                "mtu_failure",
                f"{label}: the underlay between {name} and a peer cannot carry the required MTU.",
            )
        if overlay.get("state") not in ("ready", "sandbox"):
            issues = "; ".join(overlay.get("issues") or []) or "not ready"
            raise ClusterError("network_unavailable", f"{label} on {name}: {issues}")
        runtime = prepared["networks"][str(network_id)].setdefault("runtime", {})
        runtime["bridge_name"] = record.bridge
    return prepared, attached


async def unapplied_remote_networks(
    recorded: set[str],
) -> list[tuple[str, dict[str, Any], int]]:
    """Saved networks another host should serve that have no record yet.

    A first apply that fails leaves nothing behind but the lab file, and with
    no guests nothing else would try again. Returns ``(uid, lab, network_id)``.
    """
    root = get_settings().LABS_DIR
    paths = await runtime_lab_paths(root)

    def scan() -> list[tuple[str, dict[str, Any], int]]:
        found = []
        for lab_id, path in sorted(paths.items()):
            try:
                lab = LabService.read_lab_json_static(path)
                for key, network in (lab.get("networks") or {}).items():
                    owner = declared_service_host(network)
                    if (
                        owner == cluster_registry.local_id
                        or owner not in cluster_registry.hosts
                        or not managed_kind(network)
                        or host_bound(network)
                    ):
                        continue
                    uid, owner_lab, owner_network = network_uid(lab_id, int(key), network)
                    # A reference is applied through the lab that owns it.
                    if (owner_lab, owner_network) == (lab_id, int(key)) and uid not in recorded:
                        found.append((uid, lab, int(key)))
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                _logger.debug("lab %s skipped while looking for unapplied networks", path, exc_info=True)
        return found

    return await asyncio.to_thread(scan)


# -- requests from the network API --------------------------------------------


async def preflight_service_host(
    lab_id: str, network_id: int, config: dict[str, Any], network_type: str,
    stored: dict[str, Any],
) -> None:
    """Ask a remote service host whether its uplink and subnet can serve ``config``."""
    host_id = str(config.get("service_host_id") or "")
    local = cluster_registry.local_id
    kind = managed_kind({"type": network_type, "config": config})
    if not kind or not host_id or host_id == local:
        return  # the controller's own host is checked by the standalone validation
    host = cluster_registry.hosts.get(host_id)
    if host is None:
        raise ClusterError("service_host_unreachable", "The service host is not enrolled.")
    module = cluster_network_module()
    with _structured(module):
        item = _underlay([host_id])[0]
        wire = module.NetworkIntent(
            network_uid=f"{lab_id}.{network_id}", lab_id=lab_id, network_id=network_id,
            # The network's own bridge is excluded from the overlap check.
            bridge=_bridge_for(stored, lab_id, network_id), vni=1, mtu=1280, revision=1,
            hosts=(module.OverlayHost(host_id, item["address"], item["interface"]),),
            service_host_id=host_id,
            service=module.ManagedService(
                kind=kind, config=_service_config({"config": config}), runtime={}
            ),
        ).to_dict()
    _host, result = await _call(host_id, "preflight", wire)
    if _failed(result):
        unreachable = result.get("reason") == "host_unreachable"
        raise ClusterError(
            "service_host_unreachable" if unreachable else result.get("reason") or "network_unavailable",
            f"{host['name']}: {result.get('error')}",
            status=503 if unreachable else 409,
        )


async def apply_edit(
    db: AsyncSession, lab_path: str, network_id: int,
) -> dict[str, Any] | None:
    """Apply a saved create or edit to the hosts.

    ``None`` when the network is not cross-host. Failures are reported, not
    raised: the settings are saved and the background cycle retries.
    """
    if cluster_registry.local_id is None:
        return None
    uid = ""
    try:
        data = await _read_lab(lab_path)
        network = (data.get("networks") or {}).get(str(network_id))
        if network is None or host_bound(network):
            return None
        uid = network_uid(str(data.get("id")), network_id, network)[0]
        if not cluster_registry.enabled and await _load(db, ClusterNetworkRecord, uid) is None:
            return None
        record = await converge(db, uid, set(), lab=data, network_id=network_id)
    except ClusterError as exc:
        return {"network_uid": uid, "applied": False, "ready": False,
                "reason": exc.reason, "message": exc.message}
    if record is None:
        return None
    return _summary(record)


async def apply_delete(
    db: AsyncSession, lab_id: str, network_id: int, network: dict[str, Any],
) -> dict[str, Any] | None:
    """After a network record left its lab: remove it, or detach a joining lab."""
    if cluster_registry.local_id is None or host_bound(network):
        return None
    uid, owner_lab, owner_network = network_uid(lab_id, network_id, network)
    record = await _load(db, ClusterNetworkRecord, uid)
    if record is None:
        return None
    if (owner_lab, owner_network) == (lab_id, int(network_id)):
        if await remove(db, uid):
            return {"network_uid": uid, "applied": True, "removed": True}
        return {
            "network_uid": uid, "applied": False, "removed": False, "reason": "network_unavailable",
            "message": "Cleanup is pending on an unreachable host and will be retried.",
        }
    # A reference went away: the owner's network and service stay.
    try:
        path = await find_runtime_lab_path(get_settings().LABS_DIR, owner_lab)
        if not path:
            return None
        record = await converge(
            db, uid, set(), lab=await _read_lab(path), network_id=owner_network
        )
    except ClusterError as exc:
        return {"network_uid": uid, "applied": False, "reason": exc.reason, "message": exc.message}
    return None if record is None else _summary(record)


def _summary(record: ClusterNetworkRecord) -> dict[str, Any]:
    hosts = {
        host_id: item for host_id, item in (record.observed or {}).items()
        if host_id in (record.participants or [])
    }
    # A host that should serve says more than one that is still leaving.
    failed = sorted((i for i in hosts.values() if _failed(i)), key=lambda i: bool(i.get("leaving")))
    failure = failed[0] if failed else None
    result = {
        "network_uid": record.network_uid,
        "service_host_id": record.service_host_id,
        "mtu": record.mtu,
        "participants": list(record.participants or []),
        "applied": failure is None and not record.deleting,
        "ready": bool(hosts) and not record.deleting and all(i.get("ready") for i in hosts.values()),
    }
    if failure:
        result.update(reason=failure.get("reason") or "network_unavailable", message=failure.get("error"))
    return result
