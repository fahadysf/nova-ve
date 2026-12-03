# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Guided lab tasks: the list, check my work, hints and progress (#564).

Routes live under ``/api/labs`` and must be included BEFORE ``labs.router``
(the suffixes below would otherwise be swallowed by the lab catch-all).

* ``GET .../tasks`` lists the tasks with every hint removed (and
  ``hints_available`` per step); a lab editor may add ``?include_hints=1``.
* ``PUT .../tasks`` replaces the list under the lab lock at a revision
  (``412 stale`` when the lab moved on). Editors and admins only.
* ``POST .../tasks/{task}/steps/{step}/check`` types the step's read-only
  check commands on the lab's nodes and stores what the device answered. It
  is the only thing that sets a step's status; no request carries one.
* ``POST .../tasks/{task}/steps/{step}/hint`` serves an authored hint.
* ``GET .../tasks/progress`` and ``POST .../tasks/progress/reset`` are the
  caller's own progress.
* A practice fault (#564 part 5c) is listed as a task ``fault:<fault_id>``
  with one step (its checks), to those who may see the fault while it is on
  the device. Its step is checked by the same route; it has no hints.

Audit events carry ids and counts, never output text.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers.labs import LAB_ACCESS, _recording_lab_file, _scoped_lab_path
from app.schemas.user import UserRead
from app.services import lab_faults, lab_tasks
from app.services.console_recording import recording_lab_id
from app.services.lab_lock import LabLockTimeout
from app.services.lab_service import LabService
from app.services.lab_tasks import TaskError

logger = logging.getLogger("nova-ve.lab_tasks")

router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)


class TasksBody(BaseModel):
    """The whole new list, and the lab revision it was written against."""

    model_config = ConfigDict(extra="forbid")

    tasks: Any
    revision: int = Field(ge=0)


class HintBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: Literal["nudge", "command", "solution"]
    confirm: StrictBool = False


def _ok(data: Any, message: str, status: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status, content={"code": status, "status": "success", "message": message, "data": data})


def _fail(exc: TaskError) -> JSONResponse:
    content: dict[str, Any] = {"code": exc.status, "status": "fail", "reason": exc.reason, "message": exc.message}
    if exc.path:
        content["path"] = exc.path
    content.update(exc.extra)
    return JSONResponse(status_code=exc.status, content=content)


def _open(request: Request, user: UserRead, lab_path: str) -> tuple[str, Any, dict]:
    """``(scoped path, lab file, lab data)`` for a lab the account (and any token) may open."""
    try:
        scoped = _scoped_lab_path(user, lab_path, treat_as_absolute=True)
        credential = getattr(request.state, "api_token", None)
        if credential is not None and not credential.permits_lab(scoped):
            raise PermissionError("Access denied.")
        lab_file = _recording_lab_file(scoped)
        data = LabService.read_lab_json_static(scoped)
    except PermissionError:
        raise TaskError("forbidden", "Access denied.") from None
    except FileNotFoundError:
        raise TaskError("not_found", "Lab does not exist.") from None
    except (OSError, ValueError):
        raise TaskError("unreadable", "The lab could not be read.") from None
    return scoped, lab_file, data


def _revision(data: dict) -> int:
    return lab_tasks._revision(data)


#: A task id in a path: an authored task's number, or a practice fault's ``fault:<fault_id>``.
_TASK_ID = Path(pattern=r"^([0-9]{1,10}|fault:[0-9a-f]{32})$")


async def _fault_tasks(user: UserRead, scoped: str, lab_file: Any, data: dict, db: Any) -> list[dict]:
    """The practice faults the caller may see that are still on the device, as tasks."""
    return await lab_faults.open_tasks(user, scoped, lab_file, data, db, recording_lab_id(lab_file, data))


@router.get("/{lab_path:path}/tasks/progress", dependencies=[LAB_ACCESS])
async def get_progress(
    lab_path: str, request: Request, current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The caller's own progress through the lab's tasks: per step the last check's status and evidence, and the hints used."""
    try:
        scoped, lab_file, data = await asyncio.to_thread(_open, request, current_user, lab_path)
    except TaskError as exc:
        return _fail(exc)
    progress = await lab_tasks.read_progress(lab_file, recording_lab_id(lab_file, data), current_user.username)
    tasks = [*lab_tasks.read_tasks(data), *await _fault_tasks(current_user, scoped, lab_file, data, db)]
    return _ok(lab_tasks.current_progress(tasks, progress), "Progress read.")


@router.post("/{lab_path:path}/tasks/progress/reset", dependencies=[LAB_ACCESS])
async def reset_progress(lab_path: str, request: Request, current_user: UserRead = Depends(get_current_user)):
    """Clear the caller's own progress in this lab."""
    try:
        _scoped, lab_file, data = await asyncio.to_thread(_open, request, current_user, lab_path)
    except TaskError as exc:
        return _fail(exc)
    progress = await lab_tasks.reset_progress(lab_file, recording_lab_id(lab_file, data), current_user.username)
    return _ok(progress, "Progress cleared.")


@router.get("/{lab_path:path}/tasks", dependencies=[LAB_ACCESS])
async def list_tasks(
    lab_path: str, request: Request, include_hints: bool = Query(False),
    current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """The lab's tasks without their hints, and with each check reduced to node, command and match (no patterns).

    ``include_hints=1`` is for those who may edit them: it adds the hints and the checks' patterns.
    ``unsupported`` counts entries in another format, which are kept but not listed.

    Practice faults the caller may see that are still on the device follow the authored tasks, as tasks with the
    id ``fault:<fault_id>``, ``fault`` set and one step; they are never part of the editor's list
    (``include_hints``), which a save writes back.
    """
    try:
        scoped, lab_file, data = await asyncio.to_thread(_open, request, current_user, lab_path)
    except TaskError as exc:
        return _fail(exc)
    writable = lab_tasks.can_write_tasks(current_user, data)
    if include_hints and not writable:
        return _fail(TaskError("forbidden", "Only the lab's editors may read its hints."))
    tasks = lab_tasks.public_tasks(lab_tasks.read_tasks(data), include_hints=include_hints)
    if not include_hints:
        tasks += lab_tasks.public_tasks(await _fault_tasks(current_user, scoped, lab_file, data, db))
    return _ok({
        "lab_id": str(data.get("id") or ""), "revision": _revision(data), "editable": writable,
        "unsupported": lab_tasks.unsupported_count(data), "tasks": tasks,
    }, "Tasks read.")


@router.put("/{lab_path:path}/tasks", dependencies=[LAB_ACCESS])
async def put_tasks(
    lab_path: str, body: TasksBody, request: Request, current_user: UserRead = Depends(get_current_user),
):
    """Replace the lab's tasks at ``revision`` (`412 stale` otherwise); the save bumps the revision."""
    try:
        scoped, _file, data = await asyncio.to_thread(_open, request, current_user, lab_path)
        if not lab_tasks.can_write_tasks(current_user, data):
            raise TaskError("forbidden", "Only the lab's editors may change its tasks.")
        result = await lab_tasks.save_tasks(scoped, body.tasks, revision=body.revision)
    except TaskError as exc:
        return _fail(exc)
    await lab_tasks.audit_saved(current_user.username, scoped, result, via="api")
    return _ok(result, "Tasks saved.")


@router.post("/{lab_path:path}/tasks/{task_id}/steps/{step_id}/check", dependencies=[LAB_ACCESS])
async def check_step(
    lab_path: str, step_id: int, request: Request, task_id: Annotated[str, _TASK_ID],
    current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Run the step's checks on the lab's consoles (read-only commands only) and store what the devices answered.

    Needs the assistant and its console tools turned on. The result is `done`, `not_done` or `error` with a reason;
    a step without checks answers `409 no_checks`. `task_id` is a task's number, or `fault:<fault_id>` for a
    practice fault's task (its one step is `1`).
    """
    try:
        scoped, _file, _data = await asyncio.to_thread(_open, request, current_user, lab_path)
        principal = getattr(request.state, "api_token", None)
        result = await lab_tasks.get_task_checker().check(
            user=current_user, scoped=scoped, task_id=task_id if task_id.startswith("fault:") else int(task_id),
            step_id=step_id, credential_id=getattr(principal, "credential_id", None) if principal else None, db=db,
        )
    except TaskError as exc:
        return _fail(exc)
    except (asyncio.CancelledError, LabLockTimeout):
        # A lab whose lock stayed busy: the global handler answers 503 with Retry-After.
        raise
    except Exception:  # noqa: BLE001 — a JSON envelope, never a stack trace
        logger.exception("Task check failed in %s", lab_path)
        return JSONResponse(status_code=500, content={
            "code": 500, "status": "fail", "reason": "internal_error", "message": "Unexpected error; see the server log.",
        })
    return _ok(result, "Step checked.")


@router.post("/{lab_path:path}/tasks/{task_id}/steps/{step_id}/hint", dependencies=[LAB_ACCESS])
async def hint_step(
    lab_path: str, task_id: int, step_id: int, body: HintBody, request: Request,
    current_user: UserRead = Depends(get_current_user),
):
    """Serve the author's hint at a level. The full solution needs `confirm: true`; no authored hint answers `404 no_hint`."""
    try:
        _scoped, lab_file, data = await asyncio.to_thread(_open, request, current_user, lab_path)
        hint = await lab_tasks.serve_hint(
            user=current_user, lab_file=lab_file, lab_data=data, task_id=task_id, step_id=step_id,
            level=body.level, confirm=body.confirm,
        )
    except TaskError as exc:
        return _fail(exc)
    return _ok(hint, "Hint served.")
