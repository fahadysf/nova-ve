# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Agent-side lifecycle of a network that spans compute hosts (#436).

The controller owns identities (bridge name, VNI, service host, membership)
and sends every participating host the same :class:`NetworkIntent`. Each agent
applies it to its own kernel: a lab bridge, a VXLAN device with one flood entry
per peer, and, on the service host only, the managed DHCP and NAT state the
standalone runtime already provides. Nothing here talks to a database or to
another host, apart from the underlay ping probe.

All functions block (privileged helper and ping); call them off the event loop.
Single-host networks do not need this module.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import threading
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Iterable, Mapping

from app.services import host_net
from app.services.cloud_inventory_service import bridge_dhcp_config_on
from app.services.lab_service import _bridge_server_cidr
from app.services.network_info_service import dhcp_server_pid
from app.services.network_service import (
    NetworkService,
    NetworkServiceError,
    nat_cloud_dhcp_enabled,
)

NAT_CLOUD = "nat_cloud"
ISOLATED_DHCP = "isolated_dhcp"
SERVICE_KINDS = (NAT_CLOUD, ISOLATED_DHCP)

VNI_MIN = 100_000
VNI_MAX = 0xFFFFFF
MTU_MIN = 576
MTU_MAX = 9000

_RE_UID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_RE_BRIDGE = re.compile(r"nove[a-f0-9]{4}n[0-9]{1,5}")
_RE_IFACE = re.compile(r"[A-Za-z0-9_.:-]{1,15}")
_RE_MANAGED_IFACE = re.compile(r"(nove|nve|novx).*")

_locks_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}


class ClusterNetworkError(Exception):
    """A structured refusal or failure; ``reason`` is stable for API responses."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


def _invalid(message: str) -> ClusterNetworkError:
    return ClusterNetworkError("invalid_intent", message)


# ---------------------------------------------------------------------------
# Intent
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OverlayHost:
    host_id: str
    address: str
    underlay_interface: str

    def __post_init__(self) -> None:
        if not isinstance(self.host_id, str) or not self.host_id:
            raise _invalid("host_id must be a non-empty string")
        try:
            address = ipaddress.IPv4Address(self.address if isinstance(self.address, str) else "")
        except ValueError as exc:
            raise _invalid(f"host {self.host_id}: address must be an IPv4 address") from exc
        if address.is_multicast or address.is_unspecified or address.is_loopback or address.is_reserved:
            raise _invalid(f"host {self.host_id}: address must be a unicast IPv4 address")
        name = self.underlay_interface
        if (
            not isinstance(name, str)
            or not _RE_IFACE.fullmatch(name)
            or name.startswith("-")
            or name in {".", "..", "lo"}
            or _RE_MANAGED_IFACE.fullmatch(name)
        ):
            raise _invalid(f"host {self.host_id}: invalid underlay interface")


@dataclass(frozen=True)
class ManagedService:
    """Managed L3 state, applied on the service host only.

    ``config`` is the normalized ``Network.config``; ``runtime`` is the last
    ``Network.runtime`` observed on the service host.
    """

    kind: str
    config: Mapping[str, Any]
    runtime: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in SERVICE_KINDS:
            raise _invalid(f"service kind must be one of {', '.join(SERVICE_KINDS)}")
        if not isinstance(self.config, Mapping) or not isinstance(self.runtime, Mapping):
            raise _invalid("service config and runtime must be objects")
        if self.kind == NAT_CLOUD:
            required = ["cidr", "gateway"]
            if nat_cloud_dhcp_enabled(dict(self.config)):
                required += ["dhcp_start", "dhcp_end"]
        else:
            required = ["cidr"]
            if self.config.get("dhcp") is True:
                required += ["dhcp_server", "dhcp_start", "dhcp_end"]
        try:
            network = ipaddress.IPv4Network(str(self.config.get("cidr")), strict=True)
            for key in required[1:]:
                if ipaddress.IPv4Address(str(self.config.get(key))) not in network:
                    raise _invalid(f"service config.{key} must be inside config.cidr")
        except ValueError as exc:
            raise _invalid(f"service config needs valid IPv4 {', '.join(required)}") from exc


@dataclass(frozen=True)
class NetworkIntent:
    """One logical network. ``lab_id``/``network_id`` name its owner."""

    network_uid: str
    lab_id: str
    network_id: int
    bridge: str
    vni: int
    mtu: int
    hosts: tuple[OverlayHost, ...]
    service_host_id: str | None = None
    service: ManagedService | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.network_uid, str) or not _RE_UID.fullmatch(self.network_uid):
            raise _invalid("network_uid is invalid")
        if not isinstance(self.lab_id, str) or not self.lab_id or type(self.network_id) is not int:
            raise _invalid("lab_id and network_id are required")
        if not isinstance(self.bridge, str) or not _RE_BRIDGE.fullmatch(self.bridge):
            raise _invalid("bridge must be a lab network bridge name")
        if type(self.vni) is not int or not 1 <= self.vni <= VNI_MAX:
            raise _invalid("vni is out of range")
        if type(self.mtu) is not int or not MTU_MIN <= self.mtu <= MTU_MAX:
            raise _invalid("mtu is out of range")
        ids = [host.host_id for host in self.hosts]
        addresses = [str(ipaddress.IPv4Address(host.address)) for host in self.hosts]
        if not ids or len(set(ids)) != len(ids) or len(set(addresses)) != len(addresses):
            raise _invalid("hosts need distinct ids and addresses")
        if (self.service is None) != (self.service_host_id is None):
            raise _invalid("a managed service and its service host go together")
        if self.service_host_id is not None and self.service_host_id not in ids:
            raise _invalid("the service host must participate, even without guests")

    def host(self, host_id: str) -> OverlayHost:
        for item in self.hosts:
            if item.host_id == host_id:
                return item
        raise ClusterNetworkError("not_participating", f"host {host_id} is not part of this network")

    def peers_of(self, host_id: str) -> tuple[OverlayHost, ...]:
        return tuple(item for item in self.hosts if item.host_id != host_id)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["hosts"] = list(data["hosts"])
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "NetworkIntent":
        """Strict decoding of :meth:`to_dict`; unknown or missing keys are refused."""
        try:
            values = dict(data)
            values["hosts"] = tuple(OverlayHost(**item) for item in values["hosts"])
            if values.get("service") is not None:
                values["service"] = ManagedService(**values["service"])
            return cls(**values)
        except (KeyError, TypeError, ValueError) as exc:
            raise _invalid(f"malformed network intent: {exc}") from exc


# ---------------------------------------------------------------------------
# Controller-side pure helpers
# ---------------------------------------------------------------------------


def participating_host_ids(
    guest_host_ids: Iterable[str], service_host_id: str | None = None
) -> tuple[str, ...]:
    """Hosts that need the segment: those with guests, plus the service host."""
    hosts = set(guest_host_ids)
    if service_host_id:
        hosts.add(service_host_id)
    return tuple(sorted(hosts))


def effective_mtu(underlay_mtus: Iterable[int], requested: int = 1500) -> int:
    """Usable guest MTU across the participating underlays."""
    values = [int(value) for value in underlay_mtus]
    if not values:
        raise ClusterNetworkError("underlay_invalid", "no underlay MTU was reported")
    usable = min(int(requested), min(values) - host_net.VXLAN_OVERHEAD, MTU_MAX)
    if usable < MTU_MIN:
        raise ClusterNetworkError(
            "mtu_too_large", f"underlay MTU {min(values)} leaves less than {MTU_MIN} bytes for guests"
        )
    return usable


def allocate_vni(network_uid: str, used: Iterable[int]) -> int:
    """A free VNI, stable for a given uid and set of used values. Persist it."""
    taken = set(used)
    span = VNI_MAX - VNI_MIN + 1
    start = int.from_bytes(hashlib.blake2b(network_uid.encode(), digest_size=8).digest(), "big") % span
    for step in range(min(span, len(taken) + 1)):
        candidate = VNI_MIN + (start + step) % span
        if candidate not in taken:
            return candidate
    raise ClusterNetworkError("ownership_conflict", "no free VNI is left")


def underlay_mtu(interface: str) -> int:
    """MTU of a local underlay interface, for agent inventory."""
    value = host_net.link_mtu(interface)
    if value is None:
        raise ClusterNetworkError("underlay_invalid", f"underlay interface {interface} is unavailable")
    return value


# ---------------------------------------------------------------------------
# Agent-side operations
# ---------------------------------------------------------------------------


def _lock(bridge: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(bridge, threading.Lock())


def _host_error(exc: host_net.HostNetError) -> ClusterNetworkError:
    reasons = {
        "conflict": "ownership_conflict",
        "underlay": "underlay_invalid",
        "mtu": "mtu_too_large",
    }
    kind = getattr(exc, "kind", None)
    return ClusterNetworkError(reasons.get(kind or "", "host_network_failed"), str(exc))


def _check_bridge_owner(intent: NetworkIntent) -> str:
    """Refuse a bridge name that locally belongs to some other lab network."""
    status = host_net.bridge_fingerprint_check(intent.bridge, intent.lab_id, intent.network_id)
    exists = host_net.bridge_exists(intent.bridge)
    # A fingerprint without a bridge is a leftover and may be replaced.
    if exists and status == "mismatch":
        raise ClusterNetworkError(
            "ownership_conflict", f"bridge {intent.bridge} belongs to another lab network"
        )
    if exists and status == "absent" and not host_net.is_overlay_bridge(intent.bridge):
        raise ClusterNetworkError(
            "ownership_conflict", f"bridge {intent.bridge} exists without an ownership record"
        )
    return status


def _record(intent: NetworkIntent) -> dict[str, Any]:
    """The network as the standalone runtime functions expect to see it."""
    service = intent.service
    assert service is not None
    return {
        "id": intent.network_id,
        "type": NAT_CLOUD if service.kind == NAT_CLOUD else "linux_bridge",
        "config": dict(service.config),
        "runtime": dict(service.runtime),
    }


def _server_cidr(service: ManagedService) -> str | None:
    """Address the service host holds on the bridge, as ``address/prefix``."""
    config = dict(service.config)
    if service.kind == NAT_CLOUD:
        prefix = ipaddress.IPv4Network(str(config["cidr"])).prefixlen
        return f"{config['gateway']}/{prefix}"
    return _bridge_server_cidr(config) if config.get("dhcp_server") else None


def _check_uplink(service: ManagedService) -> None:
    uplink = str(service.config.get("egress_interface") or "").strip()
    if not uplink:
        uplink = host_net.default_egress_iface()
    if (
        not uplink
        or _RE_MANAGED_IFACE.fullmatch(uplink)
        or not host_net.host_iface_exists(uplink)
    ):
        raise ClusterNetworkError(
            "uplink_unavailable", f"NAT uplink {uplink or '(no default route)'} is not available on this host"
        )


def preflight_service(intent: NetworkIntent, local_host_id: str) -> None:
    """Creation-time check on the chosen service host: uplink and subnet."""
    intent.host(local_host_id)
    service = intent.service
    if service is None or intent.service_host_id != local_host_id:
        return
    try:
        if service.kind == NAT_CLOUD:
            _check_uplink(service)
        elif service.config.get("dhcp") is not True:
            return
        subnet = ipaddress.IPv4Network(str(service.config["cidr"]))
        for name, cidr in host_net.list_ipv4_addrs():
            if name != intent.bridge and subnet.overlaps(ipaddress.IPv4Interface(cidr).network):
                raise ClusterNetworkError(
                    "subnet_overlap", f"CIDR {subnet} overlaps {cidr} on host interface {name}"
                )
    except host_net.HostNetError as exc:
        raise _host_error(exc) from exc


def _clear_services(intent: NetworkIntent) -> None:
    """Remove L3 state for this bridge. Every step is idempotent and must succeed."""
    service = intent.service
    if service is None:
        return
    bridge = intent.bridge
    host_net.dnsmasq_stop(bridge)
    address = _server_cidr(service)
    if service.kind == NAT_CLOUD:
        runtime_egress = service.runtime.get("egress_interface")
        host_net.forward_remove(bridge, str(service.config["cidr"]), runtime_egress)
        host_net.nat_remove(bridge)
    # The address goes before the guard, so it is never reachable unguarded.
    if address and host_net.bridge_exists(bridge):
        host_net.bridge_addr_del(bridge, address)
    if service.kind == ISOLATED_DHCP:
        host_net.bridge_guard_remove(bridge)


def _apply_services(intent: NetworkIntent) -> dict[str, Any]:
    """Converge the owner's DHCP/NAT state with the standalone implementation."""
    service = intent.service
    assert service is not None
    record = _record(intent)
    runtime = record["runtime"]
    # A running server only advertises the MTU it was started with. The NAT
    # path always restarts it; the isolated path does so only when it is gone.
    if service.kind == ISOLATED_DHCP and runtime.get("advertised_mtu") != intent.mtu:
        host_net.dnsmasq_stop(intent.bridge)
    standalone = NetworkService()
    if service.kind == NAT_CLOUD:
        _check_uplink(service)
        standalone._ensure_nat_cloud_runtime(
            record, intent.bridge, prune_owner=(intent.lab_id, intent.network_id)
        )
    else:
        standalone._ensure_bridge_dhcp_runtime(record, intent.bridge)
    runtime["advertised_mtu"] = intent.mtu
    return runtime


def _service_observation(intent: NetworkIntent, local_host_id: str) -> dict[str, Any]:
    service = intent.service
    if service is None:
        return {"role": "none", "state": "none", "issues": [], "runtime": {}}
    if intent.service_host_id != local_host_id:
        return {"role": "remote", "state": "remote", "issues": [], "runtime": {}}
    config = dict(service.config)
    nat = service.kind == NAT_CLOUD
    dhcp = nat_cloud_dhcp_enabled(config) if nat else bridge_dhcp_config_on(config)
    issues: list[str] = []
    if not host_net.sandbox_mode():
        if dhcp and dhcp_server_pid(intent.bridge) is None:
            issues.append("DHCP server is not running")
        if nat or dhcp:
            address = _server_cidr(service)
            if (intent.bridge, address) not in host_net.list_ipv4_addrs():
                issues.append(f"service address {address} is missing from the bridge")
        if nat:
            try:
                _check_uplink(service)
            except ClusterNetworkError as exc:
                issues.append(exc.message)
    state = "degraded" if issues else "healthy" if nat or dhcp else "disabled"
    return {"role": "owner", "state": state, "issues": issues, "runtime": dict(service.runtime)}


def _observation(
    intent: NetworkIntent,
    local_host_id: str,
    overlay: Mapping[str, Any],
    service: dict[str, Any],
    probe: bool,
) -> dict[str, Any]:
    local = intent.host(local_host_id)
    peers = [
        {
            "host_id": peer.host_id,
            "address": peer.address,
            "state": host_net.underlay_probe(local.address, peer.address, intent.mtu)
            if probe
            else "not_probed",
        }
        for peer in intent.peers_of(local_host_id)
    ]
    overlay_ok = overlay.get("state") in {"ready", "sandbox"}
    return {
        "network_uid": intent.network_uid,
        "host_id": local_host_id,
        "bridge": intent.bridge,
        "vni": intent.vni,
        "mtu": intent.mtu,
        # Without a probe, reachability is unproven and the link is not ready.
        "ready": overlay_ok
        and all(peer["state"] == "ok" for peer in peers)
        and service["state"] != "degraded",
        "overlay": {key: overlay.get(key) for key in ("state", "issues", "peers")},
        "peers": peers,
        "service": service,
    }


def _overlay_args(intent: NetworkIntent, local_host_id: str) -> tuple[Any, ...]:
    local = intent.host(local_host_id)
    return (
        intent.bridge,
        intent.vni,
        intent.network_uid,
        intent.mtu,
        local.underlay_interface,
        local.address,
        [peer.address for peer in intent.peers_of(local_host_id)],
    )


def reconcile_network(
    intent: NetworkIntent, local_host_id: str, *, probe: bool = True
) -> dict[str, Any]:
    """Converge this host with ``intent`` and report what it observes.

    Safe to repeat after a retry, restart, membership change or recovery. A
    service failure is reported in the observation and leaves L2 forwarding up.
    """
    args = _overlay_args(intent, local_host_id)
    with _lock(intent.bridge):
        try:
            fingerprint = _check_bridge_owner(intent)
            overlay = host_net.overlay_ensure(*args)
            if fingerprint != "match":
                host_net.bridge_fingerprint_write(intent.bridge, intent.lab_id, intent.network_id)
            owner = intent.service_host_id == local_host_id
            if not owner:
                _clear_services(intent)
        except host_net.HostNetError as exc:
            raise _host_error(exc) from exc
        failure = None
        applied = intent
        if intent.service is not None and owner:
            try:
                runtime = _apply_services(intent)
                applied = replace(intent, service=replace(intent.service, runtime=runtime))
            except (host_net.HostNetError, NetworkServiceError, ClusterNetworkError) as exc:
                failure = str(exc)
        try:
            service = _service_observation(applied, local_host_id)
            if failure:
                service["state"] = "degraded"
                service["issues"] = [failure, *service["issues"]]
            return _observation(applied, local_host_id, overlay, service, probe)
        except host_net.HostNetError as exc:
            raise _host_error(exc) from exc


def observe_network(
    intent: NetworkIntent, local_host_id: str, *, probe: bool = True
) -> dict[str, Any]:
    """Read-only health of this host's part of the network."""
    args = _overlay_args(intent, local_host_id)
    try:
        overlay = host_net.overlay_status(*args)
        return _observation(
            intent, local_host_id, overlay, _service_observation(intent, local_host_id), probe
        )
    except host_net.HostNetError as exc:
        raise _host_error(exc) from exc


def remove_network(
    intent: NetworkIntent, local_host_id: str, *, delete_bridge: bool = True
) -> dict[str, Any]:
    """Detach this host: stop its services, then remove the owned devices.

    ``local_host_id`` may already be gone from ``intent.hosts``. ``removed`` is
    true once no VXLAN device remains, which is what frees the VNI; a bridge
    with ports still attached is kept and reported.
    """
    with _lock(intent.bridge):
        try:
            # Nothing is touched when the name now belongs to another network.
            _check_bridge_owner(intent)
            _clear_services(intent)
            result = host_net.overlay_remove(
                intent.bridge, intent.vni, intent.network_uid, delete_bridge=delete_bridge
            )
        except host_net.HostNetError as exc:
            raise _host_error(exc) from exc
    return {
        "network_uid": intent.network_uid,
        "host_id": local_host_id,
        "removed": True,
        **result,
    }
