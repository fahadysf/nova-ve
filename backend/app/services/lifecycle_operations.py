# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Durable, reconnectable and cancellable node start/stop operations (#438).

An operation is recorded before anything runs and executed by a background
task, one node at a time in ascending id order, through the same per-node
handlers as the synchronous routes. A client that loses a response retries
with the same idempotency key, or reads the operation back by id.

Before **each** target the runner re-reads the authority it acts under (token
or sign-in, account lifecycle, scope, lab reach) and the lab itself (identity,
and that the node is still the one selected). Any doubt stops it. The same
lab id and node identity are bound to the handler call, which re-checks them
on the lab it actually starts from (under the admission locks) or stops from.

Cancellation, revocation and shutdown stop targets that have not started. A
node operation already in flight cannot be fenced, so it finishes and its
result is recorded. Nothing is stopped or undone on the caller's behalf.

``running`` is committed before a node is touched. After a restart, operations
that were not finished are marked ``interrupted`` and are never resumed. One
controller process owns execution.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.security import verify_access_token
from app.database import async_session_maker
from app.models.lifecycle_operation import LifecycleOperationRecord as Record
from app.models.user import User
from app.schemas.lab_operations import (
    LAB_IDENTITY_MESSAGE,
    LAB_IDENTITY_REASON,
    MAX_OPERATION_TARGETS,
    OperationCounts,
    OperationDetail,
    OperationRequest,
    OperationSummary,
    OperationTarget,
    lab_identity_matches,
)
from app.schemas.user import UserRead
from app.services import api_tokens, audit_service
from app.services.async_utils import wait_for_mutation
from app.services.lab_service import _labs_dir

_logger = logging.getLogger("nova-ve.lifecycle_operations")

ACTIVE_STATES = ("pending", "running", "cancelling")
MAX_ACTIVE_PER_OWNER = 5
MAX_ACTIVE_TOTAL = 32
MAX_RETAINED_PER_OWNER = 200
RETENTION_SECONDS = 7 * 86400
# A finished record, and so its idempotency key, is kept at least this long.
MIN_KEY_LIFETIME_SECONDS = 86400
SHUTDOWN_TIMEOUT_SECONDS = 30.0
_FINAL_WRITE_ATTEMPTS = 3
_FINAL_WRITE_RETRY_SECONDS = 0.5
_ACCOUNT_KEY = "account"

_CANCEL_MESSAGES = {
    "user_requested": "Cancelled before this node was started.",
    "shutdown": "The controller shut down before this node was started.",
    "restart": "The controller restarted before this node was started.",
    "credential_revoked": "The credential that submitted the operation is no longer valid.",
    "authorization_lost": "The submitter may no longer run this operation on this lab.",
    "authorization_unavailable": "The submitter's authority could not be verified.",
    "lab_changed": "The lab was removed, replaced or became unreadable.",
    "history_unavailable": "The operation's progress could not be recorded.",
}
_INTERRUPTED_MESSAGE = (
    "The controller stopped while this node's operation was in flight. Read the node's state."
)


class OperationError(Exception):
    """A refused request, ready to become an HTTP error."""

    def __init__(self, code: int, message: str, *, reason: str, data: dict | None = None,
                 headers: dict[str, str] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason
        self.data = data
        self.headers = headers


@dataclass(frozen=True)
class RunnerCredential:
    """What the runner needs to re-check authority later. Holds no secret."""

    kind: str
    token_id: uuid.UUID | None = None
    label: str | None = None
    proof: str | None = None
    expires_at: int | None = None

    @property
    def principal_key(self) -> str:
        return str(self.token_id) if self.token_id is not None else _ACCOUNT_KEY


@dataclass
class _Live:
    """An operation this process is running: the only writer of its record."""

    id: str
    owner: str
    credential: RunnerCredential
    lab_path: str
    lab_id: str
    lab_name: str
    operation: str
    targets: list[dict]
    state: str = "pending"
    cancel_reason: str | None = None
    started_at: int | None = None
    finished_at: int | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None


def _now() -> int:
    return int(time.time())


def _iso(epoch: int | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _session_proof(session_token: str) -> str:
    key = get_settings().SECRET_KEY.encode()
    return hmac.new(key, f"lifecycle-session\0{session_token}".encode(), hashlib.sha256).hexdigest()


async def resolve_credential(request: Any, user: Any, db: AsyncSession) -> RunnerCredential:
    """The authority behind an already authenticated request, or a refusal."""
    principal = getattr(request.state, "api_token", None)
    if principal is not None:
        return RunnerCredential("token", token_id=principal.id, label=principal.prefix,
                                expires_at=principal.expires_at)
    cookie = request.cookies.get("nova_session")
    if cookie and request.cookies.get("nova_user") == user.username:
        row = await _account(db, user.username)
        if row is not None and row.session_token and hmac.compare_digest(row.session_token.encode(), cookie.encode()):
            return RunnerCredential("session", proof=_session_proof(cookie))
    scheme, _, bearer = (request.headers.get("authorization") or "").partition(" ")
    if scheme.lower() == "bearer" and bearer:
        try:
            payload = verify_access_token(bearer.strip())
        except Exception:  # noqa: BLE001 - not a login token; refused below
            payload = {}
        expires = payload.get("exp")
        if payload.get("sub") == user.username and isinstance(expires, (int, float)):
            return RunnerCredential("login", expires_at=int(expires))
    raise OperationError(403, "The request's credential cannot run a background operation.",
                         reason="credential_required")


async def _account(db: AsyncSession, username: str) -> User | None:
    result = await db.execute(
        select(User).where(User.username == username).execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def authorize_target(user: Any, lab_path: str, db: AsyncSession) -> tuple[str, str | None]:
    """Return the canonical path and, for an ownership grant, its registered lab ID."""
    from app.routers import labs

    try:
        path, lab_id = await labs._authorize_lab(user, lab_path, db)
    except labs.LabAccessDenied:
        raise OperationError(403, "Access denied.", reason="access_denied") from None
    if not lab_id and not labs.can_access_lab(user, path, None):
        raise OperationError(403, "Access denied.", reason="access_denied")
    return path, lab_id


def _read_lab(lab_path: str) -> dict:
    from app.routers import labs

    return labs._read_lab_data(lab_path)


def _counts(targets: list[dict]) -> OperationCounts:
    counts: dict[str, int] = {}
    for target in targets:
        counts[target["status"]] = counts.get(target["status"], 0) + 1
    return OperationCounts(targets=len(targets), **counts)


def _summary_fields(row: Record) -> dict:
    return {
        "id": row.id, "operation": row.operation, "scope": row.scope, "state": row.state,
        "done": row.state not in ACTIVE_STATES, "lab": "/" + row.lab_path, "lab_id": row.lab_id,
        "lab_name": row.lab_name, "revision": row.revision, "actor": row.owner,
        "credential_kind": row.credential_kind, "credential_id": row.credential_label,
        "cancel_requested": row.cancel_reason is not None, "cancel_reason": row.cancel_reason,
        "created_at": _iso(row.created_at), "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at), "summary": _counts(row.targets),
    }


def summary_view(row: Record) -> OperationSummary:
    return OperationSummary(**_summary_fields(row))


def detail_view(row: Record) -> OperationDetail:
    targets = [
        OperationTarget(**{
            **{key: value for key, value in target.items() if key != "identity"},
            "started_at": _iso(target.get("started_at")), "finished_at": _iso(target.get("finished_at")),
        })
        for target in row.targets
    ]
    return OperationDetail(**_summary_fields(row), targets=targets)


def _skip_pending(targets: list[dict], reason: str, now: int) -> None:
    for target in targets:
        if target["status"] == "pending":
            target.update(status="cancelled", code=reason, message=_CANCEL_MESSAGES[reason], finished_at=now)


def _interrupt_running(targets: list[dict], now: int) -> None:
    for target in targets:
        if target["status"] == "running":
            target.update(status="interrupted", code="interrupted", message=_INTERRUPTED_MESSAGE,
                          finished_at=now)


def _final_state(targets: list[dict], cancel_reason: str | None) -> str:
    statuses = [target["status"] for target in targets]
    if "interrupted" in statuses:
        return "interrupted"
    if "cancelled" in statuses:
        return "interrupted" if cancel_reason in ("shutdown", "restart", "history_unavailable") else "cancelled"
    failed = statuses.count("failed")
    if not failed:
        return "succeeded"
    return "failed" if failed == len(statuses) else "partial"


class _RecordGone(Exception):
    """The record was deleted (its account was removed)."""


class LifecycleOperationService:
    def __init__(self, session_factory: Callable[[], Any] | None = None) -> None:
        self.session_factory = session_factory or async_session_maker
        self._live: dict[str, _Live] = {}
        self._admission = asyncio.Lock()
        self._closing = False

    # ---- submission -----------------------------------------------------------

    async def submit(self, db: AsyncSession, user: Any, credential: RunnerCredential, lab_path: str,
                     request: OperationRequest, idempotency_key: str) -> tuple[OperationDetail, bool]:
        """Record and start one operation, or return the one this key already made."""
        # A caller that goes away must not leave a recorded operation unstarted.
        task = asyncio.ensure_future(
            self._submit(db, user, credential, lab_path, request, idempotency_key)
        )
        result, cancelled = await wait_for_mutation(task)
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def _submit(self, db: AsyncSession, user: Any, credential: RunnerCredential, lab_path: str,
                      request: OperationRequest, idempotency_key: str) -> tuple[OperationDetail, bool]:
        owner = user.username
        path, authorized_lab_id = await authorize_target(user, lab_path, db)
        node_ids = None if request.node_ids is None else sorted(request.node_ids)
        fields = [path, request.operation, node_ids, request.expected_revision]
        # Appended only when given, so records made without it still replay.
        if request.expected_lab_id is not None:
            fields.append(request.expected_lab_id)
        digest = hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()
        key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest()
        existing_query = select(Record).where(
            Record.owner == owner, Record.principal_key == credential.principal_key,
            Record.key_hash == key_hash,
        ).execution_options(populate_existing=True)

        async with self._admission:
            existing = (await db.execute(existing_query)).scalar_one_or_none()
            if existing is not None:
                return await self._replay(db, existing, digest), True
            if self._closing:
                raise OperationError(503, "The controller is shutting down; retry shortly.",
                                     reason="shutting_down", headers={"Retry-After": "30"})
            data, targets = await asyncio.to_thread(
                self._plan, path, node_ids, request.expected_revision, request.expected_lab_id,
                authorized_lab_id=authorized_lab_id,
            )
            await self._admit(db, owner)
            now = _now()
            live = _Live(
                id=uuid.uuid4().hex, owner=owner, credential=credential, lab_path=path,
                lab_id=str(data["id"]).strip(),
                lab_name=str((data.get("meta") or {}).get("name") or path)[:255],
                operation=request.operation, targets=targets,
            )
            row = Record(
                id=live.id, owner=owner, principal_key=credential.principal_key, key_hash=key_hash,
                request_digest=digest, credential_kind=credential.kind, token_id=credential.token_id,
                credential_label=credential.label,
                credential_proof=credential.proof if targets else None,
                credential_expires_at=credential.expires_at, lab_path=path, lab_id=live.lab_id,
                lab_name=live.lab_name, revision=int((data.get("meta") or {}).get("revision") or 0),
                operation=request.operation, scope="all" if node_ids is None else "selected",
                state="pending" if targets else "succeeded", cancel_reason=None,
                targets=[dict(target) for target in targets], created_at=now, started_at=None,
                finished_at=None if targets else now,
            )
            view = detail_view(row)
            # Registered before the commit: a reader must never see an active
            # record that no task owns.
            self._live[live.id] = live
            try:
                db.add(row)
                await db.commit()
            except IntegrityError:
                self._live.pop(live.id, None)
                await db.rollback()
                existing = (await db.execute(existing_query)).scalar_one_or_none()
                if existing is None:
                    raise
                return await self._replay(db, existing, digest), True
            except BaseException:
                self._live.pop(live.id, None)
                raise

            await self._audit("operation.submitted", live, owner, {
                "operation": request.operation, "node_ids": [item["node_id"] for item in targets],
            })
            if targets:
                live.task = asyncio.create_task(self._run(live), name=f"lifecycle-{live.id}")
            else:
                live.done.set()
                self._live.pop(live.id, None)
            return view, False

    async def _replay(self, db: AsyncSession, row: Record, digest: str) -> OperationDetail:
        if row.request_digest != digest:
            raise OperationError(
                409, "This idempotency key was used for a different request. Nothing was changed.",
                reason="idempotency_conflict", data={"operation_id": row.id},
            )
        return detail_view(await self._reconciled(db, row))

    @staticmethod
    def _plan(path: str, node_ids: list[int] | None, expected_revision: int | None,
              expected_lab_id: str | None = None, *,
              authorized_lab_id: str | None = None) -> tuple[dict, list[dict]]:
        from app.routers import lab_operations as ops
        from app.routers import labs

        try:
            if (_labs_dir() / path).resolve() != _labs_dir() / path:
                raise PermissionError(path)
            data = _read_lab(path)
        except labs.LegacyLabSchemaError as exc:
            raise OperationError(422, labs._legacy_schema_response(exc)["message"],
                                 reason="legacy_schema") from None
        except FileNotFoundError:
            raise OperationError(404, ops._LAB_MISSING, reason="lab_missing") from None
        except (PermissionError, labs.LabAccessDenied):
            raise OperationError(403, "Access denied.", reason="access_denied") from None
        if not lab_identity_matches(data, authorized_lab_id):
            raise OperationError(403, "Access denied.", reason="access_denied")
        if not str(data.get("id") or "").strip():
            raise OperationError(422, "The lab file has no id, so an operation cannot be bound to it.",
                                 reason="lab_unidentified")
        # Checked on the snapshot whose id and nodes the operation is bound to.
        if not lab_identity_matches(data, expected_lab_id):
            raise OperationError(409, LAB_IDENTITY_MESSAGE, reason=LAB_IDENTITY_REASON)
        revision = labs._lab_revision(data)
        if expected_revision is not None and revision != expected_revision:
            raise OperationError(409, "The lab changed. Nothing was started or stopped.",
                                 reason="revision_conflict", data={"current_revision": revision})
        nodes = ops._nodes(data)
        selected = sorted(nodes) if node_ids is None else node_ids
        unknown = [node_id for node_id in selected if node_id not in nodes]
        if unknown:
            raise OperationError(422, "Nodes are not in this lab: " + ", ".join(map(str, unknown)) + ".",
                                 reason="unknown_nodes", data={"node_ids": unknown})
        if len(selected) > MAX_OPERATION_TARGETS:
            raise OperationError(
                422, f"One operation covers at most {MAX_OPERATION_TARGETS} nodes; select fewer.",
                reason="too_many_nodes",
            )
        return data, [{
            "node_id": node_id, "name": str(nodes[node_id].get("name") or f"node-{node_id}")[:255],
            "type": str(nodes[node_id].get("type") or "")[:32], "status": "pending",
            "identity": labs._node_fingerprint(nodes[node_id]),
        } for node_id in selected]

    async def _admit(self, db: AsyncSession, owner: str) -> None:
        """Bound what runs and what is kept, pruning old history first."""
        mine = sum(live.owner == owner for live in self._live.values())
        if mine >= MAX_ACTIVE_PER_OWNER or len(self._live) >= MAX_ACTIVE_TOTAL:
            raise OperationError(429, "Too many operations are still running. Wait or cancel one.",
                                 reason="too_many_operations", headers={"Retry-After": "10"})
        now = _now()
        await db.execute(delete(Record).where(
            Record.state.not_in(ACTIVE_STATES), Record.finished_at < now - RETENTION_SECONDS,
        ))
        kept = (await db.execute(select(func.count()).select_from(Record).where(Record.owner == owner))).scalar_one()
        excess = kept - MAX_RETAINED_PER_OWNER + 1
        if excess > 0:
            oldest = (await db.execute(
                select(Record.id).where(
                    Record.owner == owner, Record.state.not_in(ACTIVE_STATES),
                    Record.finished_at < now - MIN_KEY_LIFETIME_SECONDS,
                ).order_by(Record.finished_at, Record.id).limit(excess)
            )).scalars().all()
            if len(oldest) < excess:
                raise OperationError(429, "The account's operation history is full. Retry later.",
                                     reason="history_full", headers={"Retry-After": "3600"})
            await db.execute(delete(Record).where(Record.id.in_(oldest)))

    # ---- reading --------------------------------------------------------------

    @staticmethod
    def _visible(user: Any, credential: RunnerCredential, path: str):
        """A token sees what it submitted; a signed-in user their account's
        operations; a signed-in administrator everyone's, for this lab."""
        conditions = [Record.lab_path == path]
        if credential.token_id is not None:
            conditions += [Record.owner == user.username, Record.principal_key == credential.principal_key]
        elif user.role != "admin":
            conditions.append(Record.owner == user.username)
        return conditions

    async def _find(self, db: AsyncSession, user: Any, credential: RunnerCredential, lab_path: str,
                    operation_id: str) -> Record:
        path, _ = await authorize_target(user, lab_path, db)
        row = (await db.execute(
            select(Record).where(Record.id == operation_id, *self._visible(user, credential, path))
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if row is None:
            raise OperationError(404, "No such operation for this lab and credential.",
                                 reason="operation_unknown")
        return await self._reconciled(db, row)

    async def get(self, db: AsyncSession, user: Any, credential: RunnerCredential, lab_path: str,
                  operation_id: str, wait: float = 0) -> OperationDetail:
        row = await self._find(db, user, credential, lab_path, operation_id)
        live = self._live.get(row.id)
        if wait > 0 and live is not None and row.state in ACTIVE_STATES:
            await db.rollback()  # do not hold a connection while waiting
            try:
                await asyncio.wait_for(live.done.wait(), wait)
            except asyncio.TimeoutError:
                pass
            row = await self._find(db, user, credential, lab_path, operation_id)
        return detail_view(row)

    async def history(self, db: AsyncSession, user: Any, credential: RunnerCredential, lab_path: str,
                      limit: int, offset: int) -> tuple[list[OperationSummary], int | None]:
        path, _ = await authorize_target(user, lab_path, db)
        rows = (await db.execute(
            select(Record).where(*self._visible(user, credential, path))
            .order_by(Record.created_at.desc(), Record.id.desc()).offset(offset).limit(limit + 1)
            .execution_options(populate_existing=True)
        )).scalars().all()
        page = [summary_view(await self._reconciled(db, row)) for row in rows[:limit]]
        return page, offset + limit if len(rows) > limit else None

    async def _reconciled(self, db: AsyncSession, row: Record) -> Record:
        """Close an unfinished record that no task in this process owns."""
        if row.state not in ACTIVE_STATES or row.id in self._live:
            return row
        now = _now()
        targets = [dict(target) for target in row.targets]
        reason = row.cancel_reason or "restart"
        _interrupt_running(targets, now)
        _skip_pending(targets, "restart", now)
        # Conditional: the owning task may have finished since the row was read.
        await db.execute(
            update(Record).where(Record.id == row.id, Record.state.in_(ACTIVE_STATES))
            .values(state="interrupted", cancel_reason=reason, targets=targets, finished_at=now,
                    credential_proof=None)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        await db.refresh(row)
        return row

    async def recover(self) -> int:
        """At startup: mark what an earlier process left unfinished. Never raises."""
        try:
            async with self.session_factory() as db:
                rows = (await db.execute(
                    select(Record).where(Record.state.in_(ACTIVE_STATES))
                )).scalars().all()
                stale = [row for row in rows if row.id not in self._live]
                for row in stale:
                    await self._reconciled(db, row)
                return len(stale)
        except Exception:  # noqa: BLE001 - startup continues; reads reconcile later
            _logger.warning("Could not recover lifecycle operations", exc_info=True)
            return 0

    # ---- cancellation and shutdown --------------------------------------------

    async def cancel(self, db: AsyncSession, user: Any, credential: RunnerCredential, lab_path: str,
                     operation_id: str) -> OperationDetail:
        """Stop targets that have not started. Repeating it changes nothing."""
        row = await self._find(db, user, credential, lab_path, operation_id)
        live = self._live.get(row.id)
        if live is None or row.state not in ACTIVE_STATES:
            return detail_view(await self._find(db, user, credential, lab_path, operation_id))
        await db.rollback()
        try:
            requested = await self._request_cancel(live, "user_requested")
        except _RecordGone:
            raise OperationError(404, "No such operation for this lab and credential.",
                                 reason="operation_unknown") from None
        except Exception:
            _logger.exception("Could not record cancellation of operation %s", operation_id)
            raise OperationError(
                503, "Cancellation was accepted but could not be recorded. Read the operation again.",
                reason="history_unavailable", headers={"Retry-After": "2"},
            ) from None
        if requested:
            await self._audit("operation.cancel_requested", live, user.username, {})
        return detail_view(await self._find(db, user, credential, lab_path, operation_id))

    async def _request_cancel(self, live: _Live, reason: str) -> bool:
        async with live.lock:
            if live.finished_at is not None or live.cancel_reason is not None:
                return False
            live.cancel_reason = reason
            live.state = "cancelling"
            _skip_pending(live.targets, reason, _now())
            await self._write(live)
            return True

    async def shutdown(self, timeout: float = SHUTDOWN_TIMEOUT_SECONDS) -> None:
        """Refuse new work, skip pending targets and wait for what is in flight."""
        self._closing = True
        running = list(self._live.values())
        for live in running:
            try:
                await self._request_cancel(live, "shutdown")
            except Exception:  # noqa: BLE001 - the skip holds in memory
                _logger.warning("Could not record shutdown of operation %s", live.id, exc_info=True)
        tasks = [live.task for live in running if live.task is not None]
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
        for live in running:
            if live.done.is_set():
                continue
            # Still in flight. Say so now; a later real result overwrites this.
            try:
                async with live.lock:
                    targets = [dict(target) for target in live.targets]
                    _interrupt_running(targets, _now())
                    await self._write(live, targets=targets, state="interrupted", finished_at=_now())
            except Exception:  # noqa: BLE001 - startup recovery covers it
                _logger.warning("Could not record interrupted operation %s", live.id, exc_info=True)

    # ---- execution ------------------------------------------------------------

    async def _write(self, live: _Live, **override: Any) -> None:
        """Persist the live state. The caller holds ``live.lock``."""
        values = {
            "state": live.state, "cancel_reason": live.cancel_reason,
            "targets": [dict(target) for target in live.targets],
            "started_at": live.started_at, "finished_at": live.finished_at, **override,
        }
        if values["finished_at"] is not None:
            values["credential_proof"] = None
        async with self.session_factory() as db:
            result = await db.execute(
                update(Record).where(Record.id == live.id).values(**values)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            if result.rowcount == 0:
                raise _RecordGone

    async def _authority(self, live: _Live) -> tuple[UserRead | None, str | None]:
        """``(user to act as, None)``, or ``(None, why the runner must stop)``."""
        return await self.authority(
            live.credential, live.owner, live.operation, live.lab_path, expected_lab_id=live.lab_id,
        )

    async def authority(self, credential: RunnerCredential, owner: str, operation: str,
                        lab_path: str, *, expected_lab_id: str | None = None) -> tuple[UserRead | None, str | None]:
        """Re-read a credential's right to ``operation`` on the canonical ``lab_path``.

        Uses its own short session, closed before the caller touches a node.
        """
        now = _now()
        async with self.session_factory() as db:
            if credential.kind == "token":
                principal = await api_tokens.lookup_pat(db, credential.token_id)
                if principal is None or principal.user.username != owner:
                    return None, "credential_revoked"
                route = f"/api/labs/{{lab_path:path}}/nodes/{{node_id}}/{operation}"
                if api_tokens.rest_access_denial(principal, "POST", route, {"lab_path": lab_path}):
                    return None, "authorization_lost"
                user = principal.user
            else:
                row = await _account(db, owner)
                if row is None or not api_tokens._account_allows_tokens(row, now):
                    return None, "credential_revoked"
                if credential.kind == "session":
                    if (not row.session_token or (row.session_expires or 0) <= now
                            or not hmac.compare_digest(_session_proof(row.session_token), credential.proof or "")):
                        return None, "credential_revoked"
                elif (credential.expires_at or 0) <= now:
                    return None, "credential_revoked"
                user = UserRead.model_validate(row)
            try:
                path, authorized_lab_id = await authorize_target(user, lab_path, db)
                if path != lab_path or (
                    authorized_lab_id and expected_lab_id and authorized_lab_id != expected_lab_id
                ):
                    return None, "authorization_lost"
            except OperationError:
                return None, "authorization_lost"
        return user, None

    @staticmethod
    def _check_target(live: _Live, target: dict) -> tuple[str | None, str | None]:
        """``(reason to stop everything, reason to refuse this node)``."""
        from app.routers import lab_operations as ops
        from app.routers import labs

        try:
            if (_labs_dir() / live.lab_path).resolve() != _labs_dir() / live.lab_path:
                return "lab_changed", None
            data = _read_lab(live.lab_path)
            if str(data.get("id") or "").strip() != live.lab_id:
                return "lab_changed", None
            node = ops._nodes(data).get(target["node_id"])
        except Exception:  # noqa: BLE001 - an unreadable lab is not the selected lab
            _logger.warning("Operation %s: lab is unreadable", live.id, exc_info=True)
            return "lab_changed", None
        if node is None:
            return None, "node_missing"
        if labs._node_fingerprint(node) != target["identity"]:
            return None, "node_changed"
        return None, None

    async def _execute(self, live: _Live, target: dict, user: UserRead) -> dict:
        """Run one node through the synchronous routes' per-target machinery."""
        from app.routers import lab_operations as ops

        node_id = target["node_id"]
        runtime = ops.NodeRuntimeService()
        before = (await ops._snapshot(runtime, live.lab_id, [node_id]))[node_id]
        collected = ops._Target(node_id, {}, before)
        async with self.session_factory() as db:
            await ops._run_targets(
                f"{live.operation}_node", live.lab_path, [node_id], {node_id: collected}, runtime,
                live.lab_id, ops._DESIRED_STATE[live.operation], user, db,
                fingerprints={node_id: target["identity"]},
            )
        result = collected.result()
        return {
            "status": result.outcome,
            **result.model_dump(include={
                "before", "state", "runtime_state", "host_id", "host_name", "error", "code", "message",
            }),
        }

    async def _step(self, live: _Live, target: dict) -> bool:
        """Run one pending target. ``False`` once nothing more may start."""
        stop = refusal = user = None
        try:
            user, stop = await self._authority(live)
        except Exception:  # noqa: BLE001 - unverified authority is no authority
            _logger.warning("Operation %s: could not verify authority", live.id, exc_info=True)
            stop = "authorization_unavailable"
        if stop is None:
            stop, refusal = await asyncio.to_thread(self._check_target, live, target)

        async with live.lock:
            if live.cancel_reason is not None:
                return False
            if stop is not None:
                live.cancel_reason = stop
                _skip_pending(live.targets, stop, _now())
                return False
            if refusal is not None:
                message = ("The node no longer exists." if refusal == "node_missing"
                           else "The node changed after the operation was submitted.")
                target.update(status="failed", code=refusal, message=message, finished_at=_now())
                await self._write(live)
                return True
            target.update(status="running", started_at=_now())
            try:
                await self._write(live)
            except BaseException:
                # Nothing was attempted: an unrecorded operation must not run.
                target.update(status="pending", started_at=None)
                raise

        try:
            outcome = await self._execute(live, target, user)
        except Exception:  # noqa: BLE001 - one node must not hide the others
            _logger.exception("Operation %s: node %s failed", live.id, target["node_id"])
            outcome = {"status": "failed", "code": "internal_error",
                       "message": "Unexpected error; see the server log."}
        async with live.lock:
            target.update(outcome, finished_at=_now())
            await self._write(live)
        return True

    async def _run(self, live: _Live) -> None:
        try:
            async with live.lock:
                live.started_at = _now()
                if live.cancel_reason is None:
                    live.state = "running"
                await self._write(live)
            for target in live.targets:
                if target["status"] != "pending" or not await self._step(live, target):
                    break
        except asyncio.CancelledError:
            live.cancel_reason = live.cancel_reason or "shutdown"
            raise
        except _RecordGone:
            _logger.warning("Operation %s was deleted while running; stopping", live.id)
        except Exception:  # noqa: BLE001 - recorded below
            _logger.exception("Operation %s stopped: progress could not be recorded", live.id)
            live.cancel_reason = live.cancel_reason or "history_unavailable"
        finally:
            await self._finish(live)

    async def _finish(self, live: _Live) -> None:
        try:
            async with live.lock:
                now = _now()
                # Left running only when the task itself was cancelled mid-node.
                _interrupt_running(live.targets, now)
                _skip_pending(live.targets, live.cancel_reason or "history_unavailable", now)
                live.state = _final_state(live.targets, live.cancel_reason)
                live.finished_at = now
                for attempt in range(1, _FINAL_WRITE_ATTEMPTS + 1):
                    try:
                        await self._write(live)
                        break
                    except _RecordGone:
                        break
                    except Exception:  # noqa: BLE001 - a later read reconciles it
                        _logger.warning("Operation %s: final write %d failed", live.id, attempt, exc_info=True)
                        if attempt < _FINAL_WRITE_ATTEMPTS:
                            await asyncio.sleep(_FINAL_WRITE_RETRY_SECONDS)
            await self._audit("operation.finished", live, live.owner, {
                "state": live.state, "cancel_reason": live.cancel_reason,
                "summary": _counts(live.targets).model_dump(),
            }, outcome="success" if live.state == "succeeded" else "failure")
        finally:
            live.done.set()
            self._live.pop(live.id, None)

    @staticmethod
    async def _audit(event: str, live: _Live, actor: str, detail: dict, *, outcome: str = "success") -> None:
        await audit_service.record(
            event, actor=actor, outcome=outcome, target_type="lab", target_id="/" + live.lab_path,
            target_name=live.lab_name, lab_path="/" + live.lab_path, lab_name=live.lab_name,
            detail={"operation_id": live.id, **detail},
        )


service = LifecycleOperationService()
