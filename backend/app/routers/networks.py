# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Per-resource /networks endpoints (US-063 + US-064).

These endpoints replace/augment the legacy ones in ``routers.labs``. They are
registered under the same prefix; the legacy ones remain in place but are
shadowed for the verbs they share. PATCH is new and does not collide with the
legacy PUT.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict

from fastapi import APIRouter, Body, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers.labs import LAB_ACCESS, _can_open_lab
from app.schemas.network import (
    NATCloudValidate,
    NetworkConfigValidate,
    NetworkCreate,
    NetworkSharingUpdate,
    NetworkUpdate,
)
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.cluster import networks as cluster_networks
from app.services.cluster.protocol import ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.host_net import HostNetBridgeOwnershipError
from app.services.lab_service import LEGACY_SCHEMA_ERROR, LabService
from app.services.network_info_service import build_network_info
from app.services.network_service import (
    LINUX_BRIDGE_TYPE,
    NAT_CLOUD_TYPE,
    NetworkServiceError,
    declared_service_host,
    network_service,
)


router = APIRouter(prefix="/api/labs", tags=["networks"], responses=COMMON_RESPONSES)
_logger = logging.getLogger("nova-ve.networks")


def _cluster_error_response(exc: ClusterError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content=exc.envelope())


async def _preflight_remote_owner(
    lab_path: str,
    data: dict,
    network_type: str,
    config: dict,
    *,
    network_id: int | None,
    current_user: UserRead,
) -> None:
    """Check uplink and subnet on a service host other than the controller's."""
    network = (data.get("networks") or {}).get(str(network_id)) or {}
    owner = declared_service_host(network) or str(config.get("service_host_id") or "")
    if (
        not owner
        or owner == cluster_registry.local_id
        or network_type not in (NAT_CLOUD_TYPE, LINUX_BRIDGE_TYPE)
        or config.get("shared_cloud_id")
        or config.get("shared_network_id")
    ):
        return
    normalized = await asyncio.to_thread(
        network_service.validate_network_config,
        lab_path,
        network_type,
        config,
        network_id=network_id,
        can_open=lambda other: _can_open(current_user, other),
    )
    await cluster_networks.preflight_service_host(
        str(data.get("id") or ""), int(network_id or 0), normalized, network_type, network
    )


async def _applied(operation) -> dict | None:
    """The saved change stands; a host failure is reported next to it."""
    try:
        return await operation
    except Exception:  # noqa: BLE001 - the background cycle retries
        _logger.warning("cluster network update failed", exc_info=True)
        return {
            "applied": False,
            "reason": "network_unavailable",
            "message": "The change is saved but could not be applied to the hosts yet.",
        }


def _with_cluster(body: dict, cluster: dict | None) -> dict:
    return body if cluster is None else {**body, "cluster": cluster}


def _legacy_schema_response(lab_path: str) -> dict:
    return {
        "code": 422,
        "status": "fail",
        "message": LEGACY_SCHEMA_ERROR,
        "lab_path": lab_path,
    }


def _read_lab_or_error(lab_path: str):
    from app.services.lab_service import LabService

    try:
        return LabService.read_lab_json_static(lab_path), None
    except ValueError as exc:
        message = str(exc)
        if message.startswith(LEGACY_SCHEMA_ERROR):
            return None, JSONResponse(status_code=200, content=_legacy_schema_response(lab_path))
        raise
    except FileNotFoundError:
        return None, JSONResponse(
            status_code=200,
            content={
                "code": 404,
                "status": "fail",
                "message": "Lab does not exist (60038).",
            },
        )


def _can_open(user: UserRead, lab_path: str) -> bool:
    return _can_open_lab(user, lab_path)


@router.get("/{lab_path:path}/networks", dependencies=[LAB_ACCESS],
          summary="List networks",
          description=(
              "`include_hidden` also returns implicit networks and networks with "
              "`visibility: false`."
          ),
)
async def list_networks(
    lab_path: str,
    include_hidden: bool = Query(default=False),
    current_user: UserRead = Depends(get_current_user),
):
    data, err = _read_lab_or_error(lab_path)
    if err is not None:
        return err

    return {
        "code": 200,
        "status": "success",
        "message": "Successfully listed networks (60004).",
        "data": network_service.list_networks(lab_path, include_hidden=include_hidden),
    }


@router.post("/{lab_path:path}/networks", dependencies=[LAB_ACCESS],
          summary="Create a network",
          description="Answers `201` on success and `409` on a conflict.")
async def create_network(
    lab_path: str,
    request: NetworkCreate,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    data, err = _read_lab_or_error(lab_path)
    if err is not None:
        return err

    try:
        await _preflight_remote_owner(
            lab_path, data, request.type,
            request.config.model_dump(exclude_none=True) if request.config else {},
            network_id=None, current_user=current_user,
        )
        payload = await network_service.create_network(
            lab_path,
            request.model_dump(),
            # Same audience as the NAT-Cloud inventory in /api/system/clouds.
            allow_unshared_clouds=current_user.role == "admin",
            can_open=lambda other: _can_open(current_user, other),
        )
    except HostNetBridgeOwnershipError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "code": 409,
                "status": "fail",
                "message": str(exc),
            },
        )
    except NetworkServiceError as exc:
        body: Dict[str, Any] = {
            "code": exc.code,
            "status": "fail",
            "message": exc.message,
        }
        body.update(exc.extra)
        return JSONResponse(status_code=exc.code, content=body)
    except ClusterError as exc:
        return _cluster_error_response(exc)
    # #297: the lab was read before the network existed — pass its record.
    await audit_service.record(
        "network.create",
        actor=current_user.username,
        **audit_service.network_context(data, payload, lab_path),
    )
    cluster = await _applied(cluster_networks.apply_edit(db, lab_path, int(payload["id"])))
    return JSONResponse(
        status_code=201,
        content=_with_cluster({
            "code": 201,
            "status": "success",
            "message": "Network created successfully.",
            "network": payload,
            # #248: post-write revision for the editor's next If-Match write.
            "revision": LabService.read_meta_revision_static(lab_path),
        }, cluster),
    )


@router.post("/{lab_path:path}/networks/validate-nat-cloud", dependencies=[LAB_ACCESS], summary="Validate a NAT-Cloud configuration")
async def validate_nat_cloud_config(
    lab_path: str,
    request: NATCloudValidate,
    current_user: UserRead = Depends(get_current_user),
):
    data, err = _read_lab_or_error(lab_path)
    if err is not None:
        return err
    try:
        await _preflight_remote_owner(
            lab_path, data, NAT_CLOUD_TYPE, request.config,
            network_id=request.network_id, current_user=current_user,
        )
        normalized = await asyncio.to_thread(
            network_service.validate_nat_cloud_config,
            lab_path,
            request.config,
            network_id=request.network_id,
            can_open=lambda other: _can_open(current_user, other),
        )
    except NetworkServiceError as exc:
        body: Dict[str, Any] = {
            "code": exc.code,
            "status": "fail",
            "message": exc.message,
        }
        body.update(exc.extra)
        return JSONResponse(status_code=exc.code, content=body)
    except ClusterError as exc:
        return _cluster_error_response(exc)
    return {
        "code": 200,
        "status": "success",
        "data": {"config": normalized},
    }


@router.post("/{lab_path:path}/networks/validate-config", dependencies=[LAB_ACCESS], summary="Validate a network configuration")
async def validate_network_config(
    lab_path: str,
    request: NetworkConfigValidate,
    current_user: UserRead = Depends(get_current_user),
):
    """Settings a create (or, with ``network_id``, an edit) would store (#325)."""
    data, err = _read_lab_or_error(lab_path)
    if err is not None:
        return err
    try:
        await _preflight_remote_owner(
            lab_path, data, request.type, request.config,
            network_id=request.network_id, current_user=current_user,
        )
        normalized = await asyncio.to_thread(
            network_service.validate_network_config,
            lab_path,
            request.type,
            request.config,
            network_id=request.network_id,
            can_open=lambda other: _can_open(current_user, other),
        )
    except NetworkServiceError as exc:
        return _service_error_response(exc)
    except ClusterError as exc:
        return _cluster_error_response(exc)
    return {"code": 200, "status": "success", "data": {"config": normalized}}


@router.delete("/{lab_path:path}/networks/{network_id}", dependencies=[LAB_ACCESS])
async def delete_network(
    lab_path: str,
    network_id: int,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    data, err = _read_lab_or_error(lab_path)
    if err is not None:
        return err

    try:
        await network_service.delete_network(lab_path, network_id)
    except NetworkServiceError as exc:
        if current_user.role != "admin" and "references" in exc.extra:
            return JSONResponse(status_code=exc.code, content={
                "code": exc.code, "status": "fail",
                "message": "Cannot delete a network used by another lab.",
            })
        body: Dict[str, Any] = {
            "code": exc.code,
            "status": "fail",
            "message": exc.message,
        }
        body.update(exc.extra)
        return JSONResponse(status_code=exc.code, content=body)

    # #297: describe the network while it is still in the pre-delete read.
    await audit_service.record(
        "network.delete",
        actor=current_user.username,
        **audit_service.network_context(data, network_id, lab_path),
    )

    removed = (data.get("networks") or {}).get(str(network_id)) or {}
    cluster = await _applied(
        cluster_networks.apply_delete(db, str(data.get("id") or ""), network_id, removed)
    )
    return _with_cluster({
        "code": 200,
        "status": "success",
        "message": "Network deleted successfully.",
        # #248: post-write revision for the editor's next If-Match write.
        "revision": LabService.read_meta_revision_static(lab_path),
    }, cluster)


@router.patch("/{lab_path:path}/networks/{network_id}", dependencies=[LAB_ACCESS], summary="Update a network")
async def patch_network(
    lab_path: str,
    network_id: int,
    request: NetworkUpdate,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    data, err = _read_lab_or_error(lab_path)
    if err is not None:
        return err

    try:
        stored = (data.get("networks") or {}).get(str(network_id))
        if stored is not None and request.config is not None:
            await _preflight_remote_owner(
                lab_path, data, request.type or str(stored.get("type") or LINUX_BRIDGE_TYPE),
                request.config, network_id=network_id, current_user=current_user,
            )
        payload, event_type = await network_service.patch_network(
            lab_path,
            network_id,
            request.model_dump(exclude_unset=True),
            can_open=lambda other: _can_open(current_user, other),
        )
    except NetworkServiceError as exc:
        body: Dict[str, Any] = {
            "code": exc.code,
            "status": "fail",
            "message": exc.message,
        }
        body.update(exc.extra)
        return JSONResponse(status_code=exc.code, content=body)
    except ClusterError as exc:
        return _cluster_error_response(exc)

    # #297: ``data`` still holds the pre-patch network record. A patch that
    # changed nothing is not an event worth a row. The event describes the
    # network as it is now, so the payload is layered over the old record.
    previous = data.get("networks", {}).get(str(network_id)) or {}
    payload = payload if isinstance(payload, dict) else {}
    changes = audit_service.field_changes(dict(previous), payload)
    if changes:
        await audit_service.record(
            "network.update",
            actor=current_user.username,
            **audit_service.network_context(
                data, {**previous, **payload}, lab_path, detail={"changes": changes}
            ),
        )

    cluster = None
    if request.config is not None or request.type is not None:
        # #436: settings saved here reach a cross-host network's hosts only
        # through convergence.
        cluster = await _applied(cluster_networks.apply_edit(db, lab_path, network_id))
    return _with_cluster({
        "code": 200,
        "status": "success",
        "message": "Network updated successfully.",
        "event": event_type,
        "network": payload,
        # #248: post-write revision for the editor's next If-Match write.
        "revision": LabService.read_meta_revision_static(lab_path),
    }, cluster)


def _service_error_response(exc: NetworkServiceError) -> JSONResponse:
    body: Dict[str, Any] = {"code": exc.code, "status": "fail", "message": exc.message}
    body.update(exc.extra)
    return JSONResponse(status_code=exc.code, content=body)


@router.get("/{lab_path:path}/networks/{network_id}/info", dependencies=[LAB_ACCESS], summary="Live network info")
async def get_network_info(
    lab_path: str,
    network_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    """Everything the info panel shows for one network (#318).

    Read-only. Combines the stored record with live host state, and degrades
    field by field when the bridge, DHCP server or lease file is absent.
    """
    _data, err = _read_lab_or_error(lab_path)
    if err is not None:
        return err
    try:
        info = await asyncio.to_thread(
            build_network_info,
            lab_path,
            network_id,
            lambda other: _can_open(current_user, other),
        )
    except NetworkServiceError as exc:
        return _service_error_response(exc)
    return {
        "code": 200,
        "status": "success",
        "message": "Network details loaded.",
        "data": info,
    }


@router.put("/{lab_path:path}/networks/{network_id}/sharing", dependencies=[LAB_ACCESS], summary="Offer or withdraw a network for sharing")
async def set_network_sharing(
    lab_path: str,
    network_id: int,
    request: NetworkSharingUpdate,
    current_user: UserRead = Depends(get_current_user),
):
    """Offer a network to other labs, or stop offering it (#319)."""
    data, err = _read_lab_or_error(lab_path)
    if err is not None:
        return err
    try:
        payload, changed = await network_service.set_sharing(lab_path, network_id, request.shared)
    except NetworkServiceError as exc:
        if current_user.role != "admin" and "references" in exc.extra:
            return JSONResponse(status_code=exc.code, content={
                "code": exc.code, "status": "fail",
                "message": "Cannot stop sharing a network used by another lab.",
            })
        return _service_error_response(exc)
    if changed:
        await audit_service.record(
            "network.update",
            actor=current_user.username,
            **audit_service.network_context(
                data,
                payload,
                lab_path,
                detail={"changes": {"shared": {"from": not request.shared, "to": request.shared}}},
            ),
        )
    return {
        "code": 200,
        "status": "success",
        "message": (
            "Network is now shared with other labs."
            if request.shared
            else "Network is no longer shared."
        ),
        "network": payload,
        # #248: post-write revision for the editor's next If-Match write.
        "revision": LabService.read_meta_revision_static(lab_path),
    }


@router.post("/{lab_path:path}/runtime/reconcile", dependencies=[LAB_ACCESS], summary="Reconcile host bridges with the lab's networks")
async def reconcile_runtime(
    lab_path: str,
    current_user: UserRead = Depends(get_current_user),
):
    """Idempotently ensure host bridges for every network in the lab.

    Called by the canvas on lab open so labs restored from static JSON
    or labs whose bridges were lost (host reboot, manual removal) find
    their host state already provisioned by the time the user starts a
    node or creates a link.

    #277: the walk shells out to the privileged helper per host op, which
    is far too slow to run on the event loop — a node-dense lab froze
    every concurrent request for ~30s. It runs in a worker thread; all
    state it touches is guarded by threading locks (lab_lock, the runtime
    registry mutex, the per-node runtime mutex).
    """
    data, err = _read_lab_or_error(lab_path)
    if err is not None:
        return err

    def reconcile():
        from app.services.node_runtime_service import NodeRuntimeService

        summary = network_service.ensure_lab_bridges(lab_path)
        summary.update(NodeRuntimeService().legacy_docker_nodes(data))
        return summary

    summary = await asyncio.to_thread(reconcile)
    return {
        "code": 200,
        "status": "success",
        "message": "Runtime reconciliation completed.",
        "data": summary,
    }
