# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Practice faults of a lab (#564 part 5c): list, reveal and restore.

Routes live under ``/api/labs`` and must be included BEFORE ``labs.router``
(the suffixes below would otherwise be swallowed by the lab catch-all).

A fault is typed on a node by an approved (or, in Autonomous mode, an
automatically applied) ``inject_fault`` request, after the server saved the
node's configuration to a checkpoint file on the device. These routes read the
server's record of it, so they work after the conversation is gone and after a
restart. Each record is open to its creator, the lab's owner and
administrators; anyone else is answered ``404``. They are a person's own:
no token may call them.

* ``GET .../faults`` lists the faults without what they changed.
* ``POST .../faults/{id}/reveal`` with ``{"confirm": true}`` returns the lines
  the fault typed.
* ``POST .../faults/{id}/restore`` asks for a ``console_restore`` plan back to
  the checkpoint file, applied like any restore (``POST
  /api/lab-assistant/plans/{plan}/apply`` with ``{"confirm": true}``).
"""

from __future__ import annotations

import asyncio
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers.labs import LAB_ACCESS
from app.routers.lab_tasks import _fail as _task_fail, _ok, _open
from app.schemas.user import UserRead
from app.services import lab_faults
from app.services.console_recording import recording_lab_id
from app.services.lab_faults import FaultError
from app.services.lab_tasks import TaskError

router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)

_FAULT_ID = Path(pattern=r"^[0-9a-f]{32}$")


class RevealBody(BaseModel):
    """Revealing a fault ends the exercise's puzzle: the caller confirms it."""

    model_config = ConfigDict(extra="forbid")

    confirm: StrictBool


def _fail(exc: FaultError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status, content={"code": exc.status, "status": "fail", "reason": exc.reason, "message": exc.message},
    )


async def _lab(request: Request, user: UserRead, lab_path: str) -> tuple[str, Any, dict]:
    return await asyncio.to_thread(_open, request, user, lab_path)


@router.get("/{lab_path:path}/faults", dependencies=[LAB_ACCESS])
async def list_faults(
    lab_path: str, request: Request, current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The lab's practice faults the caller may see, oldest first: title, node, state and times, never what they changed.

    `state` is `active`, `revealed`, `restored` or `gone` (the lab was replaced, or the node removed or replaced).
    """
    try:
        scoped, lab_file, data = await _lab(request, current_user, lab_path)
    except TaskError as exc:
        return _task_fail(exc)
    lab_id = recording_lab_id(lab_file, data)
    faults = [
        lab_faults.public_view(record, state)
        for record, state in await lab_faults.visible(current_user, scoped, lab_file, data, db, lab_id)
    ]
    return _ok({"lab_id": lab_id, "faults": faults}, "Practice faults read.")


@router.post("/{lab_path:path}/faults/{fault_id}/reveal", dependencies=[LAB_ACCESS])
async def reveal_fault(
    lab_path: str, fault_id: Annotated[str, _FAULT_ID], body: RevealBody, request: Request,
    current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Return the lines the fault typed, its title and node. Needs `{"confirm": true}` (`409 confirm_required` otherwise).

    The first reveal of a fault that is still on the device marks it `revealed`. Audited as `assistant.fault_reveal`
    (ids and the number of lines).
    """
    try:
        scoped, lab_file, data = await _lab(request, current_user, lab_path)
    except TaskError as exc:
        return _task_fail(exc)
    try:
        record = await lab_faults.find(current_user, scoped, lab_file, db, fault_id, recording_lab_id(lab_file, data))
        if body.confirm is not True:
            raise FaultError(409, "confirm_required", "Revealing the fault shows its answer: confirm it.")
    except FaultError as exc:
        return _fail(exc)
    state = lab_faults.state_of(record, recording_lab_id(lab_file, data), data)

    def reveal(stored: dict) -> None:
        if not stored.get("revealed_at"):
            stored["revealed_at"] = time.time()
        if stored.get("state") == lab_faults.ACTIVE and state == lab_faults.ACTIVE:
            stored["state"] = lab_faults.REVEALED

    stored = await lab_faults.update_record(lab_file, fault_id, reveal, lab_id=str(record.get("lab_id"))) or record
    await lab_faults.audit("assistant.fault_reveal", current_user.username, scoped, {
        "fault_id": fault_id, "lab_id": record.get("lab_id"), "node_id": record.get("node_id"),
        "lines": len(record.get("lines") or []),
    })
    view = lab_faults.public_view(stored, lab_faults.state_of(stored, recording_lab_id(lab_file, data), data))
    sent = record.get("sent_lines")
    return _ok({
        **view, "lines": list(record.get("lines") or []),
        # A partial fault: the indexes of the lines that reached the device, or null when the run could not tell.
        "sent_lines": list(sent) if record.get("partial") and isinstance(sent, list) else None,
        "node": {"node_id": record.get("node_id"), "name": record.get("node_name")},
    }, "Practice fault revealed.")


@router.post("/{lab_path:path}/faults/{fault_id}/restore", status_code=201, dependencies=[LAB_ACCESS])
async def restore_fault(
    lab_path: str, fault_id: Annotated[str, _FAULT_ID], request: Request,
    current_user: UserRead = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Ask for a `console_restore` plan that puts the node back to the configuration saved right before the fault.

    Nothing runs until you apply the plan with `{"confirm": true}` (`POST /api/lab-assistant/plans/{id}/apply`); it is
    never applied automatically and saves nothing. The plan's `preview.diff.startup_note` says what the restore
    leaves in the startup configuration. When it succeeds the fault is `restored`. Refusals:
    `404 not_found`, `409 fault_gone` (the lab was replaced or the node removed or replaced; the fault is marked
    `gone`), `409 fault_restored`, `409 node_not_running`, `403 console_disabled`, `403 mode_not_allowed`,
    `409 snapshot_unrestorable`.
    """
    # The assistant service the assistant's own routes use, so a plan made here is applied there.
    from app.routers import lab_assistant as assistant_routes
    from app.services.lab_assistant import AssistantRefusal

    try:
        scoped, lab_file, data = await _lab(request, current_user, lab_path)
    except TaskError as exc:
        return _task_fail(exc)
    try:
        plan = await assistant_routes.lab_assistant.create_fault_restore_plan(
            current_user, scoped, lab_file, data, fault_id, db,
        )
    except AssistantRefusal as exc:
        return JSONResponse(status_code=exc.status, content={
            "code": exc.status, "status": "fail", "reason": exc.reason, "message": exc.message,
        })
    return _ok(plan, "Restore plan ready for your confirmation.", status=201)
