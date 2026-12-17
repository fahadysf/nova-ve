"""Human-approved node wipe for token clients (#438).

A personal access token cannot wipe on its own. It asks for a *draft*
approval bound to the exact actor, credential, lab identity, revision and
nodes. The account's signed-in user reads the effects and approves or denies
it in nova-ve. The token then applies the approval once, by its opaque id.

Applying re-checks that binding under the lab's file lock before anything is
destroyed: an edit to the lab after the request makes the approval stale
instead of wiping something the person never saw. The approval is
single-use. A repeated apply replays the recorded outcome, and a concurrent
one is told the operation is in progress. The apply itself runs as its own
task, so a client that loses the response can come back and read the outcome.

Approvals live in the controller process and expire after ten minutes.
A restart discards in-memory approvals.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers import labs
from app.routers import lab_operations as ops
from app.routers.labs import LAB_ACCESS, _lab_revision, _node_identity
from app.schemas.lab_operations import (
    LifecycleErrorResponse,
    LifecycleResponse,
    WipeApproval,
    WipeApprovalListResponse,
    WipeApprovalRequest,
    WipeApprovalResponse,
    WipeApplyErrorResponse,
    WipeApplyResponse,
    WipeDecision,
    WipeDecisionRequest,
    WipeNode,
    approval_id_of,
)
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.async_utils import wait_for_mutation
from app.services.lab_lock import LabLockTimeout
from app.services.lab_paths import LabMembershipPathError

_logger = logging.getLogger("nova-ve.lab_approvals")

APPROVAL_TTL_SECONDS = 600
RETENTION_SECONDS = 3600
MAX_APPROVALS = 500
LIST_LIMIT = 50

# What the person reads before deciding. Keep it exact: it is the whole point
# of the approval that nothing happens outside this list.
WIPE_EFFECTS = [
    "Stops each listed node if it is running.",
    "Deletes each listed node's guest disks and saved runtime state on the host that runs it.",
    "Keeps platform-held configuration backups (IOL snapshots and disk configuration archives).",
    "Leaves the lab topology, the node definitions and the installed images unchanged.",
    "Disk state cannot be undone.",
]
PURGE_EFFECTS = [
    "Stops each listed node if it is running.",
    "Deletes each listed node's guest disks, saved runtime state, and platform-held "
    "configuration backups (IOL snapshots and disk configuration archives).",
    "Leaves the lab topology, the node definitions and the installed images unchanged.",
    "Cannot be undone.",
]
_CREDENTIAL_REQUIRED = (
    "Request and apply wipe approvals with the personal access token that will run the wipe. "
    "Nothing was changed."
)
_SESSION_REQUIRED = (
    "A wipe approval is decided by the account's signed-in user; a personal access token "
    "cannot approve or deny it."
)
_LAB_BUSY = {
    "code": 503, "status": "fail", "reason": "lab_busy",
    "message": "The lab is busy; the approval is still valid. Retry in a moment.",
}

_CATCH_ALL = "/api/labs/{lab_path:path}"
router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)

_REFUSALS = {
    code: {"model": LifecycleErrorResponse, "description": text}
    for code, text in (
        (403, "Lab access denied, or the request did not come from a personal access token."),
        (404, "The lab does not exist."),
        (422, "Invalid selection (`unknown_nodes`) or body; nothing was requested."),
        (503, "Too many approvals are waiting; retry shortly."),
    )
}
_APPLY_FAILURES = {
    code: {"model": WipeApplyErrorResponse, "description": text}
    for code, text in (
        (400, "Every node refused the wipe; `data` holds the per-target results."),
        (403, "The approval belongs to another credential, or the caller is not the requesting token."),
        (404, "No such approval for this credential."),
        (409, "Not approved, denied, expired, stale (`approval_stale`, with the current revision), "
              "already in progress, or for another lab."),
        (500, "Unexpected error; see the server log."),
        (503, "The lab is busy; the approval stays valid."),
    )
}


class ApprovalsFull(Exception):
    """The store holds only live approvals; nothing could be evicted."""


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _failure(code: int, message: str, *, reason: str | None = None, data: dict | None = None,
             headers: dict[str, str] | None = None) -> JSONResponse:
    content: dict = {"code": code, "status": "fail", "message": message}
    if reason is not None:
        content["reason"] = reason
    if data is not None:
        content["data"] = data
    return JSONResponse(status_code=code, content=content, headers=headers)


@dataclass
class _Record:
    approval: WipeApproval
    #: LABS_DIR-relative canonical path the approval was requested for.
    path: str
    #: What tells each node from a later one that reused its id.
    identities: dict[int, tuple]
    expires_at: float
    token_id: str | None = None
    apply_status: int | None = None
    apply_body: dict | None = None
    #: When the approval became decided, stale or applied; for retention.
    finished_at: float | None = None


class ApprovalStore:
    """In-process, bounded and expiring.

    Every state transition is synchronous, so on the single-threaded event
    loop a check-then-set is atomic without a lock.
    """

    def __init__(self) -> None:
        self._records: dict[str, _Record] = {}

    def clear(self) -> None:
        self._records.clear()

    def get(self, approval_id: str) -> _Record | None:
        self._expire()
        return self._records.get(approval_id)

    def add(self, record: _Record) -> None:
        self._expire()
        while len(self._records) >= MAX_APPROVALS:
            oldest = next((key for key, item in self._records.items()
                           if item.approval.state in ("denied", "expired", "stale", "applied")), None)
            if oldest is None:
                raise ApprovalsFull
            del self._records[oldest]
        self._records[record.approval.id] = record

    def for_actor(self, username: str) -> list[_Record]:
        self._expire()
        records = [record for record in self._records.values() if record.approval.actor == username]
        # Waiting first, soonest to expire first; then the most recently finished.
        return sorted(records, key=lambda record: (
            record.approval.state != "pending",
            record.expires_at if record.approval.state == "pending" else -(record.finished_at or 0),
        ))[:LIST_LIMIT]

    def _expire(self) -> None:
        now = time.time()
        for key, record in list(self._records.items()):
            if record.approval.state in ("pending", "approved") and now >= record.expires_at:
                _finish(record, "expired")
            elif record.approval.state in ("denied", "expired", "stale", "applied") and (
                record.finished_at is not None and now - record.finished_at > RETENTION_SECONDS
            ):
                del self._records[key]


store = ApprovalStore()


def _finish(record: _Record, state: str) -> None:
    record.approval.state = state  # type: ignore[assignment]
    record.finished_at = time.time()


def _token(request: Request) -> Any | None:
    """The personal access token behind the request, set by the auth dependency."""
    return getattr(request.state, "api_token", None)


def _binding_problem(record: _Record, data: dict) -> str | None:
    """Why the lab no longer is what the person approved, or ``None``."""
    if str(data.get("id") or "").strip() != record.approval.lab_id:
        return "lab_identity"
    if _lab_revision(data) != record.approval.revision:
        return "revision"
    nodes = ops._nodes(data)
    for node in record.approval.nodes:
        current = nodes.get(node.node_id)
        if current is None:
            return "node_missing"
        if _node_identity(current) != record.identities[node.node_id] or str(current.get("name") or "") != node.name:
            return "node_changed"
    return None


def _stale_body(record: _Record, problem: str, revision: int | None = None) -> dict:
    data: dict[str, Any] = {"reason": problem}
    if revision is not None and problem != "lab_identity":
        data["current_revision"] = revision
    return {
        "code": 409, "status": "fail", "reason": "approval_stale", "approval_id": record.approval.id,
        "message": "The lab changed after this wipe was requested and approved, so nothing was wiped. "
                   "Request a new approval.",
        "data": data,
    }


def _audit_nodes(record: _Record) -> list[dict]:
    return [{"id": node.node_id, "name": node.name} for node in record.approval.nodes]


async def _audit(event: str, record: _Record, actor: str, detail: dict) -> None:
    approval = record.approval
    await audit_service.record(
        event, actor=actor, target_type="lab", target_id=approval.lab, target_name=approval.lab_name,
        lab_path=approval.lab, lab_name=approval.lab_name, detail=detail,
    )


def _status_body(response: LifecycleResponse | JSONResponse) -> tuple[int, dict]:
    if isinstance(response, JSONResponse):
        return response.status_code, json.loads(response.body)
    return 200, response.model_dump()


async def _stale(record: _Record, problem: str, actor: str, revision: int | None = None) -> JSONResponse:
    """The lab is no longer what was approved: consume the approval without wiping."""
    body = _stale_body(record, problem, revision)
    record.approval.stale_reason = problem
    _finish(record, "stale")
    await _audit("approval.stale", record, actor, {
        "approval_id": record.approval.id, "credential_id": record.approval.credential_id,
        "reason": problem, "nodes": _audit_nodes(record),
    })
    return JSONResponse(status_code=409, content=body)


async def _wipe_under_lock(record: _Record, lab_path: str, principal: Any, db: AsyncSession,
                           actor: str) -> tuple[JSONResponse, str | None]:
    """Validate the binding and wipe, holding the lab's file lock throughout.

    Returns the response and the terminal state (``None`` keeps the approval
    valid for a retry). Every lab-file writer takes this lock, so between the
    validation here and the last wipe the lab cannot be edited.
    """
    try:
        async with labs._locked_lab(record.path) as (lab, error):
            if time.time() >= record.expires_at:
                _finish(record, "expired")
                return _failure(409, "The approval expired. Request a new one.", reason="approval_expired"), "expired"
            try:
                await labs.authorize_lab_access(principal.user, record.path, db)
            except labs.LabAccessDenied:
                return _failure(403, "Access denied."), None
            if error is not None:
                return await _stale(record, "lab_unreadable", actor), "stale"
            problem = _binding_problem(record, lab.data)
            if problem is not None:
                return await _stale(record, problem, actor, _lab_revision(lab.data)), "stale"
            data = lab.data
            selected = [node.node_id for node in record.approval.nodes]
            lab_id = record.approval.lab_id
            runtime = ops.NodeRuntimeService()
            before = await ops._snapshot(runtime, lab_id, selected)
            nodes = ops._nodes(data)
            targets = {node_id: ops._Target(node_id, nodes[node_id], before[node_id]) for node_id in selected}
            await ops._run_targets("wipe_node", lab_path, selected, targets, runtime, lab_id, "stopped",
                                   principal.user, db, purge=record.approval.purge)
            # #701: wipe is a factory reset, so a wiped QEMU node's recorded
            # disk layout leaves with its work directory; the route each
            # target ran through cannot take this lock (we hold it).
            cleared = False
            for node_id in selected:
                if targets[node_id].outcome == "failed":
                    continue
                node = nodes.get(node_id)
                extras = node.get("extras") if isinstance(node, dict) else None
                if (
                    isinstance(node, dict)
                    and str(node.get("type") or "") == "qemu"
                    and isinstance(extras, dict)
                    and extras.get("disks") is not None
                ):
                    del extras["disks"]
                    cleared = True
            if cleared:
                lab.save()
            response, result = ops._aggregate("wipe", "selected", record.approval.lab,
                                              record.approval.revision, selected, targets)
    except LabLockTimeout:
        return JSONResponse(status_code=503, content=_LAB_BUSY, headers={"Retry-After": "2"}), None
    except LabMembershipPathError:
        return _failure(403, "Access denied."), None

    record.approval.outcome = result
    status, body = _status_body(response)
    return JSONResponse(status_code=status, content={**body, "approval_id": record.approval.id,
                                                      "replayed": False}), "applied"


async def _wipe(record: _Record, lab_path: str, principal: Any, db: AsyncSession) -> JSONResponse:
    """Run the approved wipe to completion and record its outcome."""
    actor = principal.user.username
    try:
        response, terminal = await _wipe_under_lock(record, lab_path, principal, db, actor)
    except Exception:  # noqa: BLE001 - the outcome must be recorded whatever happens
        _logger.exception("Approved wipe %s failed unexpectedly", record.approval.id)
        response = JSONResponse(status_code=500, content={
            "code": 500, "status": "fail", "reason": "internal_error", "approval_id": record.approval.id,
            "message": "Unexpected error; see the server log.",
        })
        terminal = "applied"
    if terminal is None:
        # The lab lock was unavailable, so no node was attempted.
        record.approval.state = "approved"
        return response
    record.apply_status, record.apply_body = response.status_code, json.loads(response.body)
    if terminal == "applied":
        _finish(record, "applied")
        outcome = record.approval.outcome
        await _audit("approval.applied", record, actor, {
            "approval_id": record.approval.id, "credential_id": record.approval.credential_id,
            "approved_by": record.approval.decision.by if record.approval.decision else None,
            "nodes": [{"id": item.node_id, "outcome": item.outcome, "code": item.code}
                      for item in outcome.results] if outcome else [],
            "summary": outcome.summary.model_dump() if outcome else None,
        })
    return response


def _replay(record: _Record) -> JSONResponse:
    return JSONResponse(status_code=record.apply_status or 200,
                        content={**(record.apply_body or {}), "replayed": True})


async def apply_wipe(approval_id: str, lab_path: str, principal: Any, db: AsyncSession) -> JSONResponse:
    """Apply an approved wipe once, as the credential that requested it."""
    record = store.get(approval_id)
    if (record is None or record.approval.credential_id != principal.credential_id
            or (record.token_id is not None and record.token_id != str(principal.id))):
        return _failure(404, "No such approval for this credential.", reason="approval_unknown")
    if record.approval.actor != principal.user.username:
        return _failure(403, "This approval belongs to another account.", reason="approval_forbidden")
    try:
        path = await labs.authorize_lab_access(principal.user, lab_path, db)
    except labs.LabAccessDenied:
        return _failure(403, "Access denied.")
    if path != record.path:
        return _failure(409, "The approval was requested for another lab.", reason="approval_lab_mismatch",
                        data={"lab": record.approval.lab})

    state = record.approval.state
    if state == "applying":
        return _failure(409, "This wipe is being applied. Retry shortly to read its outcome.",
                        reason="approval_busy", headers={"Retry-After": "2"})
    if state == "applied":
        return _replay(record)
    if state == "pending":
        return _failure(409, "The wipe is still waiting for the account's signed-in user.", reason="approval_pending")
    if state == "denied":
        return _failure(409, "The account's signed-in user denied this wipe.", reason="approval_denied")
    if state == "expired":
        return _failure(409, "The approval expired. Request a new one.", reason="approval_expired")
    if state == "stale":
        return _failure(409, "The lab changed after this wipe was requested, so it cannot be applied. "
                             "Request a new one.", reason="approval_stale",
                        data={"reason": record.approval.stale_reason})

    record.approval.state = "applying"
    # The approved wipe finishes even if this request goes away; its outcome
    # is then read back by a repeated apply or the approval's GET route.
    task = asyncio.ensure_future(_wipe(record, lab_path, principal, db))
    response, cancelled = await wait_for_mutation(task)
    if cancelled:
        raise asyncio.CancelledError
    return response


# ---- the token's side ---------------------------------------------------------


@router.post("/{lab_path:path}/nodes/wipe/approvals", dependencies=[LAB_ACCESS], status_code=201,
             response_model=WipeApprovalResponse, responses=_REFUSALS)
async def request_wipe_approval(lab_path: str, request: Request, body: WipeApprovalRequest,
                                current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Request a draft wipe approval for exactly these nodes, bound to the calling token."""
    principal = _token(request)
    if principal is None:
        return _failure(403, _CREDENTIAL_REQUIRED, reason="credential_required")
    try:
        path = await labs.authorize_lab_access(principal.user, lab_path, db)
        data = labs._read_lab_data(path)
    except labs.LegacyLabSchemaError as exc:
        return JSONResponse(status_code=422, content=labs._legacy_schema_response(exc))
    except FileNotFoundError:
        return _failure(404, ops._LAB_MISSING)
    except (PermissionError, labs.LabAccessDenied):
        return _failure(403, "Access denied.")

    nodes = ops._nodes(data)
    unknown = [node_id for node_id in body.node_ids if node_id not in nodes]
    if unknown:
        return _failure(422, "Nodes are not in this lab: " + ", ".join(map(str, unknown)) + ".",
                        reason="unknown_nodes", data={"node_ids": unknown})
    lab_id = str(data.get("id") or "").strip()
    if not lab_id:
        return _failure(422, "The lab file has no id, so its nodes cannot be bound to an approval.",
                        reason="lab_unidentified")

    selected = sorted(body.node_ids)
    observed = await ops._snapshot(ops.NodeRuntimeService(), lab_id, selected)
    now = time.time()
    approval = WipeApproval(
        id=secrets.token_urlsafe(24), state="pending", purge=body.purge,
        actor=principal.user.username, credential_id=principal.credential_id,
        credential_name=str(getattr(principal, "name", "") or ""),
        lab="/" + path, lab_id=lab_id,
        lab_name=str((data.get("meta") or {}).get("name") or Path(path).stem),
        revision=_lab_revision(data),
        nodes=[WipeNode(
            node_id=node_id, name=str(nodes[node_id].get("name") or f"node-{node_id}"),
            type=str(nodes[node_id].get("type") or ""), template=str(nodes[node_id].get("template") or ""),
            image=str(nodes[node_id].get("image") or ""), observed=observed[node_id]["state"],
        ) for node_id in selected],
        effects=list(PURGE_EFFECTS if body.purge else WIPE_EFFECTS),
        created_at=_iso(now), expires_at=_iso(now + APPROVAL_TTL_SECONDS),
    )
    record = _Record(approval=approval, path=path,
                     identities={node_id: _node_identity(nodes[node_id]) for node_id in selected},
                     expires_at=now + APPROVAL_TTL_SECONDS,
                     token_id=str(principal.id) if getattr(principal, "id", None) is not None else None)
    try:
        store.add(record)
    except ApprovalsFull:
        return _failure(503, "Too many wipe approvals are waiting. Retry shortly.", reason="approvals_full",
                        headers={"Retry-After": "30"})

    await _audit("approval.requested", record, approval.actor, {
        "approval_id": approval.id, "credential_id": approval.credential_id,
        "credential_name": approval.credential_name, "revision": approval.revision,
        "expires_at": approval.expires_at, "nodes": _audit_nodes(record),
    })
    return WipeApprovalResponse(code=201, data=approval, message=(
        "Approval requested. A signed-in user of this account must approve it before the token can apply it."
    ))


@router.get("/{lab_path:path}/nodes/wipe/approvals/{approval_id}", dependencies=[LAB_ACCESS],
            response_model=WipeApprovalResponse)
async def get_wipe_approval(lab_path: str, approval_id: str, request: Request,
                            current_user: UserRead = Depends(get_current_user)):
    """Read one wipe approval and, once applied, its outcome. Only its token or the account's session."""
    return await _read_approval(approval_id, request, current_user)


@router.post("/{lab_path:path}/nodes/wipe", dependencies=[LAB_ACCESS], response_model=WipeApplyResponse,
             responses=_APPLY_FAILURES)
async def apply_wipe_approval(lab_path: str, request: Request, body: dict[str, Any] | None = None,
                              db: AsyncSession = Depends(get_db)):
    """Apply an approved wipe. The body carries only the opaque `approval_id`."""
    approval_id = approval_id_of(body)
    if approval_id is None:
        return ops._approval_required()
    principal = _token(request)
    if principal is None:
        return _failure(403, _CREDENTIAL_REQUIRED, reason="credential_required")
    return await apply_wipe(approval_id, lab_path, principal, db)


async def _read_approval(approval_id: str, request: Request, current_user: UserRead) -> WipeApprovalResponse | JSONResponse:
    record = store.get(approval_id)
    principal = _token(request)
    allowed = record is not None and (
        principal.credential_id == record.approval.credential_id
        and (record.token_id is None or record.token_id == str(principal.id)) if principal is not None
        else current_user.username == record.approval.actor
    )
    if not allowed:
        return _failure(404, "No such approval.", reason="approval_unknown")
    return WipeApprovalResponse(data=record.approval, message="Approval fetched.")


# ---- the person's side (signed-in session only) --------------------------------


def _session_required(request: Request) -> JSONResponse | None:
    if _token(request) is not None:
        return _failure(403, _SESSION_REQUIRED, reason="session_required")
    return None


@router.get("/_/wipe-approvals", response_model=WipeApprovalListResponse)
async def list_wipe_approvals(request: Request, current_user: UserRead = Depends(get_current_user)):
    """The signed-in user's wipe approvals: waiting ones first, then recent decisions."""
    if (refusal := _session_required(request)) is not None:
        return refusal
    approvals = [record.approval for record in store.for_actor(current_user.username)]
    return WipeApprovalListResponse(data={"approvals": approvals}, message="Wipe approvals listed.")


@router.post("/_/wipe-approvals/{approval_id}/decision", response_model=WipeApprovalResponse,
             responses={409: {"description": "Already decided, expired or no longer current."}})
async def decide_wipe_approval(approval_id: str, request: Request, body: WipeDecisionRequest,
                               current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Approve or deny a waiting wipe request of the signed-in account."""
    if (refusal := _session_required(request)) is not None:
        return refusal
    record = store.get(approval_id)
    if record is None or record.approval.actor != current_user.username:
        return _failure(404, "No such approval.", reason="approval_unknown")
    if body.approve:
        try:
            await labs.authorize_lab_access(current_user, record.path, db)
        except labs.LabAccessDenied:
            return _failure(403, "Access denied.")
    if record.approval.state != "pending":
        return _failure(409, "This approval was already decided or is no longer waiting.", reason="approval_not_pending")

    if body.approve:
        try:
            data = labs._read_lab_data(record.path)
        except (FileNotFoundError, labs.LegacyLabSchemaError):
            data = None
        problem = "lab_unreadable" if data is None else _binding_problem(record, data)
        if problem is not None:
            return await _stale(record, problem, current_user.username, _lab_revision(data) if data else None)

    record.approval.decision = WipeDecision(
        approve=body.approve, by=current_user.username, at=_iso(time.time()), note=body.note.strip(),
    )
    _finish(record, "approved" if body.approve else "denied")
    await _audit("approval.approved" if body.approve else "approval.denied", record, current_user.username, {
        "approval_id": record.approval.id, "credential_id": record.approval.credential_id,
        "note": record.approval.decision.note, "nodes": _audit_nodes(record),
    })
    return WipeApprovalResponse(data=record.approval, message=(
        "Approved. The token can apply it until it expires." if body.approve
        else "Denied. The token cannot apply it."
    ))


def mount(parent: APIRouter) -> None:
    """Insert ahead of the labs catch-all (``GET /{lab_path:path}``)."""
    index = max(i for i, route in enumerate(parent.routes) if route.path == _CATCH_ALL and "GET" in route.methods)
    parent.routes[index:index] = router.routes


# Called from the end of lab_operations (which app.routers.labs imports last),
# or run directly when this module is imported first; either way it runs once.
mount(labs.router)
