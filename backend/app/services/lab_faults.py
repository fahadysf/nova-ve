# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Practice faults (#564): the server's record of a fault the assistant typed on a node.

A fault is a reviewed console configuration plan (``inject_fault``) that the
server applies only after it saved the node's configuration to a checkpoint
file on the device. Once the fault's lines were typed, the record written here
is what makes the exercise last beyond the conversation and the process:

* **Reveal** returns the lines the fault typed. They passed the console
  profile's deny rules and a best-effort filter that refuses lines that look
  like credentials (see ``lab_assistant._carries_secret``); the record is
  shown only to the fault's creator, the lab's owner and administrators.
* **Restore** asks for a ``console_restore`` plan against the stored checkpoint
  file; the user approves it like any restore.
* **The synthetic task** ``fault:<fault_id>`` lists the fault's checks in the
  tasks panel, so check my work tells when the fault is fixed.

Boundaries:

* One 0600 file per lab (``<lab sidecar>/.assistant/faults.json``), written
  atomically under a per-file lock, and only after a successful apply.
* A record is open to the account that created it, the lab's owner (from the
  database) and administrators. Anyone else is told it does not exist.
* The model never reads this store: it sees a fault only as the title of its
  synthetic task.
* Audit rows carry ids and counts, never the lines, the checks or the
  checkpoint file's name.
"""

from __future__ import annotations

import asyncio
import json
import os
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from app.schemas.user import UserRead
from app.services import audit_service
from app.services.console_recording import ASSISTANT_FOLDER, lab_recordings_sidecar

logger = logging.getLogger(__name__)

FAULTS_FILE = "faults.json"
#: Open faults one lab may hold (a new one is refused with ``too_many_faults``). Past this many records in all, the
#: oldest ended ones (restored, gone, or of a lab since replaced at the path) are dropped; an open one never is.
MAX_FAULTS = 50
MAX_FAULT_LINES = 20
MAX_FAULT_CHECKS = 4
MAX_TITLE_CHARS = 120

ACTIVE = "active"
REVEALED = "revealed"
RESTORED = "restored"
GONE = "gone"
STATES = (ACTIVE, REVEALED, RESTORED, GONE)
#: States in which the fault is still on the device, as far as the server knows.
OPEN_STATES = (ACTIVE, REVEALED)

TASK_PREFIX = "fault:"
TASK_ID_RE = re.compile(r"^fault:([0-9a-f]{32})$")
FAULT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
#: The one step of a fault's synthetic task.
STEP_ID = 1


class FaultError(Exception):
    """A fault request refused: a stable ``reason``, a readable ``message`` and the HTTP ``status``."""

    def __init__(self, status: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


def faults_path(lab_file: Path) -> Path:
    return lab_recordings_sidecar(Path(lab_file)) / ASSISTANT_FOLDER / FAULTS_FILE


class StoreUnreadable(Exception):
    """The fault store exists but cannot be read: callers that hide what faults change fail closed."""


def _load_strict(path: Path) -> list[dict]:
    """Like :func:`_load`, but an existing store that cannot be read raises :class:`StoreUnreadable`."""
    try:
        with path.open(encoding="utf-8") as handle:
            stored = json.load(handle)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise StoreUnreadable(str(exc)) from None
    if not isinstance(stored, dict) or not isinstance(stored.get("faults"), list):
        raise StoreUnreadable("not a fault store")
    return _read(path)[0]


def _hidden_nodes(path: Path, lab_id: str) -> set[int] | None:
    """The nodes of the lab ``lab_id`` that carry an active practice fault, and those named by any record set aside
    (it may be one); ``None`` when a set-aside record names no node that can be read, so any node may carry one.
    Raises :class:`StoreUnreadable` when the store exists but cannot be read. Also ``None`` while a store set aside
    as unreadable (``faults.json.unreadable-*``) lies beside it: its records may be active faults on any node, until
    an administrator removes that file or merges what it holds back into the store."""
    _load_strict(path)
    if path.parent.is_dir() and any(path.parent.glob(f"{path.name}.unreadable-*")):
        return None
    good, bad = _read(path)
    nodes = {int(record["node_id"]) for record in good if record.get("state") == ACTIVE and record.get("lab_id") == lab_id}
    for entry in bad:
        if isinstance(entry, dict) and isinstance(entry.get("lab_id"), str) and entry["lab_id"] != lab_id:
            continue  # another lab's: not this one's nodes
        node_id = entry.get("node_id") if isinstance(entry, dict) else None
        if isinstance(node_id, bool) or not (isinstance(node_id, int) or (isinstance(node_id, str) and node_id.isdigit())):
            return None
        nodes.add(int(node_id))
    return nodes


async def hidden_nodes(lab_file: Path, lab_id: str) -> set[int] | None:
    """See :func:`_hidden_nodes`; read under the store's lock."""
    path = faults_path(lab_file)
    async with _lock(path):
        return await asyncio.to_thread(_hidden_nodes, path, lab_id)


def _identity_of(path: Path) -> str | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return str(data.get("id") or "") if isinstance(data, dict) else None


def _scan_for(lab_id: str) -> Path | None:
    """Wherever the lab ``lab_id`` is under the labs folder now (it was moved or renamed), or ``None``."""
    from app.config import get_settings
    from app.services.console_recording import RECORDINGS_FOLDER

    labs_dir = Path(get_settings().LABS_DIR).resolve()
    if not lab_id or not labs_dir.is_dir():
        return None
    for path in labs_dir.rglob("*.json"):
        relative = path.relative_to(labs_dir).parts[:-1]
        if any(part.startswith(".") or part == RECORDINGS_FOLDER for part in relative) or path.name.endswith(".bak.json"):
            continue
        if _identity_of(path) == lab_id:
            return path
    return None


def resolve_lab_file(lab_file: Path, lab_id: str) -> Path | None:
    """The lab file of lab ``lab_id`` now, beside which its stores are written: ``lab_file`` while it is still that
    lab (a lab without an id is known by its file name), else wherever the lab was moved to; ``None`` when it is
    nowhere (deleted, or replaced at its path by another lab: nothing is then written for it, and its records,
    which stay beside the path, read as gone). Reads lab files: call it off the event loop."""
    lab_file = Path(lab_file)
    if lab_file.is_file():
        identity = _identity_of(lab_file)
        if identity == lab_id or (not identity and lab_file.name == lab_id):
            return lab_file
    return _scan_for(lab_id)


def lab_file_for(scoped: str, lab_id: str) -> Path | None:
    """The lab file of the lab ``lab_id``: at ``scoped`` when it is still there, else wherever it was moved or
    renamed to under the labs folder; ``None`` when it is nowhere. Reads lab files: call it off the event loop."""
    from app.routers.labs import _recording_lab_file

    try:
        here = _recording_lab_file(scoped)
    except (PermissionError, ValueError, OSError):
        here = None
    if here is not None and here.is_file() and _identity_of(here) == lab_id:
        return here
    return _scan_for(lab_id)


#: How long a store write waits for a busy lab's lock before it gives up (each attempt waits the lock's own 5 s).
LOCK_DEADLINE_SECONDS = 60.0


class LabGone(Exception):
    """The lab a store belongs to is nowhere any more (deleted): nothing is written for it."""


@asynccontextmanager
async def writable_lab_file(lab_file: Path, lab_id: str):
    """The lab file to write a store of lab ``lab_id`` next to, held under the lab's membership lock.

    A move or a delete holds the same lock, so none runs between the check and the write: a write that comes late
    follows the lab to where it was moved, and never creates the sidecar of a lab file that no longer exists.
    Raises :class:`LabGone` when the lab is nowhere.
    """
    from contextlib import AsyncExitStack

    from app.config import get_settings
    from app.services.lab_lock import LabLockTimeout
    from app.services.lab_service import lab_membership_lock

    labs_dir = Path(get_settings().LABS_DIR).resolve()
    deadline = time.monotonic() + LOCK_DEADLINE_SECONDS
    while True:
        target = await asyncio.to_thread(resolve_lab_file, lab_file, lab_id)
        if target is None:
            raise LabGone(str(lab_file))
        async with AsyncExitStack() as stack:
            try:
                await stack.enter_async_context(lab_membership_lock(str(target.relative_to(labs_dir))))
            except LabLockTimeout as exc:
                # The lab is busy (a long save, a lifecycle operation): wait longer, never drop the write early.
                if time.monotonic() >= deadline:
                    waited = LOCK_DEADLINE_SECONDS + (time.monotonic() - deadline)
                    raise LabLockTimeout(
                        f"The lab stayed busy for {waited:.0f}s; nothing was saved. Retry in a moment."
                    ) from exc
                continue
            # Moved again while the lock was awaited: look again.
            if await asyncio.to_thread(resolve_lab_file, target, lab_id) == target:
                yield target
                return
        if time.monotonic() >= deadline:
            raise LabGone(str(lab_file))
        lab_file = target


def fault_store_shape(stored: Any) -> bool:
    """Whether a parsed fault store has its shape: an object whose ``faults`` (and ``quarantined``, if any) are lists."""
    return (
        isinstance(stored, dict) and isinstance(stored.get("faults"), list)
        and isinstance(stored.get("quarantined", []), list)
    )


def set_aside_unreadable(path: Path, shape=fault_store_shape) -> None:
    """Rename a store that exists but does not parse, or parses to something without the store's ``shape``, to
    ``<name>.unreadable-<time>`` (and log it), so the write that follows starts afresh and never overwrites it.
    Raises the ``OSError`` of a store that cannot be opened or read: the write is refused rather than risk
    replacing a good store."""
    try:
        with path.open(encoding="utf-8") as handle:
            stored = json.load(handle)
        if shape(stored):
            return
    except FileNotFoundError:
        return
    except ValueError:
        pass  # not JSON (or not text): set aside below
    # Any other OSError (out of file handles, permissions, I/O) propagates: the store may be fine, so it is neither
    # set aside nor written.
    aside = path.with_name(f"{path.name}.unreadable-{time.time_ns()}")
    os.replace(path, aside)
    logger.warning("assistant store %s could not be read: kept as %s, a new one is started", path, aside.name)


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _valid(record: Any) -> bool:
    """Whether ``record`` has every field of a fault record, of the right type (a record edited by hand, or
    damaged, is never used: routes would trip over it)."""
    from app.services.console_profiles import SNAPSHOT_NAME_RE

    if not isinstance(record, dict):
        return False
    checks = (
        isinstance(record.get("fault_id"), str) and FAULT_ID_RE.fullmatch(record["fault_id"]) is not None,
        isinstance(record.get("lab_id"), str),
        isinstance(record.get("node_id"), int) and not isinstance(record.get("node_id"), bool),
        isinstance(record.get("node_name"), str),
        isinstance(record.get("node_identity"), list),
        isinstance(record.get("title"), str),
        isinstance(record.get("lines"), list) and all(isinstance(line, str) for line in record["lines"]),
        isinstance(record.get("checks"), list) and all(isinstance(check, dict) for check in record["checks"]),
        isinstance(record.get("checkpoint"), str) and SNAPSHOT_NAME_RE.fullmatch(record["checkpoint"]) is not None,
        _number(record.get("snapshot_taken_at")),
        record.get("snapshot_host") is None or isinstance(record.get("snapshot_host"), str),
        isinstance(record.get("profile_id"), str),
        isinstance(record.get("created_by"), str),
        _number(record.get("created_at")),
        isinstance(record.get("plan_id"), str),
        record.get("revealed_at") is None or _number(record.get("revealed_at")),
        record.get("restored_at") is None or _number(record.get("restored_at")),
        record.get("state") in STATES,
        isinstance(record.get("partial", False), bool),
        record.get("sent_lines") is None or (
            isinstance(record.get("sent_lines"), list)
            and all(isinstance(index, int) and not isinstance(index, bool) for index in record["sent_lines"])
        ),
    )
    return all(checks)


def _read(path: Path) -> tuple[list[dict], list]:
    """``(records, set aside)``: the records with every field right, and every other entry, kept (never used) under
    ``quarantined`` so nothing is lost. A missing or unreadable store reads as empty."""
    try:
        with path.open(encoding="utf-8") as handle:
            stored = json.load(handle)
    except (OSError, ValueError):
        return [], []
    if not isinstance(stored, dict):
        return [], []
    good: list[dict] = []
    bad: list = list(stored.get("quarantined") or []) if isinstance(stored.get("quarantined"), list) else []
    fresh = 0
    for record in stored.get("faults") if isinstance(stored.get("faults"), list) else []:
        if _valid(record):
            good.append(record)
        else:
            bad.append(record)
            fresh += 1
    if fresh:
        logger.warning("practice faults: %d malformed record(s) in %s set aside", fresh, path)
    return good, bad


def _load(path: Path) -> list[dict]:
    """The stored records, or none when the file is missing or unreadable. Malformed entries are set aside."""
    return _read(path)[0]


def _store(path: Path, records: list[dict], quarantined: list | None = None) -> None:
    from app.services.lab_tasks import _store as store_private

    body: dict[str, Any] = {"faults": records}
    if quarantined:
        body["quarantined"] = quarantined
    store_private(path, body)


def _lock(path: Path) -> asyncio.Lock:
    from app.services.lab_tasks import _lock_for

    return _lock_for(path)


async def read_records(lab_file: Path, *, strict: bool = False) -> list[dict]:
    """The lab's records. ``strict``: an existing store that cannot be read raises :class:`StoreUnreadable`."""
    path = faults_path(lab_file)
    async with _lock(path):
        return await asyncio.to_thread(_load_strict if strict else _load, path)


def _ended(record: dict, lab_id: str) -> bool:
    return record.get("state") in (RESTORED, GONE) or record.get("lab_id") != lab_id


def _trim(records: list[dict], lab_id: str) -> list[dict]:
    """Drop the oldest ended records past :data:`MAX_FAULTS`. Open faults of the lab are never dropped: their
    record is the only way to reveal or restore them."""
    while len(records) > MAX_FAULTS:
        ended = [record for record in records if _ended(record, lab_id)]
        if not ended:
            break
        records.remove(min(ended, key=lambda record: float(record.get("created_at") or 0)))
    return records


async def open_count(lab_file: Path, lab_id: str) -> int:
    """How many faults of the lab ``lab_id`` are still open (active or revealed)."""
    return sum(1 for record in await read_records(lab_file) if not _ended(record, lab_id))


async def add_record(lab_file: Path, record: dict) -> None:
    """Store a new record (after its fault was typed). Never refused for its count: the fault is already on the
    device. Written where the lab is now (see :func:`writable_lab_file`); raises :class:`LabGone` when it is gone.
    A store that cannot be read is set aside first, never overwritten."""
    async with writable_lab_file(lab_file, str(record.get("lab_id"))) as target:
        path = faults_path(target)

        def work() -> None:
            set_aside_unreadable(path)
            records, bad = _read(path)
            records.append(record)
            _store(path, _trim(records, str(record.get("lab_id"))), bad)

        async with _lock(path):
            await asyncio.to_thread(work)


async def update_record(lab_file: Path, fault_id: str, change, *, lab_id: str | None = None) -> dict | None:
    """Apply ``change(record)`` to one record under the file's lock; returns the stored record, or ``None`` (no
    such record, or its lab is gone). Written where the lab is now (see :func:`writable_lab_file`)."""
    if lab_id is None:
        lab_id = next((str(record.get("lab_id")) for record in await read_records(lab_file)
                       if record["fault_id"] == fault_id), None)
        if lab_id is None:
            return None
    try:
        async with writable_lab_file(lab_file, lab_id) as target:
            path = faults_path(target)

            def work() -> dict | None:
                set_aside_unreadable(path)
                records, bad = _read(path)
                for record in records:
                    if record["fault_id"] == fault_id:
                        change(record)
                        _store(path, records, bad)
                        return dict(record)
                return None

            async with _lock(path):
                return await asyncio.to_thread(work)
    except LabGone:
        logger.warning("practice faults: the lab of fault %s is gone; the record was not updated", fault_id)
        return None


def new_record(
    *, lab_id: str, node_id: int, node_name: str, node_identity: list, title: str, lines: list[str], checks: list[dict],
    checkpoint: str, snapshot_taken_at: float, snapshot_host: str | None, profile_id: str, created_by: str,
    plan_id: str,
) -> dict:
    """A fault record. ``checkpoint`` is the device file the fault is restored from; ``snapshot_host`` the host name
    the device showed when it was saved (a restore may set it back); ``node_identity`` tells the node from a
    node that reused its id."""
    return {
        "fault_id": secrets.token_hex(16), "lab_id": lab_id, "node_id": int(node_id), "node_name": node_name,
        "node_identity": list(node_identity), "title": title, "lines": list(lines), "checks": list(checks),
        "checkpoint": checkpoint, "snapshot_taken_at": float(snapshot_taken_at), "snapshot_host": snapshot_host,
        "profile_id": profile_id, "created_by": created_by, "created_at": time.time(), "plan_id": plan_id,
        "revealed_at": None, "restored_at": None, "state": ACTIVE,
        # A run that failed after typing some of the lines: ``sent_lines`` are the indexes known to have reached
        # the device (``None``: unknown). A whole fault has ``partial: false``.
        "partial": False, "sent_lines": None,
    }


# ---------------------------------------------------------------------------
# Access and views
# ---------------------------------------------------------------------------


async def lab_owner(db: Any, scoped: str) -> str | None:
    """The lab's registered owner, or ``None`` (an unregistered lab, or a database that cannot be read)."""
    if db is None:
        return None
    from app.services.lab_service import LabService

    try:
        row = await LabService(db).get_lab_by_filename(scoped)
    except Exception:  # noqa: BLE001 — an unknown owner only narrows access to the creator and admins
        logger.exception("practice faults: the owner of %s could not be read", scoped)
        return None
    return str(row.owner) if row is not None and getattr(row, "owner", None) else None


class Access:
    """Who may see a lab's faults: the creator of each, administrators, and the lab's owner for the faults of the
    lab as it is now (``lab_id``). Someone who owns a new lab at the path of a replaced one never sees the old
    lab's faults.

    The owner is read from the database once, and only when a record is not the caller's own.
    """

    def __init__(self, user: UserRead, scoped: str, db: Any, lab_id: str) -> None:
        self.user = user
        self.scoped = scoped
        self.db = db
        self.lab_id = lab_id
        self._owner: str | None = None
        self._owner_read = False

    async def allows(self, record: dict) -> bool:
        if getattr(self.user, "role", None) == "admin" or record.get("created_by") == self.user.username:
            return True
        if record.get("lab_id") != self.lab_id:
            return False
        if not self._owner_read:
            self._owner = await lab_owner(self.db, self.scoped)
            self._owner_read = True
        return self._owner is not None and self._owner == self.user.username


def state_of(record: dict, lab_id: str, lab_data: dict) -> str:
    """The record's state as the lab is now: a fault whose lab was replaced, or whose node was removed or replaced,
    is ``gone`` (its restore could reach another device)."""
    from app.routers.labs import _node_identity

    state = record.get("state") if record.get("state") in STATES else ACTIVE
    if state in (RESTORED, GONE):
        return state
    if record.get("lab_id") != lab_id:
        return GONE
    node = (lab_data.get("nodes") or {}).get(str(record.get("node_id")))
    if not isinstance(node, dict) or list(_node_identity(node)) != list(record.get("node_identity") or []):
        return GONE
    return state


def _iso(stamp: Any) -> str | None:
    if not isinstance(stamp, (int, float)):
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(stamp)))


def public_view(record: dict, state: str) -> dict:
    """A record as the faults list shows it: no lines, no checks, no checkpoint file."""
    return {
        "fault_id": record["fault_id"], "task_id": TASK_PREFIX + record["fault_id"], "title": record.get("title"),
        "node_id": record.get("node_id"), "node_name": record.get("node_name"), "state": state,
        "lines": len(record.get("lines") or []), "checks": len(record.get("checks") or []),
        "partial": bool(record.get("partial")),
        "created_by": record.get("created_by"), "created_at": _iso(record.get("created_at")),
        "snapshot_taken_at": _iso(record.get("snapshot_taken_at")), "revealed_at": _iso(record.get("revealed_at")),
        "restored_at": _iso(record.get("restored_at")),
        # Why a fault is gone when the server knows: its node was wiped or removed through the assistant.
        "gone_reason": record.get("gone_reason") if isinstance(record.get("gone_reason"), str) else None,
        # A fault undone by the restore of an earlier checkpoint on its node.
        "restored_reason": record.get("restored_reason") if isinstance(record.get("restored_reason"), str) else None,
    }


def task_title(record: dict) -> str:
    return f"Practice fault: {record.get('title')}"


def synthetic_task(record: dict) -> dict:
    """The fault as a task of the lab: one step whose checks are the fault's (they pass once it is fixed)."""
    node = record.get("node_name") or f"node {record.get('node_id')}"
    return {
        "id": TASK_PREFIX + record["fault_id"], "title": task_title(record),
        "body": f"A practice fault was put on {node}. Find it and fix it on the device, then check your work.",
        "fault": {"fault_id": record["fault_id"], "node_id": record.get("node_id"), "node_name": node,
                  "state": record.get("state")},
        "steps": [{
            "id": STEP_ID, "text": f"Find and fix the fault on {node}.",
            "checks": json.loads(json.dumps(record.get("checks") or [])), "hints": {},
        }],
    }


async def visible(user: UserRead, scoped: str, lab_file: Path, lab_data: dict, db: Any, lab_id: str) -> list[tuple[dict, str]]:
    """``(record, state now)`` of each of the lab's faults the caller may see, oldest first."""
    access = Access(user, scoped, db, lab_id)
    out: list[tuple[dict, str]] = []
    for record in await read_records(lab_file):
        if await access.allows(record):
            out.append((record, state_of(record, lab_id, lab_data)))
    return out


async def open_tasks(user: UserRead, scoped: str, lab_file: Path, lab_data: dict, db: Any, lab_id: str) -> list[dict]:
    """The synthetic tasks of the caller's visible faults that are still on the device (active or revealed)."""
    return [
        synthetic_task({**record, "state": state})
        for record, state in await visible(user, scoped, lab_file, lab_data, db, lab_id) if state in OPEN_STATES
    ]


async def find(user: UserRead, scoped: str, lab_file: Path, db: Any, fault_id: str, lab_id: str) -> dict:
    """The caller's record ``fault_id``, or :class:`FaultError` ``not_found`` (also for a record they may not see).
    ``lab_id`` is the identity of the lab at the path now (see :class:`Access`)."""
    if not isinstance(fault_id, str) or not FAULT_ID_RE.fullmatch(fault_id):
        raise FaultError(404, "not_found", "That practice fault does not exist.")
    access = Access(user, scoped, db, lab_id)
    for record in await read_records(lab_file):
        if record["fault_id"] == fault_id and await access.allows(record):
            return record
    raise FaultError(404, "not_found", "That practice fault does not exist.")


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


async def audit(action: str, actor: str, scoped: str, detail: dict, outcome: str = "success") -> None:
    """``assistant.fault_*``: ids and counts only. Never fails the caller."""
    try:
        await audit_service.record(
            action, actor=actor, outcome=outcome, target_type="lab", target_id="/" + scoped, lab_path="/" + scoped,
            detail=detail,
        )
    except Exception:  # noqa: BLE001 — the audit writer must never fail a fault request
        logger.exception("practice faults: audit write failed")
