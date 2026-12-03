# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Console snippets API (#429): eligibility, preview, runs and their artifacts.

Routes live under ``/api/labs`` and must be included BEFORE ``labs.router``
so discovery and run paths win over the lab catch-all, like recordings.

Three groups:

* Node console — ``GET /{lab}/nodes/{node}/snippets`` lists what the caller's
  attached built-in console may run and which relay it is bound to (by the
  optional ``attachment`` nonce), ``POST …/preview`` resolves the typed
  variables into commands, and ``POST …/runs`` starts an asynchronous run on
  that exact relay. Nothing is written to a console before every check passes.
* Lab discovery — list definitions with matching lab node IDs.
* Lab history — list, read, cancel, download, view and delete runs. Visibility
  follows the recordings policy: the run's actor, the lab owner and admins.
  Every endpoint checks it on its own.

Audit events carry metadata only (ids, revision, status, counts) — never
commands, variable values or console output.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers.labs import (
    LAB_ACCESS,
    LegacyLabSchemaError,
    _legacy_schema_response,
    _read_lab_data,
    _recording_lab_file,
    _scoped_lab_path,
)
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.console_recording import attachment_problem, get_console_recorder, recording_lab_id
from app.services.console_snippets import (
    CONTENT_HEAD_BYTES,
    FINISHED_STATUSES,
    SnippetStartError,
    get_snippet_runner,
)
from app.services.lab_service import LabService

_logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/labs", tags=["snippets"], responses=COMMON_RESPONSES)

ConsoleRole = Literal["primary", "second"]
RunStatus = Literal["running", "succeeded", "failed", "cancelled", "interrupted"]


def _ok(message: str, data: Any) -> dict:
    return {"code": 200, "status": "success", "message": message, "data": data}


def _fail(message: str, *, code: int, reason: str | None = None, data: dict | None = None) -> dict:
    payload = dict(data or {})
    if reason is not None:
        payload["reason"] = reason
    return {"code": code, "status": "fail", "message": message, "data": payload or None}


def _lab(current_user: UserRead, lab_path: str):
    """``(scoped path, lab file, lab data)`` or the error response to return."""
    try:
        scoped = _scoped_lab_path(current_user, lab_path, treat_as_absolute=True)
        lab_file = _recording_lab_file(scoped)
        return scoped, lab_file, _read_lab_data(scoped)
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except PermissionError as exc:
        return _fail(str(exc), code=403)
    except FileNotFoundError:
        return _fail("Lab does not exist (60038).", code=404)
    except ValueError as exc:
        return _fail(f"Invalid lab or snippet path ({exc}).", code=400)


def _node(lab_data: dict, node_id: int) -> dict | None:
    node = (lab_data.get("nodes") or {}).get(str(node_id))
    return node if isinstance(node, dict) else None


def _start_error(exc: SnippetStartError) -> dict:
    """A refusal with its ``reason`` and, for bad input, the fields to mark.

    ``field`` is the bare name of the first offending variable at the top
    level — the shape the console runner compares against its form — and
    ``fields`` maps every offending variable to its reason.
    """
    data = {"reason": exc.reason}
    if exc.field:
        data["field"] = exc.field
    if exc.fields:
        data["fields"] = exc.fields
    response = _fail(exc.message, code=exc.code, data=data)
    if exc.field:
        response["field"] = exc.field
    if exc.fields:
        response["fields"] = exc.fields
    return response


def _html5_denied(current_user: UserRead) -> dict | None:
    """Snippets drive the built-in (HTML5) console, so they need that access.

    Checked before anything is discovered, previewed or started — the same
    entitlement ``node_html5`` enforces when a console is opened.
    """
    if getattr(current_user, "html5", True):
        return None
    return _fail("HTML5 console access is disabled for this user.", code=403)


# ---------------------------------------------------------------------------
# Node console: what may run, preview, start
# ---------------------------------------------------------------------------


@router.get("/{lab_path:path}/nodes/{node_id}/snippets", dependencies=[LAB_ACCESS])
async def node_snippets(
    lab_path: str,
    node_id: int,
    console: ConsoleRole = "primary",
    attachment: str | None = None,
    current_user: UserRead = Depends(get_current_user),
):
    """Snippets the caller's attached console may run, and the relay it is bound to.

    ``attachment`` is the nonce of one console launch. With it, only the
    ready relay launched with that nonce is reported, so two windows of the
    same account never resolve to each other's console; without it (older
    clients) the latest relay for the user and node is used.

    Lists every definition written for this console role, with image matches
    first. ``out_of_scope`` flags an image mismatch.
    """
    if (denied := _html5_denied(current_user)) is not None:
        return denied
    if (problem := attachment_problem(attachment)) is not None:
        return _fail(problem, code=400)
    lab = _lab(current_user, lab_path)
    if isinstance(lab, dict):
        return lab
    _, lab_file, lab_data = lab
    if _node(lab_data, node_id) is None:
        return _fail("Node does not exist.", code=404)
    answer = get_snippet_runner().eligible(
        lab_file=lab_file,
        lab_id=recording_lab_id(lab_file, lab_data),
        lab_data=lab_data,
        node_id=node_id,
        console=console,
        username=current_user.username,
        recorder=get_console_recorder(),
        attachment=attachment or None,
    )
    return _ok("OK", answer)


@router.get("/{lab_path:path}/snippet-catalog", dependencies=[LAB_ACCESS])
def lab_snippets(
    lab_path: str,
    current_user: UserRead = Depends(get_current_user),
):
    """List snippets with the IDs of the lab's nodes whose images match."""
    if (denied := _html5_denied(current_user)) is not None:
        return denied
    lab = _lab(current_user, lab_path)
    if isinstance(lab, dict):
        return lab
    _, _, lab_data = lab
    return _ok("OK", get_snippet_runner().lab_snippets(lab_data))


class PreviewBody(BaseModel):
    variables: dict[str, Any] = Field(default_factory=dict)
    revision: str = Field(min_length=1, max_length=64)
    console: ConsoleRole = "primary"


class StartBody(PreviewBody):
    # Id of the exact relay the caller saw in the eligibility response.
    console_session: str = Field(min_length=1, max_length=64)
    # Node runtime generation from the same response.
    runtime_generation: str = Field(min_length=1, max_length=64)


@router.post("/{lab_path:path}/nodes/{node_id}/snippets/{snippet_id}/preview", dependencies=[LAB_ACCESS])
async def preview_snippet(
    lab_path: str,
    node_id: int,
    snippet_id: str,
    body: PreviewBody,
    current_user: UserRead = Depends(get_current_user),
):
    """The resolved plan exactly as a start would send it. Touches no console."""
    if (denied := _html5_denied(current_user)) is not None:
        return denied
    lab = _lab(current_user, lab_path)
    if isinstance(lab, dict):
        return lab
    _, _, lab_data = lab
    if _node(lab_data, node_id) is None:
        return _fail("Node does not exist.", code=404)
    try:
        preview = get_snippet_runner().preview(
            lab_data=lab_data,
            node_id=node_id,
            console=body.console,
            snippet_id=snippet_id,
            revision=body.revision,
            variables=body.variables,
        )
    except SnippetStartError as exc:
        return _start_error(exc)
    return _ok("Snippet preview.", preview)


@router.post("/{lab_path:path}/nodes/{node_id}/snippets/{snippet_id}/runs", dependencies=[LAB_ACCESS])
async def start_snippet_run(
    lab_path: str,
    node_id: int,
    snippet_id: str,
    body: StartBody,
    current_user: UserRead = Depends(get_current_user),
):
    """Start a run on the caller's attached console and return it immediately.

    The run takes exclusive control of that console until it ends. Refusals
    carry a ``reason``: an unavailable definition, a changed definition,
    a busy or replaced console, a restarted node, a console
    that is not at an idle prompt, missing privilege or invalid variables.
    Nothing is sent in any of those cases.
    """
    if (denied := _html5_denied(current_user)) is not None:
        return denied
    lab = _lab(current_user, lab_path)
    if isinstance(lab, dict):
        return lab
    scoped, lab_file, lab_data = lab
    if _node(lab_data, node_id) is None:
        return _fail("Node does not exist.", code=404)
    context = audit_service.node_context(
        lab_data, node_id, scoped, detail={"console_mode": body.console, "snippet_id": snippet_id}
    )
    try:
        run = get_snippet_runner().start(
            lab_file=lab_file,
            lab_id=recording_lab_id(lab_file, lab_data),
            lab_data=lab_data,
            node_id=node_id,
            console=body.console,
            username=current_user.username,
            snippet_id=snippet_id,
            revision=body.revision,
            variables=body.variables,
            console_session=body.console_session,
            runtime_generation=body.runtime_generation,
            recorder=get_console_recorder(),
            audit=context,
        )
    except SnippetStartError as exc:
        return _start_error(exc)
    except OSError:
        _logger.exception("Could not store snippet run for node %s", node_id)
        return _fail("Could not save the snippet run.", code=500)
    detail = dict(context.get("detail") or {})
    await audit_service.record(
        "snippet.run",
        actor=current_user.username,
        **{key: value for key, value in context.items() if key != "detail"},
        detail={
            **detail,
            "run_id": run["id"],
            "snippet_name": run["snippet_name"],
            "revision": run["snippet_revision"],
            "step_count": run["step_count"],
            # Present only when the node's image did not match.
            **({"out_of_scope": run["out_of_scope"]} if run["out_of_scope"] else {}),
        },
    )
    return _ok("Snippet run started.", run)


# ---------------------------------------------------------------------------
# Lab history: visibility follows the recordings policy
# ---------------------------------------------------------------------------


async def _can_view_all(current_user: UserRead, scoped: str, db: AsyncSession) -> bool:
    """Admins and the lab owner see every run of a lab."""
    if current_user.role == "admin":
        return True
    lab = await LabService(db).get_lab_by_filename(scoped)
    return lab is not None and lab.owner == current_user.username


async def _visible_run(
    current_user: UserRead, lab_path: str, run_id: str, db: AsyncSession
) -> tuple[dict, str, Path, str, dict] | dict:
    """``(record, scoped path, lab file, lab id, lab data)`` for a caller who
    may see the run, or the error response to return."""
    lab = _lab(current_user, lab_path)
    if isinstance(lab, dict):
        return lab
    scoped, lab_file, lab_data = lab
    lab_id = recording_lab_id(lab_file, lab_data)
    try:
        record = get_snippet_runner().get_run(lab_file=lab_file, lab_id=lab_id, run_id=run_id)
    except ValueError as exc:
        return _fail(f"Invalid snippet path ({exc}).", code=400)
    except FileNotFoundError:
        return _fail("Snippet run not found.", code=404)
    if record.get("actor") != current_user.username and not await _can_view_all(current_user, scoped, db):
        # Another user's run is not this caller's business — not even its existence.
        return _fail("Snippet run not found.", code=404)
    return record, scoped, lab_file, lab_id, lab_data


@router.get("/{lab_path:path}/snippets/runs", dependencies=[LAB_ACCESS])
async def list_snippet_runs(
    lab_path: str,
    node_id: int | None = None,
    snippet_id: str = "",
    status: RunStatus | None = None,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Accessible runs of a lab, newest first, with node/snippet/status filters."""
    lab = _lab(current_user, lab_path)
    if isinstance(lab, dict):
        return lab
    scoped, lab_file, lab_data = lab
    runs = get_snippet_runner().list_runs(lab_file=lab_file, lab_id=recording_lab_id(lab_file, lab_data))
    if not await _can_view_all(current_user, scoped, db):
        runs = [run for run in runs if run.get("actor") == current_user.username]
    if node_id is not None:
        runs = [run for run in runs if run.get("node_id") == node_id]
    if snippet_id:
        runs = [run for run in runs if run.get("snippet_id") == snippet_id]
    if status is not None:
        runs = [run for run in runs if run.get("status") == status]
    return _ok("OK", runs)


@router.get("/{lab_path:path}/snippets/runs/{run_id}", dependencies=[LAB_ACCESS])
async def get_snippet_run(
    lab_path: str,
    run_id: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    found = await _visible_run(current_user, lab_path, run_id, db)
    if isinstance(found, dict):
        return found
    return _ok("OK", found[0])


@router.post("/{lab_path:path}/snippets/runs/{run_id}/cancel", dependencies=[LAB_ACCESS])
async def cancel_snippet_run(
    lab_path: str,
    run_id: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Ask a running snippet to stop; its console input is returned when it ends."""
    found = await _visible_run(current_user, lab_path, run_id, db)
    if isinstance(found, dict):
        return found
    _, scoped, lab_file, lab_id, lab_data = found
    run, was_running = get_snippet_runner().cancel(lab_file=lab_file, lab_id=lab_id, run_id=run_id)
    if was_running:
        await audit_service.record(
            "snippet.cancel",
            actor=current_user.username,
            **audit_service.node_context(
                lab_data,
                run["node_id"],
                scoped,
                detail={
                    "run_id": run_id,
                    "snippet_id": run.get("snippet_id"),
                    "snippet_name": run.get("snippet_name"),
                    "console_mode": run.get("console"),
                },
            ),
        )
    return _ok("Cancellation requested." if was_running else "Snippet run is not running.", run)


class SnippetFileResponse(FileResponse):
    """A capture download that answers 404 if the file vanished after authorization."""

    async def __call__(self, scope, receive, send):
        path = Path(self.path)
        if path.resolve() != path or not path.is_file():
            response = JSONResponse({"code": 404, "status": "fail", "message": "Capture not found."})
            await response(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


@router.get("/{lab_path:path}/snippets/runs/{run_id}/files/{capture}", dependencies=[LAB_ACCESS])
async def download_snippet_file(
    lab_path: str,
    run_id: str,
    capture: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """One published capture as a text file."""
    found = await _visible_run(current_user, lab_path, run_id, db)
    if isinstance(found, dict):
        return found
    _, _, lab_file, lab_id, _ = found
    try:
        path = get_snippet_runner().artifact_path(lab_file=lab_file, lab_id=lab_id, run_id=run_id, name=capture)
    except ValueError as exc:
        return _fail(f"Invalid capture name ({exc}).", code=400)
    except FileNotFoundError:
        return _fail("Capture not found.", code=404)
    return SnippetFileResponse(
        path,
        media_type="text/plain; charset=utf-8",
        filename=path.name,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/{lab_path:path}/snippets/runs/{run_id}/files/{capture}/content", dependencies=[LAB_ACCESS])
async def snippet_file_content(
    lab_path: str,
    run_id: str,
    capture: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Plain text of one capture for the in-browser viewer (head-capped)."""
    found = await _visible_run(current_user, lab_path, run_id, db)
    if isinstance(found, dict):
        return found
    _, _, lab_file, lab_id, _ = found
    try:
        path = get_snippet_runner().artifact_path(lab_file=lab_file, lab_id=lab_id, run_id=run_id, name=capture)
        with path.open("rb") as handle:
            raw = handle.read(CONTENT_HEAD_BYTES + 1)
    except ValueError as exc:
        return _fail(f"Invalid capture name ({exc}).", code=400)
    except FileNotFoundError:
        return _fail("Capture not found.", code=404)
    except OSError:
        _logger.exception("Could not read snippet capture %s of run %s", capture, run_id)
        return _fail("Could not read the capture.", code=500)
    truncated = len(raw) > CONTENT_HEAD_BYTES
    return _ok("OK", {"name": capture, "text": raw[:CONTENT_HEAD_BYTES].decode("utf-8", errors="replace"), "truncated": truncated})


@router.delete("/{lab_path:path}/snippets/runs/{run_id}", dependencies=[LAB_ACCESS])
async def delete_snippet_run(
    lab_path: str,
    run_id: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a finished run and its captures. A running run must be cancelled first."""
    found = await _visible_run(current_user, lab_path, run_id, db)
    if isinstance(found, dict):
        return found
    record, scoped, lab_file, lab_id, lab_data = found
    if record.get("status") not in FINISHED_STATUSES:
        return _fail("Cancel the snippet run before deleting it.", code=409, reason="run_active")
    try:
        get_snippet_runner().delete_run(lab_file=lab_file, lab_id=lab_id, run_id=run_id)
    except ValueError as exc:
        return _fail(str(exc), code=409, reason="run_active")
    except FileNotFoundError:
        return _fail("Snippet run not found.", code=404)
    except OSError:
        _logger.exception("Could not delete snippet run %s", run_id)
        return _fail("Could not delete the snippet run.", code=500)
    await audit_service.record(
        "snippet.run_delete",
        actor=current_user.username,
        **audit_service.node_context(
            lab_data,
            record["node_id"],
            scoped,
            detail={
                "run_id": run_id,
                "snippet_id": record.get("snippet_id"),
                "snippet_name": record.get("snippet_name"),
                "console_mode": record.get("console"),
                "run_actor": record.get("actor"),
                "status": record.get("status"),
                "captures": len(record.get("artifacts") or []),
            },
        ),
    )
    return _ok("Snippet run deleted.", {"id": run_id})
