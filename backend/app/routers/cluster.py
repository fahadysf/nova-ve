# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Compute host administration and placement choices (#436)."""

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_admin, get_current_user
from app.openapi import COMMON_RESPONSES
from app.schemas.user import UserRead
from app.services.cluster import hosts as host_rules
from app.services.cluster import networks as cluster_networks
from app.services.cluster.protocol import HOST_LIMIT, ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service

router = APIRouter(prefix="/api/cluster", tags=["cluster"], responses=COMMON_RESPONSES)


def cluster_error_handler(_request: Request, exc: ClusterError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content=exc.envelope())


def _ok(data=None, message: str = "OK") -> dict:
    return {"code": 200, "status": "success", "message": message, "data": data}


class EnrollmentCreate(BaseModel):
    name: str = Field(default="", max_length=128)


class AgentEnrollment(BaseModel):
    """Sent by a joining agent; every field is covered by ``proof``."""

    model_config = ConfigDict(extra="forbid", strict=True)

    token_id: str = Field(max_length=32)
    csr: str = Field(max_length=4096)
    name: str = Field(max_length=253)
    address: str = Field(max_length=253)
    port: int
    tunnel_port: int
    underlay_interface: str = Field(max_length=32)
    proof: str = Field(max_length=64)


async def _inventory(db: AsyncSession) -> None:
    await cluster_service.ensure_local_host(db)
    # Without peers the background cycle has nothing to keep fresh for us.
    for host_id, host in list(cluster_registry.hosts.items()):
        if host["is_local"] and host_rules.is_stale(host):
            await cluster_service.refresh_host(db, host_id)


def _sorted_hosts() -> list[dict]:
    return sorted(cluster_registry.hosts.values(), key=lambda h: (not h["is_local"], h["name"], h["id"]))


@router.get("/hosts", summary="List compute hosts")
async def list_hosts(
    _admin: UserRead = Depends(get_current_admin), db: AsyncSession = Depends(get_db),
):
    await _inventory(db)
    return _ok({
        "hosts": [host_rules.public_view(h) for h in _sorted_hosts()],
        "limit": HOST_LIMIT,
        "cluster_enabled": cluster_registry.enabled,
        "pending_enrollments": await cluster_service.pending_enrollments(db),
    })


async def _host_detail(db: AsyncSession, host_id: str) -> dict:
    host = cluster_service._host(host_id)
    return {
        **host_rules.public_view(host),
        "dependencies": await cluster_service.dependencies(db, host_id),
    }


@router.get("/hosts/{host_id}", summary="Compute host diagnostics and dependencies")
async def get_host(
    host_id: str, _admin: UserRead = Depends(get_current_admin), db: AsyncSession = Depends(get_db),
):
    await _inventory(db)
    return _ok(await _host_detail(db, host_id))


@router.post("/hosts/{host_id}/check", summary="Retry a host's readiness checks")
async def check_host(
    host_id: str, _admin: UserRead = Depends(get_current_admin), db: AsyncSession = Depends(get_db),
):
    await cluster_service.ensure_local_host(db)
    cluster_service._host(host_id)
    await cluster_service.refresh_host(db, host_id)
    return _ok(await _host_detail(db, host_id))


@router.post("/hosts/{host_id}/drain", summary="Stop new placements on a host")
async def drain_host(
    host_id: str, admin: UserRead = Depends(get_current_admin), db: AsyncSession = Depends(get_db),
):
    return _ok(await cluster_service.set_drained(db, host_id, True, actor=admin.username), "Host drained.")


@router.post("/hosts/{host_id}/resume", summary="Make a drained host eligible again")
async def resume_host(
    host_id: str, admin: UserRead = Depends(get_current_admin), db: AsyncSession = Depends(get_db),
):
    return _ok(await cluster_service.set_drained(db, host_id, False, actor=admin.username), "Host resumed.")


@router.delete("/hosts/{host_id}", summary="Remove a compute host with no dependencies")
async def delete_host(
    host_id: str, admin: UserRead = Depends(get_current_admin), db: AsyncSession = Depends(get_db),
):
    await cluster_service.remove_host(db, host_id, actor=admin.username)
    return _ok(message="Host removed.")


@router.post("/enrollment", summary="Create a one-time host enrollment command")
async def create_enrollment(
    request: Request,
    body: EnrollmentCreate | None = None,
    admin: UserRead = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    # Behind the reverse proxy the forwarded headers describe the public URL.
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    netloc = request.headers.get("host") or request.url.netloc
    return _ok(await cluster_service.create_enrollment(
        db, actor=admin.username, name=body.name if body else "", controller_url=f"{scheme}://{netloc}",
    ))


@router.delete("/enrollment/{enrollment_id}", summary="Cancel an unused enrollment command")
async def cancel_enrollment(
    enrollment_id: str,
    admin: UserRead = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    await cluster_service.cancel_enrollment(db, enrollment_id, actor=admin.username)
    return _ok(message="Enrollment cancelled.")


@router.post("/enroll", summary="Join a compute agent using a one-time token")
async def enroll(body: AgentEnrollment, db: AsyncSession = Depends(get_db)):
    return _ok(await cluster_service.complete_enrollment(db, body.model_dump()))


@router.get("/placement", summary="Compute hosts a node can be placed on")
async def placement(
    node_type: str = Query(default="", alias="type", max_length=16),
    image: str = Query(default="", max_length=255),
    template: str = Query(default="", max_length=128),
    cpu: float = Query(default=1, ge=0),
    ram: int = Query(default=1024, ge=0),
    _user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _inventory(db)
    node = {"type": node_type, "image": image, "template": template}
    local_image = (
        await cluster_service._agent_has_image(cluster_registry.local_id, node)
        if node_type and image else {"present": True}
    )
    choices = []
    for host in _sorted_hosts():
        reasons = host_rules.ineligibility(host, kind=node_type, cpu=cpu, ram_mb=ram)
        if node_type and image and not local_image.get("present") and not reasons:
            if not (await cluster_service._agent_has_image(host["id"], node)).get("present"):
                reasons.append({
                    "reason": "missing_image",
                    "message": f"{host['name']}: image {image!r} is not available.",
                })
        choices.append({
            **host_rules.public_view(host, detail=False),
            "eligible": not reasons, "reasons": reasons,
        })
    return _ok({
        "hosts": choices, "cluster_enabled": cluster_registry.enabled, "limit": HOST_LIMIT,
        "network_support": cluster_networks.support(), "service_host_id": cluster_registry.local_id,
    })


@router.get("/status", summary="Cluster totals and per-host measurements")
async def cluster_status(
    _user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    await _inventory(db)
    views = []
    totals = dict.fromkeys(
        ("cpu_capacity", "cpu_reserved", "ram_total_mb", "ram_used_mb", "ram_capacity_mb",
         "ram_reserved_mb", "disk_total_mb", "disk_free_mb", "running_nodes"), 0,
    )
    reporting = 0
    for host in _sorted_hosts():
        view = host_rules.public_view(host, detail=False)
        stale = host_rules.is_stale(host)
        view.update(stale=stale, sample_time=(host.get("report") or {}).get("sample_time"),
                    last_seen=host.get("last_seen"), version=(host.get("report") or {}).get("version"))
        views.append(view)
        # A stale or missing sample never contributes to a total.
        if not stale:
            reporting += 1
            for key in totals:
                totals[key] += view["resources"].get(key) or 0
    return _ok({
        "totals": totals, "hosts_reporting": reporting, "hosts_total": len(views),
        "hosts": views, "limit": HOST_LIMIT, "cluster_enabled": cluster_registry.enabled,
    })
