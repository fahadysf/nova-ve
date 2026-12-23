"""Human-approved configuration restore for token clients (#767, task 12).

A personal access token cannot restore a configuration backup on its own.
Its POST to the restore route computes the executable review first and
stores a *pending* approval bound to the exact actor, credential, lab
identity, revision, node, archive and review digest. The account's
signed-in user reads what would change — per-file actions and digests,
never payload or diff text — and approves or denies it in nova-ve.
Nothing is written at request or decision time; applying is task 12b.

Approvals live in the controller process and expire after ten minutes.
A restart discards in-memory approvals.
"""

from __future__ import annotations

import asyncio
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
    ConfigRestoreApproval,
    ConfigRestoreApprovalListResponse,
    ConfigRestoreApprovalResponse,
    ConfigRestoreArchive,
    ConfigRestoreDecision,
    ConfigRestoreDecisionRequest,
    ConfigRestoreEffects,
    ConfigRestoreFile,
)
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.node_config_backup import ConfigBackupError
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService

_logger = logging.getLogger("nova-ve.lab_config_restore_approvals")

APPROVAL_TTL_SECONDS = 600
RETENTION_SECONDS = 3600
MAX_APPROVALS = 500
LIST_LIMIT = 50

_CATCH_ALL = "/api/labs/{lab_path:path}"
router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)

_SESSION_REQUIRED = (
    "A configuration restore approval is decided by the account's signed-in user; a "
    "personal access token cannot approve or deny it."
)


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
    approval: ConfigRestoreApproval
    #: LABS_DIR-relative canonical path the approval was requested for.
    path: str
    #: What tells the node from a later one that reused its id.
    identity: tuple = ()
    node_name: str = ""
    #: The recipe the node's current template declared when requested.
    recipe: dict | None = None
    archive_digest: str = ""
    review_digest: str = ""
    acknowledged: bool = False
    observed: str = "stopped"
    expires_at: float = 0.0
    token_id: str | None = None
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


def _recipe_canonical(node: dict) -> dict | None:
    """The config-backup recipe the node's current template declares, if any."""
    recipe = NodeRuntimeService()._config_backup_recipe(node)
    return recipe.as_declared() if recipe is not None else None


def _binding_problem(record: _Record, data: dict) -> str | None:
    """Why the lab no longer is what the person approved, or ``None``."""
    if str(data.get("id") or "").strip() != record.approval.lab_id:
        return "lab_identity"
    if _lab_revision(data) != record.approval.revision:
        return "revision"
    nodes = ops._nodes(data)
    current = nodes.get(record.approval.node_id)
    if current is None:
        return "node_missing"
    if (_node_identity(current) != record.identity
            or str(current.get("name") or "") != record.approval.node_name):
        return "node_changed"
    return None


def _stale_body(record: _Record, problem: str, revision: int | None = None) -> dict:
    data: dict[str, Any] = {"reason": problem}
    if revision is not None and problem != "lab_identity":
        data["current_revision"] = revision
    return {
        "code": 409, "status": "fail", "reason": "approval_stale", "approval_id": record.approval.id,
        "message": "The lab changed after this restore was requested and approved, so nothing was "
                   "restored. Request a new approval.",
        "data": data,
    }


async def _audit(event: str, record: _Record, actor: str, detail: dict) -> None:
    approval = record.approval
    await audit_service.record(
        event, actor=actor, target_type="lab", target_id=approval.lab, target_name=approval.lab_name,
        lab_path=approval.lab, lab_name=approval.lab_name, detail=detail,
    )


async def _stale(record: _Record, problem: str, actor: str, revision: int | None = None) -> JSONResponse:
    """The lab is no longer what was approved: consume the approval without restoring."""
    body = _stale_body(record, problem, revision)
    record.approval.stale_reason = problem
    _finish(record, "stale")
    await _audit("approval.stale", record, actor, {
        "approval_id": record.approval.id, "credential_id": record.approval.credential_id,
        "reason": problem, "node": {"id": record.approval.node_id, "name": record.approval.node_name},
        "backup": record.approval.archive.name,
    })
    return JSONResponse(status_code=409, content=body)


# ---- the token's side ---------------------------------------------------------


async def request_restore_approval(
    lab_path: str, node_id: int, backup_name: str, acknowledge_mismatch: bool,
    principal: Any, db: AsyncSession,
) -> JSONResponse | ConfigRestoreApprovalResponse:
    """Compute the executable review and store a pending approval for it.

    Called by the restore route when the caller authenticated with a personal
    access token. The review runs before anything is stored, so a refusal —
    a running node, an unacknowledged mismatch, a missing archive — answers
    exactly like the direct route and creates nothing.
    """
    try:
        path = await labs.authorize_lab_access(principal.user, lab_path, db)
        data = labs._read_lab_data(path)
    except labs.LegacyLabSchemaError as exc:
        return JSONResponse(status_code=422, content=labs._legacy_schema_response(exc))
    except FileNotFoundError:
        return _failure(404, "Lab does not exist (60038).")
    except (PermissionError, labs.LabAccessDenied):
        return _failure(403, "Access denied.")

    nodes = ops._nodes(data)
    node = nodes.get(node_id)
    if node is None:
        return _failure(422, f"Node {node_id} is not in this lab.", reason="unknown_node",
                        data={"node_ids": [node_id]})
    lab_id = str(data.get("id") or "").strip()
    if not lab_id:
        return _failure(422, "The lab file has no id, so its nodes cannot be bound to an approval.",
                        reason="lab_unidentified")

    try:
        review, cancelled = await labs.run_mutation(
            lambda: NodeRuntimeService().review_config_backup_restore(
                data, node_id, backup_name, acknowledge_mismatch)
        )
    except ConfigBackupError as e:
        return _failure(e.status, e.message, reason=e.reason)
    except NodeRuntimeError as e:
        return _failure(400, str(e))
    except PermissionError as e:
        return _failure(403, str(e))
    if cancelled:
        raise asyncio.CancelledError

    if not review.get("executable"):
        return _failure(
            409,
            "The archive and the node do not match; acknowledge the mismatch in a fresh "
            "review before a restore can be approved.",
            reason="mismatch_ack_required",
        )

    archive = review["archive"]
    try:
        recipe = _recipe_canonical(node)
    except NodeRuntimeError as e:
        return _failure(400, str(e))
    observed = await ops._snapshot(ops.NodeRuntimeService(), lab_id, [node_id])
    state = observed.get(node_id, {}).get("state", "unknown")
    now = time.time()
    approval = ConfigRestoreApproval(
        id=secrets.token_urlsafe(24), state="pending",
        actor=principal.user.username, credential_id=principal.credential_id,
        credential_name=str(getattr(principal, "name", "") or ""),
        lab="/" + path, lab_id=lab_id,
        lab_name=str((data.get("meta") or {}).get("name") or Path(path).stem),
        revision=_lab_revision(data),
        node_id=node_id, node_name=str(node.get("name") or f"node-{node_id}"),
        node_type=str(node.get("type") or ""), node_template=str(node.get("template") or ""),
        node_image=str(node.get("image") or ""),
        stopped=state == "stopped",
        archive=ConfigRestoreArchive(**{key: archive.get(key) for key in
                                        ("name", "manifest_sha256", "template", "image", "consistency")}),
        counts={key: int(value) for key, value in (review.get("counts") or {}).items()},
        files=[ConfigRestoreFile.model_validate(entry) for entry in review.get("files") or []],
        acknowledged=bool(review.get("acknowledged")),
        review_digest=str(review["review_digest"]),
        effects=ConfigRestoreEffects(**review["effects"]),
        created_at=_iso(now), expires_at=_iso(now + APPROVAL_TTL_SECONDS),
    )
    record = _Record(
        approval=approval, path=path, identity=_node_identity(node), node_name=approval.node_name,
        recipe=recipe, archive_digest=str(archive.get("manifest_sha256") or ""),
        review_digest=approval.review_digest, acknowledged=approval.acknowledged,
        observed=state, expires_at=now + APPROVAL_TTL_SECONDS,
        token_id=str(principal.id) if getattr(principal, "id", None) is not None else None,
    )
    try:
        store.add(record)
    except ApprovalsFull:
        return _failure(503, "Too many configuration restore approvals are waiting. Retry shortly.",
                        reason="approvals_full", headers={"Retry-After": "30"})

    await _audit("approval.requested", record, approval.actor, {
        "approval_id": approval.id, "credential_id": approval.credential_id,
        "credential_name": approval.credential_name, "revision": approval.revision,
        "expires_at": approval.expires_at,
        "node": {"id": node_id, "name": approval.node_name},
        "backup": archive.get("name"), "backup_digest": archive.get("manifest_sha256"),
        "review_digest": approval.review_digest, "counts": approval.counts,
    })
    return JSONResponse(status_code=201, content=ConfigRestoreApprovalResponse(
        code=201, data=approval, message=(
            "Approval requested. A signed-in user of this account must approve it before "
            "the token can apply it."
        ),
    ).model_dump(mode="json"))


@router.get("/{lab_path:path}/nodes/{node_id}/config-backups/{backup_name}/restore/approvals/{approval_id}",
            dependencies=[LAB_ACCESS], response_model=ConfigRestoreApprovalResponse,
            responses={404: {"description": "No such approval for this credential or session."}})
async def get_restore_approval(lab_path: str, node_id: int, backup_name: str, approval_id: str,
                               request: Request, current_user: UserRead = Depends(get_current_user)):
    """Read one config-restore approval. Only its token or the account's session."""
    record = store.get(approval_id)
    principal = _token(request)
    if principal is not None:
        allowed = (
            record is not None
            and principal.credential_id == record.approval.credential_id
            and (record.token_id is None or record.token_id == str(principal.id))
        )
    else:
        allowed = record is not None and current_user.username == record.approval.actor
    if not allowed:
        return _failure(404, "No such approval.", reason="approval_unknown")
    return ConfigRestoreApprovalResponse(data=record.approval, message="Approval fetched.")


# ---- the person's side (signed-in session only) --------------------------------


def _session_required(request: Request) -> JSONResponse | None:
    if _token(request) is not None:
        return _failure(403, _SESSION_REQUIRED, reason="session_required")
    return None


@router.get("/_/config-restore-approvals", response_model=ConfigRestoreApprovalListResponse)
async def list_restore_approvals(request: Request, current_user: UserRead = Depends(get_current_user)):
    """The signed-in user's config-restore approvals: waiting first, then recent decisions."""
    if (refusal := _session_required(request)) is not None:
        return refusal
    approvals = [record.approval for record in store.for_actor(current_user.username)]
    return ConfigRestoreApprovalListResponse(data={"approvals": approvals},
                                             message="Configuration restore approvals listed.")


@router.post("/_/config-restore-approvals/{approval_id}/decision", response_model=ConfigRestoreApprovalResponse,
             responses={409: {"description": "Already decided, expired, or no longer current."}})
async def decide_restore_approval(approval_id: str, request: Request, body: ConfigRestoreDecisionRequest,
                                  current_user: UserRead = Depends(get_current_user),
                                  db: AsyncSession = Depends(get_db)):
    """Approve or deny a waiting config-restore request of the signed-in account."""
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
        return _failure(409, "This approval was already decided or is no longer waiting.",
                        reason="approval_not_pending")

    if body.approve:
        try:
            data = labs._read_lab_data(record.path)
        except (FileNotFoundError, labs.LegacyLabSchemaError):
            data = None
        problem = "lab_unreadable" if data is None else _binding_problem(record, data)
        if problem is not None:
            return await _stale(record, problem, current_user.username,
                                _lab_revision(data) if data else None)

    record.approval.decision = ConfigRestoreDecision(
        approve=body.approve, by=current_user.username, at=_iso(time.time()), note=body.note.strip(),
    )
    _finish(record, "approved" if body.approve else "denied")
    await _audit("approval.approved" if body.approve else "approval.denied",
                 record, current_user.username, {
        "approval_id": record.approval.id, "credential_id": record.approval.credential_id,
        "note": record.approval.decision.note,
        "node": {"id": record.approval.node_id, "name": record.approval.node_name},
        "backup": record.approval.archive.name,
        "backup_digest": record.approval.archive.manifest_sha256,
        "review_digest": record.approval.review_digest,
    })
    return ConfigRestoreApprovalResponse(data=record.approval, message=(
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
