"""Revision-bound atomic edits to a lab that already exists (#438).

``POST /api/labs/{lab_path}/edits?mode=validate|apply`` takes one bounded
batch: renames, layout, and template nodes, plain L2 bridges and links that
address new objects by a batch alias and existing ones by id. Validate drafts
the batch against one snapshot and writes nothing. Apply re-checks the batch
under the lab's membership lock against the file as it is, saves it as one
revision, and audits and publishes once. Nodes are added stopped; nothing is
done on the host here. Removals, rewiring, settings and managed networks are
out of scope and refused: use the granular node, network and link routes.
"""

import asyncio
import json
import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.dependencies import get_current_user, require_safe_build_nodes
from app.openapi import COMMON_RESPONSES
from app.routers.lab_build import (
    BuildMode,
    BuildReferences,
    BuildRoute,
    BuildTarget,
    ResourceEstimate,
)
from app.routers.labs import LAB_ACCESS, _scoped_lab_path
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.async_utils import notify_after_mutation
from app.services.host_net import HostNetError, HostNetInstanceIdMissing
from app.services.lab_edits import EditError, EditOutcome, LabEditBatch, apply_edit, validate_edit
from app.services.lab_service import LabIdExhaustedError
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
                return JSONResponse(status_code=422, content={
                    "code": 422, "status": "fail", "reason": "invalid_batch",
                    "message": "Invalid edit batch.", "detail": errors,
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


class EditDiff(BaseModel):
    """What the batch changes. Only real changes are listed."""

    added: EditAdded
    renamed: list[EditRenamed]
    moved: EditMoved
    viewport: dict[str, float] | None
    defaults: dict[str, str] | None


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


class EditResponse(BaseModel):
    code: int
    status: Literal["success"] = "success"
    data: EditResult


class EditFailure(BaseModel):
    """A refusal: a stable ``reason`` and, for a stale revision, the current one."""

    code: int
    status: Literal["fail"] = "fail"
    reason: str
    message: str
    revision: int | None = None
    path: str | None = None
    node_id: int | None = None
    lab_path: str | None = None


def _failure(code: int, message: str, reason: str, **extra) -> JSONResponse:
    return JSONResponse(
        status_code=code, content={"code": code, "status": "fail", "reason": reason, "message": message, **extra},
    )


def _audit_detail(outcome: EditOutcome, batch: LabEditBatch) -> dict:
    """What one applied batch did, small enough for the audit writer to keep."""
    result = outcome.result
    diff = result["diff"]
    detail = {
        "via": "edits", "lab_id": result["lab"]["id"],
        "revision_before": batch.expected_revision, "revision": result["revision"],
        "added": diff["added"], "renamed": diff["renamed"], "moved": diff["moved"],
        "canvas": [key for key in ("viewport", "defaults") if diff.get(key)],
    }
    if len(json.dumps(detail, default=str)) > MAX_AUDIT_DETAIL_CHARS:
        # Long names in a large batch: which objects were renamed still fits.
        detail["renamed"] = [{"kind": change["kind"], "id": change["id"]} for change in diff["renamed"]]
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


@router.post(
    "/{lab_path:path}/edits", dependencies=[LAB_ACCESS], response_model=EditResponse,
    responses={201: {"model": EditResponse}, 409: {"model": EditFailure}, 412: {"model": EditFailure}},
)
async def edit_lab(
    lab_path: str,
    batch: LabEditBatch,
    request: Request,
    response: Response,
    mode: EditMode = "validate",
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=128, pattern=r"^[!-~]+$")] = None,
    current_user: UserRead = Depends(get_current_user),
):
    """Validate or save one batch of up to 200 changes to an existing lab.

    Validate drafts the batch against one snapshot and writes nothing. Apply
    saves it as exactly one revision and reports the new one; nodes it adds
    are stopped and nothing is done on the host. Send the reviewed body
    unchanged with an `Idempotency-Key` to recover a lost reply.
    """
    try:
        filename = _scoped_lab_path(current_user, lab_path, treat_as_absolute=True)
        require_safe_build_nodes(request, batch.add.nodes)
        credential = getattr(request.state, "api_token", None)
        if credential is not None and not credential.permits_lab(filename):
            raise PermissionError("Access denied.")
        if_match = request.headers.get("if-match")
        if_match = if_match.strip().strip('"') if if_match is not None else None
        if mode == "validate":
            outcome = await validate_edit(filename, batch, user=current_user, if_match=if_match)
        else:
            # The save runs to its end even if the caller goes away mid-write.
            outcome, cancelled = await apply_edit(
                filename, batch, user=current_user, idempotency_key=idempotency_key, if_match=if_match,
            )
            if not outcome.replayed:
                await notify_after_mutation(_announce(current_user, filename, batch, outcome), cancelled)
            elif cancelled:
                raise asyncio.CancelledError
        replayed = outcome.replayed
    except EditError as exc:
        return _failure(exc.status, exc.message, exc.reason, **exc.extra)
    except (HostNetError, HostNetInstanceIdMissing):
        logger.exception("Network inventory unavailable during a lab edit")
        return _failure(503, "Unable to verify host networking. Retry when the network service is available.", "host_net_unavailable")
    except LabIdExhaustedError as exc:
        return _failure(exc.code, exc.message, "ids_exhausted")
    except PermissionError:
        return _failure(403, "Access denied.", "access_denied")

    status = 200 if mode == "validate" or replayed else 201
    response.status_code = status
    return EditResponse(code=status, data=EditResult(
        mode=mode, replayed=replayed, **outcome.result,
    ))
