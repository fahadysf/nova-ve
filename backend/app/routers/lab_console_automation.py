# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Headless console automation API (#438): runs without a browser.

Routes live under ``/api/labs`` and must be included BEFORE ``labs.router``,
like recordings and snippets: the ``GET …/console/headless`` suffix and the
``/_/console-approvals`` screen would otherwise be swallowed by the lab
catch-all. The module does not mount itself; ``main.py`` includes it.

Three groups, all behind the lab access dependency and the HTML5 entitlement
(a headless run drives the same console the built-in console does):

* Read-only runs — ``GET …/console/headless`` reports what the node's console
  may run headlessly (never an endpoint), ``POST …/console/headless/export``
  runs the packaged running-configuration snippet and
  ``POST …/console/headless/snippets/{snippet_id}/runs`` any read-only
  snippet. Nothing in the request can name a command, a host or a port.
* Configuration writes — a personal access token asks for a *draft* approval
  bound to the exact rendered plan (``…/console/headless/config/approvals``);
  the account's signed-in user reads the effects and approves or denies it in
  nova-ve (``/_/console-approvals``); the token then applies it once, by its
  opaque id (``…/console/headless/config``). A tool argument alone never
  attests to approval.
* History — none here: run records, captures and cancellation are the
  existing ``…/snippets/runs`` routes, unchanged.

Audit events carry metadata only (ids, revisions, status, counts) — never
commands, variable values or console output.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers import labs
from app.routers.labs import (
    LAB_ACCESS,
    LegacyLabSchemaError,
    _legacy_schema_response,
    _read_lab_data,
    _recording_lab_file,
)
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.console_recording import recording_lab_id
from app.services.console_snippets import SnippetStartError
from app.services.lab_console_automation import (
    audit_start,
    DEFAULT_WAIT_SECONDS,
    EXPORT_SNIPPET_ID,
    MAX_WAIT_SECONDS,
    READ_ONLY,
    LabConsoleAutomationService,
    get_console_automation,
)

_logger = logging.getLogger("nova-ve.lab_console_automation")

router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)

ConsoleRole = Literal["primary", "second"]
Outcome = Literal["success", "fail", "pending"]

_ID_RE = r"^[a-z0-9][a-z0-9-]{0,63}$"
_APPROVAL_ID_RE = r"^[A-Za-z0-9_-]{20,80}$"

_LAB_MISSING = "Lab does not exist (60038)."
_NODE_MISSING = "Node does not exist."
_EXPORT_UNAVAILABLE = "The packaged running-configuration snippet is not available on this instance."
_CREDENTIAL_REQUIRED = (
    "Request and apply configuration approvals with the personal access token that will run the "
    "write. Nothing was changed."
)
_SESSION_REQUIRED = (
    "A configuration approval is decided by the account's signed-in user; a personal access token "
    "cannot approve or deny it."
)

_REFUSALS = {
    code: {"description": text}
    for code, text in (
        (400, "The node is stopped (`node_stopped`), or a variable is invalid (`invalid_variables`)."),
        (403, "Lab access denied, HTML5 console access disabled, or a configuration write without an approval."),
        (404, "The lab, node or snippet does not exist, or it is not enabled for the node."),
        (409, "Refused by state: disabled, busy, not at an idle prompt, login/privilege/paging, stale revision."),
        (422, "Unsupported headlessly (cluster host, non-telnet or non-loopback console, grammar)."),
    )
}
_APPROVAL_REFUSALS = {
    code: {"description": text}
    for code, text in (
        (400, "The node is stopped, or a variable is invalid."),
        (403, "Lab access denied, no personal access token, or another account's approval."),
        (404, "The lab, node, snippet or approval does not exist."),
        (409, "Not approved, denied, expired, stale, in progress, or for another lab."),
        (422, "Unsupported headlessly (cluster host, non-telnet console, grammar)."),
        (503, "Too many approvals are waiting; retry shortly."),
    )
}


# ---------------------------------------------------------------------------
# Requests and responses
# ---------------------------------------------------------------------------


class _Body(BaseModel):
    # Nothing a caller could smuggle a command, host or port in.
    model_config = ConfigDict(extra="forbid")


class WaitBody(_Body):
    wait_seconds: int = Field(DEFAULT_WAIT_SECONDS, ge=0, le=MAX_WAIT_SECONDS, strict=True)


class ExportBody(WaitBody):
    console: ConsoleRole = "primary"


class RunBody(_Body):
    revision: str = Field(min_length=1, max_length=64)
    variables: dict[str, Any] = Field(default_factory=dict)
    console: ConsoleRole = "primary"
    wait_seconds: int = Field(DEFAULT_WAIT_SECONDS, ge=0, le=MAX_WAIT_SECONDS, strict=True)


class ApprovalBody(_Body):
    snippet_id: str = Field(min_length=1, max_length=64, pattern=_ID_RE)
    revision: str = Field(min_length=1, max_length=64)
    variables: dict[str, Any] = Field(default_factory=dict)
    console: ConsoleRole = "primary"


class ApplyBody(WaitBody):
    # The opaque id only: the plan comes from the approval, never from the request.
    approval_id: str = Field(min_length=20, max_length=80, pattern=_APPROVAL_ID_RE)


class DecisionBody(_Body):
    approve: StrictBool
    note: str = Field(default="", max_length=500)


class Capture(BaseModel):
    name: str
    text: str
    truncated: bool
    size: int | None = None


class RunOutcome(BaseModel):
    """A headless run: its outcome, the #429 run record and capture heads."""

    outcome: Outcome
    run: dict[str, Any]
    captures: list[Capture]


class OutcomeResponse(BaseModel):
    """HTTP 200: the run was attempted. Read ``outcome`` and ``run.status``."""

    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: RunOutcome


class ApplyResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: RunOutcome
    approval_id: str
    replayed: bool = False


class Capability(BaseModel):
    enabled: bool
    supported: bool
    reason: str | None = None
    running: bool
    console_type: str | None = None
    snippets: list[dict[str, Any]]
    config_snippets: list[str]
    busy: bool


class CapabilityResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: Capability


class ApprovalNode(BaseModel):
    id: int
    name: str
    type: str
    template: str
    image: str


class ApprovalDecision(BaseModel):
    approve: bool
    by: str
    at: str
    note: str = ""


class ConsoleApproval(BaseModel):
    """One configuration write request: what will be sent, who asked, who decided, what happened."""

    id: str
    operation: Literal["console_config"] = "console_config"
    state: Literal["pending", "approved", "denied", "expired", "stale", "applying", "applied"]
    actor: str
    credential_id: str
    credential_name: str
    lab: str
    lab_id: str
    lab_name: str
    revision: int
    console: ConsoleRole
    node: ApprovalNode
    snippet: dict[str, str]
    variables: dict[str, Any]
    plan_digest: str
    effects: list[str]
    created_at: str
    expires_at: str
    decision: ApprovalDecision | None = None
    stale_reason: str | None = None
    outcome: Outcome | None = None


class ApprovalResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: ConsoleApproval


class ApprovalListResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: dict[str, list[ConsoleApproval]]


class Failure(BaseModel):
    code: int
    status: Literal["fail"] = "fail"
    message: str
    reason: str | None = None
    data: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _failure(code: int, message: str, *, reason: str | None = None, data: dict | None = None,
             headers: dict[str, str] | None = None) -> JSONResponse:
    content: dict[str, Any] = {"code": code, "status": "fail", "message": message}
    if reason is not None:
        content["reason"] = reason
    if data:
        content["data"] = data
    return JSONResponse(status_code=code, content=content, headers=headers)


def _refusal(exc: SnippetStartError) -> JSONResponse:
    """The envelope of a refusal: its ``reason``, extra ``data`` and, for bad
    input, the fields to mark."""
    data = dict(getattr(exc, "data", None) or {})
    if exc.field:
        data["field"] = exc.field
    if exc.fields:
        data["fields"] = exc.fields
    return _failure(exc.code, exc.message, reason=exc.reason, data=data or None)


def _html5_denied(current_user: UserRead) -> JSONResponse | None:
    """Headless runs drive the built-in console, so they need that access."""
    if getattr(current_user, "html5", True):
        return None
    return _failure(403, "HTML5 console access is disabled for this user.", reason="html5_disabled")


def _lab(current_user: UserRead, lab_path: str) -> tuple[str, Path, dict] | JSONResponse:
    """``(scoped path, lab file, lab data)`` or the error response to return."""
    try:
        scoped = labs._existing_lab_path(lab_path)
        lab_file = _recording_lab_file(scoped)
        return scoped, lab_file, _read_lab_data(scoped)
    except LegacyLabSchemaError as exc:
        return JSONResponse(status_code=422, content=_legacy_schema_response(exc))
    except PermissionError:
        return _failure(403, "Access denied.")
    except FileNotFoundError:
        return _failure(404, _LAB_MISSING)
    except (ValueError, OSError):
        return _failure(400, "Invalid lab path.")


def _node(lab_data: dict, node_id: int) -> dict | None:
    node = (lab_data.get("nodes") or {}).get(str(node_id))
    return node if isinstance(node, dict) else None


def _token(request: Request) -> Any | None:
    """The personal access token behind the request, set by the auth dependency."""
    return getattr(request.state, "api_token", None)


def _session_required(request: Request) -> JSONResponse | None:
    if _token(request) is not None:
        return _failure(403, _SESSION_REQUIRED, reason="session_required")
    return None


def _reader(scoped: str):
    """Read the lab as it is now, or ``None`` when it cannot be read."""

    def read() -> dict | None:
        try:
            return _read_lab_data(scoped)
        except (FileNotFoundError, LegacyLabSchemaError, PermissionError, ValueError, OSError):
            return None

    return read


def _context(lab_data: dict, node_id: int, scoped: str, detail: dict) -> dict:
    return audit_service.node_context(lab_data, node_id, scoped, detail=detail)


async def _run(
    service: LabConsoleAutomationService, *, lab_file: Path, lab_id: str, lab_data: dict, node_id: int,
    console: str, username: str, scoped: str, snippet_id: str, revision: object, variables: object,
    wait_seconds: int, builtin_only: bool = False, kinds: tuple[str, ...] = (READ_ONLY,),
) -> dict[str, Any]:
    """Attach headlessly, start the run through the engine, wait for it.

    The attachment closes by itself when the run ends, however the request
    goes: a client that stops waiting comes back with the run id.
    """
    attached = await service.attach(
        lab_file=lab_file, lab_id=lab_id, lab_data=lab_data, node_id=node_id, console=console,
        username=username, snippet_id=snippet_id, revision=revision, variables=variables, kinds=kinds,
        builtin_only=builtin_only,
    )
    context = _context(lab_data, node_id, scoped, {"console_mode": console, "snippet_id": snippet_id, "headless": True})
    try:
        run = service.start(attached, audit=context)
    except BaseException:
        await attached.aclose()
        raise
    await audit_start(run, username, context)
    return await service.wait(lab_file=lab_file, lab_id=lab_id, run_id=run["id"], wait_seconds=wait_seconds)


def _outcome_response(result: dict[str, Any], done: str, pending: str) -> OutcomeResponse:
    outcome = result["outcome"]
    message = done if outcome != "pending" else pending
    return OutcomeResponse(message=message, data=result)


# ---------------------------------------------------------------------------
# Read-only runs
# ---------------------------------------------------------------------------


@router.get("/{lab_path:path}/nodes/{node_id}/console/headless", dependencies=[LAB_ACCESS],
            response_model=CapabilityResponse, responses=_REFUSALS)
async def headless_capability(
    lab_path: str, node_id: int, console: ConsoleRole = "primary",
    current_user: UserRead = Depends(get_current_user),
):
    """What the node's console may run headlessly. Reports no endpoint."""
    if (denied := _html5_denied(current_user)) is not None:
        return denied
    lab = _lab(current_user, lab_path)
    if isinstance(lab, JSONResponse):
        return lab
    _, lab_file, lab_data = lab
    if _node(lab_data, node_id) is None:
        return _failure(404, _NODE_MISSING)
    answer = get_console_automation().capability(
        lab_file=lab_file, lab_id=recording_lab_id(lab_file, lab_data), lab_data=lab_data, node_id=node_id,
        console=console, username=current_user.username,
    )
    return CapabilityResponse(message="OK" if answer["supported"] else "Headless console runs are unavailable.", data=answer)


@router.post("/{lab_path:path}/nodes/{node_id}/console/headless/export", dependencies=[LAB_ACCESS],
             response_model=OutcomeResponse, responses=_REFUSALS)
async def export_running_config(
    lab_path: str, node_id: int, body: ExportBody | None = None,
    current_user: UserRead = Depends(get_current_user),
):
    """Export the running configuration through the packaged read-only snippet.

    Attaches to the node's console headlessly, runs ``ios-running-config`` on
    this controller and returns the run with the capture's head inline; the
    full file is ``GET …/snippets/runs/{run_id}/files/running-config/content``.
    """
    if (denied := _html5_denied(current_user)) is not None:
        return denied
    lab = _lab(current_user, lab_path)
    if isinstance(lab, JSONResponse):
        return lab
    scoped, lab_file, lab_data = lab
    if _node(lab_data, node_id) is None:
        return _failure(404, _NODE_MISSING)
    body = body or ExportBody()
    service = get_console_automation()
    revision = service.snippet_revision(EXPORT_SNIPPET_ID)
    if revision is None:
        return _failure(404, _EXPORT_UNAVAILABLE, reason="export_unavailable")
    try:
        result = await _run(
            service, lab_file=lab_file, lab_id=recording_lab_id(lab_file, lab_data), lab_data=lab_data,
            node_id=node_id, console=body.console, username=current_user.username, scoped=scoped,
            snippet_id=EXPORT_SNIPPET_ID, revision=revision, variables={}, wait_seconds=body.wait_seconds,
            builtin_only=True,
        )
    except SnippetStartError as exc:
        return _refusal(exc)
    except Exception:  # noqa: BLE001 — a JSON envelope, never a stack trace
        _logger.exception("Headless export failed for node %s of %s", node_id, scoped)
        return _failure(500, "Unexpected error; see the server log.")
    return _outcome_response(result, "Running configuration exported." if result["outcome"] == "success"
                             else "The running configuration could not be exported.", "The export is still running.")


@router.post("/{lab_path:path}/nodes/{node_id}/console/headless/snippets/{snippet_id}/runs", dependencies=[LAB_ACCESS],
             response_model=OutcomeResponse, responses=_REFUSALS)
async def run_readonly_snippet(
    lab_path: str, node_id: int, snippet_id: str, body: RunBody,
    current_user: UserRead = Depends(get_current_user),
):
    """Run a read-only snippet matching the node's image headlessly.

    A configuration write is refused with ``403 approval_required``; it needs
    a reviewed approval (the ``…/config`` routes).
    """
    if (denied := _html5_denied(current_user)) is not None:
        return denied
    lab = _lab(current_user, lab_path)
    if isinstance(lab, JSONResponse):
        return lab
    scoped, lab_file, lab_data = lab
    if _node(lab_data, node_id) is None:
        return _failure(404, _NODE_MISSING)
    try:
        result = await _run(
            get_console_automation(), lab_file=lab_file, lab_id=recording_lab_id(lab_file, lab_data), lab_data=lab_data,
            node_id=node_id, console=body.console, username=current_user.username, scoped=scoped,
            snippet_id=snippet_id, revision=body.revision, variables=body.variables, wait_seconds=body.wait_seconds,
        )
    except SnippetStartError as exc:
        return _refusal(exc)
    except Exception:  # noqa: BLE001 — a JSON envelope, never a stack trace
        _logger.exception("Headless snippet run failed for node %s of %s", node_id, scoped)
        return _failure(500, "Unexpected error; see the server log.")
    return _outcome_response(
        result, "Headless snippet run finished." if result["outcome"] == "success" else "The headless snippet run failed.",
        "The headless snippet run is still running.",
    )


# ---------------------------------------------------------------------------
# Configuration writes: the token's side
# ---------------------------------------------------------------------------


@router.post("/{lab_path:path}/nodes/{node_id}/console/headless/config/approvals", dependencies=[LAB_ACCESS],
             status_code=201, response_model=ApprovalResponse, responses=_APPROVAL_REFUSALS)
async def request_config_approval(
    lab_path: str, node_id: int, request: Request, body: ApprovalBody,
    current_user: UserRead = Depends(get_current_user),
):
    """Request a draft approval for exactly this rendered plan, bound to the calling token."""
    principal = _token(request)
    if principal is None:
        return _failure(403, _CREDENTIAL_REQUIRED, reason="credential_required")
    if (denied := _html5_denied(current_user)) is not None:
        return denied
    lab = _lab(current_user, lab_path)
    if isinstance(lab, JSONResponse):
        return lab
    scoped, lab_file, lab_data = lab
    if _node(lab_data, node_id) is None:
        return _failure(404, _NODE_MISSING)
    try:
        approval = get_console_automation().request_config(
            lab_path="/" + scoped, lab_file=lab_file, lab_id=recording_lab_id(lab_file, lab_data), lab_data=lab_data,
            node_id=node_id, console=body.console, username=current_user.username, snippet_id=body.snippet_id,
            revision=body.revision, variables=body.variables, credential_id=principal.credential_id,
            credential_name=str(getattr(principal, "name", "") or ""),
        )
    except SnippetStartError as exc:
        return _refusal(exc)
    context = _context(lab_data, node_id, scoped, {"console_mode": body.console, "snippet_id": body.snippet_id})
    detail = dict(context.pop("detail") or {})
    await audit_service.record(
        "console_approval.requested", actor=current_user.username, **context,
        detail={
            **detail, "approval_id": approval["id"], "credential_id": approval["credential_id"],
            "revision": approval["snippet"]["revision"], "lab_revision": approval["revision"],
            "expires_at": approval["expires_at"], "step_count": len(approval["effects"]),
        },
    )
    return ApprovalResponse(
        message="Approval requested. A signed-in user of this account must approve it before the token can apply it.",
        data=approval,
    )


@router.get("/{lab_path:path}/nodes/{node_id}/console/headless/config/approvals/{approval_id}", dependencies=[LAB_ACCESS],
            response_model=ApprovalResponse)
async def get_config_approval(
    lab_path: str, node_id: int, approval_id: str, request: Request,
    current_user: UserRead = Depends(get_current_user),
):
    """Read one approval and, once applied, its outcome. Only its token or the account's session."""
    if (denied := _html5_denied(current_user)) is not None:
        return denied
    lab = _lab(current_user, lab_path)
    if isinstance(lab, JSONResponse):
        return lab
    scoped, _, _ = lab
    principal = _token(request)
    try:
        approval = get_console_automation().get_approval(
            approval_id, username=None if principal is not None else current_user.username,
            credential_id=principal.credential_id if principal is not None else None,
        )
    except SnippetStartError as exc:
        return _refusal(exc)
    if approval["lab"] != "/" + scoped or approval["node"]["id"] != node_id:
        # Another lab's or node's approval is not this caller's business.
        return _failure(404, "No such approval.", reason="approval_unknown")
    return ApprovalResponse(message="Approval fetched.", data=approval)


@router.post("/{lab_path:path}/nodes/{node_id}/console/headless/config", dependencies=[LAB_ACCESS],
             response_model=ApplyResponse, responses=_APPROVAL_REFUSALS)
async def apply_config_approval(
    lab_path: str, node_id: int, request: Request, body: ApplyBody,
    current_user: UserRead = Depends(get_current_user),
):
    """Apply an approved configuration write. The body carries only the opaque ``approval_id``."""
    principal = _token(request)
    if principal is None:
        return _failure(403, _CREDENTIAL_REQUIRED, reason="credential_required")
    if (denied := _html5_denied(current_user)) is not None:
        return denied
    lab = _lab(current_user, lab_path)
    if isinstance(lab, JSONResponse):
        return lab
    scoped, lab_file, lab_data = lab
    try:
        result = get_console_automation().get_approval(approval_id=body.approval_id, credential_id=principal.credential_id)
    except SnippetStartError as exc:
        return _refusal(exc)
    if result["node"]["id"] != node_id:
        return _failure(404, "No such approval.", reason="approval_unknown")
    node = _node(lab_data, node_id)
    if node is None:
        return _failure(404, _NODE_MISSING)
    try:
        outcome = await get_console_automation().apply_config(
            approval_id=body.approval_id, lab_path="/" + scoped, lab_file=lab_file, username=current_user.username,
            credential_id=principal.credential_id, wait_seconds=body.wait_seconds,
            audit=_context(lab_data, node_id, scoped, {"console_mode": result["console"], "snippet_id": result["snippet"]["id"]}),
            read_lab=_reader(scoped),
        )
    except SnippetStartError as exc:
        return _refusal(exc)
    except Exception:  # noqa: BLE001 — a JSON envelope, never a stack trace
        _logger.exception("Applying console approval %s failed", body.approval_id)
        return _failure(500, "Unexpected error; see the server log.")
    replayed = bool(outcome.pop("replayed", False))
    return ApplyResponse(
        approval_id=body.approval_id, replayed=replayed,
        message=("The approved configuration write replayed." if replayed
                 else "Approved configuration write applied." if outcome["outcome"] == "success"
                 else "The approved configuration write did not succeed." if outcome["outcome"] == "fail"
                 else "The approved configuration write is still running."),
        data=outcome,
    )


# ---------------------------------------------------------------------------
# Configuration writes: the person's side (signed-in session only)
# ---------------------------------------------------------------------------


@router.get("/_/console-approvals", response_model=ApprovalListResponse)
async def list_console_approvals(request: Request, current_user: UserRead = Depends(get_current_user)):
    """The signed-in user's configuration approvals: waiting ones first, then recent decisions."""
    if (refusal := _session_required(request)) is not None:
        return refusal
    approvals = get_console_automation().approvals_for(current_user.username)
    return ApprovalListResponse(message="Console approvals listed.", data={"approvals": approvals})


@router.post("/_/console-approvals/{approval_id}/decision", response_model=ApprovalResponse,
             responses={404: {"model": Failure, "description": "No such approval."},
                        409: {"model": Failure, "description": "Already decided, expired or no longer current."}})
async def decide_console_approval(
    approval_id: str, request: Request, body: DecisionBody,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Approve or deny a waiting configuration write of the signed-in account."""
    if (refusal := _session_required(request)) is not None:
        return refusal
    service = get_console_automation()
    try:
        # Only after this ownership check does anything read the lab the
        # approval names; another account's approval reads as not found.
        lab_path = service.approval_lab(approval_id, username=current_user.username)
        if body.approve:
            try:
                lab_path = await labs.authorize_lab_access(current_user, lab_path, db)
            except labs.LabAccessDenied:
                return _failure(403, "Access denied.")
        approval, stale = service.decide(
            approval_id, username=current_user.username, approve=body.approve, note=body.note.strip(),
            read_lab=_reader(lab_path.lstrip("/")),
        )
    except SnippetStartError as exc:
        return _refusal(exc)
    if stale is not None:
        await audit_service.record(
            "console_approval.stale", actor=current_user.username, target_type="lab",
            target_id=approval["lab_id"], target_name=approval["lab_name"], lab_path=approval["lab"],
            lab_name=approval["lab_name"], detail={"approval_id": approval_id, "reason": stale},
        )
        return _failure(409, "The lab changed after this write was requested, so the approval is stale.",
                        reason="approval_stale", data={"reason": stale, "approval_id": approval_id})
    await audit_service.record(
        "console_approval.approved" if body.approve else "console_approval.denied",
        actor=current_user.username, target_type="lab",
        target_id=approval["lab_id"], target_name=approval["lab_name"], lab_path=approval["lab"],
        lab_name=approval["lab_name"],
        detail={"approval_id": approval_id, "approved": body.approve, "credential_id": approval["credential_id"]},
    )
    return ApprovalResponse(
        message=("Approved. The token can apply it until it expires." if body.approve
                 else "Denied. The token cannot apply it."),
        data=approval,
    )
