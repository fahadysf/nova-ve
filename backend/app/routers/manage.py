# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Lab management API (#262).

Operator view over lab instances: every lab with state + allocated
resources, plus lab-wide stop/wipe lifecycle actions.

* ``GET  /api/manage/labs``                       — listing (admins see
  everything; other users see their own labs and Shared).
* ``POST /api/manage/labs/{lab_path}/stop``       — stop every running node.
* ``POST /api/manage/labs/{lab_path}/wipe``       — stop + wipe every node.

Deliberately NOT mounted under ``/api/labs``: the labs router's
``/{lab_path:path}`` catch-all would shadow (or be shadowed by) a listing
route there.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import stat
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.lab_paths import iter_lab_json_files, lab_identity, read_canonical_lab
from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers.labs import _existing_lab_path, can_access_lab
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.async_utils import notify_after_mutation, run_mutation
from app.services.cluster.protocol import ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service
from app.services.guacamole_db_service import forget_passwords_later
from app.services.lab_lock import LabLockTimeout, lab_lock
from app.services.lab_service import LabService
from app.services.node_runtime_service import NodeRuntimeService

_logger = logging.getLogger("nova-ve.manage")

router = APIRouter(
    prefix="/api/manage/labs",
    tags=["manage"],
    responses=COMMON_RESPONSES,
)

nodes_router = APIRouter(
    prefix="/api/manage/nodes",
    tags=["manage"],
    responses=COMMON_RESPONSES,
)


def _ok(message: str, data: Any) -> dict:
    return {"code": 200, "status": "success", "message": message, "data": data}


def _fail(message: str, *, code: int = 400) -> dict:
    return {"code": code, "status": "fail", "message": message, "data": None}


def _resolve_lab_file(labs_dir: Path, lab_path: str) -> Path | None:
    """Resolve a lab path (with or without leading slash / .json suffix)."""
    cleaned = lab_path.strip().replace("\\", "/").strip("/")
    if not cleaned:
        return None
    if not cleaned.endswith(".json"):
        cleaned = f"{cleaned}.json"
    candidate = (labs_dir / cleaned).resolve()
    labs_root = labs_dir.resolve()
    if labs_root not in candidate.parents and candidate.parent != labs_root:
        return None
    return candidate if candidate.exists() else None


def _lab_disk_bytes(lab_id: str) -> int | None:
    """Allocated bytes in lab runtime files, excluding shared images and symlinks.

    Missing work directories mean zero usage; an invalid id or an unreadable
    directory yields an unknown value rather than an inaccurate partial sum.
    """
    from app.config import get_settings

    if not lab_id or lab_id in {".", "..", "node-runtime"} or any(c in lab_id for c in "/\\\0"):
        return None
    root = get_settings().TMP_DIR / lab_id
    try:
        root_stat = root.lstat()
    except FileNotFoundError:
        return 0
    except OSError:
        return None
    if not stat.S_ISDIR(root_stat.st_mode):
        return None

    def fail(error: OSError) -> None:
        raise error

    total = 0
    seen: set[tuple[int, int]] = set()
    try:
        for directory, _, files in os.walk(root, followlinks=False, onerror=fail):
            for name in files:
                info = (Path(directory) / name).lstat()
                if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) not in seen:
                    seen.add((info.st_dev, info.st_ino))
                    total += info.st_blocks * 512
    except OSError:
        _logger.warning("Could not measure lab disk usage", exc_info=True)
        return None
    return total


def _lab_total_disk_bytes(
    lab_id: str,
    lab_file: Path,
    runtime: NodeRuntimeService | None = None,
) -> int | None:
    """Whole-lab allocated disk usage across all node types and artifacts (#521).

    Starts from :func:`_lab_disk_bytes` (so invalid ids or unreadable work
    dirs still surface as ``None`` / Unavailable), then adds Dynamips VM
    files, lab recordings + snippet runs, and running Docker container
    writable layers.
    """
    base = _lab_disk_bytes(lab_id)
    if base is None:
        return None
    total = base

    from app.services.console_recording import lab_recordings_dir
    from app.services.node_runtime_service import _dir_tree_bytes
    from app.services.runtime.dynamips import DynamipsLauncher

    total += DynamipsLauncher.lab_storage_bytes(lab_id)
    try:
        recordings_dir = lab_recordings_dir(lab_file, lab_id)
    except ValueError:
        recordings_dir = None
    if recordings_dir is not None:
        total += _dir_tree_bytes(recordings_dir)

    docker_bytes_fn = getattr(runtime, "docker_disk_bytes_by_lab", None)
    if callable(docker_bytes_fn):
        total += int(docker_bytes_fn(lab_id) or 0)

    remote_bytes_fn = getattr(runtime, "remote_disk_bytes_by_lab", None)
    if callable(remote_bytes_fn):
        total += int(remote_bytes_fn(lab_id) or 0)

    return total


def _summarize_lab(
    lab_file: Path, labs_dir: Path, runtime: NodeRuntimeService, expected_id: str | None,
) -> dict[str, Any] | None:
    data = read_canonical_lab(labs_dir, lab_file)
    if data is None or (expected_id is not None and lab_identity(data) != expected_id):
        return None
    relative = lab_file.relative_to(labs_dir).as_posix()

    nodes = data.get("nodes")
    if not isinstance(nodes, dict):
        nodes = {}
    lab_id = str(data.get("id", "")).strip()
    running = 0
    cpu_alloc = 0
    ram_alloc = 0
    for node_id_raw, node in nodes.items():
        if not isinstance(node, dict):
            continue
        try:
            node_id = int(node_id_raw)
        except (TypeError, ValueError):
            continue
        # Registry-authoritative liveness (#262): the persisted status field
        # can be stale after an unclean stop.
        if runtime is not None and lab_id and runtime.is_node_running(lab_id, node_id):
            running += 1
        try:
            cpu_alloc += int(node.get("cpu", 1))
        except (TypeError, ValueError):
            cpu_alloc += 1
        try:
            ram_alloc += int(node.get("ram", 0))
        except (TypeError, ValueError):
            pass

    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    return {
        "path": f"/{relative}",
        "file": lab_file.name,
        "name": str(meta.get("name") or lab_file.stem),
        "author": str(meta.get("author") or ""),
        "description": str(meta.get("description") or ""),
        "state": "running" if running > 0 else "stopped",
        "nodes_total": len(nodes),
        "nodes_running": running,
        "cpu_allocated": cpu_alloc,
        "ram_allocated_mb": ram_alloc,
        "disk_bytes": _lab_total_disk_bytes(lab_id, lab_file, runtime),
        "lock": bool(meta.get("lock")),
    }


def _managed_labs(current_user: UserRead, registrations: dict[str, tuple[str, str]]) -> list[dict[str, Any]]:
    labs_dir = _labs_dir_from_config().resolve()
    runtime = NodeRuntimeService()
    labs = []
    for lab_file in sorted(iter_lab_json_files(labs_dir)):
        relative = lab_file.relative_to(labs_dir).as_posix()
        owner, registered_id = registrations.get(relative, (None, None))
        public = can_access_lab(current_user, relative, None)
        if not public and not can_access_lab(current_user, relative, owner):
            continue
        try:
            if _existing_lab_path(relative) != relative:
                continue
        except PermissionError:
            continue
        summary = _summarize_lab(lab_file, labs_dir, runtime, None if public else registered_id)
        if summary is not None:
            labs.append(summary)
    return labs


@router.get("", summary="List lab instances with state and resources")
async def list_managed_labs(
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List visible lab instances with state and allocated resources."""
    registrations = {}
    if current_user.role != "admin":
        registrations = {lab.filename: (lab.owner, str(lab.id)) for lab in await LabService(db).list_labs()}
    labs = await asyncio.to_thread(_managed_labs, current_user, registrations)
    totals = {
        "labs": len(labs),
        "running": sum(1 for lab in labs if lab["state"] == "running"),
        "nodes_total": sum(lab["nodes_total"] for lab in labs),
        "nodes_running": sum(lab["nodes_running"] for lab in labs),
        "cpu_allocated": sum(lab["cpu_allocated"] for lab in labs),
        "ram_allocated_mb": sum(lab["ram_allocated_mb"] for lab in labs),
        "disk_bytes": sum(lab["disk_bytes"] for lab in labs) if all(lab["disk_bytes"] is not None for lab in labs) else None,
    }
    return _ok("Managed labs listed.", {"labs": labs, "totals": totals})


def _labs_dir_from_config():
    from app.config import get_settings

    return get_settings().LABS_DIR


def _stop_or_wipe(lab_path: str, wipe: bool) -> dict:
    """Shared lifecycle action: stop (optionally wipe) every node."""
    from app.services.node_runtime_service import NodeRuntimeError

    labs_dir = _labs_dir_from_config()
    lab_file = _resolve_lab_file(labs_dir, lab_path)
    if lab_file is None:
        return _fail(f"Lab not found: {lab_path}", code=404)

    runtime = NodeRuntimeService()
    stopped: list[int] = []
    wiped: list[int] = []
    retained_by_node: dict[int, list] = {}
    failed: list[dict[str, Any]] = []
    # #701: a wiped QEMU node re-derives its disks from its image, so a
    # recorded layout leaves with the work directory.
    layouts_cleared: list[int] = []
    try:
        with lab_lock(lab_file.relative_to(labs_dir).as_posix(), labs_dir, create_parent=False):
            data = LabService.read_lab_json_static(
                lab_file.relative_to(labs_dir).as_posix()
            )
            nodes = data.get("nodes") or {}
            lab_id = str(data.get("id", ""))
            for node_id_raw in sorted(nodes.keys()):
                node = nodes.get(node_id_raw)
                if not isinstance(node, dict):
                    continue
                try:
                    node_id = int(node_id_raw)
                except (TypeError, ValueError):
                    continue
                try:
                    status = int(node.get("status", 0) or 0)
                except (TypeError, ValueError):
                    status = 0
                if not wipe and status != 2:
                    continue
                if cluster_service.is_starting(lab_id, node_id) and (
                    wipe or cluster_registry.remote(lab_id, node_id) is None
                ):
                    failed.append({"node_id": node_id, "error": "The node is still starting."})
                    continue
                try:
                    if wipe:
                        summary = runtime.wipe_node(data, node_id)
                        wiped.append(node_id)
                        if (summary or {}).get("retained"):
                            retained_by_node[node_id] = summary["retained"]
                        extras = node.get("extras")
                        if (
                            str(node.get("type") or "") == "qemu"
                            and isinstance(extras, dict)
                            and extras.get("disks") is not None
                        ):
                            del extras["disks"]
                            layouts_cleared.append(node_id)
                    else:
                        runtime.stop_node(data, node_id)
                        stopped.append(node_id)
                except NodeRuntimeError as exc:
                    failed.append({"node_id": node_id, "error": str(exc)})
            if layouts_cleared:
                LabService.write_lab_json_static(
                    lab_file.relative_to(labs_dir).as_posix(), data
                )
    except LabLockTimeout:
        return _fail("Lab is busy; retry in a moment.", code=503)
    except FileNotFoundError:
        return _fail(f"Lab not found: {lab_path}", code=404)

    return _ok(
        "Lab wiped." if wipe else "Lab stopped.",
        {
            "lab": f"/{lab_file.relative_to(labs_dir).as_posix()}",
            "name": (data.get("meta") or {}).get("name"),
            "lab_id": lab_id,
            "stopped": stopped,
            "wiped": wiped,
            "retained_configs": retained_by_node,
            "failed": failed,
        },
    )


async def _audit_lab_action(event: str, result: dict, current_user: UserRead) -> dict:
    """#297: record a lab-wide stop/wipe once — and only once — it succeeded.

    Stopping a lab with nothing running touches no node, so it is not an
    event worth a row; a node that *refused* still is (it is in ``failed``).
    """
    outcome = result.get("data") or {}
    acted_on = any(outcome.get(key) for key in ("stopped", "wiped", "failed"))
    if result.get("code") == 200 and acted_on:
        await audit_service.record(
            event,
            actor=current_user.username,
            target_type="lab",
            target_id=outcome.get("lab"),
            target_name=outcome.get("name"),
            lab_path=outcome.get("lab"),
            lab_name=outcome.get("name"),
            detail={
                key: outcome.get(key)
                for key in ("stopped", "wiped", "failed", "retained_configs")
                if key != "retained_configs" or outcome.get(key)
            },
        )
    return result


async def _lab_action(
    event: str, lab_path: str, wipe: bool, current_user: UserRead, db: AsyncSession,
) -> dict:
    if current_user.role != "admin":
        return _fail("Admin role required.", code=403)
    try:
        await cluster_service.require_state(db)
    except ClusterError as exc:
        return exc.envelope()
    # #331: the action waits for the lab lock and stops every node, both of
    # which block, so it runs in a worker thread rather than on the event loop.
    result, cancelled = await run_mutation(_stop_or_wipe, lab_path, wipe=wipe)
    if cluster_registry.dirty:
        await cluster_service.flush(db)
    outcome = result.get("data") or {}
    if outcome.get("stopped") or outcome.get("wiped"):
        forget_passwords_later(outcome["lab_id"], outcome["stopped"] + outcome["wiped"])
    return await notify_after_mutation(_audit_lab_action(event, result, current_user), cancelled)


@router.post("/{lab_path:path}/stop", summary="Stop every node in a lab", description="Administrators only.")
async def stop_lab(
    lab_path: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _lab_action("lab.stop", lab_path, False, current_user, db)


@router.post("/{lab_path:path}/wipe", summary="Stop every node in a lab and delete its runtime files",
            description="Administrators only.")
async def wipe_lab(
    lab_path: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _lab_action("lab.wipe", lab_path, True, current_user, db)


# ----------------------------------------------------------------------
# Node management (#263): every node across labs with live usage.
# ----------------------------------------------------------------------
def _launcher_url(lab_path: str, node_id: int) -> str:
    """Console launcher for a running node (#514).

    The endpoint mints a fresh Guacamole session per request and 307s to
    the client URL, so a browser tab opened on it lands in a live console.
    """
    quoted = quote(lab_path.strip("/"), safe="/")
    return f"/api/labs/{quoted}/nodes/{node_id}/html5"


@nodes_router.get("", summary="Cross-lab node inventory")
async def list_managed_nodes(
    state: str = "running",
    lab: str = "",
    template: str = "",
    node_type: str = "",
    current_user: UserRead = Depends(get_current_user),
):
    """Cross-lab node inventory with live usage from the runtime registry.

    ``state`` filters running|stopped|all (default running); ``lab`` matches
    the lab file name, ``template`` the node template, ``node_type`` the
    runtime kind (qemu/docker/iol/dynamips). Admin-only: this view spans
    every lab regardless of folder tenancy.
    """
    if current_user.role != "admin":
        return _fail("Admin role required.", code=403)

    labs_dir = _labs_dir_from_config()
    runtime = NodeRuntimeService()

    state_norm = state.strip().lower()
    if state_norm not in {"running", "stopped", "all"}:
        return _fail("state must be one of running|stopped|all.")
    lab_needle = lab.strip().lower()
    template_needle = template.strip().lower()
    type_needle = node_type.strip().lower()

    rows: list[dict[str, Any]] = []
    if labs_dir.exists():
        for lab_file in sorted(iter_lab_json_files(labs_dir)):
            try:
                data = json.loads(lab_file.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            lab_id = str(data.get("id", "")).strip()
            if not lab_id:
                continue
            try:
                lab_path = f"/{lab_file.relative_to(labs_dir).as_posix()}"
            except ValueError:
                continue
            lab_name = str((data.get("meta") or {}).get("name") or lab_file.stem)
            if lab_needle and lab_needle not in lab_file.name.lower() and lab_needle not in lab_name.lower():
                continue
            nodes = data.get("nodes")
            if not isinstance(nodes, dict):
                continue
            for node_id_raw, node in nodes.items():
                if not isinstance(node, dict):
                    continue
                if template_needle and template_needle not in str(node.get("template", "")).lower():
                    continue
                if type_needle and type_needle not in str(node.get("type", "")).lower():
                    continue
                try:
                    node_id = int(node_id_raw)
                except (TypeError, ValueError):
                    continue
                if "lab_file" in inspect.signature(runtime.enrich_node).parameters:
                    enriched = runtime.enrich_node(lab_id, node_id, node, lab_file=lab_file)
                else:
                    enriched = runtime.enrich_node(lab_id, node_id, node)
                status = int(enriched.get("status", 0) or 0)
                is_running = status == 2
                if state_norm == "running" and not is_running:
                    continue
                if state_norm == "stopped" and is_running:
                    continue
                rows.append(
                    {
                        "lab_path": lab_path,
                        "lab_name": lab_name,
                        "node_id": node_id,
                        "name": str(node.get("name") or f"node-{node_id}"),
                        "type": str(node.get("type") or ""),
                        "template": str(node.get("template") or ""),
                        "image": str(node.get("image") or ""),
                        "status": status,
                        "state": "running" if is_running else "stopped",
                        # #436: placement read model from enrich_node; null
                        # for nodes the cluster does not track (standalone).
                        # ``status`` stays last-known while unknown/reserved;
                        # ``runtime_state`` tells the truth.
                        "assigned_host_id": enriched.get("assigned_host_id"),
                        "assigned_host_name": enriched.get("assigned_host_name"),
                        "runtime_state": enriched.get("runtime_state"),
                        "runtime_error": enriched.get("runtime_error"),
                        "console": str(node.get("console") or ""),
                        # #514 — the launcher endpoint mints a fresh Guacamole
                        # session per click; http/https launch via
                        # /external-console.
                        "url": (
                            _launcher_url(lab_path, node_id)
                            if is_running and str(node.get("console") or "").strip().lower() not in {"http", "https"}
                            else None
                        ),
                        "cpu_allocated": node.get("cpu"),
                        "ram_allocated_mb": node.get("ram"),
                        "cpu_usage": enriched.get("cpu_usage", 0),
                        "ram_usage": enriched.get("ram_usage", 0),
                        "disk_usage": enriched.get("disk_usage", 0),
                    }
                )

    totals = {
        "nodes": len(rows),
        "running": sum(1 for row in rows if row["state"] == "running"),
        "cpu_allocated": sum(int(row.get("cpu_allocated") or 0) for row in rows),
        "ram_allocated_mb": sum(int(row.get("ram_allocated_mb") or 0) for row in rows),
    }
    return _ok("Managed nodes listed.", {"nodes": rows, "totals": totals})
