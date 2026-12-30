"""Revision-bound atomic edits to a lab that already exists (#438).

``POST /api/labs/{lab_path}/edits?mode=validate|apply`` takes one bounded
batch of removals, renames, node settings, layout, link appearance, plain-text
canvas notes, template nodes, plain L2 bridges and links. A link addresses new
objects by a batch alias and existing ones by id.
Validate drafts the batch against one snapshot and writes nothing. Apply
re-checks the batch under the lab's membership lock against the file as it is,
saves it as one revision, and audits and publishes once. Nodes are added
stopped; nothing is changed on the host here. A removal is accepted only when
no host holds anything of what goes; settings, managed networks and teardown
are refused: use the granular node, network and link routes.

Two reads support authoring: ``GET .../auto-layout`` proposes positions as such
a batch without saving anything, and ``GET .../annotations`` lists the notes.
"""

import asyncio
import json
import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_safe_build_nodes
from app.openapi import COMMON_RESPONSES
from app.routers.lab_build import (
    BuildMode,
    BuildReferences,
    BuildRoute,
    BuildTarget,
    ResourceEstimate,
)
from app.routers.labs import LAB_ACCESS, _lab_revision, _existing_lab_path
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.async_utils import notify_after_mutation
from app.services.cluster.protocol import ClusterError
from app.services.cluster.service import cluster_service
from app.services.host_net import HostNetError, HostNetInstanceIdMissing
from app.services.lab_annotations import Annotation, AnnotationDiff, read_annotations
from app.services.lab_auto_layout import LayoutOptions, preview_layout
from app.services.lab_edits import (
    CanvasEditBatch, EditError, EditOutcome, LabEditBatch, LinkAppearanceField, apply_edit, read_lab, validate_edit,
)
from app.services.lab_service import LabIdExhaustedError, _validate_lab_membership_path
from app.services.resource_quota import ResourceQuotaError, resource_quota_service
from app.services.ws_hub import ws_hub

logger = logging.getLogger(__name__)
# The audit writer replaces a longer detail with a stub; stay under it.
MAX_AUDIT_DETAIL_CHARS = 12000
EditMode = BuildMode


class EditRoute(BuildRoute):
    """The build route's 1 MiB body bound, with every refusal of the request carrying a reason."""

    def get_route_handler(self):
        # FastAPI's own dispatch, not the build's: the two refusals of the
        # request itself are reported here, each with its reason.
        dispatch = super(BuildRoute, self).get_route_handler()

        async def handle_edit(request):
            try:
                return await dispatch(request)
            except RequestValidationError as exc:
                # Report field locations without echoing opaque values back.
                errors = [{"loc": error["loc"], "msg": error["msg"], "type": error["type"]} for error in exc.errors()]
                read = request.method == "GET"
                return JSONResponse(status_code=422, content={
                    "code": 422, "status": "fail", "reason": "invalid_request" if read else "invalid_batch",
                    "message": "Invalid request." if read else "Invalid edit batch.", "detail": errors,
                })
            except HTTPException as exc:
                if exc.status_code != 413:
                    raise
                return _failure(413, "The edit batch exceeds 1 MiB.", "too_large")

        return handle_edit


router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES, route_class=EditRoute)


class EditAdded(BaseModel):
    nodes: list[int]
    networks: list[int]
    links: list[str]


class EditRenamed(BaseModel):
    kind: Literal["node", "network"]
    id: int
    from_: str | None = Field(alias="from")
    to: str | None


class EditMoved(BaseModel):
    nodes: list[int]
    networks: list[int]


class EditNodeChange(BaseModel):
    node_id: int
    node: str
    field: str
    before: Any = None
    after: Any = None


class EditInterfaceChange(EditNodeChange):
    index: int


class EditLinkAppearanceChange(BaseModel):
    link_id: str
    field: LinkAppearanceField
    # A stored value may predate validation of these fields.
    before: Any = None
    after: str | None


class EditRestartRequired(BaseModel):
    """A running node that was given settings which apply when it next starts."""

    node_id: int
    node: str
    fields: list[str]


class EditRemovedNode(BaseModel):
    id: int
    name: str


class EditRemovedNetwork(EditRemovedNode):
    implicit: bool


class EditRemovedLink(BaseModel):
    id: str
    from_: dict[str, int] = Field(alias="from")
    to: dict[str, int]


class EditRemoved(BaseModel):
    """What goes. ``implicit`` marks the hidden bridge of a removed node-to-node link."""

    nodes: list[EditRemovedNode] = Field(default_factory=list)
    networks: list[EditRemovedNetwork] = Field(default_factory=list)
    links: list[EditRemovedLink] = Field(default_factory=list)


class EditDiff(BaseModel):
    """What the batch changes. Only real changes are listed."""

    added: EditAdded
    # Defaulted: a receipt saved before removals existed has no such key.
    removed: EditRemoved = Field(default_factory=EditRemoved)
    renamed: list[EditRenamed]
    moved: EditMoved
    viewport: dict[str, float] | None
    defaults: dict[str, str] | None
    # Defaulted for receipts saved before notes existed, as ``removed`` is.
    annotations: AnnotationDiff = Field(default_factory=AnnotationDiff)
    # Defaulted for receipts saved before node settings existed.
    changed: list[EditNodeChange] = Field(default_factory=list)
    interfaces_changed: list[EditInterfaceChange] = Field(default_factory=list)
    restart_required: list[EditRestartRequired] = Field(default_factory=list)


class EditResult(BaseModel):
    mode: EditMode
    lab: BuildTarget
    revision: int | None = None
    base_revision: int
    refs: BuildReferences
    diff: EditDiff
    resources: ResourceEstimate
    lab_resources: ResourceEstimate
    provisioning: Literal["deferred"]
    replayed: bool


class CanvasEditDiff(EditDiff):
    # Omit this extension on ordinary edits and receipts saved without it.
    link_appearance: list[EditLinkAppearanceChange] | None = Field(default=None, exclude_if=lambda value: value is None)


class CanvasEditResult(EditResult):
    diff: CanvasEditDiff


class EditResponse(BaseModel):
    code: int
    status: Literal["success"] = "success"
    data: CanvasEditResult


class EditFailure(BaseModel):
    """A refusal: a stable ``reason`` and, for a stale revision, the current one."""

    code: int
    status: Literal["fail"] = "fail"
    reason: str
    message: str
    revision: int | None = None
    path: str | None = None
    node_id: int | None = None
    interface_index: int | None = None
    suggested_mac: str | None = None
    lab_path: str | None = None


def _failure(code: int, message: str, reason: str, **extra) -> JSONResponse:
    return JSONResponse(
        status_code=code, content={"code": code, "status": "fail", "reason": reason, "message": message, **extra},
    )


def _audit_detail(outcome: EditOutcome, batch: LabEditBatch) -> dict:
    """What one applied batch did, small enough for the audit writer to keep."""
    result = outcome.result
    diff = result["diff"]
    removed = diff.get("removed") or {}
    detail = {
        "via": "edits", "lab_id": result["lab"]["id"],
        "revision_before": batch.expected_revision, "revision": result["revision"],
        "added": diff["added"], "renamed": diff["renamed"], "moved": diff["moved"],
        "canvas": [key for key in ("viewport", "defaults") if diff.get(key)],
    }
    if any(removed.values()):
        detail["removed"] = removed
    if batch.settings:
        # Counts only: the values are node configuration, not part of the trail.
        detail["settings"] = {
            "nodes": len({change["node_id"] for change in diff.get("changed") or []}),
            "fields": len(diff.get("changed") or []),
            "interfaces": len(diff.get("interfaces_changed") or []),
            "restart_required": len(diff.get("restart_required") or []),
        }
    if "link_appearance" in diff:
        changes = diff["link_appearance"]
        detail["link_appearance"] = {
            "links": len({change["link_id"] for change in changes}), "fields": len(changes),
        }
    notes = diff.get("annotations") or {}
    if any(notes.values()):
        # Ids only: note text is lab content, not part of the trail.
        detail["annotations"] = {change: [note["id"] for note in items] for change, items in notes.items()}
    if len(json.dumps(detail, default=str)) > MAX_AUDIT_DETAIL_CHARS:
        # Long names in a large batch: which objects were renamed still fits.
        detail["renamed"] = [{"kind": change["kind"], "id": change["id"]} for change in diff["renamed"]]
        if "removed" in detail:
            detail["removed"] = {kind: [item["id"] for item in items] for kind, items in removed.items()}
    return detail


async def _announce(user: UserRead, filename: str, batch: LabEditBatch, outcome: EditOutcome) -> None:
    """One audit row and one event for the one revision that was written."""
    revision = outcome.result["revision"]
    await audit_service.record(
        "lab.edit", actor=user.username, target_type="lab", target_id="/" + filename,
        target_name=outcome.lab_name, lab_path="/" + filename, lab_name=outcome.lab_name,
        detail=_audit_detail(outcome, batch),
    )
    # Every canvas treats this as "take a fresh snapshot".
    await ws_hub.publish(filename, "topology_updated", {"revision": revision})


async def _owner_limits(db: AsyncSession, filename: str, batch: LabEditBatch) -> tuple[int, int] | None:
    """The lab owner's per-node cpu and ram limits, read only when the batch can change them."""
    if not batch.add.nodes and not any("cpu" in s.model_fields_set or "ram" in s.model_fields_set for s in batch.settings):
        return None
    try:
        return await resource_quota_service.owner_limits(db, filename)
    except ResourceQuotaError as exc:
        raise EditError(409, "quota_unresolved", f"{exc} Nothing was changed.") from exc


@router.post(
    "/{lab_path:path}/edits", dependencies=[LAB_ACCESS], response_model=EditResponse,
    responses={201: {"model": EditResponse}, 409: {"model": EditFailure}, 412: {"model": EditFailure}},
)
async def edit_lab(
    lab_path: str,
    batch: CanvasEditBatch,
    request: Request,
    response: Response,
    mode: EditMode = "validate",
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=128, pattern=r"^[!-~]+$")] = None,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Validate or save one batch of up to 200 changes to an existing lab.

    Validate drafts the batch against one snapshot and writes nothing. Apply
    saves it as exactly one revision and reports the new one; nodes it adds
    are stopped and nothing is changed on the host. `settings` changes an
    existing node as `PUT /nodes/{id}` does: a running node takes cpu, ram and
    delay for its next start (listed under `restart_required`) and must be
    stopped for image, ethernet, the console modes and supported QEMU
    `launch_options`. Set an individual launch option to null to restore
    its template default. Existing raw QEMU flags that override the same
    option cause a `launch_option_conflict` refusal. `link_appearance` updates
    style, label or color on existing links and requires `expected_lab_id`.
    Omitted fields are kept, and explicit null clears them. Removals are explicit,
    refused for anything a host still holds, and for nodes and networks need a
    signed-in session. Send the reviewed body unchanged with an
    `Idempotency-Key` to recover a lost reply.
    """
    try:
        filename = _existing_lab_path(lab_path)
        require_safe_build_nodes(request, batch.add.nodes)
        credential = getattr(request.state, "api_token", None)
        if credential is not None and not credential.permits_lab(filename):
            raise PermissionError("Access denied.")
        # The granular node and network deletes are session-only for tokens;
        # a batch must not be a way around that. Link removal is not.
        if credential is not None and (batch.remove.nodes or batch.remove.networks):
            return _failure(
                403, "Removing a node or network needs a signed-in session.", "session_required",
            )
        if batch.remove.count():
            await cluster_service.require_state(db)
        if_match = request.headers.get("if-match")
        if_match = if_match.strip().strip('"') if if_match is not None else None
        limits = await _owner_limits(db, filename, batch)
        if mode == "validate":
            outcome = await validate_edit(filename, batch, user=current_user, if_match=if_match, limits=limits)
        else:
            # The save runs to its end even if the caller goes away mid-write.
            outcome, cancelled = await apply_edit(
                filename, batch, user=current_user, idempotency_key=idempotency_key, if_match=if_match,
                limits=limits,
            )
            if not outcome.replayed:
                await notify_after_mutation(_announce(current_user, filename, batch, outcome), cancelled)
            elif cancelled:
                raise asyncio.CancelledError
        replayed = outcome.replayed
    except EditError as exc:
        return _failure(exc.status, exc.message, exc.reason, **exc.extra)
    except ClusterError as exc:
        return _failure(exc.status, exc.message, exc.reason)
    except (HostNetError, HostNetInstanceIdMissing):
        logger.exception("Network inventory unavailable during a lab edit")
        return _failure(503, "Unable to verify host networking. Retry when the network service is available.", "host_net_unavailable")
    except LabIdExhaustedError as exc:
        return _failure(exc.code, exc.message, "ids_exhausted")
    except PermissionError:
        return _failure(403, "Access denied.", "access_denied")

    status = 200 if mode == "validate" or replayed else 201
    response.status_code = status
    return EditResponse(code=status, data=CanvasEditResult(
        mode=mode, replayed=replayed, **outcome.result,
    ))


class AutoLayout(BaseModel):
    """A proposal. ``batch`` goes unchanged to the edit route; ``null`` when nothing would move."""

    lab: BuildTarget
    revision: int
    changed: bool
    objects: int
    moved: int
    batch: dict[str, Any] | None


class AutoLayoutResponse(BaseModel):
    code: int
    status: Literal["success"] = "success"
    data: AutoLayout


class LabAnnotations(BaseModel):
    lab: BuildTarget
    revision: int
    annotations: list[Annotation]
    #: Other text object records, kept as they are and not editable here.
    unsupported: int
    editable: bool


class LabAnnotationsResponse(BaseModel):
    code: int
    status: Literal["success"] = "success"
    data: LabAnnotations


def _readable_lab(request: Request, user: UserRead, lab_path: str) -> str:
    """The lab's filename, if both the account and any token may open it."""
    filename = _existing_lab_path(lab_path)
    credential = getattr(request.state, "api_token", None)
    if credential is not None and not credential.permits_lab(filename):
        raise PermissionError("Access denied.")
    _validate_lab_membership_path(filename)
    return filename


async def _read_view(request: Request, user: UserRead, lab_path: str, view):
    try:
        filename = _readable_lab(request, user, lab_path)
        live = await asyncio.to_thread(read_lab, filename)
        return await asyncio.to_thread(view, live, filename)
    except EditError as exc:
        return _failure(exc.status, exc.message, exc.reason, **exc.extra)
    except PermissionError:
        return _failure(403, "Access denied.", "access_denied")


@router.get(
    "/{lab_path:path}/auto-layout", dependencies=[LAB_ACCESS], response_model=AutoLayoutResponse,
    responses={422: {"model": EditFailure}},
)
async def auto_layout(
    lab_path: str,
    request: Request,
    options: Annotated[LayoutOptions, Query()],
    current_user: UserRead = Depends(get_current_user),
):
    """Propose a tidy arrangement of a lab's nodes and visible networks. Saves nothing.

    The reply carries an edit batch pinned to the lab's id and revision. Review
    it with `POST .../edits?mode=validate` and save it with `mode=apply`.
    """

    def view(live, filename):
        return AutoLayoutResponse(code=200, data=AutoLayout(**preview_layout(live, options, filename=filename)))

    return await _read_view(request, current_user, lab_path, view)


@router.get(
    "/{lab_path:path}/annotations", dependencies=[LAB_ACCESS], response_model=LabAnnotationsResponse,
    responses={422: {"model": EditFailure}},
)
async def lab_annotations(
    lab_path: str,
    request: Request,
    current_user: UserRead = Depends(get_current_user),
):
    """List a lab's plain-text canvas notes. Change them with an edit batch."""

    def view(live, filename):
        return LabAnnotationsResponse(code=200, data=LabAnnotations(
            lab={"id": str(live.get("id") or ""), "path": "/" + filename, "filename": filename},
            revision=_lab_revision(live), **read_annotations(live),
        ))

    return await _read_view(request, current_user, lab_path, view)
