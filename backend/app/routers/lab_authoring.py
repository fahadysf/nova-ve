"""Whole-lab clone, and human-approved whole-lab deletion for token clients (#438).

``POST /api/labs/clone`` copies a lab's authored design to an explicit new
path. Both paths are authorised on every call, replays included.

A personal access token cannot delete a lab on its own. Holding ``labs:write``
lets it ask for a *draft* approval bound to the actor, the credential, the
canonical path, the lab's identity, revision, design and registration. The
account's signed-in user reads the effects and decides. The token then applies
the approval once. The binding is checked again inside the lock that covers the
deletion itself, so a lab that was edited or replaced at that path is never
deleted on an old approval. The token and its account are read again there too,
so authority lost since the request began deletes nothing.

Approvals live in the controller process, like node wipe approvals, and a
restart discards them.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.api_token import ApiToken
from app.models.user import User
from app.openapi import COMMON_RESPONSES
from app.routers import lab_operations as ops
from app.routers import labs
from app.routers.labs import LAB_ACCESS
from app.schemas.lab_operations import WipeDecision, WipeDecisionRequest
from app.schemas.user import UserRead
from app.services import audit_service
from app.services import lab_authoring as authoring
from app.services.api_tokens import lookup_pat
from app.services.async_utils import notify_after_mutation, wait_for_mutation
from app.services.cloud_inventory_service import SharedCloudReferenceError
from app.services.cluster.protocol import ClusterError
from app.services.host_net import HostNetError, HostNetInstanceIdMissing
from app.services.lab_lock import LabLockTimeout
from app.services.lab_paths import LabMembershipPathError
from app.services.lab_service import LabService, _lab_file_path
from app.services.shared_network_service import assert_no_external_members_for_scope
from app.services.ws_hub import ws_hub

_logger = logging.getLogger("nova-ve.lab_authoring")

APPROVAL_TTL_SECONDS = 600
WRITE_SCOPE = "labs:write"
_CATCH_ALL = "/api/labs/{lab_path:path}"

router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)


def _failure(code: int, reason: str, message: str, *, data: dict | None = None,
             headers: dict[str, str] | None = None, **extra: Any) -> JSONResponse:
    content: dict = {"code": code, "status": "fail", "reason": reason, "message": message, **extra}
    if data:
        content["data"] = data
    return JSONResponse(status_code=code, content=content, headers=headers)


def _refusal(exc: authoring.AuthoringError) -> JSONResponse:
    return _failure(exc.status, exc.reason, exc.message, data=exc.data)


def _busy() -> JSONResponse:
    return _failure(503, "lab_busy", "The lab is busy; nothing was changed. Retry in a moment.",
                    headers={"Retry-After": "2"})


def _token(request: Request) -> Any | None:
    """The personal access token behind the request, set by the auth dependency."""
    return getattr(request.state, "api_token", None)


def _authorized_path(principal: Any | None, raw_path: str) -> str:
    """Apply the token's write scope and path grant to a canonical filename."""
    path = authoring.canonical_lab_file(raw_path)
    if principal is not None:
        if WRITE_SCOPE not in principal.scopes:
            raise authoring.AuthoringError(403, "insufficient_scope", f"Token lacks the required scope: {WRITE_SCOPE}.")
        if not principal.permits_lab(path):
            raise authoring.AuthoringError(403, "access_denied", "Access denied.")
    return path


async def _authorize_lab(principal: Any | None, user: UserRead, raw_path: str, db: AsyncSession) -> str:
    path = _authorized_path(principal, raw_path)
    try:
        return await labs.authorize_lab_access(user, path, db)
    except labs.LabAccessDenied as exc:
        raise authoring.AuthoringError(403, "access_denied", "Access denied.") from exc


# ---- clone ----------------------------------------------------------------------


class LabRef(BaseModel):
    id: str
    filename: str
    path: str
    name: str


class CloneSource(BaseModel):
    path: str
    lab_id: str
    revision: int


class CloneResult(BaseModel):
    lab: LabRef
    revision: int
    source: CloneSource
    summary: dict[str, int]
    resources: dict[str, int]
    stripped: list[str]
    provisioning: Literal["deferred"] = "deferred"
    replayed: bool


class CloneResponse(BaseModel):
    code: int
    status: Literal["success"] = "success"
    data: CloneResult


async def _announce_clone(user: UserRead, result: dict) -> None:
    await audit_service.record(
        "lab.create", actor=user.username, target_type="lab", target_id=result["path"],
        target_name=result["name"], lab_path=result["path"], lab_name=result["name"],
        detail={"via": "clone", "source": result["source"], **result["summary"]},
    )
    await ws_hub.publish(result["filename"], "topology_updated", {"revision": result["revision"]})


@router.post("/clone", response_model=CloneResponse, status_code=201,
             responses={200: {"model": CloneResponse, "description": "Replay of an earlier clone."}})
async def clone_lab(
    body: authoring.CloneRequest,
    request: Request,
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=128, pattern=r"^[!-~]+$")] = None,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Copy a lab's authored design to a new path. The copy's nodes are stopped."""
    from app.routers import lab_build

    try:
        principal = _token(request)
        source = _authorized_path(principal, body.source)
        destination = _authorized_path(principal, body.destination)
        try:
            labs._scoped_lab_path(current_user, destination, treat_as_absolute=True)
        except PermissionError as exc:
            raise authoring.AuthoringError(403, "access_denied", "Access denied.") from exc
        allow_external = principal is None or ("admin" in principal.scopes and principal.lab_prefix is None)
        (result, replayed), cancelled = await wait_for_mutation(asyncio.create_task(authoring.clone_lab(
            db, body, user=current_user, source_path=source, destination_path=destination,
            allow_external=allow_external, idempotency_key=idempotency_key,
            preflight=lab_build._preflight_service_hosts,
        )))
    except authoring.AuthoringError as exc:
        return _refusal(exc)
    except LabLockTimeout:
        return _busy()
    except LabMembershipPathError:
        return _failure(403, "access_denied", "Access denied.")
    except (HostNetError, HostNetInstanceIdMissing):
        _logger.exception("Network inventory unavailable during lab clone")
        return _failure(503, "network_unavailable",
                        "Unable to verify host networking. Retry when the network service is available.")
    except ClusterError as exc:
        return _failure(exc.status, exc.reason, exc.message)

    if not replayed:
        await notify_after_mutation(_announce_clone(current_user, result), cancelled)
    elif cancelled:
        raise asyncio.CancelledError
    status = 200 if replayed else 201
    payload = CloneResponse(code=status, data=CloneResult(
        lab=LabRef(id=result["id"], filename=result["filename"], path=result["path"], name=result["name"]),
        revision=result["revision"], source=result["source"], summary=result["summary"],
        resources=result["resources"], stripped=result["stripped"], replayed=replayed,
    ))
    return JSONResponse(status_code=status, content=payload.model_dump())


# ---- delete approvals -------------------------------------------------------------


ApprovalState = Literal["pending", "approved", "denied", "expired", "stale", "applying", "applied"]


class DeleteNode(BaseModel):
    node_id: int
    name: str
    type: str
    template: str
    image: str
    observed: str


class DeleteOutcome(BaseModel):
    #: ``incomplete``: the delete started and did not finish.
    result: Literal["deleted", "incomplete"]
    lab_file_present: bool
    registration_present: bool | None
    message: str
    warnings: list[str] = Field(default_factory=list)


class DeleteApproval(BaseModel):
    id: str
    operation: Literal["lab_delete"] = "lab_delete"
    state: ApprovalState
    actor: str
    credential_id: str
    credential_name: str
    lab: str
    lab_id: str
    lab_name: str
    owner: str | None
    revision: int
    nodes: list[DeleteNode]
    network_count: int
    link_count: int
    effects: list[str]
    created_at: str
    expires_at: str
    decision: WipeDecision | None = None
    stale_reason: str | None = None
    outcome: DeleteOutcome | None = None


class DeleteApprovalRequest(BaseModel):
    """Optional preconditions on what the caller read before asking."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int | None = Field(default=None, ge=0)
    expected_lab_id: str | None = Field(default=None, min_length=1, max_length=255)


class DeleteApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: str = Field(min_length=1, max_length=128)


class DeleteApprovalResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: DeleteApproval


class DeleteApprovalListResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: dict[Literal["approvals"], list[DeleteApproval]]


@dataclass
class _Record:
    approval: DeleteApproval
    #: LABS_DIR-relative canonical path the approval was requested for.
    path: str
    fingerprint: str
    #: ``(row id, owner)`` of the registered lab, ``None`` for a file-only import.
    registration: tuple[str, str] | None
    expires_at: float
    token_id: str | None = None
    apply_status: int | None = None
    apply_body: dict | None = None
    finished_at: float | None = None


@functools.cache
def approvals():
    """This process's lab-delete approvals: bounded and expiring, as for wipes."""
    # Imported late: the labs router imports this module while it is loading.
    from app.routers.lab_approvals import ApprovalStore

    return ApprovalStore()


def _finish(record: _Record, state: str) -> None:
    record.approval.state = state  # type: ignore[assignment]
    record.finished_at = time.time()


def _iso(epoch: float) -> str:
    from app.routers.lab_approvals import _iso as iso

    return iso(epoch)


def _token_matches(record: _Record, principal: Any) -> bool:
    return record.approval.credential_id == principal.credential_id and (
        record.token_id is None or record.token_id == str(principal.id)
    )


def _registration(row: Any) -> tuple[str, str] | None:
    return None if row is None else (str(row.id), str(row.owner))


def _may_delete(user: UserRead, row: Any) -> bool:
    """The delete route's own rule: the owner or an admin; only an admin for an unregistered file."""
    return user.role == "admin" or (row is not None and row.owner == user.username)


def _binding_problem(record: _Record, data: dict, row: Any) -> str | None:
    """Why the lab no longer is what the person approved, or ``None``."""
    if str(data.get("id") or "").strip() != record.approval.lab_id:
        return "lab_identity"
    if authoring.lab_revision(data) != record.approval.revision:
        return "revision"
    if authoring.design_fingerprint(data) != record.fingerprint:
        return "design_changed"
    if _registration(row) != record.registration:
        return "registration_changed"
    return None


def _current_problem(record: _Record, row: Any) -> tuple[str | None, int | None]:
    try:
        path = labs._existing_lab_path(record.path)
        data = authoring.read_source(path)
    except (authoring.AuthoringError, ValueError, OSError, labs.LabAccessDenied):
        return "lab_unreadable", None
    problem = _binding_problem(record, data, row)
    return problem, None if problem in ("lab_identity", "registration_changed") else authoring.lab_revision(data)


async def _audit(event: str, record: _Record, actor: str, **detail: Any) -> None:
    approval = record.approval
    await audit_service.record(
        event, actor=actor, target_type="lab", target_id=approval.lab, target_name=approval.lab_name,
        lab_path=approval.lab, lab_name=approval.lab_name,
        detail={"operation": "lab_delete", "approval_id": approval.id,
                "credential_id": approval.credential_id, **detail},
    )


async def _stale(record: _Record, problem: str, actor: str, revision: int | None = None, *,
                 subject: str = "lab", audit: Any = _audit) -> JSONResponse:
    """The lab or folder is no longer what was approved: consume the approval without deleting."""
    data: dict[str, Any] = {"reason": problem}
    if revision is not None:
        data["current_revision"] = revision
    response = _failure(
        409, "approval_stale",
        f"The {subject} changed after this deletion was requested, so nothing was deleted. Request a new approval.",
        data=data, approval_id=record.approval.id,
    )
    record.approval.stale_reason = problem
    record.apply_status, record.apply_body = 409, json.loads(response.body)
    _finish(record, "stale")
    await audit("approval.stale", record, actor, reason=problem)
    return response


_CREDENTIAL_REQUIRED = (
    "Request and apply lab deletion approvals with the personal access token that will delete the lab. "
    "Nothing was changed."
)
_SESSION_REQUIRED = (
    "A lab deletion approval is decided by the account's signed-in user; a personal access token "
    "cannot list, approve or deny it."
)


@router.post("/{lab_path:path}/delete-approvals", dependencies=[LAB_ACCESS], status_code=201,
             response_model=DeleteApprovalResponse)
async def request_delete_approval(
    lab_path: str,
    request: Request,
    body: DeleteApprovalRequest,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Request a draft approval to delete exactly this lab, bound to the calling token."""
    principal = _token(request)
    if principal is None:
        return _failure(403, "credential_required", _CREDENTIAL_REQUIRED)
    user = principal.user
    try:
        path = await _authorize_lab(principal, user, lab_path, db)
        data = authoring.read_source(path)
        lab_id = str(data.get("id") or "").strip()
        if not lab_id or "/" in lab_id or "\\" in lab_id or lab_id in (".", ".."):
            raise authoring.AuthoringError(
                422, "lab_unidentified", "The lab file has no usable id, so it cannot be bound to an approval.",
            )
        revision = authoring.lab_revision(data)
        if body.expected_lab_id is not None and body.expected_lab_id != lab_id:
            raise authoring.AuthoringError(409, "lab_identity_changed", "A different lab now occupies this path.")
        if body.expected_revision is not None and body.expected_revision != revision:
            raise authoring.AuthoringError(
                412, "stale_revision", "The lab changed; read it again (stale revision).", revision=revision,
            )
        row = await LabService(db).get_lab_by_filename(path)
        if not _may_delete(user, row):
            raise authoring.AuthoringError(403, "access_denied", "Access denied.")
        await authoring.require_unique_identity(path, lab_id)
        await asyncio.to_thread(assert_no_external_members_for_scope, path)
        nodes = ops._nodes(data)
    except authoring.AuthoringError as exc:
        return _refusal(exc)
    except LabMembershipPathError:
        return _failure(403, "access_denied", "Access denied.")
    except SharedCloudReferenceError as exc:
        # The token is not told the other labs' paths.
        return _failure(409, "shared_network_in_use",
                        "Another lab uses a network this lab shares. Detach it before deleting.",
                        data={"references": len(exc.references)})

    observed = await ops._snapshot(ops.NodeRuntimeService(), lab_id, sorted(nodes))
    network_count = len(data.get("networks") or {})
    link_count = len(data.get("links") or [])
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    now = time.time()
    approval = DeleteApproval(
        id=secrets.token_urlsafe(24), state="pending",
        actor=user.username, credential_id=principal.credential_id,
        credential_name=str(getattr(principal, "name", "") or ""),
        lab="/" + path, lab_id=lab_id, lab_name=str(meta.get("name") or Path(path).stem),
        owner=None if row is None else str(row.owner), revision=revision,
        nodes=[DeleteNode(
            node_id=node_id, name=str(node.get("name") or f"node-{node_id}"),
            type=str(node.get("type") or ""), template=str(node.get("template") or ""),
            image=str(node.get("image") or ""), observed=str(observed[node_id]["state"]),
        ) for node_id, node in sorted(nodes.items())],
        network_count=network_count, link_count=link_count,
        effects=authoring.deletion_effects(
            path, nodes=len(nodes), networks=network_count, links=link_count, registered=row is not None,
        ),
        created_at=_iso(now), expires_at=_iso(now + APPROVAL_TTL_SECONDS),
    )
    record = _Record(
        approval=approval, path=path, fingerprint=authoring.design_fingerprint(data),
        registration=_registration(row), expires_at=now + APPROVAL_TTL_SECONDS,
        token_id=str(principal.id) if getattr(principal, "id", None) is not None else None,
    )
    from app.routers.lab_approvals import ApprovalsFull

    try:
        approvals().add(record)
    except ApprovalsFull:
        return _failure(503, "approvals_full", "Too many deletion approvals are waiting. Retry shortly.",
                        headers={"Retry-After": "30"})
    await _audit("approval.requested", record, approval.actor, revision=revision,
                 expires_at=approval.expires_at, nodes=len(nodes))
    return DeleteApprovalResponse(code=201, data=approval, message=(
        "Approval requested. A signed-in user of this account must approve it before the token can apply it."
    ))


@router.get("/{lab_path:path}/delete-approvals/{approval_id}",
            response_model=DeleteApprovalResponse)
async def get_delete_approval(
    lab_path: str,
    approval_id: str,
    request: Request,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Read one deletion approval and its outcome. Only its token or the account's session."""
    record = approvals().get(approval_id)
    principal = _token(request)
    allowed = record is not None and record.path == lab_path.strip("/") and (
        _token_matches(record, principal) and record.approval.actor == principal.user.username
        if principal is not None else current_user.username == record.approval.actor
    )
    if not allowed:
        return _failure(404, "approval_unknown", "No such approval.")
    if record.approval.state != "applied":
        try:
            await labs.authorize_lab_access(current_user, record.path, db)
        except labs.LabAccessDenied:
            return _failure(403, "access_denied", "Access denied.")
    return DeleteApprovalResponse(data=record.approval, message="Approval fetched.")


@router.get("/_/delete-approvals", response_model=DeleteApprovalListResponse)
async def list_delete_approvals(request: Request, current_user: UserRead = Depends(get_current_user)):
    """The signed-in user's deletion approvals: waiting ones first, then recent decisions."""
    if _token(request) is not None:
        return _failure(403, "session_required", _SESSION_REQUIRED)
    items = [record.approval for record in approvals().for_actor(current_user.username)]
    return DeleteApprovalListResponse(data={"approvals": items}, message="Deletion approvals listed.")


@router.post("/_/delete-approvals/{approval_id}/decision", response_model=DeleteApprovalResponse,
             responses={409: {"description": "Already decided, expired or no longer current."}})
async def decide_delete_approval(
    approval_id: str,
    request: Request,
    body: WipeDecisionRequest,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Approve or deny a waiting deletion request of the signed-in account."""
    if _token(request) is not None:
        return _failure(403, "session_required", _SESSION_REQUIRED)
    record = approvals().get(approval_id)
    if record is None or record.approval.actor != current_user.username:
        return _failure(404, "approval_unknown", "No such approval.")
    row = await LabService(db).get_lab_by_filename(record.path) if body.approve else None
    # No await between this check and the transition below, so one decision wins.
    if record.approval.state != "pending":
        return _failure(409, "approval_not_pending", "This approval was already decided or is no longer waiting.")
    if body.approve:
        if not _may_delete(current_user, row):
            return _failure(403, "access_denied", "Access denied.")
        problem, revision = _current_problem(record, row)
        if problem is not None:
            return await _stale(record, problem, current_user.username, revision)
    record.approval.decision = WipeDecision(
        approve=body.approve, by=current_user.username, at=_iso(time.time()), note=body.note.strip(),
    )
    _finish(record, "approved" if body.approve else "denied")
    await _audit("approval.approved" if body.approve else "approval.denied", record, current_user.username,
                 note=record.approval.decision.note)
    return DeleteApprovalResponse(data=record.approval, message=(
        "Approved. The token can delete the lab until the approval expires." if body.approve
        else "Denied. The token cannot apply it."
    ))


def _body_of(response: Any) -> tuple[int, dict]:
    if isinstance(response, JSONResponse):
        return response.status_code, json.loads(response.body)
    return int(response.get("code") or 500), dict(response)


def _lab_file_present(record: _Record) -> bool:
    """Whether the approved lab (not some later file at its path) is still on disk."""
    try:
        data = json.loads(_lab_file_path(record.path).read_text(encoding="utf-8"))
        return str(data.get("id") or "").strip() == record.approval.lab_id
    except FileNotFoundError:
        return False
    except (OSError, ValueError, AttributeError):
        return True


async def _complete(record: _Record, actor: str, outcome: Any, status: int,
                    reason: str | None = None, *, audit: Any = _audit) -> JSONResponse:
    """Consume the approval and keep the answer for replays."""
    body: dict[str, Any] = {
        "code": status, "status": "success" if status == 200 else "fail", "message": outcome.message,
        "approval_id": record.approval.id, "data": outcome.model_dump(),
    }
    if reason is not None:
        body["reason"] = reason
    record.approval.outcome = outcome
    record.apply_status, record.apply_body = status, body
    _finish(record, "applied")
    await audit(
        "approval.applied", record, actor, result=outcome.result,
        approved_by=record.approval.decision.by if record.approval.decision else None,
        warnings=outcome.warnings,
    )
    return JSONResponse(status_code=status, content={**body, "replayed": False})


async def _interrupted(record: _Record, actor: str, db: AsyncSession, detail: str) -> JSONResponse:
    """The delete started and did not report success: say what is really left."""
    present = await asyncio.to_thread(_lab_file_present, record)
    registered: bool | None = None
    try:
        await db.rollback()
        row = await LabService(db).get_lab_by_filename(record.path)
        registered = row is not None and str(row.id) == (record.registration or ("",))[0]
    except Exception:  # noqa: BLE001 - an unavailable database leaves this unknown
        _logger.warning("Could not read the registration after deleting %s", record.path, exc_info=True)
    if not present and registered is False:
        return await _complete(record, actor, DeleteOutcome(
            result="deleted", lab_file_present=False, registration_present=False,
            message="The lab was deleted, but follow-up cleanup reported an error; see the server log.",
            warnings=["post_delete_cleanup_incomplete"],
        ), 200)
    return await _complete(record, actor, DeleteOutcome(
        result="incomplete", lab_file_present=present, registration_present=registered,
        message=f"The deletion did not finish: {detail} Inspect the lab and request a new approval to retry.",
    ), 409, "delete_incomplete")


_REVOKED = {"code": 403, "status": "fail", "reason": "credential_revoked",
            "message": "The token can no longer be used; nothing was deleted."}


async def _current_principal(record: _Record, token_id: Any, db: AsyncSession) -> Any | None:
    """The token and its account read again, or ``None`` if they can no longer apply ``record``.

    This reads on the request's own session, so it needs no second pooled
    connection while the deletion locks are held.
    """
    # A select does not refresh rows the session already holds; expire them.
    for cached in list(db.identity_map.values()):
        if isinstance(cached, (ApiToken, User)):
            db.expire(cached)
    current = await lookup_pat(db, token_id)
    if (current is None or not _token_matches(record, current)
            or current.user.username != record.approval.actor):
        return None
    return current


async def _authority_unavailable(record: _Record, db: AsyncSession) -> dict:
    """The refusal when the authority could not be read. Call from an ``except`` block."""
    _logger.warning("Could not verify authority for deletion %s", record.approval.id, exc_info=True)
    try:
        # Leave the session usable for the caller's cleanup.
        await db.rollback()
    except Exception:  # noqa: BLE001 - the refusal stands; get_db closes the session
        _logger.warning("Rollback failed for deletion %s", record.approval.id, exc_info=True)
    return {"code": 503, "status": "fail", "reason": "authorization_unavailable",
            "message": "Unable to verify the token's authority; nothing was deleted. Retry in a moment."}


async def _authority_refusal(record: _Record, token_id: Any, db: AsyncSession, row: Any) -> dict | None:
    """``None`` only if the stored token and account may delete this lab right now.

    The principal read when the request began can be out of date after a lock
    wait. Anything unverifiable refuses.
    """
    try:
        current = await _current_principal(record, token_id, db)
        if current is None:
            return dict(_REVOKED)
        await _authorize_lab(current, current.user, record.path, db)
        if not _may_delete(current.user, row):
            return {"code": 403, "status": "fail", "reason": "access_denied", "message": "Access denied."}
    except authoring.AuthoringError as exc:
        return {"code": exc.status, "status": "fail", "reason": exc.reason, "message": exc.message}
    except Exception:  # noqa: BLE001 - unverified authority is no authority
        return await _authority_unavailable(record, db)
    return None


async def _delete(record: _Record, principal: Any, db: AsyncSession) -> JSONResponse:
    """Run the approved deletion to completion and record its outcome."""
    actor = principal.user.username
    started = False
    problem: tuple[str, int | None] | None = None
    expired = False

    async def precondition(scoped_path: str, reserved_id: str, row: Any) -> dict | None:
        nonlocal started, problem, expired
        refused = {"code": 409, "status": "fail"}
        if not started and time.time() >= record.expires_at:
            expired = True
            return refused
        if not _may_delete(principal.user, row):
            return {"code": 403, "status": "fail", "reason": "access_denied", "message": "Access denied."}
        found, revision = _current_problem(record, row)
        if found is None and (scoped_path != record.path or reserved_id != record.approval.lab_id):
            found = "lab_identity"
        if found is None:
            try:
                await authoring.require_unique_identity(record.path, record.approval.lab_id)
            except authoring.AuthoringError as exc:
                found = exc.reason
        if found is not None:
            problem = (found, revision)
            return refused
        # Last, so that as little as possible separates it from the deletion.
        refusal = await _authority_refusal(record, principal.id, db, row)
        if refusal is not None:
            return refusal
        if not started and time.time() >= record.expires_at:
            expired = True
            return refused
        started = True
        return None

    try:
        response = await labs.delete_lab_guarded(record.path, principal.user, db, precondition)
        status, body = _body_of(response)
    except LabLockTimeout:
        # Raised while taking the lab's or a node's lock, before anything is destroyed.
        record.approval.state = "approved"
        return _busy()
    except LabMembershipPathError:
        return await _stale(record, "path_changed", actor)
    except ClusterError as exc:
        if started:
            _logger.warning("Approved lab deletion %s stopped", record.approval.id, exc_info=True)
            return await _interrupted(record, actor, db, exc.message)
        record.approval.state = "approved"
        return _failure(exc.status, exc.reason, exc.message)
    except Exception:  # noqa: BLE001 - the outcome must be recorded whatever happens
        _logger.exception("Approved lab deletion %s failed unexpectedly", record.approval.id)
        if started:
            return await _interrupted(record, actor, db, "Unexpected error; see the server log.")
        record.approval.state = "approved"
        return _failure(500, "internal_error", "Unexpected error; nothing was deleted. See the server log.")

    if expired:
        _finish(record, "expired")
        return _failure(409, "approval_expired", "The approval expired. Request a new one.")
    if problem is not None:
        return await _stale(record, problem[0], actor, problem[1])
    if started and status == 200:
        return await _complete(record, actor, DeleteOutcome(
            result="deleted", lab_file_present=False, registration_present=False,
            message="Lab has been deleted (60023).",
        ), 200)
    details = body.get("data") or {}
    reference_count = details.get("reference_count")
    if reference_count is None and "references" in details:
        reference_count = len(details["references"])
    if started and reference_count is None:
        return await _interrupted(record, actor, db, str(body.get("message") or "see the server log."))
    # Nothing was destroyed, so the approval stays usable until it expires.
    record.approval.state = "approved"
    if reference_count is not None:
        return _failure(409, "shared_network_in_use",
                        "Another lab uses a network this lab shares. Detach it before deleting.",
                        data={"references": reference_count})
    return JSONResponse(status_code=status, content=body)


def _replay_or_refuse(record: _Record, subject: str) -> JSONResponse | None:
    """The answer for an approval that cannot be applied now, or ``None``."""
    state = record.approval.state
    if state == "applying":
        return _failure(409, "approval_busy", "This deletion is being applied. Retry shortly to read its outcome.",
                        headers={"Retry-After": "2"})
    if state == "applied" and record.apply_body is not None:
        return JSONResponse(status_code=record.apply_status or 200,
                            content={**record.apply_body, "replayed": True})
    if state == "stale":
        return _failure(409, "approval_stale",
                        f"The {subject} changed after this deletion was requested. Request a new one.",
                        data={"reason": record.approval.stale_reason})
    if state != "approved":
        messages = {
            "pending": "The deletion is still waiting for the account's signed-in user.",
            "denied": "The account's signed-in user denied this deletion.",
            "expired": "The approval expired. Request a new one.",
        }
        return _failure(409, f"approval_{state}", messages.get(state, "The approval cannot be applied."))
    return None


@router.post("/{lab_path:path}/delete",
             responses={409: {"description": "Not approved, stale, expired, in progress or incomplete."}})
async def apply_delete_approval(
    lab_path: str,
    request: Request,
    body: DeleteApplyRequest,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete the lab once, on an approved request of the calling token."""
    principal = _token(request)
    if principal is None:
        return _failure(403, "credential_required", _CREDENTIAL_REQUIRED)
    record = approvals().get(body.approval_id)
    if record is None or not _token_matches(record, principal):
        return _failure(404, "approval_unknown", "No such approval for this credential.")
    if record.approval.actor != principal.user.username:
        return _failure(403, "approval_forbidden", "This approval belongs to another account.")
    try:
        path = _authorized_path(principal, lab_path)
    except authoring.AuthoringError as exc:
        return _refusal(exc)
    if path != record.path:
        return _failure(409, "approval_lab_mismatch", "The approval was requested for another lab.",
                        data={"lab": record.approval.lab})

    # The bound receipt outlives the lab. Recheck the state after authorization
    # so concurrent requests still consume an approval only once.
    if record.approval.state not in ("applying", "applied"):
        try:
            await _authorize_lab(principal, principal.user, path, db)
        except authoring.AuthoringError as exc:
            if record.approval.state != "applied":
                return _refusal(exc)
    refusal = _replay_or_refuse(record, "lab")
    if refusal is not None:
        return refusal

    record.approval.state = "applying"
    # The approved deletion finishes even if this request goes away; its outcome
    # is then read back by a repeated apply or the approval's GET route.
    response, cancelled = await wait_for_mutation(asyncio.ensure_future(_delete(record, principal, db)))
    if cancelled:
        raise asyncio.CancelledError
    return response


def mount(parent: APIRouter) -> None:
    """Insert ahead of the labs catch-all (``GET /{lab_path:path}``)."""
    index = max(i for i, route in enumerate(parent.routes) if route.path == _CATCH_ALL and "GET" in route.methods)
    parent.routes[index:index] = router.routes


# Imported from the end of app.routers.labs; the module body runs once.
mount(labs.router)
