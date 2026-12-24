"""POST node lifecycle operations with bounded runtime observations (#438).

The browser's ``GET .../nodes/{id}/start|stop|wipe`` routes predate this
module and keep working unchanged. This adds POST aliases for one node and
scoped bulk forms for a selection or for the whole lab.

Every target is handed to the *existing* handler (``labs.start_node`` /
``labs.stop_node``), so the lab lock, owner quota admission, cluster
placement, audit trail and runtime publication are exactly the ones the
canvas relies on. This layer only parses the handler's envelope into one
structured result per target and reports each node's observed state, with an
optional bounded wait for the requested state.

``history_router`` adds the durable form: submit an operation under an
idempotency key, then read it back or cancel it by id while it runs in the
background (``services.lifecycle_operations``).

Wipe is destructive and is not reachable from here: the single-node POST
route is refused, and the bulk route is owned by ``lab_approvals``, which
applies a wipe under a human-approved, credential-bound approval.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Path, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers import labs
from app.routers.labs import (
    LAB_ACCESS,
    LegacyLabSchemaError,
    _lab_revision,
    _legacy_schema_response,
    _read_lab_data,
)
from app.schemas.lab_operations import (
    LAB_ID_HEADER,
    LAB_IDENTITY_MESSAGE,
    LAB_IDENTITY_REASON,
    MAX_OPERATION_PAGE,
    MAX_OPERATION_WAIT_SECONDS,
    MAX_WAIT_SECONDS,
    ExpectedLabId,
    LifecycleErrorResponse,
    LifecycleFailure,
    LifecycleOperation,
    LifecycleRequest,
    LifecycleResponse,
    LifecycleResult,
    LifecycleScope,
    ObservedState,
    OperationListResponse,
    OperationPage,
    OperationRequest,
    OperationResponse,
    OutcomeSummary,
    TargetResult,
    lab_identity_matches,
)
from app.schemas.user import UserRead
from app.services import lifecycle_operations
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service
from app.services.lab_lock import LabLockTimeout
from app.services.lab_paths import LabMembershipPathError
from app.services.node_runtime_service import NodeRuntimeService

_logger = logging.getLogger("nova-ve.lab_operations")

MAX_MESSAGE_CHARS = 300
MAX_REPORTED_RESULTS = 500
POLL_INTERVAL_SECONDS = 0.5

_DESIRED_STATE: dict[str, ObservedState] = {"start": "running", "stop": "stopped", "wipe": "stopped"}
_VERBS = {"start": ("start", "started"), "stop": ("stop", "stopped"), "wipe": ("wipe", "wiped")}
# What the POST routes here may run. Wipe only runs under an approval
# (lab_approvals), which reuses the per-target machinery below.
_OPERABLE = ("start", "stop")
# Raw cluster placement state as observed state. ``failed`` is a host's report
# that the node is not running; the reason is in ``error``.
_PLACEMENT_STATES: dict[str, ObservedState] = {
    "reserved": "starting", "running": "running", "stopped": "stopped",
    "unknown": "unknown", "failed": "stopped",
}
_LAB_MISSING = "Lab does not exist (60038)."
_NODE_MISSING = "Node does not exist."
# Why a token may no longer run the targets that are left.
_AUTHORITY_REFUSALS = {
    "credential_revoked": (403, "The token is no longer valid; this node was not touched."),
    "authorization_lost": (403, "The token may no longer run this on the lab; this node was not touched."),
    "authorization_unavailable": (503, "The token could not be verified; this node was not touched."),
}
# Returns ``(user to act as, None)`` or ``(None, refusal code)``.
_Authorize = Callable[[], Awaitable[tuple[UserRead | None, str | None]]]
_WIPE_MESSAGE = (
    "Wipe deletes the node's disks and needs a human approval. Request one with "
    "POST /api/labs/{lab}/nodes/wipe/approvals, have the account's signed-in user "
    "approve it, then apply it with POST /api/labs/{lab}/nodes/wipe. Nothing was changed."
)

# No prefix: the router is included in the labs router (prefix /api/labs),
# where its routes sit beside the legacy GET lifecycle routes.
router = APIRouter(tags=["labs"], responses=COMMON_RESPONSES)

_NodeId = Annotated[int, Path(ge=1)]
_Timeout = Annotated[float, Query(ge=0, le=MAX_WAIT_SECONDS, description=(
    "Seconds to wait, after the operations were issued, for the affected nodes "
    "to observe the requested state (running after start, stopped after stop). "
    "0 returns after a single observation."
))]
_FAILURES = {
    code: {"model": LifecycleErrorResponse, "description": text}
    for code, text in (
        (400, "Every target failed (runtime or quota refusal); `data` holds the per-target results."),
        (403, "Lab access denied, or a wipe without an approval."),
        (404, "The lab or the node does not exist."),
        (409, "Every target was refused as busy or pending; retry later."),
        (412, "`lab_identity_changed`: another lab is at this path; nothing was attempted."),
        (422, "Invalid selection (`unknown_nodes`) or body; nothing was attempted."),
        (500, "Every target raised an unexpected error; see the server log."),
        (503, "Every target failed because cluster state or a compute host is unavailable."),
    )
}


def _truncate(text: object) -> str | None:
    if text is None:
        return None
    value = str(text).strip()
    if not value:
        return None
    if len(value) > MAX_MESSAGE_CHARS:
        return value[: MAX_MESSAGE_CHARS - 1] + "…"
    return value


def _observe(runtime: NodeRuntimeService, lab_id: str, node_id: int) -> dict:
    """One node's observed state from the runtime registry and placement mirror.

    These are the sources ``GET .../nodes/{id}`` reports: the registry is
    authoritative for a node this host runs, the placement mirror for a node
    another host owns. The call may ask Docker or a hypervisor, so it runs in
    a worker (see :func:`_snapshot`).
    """
    entry = cluster_registry.get(lab_id, node_id)
    host_id = entry.get("host_id") if entry else None
    if entry is not None and cluster_registry.remote(lab_id, node_id) is not None:
        state = _PLACEMENT_STATES.get(entry["state"], "unknown")
    elif cluster_service.is_starting(lab_id, node_id):
        state = "starting"
    else:
        state = "running" if runtime.is_node_running(lab_id, node_id) else "stopped"
    return {
        "state": state,
        "runtime_state": entry["state"] if entry else None,
        "host_id": host_id,
        "host_name": cluster_registry.host_name(host_id) if host_id else None,
        "error": _truncate(entry.get("error")) if entry else None,
    }


def _unknown(error: object) -> dict:
    return {"state": "unknown", "runtime_state": None, "host_id": None, "host_name": None,
            "error": _truncate(error)}


async def _snapshot(runtime: NodeRuntimeService, lab_id: str, node_ids: list[int]) -> dict[int, dict]:
    """Observe several nodes at once; a probe that fails reports `unknown`."""

    def one(node_id: int) -> dict:
        try:
            return _observe(runtime, lab_id, node_id)
        except Exception:  # noqa: BLE001 - a failed probe must not fail the request
            _logger.warning("Could not observe node %s of lab %s", node_id, lab_id, exc_info=True)
            return _unknown("The node's state could not be read.")

    observations = await asyncio.gather(*(asyncio.to_thread(one, node_id) for node_id in node_ids))
    return dict(zip(node_ids, observations))


class _Target:
    """What happened to one node, collected while the request runs."""

    def __init__(self, node_id: int, node: dict, before: dict):
        self.node_id = node_id
        self.node = node
        self.before = before
        self.after = before
        self.outcome = "failed"
        self.code: str | None = None
        self.message: str | None = None
        self.http: int | None = None
        self.timed_out = False

    def succeeded(self, desired: ObservedState, after: dict, *, wiped: bool = False,
                  wipe_summary: dict | None = None) -> None:
        self.after = after
        self.wipe_summary = wipe_summary or {}
        if not wiped and self.before["state"] == desired:
            self.outcome = "unchanged"
            self.message = f"Node was already {desired}."
        else:
            self.outcome = "applied"

    def failed(self, code: str, message: object, http: int, after: dict | None = None) -> None:
        self.outcome = "failed"
        self.code = code
        self.message = _truncate(message)
        self.http = http
        if after is not None:
            self.after = after

    def result(self) -> TargetResult:
        return TargetResult(
            node_id=self.node_id,
            name=str(self.node.get("name") or f"node-{self.node_id}"),
            type=str(self.node.get("type") or ""),
            outcome=self.outcome,
            before=self.before["state"],
            state=self.after["state"],
            runtime_state=self.after["runtime_state"],
            host_id=self.after["host_id"],
            host_name=self.after["host_name"],
            error=self.after["error"],
            code=self.code,
            message=self.message,
            timed_out=self.timed_out,
            retained_configs=list(getattr(self, "wipe_summary", {}).get("retained") or []),
            purged_configs=list(getattr(self, "wipe_summary", {}).get("purged") or []),
        )


def _classify(response: dict) -> tuple[str, str, int]:
    """Domain code, message and HTTP status from a legacy handler's refusal.

    Cluster refusals already carry a machine-readable ``reason``; the runtime
    raises plain ``NodeRuntimeError`` messages, so those are matched on the
    stable wording the runtime and the lab routes use.
    """
    http = response.get("code")
    http = int(http) if isinstance(http, int) and http >= 400 else 400
    message = str(response.get("message") or "The node operation failed.")
    reason = response.get("reason")
    lowered = message.lower()
    if reason:
        code = str(reason)
    elif "quota exceeded" in lowered:
        code = "quota_exceeded"
    elif "operation is in progress" in lowered or "still starting" in lowered:
        code, http = "busy", 409
    elif "node does not exist" in lowered:
        code, http = "node_missing", 404
    elif "lab does not exist" in lowered:
        code, http = "lab_missing", 404
    elif "unsupported node type" in lowered:
        code, http = "unsupported", 422
    elif "access denied" in lowered:
        code, http = "access_denied", 403
    elif "runtime dependency or executable not found" in lowered:
        code = "dependency_missing"
    else:
        code = "runtime_error"
    return code, message, http


def _failure(code: int, message: str, *, reason: str | None = None, data: dict | None = None,
             headers: dict[str, str] | None = None) -> JSONResponse:
    content: dict = {"code": code, "status": "fail", "message": message}
    if reason is not None:
        content["reason"] = reason
    if data is not None:
        content["data"] = data
    return JSONResponse(status_code=code, content=content, headers=headers)


def _approval_required() -> JSONResponse:
    return _failure(403, _WIPE_MESSAGE, reason="approval_required")


def _nodes(data: dict) -> dict[int, dict]:
    nodes: dict[int, dict] = {}
    for key, node in (data.get("nodes") or {}).items():
        if not isinstance(node, dict):
            continue
        try:
            nodes[int(key)] = node
        except (TypeError, ValueError):
            continue
    return nodes


async def _await_states(runtime: NodeRuntimeService, lab_id: str, targets: list[_Target],
                        desired: ObservedState, timeout: float) -> None:
    """Wait, under one deadline, for targets to observe ``desired``.

    A target that already observes it is not polled. Whatever is still
    pending when the deadline passes is marked ``timed_out`` and keeps its
    last observation.
    """
    pending = [target for target in targets if target.outcome != "failed" and target.after["state"] != desired]
    if not pending:
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while pending:
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(POLL_INTERVAL_SECONDS, remaining))
        snapshot = await _snapshot(runtime, lab_id, [target.node_id for target in pending])
        still: list[_Target] = []
        for target in pending:
            target.after = snapshot[target.node_id]
            if target.after["state"] != desired:
                still.append(target)
        pending = still
    for target in pending:
        target.timed_out = True


async def _run_targets(handler_name: str, lab_path: str, selected: list[int], targets: dict[int, _Target],
                       runtime: NodeRuntimeService, lab_id: str, desired: ObservedState,
                       user: UserRead, db: AsyncSession,
                       fingerprints: dict[int, list] | None = None,
                       authorize: _Authorize | None = None, *, purge: bool = False) -> None:
    """Run the existing per-node handler for each target, in order.

    Start and stop are bound to ``lab_id`` and to each node as it was
    selected (``fingerprints``, else the target's own node), so a target that
    was moved, replaced or edited while queued is refused by the handler.
    ``authorize`` is asked before each target and supplies the user to act as.

    Fills each target's outcome; a refusal or error of one node never stops
    the others and never raises.
    """
    handler = getattr(labs, handler_name)
    for node_id in selected:
        target = targets[node_id]
        fingerprint = (fingerprints[node_id] if fingerprints is not None
                       else labs._node_fingerprint(target.node))
        if authorize is not None:
            try:
                user, refusal = await authorize()
            except Exception:  # noqa: BLE001 - unverified authority is no authority
                _logger.warning("Could not verify authority for lab %s", lab_path, exc_info=True)
                user, refusal = None, "authorization_unavailable"
            if refusal is not None:
                http, message = _AUTHORITY_REFUSALS[refusal]
                target.failed(refusal, message, http)
                continue
        try:
            with labs.selected_node(lab_id, fingerprint):
                if handler_name == "wipe_node" and purge:
                    response = await labs.wipe_node(
                        lab_path, node_id, current_user=user, db=db, purge=True
                    )
                else:
                    response = await handler(lab_path, node_id, current_user=user, db=db)
        except LabLockTimeout as exc:
            target.failed("busy", str(exc) or "Lab is busy; retry in 2s", 503)
        except LabMembershipPathError:
            target.failed("access_denied", "Access denied.", 403)
        except LegacyLabSchemaError as exc:
            target.failed("legacy_schema", _legacy_schema_response(exc)["message"], 422)
        except FileNotFoundError:
            # The handlers map a missing runtime dependency themselves, so this
            # is the lab file that left between two targets.
            target.failed("lab_missing", _LAB_MISSING, 404)
        except Exception:  # noqa: BLE001 - one node must not hide the others' results
            _logger.exception("Unexpected error in %s for node %s of lab %s", handler_name, node_id, lab_path)
            target.failed("internal_error", "Unexpected error; see the server log.", 500)
        else:
            after = (await _snapshot(runtime, lab_id, [node_id]))[node_id]
            if isinstance(response, dict) and response.get("code") == 200:
                target.succeeded(
                    desired,
                    after,
                    wiped=handler_name == "wipe_node",
                    wipe_summary=response.get("data") if handler_name == "wipe_node" else None,
                )
            else:
                code, message, http = _classify(response if isinstance(response, dict) else {})
                target.failed(code, message, http, after)


def _aggregate(operation: LifecycleOperation, scope: LifecycleScope, lab_display: str, revision: int,
               selected: list[int], targets: dict[int, _Target]) -> tuple[LifecycleResponse | JSONResponse,
                                                                        LifecycleResult]:
    """The lifecycle envelope for what happened to each target.

    HTTP 200 when at least one target reached its state; otherwise the
    highest refusal status, with the per-target results still in ``data``.
    """
    results = [targets[node_id].result() for node_id in selected]
    summary = OutcomeSummary(
        targets=len(results),
        applied=sum(result.outcome == "applied" for result in results),
        unchanged=sum(result.outcome == "unchanged" for result in results),
        failed=sum(result.outcome == "failed" for result in results),
    )
    _, past = _VERBS[operation]
    succeeded = summary.applied + summary.unchanged
    if summary.failed == 0:
        outcome = "success"
        message = (f"{succeeded} node{'s' if succeeded != 1 else ''} {past}." if succeeded
                   else f"No nodes to {_VERBS[operation][0]}.")
    elif succeeded == 0:
        outcome = "fail"
        first = next(result for result in results if result.outcome == "failed")
        message = f"0 of {summary.targets} node{'s' if summary.targets != 1 else ''} {past}: {first.message}"
    else:
        outcome = "partial"
        message = f"{succeeded} of {summary.targets} nodes {past}; {summary.failed} failed."

    result = LifecycleResult(
        lab=lab_display, revision=revision, operation=operation, scope=scope, outcome=outcome,
        summary=summary, results=results[:MAX_REPORTED_RESULTS], results_truncated=len(results) > MAX_REPORTED_RESULTS,
    )
    if outcome != "fail":
        return LifecycleResponse(status=outcome, message=message, data=result), result

    failed = [targets[node_id] for node_id in selected if targets[node_id].outcome == "failed"]
    status = max(target.http or 400 for target in failed)
    headers = {"Retry-After": "2"} if status == 503 and failed[0].code == "busy" else None
    response = JSONResponse(
        status_code=status,
        content={"code": status, "status": "fail", "reason": failed[0].code, "message": message,
                 "data": result.model_dump()},
        headers=headers,
    )
    return response, result


async def run_lifecycle(
    operation: LifecycleOperation,
    lab_path: str,
    node_ids: list[int] | None,
    scope: LifecycleScope,
    user: UserRead,
    db: AsyncSession,
    timeout: float = 0,
    *,
    expected_lab_id: str | None = None,
    token_id: uuid.UUID | None = None,
) -> LifecycleResponse | JSONResponse:
    """Start or stop ``node_ids`` (every node when ``None``) through the existing handlers.

    This is the one application operation behind the POST routes; the lab
    assistant can call it in-process with the same arguments. Wipe is not
    operable here: it runs only under an approval (``lab_approvals``).

    ``expected_lab_id`` refuses another lab at the path; every target stays bound
    to the id read here. ``token_id`` re-reads that token before each target.
    """
    if operation not in _OPERABLE:
        raise ValueError(f"{operation!r} is not available without an approval")
    try:
        lab_path, authorized_lab_id = await lifecycle_operations.authorize_target(user, lab_path, db)
        data = _read_lab_data(lab_path)
    except lifecycle_operations.OperationError as exc:
        return _refused(exc)
    except LegacyLabSchemaError as exc:
        return JSONResponse(status_code=422, content=_legacy_schema_response(exc))
    except FileNotFoundError:
        return _failure(404, _LAB_MISSING)
    except (PermissionError, labs.LabAccessDenied):
        return _failure(403, "Access denied.")
    if not lab_identity_matches(data, authorized_lab_id):
        return _failure(403, "Access denied.")
    if not lab_identity_matches(data, expected_lab_id):
        return _failure(412, LAB_IDENTITY_MESSAGE, reason=LAB_IDENTITY_REASON)

    nodes = _nodes(data)
    if node_ids is None:
        selected = sorted(nodes)
    else:
        unknown = [node_id for node_id in node_ids if node_id not in nodes]
        if unknown:
            if scope == "node":
                return _failure(404, _NODE_MISSING)
            return _failure(
                422, "Nodes are not in this lab: " + ", ".join(map(str, unknown)) + ".",
                reason="unknown_nodes", data={"node_ids": unknown},
            )
        selected = sorted(node_ids)

    lab_id = str(data.get("id", "")).strip()
    runtime = NodeRuntimeService()
    before = await _snapshot(runtime, lab_id, selected)
    targets = {node_id: _Target(node_id, nodes[node_id], before[node_id]) for node_id in selected}
    authorize = None
    if token_id is not None:
        authorize = partial(
            lifecycle_operations.service.authority,
            lifecycle_operations.RunnerCredential("token", token_id=token_id), user.username, operation,
            lab_path, expected_lab_id=lab_id,
        )
    await _run_targets(f"{operation}_node", lab_path, selected, targets, runtime, lab_id,
                       _DESIRED_STATE[operation], user, db, authorize=authorize)
    if timeout > 0:
        await _await_states(runtime, lab_id, list(targets.values()), _DESIRED_STATE[operation], timeout)
    response, _ = _aggregate(operation, scope, "/" + lab_path, _lab_revision(data), selected, targets)
    return response


def _guards(request: Request | None, expected_lab_id: str | None) -> dict:
    """What a POST lifecycle request adds to :func:`run_lifecycle`. A browser
    session without the header adds nothing."""
    guards: dict = {}
    if expected_lab_id is not None:
        guards["expected_lab_id"] = expected_lab_id
    principal = getattr(request.state, "api_token", None) if request is not None else None
    if principal is not None:
        guards["token_id"] = principal.id
    return guards


async def _single(operation: LifecycleOperation, lab_path: str, node_id: int,
                  body: LifecycleRequest | None, timeout: float, user: UserRead,
                  db: AsyncSession, **guards) -> LifecycleResponse | JSONResponse:
    if body is not None and body.node_ids is not None:
        return _failure(422, "node_ids is not accepted on a single-node route; the node is in the path.",
                        reason="node_ids_not_allowed")
    return await run_lifecycle(operation, lab_path, [node_id], "node", user, db, timeout, **guards)


def _selection(body: LifecycleRequest | None) -> tuple[list[int] | None, LifecycleScope]:
    """The bulk routes cover the listed nodes, or every node when none are listed."""
    if body is None or body.node_ids is None:
        return None, "all"
    return body.node_ids, "selected"


@router.post("/{lab_path:path}/nodes/{node_id}/start", dependencies=[LAB_ACCESS],
             response_model=LifecycleResponse, responses=_FAILURES)
async def start_node(lab_path: str, node_id: _NodeId, body: LifecycleRequest | None = None,
                     timeout: _Timeout = 0, current_user: UserRead = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db), request: Request = None,
                     expected_lab_id: ExpectedLabId = None):
    """Start one node through the existing start handler and report its observed state."""
    return await _single("start", lab_path, node_id, body, timeout, current_user, db,
                         **_guards(request, expected_lab_id))


@router.post("/{lab_path:path}/nodes/{node_id}/stop", dependencies=[LAB_ACCESS],
             response_model=LifecycleResponse, responses=_FAILURES)
async def stop_node(lab_path: str, node_id: _NodeId, body: LifecycleRequest | None = None,
                    timeout: _Timeout = 0, current_user: UserRead = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db), request: Request = None,
                    expected_lab_id: ExpectedLabId = None):
    """Stop one node through the existing stop handler and report its observed state."""
    return await _single("stop", lab_path, node_id, body, timeout, current_user, db,
                         **_guards(request, expected_lab_id))


@router.post("/{lab_path:path}/nodes/{node_id}/wipe", dependencies=[LAB_ACCESS])
async def wipe_node(lab_path: str, node_id: int):
    """Refused: wiping needs a human-approved request. See the wipe approvals routes."""
    return _approval_required()


# Mounted on the labs router rather than in main.py: these routes share its
# access dependency and helpers. ``app.routers.labs`` imports this module at
# its very end, so whichever of the modules is imported first, the names
# above resolve and the routes are included exactly once. The POST-only routes
# may follow the labs catch-all; lab_approvals mounts itself ahead of it.
@router.post("/{lab_path:path}/nodes/start", dependencies=[LAB_ACCESS],
             response_model=LifecycleResponse, responses=_FAILURES)
async def start_nodes(lab_path: str, body: LifecycleRequest | None = None, timeout: _Timeout = 0,
                      current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db),
                      request: Request = None, expected_lab_id: ExpectedLabId = None):
    """Start selected nodes or every node when node_ids is omitted."""
    selected, scope = _selection(body)
    return await run_lifecycle("start", lab_path, selected, scope, current_user, db, timeout,
                               **_guards(request, expected_lab_id))


@router.post("/{lab_path:path}/nodes/stop", dependencies=[LAB_ACCESS],
             response_model=LifecycleResponse, responses=_FAILURES)
async def stop_nodes(lab_path: str, body: LifecycleRequest | None = None, timeout: _Timeout = 0,
                     current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db),
                     request: Request = None, expected_lab_id: ExpectedLabId = None):
    """Stop selected nodes or every node when node_ids is omitted."""
    selected, scope = _selection(body)
    return await run_lifecycle("stop", lab_path, selected, scope, current_user, db, timeout,
                               **_guards(request, expected_lab_id))


labs.router.include_router(router)
import app.routers.lab_approvals  # noqa: E402,F401
import app.routers.lab_config_restore_approvals  # noqa: E402,F401

# ---- durable operations -------------------------------------------------------
# A separate router: its GET routes must be registered ahead of the labs
# catch-all ``GET /{lab_path:path}``, so the application includes it before the
# labs router.
history_router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)

_OperationId = Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]
_OPERATION_FAILURES = {
    code: {"model": LifecycleFailure, "description": text}
    for code, text in (
        (403, "Lab access denied, or the credential cannot run background operations."),
        (404, "No such lab, or no such operation for this lab and credential."),
        (409, "`idempotency_conflict`, `revision_conflict` or `lab_identity_changed`; nothing was changed."),
        (422, "Invalid selection or body; nothing was attempted."),
        (429, "Too many running or retained operations."),
        (503, "Shutting down, or progress could not be recorded."),
    )
}


def _refused(error: lifecycle_operations.OperationError) -> JSONResponse:
    return _failure(error.code, error.message, reason=error.reason, data=error.data, headers=error.headers)


@history_router.post("/{lab_path:path}/operations", dependencies=[LAB_ACCESS], status_code=202,
                     response_model=OperationResponse,
                     responses={**_OPERATION_FAILURES, 200: {"model": OperationResponse,
                                                            "description": "Replay of an earlier submission."}})
async def submit_operation(
    lab_path: str, body: OperationRequest, request: Request,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=128, pattern=r"^[!-~]+$")],
    current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db),
    expected_lab_id: ExpectedLabId = None,
):
    """Start or stop nodes in the background. Retrying with the same key never runs it twice."""
    if expected_lab_id is not None:
        if body.expected_lab_id not in (None, expected_lab_id):
            return _failure(422, f"{LAB_ID_HEADER} and expected_lab_id name different labs.",
                            reason="lab_id_conflict")
        body = body.model_copy(update={"expected_lab_id": expected_lab_id})
    try:
        credential = await lifecycle_operations.resolve_credential(request, current_user, db)
        operation, replayed = await lifecycle_operations.service.submit(
            db, current_user, credential, lab_path, body, idempotency_key,
        )
    except lifecycle_operations.OperationError as error:
        return _refused(error)
    code = 200 if replayed else 202
    response = OperationResponse(
        code=code, data=operation, replayed=replayed,
        message="Operation already submitted." if replayed else "Operation accepted.",
    )
    return JSONResponse(status_code=code, content=response.model_dump(mode="json"))


@history_router.get("/{lab_path:path}/operations", dependencies=[LAB_ACCESS],
                    response_model=OperationListResponse, responses=_OPERATION_FAILURES)
async def list_operations(
    lab_path: str, request: Request,
    limit: Annotated[int, Query(ge=1, le=MAX_OPERATION_PAGE)] = 20,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """The lab's operations visible to this credential, newest first, without targets."""
    try:
        credential = await lifecycle_operations.resolve_credential(request, current_user, db)
        operations, next_offset = await lifecycle_operations.service.history(
            db, current_user, credential, lab_path, limit, offset,
        )
    except lifecycle_operations.OperationError as error:
        return _refused(error)
    return OperationListResponse(message="Operations listed.",
                                 data=OperationPage(operations=operations, next_offset=next_offset))


@history_router.get("/{lab_path:path}/operations/{operation_id}", dependencies=[LAB_ACCESS],
                    response_model=OperationResponse, responses=_OPERATION_FAILURES)
async def get_operation(
    lab_path: str, operation_id: _OperationId, request: Request,
    wait: Annotated[float, Query(ge=0, le=MAX_OPERATION_WAIT_SECONDS, description=(
        "Seconds to wait for the operation to finish before answering."
    ))] = 0,
    current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """One operation with every target's outcome."""
    try:
        credential = await lifecycle_operations.resolve_credential(request, current_user, db)
        operation = await lifecycle_operations.service.get(
            db, current_user, credential, lab_path, operation_id, wait,
        )
    except lifecycle_operations.OperationError as error:
        return _refused(error)
    return OperationResponse(message=f"Operation is {operation.state}.", data=operation)


@history_router.post("/{lab_path:path}/operations/{operation_id}/cancel", dependencies=[LAB_ACCESS],
                     response_model=OperationResponse, responses=_OPERATION_FAILURES)
async def cancel_operation(
    lab_path: str, operation_id: _OperationId, request: Request,
    current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Skip nodes that have not started. A node already in flight finishes."""
    try:
        credential = await lifecycle_operations.resolve_credential(request, current_user, db)
        operation = await lifecycle_operations.service.cancel(
            db, current_user, credential, lab_path, operation_id,
        )
    except lifecycle_operations.OperationError as error:
        return _refused(error)
    return OperationResponse(message=f"Operation is {operation.state}.", data=operation)
