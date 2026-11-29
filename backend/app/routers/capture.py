# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Lab-scoped cluster views: interface capture and network health (#436)."""

import asyncio

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.cluster import ClusterNetworkRecord
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers.labs import LAB_ACCESS, _read_lab_data, _scoped_lab_path
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.cluster import hosts as host_rules
from app.services.cluster import networks as cluster_networks
from app.services.cluster.protocol import ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.cluster.relay import cancel_on_disconnect
from app.services.cluster.service import cluster_service

router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)


def _fail(status: int, reason: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"code": status, "status": "fail", "reason": reason, "message": message},
    )


@router.post(
    "/{lab_path:path}/nodes/{node_id}/interfaces/{interface_index}/capture",
    dependencies=[LAB_ACCESS],
    summary="Capture packets on one node interface and download the PCAP",
    description=(
        "The node must be running; its host interface is resolved from the live "
        "runtime record. TAP-backed interfaces only (QEMU, IOL, Dynamips). Query "
        "limits with default, minimum and maximum: `duration_s` 10 / 1 / 60, "
        "`max_bytes` 8388608 / 4096 / 16777216, `max_packets` 10000 / 1 / "
        "100000, `snaplen` 65535 / 64 / 65535; an out-of-range value is refused "
        "with status 400. The capture is held in memory (no file is written) and "
        "a host runs at most two captures at once. `X-Capture-Stop-Reason` and "
        "`X-Capture-Packets` in the response say why it ended and how many "
        "packets it holds."
    ),
    response_class=Response,
)
async def capture(
    request: Request,
    lab_path: str,
    node_id: int,
    interface_index: int,
    duration_s: int | None = Query(default=None),
    max_bytes: int | None = Query(default=None),
    max_packets: int | None = Query(default=None),
    snaplen: int | None = Query(default=None),
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        scoped_path = _scoped_lab_path(current_user, lab_path, treat_as_absolute=True)
        data = _read_lab_data(scoped_path)
    except PermissionError:
        return _fail(403, "access_denied", "Access denied.")
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return _fail(404, "lab_missing", "Lab does not exist (60038).")
    if str(node_id) not in (data.get("nodes") or {}):
        return _fail(404, "node_missing", "Node does not exist.")
    limits = {
        key: value for key, value in (
            ("duration_s", duration_s), ("max_bytes", max_bytes),
            ("max_packets", max_packets), ("snaplen", snaplen),
        ) if value is not None
    }
    async def audit(outcome: str, **detail) -> None:
        await audit_service.record(
            "node.capture", actor=current_user.username,
            **audit_service.node_context(
                data, node_id, scoped_path,
                detail={"interface_index": interface_index, "outcome": outcome, **detail},
            ),
        )

    try:
        await cluster_service.require_state(db)
        # Release the database connection for the length of the capture.
        await db.rollback()
        result = await cancel_on_disconnect(
            request, cluster_service.capture(data, node_id, interface_index, limits)
        )
    except ClusterError as exc:
        await audit("refused", reason=exc.reason)
        return JSONResponse(status_code=exc.status, content=exc.envelope())
    except asyncio.CancelledError:
        await audit("cancelled")
        raise
    await audit("captured", bytes=len(result["pcap"]))
    return Response(
        result["pcap"], media_type="application/vnd.tcpdump.pcap",
        headers={
            # A remote host's header names arrive lower-cased.
            **{
                name: value for name, value in result["headers"].items()
                if name.lower() not in ("content-disposition", "cache-control")
            },
            "Content-Disposition": f'attachment; filename="{result["filename"]}"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get(
    "/{lab_path:path}/network-runtime",
    dependencies=[LAB_ACCESS],
    summary="Cross-host membership, MTU and health of a lab's networks",
)
async def network_runtime(
    lab_path: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        data = _read_lab_data(_scoped_lab_path(current_user, lab_path, treat_as_absolute=True))
    except PermissionError:
        return _fail(403, "access_denied", "Access denied.")
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return _fail(404, "lab_missing", "Lab does not exist (60038).")
    await cluster_service.load(db)
    result = []
    for key, network in (data.get("networks") or {}).items():
        uid = cluster_networks.network_uid(str(data.get("id")), int(key), network)[0]
        record = await db.get(ClusterNetworkRecord, uid)
        if record is None:
            continue
        observed = {}
        for host_id in record.participants or []:
            host = cluster_registry.hosts.get(host_id)
            sample = (record.observed or {}).get(host_id) or {}
            # Without a live management connection the last result proves nothing.
            fresh = host is not None and not host_rules.is_stale(host)
            fresh = fresh and sample.get("reason") not in ("lab_unresolved", "converge_failed")
            observed[host_id] = {
                "name": cluster_registry.host_name(host_id),
                "health": ("ready" if sample.get("ready") else "degraded") if fresh and sample else "unknown",
                "observation": sample,
            }
        result.append({
            "network_id": int(key), "network_uid": uid, "scope": "cross_host", "vni": record.vni,
            "mtu": record.mtu, "service_host_id": record.service_host_id,
            "participants": record.participants, "deleting": record.deleting, "hosts": observed,
        })
    return {"code": 200, "status": "success", "message": "Network runtime fetched.",
            "data": {"networks": result}}
