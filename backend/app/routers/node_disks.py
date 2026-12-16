# SPDX-License-Identifier: Apache-2.0

"""Node disk inventory and operations (#701).

A node's disks are objects with a stable identity instead of a bus and slot
derived from overlay file names. The layout itself lives in the node's
``extras.disks`` (validated by ``app.schemas.node.validate_disks``).

The GET is the read path (Lane 1): what a node's disks are, where they sit,
which one boots, and which work-directory files no plan references — nothing
is created, moved or linked. The mutating routes (Lane 2) migrate a legacy
node's effective plan into a layout and reshape a managed one, on stopped
nodes only, behind the crash-safe journal of
:class:`app.services.node_disk_ops.NodeDiskOperations`.
"""

from __future__ import annotations

import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers.labs import (
    LAB_ACCESS,
    LegacyLabSchemaError,
    _existing_lab_path,
    _lab_revision,
    _legacy_schema_response,
    _locked_lab,
    _on_owner,
    _read_lab_data,
    _stale_if_match,
)
from app.schemas.node_disks import (
    AddDiskBody,
    AttachDiskBody,
    DisksOpBody,
    GrowDiskBody,
    MigrateDisksBody,
    MoveDiskBody,
    SwapDisksBody,
)
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.async_utils import run_mutation
from app.services.cluster.protocol import ClusterError
from app.services.cluster.service import cluster_service
from app.services.lab_lock import LabLockTimeout
from app.services.node_disk_ops import DiskOpError, NodeDiskOperations, _layout_token
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.ws_hub import ws_hub

router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)

_LAB_MISSING = {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
_NODE_MISSING = {"code": 404, "status": "fail", "message": "Node does not exist."}


@router.get("/{lab_path:path}/nodes/{node_id}/disks", dependencies=[LAB_ACCESS],
            summary="List a node's disks")
async def list_node_disks(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        data = _read_lab_data(_existing_lab_path(lab_path))
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
    except PermissionError:
        return {"code": 403, "status": "fail", "message": "Access denied."}

    if not isinstance((data.get("nodes") or {}).get(str(node_id)), dict):
        return _NODE_MISSING

    try:
        inventory = await _on_owner(
            str(data.get("id")), node_id,
            lambda: NodeRuntimeService().node_disks(data, node_id),
        )
    except NodeRuntimeError as exc:
        return {"code": 400, "status": "fail", "message": str(exc)}

    return {"code": 200, "status": "success", "message": "Node disks listed.", "data": inventory}


# ---- mutating operations (#701 Lane 2) ---------------------------------------


def _disk_op_error(exc: DiskOpError) -> JSONResponse:
    content: dict[str, Any] = {"code": exc.code, "status": "fail", "message": str(exc)}
    if exc.reason is not None:
        content["reason"] = exc.reason
    return JSONResponse(status_code=exc.code, content=content)


_MESSAGES = {
    "migrate": "Node disks migrated to a managed layout.",
    "move": "Node disk moved.",
    "swap": "Node disks swapped.",
    "detach": "Node disk detached.",
    "attach": "Node disk attached.",
    "add": "Node disk added.",
    "grow": "Node disk grown.",
    "delete": "Node disk deleted.",
}


async def _mutate_disks(
    lab_path: str,
    node_id: int,
    op: str,
    payload: dict[str, Any],
    current_user: UserRead,
    db: AsyncSession,
    if_match: str | None,
    *,
    force: bool,
) -> JSONResponse | dict[str, Any]:
    """Drive one mutating disk operation through its three phases.

    Checks the revision before anything is touched and again under the lab
    lock (like node deletion), holds the cluster's node exclusive lock
    throughout so no start can slip in, runs the file phases in workers
    under the node lifecycle lock, and persists the resulting layout under
    the lab file lock — the only write to ``lab.json``.
    """
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = _read_lab_data(scoped_path)
    except LegacyLabSchemaError as exc:
        return _legacy_schema_response(exc)
    except FileNotFoundError:
        return _LAB_MISSING
    except PermissionError:
        return {"code": 403, "status": "fail", "message": "Access denied."}

    node = (data.get("nodes") or {}).get(str(node_id))
    if not isinstance(node, dict):
        return _NODE_MISSING
    if str(node.get("type") or "") != "qemu":
        return _disk_op_error(
            DiskOpError(422, "Disks are managed for QEMU nodes only.", reason="not_qemu")
        )
    # Before anything is touched: a stale caller must not cost a node its disks.
    if (stale := _stale_if_match(if_match, data)) is not None:
        return stale

    audit_context = audit_service.node_context(data, node_id, scoped_path)
    lab_id = str(data.get("id", ""))
    ops = NodeDiskOperations()
    revision: int | None = None
    try:
        await cluster_service.require_state(db)
        async with cluster_service.exclusive(lab_id, [node_id]):
            # Cheap refusal before anything is staged; re-checked under the
            # lifecycle lock inside begin().
            await run_mutation(ops.refuse_if_running, data, node_id)

            outcome, _ = await run_mutation(ops.begin, data, node_id, op, payload, force=force)

            if outcome.get("changed"):
                # The metadata write — the only lab-file write of the
                # operation, applied to the file as it is now.
                async with _locked_lab(scoped_path) as (lab, error):
                    if error is not None:
                        return error
                    locked = lab.data.get("nodes", {}).get(str(node_id))
                    if not isinstance(locked, dict) or locked.get("type") != "qemu":
                        return _NODE_MISSING
                    if (stale := _stale_if_match(if_match, lab.data)) is not None:
                        # File steps already landed idempotently; the journal
                        # stays for the next operation to complete, and the
                        # node still boots on the layout it had.
                        return stale
                    if _layout_token(locked) != outcome["stored_token"]:
                        return _disk_op_error(
                            DiskOpError(
                                409,
                                "The node's disks changed while this operation ran; nothing was "
                                "written. Retry on the current layout.",
                                reason="layout_changed",
                            )
                        )
                    extras = locked.get("extras")
                    if not isinstance(extras, dict):
                        extras = {}
                        locked["extras"] = extras
                    extras["disks"] = outcome["layout"]
                    lab.save()
                    revision = lab.revision
                    data = lab.data

            inventory, _ = await run_mutation(ops.finish, data, node_id)
            if revision is None:
                revision = _lab_revision(data)
    except DiskOpError as exc:
        return _disk_op_error(exc)
    except NodeRuntimeError as exc:
        return {"code": 400, "status": "fail", "message": str(exc)}
    except ClusterError as exc:
        return exc.envelope()
    except LabLockTimeout:
        return JSONResponse(
            status_code=503,
            content={
                "code": 503, "status": "fail", "reason": "lab_busy",
                "message": "Lab is busy; retry in a moment.",
            },
            headers={"Retry-After": "2"},
        )

    response: dict[str, Any] = {
        "code": 200,
        "status": "success",
        "message": _MESSAGES[op],
        "revision": revision,
        "data": inventory,
    }
    pending = outcome.get("pending")
    if isinstance(pending, dict) and pending.get("op"):
        # A journal a crash left behind, recovered and completed by this
        # request (folded into it when its metadata had not landed).
        response["pending_disks_op"] = {"op": pending["op"], "completed": True}
    await ws_hub.publish(
        scoped_path, "node_updated", {"node_id": node_id, "revision": revision}
    )
    await audit_service.record(
        f"node.disks.{op}",
        actor=current_user.username,
        **{
            **audit_context,
            "detail": {**(audit_context.get("detail") or {}), "op": op},
        },
    )
    return response


@router.post("/{lab_path:path}/nodes/{node_id}/disks/migrate", dependencies=[LAB_ACCESS],
             summary="Migrate a legacy node's disks to a managed layout",
             description=(
                 "Records the node's effective disk plan as ``extras.disks`` and renames its overlay "
                 "files to ``<disk-id>.qcow2`` behind symlinks of their current names, so the node's "
                 "QEMU command line does not change. Idempotent; refuses a running node. Work-directory "
                 "files no plan references are left untouched and reported as orphans."
             ))
async def migrate_node_disks(
    lab_path: str,
    node_id: int,
    body: MigrateDisksBody | None = None,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    if_match: Annotated[str | None, Header()] = None,
):
    return await _mutate_disks(
        lab_path, node_id, "migrate", {}, current_user, db, if_match,
        force=bool(body.force) if body is not None else False,
    )


@router.post("/{lab_path:path}/nodes/{node_id}/disks/move", dependencies=[LAB_ACCESS],
             summary="Move an attached disk to another bus and slot")
async def move_node_disk(
    lab_path: str,
    node_id: int,
    body: MoveDiskBody,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    if_match: Annotated[str | None, Header()] = None,
):
    return await _mutate_disks(
        lab_path, node_id, "move", body.model_dump(), current_user, db, if_match,
        force=body.force,
    )


@router.post("/{lab_path:path}/nodes/{node_id}/disks/swap", dependencies=[LAB_ACCESS],
             summary="Swap the slots of two attached disks")
async def swap_node_disks(
    lab_path: str,
    node_id: int,
    body: SwapDisksBody,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    if_match: Annotated[str | None, Header()] = None,
):
    return await _mutate_disks(
        lab_path, node_id, "swap", body.model_dump(), current_user, db, if_match,
        force=body.force,
    )


@router.post("/{lab_path:path}/nodes/{node_id}/disks/attach", dependencies=[LAB_ACCESS],
             summary="Attach a detached disk")
async def attach_node_disk(
    lab_path: str,
    node_id: int,
    body: AttachDiskBody,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    if_match: Annotated[str | None, Header()] = None,
):
    return await _mutate_disks(
        lab_path, node_id, "attach", body.model_dump(), current_user, db, if_match,
        force=body.force,
    )


@router.post("/{lab_path:path}/nodes/{node_id}/disks/{disk_id}/detach", dependencies=[LAB_ACCESS],
             summary="Detach an attached disk (its file is kept)")
async def detach_node_disk(
    lab_path: str,
    node_id: int,
    disk_id: str,
    body: DisksOpBody | None = None,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    if_match: Annotated[str | None, Header()] = None,
):
    return await _mutate_disks(
        lab_path, node_id, "detach", {"disk_id": disk_id}, current_user, db, if_match,
        force=bool(body.force) if body is not None else False,
    )


@router.post("/{lab_path:path}/nodes/{node_id}/disks", dependencies=[LAB_ACCESS],
             summary="Add a blank disk to the node")
async def add_node_disk(
    lab_path: str,
    node_id: int,
    body: AddDiskBody,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    if_match: Annotated[str | None, Header()] = None,
):
    return await _mutate_disks(
        lab_path, node_id, "add", body.model_dump(), current_user, db, if_match,
        force=body.force,
    )


@router.post("/{lab_path:path}/nodes/{node_id}/disks/{disk_id}/grow", dependencies=[LAB_ACCESS],
             summary="Grow a disk to an absolute size in GiB")
async def grow_node_disk(
    lab_path: str,
    node_id: int,
    disk_id: str,
    body: GrowDiskBody,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    if_match: Annotated[str | None, Header()] = None,
):
    return await _mutate_disks(
        lab_path, node_id, "grow", {"disk_id": disk_id, "size_gib": body.size_gib},
        current_user, db, if_match, force=body.force,
    )


@router.delete("/{lab_path:path}/nodes/{node_id}/disks/{disk_id}", dependencies=[LAB_ACCESS],
               summary="Delete one of the node's disks",
               description=(
                   "Removes the disk's presentation link and deletes its data file. Needs "
                   "`confirm=true`; deleting the boot disk while others stay attached moves the boot "
                   "role to the next disk (lowest slot, then bus, then name)."
               ))
async def delete_node_disk(
    lab_path: str,
    node_id: int,
    disk_id: str,
    confirm: bool = Query(default=False),
    force: bool = Query(default=False),
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    if_match: Annotated[str | None, Header()] = None,
):
    if not confirm:
        return JSONResponse(
            status_code=400,
            content={
                "code": 400, "status": "fail", "reason": "confirm_required",
                "message": "Deleting a disk needs confirm=true.",
            },
        )
    if not re.fullmatch(r"[0-9a-f]{32}", disk_id):
        return _disk_op_error(
            DiskOpError(422, f"Not a disk id: {disk_id!r}.", reason="unknown_disk")
        )
    return await _mutate_disks(
        lab_path, node_id, "delete", {"disk_id": disk_id}, current_user, db, if_match,
        force=force,
    )
