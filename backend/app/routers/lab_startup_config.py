# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Startup configuration API (#438): read it, and save it under review.

Routes live under ``/api/labs`` and must be included BEFORE ``labs.router``.
The module does not mount itself; ``main.py`` includes it.

* ``GET …/startup-config`` says what the node supports and touches no console;
* ``POST …/startup-config/read`` reads the running and the startup
  configuration; ``GET …/startup-config/reads/{run_id}`` returns that read;
* a personal access token turns a completed read into a draft approval
  (``…/startup-config/approvals``), the account's signed-in user decides it
  (``/_/startup-config-approvals``) and the token applies it once by its opaque
  id (``…/startup-config/apply``).

See :mod:`app.services.lab_startup_config` for what is supported and why.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_maker, get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers import labs
from app.routers.lab_console_automation import (
    _CREDENTIAL_REQUIRED,
    _NODE_MISSING,
    _Body,
    _context,
    _failure,
    _html5_denied,
    _lab,
    _node,
    _reader,
    _refusal,
    _session_required,
    _token,
)
from app.routers.labs import LAB_ACCESS
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.api_tokens import SCOPE_CONSOLE_CONFIG, lookup_pat
from app.services.console_recording import recording_lab_id
from app.services.console_snippets import SnippetStartError
from app.services.lab_console_automation import DEFAULT_WAIT_SECONDS, MAX_WAIT_SECONDS
from app.services.lab_startup_config import get_startup_config

_logger = logging.getLogger("nova-ve.lab_startup_config")

router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)

_NODE_PATH = "/{lab_path:path}/nodes/{node_id}/startup-config"
_DECISIONS = "/_/startup-config-approvals"
_ID_PATTERN = r"^[A-Za-z0-9_-]{20,80}$"
_RUN_ID_PATTERN = r"^[0-9a-f]{32}$"

_REFUSALS = {
    code: {"description": text}
    for code, text in (
        (400, "The node is stopped (`node_stopped`)."),
        (403, "Lab access denied, HTML5 console access disabled, no or revoked personal access token."),
        (404, "The lab, node, read or approval does not exist."),
        (409, "Refused by state: disabled, busy, not at an idle prompt, in sync, stale, expired, not approved."),
        (422, "Unsupported (`startup_config_unsupported`, cluster host, non-telnet or non-loopback console)."),
        (503, "Too many approvals are waiting; retry shortly."),
    )
}


# ---------------------------------------------------------------------------
# Requests and responses
# ---------------------------------------------------------------------------


class StartupReadBody(_Body):
    wait_seconds: int = Field(DEFAULT_WAIT_SECONDS, ge=0, le=MAX_WAIT_SECONDS, strict=True)


class StartupApprovalBody(_Body):
    # A completed read; the configuration itself never comes from the request.
    read_run_id: str = Field(min_length=32, max_length=32, pattern=_RUN_ID_PATTERN)


class StartupApplyBody(_Body):
    approval_id: str = Field(min_length=20, max_length=80, pattern=_ID_PATTERN)
    wait_seconds: int = Field(DEFAULT_WAIT_SECONDS, ge=0, le=MAX_WAIT_SECONDS, strict=True)


class StartupDecisionBody(_Body):
    approve: StrictBool
    note: str = Field(default="", max_length=500)


class StartupCapability(BaseModel):
    enabled: bool
    supported: bool
    reason: str | None = None
    ready: bool
    busy: bool
    template: str
    profile: str | None = None
    operations: list[Literal["read", "save_running_as_startup"]]
    semantics: dict[str, str]
    config: dict[str, str] = Field(default_factory=dict)
    config_reasons: dict[str, str | None] = Field(default_factory=dict)


class StartupCapabilityResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: StartupCapability


class StartupConfigSource(BaseModel):
    """One configuration as read. ``digest`` ignores the device's size and
    timestamp preamble; ``content`` is the head of the text as printed."""

    digest: str
    bytes: int
    lines: int
    content: str
    truncated: bool


class StartupConfigRead(BaseModel):
    outcome: Literal["success", "fail", "pending"]
    run_id: str
    node_id: int
    profile: str
    status: str
    reason: str | None = None
    message: str | None = None
    finished_at: str | None = None
    running: StartupConfigSource | None = None
    startup: StartupConfigSource | None = None
    in_sync: bool | None = None


class StartupReadResponse(BaseModel):
    """HTTP 200: the read was attempted. Read ``outcome``."""

    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: StartupConfigRead


class StartupSaveResult(BaseModel):
    outcome: Literal["success", "fail", "pending"]
    approval_id: str
    run_id: str | None = None
    startup_state: Literal["saved", "not_written", "differs", "unconfirmed"] | None = None
    reason: str | None = None
    message: str | None = None
    running_digest: str | None = None
    startup_digest: str | None = None
    in_sync: bool | None = None


class StartupApplyResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: StartupSaveResult
    replayed: bool = False


class StartupApprovalNode(BaseModel):
    id: int
    name: str
    type: str
    template: str
    image: str


class StartupApprovalDecision(BaseModel):
    approve: bool
    by: str
    at: str
    note: str = ""


class StartupDiff(BaseModel):
    lines: list[str]
    added: int
    removed: int
    truncated: bool


class StartupApproval(BaseModel):
    id: str
    operation: Literal["startup_config_save"] = "startup_config_save"
    state: Literal["pending", "approved", "denied", "expired", "stale", "applying", "applied"]
    actor: str
    credential_id: str
    credential_name: str
    lab: str
    lab_id: str
    lab_name: str
    revision: int
    console: Literal["primary"] = "primary"
    node: StartupApprovalNode
    profile: str
    read_run_id: str
    running_digest: str
    startup_digest: str
    diff: StartupDiff
    effects: list[str]
    created_at: str
    expires_at: str
    decision: StartupApprovalDecision | None = None
    stale_reason: str | None = None
    run_id: str | None = None
    result: StartupSaveResult | None = None


class StartupApprovalResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: StartupApproval


class StartupApprovalListResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: dict[str, list[StartupApproval]]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _target(current_user: UserRead, lab_path: str, node_id: int):
    """``(scoped path, lab file, lab data)`` of an existing node, or the refusal."""
    if (denied := _html5_denied(current_user)) is not None:
        return denied
    lab = _lab(current_user, lab_path)
    if isinstance(lab, JSONResponse):
        return lab
    if _node(lab[2], node_id) is None:
        return _failure(404, _NODE_MISSING)
    return lab


def _unexpected(what: str) -> JSONResponse:
    _logger.exception("%s failed", what)
    return _failure(500, "Unexpected error; see the server log.")


def _authorizer(principal: Any, scoped: str):
    """Re-read the token and its account right before the guest is written."""

    async def authorize() -> str | None:
        async with async_session_maker() as db:
            current = await lookup_pat(db, principal.id)
            if current is None:
                return "revoked"
            if SCOPE_CONSOLE_CONFIG not in current.scopes:
                return "scope"
            if not current.permits_lab(scoped) or not getattr(current.user, "html5", True):
                return "lab_access"
            try:
                allowed = await labs.authorize_lab_access(current.user, scoped, db) == scoped
            except labs.LabAccessDenied:
                allowed = False
            return None if allowed else "lab_access"

    return authorize


def _read_response(result: dict[str, Any]) -> StartupReadResponse:
    message = {
        "success": "Running and startup configuration read.",
        "pending": "The configuration read is still running.",
        "fail": "The configuration could not be read completely.",
    }[result["outcome"]]
    return StartupReadResponse(message=message, data=result)


# ---------------------------------------------------------------------------
# StartupCapability and reads
# ---------------------------------------------------------------------------


@router.get(_NODE_PATH, dependencies=[LAB_ACCESS], response_model=StartupCapabilityResponse, responses=_REFUSALS,
            summary="Startup configuration support of a node")
async def startup_config_capability(
    lab_path: str, node_id: int, current_user: UserRead = Depends(get_current_user),
):
    """What the node supports and whether it can be read now. Touches no console."""
    target = _target(current_user, lab_path, node_id)
    if isinstance(target, JSONResponse):
        return target
    _, lab_file, lab_data = target
    answer = get_startup_config().capability(
        lab_file=lab_file, lab_id=recording_lab_id(lab_file, lab_data), lab_data=lab_data, node_id=node_id,
        username=current_user.username,
    )
    return StartupCapabilityResponse(
        message="OK" if answer["supported"] else "Startup configuration is unavailable for this node.", data=answer,
    )


@router.post(f"{_NODE_PATH}/read", dependencies=[LAB_ACCESS], response_model=StartupReadResponse, responses=_REFUSALS,
             summary="Read the running and startup configuration")
async def read_startup_config(
    lab_path: str, node_id: int, body: StartupReadBody | None = None,
    current_user: UserRead = Depends(get_current_user),
):
    """Read both configurations headlessly. Changes only the session's terminal length, then restores it."""
    target = _target(current_user, lab_path, node_id)
    if isinstance(target, JSONResponse):
        return target
    scoped, lab_file, lab_data = target
    try:
        result = await get_startup_config().read(
            lab_file=lab_file, lab_id=recording_lab_id(lab_file, lab_data), lab_data=lab_data, node_id=node_id,
            username=current_user.username, wait_seconds=(body or StartupReadBody()).wait_seconds,
            audit=_context(lab_data, node_id, scoped, {"startup_config": "read", "headless": True}),
        )
    except SnippetStartError as exc:
        return _refusal(exc)
    except Exception:  # noqa: BLE001 — a JSON envelope, never a stack trace
        return _unexpected("Reading the startup configuration")
    return _read_response(result)


@router.get(f"{_NODE_PATH}/reads/{{run_id}}", dependencies=[LAB_ACCESS], response_model=StartupReadResponse,
            responses=_REFUSALS, summary="Get a configuration read")
async def get_startup_config_read(
    lab_path: str, node_id: int, run_id: str, current_user: UserRead = Depends(get_current_user),
):
    """One of the caller's account's reads of this node, for a read that was still running."""
    target = _target(current_user, lab_path, node_id)
    if isinstance(target, JSONResponse):
        return target
    _, lab_file, lab_data = target
    try:
        result = get_startup_config().report(
            lab_file=lab_file, lab_id=recording_lab_id(lab_file, lab_data), node_id=node_id,
            username=current_user.username, run_id=run_id,
        )
    except SnippetStartError as exc:
        return _refusal(exc)
    except Exception:  # noqa: BLE001
        return _unexpected("Fetching a configuration read")
    return _read_response(result)


# ---------------------------------------------------------------------------
# Saving: the token's side
# ---------------------------------------------------------------------------


@router.post(f"{_NODE_PATH}/approvals", dependencies=[LAB_ACCESS], status_code=201,
             response_model=StartupApprovalResponse, responses=_REFUSALS,
             summary="Request approval to save the startup configuration")
async def request_startup_config_approval(
    lab_path: str, node_id: int, request: Request, body: StartupApprovalBody,
    current_user: UserRead = Depends(get_current_user),
):
    """Draft an approval to save exactly the running configuration of a completed read."""
    principal = _token(request)
    if principal is None:
        return _failure(403, _CREDENTIAL_REQUIRED, reason="credential_required")
    target = _target(current_user, lab_path, node_id)
    if isinstance(target, JSONResponse):
        return target
    scoped, lab_file, lab_data = target
    try:
        approval = get_startup_config().request_save(
            lab_path="/" + scoped, lab_file=lab_file, lab_id=recording_lab_id(lab_file, lab_data),
            lab_data=lab_data, node_id=node_id, username=current_user.username, read_run_id=body.read_run_id,
            credential_id=principal.credential_id, credential_name=str(getattr(principal, "name", "") or ""),
        )
    except SnippetStartError as exc:
        return _refusal(exc)
    except Exception:  # noqa: BLE001
        return _unexpected("Requesting a startup configuration approval")
    context = _context(lab_data, node_id, scoped, {})
    detail = dict(context.pop("detail") or {})
    await audit_service.record(
        "startup_config_approval.requested", actor=current_user.username, **context,
        detail={
            **detail, "approval_id": approval["id"], "credential_id": approval["credential_id"],
            "read_run_id": approval["read_run_id"], "running_digest": approval["running_digest"],
            "lab_revision": approval["revision"], "expires_at": approval["expires_at"],
            "added": approval["diff"]["added"], "removed": approval["diff"]["removed"],
        },
    )
    return StartupApprovalResponse(
        message="Approval requested. A signed-in user of this account must approve it before the token can apply it.",
        data=approval,
    )


@router.get(f"{_NODE_PATH}/approvals/{{approval_id}}", dependencies=[LAB_ACCESS],
            response_model=StartupApprovalResponse, responses=_REFUSALS,
            summary="Get a startup configuration approval")
async def get_startup_config_approval(
    lab_path: str, node_id: int, approval_id: str, request: Request,
    current_user: UserRead = Depends(get_current_user),
):
    """Read one approval and, once applied, its result. Only its token or the account's session."""
    target = _target(current_user, lab_path, node_id)
    if isinstance(target, JSONResponse):
        return target
    scoped = target[0]
    principal = _token(request)
    try:
        approval = get_startup_config().get_approval(
            approval_id, username=None if principal is not None else current_user.username,
            credential_id=principal.credential_id if principal is not None else None,
        )
    except SnippetStartError as exc:
        return _refusal(exc)
    if approval["lab"] != "/" + scoped or approval["node"]["id"] != node_id:
        return _failure(404, "No such approval.", reason="approval_unknown")
    return StartupApprovalResponse(message="Approval fetched.", data=approval)


@router.post(f"{_NODE_PATH}/apply", dependencies=[LAB_ACCESS], response_model=StartupApplyResponse, responses=_REFUSALS,
             summary="Save the startup configuration under an approval")
async def apply_startup_config_approval(
    lab_path: str, node_id: int, request: Request, body: StartupApplyBody,
    current_user: UserRead = Depends(get_current_user),
):
    """Apply an approved save once. A repeated apply replays the recorded result."""
    principal = _token(request)
    if principal is None:
        return _failure(403, _CREDENTIAL_REQUIRED, reason="credential_required")
    target = _target(current_user, lab_path, node_id)
    if isinstance(target, JSONResponse):
        return target
    scoped, lab_file, lab_data = target
    service = get_startup_config()
    try:
        approval = service.get_approval(body.approval_id, credential_id=principal.credential_id)
        if approval["node"]["id"] != node_id:
            return _failure(404, "No such approval.", reason="approval_unknown")
        result = await service.apply(
            approval_id=body.approval_id, lab_path="/" + scoped, lab_file=lab_file,
            username=current_user.username, credential_id=principal.credential_id,
            wait_seconds=body.wait_seconds,
            audit=_context(lab_data, node_id, scoped, {"startup_config": "save", "headless": True}),
            read_lab=_reader(scoped), authorize=_authorizer(principal, scoped),
        )
    except SnippetStartError as exc:
        return _refusal(exc)
    except Exception:  # noqa: BLE001
        return _unexpected("Saving the startup configuration")
    replayed = bool(result.pop("replayed", False))
    message = ("The recorded result of the approved save replayed." if replayed else {
        "success": "Startup configuration saved and verified.",
        "pending": "The approved save is still running. Read the approval for its result.",
        "fail": "The approved save did not succeed.",
    }[result["outcome"]])
    return StartupApplyResponse(message=message, data=result, replayed=replayed)


# ---------------------------------------------------------------------------
# Saving: the person's side (signed-in session only)
# ---------------------------------------------------------------------------


@router.get(_DECISIONS, response_model=StartupApprovalListResponse, summary="List startup configuration approvals")
async def list_startup_config_approvals(request: Request, current_user: UserRead = Depends(get_current_user)):
    """The signed-in user's save approvals: waiting ones first, then recent decisions."""
    if (refusal := _session_required(request)) is not None:
        return refusal
    approvals = get_startup_config().approvals_for(current_user.username)
    return StartupApprovalListResponse(message="Startup configuration approvals listed.", data={"approvals": approvals})


@router.post(f"{_DECISIONS}/{{approval_id}}/decision", response_model=StartupApprovalResponse, responses=_REFUSALS,
             summary="Decide a startup configuration approval")
async def decide_startup_config_approval(
    approval_id: str, request: Request, body: StartupDecisionBody,
    current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Approve or deny a waiting save of the signed-in account."""
    if (refusal := _session_required(request)) is not None:
        return refusal
    service = get_startup_config()
    try:
        # Ownership first: only then is the lab the approval names read.
        lab_path = service.get_approval(approval_id, username=current_user.username)["lab"].lstrip("/")
        if body.approve:
            # The account's access may have changed since the request.
            if (denied := _html5_denied(current_user)) is not None:
                return denied
            try:
                lab_path = await labs.authorize_lab_access(current_user, lab_path, db)
            except labs.LabAccessDenied:
                return _failure(403, "Access denied.")
            lab = _lab(current_user, lab_path)
            if isinstance(lab, JSONResponse):
                return lab
        approval, stale = service.decide(
            approval_id, username=current_user.username, approve=body.approve, note=body.note.strip(),
            read_lab=_reader(lab_path),
        )
    except SnippetStartError as exc:
        return _refusal(exc)
    except Exception:  # noqa: BLE001
        return _unexpected("Deciding a startup configuration approval")
    event = "stale" if stale is not None else "approved" if body.approve else "denied"
    await audit_service.record(
        f"startup_config_approval.{event}", actor=current_user.username, target_type="lab",
        target_id=approval["lab_id"], target_name=approval["lab_name"], lab_path=approval["lab"],
        lab_name=approval["lab_name"],
        detail={"approval_id": approval_id, "approved": body.approve, "reason": stale,
                "credential_id": approval["credential_id"]},
    )
    if stale is not None:
        return _failure(409, "The node changed after this save was requested, so the approval is stale.",
                        reason="approval_stale", data={"reason": stale, "approval_id": approval_id})
    return StartupApprovalResponse(
        message=("Approved. The token can apply it until it expires." if body.approve
                 else "Denied. The token cannot apply it."),
        data=approval,
    )
