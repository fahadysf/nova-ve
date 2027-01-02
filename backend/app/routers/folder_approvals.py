# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Human-approved folder deletion for token clients (#782).

The lab-delete approval of :mod:`app.routers.lab_authoring`, for a whole
folder. A token with ``labs:write`` asks for a *draft* approval bound to the
actor, the credential, the folder and everything a deletion would remove: its
subfolders, every lab file (identity, revision and design) and every
registration. The account's signed-in user reads the effects and decides. The
token then applies the approval once. The binding and the token's authority are
checked again under the locks that cover the deletion.

Approvals live in the controller process and a restart discards them.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import secrets
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
# The labs router first: it loads ``lab_authoring`` at its end.
from app.routers import labs  # noqa: F401
from app.routers import lab_authoring as lab_delete
from app.routers import lab_operations as ops
from app.routers.folders import (
    _require_folder_mutation_ownership,
    _scoped_folder_path,
    delete_folder_guarded,
)
from app.schemas.lab_operations import WipeDecision, WipeDecisionRequest
from app.schemas.user import UserRead
from app.services import audit_service
from app.services import lab_authoring as authoring
from app.services.async_utils import wait_for_mutation
from app.services.cloud_inventory_service import SharedCloudReferenceError
from app.services.cluster.protocol import ClusterError
from app.services.cluster.service import cluster_service
from app.services.console_recording import RECORDINGS_FOLDER
from app.services.folder_service import _normalize_folder_path, _safe_folder_path
from app.services.lab_lock import LabLockTimeout
from app.services.lab_service import LabService, read_folder_labs
from app.services.shared_network_service import assert_no_external_members_for_scope

_logger = logging.getLogger("nova-ve.folder_approvals")

#: MCP results stop at 256 KiB, so a larger approval would be stored while its id never reached the client.
MAX_APPROVAL_BYTES = 200 * 1024

router = APIRouter(prefix="/api/folders", tags=["folders"], responses=COMMON_RESPONSES)


class FolderDeleteLab(BaseModel):
    path: str
    name: str
    lab_id: str | None
    owner: str | None
    #: ``None`` for a file that cannot be read.
    revision: int | None
    nodes: list[lab_delete.DeleteNode]


class FolderDeleteOutcome(BaseModel):
    #: ``incomplete``: the delete started and did not finish.
    result: Literal["deleted", "incomplete"]
    folder_present: bool
    message: str
    warnings: list[str] = Field(default_factory=list)


class FolderDeleteApproval(BaseModel):
    id: str
    operation: Literal["folder_delete"] = "folder_delete"
    state: lab_delete.ApprovalState
    actor: str
    credential_id: str
    credential_name: str
    folder: str
    labs: list[FolderDeleteLab]
    effects: list[str]
    created_at: str
    expires_at: str
    decision: WipeDecision | None = None
    stale_reason: str | None = None
    outcome: FolderDeleteOutcome | None = None


class FolderDeleteApprovalResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: FolderDeleteApproval


class FolderDeleteApprovalListResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: dict[Literal["approvals"], list[FolderDeleteApproval]]


@functools.cache
def approvals():
    """This process's folder-delete approvals: bounded and expiring, as for labs."""
    from app.routers.lab_approvals import ApprovalStore

    return ApprovalStore()


_CREDENTIAL_REQUIRED = (
    "Request and apply folder deletion approvals with the personal access token that will delete the folder. "
    "Nothing was changed."
)
_SESSION_REQUIRED = (
    "A folder deletion approval is decided by the account's signed-in user; a personal access token "
    "cannot list, approve or deny it."
)


def _lab_id(data: dict | None) -> str:
    return str((data or {}).get("id") or "").strip()


async def _descendants(db: AsyncSession, folder: str) -> list:
    return [lab for lab in await LabService(db).list_labs() if lab.filename.startswith(f"{folder}/")]


def _registrations(descendants: list) -> list[tuple[str, str, str]]:
    """Plain ``(filename, row id, owner)``, readable off the event loop."""
    return sorted((lab.filename, str(lab.id), str(lab.owner)) for lab in descendants)


async def _owned(user: UserRead, folder: str, db: AsyncSession) -> list[tuple[str, str, str]]:
    """The folder's registrations if ``user`` may delete it, else ``PermissionError``."""
    _scoped_folder_path(user, folder, treat_as_absolute=True)
    descendants = await _descendants(db, folder)
    await _require_folder_mutation_ownership(user, folder, descendants)
    return _registrations(descendants)


def _subfolders(folder: str) -> list[str]:
    # Not ``FolderService.list_folder``: for Shared it takes the namespace lock, which a delete already holds.
    root = _safe_folder_path(folder)
    relative = (path.relative_to(root) for path in root.rglob("*") if path.is_dir())
    return sorted(path.as_posix() for path in relative if RECORDINGS_FOLDER not in path.parts)


def _fingerprint(folder: str, registrations: list[tuple[str, str, str]], folder_labs: list) -> str:
    """A digest of what a deletion removes. Recordings and runtime bookkeeping do not change it."""
    binding = {
        "folder": folder,
        "folders": _subfolders(folder),
        "labs": [
            [filename, None] if data is None else
            [filename, _lab_id(data), authoring.lab_revision(data), authoring.design_fingerprint(data)]
            for filename, data in folder_labs
        ],
        "registrations": registrations,
    }
    return hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _binding_problem(record: Any, registrations: list, folder_labs: list) -> str | None:
    """Why the folder no longer is what the person approved, or ``None``."""
    if not _safe_folder_path(record.path).is_dir():
        return "folder_missing"
    if _fingerprint(record.path, registrations, folder_labs) != record.fingerprint:
        return "folder_changed"
    return None


def _current_problem(record: Any, registrations: list) -> str | None:
    try:
        return _binding_problem(record, registrations, read_folder_labs(record.path))
    except ValueError:
        return "lab_identity_ambiguous"
    except OSError:
        return "folder_unreadable"


async def _listed_labs(folder_labs: list, owners: dict[str, str]) -> list[FolderDeleteLab]:
    runtime = ops.NodeRuntimeService()
    listed = []
    for filename, data in folder_labs:
        lab_id = _lab_id(data)
        nodes = ops._nodes(data) if data and isinstance(data.get("nodes") or {}, dict) else {}
        observed = await ops._snapshot(runtime, lab_id, sorted(nodes)) if lab_id else {}
        meta = data.get("meta") if data and isinstance(data.get("meta"), dict) else {}
        listed.append(FolderDeleteLab(
            path="/" + filename, name=str(meta.get("name") or Path(filename).stem),
            lab_id=lab_id or None, owner=owners.get(filename),
            revision=None if data is None else authoring.lab_revision(data),
            nodes=[lab_delete.DeleteNode(
                node_id=node_id, name=str(node.get("name") or f"node-{node_id}"),
                type=str(node.get("type") or ""), template=str(node.get("template") or ""),
                image=str(node.get("image") or ""),
                observed=str(observed.get(node_id, {}).get("state") or "unknown"),
            ) for node_id, node in sorted(nodes.items())],
        ))
    return listed


def _effects(folder: str, folder_labs: list, registrations: int) -> list[str]:
    """What the person reads before deciding. Keep it exact."""
    effects = [
        f"Permanently deletes the folder /{folder}, its {len(_subfolders(folder))} subfolder(s) and the "
        f"{len(folder_labs)} lab(s) listed here, with their designs.",
        "Stops every running node of these labs and deletes every node work directory, "
        "including disk overlays and saved runtime state.",
        "Removes the host networking these labs own (bridges, DHCP and NAT state). Host-owned "
        "Bridge-Clouds and networks joined from labs outside the folder are left in place.",
        f"Removes {registrations} lab registration(s), including owners and stored creation receipts.",
        "Deletes the saved console recordings and every other file in the folder. "
        "Keeps installed images and templates.",
    ]
    unreadable = [filename for filename, data in folder_labs if data is None]
    if unreadable:
        effects.append(
            f"{len(unreadable)} lab file(s) cannot be read and are removed without runtime cleanup: "
            "whatever they left on the host stays there."
        )
    effects.append("Cannot be undone. A failure partway through can leave nodes stopped while the folder remains.")
    return effects


async def _audit(event: str, record: Any, actor: str, **detail: Any) -> None:
    approval = record.approval
    await audit_service.record(
        event, actor=actor, target_type="folder", target_id=approval.folder, target_name=approval.folder,
        detail={"operation": "folder_delete", "approval_id": approval.id,
                "credential_id": approval.credential_id, **detail},
    )


def _in_use(exc: SharedCloudReferenceError) -> JSONResponse:
    # The token is not told the other labs' paths.
    return lab_delete._failure(
        409, "shared_network_in_use", "Another lab uses a network this folder's labs share. Detach it before deleting.",
        data={"references": len(exc.references)},
    )


@router.get("/_/delete-approvals", response_model=FolderDeleteApprovalListResponse)
async def list_folder_delete_approvals(request: Request, current_user: UserRead = Depends(get_current_user)):
    """The signed-in user's folder deletion approvals: waiting ones first, then recent decisions."""
    if lab_delete._token(request) is not None:
        return lab_delete._failure(403, "session_required", _SESSION_REQUIRED)
    items = [record.approval for record in approvals().for_actor(current_user.username)]
    return FolderDeleteApprovalListResponse(data={"approvals": items}, message="Deletion approvals listed.")


@router.post("/_/delete-approvals/{approval_id}/decision", response_model=FolderDeleteApprovalResponse,
             responses={409: {"description": "Already decided, expired or no longer current."}})
async def decide_folder_delete_approval(
    approval_id: str,
    request: Request,
    body: WipeDecisionRequest,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Approve or deny a waiting folder deletion request of the signed-in account."""
    if lab_delete._token(request) is not None:
        return lab_delete._failure(403, "session_required", _SESSION_REQUIRED)
    record = approvals().get(approval_id)
    if record is None or record.approval.actor != current_user.username:
        return lab_delete._failure(404, "approval_unknown", "No such approval.")
    problem = None
    if body.approve and record.approval.state == "pending":
        try:
            registrations = await _owned(current_user, record.path, db)
        except PermissionError:
            return lab_delete._failure(403, "access_denied", "Access denied.")
        problem = await asyncio.to_thread(_current_problem, record, registrations)
    # No await between this check and the transition below, so one decision wins.
    if record.approval.state != "pending":
        return lab_delete._failure(409, "approval_not_pending",
                                   "This approval was already decided or is no longer waiting.")
    if problem is not None:
        return await lab_delete._stale(record, problem, current_user.username, subject="folder", audit=_audit)
    record.approval.decision = WipeDecision(
        approve=body.approve, by=current_user.username, at=lab_delete._iso(time.time()), note=body.note.strip(),
    )
    lab_delete._finish(record, "approved" if body.approve else "denied")
    await _audit("approval.approved" if body.approve else "approval.denied", record, current_user.username,
                 note=record.approval.decision.note)
    return FolderDeleteApprovalResponse(data=record.approval, message=(
        "Approved. The token can delete the folder until the approval expires." if body.approve
        else "Denied. The token cannot apply it."
    ))


@router.post("/_/{folder_path:path}/delete-approvals", status_code=201,
             response_model=FolderDeleteApprovalResponse,
             responses={413: {"description": "The folder holds too much to review in one approval."}})
async def request_folder_delete_approval(
    folder_path: str,
    request: Request,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Request a draft approval to delete exactly this folder, bound to the calling token."""
    principal = lab_delete._token(request)
    if principal is None:
        return lab_delete._failure(403, "credential_required", _CREDENTIAL_REQUIRED)
    user = principal.user
    try:
        folder = _normalize_folder_path(_scoped_folder_path(user, folder_path, treat_as_absolute=True))
        if not folder:
            return lab_delete._failure(400, "invalid_path", "The labs root cannot be deleted.")
        if not _safe_folder_path(folder, for_mutation=True).is_dir():
            return lab_delete._failure(404, "folder_not_found", f"Folder not found: {folder}")
        registrations = await _owned(user, folder, db)
        await asyncio.to_thread(assert_no_external_members_for_scope, folder)
        # Duplicate ids are refused just below, against every lab and not only this folder's.
        folder_labs = await asyncio.to_thread(read_folder_labs, folder, unique_ids=False)
        for filename, data in folder_labs:
            if _lab_id(data):
                await authoring.require_unique_identity(filename, _lab_id(data))
    except PermissionError:
        return lab_delete._failure(403, "access_denied", "Access denied.")
    except authoring.AuthoringError as exc:
        return lab_delete._refusal(exc)
    except SharedCloudReferenceError as exc:
        return _in_use(exc)
    except ValueError as exc:
        return lab_delete._failure(422, "invalid_path", str(exc))

    listed = await _listed_labs(folder_labs, {filename: owner for filename, _, owner in registrations})
    now = time.time()
    approval = FolderDeleteApproval(
        id=secrets.token_urlsafe(24), state="pending",
        actor=user.username, credential_id=principal.credential_id,
        credential_name=str(getattr(principal, "name", "") or ""),
        folder="/" + folder, labs=listed,
        effects=await asyncio.to_thread(_effects, folder, folder_labs, len(registrations)),
        created_at=lab_delete._iso(now), expires_at=lab_delete._iso(now + lab_delete.APPROVAL_TTL_SECONDS),
    )
    if len(approval.model_dump_json().encode()) > MAX_APPROVAL_BYTES:
        return lab_delete._failure(
            413, "folder_too_large",
            "The folder holds too much to review in one approval. Delete parts of it first, "
            "or delete it in the web UI.",
        )
    record = lab_delete._Record(
        approval=approval, path=folder,
        fingerprint=await asyncio.to_thread(_fingerprint, folder, registrations, folder_labs),
        registration=None, expires_at=now + lab_delete.APPROVAL_TTL_SECONDS,
        token_id=str(principal.id) if getattr(principal, "id", None) is not None else None,
    )
    from app.routers.lab_approvals import ApprovalsFull

    try:
        approvals().add(record)
    except ApprovalsFull:
        return lab_delete._failure(503, "approvals_full", "Too many deletion approvals are waiting. Retry shortly.",
                                   headers={"Retry-After": "30"})
    await _audit("approval.requested", record, approval.actor, expires_at=approval.expires_at, labs=len(listed))
    return FolderDeleteApprovalResponse(code=201, data=approval, message=(
        "Approval requested. A signed-in user of this account must approve it before the token can apply it."
    ))


@router.get("/_/{folder_path:path}/delete-approvals/{approval_id}", response_model=FolderDeleteApprovalResponse)
async def get_folder_delete_approval(
    folder_path: str,
    approval_id: str,
    request: Request,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Read one folder deletion approval and its outcome. Only its token or the account's session."""
    record = approvals().get(approval_id)
    principal = lab_delete._token(request)
    allowed = record is not None and record.path == folder_path.strip("/") and (
        lab_delete._token_matches(record, principal) and record.approval.actor == principal.user.username
        if principal is not None else current_user.username == record.approval.actor
    )
    if not allowed:
        return lab_delete._failure(404, "approval_unknown", "No such approval.")
    if record.approval.state != "applied":
        try:
            await _owned(current_user, record.path, db)
        except PermissionError:
            return lab_delete._failure(403, "access_denied", "Access denied.")
    return FolderDeleteApprovalResponse(data=record.approval, message="Approval fetched.")


async def _interrupted(record: Any, actor: str, detail: str) -> JSONResponse:
    """The delete started and did not report success: say what is really left."""
    present = await asyncio.to_thread(_safe_folder_path(record.path).is_dir)
    if not present:
        return await lab_delete._complete(record, actor, FolderDeleteOutcome(
            result="deleted", folder_present=False,
            message="The folder was deleted, but follow-up cleanup reported an error; see the server log.",
            warnings=["post_delete_cleanup_incomplete"],
        ), 200, audit=_audit)
    return await lab_delete._complete(record, actor, FolderDeleteOutcome(
        result="incomplete", folder_present=True,
        message=f"The deletion did not finish: {detail} Inspect the folder and request a new approval to retry.",
    ), 409, "delete_incomplete", audit=_audit)


async def _delete(record: Any, principal: Any, db: AsyncSession) -> JSONResponse:
    """Run the approved deletion to completion and record its outcome."""
    actor = principal.user.username
    started = False
    problem: str | None = None
    expired = False

    async def precondition(folder: str, descendants: list, folder_labs: list) -> dict | None:
        nonlocal started, problem, expired
        refused = {"code": 409, "status": "fail"}
        if not started and time.time() >= record.expires_at:
            expired = True
            return refused
        try:
            current = await lab_delete._current_principal(record, principal.id, db)
            if current is None or lab_delete.WRITE_SCOPE not in current.scopes:
                return dict(lab_delete._REVOKED)
            # The account's configured folder may have changed since the request.
            _scoped_folder_path(current.user, record.path, treat_as_absolute=True)
            await _require_folder_mutation_ownership(current.user, folder, descendants)
        except PermissionError:
            return {"code": 403, "status": "fail", "reason": "access_denied", "message": "Access denied."}
        except Exception:  # noqa: BLE001 - unverified authority is no authority
            return await lab_delete._authority_unavailable(record, db)
        found = await asyncio.to_thread(_binding_problem, record, _registrations(descendants), folder_labs)
        if found is None:
            try:
                for filename, data in folder_labs:
                    if _lab_id(data):
                        await authoring.require_unique_identity(filename, _lab_id(data))
            except authoring.AuthoringError as exc:
                found = exc.reason
        if found is not None:
            problem = found
            return refused
        # Last, so that as little as possible separates it from the deletion.
        if not started and time.time() >= record.expires_at:
            expired = True
            return refused
        started = True
        return None

    try:
        # Before any row is loaded: a first load rolls the session back.
        await cluster_service.require_state(db)
        status, body = lab_delete._body_of(
            await delete_folder_guarded(record.path, principal.user, db, precondition)
        )
    except LabLockTimeout as exc:
        if not started:
            record.approval.state = "approved"
            return lab_delete._busy()
        status, body = 503, {"message": str(exc)}
    except SharedCloudReferenceError as exc:
        status, body = lab_delete._body_of(_in_use(exc))
    except ClusterError as exc:
        status, body = exc.status, exc.envelope()
    except Exception:  # noqa: BLE001 - the outcome must be recorded whatever happens
        _logger.exception("Approved folder deletion %s failed unexpectedly", record.approval.id)
        status, body = 500, {"code": 500, "status": "fail", "reason": "internal_error",
                             "message": "Unexpected error; see the server log."}

    if expired:
        lab_delete._finish(record, "expired")
        return lab_delete._failure(409, "approval_expired", "The approval expired. Request a new one.")
    if problem is not None:
        return await lab_delete._stale(record, problem, actor, subject="folder", audit=_audit)
    if started:
        if status != 200:
            return await _interrupted(record, actor, str(body.get("message") or "see the server log."))
        return await lab_delete._complete(record, actor, FolderDeleteOutcome(
            result="deleted", folder_present=False, message="Folder deleted successfully.",
        ), 200, audit=_audit)
    # Nothing was destroyed, so the approval stays usable until it expires.
    record.approval.state = "approved"
    return JSONResponse(status_code=status, content=body)


@router.post("/_/{folder_path:path}/delete",
             responses={409: {"description": "Not approved, stale, expired, in progress or incomplete."}})
async def apply_folder_delete_approval(
    folder_path: str,
    request: Request,
    body: lab_delete.DeleteApplyRequest,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete the folder once, on an approved request of the calling token."""
    principal = lab_delete._token(request)
    if principal is None:
        return lab_delete._failure(403, "credential_required", _CREDENTIAL_REQUIRED)
    record = approvals().get(body.approval_id)
    if record is None or not lab_delete._token_matches(record, principal):
        return lab_delete._failure(404, "approval_unknown", "No such approval for this credential.")
    if record.approval.actor != principal.user.username:
        return lab_delete._failure(403, "approval_forbidden", "This approval belongs to another account.")
    if folder_path.strip("/") != record.path:
        return lab_delete._failure(409, "approval_folder_mismatch", "The approval was requested for another folder.",
                                   data={"folder": record.approval.folder})
    refusal = lab_delete._replay_or_refuse(record, "folder")
    if refusal is not None:
        return refusal

    record.approval.state = "applying"
    # The approved deletion finishes even if this request goes away.
    response, cancelled = await wait_for_mutation(asyncio.ensure_future(_delete(record, principal, db)))
    if cancelled:
        raise asyncio.CancelledError
    return response
