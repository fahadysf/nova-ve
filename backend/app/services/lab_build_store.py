"""Create a complete lab at one filesystem publication point (#439)."""

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.lab import LabBuildReceipt, LabMeta
from app.schemas.lab import LabMetaUpdate
from app.services.async_utils import wait_for_mutation
from app.services.lab_service import LabService, _lab_file_path, _labs_dir, lab_membership_lock
from app.services.link_service import _recompute_mac_registry

logger = logging.getLogger(__name__)


def _sync_path(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(filename: str, data: dict) -> None:
    LabService.write_lab_json_static(filename, data)
    # Persist the rename and any newly created folders before retiring the intent.
    path = _lab_file_path(filename)
    root = _labs_dir()
    while path != root:
        _sync_path(path)
        path = path.parent
    _sync_path(root)


def _disk_identity(filename: str) -> str | None:
    try:
        with _lab_file_path(filename).open() as source:
            data = json.load(source)
        return str(data["id"])
    except FileNotFoundError:
        return None


async def _register(db: AsyncSession, intent: LabBuildReceipt) -> None:
    db.add(LabMeta(
        id=intent.id, owner=intent.owner, filename=intent.filename,
        path="/" + intent.filename, **intent.registration,
    ))
    await db.flush()
    intent.lab_id = intent.id
    intent.registration = None


async def _recover_locked(db: AsyncSession, filename: str) -> None:
    result = await db.execute(select(LabBuildReceipt).where(
        LabBuildReceipt.filename == filename, LabBuildReceipt.lab_id.is_(None),
    ).execution_options(populate_existing=True))
    intent = result.scalar_one_or_none()
    if intent is None:
        return
    # A process died between the durable intent and registration. A complete
    # file with our generated identity is the publication point. Never replace
    # a different file at this name or reconstruct the lab from a stale plan.
    published = await asyncio.to_thread(_disk_identity, filename) == str(intent.id)
    if published:
        await _register(db, intent)
    else:
        await db.delete(intent)
    await db.commit()
    if published:
        data = await asyncio.to_thread(LabService.read_lab_json_static, filename)
        _recompute_mac_registry(filename, data)


async def recover_pending_builds(db: AsyncSession) -> None:
    """Run before the startup ghost-lab sweep. Each target is re-read under lock."""
    pending = await db.execute(select(LabBuildReceipt.filename).where(LabBuildReceipt.lab_id.is_(None)))
    for filename in pending.scalars().all():
        try:
            async with lab_membership_lock(filename, ipam=True):
                await _recover_locked(db, filename)
        except Exception:
            # One unavailable folder must not block recovery for other labs.
            await db.rollback()
            logger.exception("Could not recover pending lab build %s", filename)


async def persist_lab_build(
    db: AsyncSession, *, owner: str, filename: str, request_digest: str,
    idempotency_key: str | None, assemble: Callable[[], tuple[dict, dict]],
    preflight: Callable[[dict], Awaitable[None]] | None = None,
    authorize_source: Callable[[], Awaitable[None]] | None = None,
    source_filename: str | None = None,
) -> tuple[dict, bool]:
    """Return (original result, replayed). The caller supplies a scoped canonical path.

    ``preflight`` checks the assembled lab with other hosts. It runs after the
    replay and existence checks, so a retry never repeats it, and before
    anything is committed. A clone authorizes its source under the namespace
    lock before reading it, after checking for a bound replay.
    """
    key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None

    async def store() -> tuple[dict, bool]:
        await _recover_locked(db, filename)
        existing = await LabService(db).get_lab_by_filename(filename)
        if key_hash:
            result = await db.execute(select(LabBuildReceipt).where(
                LabBuildReceipt.filename == filename, LabBuildReceipt.owner == owner,
                LabBuildReceipt.key_hash == key_hash, LabBuildReceipt.lab_id.is_not(None),
            ))
            receipt = result.scalar_one_or_none()
            if receipt:
                if (
                    existing is not None and existing.id == receipt.lab_id and existing.owner == owner
                    and receipt.request_digest == request_digest
                    and await asyncio.to_thread(_disk_identity, filename) == str(existing.id)
                ):
                    return receipt.response, True
                # A granular move can free the original path while the first
                # build still exists. A retry must never produce a second lab.
                raise FileExistsError("Idempotency key conflicts with a previous build.")
        if existing is not None or _lab_file_path(filename).exists():
            raise FileExistsError("A lab already exists at this path.")

        if authorize_source is not None:
            await authorize_source()
        data, fields = await asyncio.to_thread(assemble)
        if preflight is not None:
            await preflight(data)
        lab_id = UUID(str(data["id"]))
        response = {**fields, "id": str(lab_id), "path": "/" + filename, "filename": filename, "revision": 1}
        registration = {
            key: value for key, value in data["meta"].items()
            if key in LabMetaUpdate.model_fields and value is not None
        }
        intent = LabBuildReceipt(
            id=lab_id, owner=owner, filename=filename, key_hash=key_hash,
            request_digest=request_digest, response=response, registration=registration,
        )
        db.add(intent)
        await db.commit()

        try:
            await _register(db, intent)
            await asyncio.to_thread(_publish, filename, data)
            await db.commit()
        except Exception:
            # A lost COMMIT acknowledgement can mean the registration succeeded.
            # Verify through a fresh transaction before removing anything. If the
            # database itself is down, the durable intent and file survive for recovery.
            await db.rollback()
            row = await db.execute(
                select(LabBuildReceipt).where(LabBuildReceipt.id == lab_id)
                .execution_options(populate_existing=True)
            )
            saved = row.scalar_one()
            if saved.lab_id is None:
                if await asyncio.to_thread(_disk_identity, filename) == str(lab_id):
                    path = _lab_file_path(filename)
                    path.unlink()
                    _sync_path(path.parent)
                await db.delete(saved)
                await db.commit()
                raise
        _recompute_mac_registry(filename, data)
        return response, False

    source_paths = (source_filename,) if source_filename is not None else ()
    async with lab_membership_lock(filename, *source_paths, ipam=True):
        value, cancelled = await wait_for_mutation(asyncio.create_task(store()))
        if cancelled:
            raise asyncio.CancelledError
        return value
