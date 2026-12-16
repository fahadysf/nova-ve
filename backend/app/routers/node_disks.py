"""Read-only node disk inventory (#701, Lane 1).

A node's disks are becoming objects with a stable identity instead of a bus and
slot derived from overlay file names. The layout itself lives in the node's
``extras.disks`` (validated by ``app.schemas.node.validate_disks``); this
endpoint is the read path: what a node's disks are, where they sit, which one
boots, and which work-directory files no plan references.

A node without ``extras.disks`` is legacy and answers with a view derived from
its image media and today's planner — nothing is created, moved or linked by a
GET. Mutating operations (migration, attach/detach/move/grow) are Lane 2.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers.labs import (
    LAB_ACCESS,
    LegacyLabSchemaError,
    _existing_lab_path,
    _legacy_schema_response,
    _on_owner,
    _read_lab_data,
)
from app.schemas.user import UserRead
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService

router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)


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
        return {"code": 404, "status": "fail", "message": "Node does not exist."}

    try:
        inventory = await _on_owner(
            str(data.get("id")), node_id,
            lambda: NodeRuntimeService().node_disks(data, node_id),
        )
    except NodeRuntimeError as exc:
        return {"code": 400, "status": "fail", "message": str(exc)}

    return {"code": 200, "status": "success", "message": "Node disks listed.", "data": inventory}
