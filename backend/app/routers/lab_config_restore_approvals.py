"""Human-approved configuration restore for token clients (#767, task 12).

A personal access token cannot restore a configuration backup or select an
NVRAM recovery point on its own. Its POST to the restore route computes the
executable review first and stores a *pending* approval bound to the exact
actor, credential, lab identity, revision, node, archive and review digest.
The account's signed-in user reads what would change — per-file actions and
digests, never payload or diff text — and approves or denies it in nova-ve.

Applying (task 12b) is the requesting token's alone: it POSTs the opaque
approval_id to the apply route, which re-checks the binding under the lab's
file lock and runs the restore through the runtime service — the runtime
recomputes the review under the node's lifecycle and publication locks, so
a changed disk, archive or running node consumes the approval as stale
before anything is written. The apply runs as its own task, so a client
that loses the response reads the recorded outcome back from a repeat
call, which replays it without executing twice.

Approvals live in the controller process and expire after ten minutes.
A restart discards in-memory approvals.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers import labs
from app.routers import lab_operations as ops
from app.routers.labs import LAB_ACCESS, _lab_revision, _node_identity
from app.schemas.lab_operations import (
    ConfigRestoreApplyOutcome,
    ConfigRestoreApplyRequest,
    ConfigRestoreApplyResponse,
    ConfigRestoreApproval,
    ConfigRestoreApprovalListResponse,
    ConfigRestoreApprovalResponse,
    ConfigRestoreArchive,
    ConfigRestoreDecision,
    ConfigRestoreDecisionRequest,
    ConfigRestoreEffects,
    ConfigRestoreFile,
    ConfigRestoreSide,
)
from app.schemas.user import UserRead
from app.services import audit_service
from app.services.async_utils import wait_for_mutation
from app.services.cluster.protocol import ClusterError
from app.services.lab_lock import LabLockTimeout
from app.services.lab_paths import LabMembershipPathError
from app.services.node_config_backup import ConfigBackupError
from app.services.node_disk_ops import DiskOpError
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.runtime.nvram_recovery import NvramRecoveryError

_logger = logging.getLogger("nova-ve.lab_config_restore_approvals")

APPROVAL_TTL_SECONDS = 600
RETENTION_SECONDS = 3600
MAX_APPROVALS = 500
LIST_LIMIT = 50

_CATCH_ALL = "/api/labs/{lab_path:path}"
router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)

_SESSION_REQUIRED = (
    "A configuration restore approval is decided by the account's signed-in user; a "
    "personal access token cannot approve or deny it."
)
_CREDENTIAL_REQUIRED = (
    "Apply a configuration restore approval with the personal access token that "
    "requested it. Nothing was changed."
)
_LAB_BUSY = {
    "code": 503, "status": "fail", "reason": "lab_busy",
    "message": "The lab is busy; the approval is still valid. Retry in a moment.",
}

# Runtime refusal reasons that mean the approved target no longer is what was
# reviewed — a changed disk or current hash, a started node, a replaced or
# deleted archive, a mismatch that is no longer acknowledged. Each one consumes
# the approval as stale before any writer or publisher runs; every other
# refusal is a deterministic outcome the approval records and replays.
_STALE_REASONS = frozenset({
    "stale_review", "node_running", "mismatch_ack_required",
    "backup_not_found", "invalid_backup",
})

# Publication-side refusal reasons with the same meaning: the node started
# while the staged disk was publishing, or the reviewed target moved. Both
# consume the approval as stale; the stage is cleaned up by the runtime.
_PUBLISHER_STALE_REASONS = frozenset({"stale_review", "node_running"})

# NVRAM recovery refusal reasons that mean the reviewed point no longer is
# what was approved: a drifted projection (``stale_review`` — the engine's
# digest binds active selection, current component hashes, the selected
# archive, identity, revision and acknowledgement), a node that started or
# left its stopped cleanup state, a replaced/deleted/corrupt point, or an
# incompatible/current-source failure. Each consumes the approval as stale
# before the active pointer moves; everything else is a deterministic
# outcome the approval records and replays.
_NVRAM_STALE_REASONS = frozenset({
    "stale_review", "node_running", "mismatch_ack_required",
    "point_not_found", "invalid_archive", "invalid_selection",
    "incompatible", "source_unavailable", "lab_cleanup_pending",
    "iol_start_incomplete",
})


class _ReviewDrift(Exception):
    """The recomputed review drifted from the approval's stored bindings."""


def _nvram_binding_drift(record: _Record, review: dict) -> str | None:
    """Why the recomputed review breaks the approval's stored bindings, or ``None``.

    Compares the active selection's digest and the current component hashes
    against what the request recorded; any difference means the lab is no
    longer what was approved. The engine's full projection digest remains
    the authoritative second guard inside the restore itself.
    """
    active = review.get("active")
    active_digest = str(active.get("sha256") or "") if isinstance(active, dict) else ""
    if active_digest != record.active_digest:
        return "stale_review"
    current = {str(item.get("component")): str(item.get("sha256") or "")
               for item in review.get("current_files") or []}
    if current != (record.current_hashes or {}):
        return "stale_review"
    return None


class ApprovalsFull(Exception):
    """The store holds only live approvals; nothing could be evicted."""


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _failure(code: int, message: str, *, reason: str | None = None, data: dict | None = None,
             headers: dict[str, str] | None = None) -> JSONResponse:
    content: dict = {"code": code, "status": "fail", "message": message}
    if reason is not None:
        content["reason"] = reason
    if data is not None:
        content["data"] = data
    return JSONResponse(status_code=code, content=content, headers=headers)


@dataclass
class _Record:
    approval: ConfigRestoreApproval
    #: LABS_DIR-relative canonical path the approval was requested for.
    path: str
    #: ``config_restore`` (#767) or ``nvram_restore`` (#796 task 12).
    operation: str = "config_restore"
    #: What tells the node from a later one that reused its id.
    identity: tuple = ()
    node_name: str = ""
    #: The recipe the node's current template declared when requested.
    recipe: dict | None = None
    archive_digest: str = ""
    review_digest: str = ""
    acknowledged: bool = False
    observed: str = "stopped"
    #: NVRAM enforcement binding: the active selection's digest and the
    #: current component hashes the apply re-checks against a recomputed
    #: review before the engine's restore runs.
    active_digest: str = ""
    current_hashes: dict | None = None
    expires_at: float = 0.0
    token_id: str | None = None
    apply_status: int | None = None
    apply_body: dict | None = None
    #: When the approval became decided, stale or applied; for retention.
    finished_at: float | None = None

    def target_audit_keys(self) -> dict:
        """The archive binding under the operation's own name, ids/digests only."""
        if self.operation == "nvram_restore":
            return {"point": self.approval.archive.name, "point_digest": self.archive_digest}
        return {"backup": self.approval.archive.name,
                "backup_digest": self.approval.archive.manifest_sha256}


class ApprovalStore:
    """In-process, bounded and expiring.

    Every state transition is synchronous, so on the single-threaded event
    loop a check-then-set is atomic without a lock.
    """

    def __init__(self) -> None:
        self._records: dict[str, _Record] = {}

    def clear(self) -> None:
        self._records.clear()

    def get(self, approval_id: str) -> _Record | None:
        self._expire()
        return self._records.get(approval_id)

    def add(self, record: _Record) -> None:
        self._expire()
        while len(self._records) >= MAX_APPROVALS:
            oldest = next((key for key, item in self._records.items()
                           if item.approval.state in ("denied", "expired", "stale", "applied")), None)
            if oldest is None:
                raise ApprovalsFull
            del self._records[oldest]
        self._records[record.approval.id] = record

    def for_actor(self, username: str) -> list[_Record]:
        self._expire()
        records = [record for record in self._records.values() if record.approval.actor == username]
        # Waiting first, soonest to expire first; then the most recently finished.
        return sorted(records, key=lambda record: (
            record.approval.state != "pending",
            record.expires_at if record.approval.state == "pending" else -(record.finished_at or 0),
        ))[:LIST_LIMIT]

    def _expire(self) -> None:
        now = time.time()
        for key, record in list(self._records.items()):
            if record.approval.state in ("pending", "approved") and now >= record.expires_at:
                _finish(record, "expired")
            elif record.approval.state in ("denied", "expired", "stale", "applied") and (
                record.finished_at is not None and now - record.finished_at > RETENTION_SECONDS
            ):
                del self._records[key]


store = ApprovalStore()


def _finish(record: _Record, state: str) -> None:
    record.approval.state = state  # type: ignore[assignment]
    record.finished_at = time.time()


def _token(request: Request) -> Any | None:
    """The personal access token behind the request, set by the auth dependency."""
    return getattr(request.state, "api_token", None)


def _recipe_canonical(node: dict) -> dict | None:
    """The config-backup recipe the node's current template declares, if any."""
    recipe = NodeRuntimeService()._config_backup_recipe(node)
    return recipe.as_declared() if recipe is not None else None


def _binding_problem(record: _Record, data: dict) -> str | None:
    """Why the lab no longer is what the person approved, or ``None``."""
    if str(data.get("id") or "").strip() != record.approval.lab_id:
        return "lab_identity"
    if _lab_revision(data) != record.approval.revision:
        return "revision"
    nodes = ops._nodes(data)
    current = nodes.get(record.approval.node_id)
    if current is None:
        return "node_missing"
    if (_node_identity(current) != record.identity
            or str(current.get("name") or "") != record.approval.node_name):
        return "node_changed"
    return None


def _stale_body(record: _Record, problem: str, revision: int | None = None) -> dict:
    data: dict[str, Any] = {"reason": problem}
    if revision is not None and problem != "lab_identity":
        data["current_revision"] = revision
    return {
        "code": 409, "status": "fail", "reason": "approval_stale", "approval_id": record.approval.id,
        "message": "The lab changed after this restore was requested and approved, so nothing was "
                   "restored. Request a new approval.",
        "data": data,
    }


async def _audit(event: str, record: _Record, actor: str, detail: dict) -> None:
    approval = record.approval
    await audit_service.record(
        event, actor=actor, target_type="lab", target_id=approval.lab, target_name=approval.lab_name,
        lab_path=approval.lab, lab_name=approval.lab_name, detail=detail,
    )


async def _stale(record: _Record, problem: str, actor: str, revision: int | None = None,
                 detail: str | None = None) -> JSONResponse:
    """The lab is no longer what was approved: consume the approval without restoring."""
    body = _stale_body(record, problem, revision)
    if detail is not None:
        body["data"]["detail"] = detail
    record.approval.stale_reason = problem
    _finish(record, "stale")
    await _audit("approval.stale", record, actor, {
        "approval_id": record.approval.id, "credential_id": record.approval.credential_id,
        "reason": problem, "node": {"id": record.approval.node_id, "name": record.approval.node_name},
        **record.target_audit_keys(),
    })
    return JSONResponse(status_code=409, content=body)


def _outcome_body(record: _Record, code: int, message: str, reason: str | None = None) -> dict:
    """A recorded apply outcome: the approval id and ``replayed`` ride every
    body, so a replay answers the exact recorded status and content."""
    body: dict[str, Any] = {"code": code, "status": "fail", "message": message,
                            "approval_id": record.approval.id, "replayed": False}
    if reason is not None:
        body["reason"] = reason
    return body


def _restore_outcome_audit(record: _Record, data: dict, actor: str, body: dict | None,
                           reason: str | None, result: dict | None = None):
    """The thunk that audits ``node.config_backup_restore`` once the lab lock is out.

    IDs, digests, counts and the typed reason only — never configuration
    payload or diff text.
    """
    def run():
        if result is not None:
            detail = {
                "approval_id": record.approval.id,
                "backup": result["archive"]["name"],
                "backup_digest": result["archive"]["manifest_sha256"],
                "review_digest": result["review_digest"],
                "counts": result["counts"],
                "restore_outcome": result["outcome"],
            }
        else:
            detail = {
                "approval_id": record.approval.id,
                "backup": record.approval.archive.name,
                "backup_digest": record.approval.archive.manifest_sha256,
                "review_digest": record.review_digest,
                "acknowledged_mismatch": record.acknowledged,
                "outcome": "failed",
                "reason": reason or "error",
            }
        return audit_service.record(
            "node.config_backup_restore", actor=actor,
            **audit_service.node_context(data, record.approval.node_id, record.path, detail=detail),
        )
    return run


def _nvram_outcome_audit(record: _Record, data: dict, actor: str, body: dict | None,
                         reason: str | None, result: dict | None = None):
    """The thunk that audits ``node.nvram_recovery_restore`` once the lab lock is out.

    Point name, digests, the review binding and the outcome only — never
    NVRAM bytes, component data or label text.
    """
    def run():
        if result is not None:
            detail = {
                "approval_id": record.approval.id,
                "point": result["active"]["name"],
                "digest": result["active"]["sha256"],
                "review_digest": record.review_digest,
                "outcome": result["outcome"],
            }
        else:
            detail = {
                "approval_id": record.approval.id,
                "point": record.approval.archive.name,
                "point_digest": record.archive_digest,
                "review_digest": record.review_digest,
                "acknowledged_mismatch": record.acknowledged,
                "outcome": "failed",
                "reason": reason or "error",
            }
        return audit_service.record(
            "node.nvram_recovery_restore", actor=actor,
            **audit_service.node_context(data, record.approval.node_id, record.path, detail=detail),
        )
    return run


# ---- the token's side ---------------------------------------------------------


async def request_restore_approval(
    lab_path: str, node_id: int, backup_name: str, acknowledge_mismatch: bool,
    principal: Any, db: AsyncSession,
) -> JSONResponse | ConfigRestoreApprovalResponse:
    """Compute the executable review and store a pending approval for it.

    Called by the restore route when the caller authenticated with a personal
    access token. The review runs before anything is stored, so a refusal —
    a running node, an unacknowledged mismatch, a missing archive — answers
    exactly like the direct route and creates nothing.
    """
    try:
        path = await labs.authorize_lab_access(principal.user, lab_path, db)
        data = labs._read_lab_data(path)
    except labs.LegacyLabSchemaError as exc:
        return JSONResponse(status_code=422, content=labs._legacy_schema_response(exc))
    except FileNotFoundError:
        return _failure(404, "Lab does not exist (60038).")
    except (PermissionError, labs.LabAccessDenied):
        return _failure(403, "Access denied.")

    nodes = ops._nodes(data)
    node = nodes.get(node_id)
    if node is None:
        return _failure(422, f"Node {node_id} is not in this lab.", reason="unknown_node",
                        data={"node_ids": [node_id]})
    lab_id = str(data.get("id") or "").strip()
    if not lab_id:
        return _failure(422, "The lab file has no id, so its nodes cannot be bound to an approval.",
                        reason="lab_unidentified")

    try:
        review, cancelled = await labs.run_mutation(
            lambda: NodeRuntimeService().review_config_backup_restore(
                data, node_id, backup_name, acknowledge_mismatch)
        )
    except ConfigBackupError as e:
        return _failure(e.status, e.message, reason=e.reason)
    except NodeRuntimeError as e:
        return _failure(400, str(e))
    except PermissionError as e:
        return _failure(403, str(e))
    if cancelled:
        raise asyncio.CancelledError

    if not review.get("executable"):
        return _failure(
            409,
            "The archive and the node do not match; acknowledge the mismatch in a fresh "
            "review before a restore can be approved.",
            reason="mismatch_ack_required",
        )

    archive = review["archive"]
    try:
        recipe = _recipe_canonical(node)
    except NodeRuntimeError as e:
        return _failure(400, str(e))
    observed = await ops._snapshot(ops.NodeRuntimeService(), lab_id, [node_id])
    state = observed.get(node_id, {}).get("state", "unknown")
    now = time.time()
    approval = ConfigRestoreApproval(
        id=secrets.token_urlsafe(24), state="pending",
        actor=principal.user.username, credential_id=principal.credential_id,
        credential_name=str(getattr(principal, "name", "") or ""),
        lab="/" + path, lab_id=lab_id,
        lab_name=str((data.get("meta") or {}).get("name") or Path(path).stem),
        revision=_lab_revision(data),
        node_id=node_id, node_name=str(node.get("name") or f"node-{node_id}"),
        node_type=str(node.get("type") or ""), node_template=str(node.get("template") or ""),
        node_image=str(node.get("image") or ""),
        stopped=state == "stopped",
        archive=ConfigRestoreArchive(**{key: archive.get(key) for key in
                                        ("name", "manifest_sha256", "template", "image", "consistency")}),
        counts={key: int(value) for key, value in (review.get("counts") or {}).items()},
        files=[ConfigRestoreFile.model_validate(entry) for entry in review.get("files") or []],
        acknowledged=bool(review.get("acknowledged")),
        review_digest=str(review["review_digest"]),
        effects=ConfigRestoreEffects(**review["effects"]),
        created_at=_iso(now), expires_at=_iso(now + APPROVAL_TTL_SECONDS),
    )
    record = _Record(
        approval=approval, path=path, identity=_node_identity(node), node_name=approval.node_name,
        recipe=recipe, archive_digest=str(archive.get("manifest_sha256") or ""),
        review_digest=approval.review_digest, acknowledged=approval.acknowledged,
        observed=state, expires_at=now + APPROVAL_TTL_SECONDS,
        token_id=str(principal.id) if getattr(principal, "id", None) is not None else None,
    )
    try:
        store.add(record)
    except ApprovalsFull:
        return _failure(503, "Too many configuration restore approvals are waiting. Retry shortly.",
                        reason="approvals_full", headers={"Retry-After": "30"})

    await _audit("approval.requested", record, approval.actor, {
        "approval_id": approval.id, "credential_id": approval.credential_id,
        "credential_name": approval.credential_name, "revision": approval.revision,
        "expires_at": approval.expires_at,
        "node": {"id": node_id, "name": approval.node_name},
        "backup": archive.get("name"), "backup_digest": archive.get("manifest_sha256"),
        "review_digest": approval.review_digest, "counts": approval.counts,
    })
    return JSONResponse(status_code=201, content=ConfigRestoreApprovalResponse(
        code=201, data=approval, message=(
            "Approval requested. A signed-in user of this account must approve it before "
            "the token can apply it."
        ),
    ).model_dump(mode="json"))


async def request_nvram_restore_approval(
    lab_path: str, node_id: int, point_name: str, acknowledge_mismatch: bool,
    principal: Any, db: AsyncSession,
) -> JSONResponse:
    """Compute the NVRAM restore review and store a pending approval for it.

    Called by the NVRAM restore route when the caller authenticated with a
    personal access token (#796 task 12). The token may acknowledge a
    mismatch but never names a digest: the approval binds the exact review
    digest the engine projected. A refused review — a running node, an
    unacknowledged mismatch, a missing point — answers like the direct
    route and creates nothing.
    """
    try:
        path = await labs.authorize_lab_access(principal.user, lab_path, db)
        data = labs._read_lab_data(path)
    except labs.LegacyLabSchemaError as exc:
        return JSONResponse(status_code=422, content=labs._legacy_schema_response(exc))
    except FileNotFoundError:
        return _failure(404, "Lab does not exist (60038).")
    except (PermissionError, labs.LabAccessDenied):
        return _failure(403, "Access denied.")

    nodes = ops._nodes(data)
    node = nodes.get(node_id)
    if node is None:
        return _failure(422, f"Node {node_id} is not in this lab.", reason="unknown_node",
                        data={"node_ids": [node_id]})
    lab_id = str(data.get("id") or "").strip()
    if not lab_id:
        return _failure(422, "The lab file has no id, so its nodes cannot be bound to an approval.",
                        reason="lab_unidentified")

    try:
        review, cancelled = await labs.run_mutation(
            lambda: NodeRuntimeService().review_nvram_recovery_restore(
                data, node_id, point_name, acknowledge_mismatch)
        )
    except NvramRecoveryError as e:
        return _failure(e.status, str(e), reason=e.code)
    except NodeRuntimeError as e:
        cause = e.__cause__
        if isinstance(cause, ClusterError):
            return _failure(cause.status, cause.message, reason=cause.reason)
        return _failure(400, str(e))
    except PermissionError as e:
        return _failure(403, str(e))
    if cancelled:
        raise asyncio.CancelledError

    if review.get("acknowledge_required") and not acknowledge_mismatch:
        return _failure(
            409,
            "The recovery point and the node do not match; acknowledge the mismatch "
            "before a restore can be approved.",
            reason="mismatch_ack_required",
        )

    selected = review["selected"]
    active = review.get("active")
    current_by_component = {str(item.get("component")): item
                            for item in review.get("current_files") or []}
    counts: dict[str, int] = {"create": 0, "replace": 0, "unchanged": 0, "delete": 0}
    files: list[ConfigRestoreFile] = []
    for entry in review.get("components") or []:
        action = str(entry.get("action") or "unchanged")
        side = {"bytes": entry.get("bytes"), "sha256": entry.get("sha256")}
        if entry.get("omitted"):
            # The component exists only on the node: the selection deletes it,
            # so it counts as a delete alone — never also as its engine action.
            counts["delete"] += 1
            files.append(ConfigRestoreFile(
                path=str(entry.get("component") or ""), action=action, deletes=True,
                current=ConfigRestoreSide(disk_path=str(entry.get("name") or ""), **side),
                archive=None,
            ))
        else:
            counts[action] = counts.get(action, 0) + 1
            current = current_by_component.get(str(entry.get("component")))
            files.append(ConfigRestoreFile(
                path=str(entry.get("component") or ""), action=action, deletes=False,
                current=(ConfigRestoreSide(
                    disk_path=str(current.get("name") or ""),
                    bytes=current.get("bytes"), sha256=current.get("sha256"),
                ) if current else None),
                archive=ConfigRestoreSide(member=str(entry.get("member") or ""), **side),
            ))
    changed = counts.get("create", 0) + counts.get("replace", 0)
    summary = (f"{changed} NVRAM component(s) would change on the next Saved boot; "
               f"{counts.get('unchanged', 0)} would stay as they are.")
    if counts.get("delete"):
        summary += f" {counts['delete']} current component(s) have no counterpart in the point."

    observed = await ops._snapshot(ops.NodeRuntimeService(), lab_id, [node_id])
    state = observed.get(node_id, {}).get("state", "unknown")
    now = time.time()
    approval = ConfigRestoreApproval(
        id=secrets.token_urlsafe(24), state="pending", operation="nvram_restore",
        actor=principal.user.username, credential_id=principal.credential_id,
        credential_name=str(getattr(principal, "name", "") or ""),
        lab="/" + path, lab_id=lab_id,
        lab_name=str((data.get("meta") or {}).get("name") or Path(path).stem),
        revision=_lab_revision(data),
        node_id=node_id, node_name=str(node.get("name") or f"node-{node_id}"),
        node_type=str(node.get("type") or ""), node_template=str(node.get("template") or ""),
        node_image=str(node.get("image") or ""),
        stopped=state == "stopped",
        archive=ConfigRestoreArchive(
            name=str(selected.get("name") or ""),
            manifest_sha256=str(selected.get("manifest_sha256") or ""),
            consistency="legacy-imported" if selected.get("legacy_source") else None,
        ),
        counts=counts,
        files=files,
        acknowledged=bool(acknowledge_mismatch),
        review_digest=str(review["review_digest"]),
        effects=ConfigRestoreEffects(
            requires_stopped=True, downtime=str(review.get("downtime") or ""), summary=summary,
        ),
        created_at=_iso(now), expires_at=_iso(now + APPROVAL_TTL_SECONDS),
    )
    record = _Record(
        approval=approval, path=path, operation="nvram_restore",
        identity=_node_identity(node), node_name=approval.node_name,
        archive_digest=str(selected.get("sha256") or ""),
        review_digest=approval.review_digest, acknowledged=approval.acknowledged,
        observed=state,
        active_digest=str(active.get("sha256") or "") if active else "",
        current_hashes={str(item.get("component")): str(item.get("sha256") or "")
                        for item in review.get("current_files") or []},
        expires_at=now + APPROVAL_TTL_SECONDS,
        token_id=str(principal.id) if getattr(principal, "id", None) is not None else None,
    )
    try:
        store.add(record)
    except ApprovalsFull:
        return _failure(503, "Too many configuration restore approvals are waiting. Retry shortly.",
                        reason="approvals_full", headers={"Retry-After": "30"})

    await _audit("approval.requested", record, approval.actor, {
        "approval_id": approval.id, "credential_id": approval.credential_id,
        "credential_name": approval.credential_name, "revision": approval.revision,
        "expires_at": approval.expires_at,
        "node": {"id": node_id, "name": approval.node_name},
        **record.target_audit_keys(),
        "review_digest": approval.review_digest, "counts": approval.counts,
    })
    return JSONResponse(status_code=202, content=ConfigRestoreApprovalResponse(
        code=202, data=approval, message=(
            "Approval requested. A signed-in user of this account must approve it before "
            "the token can apply it."
        ),
    ).model_dump(mode="json"))


@router.get("/{lab_path:path}/nodes/{node_id}/config-backups/{backup_name}/restore/approvals/{approval_id}",
            dependencies=[LAB_ACCESS], response_model=ConfigRestoreApprovalResponse,
            responses={404: {"description": "No such approval for this credential or session."}})
async def get_restore_approval(lab_path: str, node_id: int, backup_name: str, approval_id: str,
                               request: Request, current_user: UserRead = Depends(get_current_user),
                               db: AsyncSession = Depends(get_db)):
    """Read one config-restore approval. Only its token or the account's session.

    The lab path, node and archive in the URL must be the ones the approval
    was requested for: an approval id never answers from another binding.
    """
    record = store.get(approval_id)
    principal = _token(request)
    if record is not None:
        try:
            path = await labs.authorize_lab_access(
                principal.user if principal is not None else current_user, lab_path, db)
        except (labs.LabAccessDenied, FileNotFoundError):
            path = None
        if (path is None or path != record.path or node_id != record.approval.node_id
                or backup_name != record.approval.archive.name):
            record = None
    if principal is not None:
        allowed = (
            record is not None
            and principal.credential_id == record.approval.credential_id
            and (record.token_id is None or record.token_id == str(principal.id))
        )
    else:
        allowed = record is not None and current_user.username == record.approval.actor
    if not allowed:
        return _failure(404, "No such approval.", reason="approval_unknown")
    return ConfigRestoreApprovalResponse(data=record.approval, message="Approval fetched.")


# ---- applying an approved restore (the requesting token only, #767 task 12b) ---


async def _apply_under_lock(record: _Record, principal: Any, db: AsyncSession,
                            actor: str) -> tuple[JSONResponse, str | None, list]:
    """Validate the binding and restore, holding the lab's file lock throughout.

    Returns the response, the terminal state (``None`` keeps the approval
    valid for a retry) and the audit thunks to run once the lock is out.
    Every lab-file writer takes this lock, so between the validation here and
    the restore's publication the lab cannot be edited; the runtime service
    recomputes the review under the node's lifecycle and publication locks, so
    a changed disk, archive or running node refuses before anything is written.
    """
    audits: list = []
    try:
        async with labs._locked_lab(record.path) as (lab, error):
            if time.time() >= record.expires_at:
                _finish(record, "expired")
                return (_failure(409, "The approval expired. Request a new one.",
                                 reason="approval_expired"), "expired", audits)
            try:
                await labs.authorize_lab_access(principal.user, record.path, db)
            except labs.LabAccessDenied:
                return _failure(403, "Access denied."), None, audits
            if error is not None:
                response = await _stale(record, "lab_unreadable", actor)
                return response, "stale", audits
            problem = _binding_problem(record, lab.data)
            if problem is not None:
                response = await _stale(record, problem, actor, _lab_revision(lab.data))
                return response, "stale", audits
            data = lab.data
            try:
                result, _ = await labs.run_mutation(
                    lambda: NodeRuntimeService().restore_config_backup(
                        data, record.approval.node_id, record.approval.archive.name,
                        record.review_digest, record.acknowledged)
                )
            except ConfigBackupError as e:
                if e.reason in _STALE_REASONS:
                    response = await _stale(record, e.reason, actor, detail=e.message)
                    return response, "stale", audits
                body = _outcome_body(record, e.status, e.message, e.reason)
                audits.append(_restore_outcome_audit(record, data, actor, body, e.reason))
                return JSONResponse(status_code=e.status, content=body), "applied", audits
            except DiskOpError as e:
                if e.reason in _PUBLISHER_STALE_REASONS:
                    response = await _stale(record, str(e.reason), actor, detail=str(e))
                    return response, "stale", audits
                body = _outcome_body(record, e.code, str(e), e.reason)
                audits.append(_restore_outcome_audit(record, data, actor, body, e.reason))
                return JSONResponse(status_code=e.code, content=body), "applied", audits
            except NodeRuntimeError as e:
                body = _outcome_body(record, 400, str(e))
                audits.append(_restore_outcome_audit(record, data, actor, body, None))
                return JSONResponse(status_code=400, content=body), "applied", audits
            except PermissionError as e:
                body = _outcome_body(record, 403, str(e))
                audits.append(_restore_outcome_audit(record, data, actor, body, None))
                return JSONResponse(status_code=403, content=body), "applied", audits
            audits.append(_restore_outcome_audit(record, data, actor, None, None, result=result))
            return JSONResponse(status_code=200, content={
                "code": 200, "status": "success",
                "message": "The approved configuration restore was applied.",
                "data": result,
                "approval_id": record.approval.id,
                "replayed": False,
            }), "applied", audits
    except LabLockTimeout:
        return JSONResponse(status_code=503, content=_LAB_BUSY,
                            headers={"Retry-After": "2"}), None, audits
    except LabMembershipPathError:
        return _failure(403, "Access denied."), None, audits


async def _apply_nvram_under_lock(record: _Record, principal: Any, db: AsyncSession,
                                  actor: str) -> tuple[JSONResponse, str | None, list]:
    """Validate the binding and select the point, holding the lab's file lock.

    The runtime first recomputes the engine's review under the node's
    lifecycle lock; the approval's stored active-selection digest and
    current component hashes are compared against it, so a moved active
    pointer or rewritten native state consumes the approval before the
    engine runs. The restore then recomputes the full projection digest
    under the same lock and refuses any remaining drift — the selected
    archive, identity, revision or acknowledgement — as ``stale_review``
    (or a more specific typed reason) before the active pointer moves.
    Refusals in :data:`_NVRAM_STALE_REASONS` consume the approval; every
    other refusal is a deterministic outcome the approval records and
    replays.
    """
    audits: list = []
    try:
        async with labs._locked_lab(record.path) as (lab, error):
            if time.time() >= record.expires_at:
                _finish(record, "expired")
                return (_failure(409, "The approval expired. Request a new one.",
                                 reason="approval_expired"), "expired", audits)
            try:
                await labs.authorize_lab_access(principal.user, record.path, db)
            except labs.LabAccessDenied:
                return _failure(403, "Access denied."), None, audits
            if error is not None:
                response = await _stale(record, "lab_unreadable", actor)
                return response, "stale", audits
            problem = _binding_problem(record, lab.data)
            if problem is not None:
                response = await _stale(record, problem, actor, _lab_revision(lab.data))
                return response, "stale", audits
            data = lab.data

            def review_then_restore() -> dict:
                # The runtime recomputes the review under the node's lifecycle
                # lock; the stored active/current bindings are enforced here
                # before the engine runs, and the engine's full projection
                # digest stays the authoritative second guard in restore.
                service = NodeRuntimeService()
                review = service.review_nvram_recovery_restore(
                    data, record.approval.node_id, record.approval.archive.name,
                    record.acknowledged)
                drift = _nvram_binding_drift(record, review)
                if drift is not None:
                    raise _ReviewDrift(drift)
                return service.restore_nvram_recovery_point(
                    data, record.approval.node_id, record.approval.archive.name,
                    record.review_digest, record.acknowledged)

            try:
                result, _ = await labs.run_mutation(review_then_restore)
            except _ReviewDrift as drift:
                response = await _stale(record, str(drift), actor)
                return response, "stale", audits
            except NvramRecoveryError as e:
                if e.code in _NVRAM_STALE_REASONS:
                    response = await _stale(record, e.code, actor, detail=str(e))
                    return response, "stale", audits
                body = _outcome_body(record, e.status, str(e), e.code)
                audits.append(_nvram_outcome_audit(record, data, actor, body, e.code))
                return JSONResponse(status_code=e.status, content=body), "applied", audits
            except NodeRuntimeError as e:
                cause = e.__cause__
                if isinstance(cause, ClusterError):
                    if cause.reason in _NVRAM_STALE_REASONS:
                        response = await _stale(record, str(cause.reason), actor,
                                                detail=cause.message)
                        return response, "stale", audits
                    body = _outcome_body(record, cause.status, cause.message, cause.reason)
                    audits.append(_nvram_outcome_audit(record, data, actor, body, cause.reason))
                    return JSONResponse(status_code=cause.status, content=body), "applied", audits
                body = _outcome_body(record, 400, str(e))
                audits.append(_nvram_outcome_audit(record, data, actor, body, None))
                return JSONResponse(status_code=400, content=body), "applied", audits
            except PermissionError as e:
                body = _outcome_body(record, 403, str(e))
                audits.append(_nvram_outcome_audit(record, data, actor, body, None))
                return JSONResponse(status_code=403, content=body), "applied", audits
            audits.append(_nvram_outcome_audit(record, data, actor, None, None, result=result))
            return JSONResponse(status_code=200, content={
                "code": 200, "status": "success",
                "message": "The approved NVRAM recovery restore was applied.",
                "data": result,
                "approval_id": record.approval.id,
                "replayed": False,
            }), "applied", audits
    except LabLockTimeout:
        return JSONResponse(status_code=503, content=_LAB_BUSY,
                            headers={"Retry-After": "2"}), None, audits
    except LabMembershipPathError:
        return _failure(403, "Access denied."), None, audits


def _recorded_outcome(record: _Record) -> ConfigRestoreApplyOutcome:
    """The metadata-only outcome of a finished apply, read back by the approval's GET."""
    body = record.apply_body or {}
    if record.apply_status == 200:
        data = body.get("data") or {}
        return ConfigRestoreApplyOutcome(
            status=200, outcome=str(data.get("outcome") or "applied"), counts=data.get("counts"),
        )
    return ConfigRestoreApplyOutcome(
        status=record.apply_status or 500, outcome="failed",
        reason=str(body.get("reason") or "internal_error"),
    )


async def _apply(record: _Record, principal: Any, db: AsyncSession,
                 under_lock: Any | None = None) -> JSONResponse:
    """Run the approved restore to completion and record its outcome."""
    actor = principal.user.username
    run_under_lock = under_lock or _apply_under_lock
    try:
        response, terminal, audits = await run_under_lock(record, principal, db, actor)
    except Exception:  # noqa: BLE001 - the outcome must be recorded whatever happens
        _logger.exception("Approved restore %s failed unexpectedly", record.approval.id)
        response = JSONResponse(status_code=500, content={
            "code": 500, "status": "fail", "reason": "internal_error", "approval_id": record.approval.id,
            "replayed": False,
            "message": "Unexpected error; see the server log.",
        })
        terminal, audits = "applied", []
    if terminal is None:
        # The lab lock was unavailable, so nothing was attempted.
        record.approval.state = "approved"
        return response
    if terminal == "applied":
        record.apply_status, record.apply_body = response.status_code, json.loads(response.body)
        _finish(record, "applied")
        record.approval.apply = _recorded_outcome(record)
        body = record.apply_body
        detail = {
            "approval_id": record.approval.id, "credential_id": record.approval.credential_id,
            "approved_by": record.approval.decision.by if record.approval.decision else None,
            "node": {"id": record.approval.node_id, "name": record.approval.node_name},
            **record.target_audit_keys(),
            "review_digest": record.approval.review_digest,
        }
        if response.status_code == 200:
            detail["counts"] = (body.get("data") or {}).get("counts")
            detail["restore_outcome"] = (body.get("data") or {}).get("outcome")
        else:
            detail["outcome"] = "failed"
            detail["reason"] = body.get("reason") or "error"
        await _audit("approval.applied", record, actor, detail)
        for run in audits:
            await run()
    return response


def _replay(record: _Record) -> JSONResponse:
    return JSONResponse(status_code=record.apply_status or 200,
                        content={**(record.apply_body or {}), "replayed": True})


async def apply_restore(approval_id: str, lab_path: str, node_id: int, backup_name: str,
                        principal: Any, db: AsyncSession) -> JSONResponse:
    """Apply an approved config restore once, as the credential that requested it."""
    record = store.get(approval_id)
    if (record is None or record.approval.credential_id != principal.credential_id
            or (record.token_id is not None and record.token_id != str(principal.id))):
        return _failure(404, "No such approval for this credential.", reason="approval_unknown")
    if record.approval.actor != principal.user.username:
        return _failure(403, "This approval belongs to another account.", reason="approval_forbidden")
    try:
        path = await labs.authorize_lab_access(principal.user, lab_path, db)
    except labs.LabAccessDenied:
        return _failure(403, "Access denied.")
    if not labs.LabService.file_exists(path):
        return _failure(404, "Lab does not exist (60038).")
    if path != record.path:
        return _failure(409, "The approval was requested for another lab.", reason="approval_lab_mismatch",
                        data={"lab": record.approval.lab})
    if node_id != record.approval.node_id or backup_name != record.approval.archive.name:
        return _failure(409, "The approval was requested for another node or archive.",
                        reason="approval_target_mismatch",
                        data={"node_id": record.approval.node_id, "backup": record.approval.archive.name})

    state = record.approval.state
    if state == "applying":
        return _failure(409, "This configuration restore is being applied. Retry shortly to read "
                             "its outcome.", reason="approval_busy", headers={"Retry-After": "2"})
    if state == "applied":
        return _replay(record)
    if state == "pending":
        return _failure(409, "The restore is still waiting for the account's signed-in user.",
                        reason="approval_pending")
    if state == "denied":
        return _failure(409, "The account's signed-in user denied this restore.", reason="approval_denied")
    if state == "expired":
        return _failure(409, "The approval expired. Request a new one.", reason="approval_expired")
    if state == "stale":
        return _failure(409, "The lab changed after this restore was requested, so it cannot be "
                             "applied. Request a new one.", reason="approval_stale",
                        data={"reason": record.approval.stale_reason})

    record.approval.state = "applying"
    # The approved restore finishes even if this request goes away; its outcome
    # is then read back by a repeated apply or the approval's GET route.
    task = asyncio.ensure_future(_apply(record, principal, db))
    response, cancelled = await wait_for_mutation(task)
    if cancelled:
        raise asyncio.CancelledError
    return response


async def apply_nvram_restore(approval_id: str, lab_path: str, node_id: int, point_name: str,
                              principal: Any, db: AsyncSession) -> JSONResponse:
    """Apply an approved NVRAM recovery restore, as the credential that requested it."""
    record = store.get(approval_id)
    if (record is None or record.operation != "nvram_restore"
            or record.approval.credential_id != principal.credential_id
            or (record.token_id is not None and record.token_id != str(principal.id))):
        return _failure(404, "No such approval for this credential.", reason="approval_unknown")
    if record.approval.actor != principal.user.username:
        return _failure(403, "This approval belongs to another account.", reason="approval_forbidden")
    try:
        path = await labs.authorize_lab_access(principal.user, lab_path, db)
    except labs.LabAccessDenied:
        return _failure(403, "Access denied.")
    if not labs.LabService.file_exists(path):
        return _failure(404, "Lab does not exist (60038).")
    if path != record.path:
        return _failure(409, "The approval was requested for another lab.", reason="approval_lab_mismatch",
                        data={"lab": record.approval.lab})
    if node_id != record.approval.node_id or point_name != record.approval.archive.name:
        return _failure(409, "The approval was requested for another node or recovery point.",
                        reason="approval_target_mismatch",
                        data={"node_id": record.approval.node_id, "point": record.approval.archive.name})

    state = record.approval.state
    if state == "applying":
        return _failure(409, "This NVRAM recovery restore is being applied. Retry shortly to read "
                             "its outcome.", reason="approval_busy", headers={"Retry-After": "2"})
    if state == "applied":
        return _replay(record)
    if state == "pending":
        return _failure(409, "The restore is still waiting for the account's signed-in user.",
                        reason="approval_pending")
    if state == "denied":
        return _failure(409, "The account's signed-in user denied this restore.", reason="approval_denied")
    if state == "expired":
        return _failure(409, "The approval expired. Request a new one.", reason="approval_expired")
    if state == "stale":
        return _failure(409, "The lab changed after this restore was requested, so it cannot be "
                             "applied. Request a new one.", reason="approval_stale",
                        data={"reason": record.approval.stale_reason})

    record.approval.state = "applying"
    # The approved restore finishes even if this request goes away; its outcome
    # is then read back by a repeated apply, which replays it without selecting
    # the point a second time.
    task = asyncio.ensure_future(_apply(record, principal, db, under_lock=_apply_nvram_under_lock))
    response, cancelled = await wait_for_mutation(task)
    if cancelled:
        raise asyncio.CancelledError
    return response


@router.post("/{lab_path:path}/nodes/{node_id}/config-backups/{backup_name}/apply-restore",
             dependencies=[LAB_ACCESS], response_model=ConfigRestoreApplyResponse,
             responses={403: {"description": "Not the requesting personal access token."},
                        404: {"description": "No such approval for this credential, or no such lab."},
                        409: {"description": "Not approved, denied, expired, stale, already in progress, "
                                             "or for another lab, node or archive."},
                        500: {"description": "Unexpected error; the recorded outcome replays."},
                        503: {"description": "The lab is busy; the approval stays valid."}})
async def apply_restore_approval(lab_path: str, node_id: int, backup_name: str,
                                 body: ConfigRestoreApplyRequest, request: Request,
                                 db: AsyncSession = Depends(get_db)):
    """Apply an approved configuration restore. Only the requesting token.

    The strict body carries nothing but the opaque ``approval_id``; the
    approval itself binds the lab, node, archive, review digest and
    acknowledgement the runtime executes against. A repeated apply replays
    the recorded outcome without executing again.
    """
    principal = _token(request)
    if principal is None:
        return _failure(403, _CREDENTIAL_REQUIRED, reason="credential_required")
    return await apply_restore(body.approval_id, lab_path, node_id, backup_name, principal, db)


# ---- the person's side (signed-in session only) --------------------------------


def _session_required(request: Request) -> JSONResponse | None:
    if _token(request) is not None:
        return _failure(403, _SESSION_REQUIRED, reason="session_required")
    return None


@router.get("/_/config-restore-approvals", response_model=ConfigRestoreApprovalListResponse)
async def list_restore_approvals(request: Request, current_user: UserRead = Depends(get_current_user)):
    """The signed-in user's config-restore approvals: waiting first, then recent decisions."""
    if (refusal := _session_required(request)) is not None:
        return refusal
    approvals = [record.approval for record in store.for_actor(current_user.username)]
    return ConfigRestoreApprovalListResponse(data={"approvals": approvals},
                                             message="Configuration restore approvals listed.")


@router.post("/_/config-restore-approvals/{approval_id}/decision", response_model=ConfigRestoreApprovalResponse,
             responses={409: {"description": "Already decided, expired, or no longer current."}})
async def decide_restore_approval(approval_id: str, request: Request, body: ConfigRestoreDecisionRequest,
                                  current_user: UserRead = Depends(get_current_user),
                                  db: AsyncSession = Depends(get_db)):
    """Approve or deny a waiting config-restore request of the signed-in account."""
    if (refusal := _session_required(request)) is not None:
        return refusal
    record = store.get(approval_id)
    if record is None or record.approval.actor != current_user.username:
        return _failure(404, "No such approval.", reason="approval_unknown")
    if body.approve:
        try:
            await labs.authorize_lab_access(current_user, record.path, db)
        except labs.LabAccessDenied:
            return _failure(403, "Access denied.")
    if record.approval.state != "pending":
        return _failure(409, "This approval was already decided or is no longer waiting.",
                        reason="approval_not_pending")

    if body.approve:
        try:
            data = labs._read_lab_data(record.path)
        except (FileNotFoundError, labs.LegacyLabSchemaError):
            data = None
        problem = "lab_unreadable" if data is None else _binding_problem(record, data)
        if problem is not None:
            return await _stale(record, problem, current_user.username,
                                _lab_revision(data) if data else None)

    record.approval.decision = ConfigRestoreDecision(
        approve=body.approve, by=current_user.username, at=_iso(time.time()), note=body.note.strip(),
    )
    _finish(record, "approved" if body.approve else "denied")
    await _audit("approval.approved" if body.approve else "approval.denied",
                 record, current_user.username, {
        "approval_id": record.approval.id, "credential_id": record.approval.credential_id,
        "note": record.approval.decision.note,
        "node": {"id": record.approval.node_id, "name": record.approval.node_name},
        **record.target_audit_keys(),
        "review_digest": record.approval.review_digest,
    })
    return ConfigRestoreApprovalResponse(data=record.approval, message=(
        "Approved. The token can apply it until it expires." if body.approve
        else "Denied. The token cannot apply it."
    ))


def mount(parent: APIRouter) -> None:
    """Insert ahead of the labs catch-all (``GET /{lab_path:path}``)."""
    index = max(i for i, route in enumerate(parent.routes) if route.path == _CATCH_ALL and "GET" in route.methods)
    parent.routes[index:index] = router.routes


# Called from the end of lab_operations (which app.routers.labs imports last),
# or run directly when this module is imported first; either way it runs once.
mount(labs.router)
