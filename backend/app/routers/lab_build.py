"""Create a complete, stopped lab from an authored design (#439)."""

import asyncio
import hashlib
import json
import logging
import os
import uuid
from functools import partial
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, JsonValue, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_safe_build_nodes
from app.openapi import COMMON_RESPONSES
from app.routers.labs import _can_open_lab, _new_lab_filename
from app.schemas.lab import LabMetaCreate
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.async_utils import notify_after_mutation, wait_for_mutation
from app.services.cluster import networks as cluster_networks
from app.services.cluster.protocol import ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.host_net import HostNetError, HostNetInstanceIdMissing
from app.services.lab_build_nodes import BuildNodeSpec, build_nodes
from app.services.lab_build_store import persist_lab_build
from app.services.lab_build_wiring import BuildLink, BuildNetwork, build_wiring
from app.services.lab_service import LabService, _empty_lab_json, _lab_file_path, _labs_dir, _validate_lab_membership_path
from app.services.network_service import LINUX_BRIDGE_TYPE, NAT_CLOUD_TYPE, declared_service_host
from app.services.ws_hub import ws_hub

logger = logging.getLogger(__name__)
MAX_BUILD_BYTES = 1024 * 1024
# Total time for asking service hosts about their networks. The lab-creation
# locks wait only 5 seconds for each other, so this must stay short.
SERVICE_HOST_PREFLIGHT_SECONDS = 15.0


class BuildRoute(APIRoute):
    """Bound the JSON body before decoding it, including chunked uploads."""

    def get_route_handler(self):
        dispatch = super().get_route_handler()

        async def handle_design(request):
            try:
                return await dispatch(request)
            except RequestValidationError as exc:
                # Report field locations without echoing opaque configs or invalid
                # non-finite numbers back through the JSON response serializer.
                errors = [{"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
                          for error in exc.errors()]
                return JSONResponse(status_code=422, content={"detail": errors})

        return handle_design

    async def handle(self, scope, receive, send):
        received = 0

        async def bounded_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BUILD_BYTES:
                raise HTTPException(status_code=413, detail="Lab design exceeds 1 MiB.")
            return message

        await super().handle(scope, bounded_receive, send)


router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES, route_class=BuildRoute)
BuildMode = Literal["validate", "apply"]


class LabDestination(LabMetaCreate):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=255)
    linkwidth: str = Field(default="1", max_length=8)
    scripttimeout: int = Field(default=300, ge=-(2**31), lt=2**31)
    countdown: int = Field(default=0, ge=-(2**31), lt=2**31)

    @field_validator("*")
    @classmethod
    def valid_metadata(cls, value):
        if isinstance(value, str) and "\x00" in value:
            raise ValueError("Lab metadata cannot contain a null character.")
        return value


class Viewport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x: FiniteFloat = 0
    y: FiniteFloat = 0
    zoom: FiniteFloat = Field(default=1, ge=0.1, le=2)


class CanvasDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid")
    link_style: Literal["orthogonal", "bezier", "straight"] = "orthogonal"


class LabBuild(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    lab: LabDestination
    nodes: list[BuildNodeSpec] = Field(default_factory=list, max_length=200)
    networks: list[BuildNetwork] = Field(default_factory=list, max_length=200)
    links: list[BuildLink] = Field(default_factory=list, max_length=200)
    viewport: Viewport = Field(default_factory=Viewport)
    defaults: CanvasDefaults = Field(default_factory=CanvasDefaults)

    # Existing lab migration preserves these opaque authored JSON collections.
    textobjects: list[JsonValue] = Field(default_factory=list)
    lineobjects: list[JsonValue] = Field(default_factory=list)
    pictures: list[JsonValue] = Field(default_factory=list)
    tasks: list[JsonValue] = Field(default_factory=list)
    configsets: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_operation_count(self):
        if len(self.nodes) + len(self.networks) + len(self.links) > 200:
            raise ValueError("A build accepts up to 200 node, network and link definitions combined.")
        return self


class BuildTarget(BaseModel):
    id: str | None = None
    filename: str
    path: str


class BuildReferences(BaseModel):
    nodes: dict[str, int]
    networks: dict[str, int]
    links: dict[str, list[str]]


class ResourceEstimate(BaseModel):
    cpu: int
    ram_mb: int


class BuildResult(BaseModel):
    mode: BuildMode
    lab: BuildTarget
    revision: int | None
    refs: BuildReferences
    resources: ResourceEstimate
    provisioning: Literal["deferred"]
    replayed: bool


class BuildResponse(BaseModel):
    code: int
    status: Literal["success"] = "success"
    data: BuildResult


def _assemble(design: LabBuild, user: UserRead) -> tuple[dict, dict]:
    meta = design.lab.model_dump(exclude={"path", "filename"})
    data = _empty_lab_json(str(uuid.uuid4()), meta)
    data.update(design.model_dump(include={"textobjects", "lineobjects", "pictures", "tasks", "configsets"}))
    data["viewport"] = design.viewport.model_dump()
    if "viewport" in design.model_fields_set:
        meta["viewport_authored"] = True
    data["defaults"] = design.defaults.model_dump()
    nodes = build_nodes(data, design.nodes)
    networks, links = build_wiring(
        data, design.networks, design.links, nodes,
        allow_unshared_clouds=user.role == "admin",
        can_open=partial(_can_open_lab, user),
    )
    resources = ResourceEstimate(
        cpu=sum(node["cpu"] for node in data["nodes"].values()),
        ram_mb=sum(node["ram"] for node in data["nodes"].values()),
    )
    return data, {"refs": {"nodes": nodes, "networks": networks, "links": links},
                  "resources": resources.model_dump()}


async def _preflight_service_hosts(data: dict) -> None:
    """Ask each remote service host whether it can serve its network (#436).

    Network creation does this before saving; a build must not accept a design
    that creation would refuse. Runs once, on the assembled lab, and only
    contacts hosts other than the controller's. The probes run together under
    one deadline: they happen while the lab-creation locks are held, which a
    host that never answers must not keep.
    """
    local = cluster_registry.local_id
    if local is None:
        return
    probes = {}
    for network in data["networks"].values():
        config = network["config"]
        owner = declared_service_host(network)
        if (
            owner and owner != local and network["type"] in (NAT_CLOUD_TYPE, LINUX_BRIDGE_TYPE)
            and not config.get("shared_cloud_id") and not config.get("shared_network_id")
        ):
            probes[asyncio.ensure_future(cluster_networks.preflight_service_host(
                data["id"], network["id"], config, network["type"], network
            ))] = owner
    if not probes:
        return
    try:
        done, pending = await asyncio.wait(
            probes, timeout=SERVICE_HOST_PREFLIGHT_SECONDS, return_when=asyncio.FIRST_EXCEPTION
        )
    finally:
        for probe in probes:
            probe.cancel()
    for probe in done:
        if not probe.cancelled() and probe.exception() is not None:
            raise probe.exception()
    if pending:
        names = ", ".join(sorted({cluster_registry.host_name(probes[probe]) for probe in pending}))
        raise ClusterError(
            "service_host_unreachable",
            f"{names}: no answer within {SERVICE_HOST_PREFLIGHT_SECONDS:g} seconds. "
            "Retry when the service host is reachable.",
            status=503,
        )


def _failure(code: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=code, content={"code": code, "status": "fail", "message": message})


@router.post("/build", response_model=BuildResponse, responses={201: {"model": BuildResponse}})
async def build_lab(
    design: LabBuild,
    response: Response,
    request: Request,
    mode: BuildMode = "validate",
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=128, pattern=r"^[!-~]+$")] = None,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Validate or create a complete lab. Apply leaves the nodes stopped."""
    replayed = False
    try:
        filename = _new_lab_filename(current_user, design.lab)
        require_safe_build_nodes(request, design.nodes)
        credential = getattr(request.state, "api_token", None)
        if credential is not None:
            if not credential.permits_lab(filename):
                raise PermissionError("Access denied.")
            # Joined networks may mutate IPAM in a different lab. A scoped
            # credential must never use the account's wider rights for that.
            elevated = "admin" in credential.scopes and credential.lab_prefix is None
            for network in design.networks:
                config = network.config
                external = network.type == "bridge_cloud" or (
                    config is not None and (config.shared_network_id or config.shared_cloud_id)
                )
                if external and not elevated:
                    raise PermissionError("This credential cannot attach external networks.")
        # labs.filename is VARCHAR(255); the adjacent lock adds five bytes
        # to the last filesystem component.
        if len(filename) > 255 or any(len(os.fsencode(part)) > 255 for part in (filename + ".lock").split("/")):
            raise ValueError("lab.filename: the destination exceeds the supported path length")
        _validate_lab_membership_path(filename)
        path = _lab_file_path(filename)
        if path.is_dir() or any(parent.exists() and not parent.is_dir()
                                for parent in path.parents if parent.is_relative_to(_labs_dir())):
            raise FileExistsError("Incompatible destination.")
        # Preserve omission (for example an inherited secondary console differs
        # from an explicit null) and reject non-finite values even in opaque JSON.
        encoded = json.dumps(
            design.model_dump(by_alias=True, exclude_unset=True),
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
        assemble = partial(_assemble, design, current_user)
        if mode == "validate":
            if LabService.file_exists(filename) or await LabService(db).get_lab_by_filename(filename):
                raise FileExistsError("A lab already exists at the requested path.")
            data, result = await asyncio.to_thread(assemble)
            await _preflight_service_hosts(data)
            lab = BuildTarget(filename=filename, path="/" + filename)
            revision = None
        else:
            digest = hashlib.sha256(encoded.encode()).hexdigest()
            (result, replayed), cancelled = await wait_for_mutation(asyncio.create_task(
                persist_lab_build(db, owner=current_user.username, filename=filename,
                                  request_digest=digest, idempotency_key=idempotency_key, assemble=assemble,
                                  preflight=_preflight_service_hosts)
            ))
            lab = BuildTarget(id=result["id"], path=result["path"], filename=result["filename"])
            revision = result["revision"]
            if not replayed:
                await notify_after_mutation(_announce_build(current_user, design, filename, revision), cancelled)
            elif cancelled:
                raise asyncio.CancelledError
    except (HostNetError, HostNetInstanceIdMissing):
        logger.exception("Network inventory unavailable during lab build")
        return _failure(503, "Unable to verify host networking. Retry when the network service is available.")
    except ClusterError as exc:
        return _failure(exc.status, exc.message)
    except PermissionError:
        return _failure(403, "Access denied.")
    except (FileExistsError, NotADirectoryError, IsADirectoryError):
        return _failure(409, "The destination already exists or the idempotency key conflicts with a previous build.")
    except ValueError as exc:
        return _failure(422, str(exc))

    status = 201 if mode == "apply" and not replayed else 200
    response.status_code = status
    return BuildResponse(code=status, data=BuildResult(
        mode=mode, lab=lab, revision=revision, refs=result["refs"],
        resources=result["resources"], replayed=replayed, provisioning="deferred",
    ))


async def _announce_build(user: UserRead, design: LabBuild, filename: str, revision: int):
    await audit_service.record(
        "lab.create", actor=user.username, target_type="lab", target_id="/" + filename,
        target_name=design.lab.name, lab_path="/" + filename, lab_name=design.lab.name,
        detail={"via": "build", "node_definitions": len(design.nodes),
                "network_definitions": len(design.networks), "link_definitions": len(design.links)},
    )
    await ws_hub.publish(filename, "topology_updated", {"revision": revision})
