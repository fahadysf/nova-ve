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

Wipe is destructive and is not reachable from here: the single-node POST
route is refused, and the bulk route is owned by ``lab_approvals``, which
applies a wipe under a human-approved, credential-bound approval.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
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
    MAX_WAIT_SECONDS,
    LifecycleErrorResponse,
    LifecycleOperation,
    LifecycleRequest,
    LifecycleResponse,
    LifecycleResult,
    LifecycleScope,
    ObservedState,
    OutcomeSummary,
    TargetResult,
)
from app.schemas.user import UserRead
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

    def succeeded(self, desired: ObservedState, after: dict, *, wiped: bool = False) -> None:
        self.after = after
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


def _display_path(user: UserRead, lab_path: str) -> str:
    return "/" + labs._scoped_lab_path(user, lab_path, treat_as_absolute=True).strip("/")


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
                       user: UserRead, db: AsyncSession) -> None:
    """Run the existing per-node handler for each target, in order.

    Fills each target's outcome; a refusal or error of one node never stops
    the others and never raises.
    """
    handler = getattr(labs, handler_name)
    for node_id in selected:
        target = targets[node_id]
        try:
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
                target.succeeded(desired, after, wiped=handler_name == "wipe_node")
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
) -> LifecycleResponse | JSONResponse:
    """Start or stop ``node_ids`` (every node when ``None``) through the existing handlers.

    This is the one application operation behind the POST routes; the lab
    assistant can call it in-process with the same arguments. Wipe is not
    operable here: it runs only under an approval (``lab_approvals``).
    """
    if operation not in _OPERABLE:
        raise ValueError(f"{operation!r} is not available without an approval")
    try:
        data = _read_lab_data(labs._scoped_lab_path(user, lab_path, treat_as_absolute=True))
    except LegacyLabSchemaError as exc:
        return JSONResponse(status_code=422, content=_legacy_schema_response(exc))
    except FileNotFoundError:
        return _failure(404, _LAB_MISSING)
    except PermissionError:
        return _failure(403, "Access denied.")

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
    await _run_targets(f"{operation}_node", lab_path, selected, targets, runtime, lab_id,
                       _DESIRED_STATE[operation], user, db)
    if timeout > 0:
        await _await_states(runtime, lab_id, list(targets.values()), _DESIRED_STATE[operation], timeout)
    response, _ = _aggregate(operation, scope, _display_path(user, lab_path), _lab_revision(data), selected, targets)
    return response


async def _single(operation: LifecycleOperation, lab_path: str, node_id: int,
                  body: LifecycleRequest | None, timeout: float, user: UserRead,
                  db: AsyncSession) -> LifecycleResponse | JSONResponse:
    if body is not None and body.node_ids is not None:
        return _failure(422, "node_ids is not accepted on a single-node route; the node is in the path.",
                        reason="node_ids_not_allowed")
    return await run_lifecycle(operation, lab_path, [node_id], "node", user, db, timeout)


def _selection(body: LifecycleRequest | None) -> tuple[list[int] | None, LifecycleScope]:
    """The bulk routes cover the listed nodes, or every node when none are listed."""
    if body is None or body.node_ids is None:
        return None, "all"
    return body.node_ids, "selected"


@router.post("/{lab_path:path}/nodes/{node_id}/start", dependencies=[LAB_ACCESS],
             response_model=LifecycleResponse, responses=_FAILURES)
async def start_node(lab_path: str, node_id: _NodeId, body: LifecycleRequest | None = None,
                     timeout: _Timeout = 0, current_user: UserRead = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)):
    """Start one node through the existing start handler and report its observed state."""
    return await _single("start", lab_path, node_id, body, timeout, current_user, db)


@router.post("/{lab_path:path}/nodes/{node_id}/stop", dependencies=[LAB_ACCESS],
             response_model=LifecycleResponse, responses=_FAILURES)
async def stop_node(lab_path: str, node_id: _NodeId, body: LifecycleRequest | None = None,
                    timeout: _Timeout = 0, current_user: UserRead = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)):
    """Stop one node through the existing stop handler and report its observed state."""
    return await _single("stop", lab_path, node_id, body, timeout, current_user, db)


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
                      current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Start selected nodes or every node when node_ids is omitted."""
    selected, scope = _selection(body)
    return await run_lifecycle("start", lab_path, selected, scope, current_user, db, timeout)


@router.post("/{lab_path:path}/nodes/stop", dependencies=[LAB_ACCESS],
             response_model=LifecycleResponse, responses=_FAILURES)
async def stop_nodes(lab_path: str, body: LifecycleRequest | None = None, timeout: _Timeout = 0,
                     current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Stop selected nodes or every node when node_ids is omitted."""
    selected, scope = _selection(body)
    return await run_lifecycle("stop", lab_path, selected, scope, current_user, db, timeout)


labs.router.include_router(router)
import app.routers.lab_approvals  # noqa: E402,F401