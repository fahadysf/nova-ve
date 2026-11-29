# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Host health, capacity and placement ranking (#436). Pure functions over the
registry mirror; no I/O."""

from __future__ import annotations

import time
from typing import Any

from app.config import get_settings
from app.services.cluster.protocol import ACTIVE_STATES, PROTOCOL_VERSION
from app.services.cluster.registry import cluster_registry


def is_stale(host: dict[str, Any], now: float | None = None) -> bool:
    seen = host.get("last_seen")
    return not seen or (now or time.time()) - seen > get_settings().CLUSTER_STALE_SECONDS


def status_of(host: dict[str, Any]) -> str:
    if not host.get("report"):
        return "unreachable" if host.get("last_error") else "pending"
    if is_stale(host):
        return "unreachable"
    if any(check["state"] == "failed" for check in host.get("checks") or []):
        return "degraded"
    return "draining" if host.get("drained") else "ready"


def reservations(host_id: str, exclude: tuple[str, int] | None = None) -> dict[str, Any]:
    """CPU and RAM already promised on a host, including work not yet running.

    On the controller's own host, runtimes started without cluster placement
    count too.
    """
    from app.services.node_runtime_service import NodeRuntimeService

    cpu: float = 0
    ram = 0
    unknown = False
    counted: set[tuple[str, int]] = set()
    with cluster_registry.lock:
        entries = [dict(e) for e in cluster_registry.placements.values()]
    for entry in entries:
        key = (entry["lab_id"], entry["node_id"])
        if entry["state"] not in ACTIVE_STATES or entry["host_id"] != host_id:
            continue
        counted.add(key)
        if key == exclude:
            continue
        unknown |= entry.get("cpu") is None or entry.get("ram_mb") is None
        cpu += entry.get("cpu") or 0
        ram += entry.get("ram_mb") or 0
    if host_id == cluster_registry.local_id:
        runtime = NodeRuntimeService()
        runtime._load_registry()
        with runtime._lock:
            records = list(runtime._registry.values())
        for record in records:
            key = (str(record.get("lab_id")), int(record.get("node_id")))
            if key in counted or key == exclude:
                continue
            if runtime._runtime_record(*key) is None:
                continue
            unknown |= record.get("quota_cpu") is None or record.get("quota_ram") is None
            cpu += record.get("quota_cpu") or 0
            ram += record.get("quota_ram") or 0
    return {"cpu": cpu, "ram_mb": ram, "unknown": unknown}


def capacity(host: dict[str, Any]) -> tuple[float, int]:
    settings = get_settings()
    resources = (host.get("report") or {}).get("resources") or {}
    cpu = float(resources.get("cpu_count") or 0) * settings.CLUSTER_CPU_OVERCOMMIT
    ram = max(0, int(resources.get("ram_total_mb") or 0) - settings.CLUSTER_RAM_RESERVE_MB)
    return cpu, ram


def ineligibility(
    host: dict[str, Any], *, kind: str = "", cpu: float | None = None, ram_mb: int | None = None,
    exclude: tuple[str, int] | None = None,
) -> list[dict[str, str]]:
    """Structured reasons this host cannot take a new node; empty when it can.

    A missing or stale sample is a reason, never free capacity.
    """
    name = host["name"]
    reasons: list[dict[str, str]] = []

    def refuse(reason: str, message: str) -> None:
        reasons.append({"reason": reason, "message": f"{name}: {message}"})

    if host.get("drained"):
        refuse("host_drained", "the host is drained.")
    report = host.get("report") or {}
    if not report or is_stale(host):
        refuse("host_unreachable", "no current health sample.")
        return reasons
    if report.get("protocol") != PROTOCOL_VERSION:
        refuse("incompatible_runtime", "the agent release does not match the controller.")
    capabilities = report.get("capabilities") or {}
    if capabilities.get("sandbox"):
        refuse("incompatible_runtime", "the host is a UI sandbox and starts no nodes.")
    runtime = "iol" if kind == "iou" else kind
    if runtime and not (capabilities.get("runtimes") or {}).get(runtime):
        refuse("incompatible_runtime", f"the {runtime} runtime is not available.")
    # The controller's own host keeps its existing behaviour (software
    # emulation without KVM); a remote host must offer acceleration.
    if runtime == "qemu" and not host.get("is_local") and not capabilities.get("kvm"):
        refuse("incompatible_runtime", "KVM is not available.")
    if runtime == "iol" and not host.get("is_local") and not capabilities.get("iourc"):
        refuse("incompatible_runtime", "no IOL licence file is installed.")
    resources = report.get("resources") or {}
    if int(resources.get("disk_free_mb") or 0) < get_settings().CLUSTER_MIN_FREE_DISK_MB:
        refuse("insufficient_disk", "not enough free runtime storage.")
    if kind:
        cpu_capacity, ram_capacity = capacity(host)
        used = reservations(host["id"], exclude)
        if cpu is None or ram_mb is None or used["unknown"]:
            refuse("insufficient_cpu", "resource use cannot be determined.")
        else:
            if used["cpu"] + cpu > cpu_capacity:
                refuse("insufficient_cpu", f"{cpu_capacity - used['cpu']:g} vCPU left, {cpu:g} needed.")
            if used["ram_mb"] + ram_mb > ram_capacity:
                refuse("insufficient_ram", f"{ram_capacity - used['ram_mb']} MB RAM left, {ram_mb} MB needed.")
    return reasons


def rank_key(host: dict[str, Any], image_present: bool) -> tuple:
    """Image locality, then free RAM and CPU share, then host id (deterministic)."""
    cpu_capacity, ram_capacity = capacity(host)
    used = reservations(host["id"])
    return (
        not image_present,
        -((ram_capacity - used["ram_mb"]) / ram_capacity if ram_capacity else 0),
        -((cpu_capacity - used["cpu"]) / cpu_capacity if cpu_capacity else 0),
        host["id"],
    )


def public_view(host: dict[str, Any], *, detail: bool = True) -> dict[str, Any]:
    report = host.get("report") or {}
    resources = dict(report.get("resources") or {})
    cpu_capacity, ram_capacity = capacity(host)
    used = reservations(host["id"])
    running = sum(1 for item in host.get("inventory") or [] if item.get("running"))
    resources.update(
        cpu_capacity=cpu_capacity, cpu_reserved=used["cpu"],
        ram_capacity_mb=ram_capacity, ram_reserved_mb=used["ram_mb"], running_nodes=running,
    )
    view = {
        "id": host["id"],
        "name": host["name"],
        "is_local": host["is_local"],
        "roles": ["controller", "compute"] if host["is_local"] else ["compute"],
        "status": status_of(host),
        "capabilities": report.get("capabilities") or {},
        "resources": resources if report else {},
    }
    if detail:
        view.update(
            drained=bool(host.get("drained")),
            last_seen=host.get("last_seen"),
            sample_time=report.get("sample_time"),
            stale=is_stale(host),
            version=report.get("version"),
            checks=host.get("checks") or [],
            last_error=host.get("last_error"),
            address=host.get("address") or "",
            interfaces=report.get("interfaces") or {},
        )
    return view
