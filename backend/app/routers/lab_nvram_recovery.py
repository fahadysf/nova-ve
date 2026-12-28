# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""NVRAM recovery point routes (#796).

Versioned capture, listing, metadata-only comparison, digest-bound restore
review and selection, and the versioned download for IOL/IOU and Dynamips
nodes. A personal access token never selects a point directly: its restore
POST stores a pending approval in the config-restore queue (#796 task 12)
that the account's signed-in user decides, and only the requesting token
applies it by the opaque approval id. The audit trail records lab/node
identity plus point name, digest and counts — never the label payload, the
NVRAM bytes, or component data.
"""

import asyncio
from functools import partial

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers.labs import (
    LAB_ACCESS,
    LegacyLabSchemaError,
    _existing_lab_path,
    _json_error,
    _legacy_schema_response,
    _read_lab_data,
)
from app.schemas.lab_operations import ConfigRestoreApplyRequest
from app.schemas.nvram_recovery import (
    NvramCaptureRequest,
    NvramCompareRequest,
    NvramRestoreRequest,
    NvramRestoreReviewRequest,
)
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.async_utils import notify_after_mutation, run_mutation
from app.services.cluster.protocol import ClusterError
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.runtime.nvram_recovery import NvramRecoveryError

router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)


def _runtime_error_response(exc: NodeRuntimeError) -> JSONResponse:
    """A runtime failure as an HTTP response.

    A cluster-routed failure arrives as a :class:`NodeRuntimeError` whose
    cause is the owning host's ``ClusterError``: the client gets that
    refusal's real status, reason and message, so a remote ``stale_review``
    answers 409 rather than a flattened 400. Failures without a cluster
    cause keep the historical flat 400.
    """
    cause = exc.__cause__
    if isinstance(cause, ClusterError):
        return _json_error(cause.status, {
            "code": cause.status,
            "status": "fail",
            "message": cause.message,
            "reason": cause.reason,
        })
    return _json_error(400, {"code": 400, "status": "fail", "message": str(exc)})


def _recovery_error_payload(exc: NvramRecoveryError) -> dict:
    return {
        "code": exc.status,
        "status": "fail",
        "message": str(exc),
        "reason": exc.code,
    }


def _lab_missing_payload() -> dict:
    return {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}


def _read_scoped_lab(lab_path: str) -> tuple[str, dict]:
    scoped_path = _existing_lab_path(lab_path)
    return scoped_path, _read_lab_data(scoped_path)


@router.post(
    "/{lab_path:path}/nodes/{node_id}/nvram-recovery-points",
    dependencies=[LAB_ACCESS],
    summary="Capture a versioned NVRAM recovery point",
)
async def capture_nvram_recovery_point(
    lab_path: str,
    node_id: int,
    body: NvramCaptureRequest,
    current_user: UserRead = Depends(get_current_user),
):
    """Capture the stopped node's NVRAM as a versioned, verified recovery point."""
    try:
        scoped_path, data = _read_scoped_lab(lab_path)
        summary, cancelled = await run_mutation(
            lambda: NodeRuntimeService().capture_nvram_recovery_point(
                data, node_id, body.label
            )
        )
    except LegacyLabSchemaError as exc:
        return _json_error(422, _legacy_schema_response(exc))
    except FileNotFoundError:
        return _json_error(404, _lab_missing_payload())
    except NvramRecoveryError as exc:
        return _json_error(exc.status, _recovery_error_payload(exc))
    except NodeRuntimeError as exc:
        return _runtime_error_response(exc)
    except PermissionError as exc:
        return _json_error(403, {"code": 403, "status": "fail", "message": str(exc)})

    detail = {
        "point": summary["name"],
        "digest": summary["sha256"],
        "bytes": summary["bytes"],
        "components": len(summary.get("files") or []),
    }
    await notify_after_mutation(
        audit_service.record(
            "node.nvram_recovery_capture",
            actor=current_user.username,
            **audit_service.node_context(data, node_id, scoped_path, detail=detail),
        ),
        cancelled,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "NVRAM recovery point captured.",
        "data": summary,
    }


@router.get(
    "/{lab_path:path}/nodes/{node_id}/nvram-recovery-points",
    dependencies=[LAB_ACCESS],
    summary="List a node's NVRAM recovery points",
)
async def list_nvram_recovery_points(
    lab_path: str,
    node_id: int,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = await run_in_threadpool(_read_lab_data, scoped_path)
    except LegacyLabSchemaError as exc:
        return _json_error(422, _legacy_schema_response(exc))
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return _json_error(404, _lab_missing_payload())
    except PermissionError:
        return _json_error(403, {"code": 403, "status": "fail", "message": "Access denied."})
    try:
        points, cancelled = await run_mutation(
            lambda: NodeRuntimeService().list_nvram_recovery_points(data, node_id)
        )
    except NvramRecoveryError as exc:
        return _json_error(exc.status, _recovery_error_payload(exc))
    except NodeRuntimeError as exc:
        return _runtime_error_response(exc)
    if cancelled:
        raise asyncio.CancelledError
    return {
        "code": 200,
        "status": "success",
        "message": "NVRAM recovery points.",
        "data": {"points": points},
    }


@router.post(
    "/{lab_path:path}/nodes/{node_id}/nvram-recovery-points/compare",
    dependencies=[LAB_ACCESS],
    summary="Compare two NVRAM recovery points",
)
async def compare_nvram_recovery_points(
    lab_path: str,
    node_id: int,
    body: NvramCompareRequest,
    current_user: UserRead = Depends(get_current_user),
):
    """Diff two recovery points by verified component metadata — hashes only."""
    try:
        scoped_path, data = _read_scoped_lab(lab_path)
        result, cancelled = await run_mutation(
            lambda: NodeRuntimeService().compare_nvram_recovery_points(
                data, node_id, body.left, body.right
            )
        )
    except LegacyLabSchemaError as exc:
        return _json_error(422, _legacy_schema_response(exc))
    except FileNotFoundError:
        return _json_error(404, _lab_missing_payload())
    except NvramRecoveryError as exc:
        return _json_error(exc.status, _recovery_error_payload(exc))
    except NodeRuntimeError as exc:
        return _runtime_error_response(exc)
    except PermissionError as exc:
        return _json_error(403, {"code": 403, "status": "fail", "message": str(exc)})
    if cancelled:
        raise asyncio.CancelledError
    return {
        "code": 200,
        "status": "success",
        "message": "NVRAM recovery point comparison.",
        "data": result,
    }


class _NvramRecoveryDownload(Response):
    media_type = "application/x-tar"

    def __init__(self, lab_data: dict, node_id: int, point_name: str):
        super().__init__()
        self.lab_data = lab_data
        self.node_id = node_id
        self.point_name = point_name

    async def __call__(self, scope, receive, send):
        # Acquire the descriptor inside the ASGI response lifetime, so cancellation
        # between the route returning and the response starting cannot leak it.
        try:
            (archive, filename), cancelled = await run_mutation(
                lambda: NodeRuntimeService().open_nvram_recovery_point(
                    self.lab_data, self.node_id, self.point_name
                )
            )
        except NvramRecoveryError as exc:
            error = _json_error(exc.status, _recovery_error_payload(exc))
            await error(scope, receive, send)
            return
        except NodeRuntimeError as exc:
            error = _runtime_error_response(exc)
            await error(scope, receive, send)
            return
        except PermissionError as exc:
            error = _json_error(403, {"code": 403, "status": "fail", "message": str(exc)})
            await error(scope, receive, send)
            return
        with archive:
            if cancelled:
                raise asyncio.CancelledError
            response = StreamingResponse(
                iter(partial(archive.read, 64 * 1024), b""),
                media_type=self.media_type,
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Cache-Control": "private, no-store",
                },
            )
            await response(scope, receive, send)


@router.get(
    "/{lab_path:path}/nodes/{node_id}/nvram-recovery-points/{point_name}",
    dependencies=[LAB_ACCESS],
    summary="Download a versioned NVRAM recovery point",
    response_class=_NvramRecoveryDownload,
    status_code=200,
    responses={200: {"content": {"application/x-tar": {"schema": {"type": "string", "format": "binary"}}}}},
)
async def download_nvram_recovery_point(
    lab_path: str,
    node_id: int,
    point_name: str,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _existing_lab_path(lab_path)
        data = await run_in_threadpool(_read_lab_data, scoped_path)
    except LegacyLabSchemaError as exc:
        return _json_error(422, _legacy_schema_response(exc))
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return _json_error(404, _lab_missing_payload())
    except PermissionError:
        return _json_error(403, {"code": 403, "status": "fail", "message": "Access denied."})
    return _NvramRecoveryDownload(data, node_id, point_name)


@router.delete(
    "/{lab_path:path}/nodes/{node_id}/nvram-recovery-points/{point_name}",
    dependencies=[LAB_ACCESS],
    summary="Delete an inactive NVRAM recovery point",
)
async def delete_nvram_recovery_point(
    lab_path: str,
    node_id: int,
    point_name: str,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path, data = _read_scoped_lab(lab_path)
        _, cancelled = await run_mutation(
            lambda: NodeRuntimeService().delete_nvram_recovery_point(
                data, node_id, point_name
            )
        )
    except LegacyLabSchemaError as exc:
        return _json_error(422, _legacy_schema_response(exc))
    except FileNotFoundError:
        return _json_error(404, _lab_missing_payload())
    except NvramRecoveryError as exc:
        return _json_error(exc.status, _recovery_error_payload(exc))
    except NodeRuntimeError as exc:
        return _runtime_error_response(exc)
    except PermissionError as exc:
        return _json_error(403, {"code": 403, "status": "fail", "message": str(exc)})

    await notify_after_mutation(
        audit_service.record(
            "node.nvram_recovery_delete",
            actor=current_user.username,
            **audit_service.node_context(
                data, node_id, scoped_path, detail={"point": point_name}
            ),
        ),
        cancelled,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "NVRAM recovery point deleted.",
    }


@router.post(
    "/{lab_path:path}/nodes/{node_id}/nvram-recovery-points/{point_name}/restore-review",
    dependencies=[LAB_ACCESS],
    summary="Review what selecting a recovery point would change",
)
async def review_nvram_recovery_restore(
    lab_path: str,
    node_id: int,
    point_name: str,
    body: NvramRestoreReviewRequest,
    current_user: UserRead = Depends(get_current_user),
):
    """Project the restore outcome for one point without mutating anything."""
    try:
        scoped_path, data = _read_scoped_lab(lab_path)
        result, cancelled = await run_mutation(
            lambda: NodeRuntimeService().review_nvram_recovery_restore(
                data, node_id, point_name, body.acknowledge_mismatch
            )
        )
    except LegacyLabSchemaError as exc:
        return _json_error(422, _legacy_schema_response(exc))
    except FileNotFoundError:
        return _json_error(404, _lab_missing_payload())
    except NvramRecoveryError as exc:
        return _json_error(exc.status, _recovery_error_payload(exc))
    except NodeRuntimeError as exc:
        return _runtime_error_response(exc)
    except PermissionError as exc:
        return _json_error(403, {"code": 403, "status": "fail", "message": str(exc)})
    if cancelled:
        raise asyncio.CancelledError
    return {
        "code": 200,
        "status": "success",
        "message": "NVRAM recovery restore review.",
        "data": result,
    }


@router.post(
    "/{lab_path:path}/nodes/{node_id}/nvram-recovery-points/{point_name}/restore",
    dependencies=[LAB_ACCESS],
    summary="Select a reviewed NVRAM recovery point for the next Saved boot",
)
async def restore_nvram_recovery_point(
    lab_path: str,
    node_id: int,
    point_name: str,
    body: NvramRestoreRequest,
    request: Request,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Select a reviewed recovery point, digest-bound and verified.

    A personal access token does not execute the selection: its POST stores
    a pending approval bound to the review the server computed — the token
    may acknowledge a mismatch, but a digest in its body is ignored, never
    executed against — which the account's signed-in user decides in the
    config-restore queue (``lab_config_restore_approvals``, #796 task 12).
    A signed-in session must name the ``review_digest`` a review returned;
    the digest is recomputed against the node's current state under the node
    lifecycle lock, and any drift refuses with the typed reason before the
    active pointer moves.
    """
    from app.routers import lab_config_restore_approvals

    principal = getattr(request.state, "api_token", None)
    if principal is not None:
        return await lab_config_restore_approvals.request_nvram_restore_approval(
            lab_path, node_id, point_name, body.acknowledge_mismatch, principal, db,
        )
    if body.review_digest is None:
        raise RequestValidationError(
            [
                {
                    "type": "missing",
                    "loc": ("body", "review_digest"),
                    "msg": "Field required",
                    "input": body.model_dump(),
                }
            ]
        )

    try:
        scoped_path, data = _read_scoped_lab(lab_path)
        result, cancelled = await run_mutation(
            lambda: NodeRuntimeService().restore_nvram_recovery_point(
                data, node_id, point_name, body.review_digest, body.acknowledge_mismatch
            )
        )
    except LegacyLabSchemaError as exc:
        return _json_error(422, _legacy_schema_response(exc))
    except FileNotFoundError:
        return _json_error(404, _lab_missing_payload())
    except NvramRecoveryError as exc:
        return _json_error(exc.status, _recovery_error_payload(exc))
    except NodeRuntimeError as exc:
        return _runtime_error_response(exc)
    except PermissionError as exc:
        return _json_error(403, {"code": 403, "status": "fail", "message": str(exc)})

    detail = {
        "point": result["active"]["name"],
        "digest": result["active"]["sha256"],
        "review_digest": body.review_digest,
        "outcome": result["outcome"],
    }
    await notify_after_mutation(
        audit_service.record(
            "node.nvram_recovery_restore",
            actor=current_user.username,
            **audit_service.node_context(data, node_id, scoped_path, detail=detail),
        ),
        cancelled,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "NVRAM recovery point selected.",
        "data": result,
    }


@router.post(
    "/{lab_path:path}/nodes/{node_id}/nvram-recovery-points/{point_name}/apply-restore",
    dependencies=[LAB_ACCESS],
    summary="Apply an approved NVRAM recovery restore (#796 task 12)",
)
async def apply_nvram_recovery_restore(
    lab_path: str,
    node_id: int,
    point_name: str,
    body: ConfigRestoreApplyRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Apply the approved NVRAM recovery restore. Only the requesting token.

    The strict body carries nothing but the opaque ``approval_id``; the
    approval binds the lab, node, recovery point, review digest and
    acknowledgement the runtime selects against, revalidated under the lab's
    file lock before the active pointer moves. A repeated apply replays the
    recorded outcome without executing the selection again.
    """
    from app.routers import lab_config_restore_approvals

    principal = getattr(request.state, "api_token", None)
    if principal is None:
        return _json_error(
            403,
            {
                "code": 403,
                "status": "fail",
                "message": (
                    "Apply an NVRAM recovery restore approval with the personal "
                    "access token that requested it. Nothing was changed."
                ),
                "reason": "credential_required",
            },
        )
    return await lab_config_restore_approvals.apply_nvram_restore(
        body.approval_id, lab_path, node_id, point_name, principal, db,
    )
