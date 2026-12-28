# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Moving or renaming a lab needs its nodes stopped and takes its placements along (#782).

The caller holds the lock that covers the change from the check until the
placements have followed, so no start can land in between.
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.cluster.protocol import ACTIVE_STATES, ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service
from app.services.node_runtime_service import NodeRuntimeService

_logger = logging.getLogger("nova-ve.lab_relocation")

_NAMED_NODES = 10


def relocation_lab_id(data: dict | None, row_id: object) -> str:
    """The id a lab's runtime is keyed by: the file's, else the registered row's."""
    return str((data or {}).get("id") or row_id or "").strip()


def _may_be_running(runtime: NodeRuntimeService, lab_id: str, node_id: int) -> bool:
    if cluster_service.is_starting(lab_id, node_id):
        return True
    entry = cluster_registry.get(lab_id, node_id)
    if entry and entry["state"] in ACTIVE_STATES and (
        entry["state"] != "running" or cluster_registry.target(entry) != cluster_registry.local_id
    ):
        return True
    return runtime.node_may_be_running(lab_id, node_id)


def _running_nodes(labs: list[tuple[str, dict | None, str | None]]) -> list[dict]:
    runtime = None
    running: list[dict] = []
    for path, data, row_id in labs:
        lab_id = relocation_lab_id(data, row_id)
        if not lab_id:
            if cluster_registry.holds_lab_path(path):
                raise ClusterError(
                    "host_unknown_state",
                    f"The lab file /{path} cannot be read, and compute hosts still hold its "
                    "nodes. Repair the file first; nothing was changed.",
                    status=409,
                )
            continue
        runtime = runtime or NodeRuntimeService()
        nodes = (data or {}).get("nodes")
        nodes = nodes if isinstance(nodes, dict) else {}
        node_ids = {int(i) for i in nodes if str(i).isdecimal()}
        node_ids |= runtime.lab_runtime_node_ids(lab_id)
        node_ids |= cluster_registry.lab_node_ids(lab_id)
        node_ids |= cluster_service.starting_node_ids(lab_id)
        for node_id in sorted(node_ids):
            if _may_be_running(runtime, lab_id, node_id):
                node = nodes.get(str(node_id))
                name = node.get("name") if isinstance(node, dict) else None
                running.append(
                    {"lab": f"/{path}", "node_id": node_id, "name": str(name or f"node {node_id}")}
                )
    return running


async def require_labs_stopped(labs: list[tuple[str, dict | None, str | None]]) -> None:
    """Refuse unless every node of the labs is proven stopped.

    Each lab is (relative path, parsed lab file or None, registered row id or None).
    """
    running = await asyncio.to_thread(_running_nodes, labs)
    if not running:
        return
    # The names go in the message: not every client is given ``data``.
    names = ", ".join(f"{node['name']} ({node['lab']})" for node in running[:_NAMED_NODES])
    if len(running) > _NAMED_NODES:
        names += f" and {len(running) - _NAMED_NODES} more"
    raise ClusterError(
        "lab_running",
        f"Stop these nodes first: {names}. Nothing was changed.",
        status=409,
        data={"nodes": running},
    )


async def follow_moved_labs(db: AsyncSession, moved: list[tuple[str, str, str]]) -> None:
    """Point the placements of relocated labs at them.

    Each lab is (lab id, old relative path, new relative path).

    A failed flush expires the session's ORM objects: copy what is needed first.
    """
    changed = [cluster_registry.relocate_lab(*lab) for lab in moved]
    if not any(changed):
        return
    try:
        await cluster_service.flush(db)
    except Exception:  # noqa: BLE001 - the files have moved; the rows stay queued
        _logger.warning("placements of a moved lab were not saved", exc_info=True)
