# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Guided tasks for a lab: authored steps, check my work and hints (#564).

A lab's ``tasks`` list holds the exercises an author wrote: each task has
steps, and a step may carry *checks*. A check types one read-only command on
one node and tests the (redacted) device output against patterns. Hints are
authored text served on request.

Boundaries this module keeps:

* **Status comes from device output only.** A step's status (``done``,
  ``not_done``, ``error``) is written by :meth:`TaskChecker.check` and nowhere
  else. No route, tool or model reply carries a status in.
* **Checks run on the read-only path.** A command is classified against the
  node's console profile when the tasks are saved and again on every run (the
  lab file may have been edited by hand); only the ``read_only`` class runs.
* **Patterns are time-bounded.** A pattern is vetted when saved (it compiles
  and does not nest repetitions) and is evaluated in a short-lived child
  process whose timer interrupts a pattern after 50 ms, so a catastrophic
  pattern can never hold the server.
* **Progress is private.** One 0600 file per user and lab, written
  atomically; it is keyed by the lab's id, so a lab replaced at the same path
  starts again.
* **Audit rows carry ids and counts**, never output text.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import time
import weakref
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError

from app.config import get_settings
from app.schemas.user import UserRead
from app.services import audit_service, console_profiles
from app.services.console_recording import ASSISTANT_FOLDER, lab_recordings_sidecar
from app.services.lab_console_commands import ConsoleCommandError, get_console_command_service
from app.services.lab_service import LabService, locked_lab_async
from app.services.snippet_definitions import SnippetDefinitionError, _compile_pattern

logger = logging.getLogger(__name__)

TASKS_FIELD = "tasks"
MAX_TASKS = 50
MAX_STEPS = 20
MAX_CHECKS = 8
MAX_EXPECT = 8
MAX_ID = 2**31 - 1
MAX_PATTERN_CHARS = 300
MAX_COMMAND_CHARS = 200
EVIDENCE_CHARS = 600
#: Output handed to a pattern: the last 64 KiB.
MAX_EVAL_CHARS = 64 * 1024
#: One pattern's budget inside the child, and the parent's backstop for the child as a whole.
PATTERN_TIMEOUT_SECONDS = 0.05
EVAL_BACKSTOP_SECONDS = 5.0
HINT_LEVELS = ("nudge", "command", "solution")

DONE = "done"
NOT_DONE = "not_done"
ERROR = "error"

#: Reasons a check could not run, as the panel and the model see them.
ERROR_REASONS = (
    "node_not_running", "no_profile", "console_disabled", "command_not_read_only", "busy", "timeout",
    "login_required", "nested_session", "console_unavailable", "output_truncated",
)
_RUN_ERRORS = {
    "node_stopped": "node_not_running",
    "console_unreachable": "node_not_running",
    "node_missing": "node_not_running",
    "no_profile": "no_profile",
    "console_unsupported": "no_profile",
    "feature_disabled": "console_disabled",
    "html5_disabled": "console_disabled",
    "run_in_progress": "busy",
    "console_in_use": "busy",
    "user_typing": "busy",
    "user_busy": "busy",
    "console_not_idle": "busy",
    "console_needs_answer": "busy",
    "unexpected_paging": "busy",
    "login_required": "login_required",
    "login_failed": "login_required",
    "privilege_required": "login_required",
    "nested_session": "nested_session",
    "wrong_device": "nested_session",
    "command_not_allowed": "command_not_read_only",
    "command_timeout": "timeout",
    "step_timeout": "timeout",
    "run_timeout": "timeout",
    "timeout": "timeout",
}

_STATUS = {
    "invalid_tasks": 422, "unknown_node": 422, "bad_pattern": 422, "too_many": 422, "command_not_read_only": 422,
    "no_profile": 422, "stale": 412, "lab_replaced": 409, "forbidden": 403, "not_found": 404, "no_such_step": 404,
    "no_checks": 409, "no_hint": 404, "confirm_required": 409, "console_disabled": 403, "assistant_disabled": 404,
    "unreadable": 422, "invalid_request": 422,
}


class TaskError(Exception):
    """Tasks or a task request were refused: a stable ``reason``, a readable ``message`` and the field ``path``."""

    def __init__(self, reason: str, message: str | None = None, *, path: str | None = None,
                 status: int | None = None, **extra: Any) -> None:
        self.reason = reason
        self.message = message or reason.replace("_", " ")
        self.path = path
        self.status = status or _STATUS.get(reason, 422)
        self.extra = extra
        super().__init__(self.message)


# ---------------------------------------------------------------------------
# Shape
# ---------------------------------------------------------------------------


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _plain(value: str | None) -> str | None:
    """Text is data, never markup: no control characters other than line breaks and tabs."""
    if value is not None and _CONTROL.search(value):
        raise ValueError("text cannot contain control characters")
    return value


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Expect(_Strict):
    pattern: str = Field(min_length=1, max_length=MAX_PATTERN_CHARS)
    present: StrictBool = True


class _Check(_Strict):
    node_id: StrictInt = Field(ge=1, le=MAX_ID)
    command: str = Field(min_length=1, max_length=MAX_COMMAND_CHARS)
    expect: list[_Expect] = Field(min_length=1, max_length=MAX_EXPECT)
    match: Literal["all", "any"] = "all"


class _Hints(_Strict):
    nudge: str | None = Field(default=None, max_length=1000)
    command: str | None = Field(default=None, max_length=1000)
    solution: str | None = Field(default=None, max_length=4000)


class _Step(_Strict):
    id: StrictInt = Field(ge=1, le=MAX_ID)
    text: str = Field(min_length=1, max_length=1000)
    checks: list[_Check] = Field(default_factory=list, max_length=MAX_CHECKS)
    hints: _Hints = Field(default_factory=_Hints)


class _Task(_Strict):
    id: StrictInt = Field(ge=1, le=MAX_ID)
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=4000)
    steps: list[_Step] = Field(min_length=1, max_length=MAX_STEPS)


def _path(loc: tuple) -> str:
    out = ""
    for part in loc:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out


def _dump(task: _Task) -> dict:
    record = task.model_dump(exclude_none=True)
    for step in record["steps"]:
        step["hints"] = {key: value for key, value in step["hints"].items() if value}
    return record


def _shape(item: Any, index: int) -> dict:
    try:
        task = _Task.model_validate(item)
    except ValidationError as exc:
        first = exc.errors()[0]
        raise TaskError(
            "invalid_tasks", f"tasks[{index}]: {first['msg']}", path=f"tasks[{index}]" + (
                "." + _path(first["loc"]) if first["loc"] else ""
            ),
        ) from None
    for text, where in ((task.title, "title"), (task.body, "body")):
        try:
            _plain(text)
        except ValueError as exc:
            raise TaskError("invalid_tasks", f"tasks[{index}].{where}: {exc}", path=f"tasks[{index}].{where}") from None
    record = _dump(task)
    for position, step in enumerate(record["steps"]):
        texts = [step["text"], *step["hints"].values()]
        try:
            for text in texts:
                _plain(text)
        except ValueError as exc:
            raise TaskError(
                "invalid_tasks", f"tasks[{index}].steps[{position}]: {exc}", path=f"tasks[{index}].steps[{position}]",
            ) from None
    return record


# ---------------------------------------------------------------------------
# Commands and patterns
# ---------------------------------------------------------------------------


def classify_check_command(node: Any, command: str) -> tuple[str, Any]:
    """``(normalized command, profile)`` for a check command that may run, or the refusal.

    Raises :class:`TaskError` with ``no_profile`` when no console profile covers the node, and with
    ``command_not_read_only`` when the command is not exactly of the read-only class, is not one plain line,
    or contains a character the profile's configuration rules forbid. The diagnostic class (ping, traceroute)
    is not read-only and never runs as a check.
    """
    profile = console_profiles.profile_for_node(node) if isinstance(node, dict) else None
    if profile is None:
        raise TaskError("no_profile", "No console profile covers this node, so a check cannot run a command on it.")
    try:
        text = console_profiles.normalize_command(command)
        kind = console_profiles.classify_command(profile, text)
    except ValueError as exc:
        raise TaskError("command_not_read_only", str(exc)) from None
    if kind != console_profiles.READ_ONLY:
        raise TaskError(
            "command_not_read_only", f"A check may only run read-only commands; this one is classed {kind}.",
        )
    forbidden = profile.config.forbidden_chars if profile.config is not None else None
    if forbidden is not None and re.search(forbidden, text):
        raise TaskError("command_not_read_only", "The command contains a character this console does not accept.")
    return text, profile


def _vet_pattern(pattern: str) -> None:
    try:
        _compile_pattern(pattern, "pattern")
    except SnippetDefinitionError as exc:
        raise TaskError("bad_pattern", str(exc)) from None


def _vet_check(check: dict, nodes: dict, here: str) -> None:
    """One shaped check against the lab: its node exists, its command is read-only there, its patterns are safe.
    Normalizes the command in place."""
    node = nodes.get(str(check["node_id"]))
    if not isinstance(node, dict):
        raise TaskError("unknown_node", f"The lab has no node {check['node_id']}.", path=f"{here}.node_id")
    try:
        check["command"], _profile = classify_check_command(node, check["command"])
    except TaskError as exc:
        raise TaskError(exc.reason, exc.message, path=f"{here}.command") from None
    for k, expect in enumerate(check["expect"]):
        try:
            _vet_pattern(expect["pattern"])
        except TaskError as exc:
            raise TaskError(exc.reason, exc.message, path=f"{here}.expect[{k}].pattern") from None


def validate_checks(data: Any, lab_data: dict, *, max_checks: int = MAX_CHECKS, path: str = "checks") -> list[dict]:
    """The normalized checks for ``data`` (a list of 1..``max_checks`` checks), checked against ``lab_data`` exactly
    as a task step's checks are, or :class:`TaskError`. A practice fault's checks (#564) use it too."""
    if not isinstance(data, list) or not data:
        raise TaskError("invalid_tasks", f"{path} must be a list of 1 to {max_checks} checks.", path=path)
    if len(data) > max_checks:
        raise TaskError("too_many", f"At most {max_checks} checks.", path=path)
    checks: list[dict] = []
    for index, item in enumerate(data):
        here = f"{path}[{index}]"
        try:
            checks.append(_Check.model_validate(item).model_dump())
        except ValidationError as exc:
            first = exc.errors()[0]
            raise TaskError(
                "invalid_tasks", f"{here}: {first['msg']}", path=here + ("." + _path(first["loc"]) if first["loc"] else ""),
            ) from None
    nodes = lab_data.get("nodes") or {}
    for index, check in enumerate(checks):
        _vet_check(check, nodes, f"{path}[{index}]")
    return checks


def validate_tasks(data: Any, lab_data: dict) -> list[dict]:
    """The normalized tasks for ``data``, checked against ``lab_data``, or :class:`TaskError`.

    Reasons: ``too_many``, ``invalid_tasks`` (shape, duplicate ids), ``unknown_node``, ``bad_pattern``,
    ``no_profile`` and ``command_not_read_only``. ``path`` names the field.
    """
    if not isinstance(data, list):
        raise TaskError("invalid_tasks", "tasks must be a list.", path="tasks")
    if len(data) > MAX_TASKS:
        raise TaskError("too_many", f"A lab holds at most {MAX_TASKS} tasks.", path="tasks")
    tasks = [_shape(item, index) for index, item in enumerate(data)]
    nodes = lab_data.get("nodes") or {}
    seen: set[int] = set()
    for index, task in enumerate(tasks):
        if task["id"] in seen:
            raise TaskError("invalid_tasks", f"Task id {task['id']} is used twice.", path=f"tasks[{index}].id")
        seen.add(task["id"])
        steps: set[int] = set()
        for position, step in enumerate(task["steps"]):
            where = f"tasks[{index}].steps[{position}]"
            if step["id"] in steps:
                raise TaskError("invalid_tasks", f"Step id {step['id']} is used twice in the task.", path=f"{where}.id")
            steps.add(step["id"])
            for number, check in enumerate(step["checks"]):
                _vet_check(check, nodes, f"{where}.checks[{number}]")
    return tasks


def split_tasks(lab_data: dict) -> tuple[list[dict], list]:
    """``(tasks with the task shape, every other entry)`` of the lab's ``tasks``.

    The other entries (an imported or older free-form format) are never listed or checked, and a save keeps
    them exactly as they are, like the canvas notes keep records they do not own.
    """
    stored = lab_data.get(TASKS_FIELD)
    found: list[dict] = []
    foreign: list = []
    for index, item in enumerate(stored if isinstance(stored, list) else []):
        try:
            found.append(_shape(item, index))
        except TaskError:
            foreign.append(item)
    return found, foreign


def checks_hash(step: dict) -> str:
    """A fingerprint of a step's checks: a stored verdict only holds for the checks it was reached with."""
    canonical = json.dumps(step.get("checks") or [], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


def current_progress(tasks: list[dict], progress: dict) -> dict:
    """``progress`` with every verdict of a step whose checks changed since it was reached dropped.

    Such a step reads as not checked (no status, reason or evidence); the hints used are kept.
    """
    out = {"lab_id": progress.get("lab_id"), "tasks": {}}
    current = {(str(task["id"]), str(step["id"])): checks_hash(step) for task in tasks for step in task["steps"]}
    for task_key, steps in (progress.get("tasks") or {}).items():
        for step_key, entry in steps.items():
            if "status" in entry and entry.get("checks_hash") != current.get((task_key, step_key)):
                entry = {"hints": entry.get("hints", [])}
            out["tasks"].setdefault(task_key, {})[step_key] = {k: v for k, v in entry.items() if k != "checks_hash"}
    return out


def read_tasks(lab_data: dict) -> list[dict]:
    """The lab's tasks that have the task shape."""
    return split_tasks(lab_data)[0]


def unsupported_count(lab_data: dict) -> int:
    """How many ``tasks`` entries are in another format (a ``tasks`` value that is not a list counts as one)."""
    stored = lab_data.get(TASKS_FIELD)
    if stored is None or isinstance(stored, list):
        return len(split_tasks(lab_data)[1])
    return 1


def find_step(tasks: list[dict], task_id: int, step_id: int) -> tuple[dict, dict]:
    for task in tasks:
        if task["id"] == task_id:
            for step in task["steps"]:
                if step["id"] == step_id:
                    return task, step
    raise TaskError("no_such_step", "That task step does not exist.")


def public_tasks(tasks: list[dict], *, include_hints: bool = False) -> list[dict]:
    """``tasks`` as a student reads them: hints removed, with ``hints_available`` per step, and each check
    reduced to its node, command and match rule (its patterns could give the answer away).
    ``include_hints`` is the editor's view: hints and the full checks."""
    out = json.loads(json.dumps(tasks))
    for task in out:
        for step in task["steps"]:
            if not include_hints:
                for check in step["checks"]:
                    check.pop("expect", None)
            hints = step.pop("hints", {}) or {}
            step["hints_available"] = {level: bool(hints.get(level)) for level in HINT_LEVELS}
            if include_hints:
                step["hints"] = hints
    return out


def can_write_tasks(user: UserRead, lab_data: dict) -> bool:
    """Only the admin and editor roles author tasks and read their hints and patterns.

    A lab's owner is no reason: someone who clones a lab owns the copy, and must not read its answers.
    """
    return getattr(user, "role", None) in ("admin", "editor")


async def load_lab(scoped: str) -> tuple[Path, dict]:
    """``(lab file, lab data)`` for a lab path that was already scoped to the account, or :class:`TaskError`."""
    from app.routers.labs import _recording_lab_file

    try:
        lab_file = _recording_lab_file(scoped)
        return lab_file, await asyncio.to_thread(LabService.read_lab_json_static, scoped)
    except PermissionError:
        raise TaskError("forbidden", "Access denied.") from None
    except FileNotFoundError:
        raise TaskError("not_found", "Lab does not exist.") from None
    except (OSError, ValueError):
        raise TaskError("unreadable", "The lab could not be read.") from None


def lab_identity(lab_file: Path, data: dict) -> str:
    """The key progress and recordings use for a lab: its id, or its file name when it has none."""
    return str(data.get("id") or Path(lab_file).name)


def _revision(data: dict) -> int:
    meta = data.get("meta")
    try:
        return int((meta or {}).get("revision") or 0) if isinstance(meta, dict) else 0
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# Saving (the PUT route and an approved ``tasks`` plan share this)
# ---------------------------------------------------------------------------


async def save_tasks(scoped: str, data: Any, *, revision: int, lab_id: str | None = None) -> dict:
    """Replace the lab's tasks with ``data`` under the lab's lock, at ``revision``.

    Returns ``{"tasks": n, "steps": n, "revision": new, "revision_before": revision, "lab_id": id}``.
    Raises :class:`TaskError`: ``stale`` (412, with the current ``revision``) when the lab moved on,
    ``lab_replaced`` when ``lab_id`` is given and no longer the lab's, or a validation reason.
    """
    try:
        async with locked_lab_async(scoped) as lab:
            current = _revision(lab.data)
            if lab_id is not None and str(lab.data.get("id") or "") != lab_id:
                raise TaskError("lab_replaced", "The lab at this path was replaced.")
            if current != revision:
                raise TaskError(
                    "stale", "The lab changed since you loaded it; reload and try again.", revision=current,
                )
            if lab.data.get(TASKS_FIELD) is not None and not isinstance(lab.data[TASKS_FIELD], list):
                raise TaskError("tasks_unsupported", "This lab keeps its tasks in a format that cannot be edited.", status=409)
            tasks = validate_tasks(data, lab.data)
            # Entries in another format stay exactly as they are, after the tasks written here.
            lab.data[TASKS_FIELD] = [*tasks, *split_tasks(lab.data)[1]]
            written = lab.save()
            identity = str(lab.data.get("id") or "")
            result = {
                "tasks": len(tasks), "steps": sum(len(task["steps"]) for task in tasks),
                "revision": written, "revision_before": revision, "lab_id": identity,
            }
    except FileNotFoundError:
        raise TaskError("not_found", "Lab does not exist.") from None
    except (OSError, ValueError):
        raise TaskError("unreadable", "The lab could not be read.") from None
    from app.services.ws_hub import ws_hub

    await ws_hub.publish(scoped, "topology_updated", {"revision": result["revision"]})
    return result


async def audit_saved(actor: str, scoped: str, result: dict, *, via: str) -> None:
    """``lab.tasks_saved``: ids and counts only."""
    try:
        await audit_service.record(
            "lab.tasks_saved", actor=actor, target_type="lab", target_id="/" + scoped, lab_path="/" + scoped,
            detail={key: result[key] for key in ("lab_id", "tasks", "steps", "revision_before", "revision")} | {"via": via},
        )
    except Exception:  # noqa: BLE001 — the audit writer must never fail the save
        logger.exception("lab tasks: audit write failed")


# ---------------------------------------------------------------------------
# Progress
# ---------------------------------------------------------------------------

_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _lock_for(path: Path) -> asyncio.Lock:
    """One lock per progress file and event loop."""
    loop = asyncio.get_running_loop()
    table = _locks.setdefault(loop, {})
    return table.setdefault(str(path), asyncio.Lock())


def progress_path(lab_file: Path, username: str) -> Path:
    digest = hashlib.sha256(username.encode()).hexdigest()[:16]
    return lab_recordings_sidecar(Path(lab_file)) / ASSISTANT_FOLDER / "progress" / f"{digest}.json"


def _empty(lab_id: str) -> dict:
    return {"lab_id": lab_id, "tasks": {}}


def progress_shape(stored: Any) -> bool:
    """Whether a parsed progress file has its shape: an object with a ``lab_id`` and a ``tasks`` object. (Another
    lab's progress has the shape: it is reset, not set aside.)"""
    return isinstance(stored, dict) and isinstance(stored.get("lab_id"), str) and isinstance(stored.get("tasks"), dict)


def _load(path: Path, lab_id: str) -> dict:
    """The stored progress, or an empty record when there is none, it is unreadable, or it is another lab's."""
    try:
        with path.open(encoding="utf-8") as handle:
            stored = json.load(handle)
    except (OSError, ValueError):
        return _empty(lab_id)
    if not isinstance(stored, dict) or stored.get("lab_id") != lab_id or not isinstance(stored.get("tasks"), dict):
        return _empty(lab_id)
    return stored


def _store(path: Path, record: dict) -> None:
    """Write ``record`` atomically (temporary file, then rename), readable by the service user only."""
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = directory / f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


async def read_progress(lab_file: Path, lab_id: str, username: str) -> dict:
    path = progress_path(lab_file, username)
    async with _lock_for(path):
        return await asyncio.to_thread(_load, path, lab_id)


async def reset_progress(lab_file: Path, lab_id: str, username: str) -> dict:
    from app.services import lab_faults

    record = _empty(lab_id)
    try:
        # Where the lab is now, under its membership lock: a reset during a move follows the lab (#564).
        async with lab_faults.writable_lab_file(lab_file, lab_id) as target:
            path = progress_path(target, username)

            def work() -> None:
                lab_faults.set_aside_unreadable(path, progress_shape)
                _store(path, record)

            async with _lock_for(path):
                await asyncio.to_thread(work)
    except lab_faults.LabGone:
        logger.warning("lab tasks: the lab of %s is gone; progress was not reset", lab_file)
    return record


async def _update(lab_file: Path, lab_id: str, username: str, task_id: int | str, step_id: int, change) -> dict:
    """Apply ``change`` to one step's progress entry under the file's lock; returns the stored entry.

    Written where the lab is now, under its membership lock (a write that comes during a move follows the lab and
    never recreates the old sidecar); a progress file that cannot be read is set aside, never overwritten. When the
    lab is gone, nothing is written and the changed entry is returned all the same.
    """
    from app.services import lab_faults

    def changed(record: dict) -> dict:
        entry = record["tasks"].setdefault(str(task_id), {}).setdefault(str(step_id), {"hints": []})
        entry.setdefault("hints", [])
        change(entry)
        return entry

    try:
        async with lab_faults.writable_lab_file(lab_file, lab_id) as target:
            path = progress_path(target, username)

            def work() -> dict:
                lab_faults.set_aside_unreadable(path, progress_shape)
                record = _load(path, lab_id)
                entry = changed(record)
                _store(path, record)
                return entry

            async with _lock_for(path):
                return await asyncio.to_thread(work)
    except lab_faults.LabGone:
        logger.warning("lab tasks: the lab of %s is gone; progress was not written", lab_file)
        return changed(_empty(lab_id))


async def record_hint(lab_file: Path, lab_id: str, username: str, task_id: int, step_id: int, level: str) -> None:
    """Remember that a hint of ``level`` was served or asked for. Never touches the status."""

    def change(entry: dict) -> None:
        if level not in entry["hints"]:
            entry["hints"].append(level)

    await _update(lab_file, lab_id, username, task_id, step_id, change)


# ---------------------------------------------------------------------------
# Time-bounded pattern evaluation
# ---------------------------------------------------------------------------

_EVALUATOR = r"""
import json, re, signal, sys

class Timeout(Exception):
    pass

def alarm(*_):
    raise Timeout()

signal.signal(signal.SIGALRM, alarm)
request = json.load(sys.stdin)
out = []
for pattern in request["patterns"]:
    signal.setitimer(signal.ITIMER_REAL, request["seconds"])
    try:
        found = re.search(pattern, request["text"], re.M)
        out.append([found is not None, found.start() if found else -1])
    except Timeout:
        out.append(None)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
json.dump(out, sys.stdout)
"""


class PatternTimeout(Exception):
    """A pattern did not finish in its time."""


async def search_patterns(patterns: list[str], text: str) -> list[tuple[bool, int]]:
    """``(matched, start)`` of ``re.search(pattern, text, re.M)`` for each pattern.

    The search runs in a child process (``python -I``) whose timer interrupts one pattern after
    :data:`PATTERN_TIMEOUT_SECONDS`; the parent kills a child that outlasts :data:`EVAL_BACKSTOP_SECONDS`.
    Raises :class:`PatternTimeout` in either case, and when the child cannot run.
    """
    payload = json.dumps({"patterns": patterns, "text": text[-MAX_EVAL_CHARS:], "seconds": PATTERN_TIMEOUT_SECONDS})
    try:
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", _EVALUATOR,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        raise PatternTimeout from None
    try:
        stdout, _ = await asyncio.wait_for(child.communicate(payload.encode()), EVAL_BACKSTOP_SECONDS)
    except (asyncio.TimeoutError, TimeoutError):
        child.kill()
        await child.wait()
        raise PatternTimeout from None
    except BaseException:
        child.kill()
        await child.wait()
        raise
    try:
        results = json.loads(stdout)
    except ValueError:
        raise PatternTimeout from None
    if child.returncode != 0 or not isinstance(results, list) or len(results) != len(patterns) or None in results:
        raise PatternTimeout
    return [(bool(matched), int(start)) for matched, start in results]


# ---------------------------------------------------------------------------
# Check my work
# ---------------------------------------------------------------------------


def _excerpt(text: str, start: int | None) -> str:
    """At most :data:`EVIDENCE_CHARS` of ``text`` around ``start`` (the first match), or its end."""
    if len(text) <= EVIDENCE_CHARS:
        return text
    if start is None or start < 0:
        return text[-EVIDENCE_CHARS:]
    begin = max(0, min(start - EVIDENCE_CHARS // 4, len(text) - EVIDENCE_CHARS))
    return text[begin:begin + EVIDENCE_CHARS]


def console_allowed(settings: Any, user: UserRead) -> None:
    """Check my work types into consoles: the assistant and its console tools must both be on, and the account
    may use the built-in consoles."""
    if not getattr(settings, "LAB_ASSISTANT_ENABLED", False):
        raise TaskError("assistant_disabled", "The lab assistant is turned off on this instance.")
    if not getattr(settings, "LAB_ASSISTANT_CONSOLE_ENABLED", False) or not getattr(user, "html5", True):
        raise TaskError("console_disabled", "Console access for the assistant is turned off, so a step cannot be checked.")


class TaskChecker:
    """The only writer of a step's status."""

    def __init__(self, *, console=None) -> None:
        self._console = console

    def _service(self):
        return self._console if self._console is not None else get_console_command_service()

    async def check(
        self, *, user: UserRead, scoped: str, task_id: int | str, step_id: int, settings: Any = None,
        credential_id: str | None = None, db: Any = None,
    ) -> dict:
        """Run the step's checks as ``user`` and store and return the outcome.

        ``task_id`` is an authored task's id, or ``fault:<fault_id>`` for a practice fault's synthetic task (#564
        part 5c), which only the fault's creator, the lab's owner (read through ``db``) and administrators see.
        Returns ``{task_id, step_id, status, reason, checked_at, evidence}``. Raises :class:`TaskError` for a
        refusal before anything ran (``console_disabled``, ``no_such_step``, ``no_checks``).
        """
        console_allowed(settings or get_settings(), user)
        lab_file, lab_data = await load_lab(scoped)
        lab_id = lab_identity(lab_file, lab_data)
        step = await self._step(user, scoped, lab_file, lab_data, lab_id, task_id, step_id, db)
        checks = step["checks"]
        if not checks:
            raise TaskError("no_checks", "This step has no checks, so only its author can confirm it.")

        evidence: list[dict] = []
        failures: list[str] = []
        passed = failed = 0
        # One console run per node: the node's commands together, in order.
        runs = await self._outputs(user, credential_id, lab_file, lab_id, lab_data, checks, scoped)
        for index, check in enumerate(checks):
            outcome = runs[index]
            entry: dict[str, Any] = {"node_id": check["node_id"], "command": check["command"], "matched": [], "excerpt": ""}
            if isinstance(outcome, str):
                entry["reason"] = outcome
                failures.append(outcome)
                evidence.append(entry)
                continue
            output, profile, truncated = outcome
            try:
                text = console_profiles.redact_output(profile, output)
            except console_profiles.ConsoleProfileError:
                entry["reason"] = "console_unavailable"
                failures.append("console_unavailable")
                evidence.append(entry)
                continue
            # The tail the patterns see: match offsets index into it, so the excerpt is cut from the same text.
            # Output the patterns do not see: cut off by the console, longer than the tail, or a line withheld
            # whole because it was too long to check for secrets.
            truncated = truncated or len(text) > MAX_EVAL_CHARS or console_profiles.WITHHELD_LINE in text
            text = text[-MAX_EVAL_CHARS:]
            try:
                found = await search_patterns([item["pattern"] for item in check["expect"]], text)
            except PatternTimeout:
                entry["reason"] = "timeout"
                failures.append("timeout")
                evidence.append(entry)
                continue
            satisfied = [matched == item["present"] for (matched, _), item in zip(found, check["expect"], strict=True)]
            entry["matched"] = [matched for matched, _ in found]
            if truncated and any(not item["present"] and not matched for (matched, _), item in zip(found, check["expect"], strict=True)):
                # The part of the output that was cut off might hold what a must-not-appear pattern looks for.
                entry["reason"] = "output_truncated"
                failures.append("output_truncated")
                evidence.append(entry)
                continue
            first = next((start for matched, start in found if matched), None)
            entry["excerpt"] = _excerpt(text, first)
            evidence.append(entry)
            if all(satisfied) if check["match"] == "all" else any(satisfied):
                passed += 1
            else:
                failed += 1
        if failures:
            status, reason = ERROR, failures[0]
        elif failed:
            status, reason = NOT_DONE, None
        else:
            status, reason = DONE, None
        checked_at = int(time.time())
        await self._write(user.username, lab_file, lab_id, task_id, step_id, status, reason, checked_at, evidence, checks_hash(step))
        await self._audit(user, scoped, lab_id, task_id, step_id, status, reason, len(checks))
        return {
            "task_id": task_id, "step_id": step_id, "status": status, "reason": reason,
            "checked_at": checked_at, "evidence": evidence,
        }

    @staticmethod
    async def _step(user, scoped, lab_file, lab_data, lab_id, task_id, step_id, db) -> dict:
        """The step to check: an authored one, or the one step of a practice fault the caller may see."""
        if isinstance(task_id, str):
            from app.services import lab_faults

            match = lab_faults.TASK_ID_RE.fullmatch(task_id)
            if match is None or step_id != lab_faults.STEP_ID:
                raise TaskError("no_such_step", "That task step does not exist.")
            for task in await lab_faults.open_tasks(user, scoped, lab_file, lab_data, db, lab_id):
                if task["id"] == task_id:
                    return task["steps"][0]
            raise TaskError("no_such_step", "That task step does not exist.")
        return find_step(read_tasks(lab_data), task_id, step_id)[1]

    async def _outputs(self, user, credential_id, lab_file, lab_id, lab_data, checks, scoped) -> list:
        """For each check, ``(output text, profile, truncated)`` or the reason it could not run.

        Every command is classified again here, against the lab as it is now, before anything is typed.
        """
        nodes = lab_data.get("nodes") or {}
        results: list[Any] = [None] * len(checks)
        by_node: dict[int, list[int]] = {}
        commands: dict[int, str] = {}
        profiles: dict[int, Any] = {}
        for index, check in enumerate(checks):
            node = nodes.get(str(check["node_id"]))
            try:
                if not isinstance(node, dict):
                    raise TaskError("unknown_node")
                commands[index], profiles[index] = classify_check_command(node, check["command"])
            except TaskError as exc:
                results[index] = "node_not_running" if exc.reason == "unknown_node" else exc.reason
                continue
            by_node.setdefault(check["node_id"], []).append(index)
        for node_id, indexes in by_node.items():
            wanted = list(dict.fromkeys(commands[index] for index in indexes))
            try:
                run = await self._service().run_commands(
                    user=user, credential_id=credential_id, lab_file=lab_file, lab_id=lab_id, lab_data=lab_data,
                    node_id=node_id, commands=wanted, allowed=frozenset({console_profiles.READ_ONLY}),
                    audit=self._auditor(user, lab_data, node_id, scoped),
                )
            except ConsoleCommandError as exc:
                reason = _RUN_ERRORS.get(exc.reason, "console_unavailable")
                for index in indexes:
                    results[index] = reason
                continue
            produced = {item.command: item for item in run.outputs}
            fallback = _RUN_ERRORS.get(str(run.reason), "timeout" if run.status not in ("success", "succeeded") else None)
            for index in indexes:
                item = produced.get(commands[index])
                if item is None:
                    results[index] = fallback or "console_unavailable"
                elif item.reason is not None:
                    results[index] = _RUN_ERRORS.get(item.reason, "timeout")
                else:
                    results[index] = (item.output, profiles[index], item.truncated)
        return results

    @staticmethod
    def _auditor(user, lab_data, node_id, scoped):
        """The hook the console service calls once per run (ids, classes and counts), as the console REST route does."""

        async def record(action: str, detail: dict) -> None:
            context = audit_service.node_context(lab_data, node_id, scoped, detail=detail)
            await audit_service.record(action, actor=user.username, **context)

        return record

    @staticmethod
    async def _write(username, lab_file, lab_id, task_id, step_id, status, reason, checked_at, evidence, digest) -> None:
        def change(entry: dict) -> None:
            entry["status"] = status
            entry["checked_at"] = checked_at
            entry.pop("reason", None)
            if reason is not None:
                entry["reason"] = reason
            entry["evidence"] = evidence
            entry["checks_hash"] = digest

        await _update(lab_file, lab_id, username, task_id, step_id, change)

    @staticmethod
    async def _audit(user, scoped, lab_id, task_id, step_id, status, reason, count) -> None:
        try:
            await audit_service.record(
                "assistant.task_check", actor=user.username, target_type="lab", target_id="/" + scoped,
                lab_path="/" + scoped,
                detail={
                    "lab_id": lab_id, "task_id": task_id, "step_id": step_id, "status": status, "reason": reason,
                    "checks": count,
                },
            )
        except Exception:  # noqa: BLE001 — the audit writer must never fail a check
            logger.exception("lab tasks: check audit write failed")


_checker: TaskChecker | None = None


def get_task_checker() -> TaskChecker:
    global _checker
    if _checker is None:
        _checker = TaskChecker()
    return _checker


# ---------------------------------------------------------------------------
# Hints
# ---------------------------------------------------------------------------


async def serve_hint(
    *, user: UserRead, lab_file: Path, lab_data: dict, task_id: int, step_id: int, level: str, confirm: bool,
) -> dict:
    """The author's hint at ``level`` verbatim, recorded in the user's progress.

    Raises :class:`TaskError`: ``invalid_request`` for an unknown level, ``no_such_step``, ``confirm_required``
    for a solution without ``confirm``, and ``no_hint`` (404) when the author wrote none at that level.
    """
    if level not in HINT_LEVELS:
        raise TaskError("invalid_request", "level must be nudge, command or solution.")
    _task, step = find_step(read_tasks(lab_data), task_id, step_id)
    if level == "solution" and confirm is not True:
        raise TaskError("confirm_required", "Showing the full solution needs confirmation.")
    text = (step.get("hints") or {}).get(level)
    if not text:
        raise TaskError("no_hint", "The author wrote no hint at this level.")
    lab_id = lab_identity(lab_file, lab_data)
    await record_hint(lab_file, lab_id, user.username, task_id, step_id, level)
    return {"level": level, "text": text, "source": "author"}


LEVEL_RULES = {
    "nudge": "Give a nudge only: say what to look at, with no commands and no values.",
    "command": "Name the command family to use, without a full configuration and without values to enter.",
    "solution": "Give the full solution, as numbered steps.",
}


def model_view(tasks: list[dict], progress: dict, faults: list[dict] = ()) -> list[dict]:
    """Tasks as the model reads them: no hints, no checks, with the caller's progress per step.

    ``faults`` are practice faults' synthetic tasks (#564 part 5c): the model reads only their title and status,
    never what the fault changed, on which node, or how it is checked.
    A verdict reached with checks that have changed since reads as not checked.
    """
    progress = current_progress([*tasks, *faults], progress)
    out = []
    for task in [*tasks, *faults]:
        fault = "fault" in task
        steps = []
        for step in task["steps"]:
            entry = (progress.get("tasks") or {}).get(str(task["id"]), {}).get(str(step["id"]), {})
            shown: dict[str, Any] = {
                "id": step["id"], "text": "Find and fix the practice fault." if fault else step["text"],
                "checks": len(step["checks"]), "status": entry.get("status", "not_checked"),
            }
            if entry.get("reason"):
                shown["reason"] = entry["reason"]
            steps.append(shown)
        if fault:
            out.append({"id": task["id"], "title": task["title"], "practice_fault": True, "steps": steps})
        else:
            out.append({"id": task["id"], "title": task["title"], "body": task["body"], "steps": steps})
    return out
