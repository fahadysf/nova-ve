# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Console snippet runs (#429): execution on the attached relay and run history.

A run executes a reviewed snippet definition on the caller's *already
attached* built-in Telnet console. It reuses that relay's single upstream
connection, never opens one of its own, and holds the relay's console input
for its whole duration (see ``RecordingSession.acquire_console``).

Safety rules the engine enforces, in order:

* Nothing is sent until every precondition holds: eligibility, revision,
  typed variables, the exact relay (id, actor, console role, lab, node),
  the node's runtime generation, concurrency limits and — last — a
  *recognized idle prompt*.
* The run never probes the console. The relay remembers its recent output
  and whether keystrokes followed it; a run arms only when that tail ends in
  a clean prompt of the definition, no input is pending and the output has
  been quiet for ``settle_seconds``. A half-typed command line, a pager, a
  login prompt or silence is refused with an actionable reason — sending so
  much as a newline could submit a command someone is still typing.
* Every command must end at the definition's expected prompt, validated by a
  bounded post-prompt read. Command errors, paging, login and user-EXEC
  prompts, unknown prompts, output over the limit and timeouts fail the run
  explicitly; only fully captured responses are published.
* Session settings the recipe changed are restored after a successful run,
  from the verified prompt; whatever is not restored is reported.

Run history lives in the lab's private recordings sidecar
(``.recordings/<lab file>/<lab identity>/snippets/<run id>/``), so it moves
with the lab, is keyed by lab identity and never appears in a lab listing
(the record is ``run.meta`` on purpose: lab scanners glob ``*.json``).
Records hold metadata and the rendered plan; each capture is one text file
beside them. Nothing here logs console output or rendered commands, and the
console attachment nonce is never persisted.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping

from app.config import get_settings
from app.services import audit_service, console_profiles
from app.services.console_recording import (
    ConsoleRecordingService,
    ConsoleStalled,
    ConsoleUnavailable,
    RecordingSession,
    lab_recordings_dir,
)
from app.services.lab_paths import iter_lab_json_files, read_canonical_lab
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.snippet_definitions import (
    MAX_LINE_FOR_PATTERN,
    PROMPT_MODE,
    RenderedPlan,
    RenderedStep,
    SnippetDefinition,
    SnippetRenderError,
    capture_filename,
    render_plan,
    variable_problems,
)

_logger = logging.getLogger(__name__)

SNIPPETS_SUBFOLDER = "snippets"
RUN_RECORD_NAME = "run.meta"
RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
RUN_SCHEMA = 1
MAX_ACTIVE_RUNS = 4
MAX_ACTIVE_RUNS_PER_ACTOR = 1
MAX_RUNS_LISTED = 500
CONTENT_HEAD_BYTES = 256 * 1024
RESTORE_TIMEOUT = 10.0

STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_INTERRUPTED = "interrupted"
FINISHED_STATUSES = (STATUS_SUCCEEDED, STATUS_FAILED, STATUS_CANCELLED, STATUS_INTERRUPTED)

# How far a dispatched command got. ``done`` and ``failed`` are confirmed by a
# validated prompt; ``pending`` is written durably *before* the send and
# stays until the step is confirmed; ``unknown`` means it was dispatched but
# the run ended (cancel, disconnect, restart) before anyone could confirm it.
DISPATCH_DONE = "done"
DISPATCH_FAILED = "failed"
DISPATCH_PENDING = "pending"
DISPATCH_UNKNOWN = "unknown"
DISPATCH_NOT_SENT = "not_sent"
# Failures that leave a dispatched command's outcome indeterminate: the
# console or the node went away before the command could be confirmed.
UNCONFIRMED_REASONS = frozenset({"console_disconnected", "node_stopped", "runtime_changed"})

# Image mismatch marker for discovery, preview and run history.
SCOPE_IMAGE = "image"

IDLE_MESSAGE = (
    "The console is not at an idle command prompt. Press Enter at the console, or finish the "
    "command line, so the prompt shows on its own, then run the snippet again."
)
START_MESSAGES = {
    "feature_disabled": "Console snippets are disabled on this instance.",
    "node_stopped": "Start the node before running a snippet.",
    "console_not_telnet": "This console is not a text (telnet) console.",
    "console_unavailable": "The node has no console session of that kind.",
    "no_snippets": "No snippets are available for this console.",
    "stale_revision": "The snippet definition changed. Refresh the preview, then start again.",
    "console_busy": "Another snippet is already running on this console. Wait for it to finish or cancel it.",
    "console_not_attached": "The built-in console is no longer attached. Open it, then run the snippet again.",
    "console_replaced": "The console session changed because it was reloaded or reopened. Refresh, then start again.",
    "runtime_changed": "The node was stopped or restarted. Start it, then run the snippet again.",
    "snippet_ineligible": "This snippet is unavailable for this console.",
    "console_not_idle": IDLE_MESSAGE,
    "console_unresponsive": "The console stopped accepting input during the run.",
    "login_required": "The console is at a login prompt. Sign in on the console, then run the snippet again.",
    "privilege_required": (
        "Privileged EXEC (enable) access is required. Enter enable mode on the console, then run the snippet again."
    ),
    "unexpected_paging": "The console is paging output (--More--). Press q or Space at the console, then run the snippet again.",
}


# #561 — lab event announcing that a run took or returned a console's input.
CONSOLE_LEASE_EVENT = "console_lease"
LEASE_SNIPPET = "snippet"
_lease_tasks: set[asyncio.Task] = set()


def lab_event_key(lab_file: Path) -> str | None:
    """The lab's key on the event hub (its path under ``LABS_DIR``), or ``None``."""
    labs_dir = get_settings().LABS_DIR
    for root in (labs_dir, labs_dir.resolve()):
        with suppress(ValueError):
            return lab_file.relative_to(root).as_posix()
    return None


def publish_console_lease(
    lab_file: Path, node_id: int, console: str, owner: str, active: bool, *,
    lab_id: str, lease_id: str | None = None,
) -> None:
    """Announce on the lab's event stream that console input was taken or
    returned (#561), so an open console tab can show who holds it.

    Carries the node, console role, kind of holder, state, and the lease
    id when supplied. Best-effort: scheduled on the running loop.
    """
    key = lab_event_key(lab_file)
    if key is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    from app.services.ws_hub import ws_hub

    payload = {"node_id": int(node_id), "console": console, "owner": owner, "active": bool(active)}
    if lease_id is not None:
        payload["lease_id"] = lease_id
    task = loop.create_task(ws_hub.publish(key, CONSOLE_LEASE_EVENT, payload, identity=lab_id))
    _lease_tasks.add(task)
    task.add_done_callback(_lease_tasks.discard)


class SnippetStartError(Exception):
    """A run was refused; nothing reached the console.

    ``field`` is the bare name of the offending variable, the shape the
    console runner compares against its form fields; ``fields`` maps every
    offending variable name to its reason.
    """

    def __init__(
        self, reason: str, message: str | None = None, *, code: int = 409,
        field: str | None = None, fields: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message or START_MESSAGES.get(reason, reason))
        self.reason = reason
        self.message = message or START_MESSAGES.get(reason, reason.replace("_", " "))
        self.code = code
        self.field = field
        self.fields = dict(fields) if fields else None


class RunFailure(Exception):
    """A running snippet failed with an explicit, sanitized reason."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class RunCancelled(Exception):
    """The operator cancelled the run."""


# ---------------------------------------------------------------------------
# Console text handling
# ---------------------------------------------------------------------------

_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ESC = re.compile(r"\x1b[=>@-Z\\-_]")
# A typed line wrapping at the screen edge, inside a word as often as not:
# " \b", or " \r" before the next character (#790). Joined, so that a keyword is
# whole again when the line is redacted. Left alone: erasing ("\b \b", spaces
# then "\b" or "\r") and a bare CR after less than _WRAP_MIN characters: no
# screen edge is that close, and a prompt redrawn there stays on its own line.
_WRAP_MIN = 40
_AUTOWRAP = re.compile(
    r" \x08(?!\x08| \x08)(?<![\x08 ] \x08)"
    r"| \r(?=[ -~])(?!  )(?<![\x08] \r)(?<!   \r)(?<=[^\r\n]{%d} \r)" % _WRAP_MIN
)
# Raw output _Stream keeps to recognise a wrap that two reads split.
_WRAP_CONTEXT = _WRAP_MIN + 8
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_NEWLINES = re.compile(r"\r\n|\r")
# An escape sequence cut in half by a read boundary; held back until complete.
_PARTIAL_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*|\][^\x07\x1b]*)?$")


def join_wraps(raw: str, *, clipped: bool = False) -> str:
    """``raw`` with screen-edge wraps joined and everything else as sent.

    ``clipped`` marks the end of a longer output: a wrap near the cut joins
    too, and a cut just before its CR does not make that CR end an empty line.
    """
    if not clipped:
        return _AUTOWRAP.sub("", raw)
    # The padding stands for the part cut off.
    return _AUTOWRAP.sub("", "x" * _WRAP_MIN + raw.lstrip("\r"))[_WRAP_MIN:]


def clean_console_text(raw: str) -> str:
    """Drop terminal framing; keep lines, tabs and every other character.

    ANSI CSI/OSC sequences and stray control characters disappear; CRLF and
    a lone CR become LF. A screen-edge wrap is joined. Other whitespace inside
    lines is left exactly as sent.
    """
    return _drop_framing(join_wraps(raw))


def _drop_framing(text: str) -> str:
    """:func:`clean_console_text` without joining wraps."""
    text = _CSI.sub("", text)
    text = _OSC.sub("", text)
    text = _ESC.sub("", text)
    text = _CONTROLS.sub("", text)
    return _NEWLINES.sub("\n", text)


def clean_clipped_text(raw: str) -> str:
    """The cleaned end of a longer output, without its first line.

    That line may start inside a redaction keyword (``cret 0 X``).
    """
    return _drop_framing(join_wraps(raw, clipped=True)).partition("\n")[2]


def tail_line(raw: str) -> str | None:
    """The console's last (unterminated) line, or ``None`` without output."""
    if not raw:
        return None
    return clean_console_text(raw).rsplit("\n", 1)[-1]


def line_behind_logs(text: str) -> str | None:
    """The line asynchronous log lines follow in already cleaned console
    output, when only they and blank lines follow it: the device is still at
    that line. ``None`` when no log line follows, or nothing precedes them
    (#616, the rule the prepare phase applies to a console at rest)."""
    lines = text.split("\n")
    logs = False
    while lines and (not lines[-1].strip() or console_profiles.ASYNC_LOG_RE.match(lines[-1])):
        logs = logs or bool(lines[-1].strip())
        lines.pop()
    if not logs or not lines:
        return None
    return lines[-1]


def _after_prompt_redraws(line: str, prompt: str) -> str | None:
    """Return the text after one or more copies of the exact prompt."""
    if not prompt or not line.startswith(prompt):
        return None
    offset = len(prompt)
    while offset < len(line):
        if line.startswith(prompt, offset):
            offset += len(prompt)
        elif line[offset] in " \t":
            offset += 1
        else:
            break
    return line[offset:]


def _manual_capture_response(text: str, prompt: str, command: str) -> tuple[str, bool]:
    """Discard opening framing while preserving lines within the actual response."""
    wrapped_command = r"(?:\n)?".join(re.escape(char) for char in command)
    echo = re.compile(wrapped_command + r"[ \t]*\n")
    start = 0
    echoed = False
    while start < len(text):
        end = text.find("\n", start)
        if end == -1:
            end = len(text)
        line = text[start:end].rstrip(" \t")
        redraw = _after_prompt_redraws(line, prompt)
        command_start = start + (len(line) - len(redraw) if redraw is not None else 0)
        if match := echo.match(text, command_start):
            echoed = True
            start = match.end()
            continue
        if line.strip() and (redraw is None or not command.startswith(redraw)):
            break
        start = end + 1
    return text[start:], echoed


def _without_trailing_prompt_redraws(text: str, prompt: str) -> str:
    """The returning prompt can be displayed repeatedly before it settles."""
    end = len(text)
    while end:
        line_end = end - 1 if text[end - 1] == "\n" else end
        line_start = text.rfind("\n", 0, line_end) + 1
        line = text[line_start:line_end].rstrip(" \t")
        if line.strip() and _after_prompt_redraws(line, prompt) != "":
            break
        end = line_start
    return text[:end]


def _response_behind_logs(complete: str, prompt: str) -> str:
    """``complete`` without the copies of ``prompt`` that asynchronous log
    lines followed: the command's output, then the log lines (#616). A capture
    never holds the prompt itself, but the log lines stay in the result.

    Two cosmetic cases are accepted: blank lines around the removed prompt
    collapse to the ones after it, and a final log line still unterminated at
    the acceptance (the device paused mid-line) is left to the next read."""
    end = len(complete)
    while end:
        line_end = end - 1 if complete[end - 1] == "\n" else end
        line_start = complete.rfind("\n", 0, line_end) + 1
        line = complete[line_start:line_end]
        if line.strip() and not console_profiles.ASYNC_LOG_RE.match(line):
            break
        end = line_start
    return _without_trailing_prompt_redraws(complete[:end], prompt) + complete[end:]


def _sanitize_line(line: str, limit: int = 160) -> str:
    return " ".join(clean_console_text(line).split())[:limit]


class _Stream:
    """Console output collected while a run owns the console.

    ``text`` is the normalized response since the last :meth:`mark`. Escape
    sequences split across reads are held back until they complete. One
    event wakes the reader for new output, a cancel request or a close.
    """

    def __init__(self) -> None:
        self.text = ""
        self.version = 0
        self._pending = ""
        self._raw_tail = ""
        self._event: asyncio.Event | None = None

    @property
    def event(self) -> asyncio.Event:
        if self._event is None:
            self._event = asyncio.Event()
        return self._event

    def feed(self, data: str) -> None:
        self._pending += data
        cut = _PARTIAL_ESCAPE.search(self._pending)
        end = cut.start() if cut else len(self._pending)
        if end and self._pending[end - 1] == "\r":
            # A CR may be the first half of a CRLF split across two reads.
            # Hold it back until the next chunk decides, so it never turns
            # into a line break of its own and adds a blank line.
            end -= 1
        if end:
            chunk, self._pending = self._pending[:end], self._pending[end:]
            context = self._raw_tail
            self._raw_tail = (context + chunk)[-_WRAP_CONTEXT:]
            # A screen-edge wrap may depend on, or be split by, earlier reads,
            # so it is joined here with the raw output before this chunk.
            combined, kept, done = context + chunk, [], len(context)
            for wrap in _AUTOWRAP.finditer(combined, max(len(context) - 1, 0)):
                if wrap.start() < len(context):
                    # Its padding space is in ``text`` already.
                    self.text = self.text.removesuffix(" ")
                kept.append(combined[done:wrap.start()])
                done = wrap.end()
            self.text += _drop_framing("".join(kept) + combined[done:])
        self.version += 1
        self.event.set()

    def mark(self) -> None:
        """Start a new response; earlier output is no longer needed."""
        self.text = ""

    def wake(self) -> None:
        self.event.set()

    async def _wait(self, timeout: float) -> bool:
        """``True`` when woken before ``timeout``; ``False`` on a quiet timeout."""
        event = self.event
        event.clear()
        with suppress(TimeoutError):
            await asyncio.wait_for(event.wait(), timeout)
            return True
        return False

    async def wait_change(self, version: int, timeout: float) -> bool:
        """Wait for output newer than ``version``; a quiet timeout returns ``False``."""
        if self.version != version:
            return True
        return await self._wait(timeout)

    async def pause(self, seconds: float) -> None:
        await self._wait(seconds)


# ---------------------------------------------------------------------------
# Run record persistence
# ---------------------------------------------------------------------------


def runs_root(lab_file: Path, lab_id: str) -> Path:
    """Where a lab's snippet runs live: inside its private recordings sidecar."""
    root = lab_recordings_dir(lab_file, lab_id) / SNIPPETS_SUBFOLDER
    if root.resolve() != root:
        raise ValueError("Invalid snippet storage directory.")
    return root


def _mkdir_private(path: Path) -> None:
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        with suppress(FileExistsError):
            directory.mkdir(mode=0o700)


def _write_private(directory: Path, name: str, text: str) -> None:
    """Publish one file atomically with owner-only permissions."""
    _mkdir_private(directory)
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".swp")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, directory / name)
    except BaseException:
        with suppress(OSError):
            os.unlink(temporary)
        raise


def _read_record(directory: Path) -> dict[str, Any] | None:
    path = directory / RUN_RECORD_NAME
    try:
        if path.resolve() != path or not path.is_file():
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("schema") == RUN_SCHEMA else None


def run_directories(root: Path) -> list[Path]:
    """Run directories under ``root``: plain, server-named, not redirected."""
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []
    return [
        entry
        for entry in entries
        if RUN_ID_RE.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink() and entry.resolve() == entry
    ]


def read_run_record(directory: Path) -> dict[str, Any] | None:
    """The stored record of a finished or interrupted run, or ``None``."""
    return _read_record(directory)


def _public(record: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key != "schema"}


def _now() -> str:
    return datetime.now(UTC).isoformat()


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Matcher:
    """A definition's patterns, compiled once per run."""

    prompt: re.Pattern[str]
    modes: Mapping[str, re.Pattern[str]]
    errors: tuple[re.Pattern[str], ...]
    pager: re.Pattern[str] | None

    @classmethod
    def for_definition(cls, definition: SnippetDefinition) -> _Matcher:
        return cls(
            prompt=re.compile(definition.prompt),
            modes={name: re.compile(pattern) for name, pattern in definition.modes.items()},
            errors=tuple(re.compile(pattern) for pattern in definition.errors),
            pager=re.compile(definition.pager) if definition.pager else None,
        )

    def classify(self, line: str, *, prefer_modes: bool = False) -> str | None:
        """``"prompt"``, a mode name, ``"pager"``, or ``None`` for an unknown line."""
        if len(line) > MAX_LINE_FOR_PATTERN:
            return None
        if not prefer_modes and self.prompt.fullmatch(line):
            return PROMPT_MODE
        if self.pager is not None and self.pager.fullmatch(line):
            return "pager"
        for name, pattern in self.modes.items():
            if pattern.fullmatch(line):
                return name
        return PROMPT_MODE if prefer_modes and self.prompt.fullmatch(line) else None

    def error_in(self, line: str) -> bool:
        return len(line) <= MAX_LINE_FOR_PATTERN and any(pattern.fullmatch(line) for pattern in self.errors)


#: The definition's compiled patterns under a public name (#438): a headless
#: attachment classifies console lines with exactly the matcher a run uses.
ConsoleMatcher = _Matcher


@dataclass
class _Run:
    id: str
    lab_id: str
    node_id: int
    actor: str
    definition: SnippetDefinition
    console: str
    plan: RenderedPlan
    generation: str
    session: RecordingSession
    matcher: _Matcher
    runtime: NodeRuntimeService
    audit: dict[str, Any]
    owner: object = field(default_factory=object)
    record: dict[str, Any] = field(default_factory=dict)
    stream: _Stream = field(default_factory=_Stream)
    cancel_requested: bool = False
    restoring_console: bool = False
    started: float = 0.0
    deadline: float = 0.0
    mode: str = PROMPT_MODE
    step_prompt: str = ""
    scanned: int = 0
    task: asyncio.Task | None = None
    finalized: bool = False
    config_write: bool = False
    lease_owner: str | None = None

    @property
    def directory(self) -> Path:
        # The session's lab file follows a lab move, so writes never miss it.
        return runs_root(self.session.lab_file, self.lab_id) / self.id

    def unresolved_settings(self) -> list[str]:
        """Settings the recipe changes that were not confirmed restored.

        Nothing changed when no command was sent, so nothing is reported.
        """
        if not self.record["sent"]:
            return []
        return [
            entry["label"] or entry["command"]
            for entry in self.record.get("restore", [])
            if entry.get("status") != DISPATCH_DONE
        ]


def load_library():
    """The definition library's current state (``app.services.snippet_library``).

    A ``LibraryState``: ``find(id)`` returns the ``DefinitionRecord`` of a
    valid definition or ``None`` for an unknown or malformed one.
    """
    from app.services.snippet_library import SnippetLibraryService

    return SnippetLibraryService().load()


class SnippetRunService:
    """Eligibility, start/cancel of runs, and durable run history."""

    def __init__(self, library: Any = None) -> None:
        self._library = library
        self._runs: dict[str, _Run] = {}

    # -- helpers ----------------------------------------------------------

    def definitions(self) -> Any:
        """The definition library as it is right now.

        Production reads the (fingerprint-cached) library on every operation,
        so an edited or deleted definition and a new revision apply at once.
        Only tests inject a stand-in, once.
        """
        return self._library if self._library is not None else load_library()

    @staticmethod
    def _node(lab_data: Mapping[str, Any], node_id: int) -> dict[str, Any]:
        node = (lab_data.get("nodes") or {}).get(str(node_id))
        if not isinstance(node, dict):
            raise KeyError(node_id)
        return node

    @staticmethod
    def _console_info(lab_data: Mapping[str, Any], node_id: int, console: str) -> dict[str, Any] | None:
        try:
            return NodeRuntimeService().console_info(lab_data, node_id, mode=console)
        except NodeRuntimeError:
            return None

    @staticmethod
    def _offered(
        node: Mapping[str, Any], console: str, library: Any
    ) -> list[tuple[SnippetDefinition, list[str]]]:
        """Definitions for this console, with image matches first."""
        offered = [
            (
                record.definition,
                [] if record.definition.matches_image(node.get("image")) else [SCOPE_IMAGE],
            )
            for record in library.definitions
            if record.definition.console == console
        ]
        return sorted(offered, key=lambda item: bool(item[1]))

    def _applicable(self, node: Mapping[str, Any], console: str, library: Any) -> list[SnippetDefinition]:
        """Only image matches are eligible for automation."""
        return [definition for definition, issues in self._offered(node, console, library) if not issues]

    @staticmethod
    def _ineligible(console: str, snippet_id: str, library: Any) -> str:
        """Why one snippet cannot be used, for an actionable message."""
        definition = getattr(library.find(snippet_id), "definition", None)
        if definition is None:
            return "This snippet is not in the library."
        if definition.console != console:
            return f"This snippet runs on the node's {definition.console} console."
        return "This snippet does not apply to the node's image."

    # -- eligibility and preview -------------------------------------------

    def lab_snippets(self, lab_data: Mapping[str, Any]) -> dict[str, Any]:
        """List definitions grouped by whether any lab node's image matches."""
        if not get_settings().CONSOLE_SNIPPETS_ENABLED:
            return {"snippets": [], "reason": "feature_disabled"}

        # Match each distinct image once per definition. Lab node IDs are
        # stored as string keys in the topology JSON.
        nodes_by_image: dict[str, list[int]] = {}
        for node_id, node in (lab_data.get("nodes") or {}).items():
            if not isinstance(node, dict):
                continue
            try:
                number = int(node_id)
            except (TypeError, ValueError):
                continue
            image = str(node.get("image") or "").strip()
            nodes_by_image.setdefault(image, []).append(number)

        snippets = []
        for record in self.definitions().definitions:
            definition = record.definition
            matching_node_ids = sorted(
                node_id
                for image, node_ids in nodes_by_image.items()
                if definition.matches_image(image)
                for node_id in node_ids
            )
            snippets.append({
                **definition.summary(),
                "out_of_scope": [] if matching_node_ids else [SCOPE_IMAGE],
                "matching_node_ids": matching_node_ids,
            })
        return {"snippets": sorted(snippets, key=lambda item: bool(item["out_of_scope"])), "reason": None}

    def eligible(
        self,
        *,
        lab_file: Path,
        lab_id: str,
        lab_data: Mapping[str, Any],
        node_id: int,
        console: str,
        username: str,
        recorder: ConsoleRecordingService,
        attachment: str | None = None,
        library: Any = None,
    ) -> dict[str, Any]:
        """What the caller's console may run, and which relay it is bound to.

        Each snippet's ``out_of_scope`` says whether the node's image matches.
        ``library`` pins the definition state for a caller that goes on to
        act on the answer (a start), so what it saw is what it gets.
        """
        enabled = bool(get_settings().CONSOLE_SNIPPETS_ENABLED)
        answer: dict[str, Any] = {
            "enabled": enabled,
            "running": False,
            "console_type": None,
            "console_session": None,
            "console_attached": False,
            "console_busy": False,
            "runtime_generation": None,
            "reason": None,
            "snippets": [],
        }
        if not enabled:
            return {**answer, "reason": "feature_disabled"}
        node = self._node(lab_data, node_id)
        runtime = NodeRuntimeService()
        runtime_lab_id = str(lab_data.get("id") or lab_id)
        if not runtime.is_node_running(runtime_lab_id, node_id):
            return {**answer, "reason": "node_stopped"}
        answer["running"] = True
        answer["runtime_generation"] = runtime.runtime_generation(runtime_lab_id, node_id)
        info = self._console_info(lab_data, node_id, console)
        if info is None:
            return {**answer, "reason": "console_unavailable"}
        answer["console_type"] = str(info["console"])
        if info["console"] != "telnet":
            return {**answer, "reason": "console_not_telnet"}
        answer["snippets"] = [
            {**definition.summary(), "out_of_scope": issues}
            for definition, issues in self._offered(node, console, library or self.definitions())
        ]
        if not answer["snippets"]:
            answer["reason"] = "no_snippets"
        session = recorder.find_attached(lab_file, lab_id, node_id, console, username, attachment)
        if session is not None:
            answer["console_session"] = session.session_id
            answer["console_attached"] = session.ready
            # Busy through this relay or any other relay to the same console.
            answer["console_busy"] = session.endpoint_busy
        return answer

    def _definition_for(
        self, lab_data: Mapping[str, Any], node_id: int, console: str, snippet_id: str, library: Any,
        *, require_image_match: bool = False,
    ) -> tuple[SnippetDefinition, list[str]]:
        """The requested definition and what puts it out of scope, or a refusal."""
        node = self._node(lab_data, node_id)
        for definition, issues in self._offered(node, console, library):
            if definition.id == snippet_id and (not require_image_match or not issues):
                return definition, issues
        raise SnippetStartError(
            "snippet_ineligible", self._ineligible(console, snippet_id, library), code=404
        )

    @staticmethod
    def _render(definition: SnippetDefinition, revision: object, variables: object) -> RenderedPlan:
        if revision != definition.revision:
            raise SnippetStartError("stale_revision")
        try:
            return render_plan(definition, variables)
        except SnippetRenderError as exc:
            # Point the form at every offending field; the first one is the
            # bare name the console runner marks.
            problems = variable_problems(definition, variables)
            field = exc.field.split(".", 1)[1] if exc.field.startswith("variables.") else None
            if field and field not in problems:
                problems[field] = exc.problem
            raise SnippetStartError(
                "invalid_variables", exc.problem, code=400, field=field, fields=problems
            ) from exc

    def preview(
        self,
        *,
        lab_data: Mapping[str, Any],
        node_id: int,
        console: str,
        snippet_id: str,
        revision: object,
        variables: object,
    ) -> dict[str, Any]:
        """The resolved plan exactly as a start would send it; touches no console."""
        if not get_settings().CONSOLE_SNIPPETS_ENABLED:
            raise SnippetStartError("feature_disabled")
        library = self.definitions()
        definition, out_of_scope = self._definition_for(lab_data, node_id, console, snippet_id, library)
        plan = self._render(definition, revision, variables)
        return {
            "id": definition.id,
            "revision": definition.revision,
            "out_of_scope": out_of_scope,
            "steps": [step.as_json() for step in plan.steps],
            "restore": list(plan.restore),
        }

    # -- starting ------------------------------------------------------------

    def _arming_mode(self, session: RecordingSession, matcher: _Matcher, settle: float,
                     *, config_write: bool = False) -> str:
        """Classify the console's idle prompt without writing to it.

        The relay's tail must end in a recognized prompt, no keystroke may be
        pending and the output must have been quiet for ``settle`` seconds.
        Anything else is uncertain and refused.
        """
        line = tail_line(session.console_tail)
        age = session.console_output_age
        if line is None or session.console_input_pending or age is None or age < settle:
            raise SnippetStartError("console_not_idle")
        kind = matcher.classify(line, prefer_modes=config_write)
        if kind is None:
            raise SnippetStartError("console_not_idle")
        if kind == "pager":
            raise SnippetStartError("unexpected_paging")
        if kind == "login":
            raise SnippetStartError("login_required")
        if kind == "exec":
            raise SnippetStartError("privilege_required")
        return kind

    def start(
        self,
        *,
        lab_file: Path,
        lab_id: str,
        lab_data: Mapping[str, Any],
        node_id: int,
        console: str,
        username: str,
        snippet_id: str,
        revision: object,
        variables: object,
        console_session: object,
        runtime_generation: object,
        recorder: ConsoleRecordingService,
        audit: Mapping[str, Any],
        headless: bool = False,
        config_write: bool = False,
        lease_owner: str | None = LEASE_SNIPPET,
        keep_upstream_on_viewer_loss: bool = False,
    ) -> dict[str, Any]:
        """Validate everything, then take the console and start the run.

        Manual runs may use other image definitions. Headless runs require
        an image match. Every console, revision, variable and prompt check
        below holds either way.
        ``lease_owner`` names the holder in the ``console_lease`` events the
        run publishes (#561); ``None`` for a caller that publishes its own.

        Synchronous on purpose: from the last check to the acquisition of the
        console input there is no await, so nothing can slip in between.
        """
        # One library state for the whole decision: what was checked is what runs.
        library = self.definitions()
        summary = self.eligible(
            lab_file=lab_file, lab_id=lab_id, lab_data=lab_data, node_id=node_id,
            console=console, username=username, recorder=recorder, library=library,
        )
        if summary["reason"] is not None:
            raise SnippetStartError(summary["reason"])
        definition, out_of_scope = self._definition_for(
            lab_data, node_id, console, snippet_id, library, require_image_match=headless
        )
        plan = self._render(definition, revision, variables)

        # The exact relay the caller saw — never "the latest" one: another
        # window of the same account must not be driven by mistake.
        session = recorder.session_by_id(console_session) if isinstance(console_session, str) else None
        if session is None:
            raise SnippetStartError("console_replaced")
        bound = (
            session.username == username and session.mode == console
            and session.lab_file == lab_file and session.lab_id == lab_id and session.node_id == node_id
        )
        if not session.ready or not bound or getattr(session, "headless", False) != headless:
            raise SnippetStartError("console_not_attached")

        # Busy through this relay, or through any other relay to the same
        # physical console (host:port).
        if session.endpoint_busy:
            raise SnippetStartError("console_busy")
        if sum(1 for run in self._runs.values() if run.actor == username) >= MAX_ACTIVE_RUNS_PER_ACTOR:
            raise SnippetStartError(
                "console_busy", "You already have a snippet running. Wait for it to finish or cancel it."
            )
        if len(self._runs) >= MAX_ACTIVE_RUNS:
            raise SnippetStartError("console_busy", "Too many snippets are running on this instance. Try again shortly.")

        runtime = NodeRuntimeService()
        current = runtime.runtime_generation(str(lab_data.get("id") or lab_id), node_id)
        if current is None:
            raise SnippetStartError("node_stopped")
        if current != runtime_generation:
            raise SnippetStartError("runtime_changed")

        matcher = _Matcher.for_definition(definition)
        mode = self._arming_mode(session, matcher, definition.limits.settle_seconds, config_write=config_write)
        run = _Run(
            id=uuid.uuid4().hex,
            lab_id=lab_id,
            node_id=node_id,
            actor=username,
            definition=definition,
            console=console,
            plan=plan,
            generation=current,
            session=session,
            matcher=matcher,
            runtime=runtime,
            audit=dict(audit),
            mode=mode, config_write=config_write,
        )
        if not session.acquire_console(run.owner, keep_upstream_on_viewer_loss=keep_upstream_on_viewer_loss):
            raise SnippetStartError("console_busy")

        node = self._node(lab_data, node_id)
        run.record = {
            "schema": RUN_SCHEMA,
            "id": run.id,
            "lab_id": lab_id,
            "node_id": node_id,
            "node_name": str(node.get("name") or f"node-{node_id}"),
            "actor": username,
            "snippet_id": definition.id,
            "snippet_name": definition.name,
            "snippet_revision": definition.revision,
            "out_of_scope": out_of_scope,
            "console": console,
            "status": STATUS_RUNNING,
            "reason": None,
            "message": None,
            "started_at": _now(),
            "finished_at": None,
            "current_step": 1 if plan.steps else None,
            "step_count": len(plan.steps),
            "plan": [step.as_json() for step in plan.steps],
            "sent": [],
            # The restore steps as resolved, each with how far its dispatch got.
            "restore": [
                {"index": rstep.index, "command": command, "label": rstep.label, "status": DISPATCH_NOT_SENT}
                for rstep, command in zip(definition.restore, plan.restore, strict=True)
            ],
            "variables": dict(plan.values),
            "artifacts": [],
            "pending_capture": None,
            "unresolved_settings": [],
        }
        run.started = time.monotonic()
        run.deadline = run.started + definition.limits.run_timeout
        if headless:
            # Absent on browser runs, so their records stay byte-identical.
            run.record["headless"] = True
        self._runs[run.id] = run
        try:
            self._persist(run)
        except OSError:
            del self._runs[run.id]
            session.release_console(run.owner)
            raise
        session.set_output_tap(run.owner, run.stream.feed)
        session.when_closed(run.stream.wake)
        run.task = asyncio.get_running_loop().create_task(self._execute(run))
        if lease_owner is not None:
            run.lease_owner = lease_owner
            publish_console_lease(session.lab_file, node_id, console, lease_owner, True, lab_id=session.lab_id)
        _logger.info("snippet run %s started: %s on node %s by %s", run.id, definition.id, node_id, username)
        return _public(run.record)

    def _active_run(self, lab_file: Path, lab_id: str, run_id: object) -> _Run | None:
        """The live run with this id *in this lab*, or ``None``.

        Every lookup by a caller goes through here, so a run that is live in
        one lab is invisible to requests naming another lab — the caller's
        authorization on the requested lab never carries over to it. The
        session's lab file follows a lab move, so the run stays reachable
        under its new path only.
        """
        run = self._runs.get(run_id) if isinstance(run_id, str) else None
        if run is None or run.task is None or run.task.done():
            return None
        if run.lab_id != lab_id or run.session.lab_file != lab_file:
            return None
        return run

    def cancel(self, *, lab_file: Path, lab_id: str, run_id: str,
               preserve_cleanup: bool = False) -> tuple[dict[str, Any], bool]:
        """Ask a running snippet of this lab to stop.

        Returns the run and whether it was running. A run of another lab is
        not found here, whatever its id. Assistant stops can leave ongoing
        console recovery undisturbed with ``preserve_cleanup``.
        """
        run = self._active_run(lab_file, lab_id, run_id)
        if run is None:
            return self.get_run(lab_file=lab_file, lab_id=lab_id, run_id=run_id), False
        if not preserve_cleanup or not run.restoring_console:
            run.cancel_requested = True
            run.stream.wake()
        return _public(run.record), True

    def is_active(self, run_id: str, *, lab_file: Path | None = None, lab_id: str | None = None) -> bool:
        """Whether a run is live — in the given lab when one is named."""
        if lab_file is not None and lab_id is not None:
            return self._active_run(lab_file, lab_id, run_id) is not None
        run = self._runs.get(run_id) if isinstance(run_id, str) else None
        return run is not None and run.task is not None and not run.task.done()

    def run_task(self, *, lab_file: Path, lab_id: str, run_id: str) -> asyncio.Task | None:
        """The live run's task in this lab, to await its end (#438).

        ``None`` for a run that is not live in the lab named — it already
        ended, or belongs to another lab and is nobody else's business here.
        """
        run = self._active_run(lab_file, lab_id, run_id)
        return run.task if run is not None else None

    def cancel_all(self) -> None:
        """End every running snippet (backend shutdown)."""
        for run in list(self._runs.values()):
            run.cancel_requested = True
            run.stream.wake()

    # -- execution ----------------------------------------------------------

    def _check(self, run: _Run) -> None:
        """Cancel, console loss, node restart and the run deadline."""
        if run.cancel_requested:
            raise RunCancelled()
        if not run.session.ready:
            raise RunFailure("console_disconnected", "The console session closed during the run.")
        if asyncio.get_running_loop().time() > run.deadline:
            raise RunFailure(
                "run_timeout", f"The run exceeded its time limit of {run.definition.limits.run_timeout} seconds."
            )
        generation = run.runtime.runtime_generation(run.lab_id, run.node_id)
        if generation is None:
            raise RunFailure("node_stopped", "The node stopped during the run.")
        if generation != run.generation:
            raise RunFailure("runtime_changed", "The node was restarted during the run.")

    @staticmethod
    def _label(step: RenderedStep | None) -> str:
        return f"Step {step.index + 1} ({step.command})" if step is not None else "The restore step"

    @staticmethod
    def _prompt_failure(kind: str | None, what: str) -> RunFailure:
        """The explicit failure for a console that is not at the expected prompt."""
        if kind == "pager":
            return RunFailure(
                "unexpected_paging",
                f"{what}: the console is paging output (--More--). Press q or Space at the console, "
                "then run the snippet again.",
            )
        if kind == "login":
            return RunFailure(
                "login_required",
                f"{what}: the console asked for login credentials. Sign in on the console, then run the snippet again.",
            )
        if kind == "exec":
            return RunFailure(
                "privilege_required",
                f"{what}: the console dropped to user EXEC. Enter enable mode on the console, then run the snippet again.",
            )
        if kind is not None:
            return RunFailure(
                "config_mode",
                f"{what}: the console is in {kind} mode; the snippet continues only from its expected prompt.",
            )
        return RunFailure("unrecognized_prompt", f"{what}: the console is not at a prompt the snippet recognizes.")

    async def _await_idle_prompt(self, run: _Run, timeout: float, what: str) -> None:
        """Before anything is sent, the console must sit at the run's prompt.

        The run's prompt is the expected one, or — for a first step that
        leaves another mode — the mode it armed from. Between one step and
        the next, or after a wait, the device may print on its own: an
        asynchronous log line, a mode change, a pager. Wait, within
        ``timeout``, for the output to go quiet for the settle window, then
        require the last line to be that prompt. Anything else fails the run
        without a send.
        """
        session, matcher = run.session, run.matcher
        settle = run.definition.limits.settle_seconds
        loop = asyncio.get_running_loop()
        deadline = min(loop.time() + timeout, run.deadline)
        while True:
            self._check(run)
            age = session.console_output_age
            if age is not None and age >= settle and not session.console_input_pending:
                prompt = tail_line(session.console_tail) or ""
                kind = matcher.classify(prompt, prefer_modes=run.config_write)
                if kind != run.mode:
                    # A prompt asynchronous log lines follow is still the
                    # console's line (#616): they hide it, as at rest.
                    behind = line_behind_logs(clean_console_text(session.console_tail))
                    if behind is not None:
                        prompt = behind
                        kind = matcher.classify(behind, prefer_modes=run.config_write)
                if kind == run.mode:
                    run.step_prompt = prompt.rstrip(" \t")
                    return
                raise self._prompt_failure(kind, f"{what} was not sent")
            now = loop.time()
            if now >= deadline:
                raise RunFailure(
                    "prompt_timeout",
                    f"{what} was not sent: the console did not settle at the expected prompt "
                    f"within {timeout:g} seconds.",
                )
            await asyncio.sleep(min(0.02, deadline - now))

    async def _pause(self, run: _Run, seconds: int) -> None:
        """A wait step lasts its whole duration; output does not shorten it.

        Only a cancel, a lost console, a node change or the run deadline end
        it early.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            self._check(run)
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            await run.stream.pause(remaining)

    def _dispatch(self, run: _Run, entries: list[dict[str, Any]], index: int) -> dict[str, Any]:
        """Record durably that a command is about to be sent — before sending.

        The entry stays ``pending`` until the console confirms the command
        with a validated prompt, so a crash or disconnect in between leaves
        an honest "unknown" rather than a guess.
        """
        entry = {"index": index, "status": DISPATCH_PENDING}
        entries.append(entry)
        self._persist(run)
        return entry

    # The internal runners keep their existing input-confirmation and capture
    # rules, including the assistant's handling of redacted configuration.
    _internal_capture = False

    def _uses_internal_capture(self, run: _Run) -> bool:
        return self._internal_capture or bool(run.record.get("headless"))

    async def _read_until_prompt(self, run: _Run, step: RenderedStep | None, timeout: float,
                                 *, expected: str = PROMPT_MODE) -> str:
        """Wait for a validated prompt and return the response before it.

        A prompt at the end of the output is a boundary only once the console
        stays silent for the *whole* settle window (the bounded post-prompt
        read): prompt-like lines inside long output are followed by more
        output and are not mistaken for the end. The window must fit inside
        the step timeout — a prompt that arrives too late to be confirmed
        times the step out instead of being accepted. Slow or long output
        keeps the reader waiting until the step timeout. A prompt followed
        only by asynchronous log lines counts as the prompt the same way the
        prepare phase sees one through log lines at rest (#616); the log
        lines stay part of the response, redacted as everything else.
        """
        stream, matcher = run.stream, run.matcher
        limits = run.definition.limits
        loop = asyncio.get_running_loop()
        deadline = min(loop.time() + timeout, run.deadline)
        what = self._label(step)
        capture_command = step.command if step and step.capture and not self._uses_internal_capture(run) else None
        manual_capture = capture_command is not None
        needs_response = manual_capture and not run.definition.require_echo
        expected_prompt = run.step_prompt if manual_capture and expected == run.mode else ""
        timeout_message = (
            f"{what} did not return to the same prompt after producing a response within {timeout:g} seconds."
            if needs_response and expected_prompt
            else f"{what} did not return to the prompt within {timeout:g} seconds."
        )
        while True:
            self._check(run)
            now = loop.time()
            if now >= deadline:
                raise RunFailure("prompt_timeout", timeout_message)
            text = stream.text
            if len(text) > limits.max_output_bytes:
                raise RunFailure(
                    "output_limit",
                    f"{what} produced more than the output limit of {limits.max_output_bytes} bytes.",
                )
            tail = text.rsplit("\n", 1)[-1]
            complete = text[: len(text) - len(tail)]
            for line in complete[run.scanned :].split("\n")[:-1]:
                if matcher.error_in(line):
                    raise RunFailure(
                        "command_error", f"{what} reported an error: {_sanitize_line(line)}"
                    )
            run.scanned = len(complete)
            kind = matcher.classify(tail, prefer_modes=run.config_write)
            at_prompt = tail if kind == expected else None
            behind = None
            if kind is not None and kind != expected:
                raise self._prompt_failure(kind, what)
            if at_prompt is None and (not tail.strip() or console_profiles.ASYNC_LOG_RE.match(tail)):
                # Only asynchronous log lines (and blanks) after the tail: the
                # prompt the command answered may sit behind them (#616).
                behind = line_behind_logs(text)
                if behind is not None:
                    kind = matcher.classify(behind, prefer_modes=run.config_write)
                    if kind is not None and kind != expected:
                        raise self._prompt_failure(kind, what)
                    if kind == expected:
                        at_prompt = behind
            if at_prompt is not None and (not expected_prompt or at_prompt.rstrip(" \t") == expected_prompt):
                if behind is not None:
                    # The prompt the command answered is not the response's
                    # end here: the response holds the output, then the log
                    # lines, and never the prompt itself (#616).
                    response = _response_behind_logs(complete, at_prompt.rstrip(" \t"))
                else:
                    response = (
                        _without_trailing_prompt_redraws(complete, at_prompt.rstrip(" \t"))
                        if manual_capture else complete
                    )
                # A quiet redisplay can arrive before the device produces any
                # payload. Use the same framing rules that will publish it.
                if not needs_response or _manual_capture_response(
                    response, run.step_prompt, capture_command or ""
                )[0]:
                    if deadline - now < limits.settle_seconds:
                        raise RunFailure(
                            "prompt_timeout",
                            f"{what} reached the prompt too late to confirm it within {timeout:g} seconds.",
                        )
                    if not await stream.wait_change(stream.version, limits.settle_seconds):
                        return response
                    continue
            if not await stream.wait_change(stream.version, deadline - now):
                raise RunFailure("prompt_timeout", timeout_message)

    async def _execute(self, run: _Run) -> None:
        session, stream, record = run.session, run.stream, run.record
        limits = run.definition.limits
        status, reason, message = STATUS_FAILED, None, None
        try:
            for step in run.plan.steps:
                self._check(run)
                record["current_step"] = step.index + 1
                if step.kind == "wait":
                    await self._pause(run, step.seconds)
                    continue
                if step.when_mode is not None and step.when_mode != run.mode:
                    continue
                # Right before the send: the device may have moved on since
                # the last validated prompt (or during a wait).
                await self._await_idle_prompt(run, limits.step_timeout, self._label(step))
                stream.mark()
                run.scanned = 0
                record["pending_capture"] = step.capture
                entry = self._dispatch(run, record["sent"], step.index)
                try:
                    expected = PROMPT_MODE
                    if run.config_write and step.command != "end":
                        expected = "config"
                    await session.send_console(run.owner, step.command + "\r")
                    response = await self._read_until_prompt(run, step, limits.step_timeout, expected=expected)
                    # A capture is still "pending" until it is published: a
                    # response that stops early fails here and is never saved.
                    text = await self._captured(run, step, response) if step.capture else None
                except RunFailure as failure:
                    # Confirmed not to have worked, or the console vanished
                    # before anyone could tell?
                    entry["status"] = (
                        DISPATCH_UNKNOWN if failure.reason in UNCONFIRMED_REASONS else DISPATCH_FAILED
                    )
                    raise
                except (RunCancelled, ConsoleUnavailable):
                    entry["status"] = DISPATCH_UNKNOWN  # dispatched, never confirmed
                    raise
                entry["status"] = DISPATCH_DONE
                if step.capture:
                    self._publish(run, step.capture, text)
                    record["pending_capture"] = None
                run.mode = expected
                self._persist(run)
            # Restore only from a verified prompt after a clean run.
            record["unresolved_settings"] = await self._restore(run)
            status = STATUS_SUCCEEDED
        except RunCancelled:
            status, reason, message = STATUS_CANCELLED, "cancelled", "The run was cancelled."
        except RunFailure as failure:
            reason, message = failure.reason, failure.message
        except ConsoleStalled:
            reason, message = "console_unresponsive", "The console stopped accepting input during the run."
        except ConsoleUnavailable:
            reason, message = "console_disconnected", "The console session closed during the run."
        except asyncio.CancelledError:
            # The event loop is shutting this task down: no more awaits.
            self._finalize(run, STATUS_INTERRUPTED, "backend_restarted", "The backend stopped while this snippet was running.")
            raise
        except Exception:  # noqa: BLE001 — a run must always end in a known state
            _logger.exception("snippet run %s failed unexpectedly", run.id)
            reason, message = "internal_error", "The run ended because of an unexpected server error."
        finally:
            if not run.finalized:
                await self._finish(run, status, reason, message)

    async def _captured(self, run: _Run, step: RenderedStep, response: str) -> str:
        """The text a capture step publishes (#561: a subclass may post-process
        it, off the event loop, before anything is written)."""
        return self._capture(run, step, response)

    def _capture(self, run: _Run, step: RenderedStep, response: str) -> str:
        """The response without setup output, the command echo and the prompt."""
        command = step.command or ""
        internal_capture = self._uses_internal_capture(run)
        if internal_capture:
            require_echo = True
            wrapped_command = r"(?:\n)?".join(re.escape(char) for char in command)
            match = re.search(r"(?m)^" + wrapped_command + r"[^\n]*\n", response)
            echoed = match is not None
            body = response[match.end() :] if match is not None else response
        else:
            require_echo = run.definition.require_echo
            body, echoed = _manual_capture_response(response, run.step_prompt, command)
        if require_echo and not echoed:
            raise RunFailure(
                "echo_missing",
                f"{self._label(step)} did not echo its command, so the output could not be separated reliably.",
            )
        if step.ends_with:
            # The validated completion boundary: the response must end with
            # the last line that matches, so a cut-off response is never
            # published. Anything after that line is asynchronous noise.
            boundary = re.compile(step.ends_with)
            cut = None
            offset = 0
            for line in body.split("\n"):
                start = offset
                offset += len(line) + 1
                if len(line) <= MAX_LINE_FOR_PATTERN and boundary.fullmatch(line):
                    cut = start + len(line)
            if cut is None:
                raise RunFailure(
                    "incomplete_capture",
                    f"{self._label(step)} ended before its expected final line, so its output was not saved.",
                )
            body = body[:cut]
        text = body.strip("\n")
        if not text or (not internal_capture and not text.strip()):
            raise RunFailure("incomplete_capture", f"{self._label(step)} returned no output, so nothing was saved.")
        return text + "\n"

    def _publish(self, run: _Run, capture: str, text: str) -> None:
        filename = capture_filename(capture)
        _write_private(run.directory, filename, text)
        record = run.record
        record["artifacts"] = [item for item in record["artifacts"] if item["name"] != capture] + [
            {"name": capture, "filename": filename, "size": len(text.encode("utf-8"))}
        ]
        self._persist(run)

    async def _restore(self, run: _Run) -> list[str]:
        """Run restore steps from the verified prompt; report what stayed changed.

        Every restore command is dispatched like a plan step: recorded as
        pending before it is sent and confirmed only by a validated prompt.
        """
        stream = run.stream
        for rstep, entry in zip(run.definition.restore, run.record["restore"], strict=True):
            if not run.session.ready:
                break
            dispatched = False
            try:
                await self._await_idle_prompt(run, RESTORE_TIMEOUT, f"Restore step {rstep.index + 1} ({rstep.command})")
                stream.mark()
                run.scanned = 0
                entry["status"] = DISPATCH_PENDING
                self._persist(run)
                dispatched = True
                await run.session.send_console(run.owner, rstep.command + "\r")
                await self._read_until_prompt(run, None, RESTORE_TIMEOUT)
                entry["status"] = DISPATCH_DONE
            except RunFailure as failure:
                if dispatched:
                    entry["status"] = (
                        DISPATCH_UNKNOWN if failure.reason in UNCONFIRMED_REASONS else DISPATCH_FAILED
                    )
                _logger.info("snippet run %s: could not restore a setting (%s)", run.id, failure.reason)
            except (RunCancelled, ConsoleUnavailable) as exc:
                if dispatched:
                    entry["status"] = DISPATCH_UNKNOWN
                _logger.info("snippet run %s: could not restore a setting (%s)", run.id, type(exc).__name__)
            self._persist(run)
            if entry["status"] != DISPATCH_DONE:
                break
        return run.unresolved_settings()

    def _persist(self, run: _Run) -> None:
        _write_private(run.directory, RUN_RECORD_NAME, json.dumps(run.record, ensure_ascii=False, indent=2))

    @staticmethod
    def _mark_unconfirmed(run: _Run) -> None:
        """Whatever was dispatched and never confirmed is indeterminate."""
        for entry in [*run.record["sent"], *run.record["restore"]]:
            if entry.get("status") == DISPATCH_PENDING:
                entry["status"] = DISPATCH_UNKNOWN

    def _finalize(self, run: _Run, status: str, reason: str | None, message: str | None) -> None:
        """Close the run exactly once, however many paths reach here."""
        if run.finalized:
            return
        run.finalized = True
        record = run.record
        self._mark_unconfirmed(run)
        record["status"] = status
        record["reason"] = reason
        record["message"] = message
        record["finished_at"] = _now()
        record["current_step"] = None
        if status != STATUS_SUCCEEDED:
            record["unresolved_settings"] = run.unresolved_settings()
        try:
            self._persist(run)
        except OSError:
            _logger.exception("snippet run %s: could not save the final record", run.id)
        run.session.set_output_tap(run.owner, None)
        run.session.release_console(run.owner)
        self._runs.pop(run.id, None)
        if run.lease_owner is not None:
            publish_console_lease(
                run.session.lab_file, run.node_id, run.console, run.lease_owner, False, lab_id=run.session.lab_id,
            )
        _logger.info(
            "snippet run %s finished: %s (%s) in %.1fs",
            run.id, status, reason or "ok", time.monotonic() - run.started,
        )

    async def _finish(self, run: _Run, status: str, reason: str | None, message: str | None) -> None:
        self._finalize(run, status, reason, message)
        context = dict(run.audit)
        detail = dict(context.pop("detail", None) or {})
        record = run.record
        try:
            await audit_service.record(
                "snippet.finish",
                actor=run.actor,
                **context,
                detail={
                    **detail,
                    "run_id": run.id,
                    "snippet_id": record["snippet_id"],
                    "snippet_name": record["snippet_name"],
                    "revision": record["snippet_revision"],
                    "status": status,
                    "reason": reason,
                    "sent": len(record["sent"]),
                    "captures": len(record["artifacts"]),
                    "unresolved": len(record["unresolved_settings"]),
                    "duration": round(time.monotonic() - run.started, 1),
                },
            )
        except Exception:  # noqa: BLE001 — the audit writer must never fail the run
            _logger.exception("snippet run %s: audit write failed", run.id)

    # -- history -------------------------------------------------------------

    def _interrupt_stale(self, root: Path, lab_file: Path | None = None, lab_id: str | None = None) -> int:
        """Runs left ``running`` by an earlier process end become ``interrupted``.

        Only records under ``root`` are looked at, and a run that is live in
        the lab they belong to is left alone.
        """
        changed = 0
        for directory in run_directories(root):
            record = _read_record(directory)
            if record is None or record.get("status") != STATUS_RUNNING:
                continue
            if self.is_active(directory.name, lab_file=lab_file, lab_id=lab_id):
                continue
            try:
                record["status"] = STATUS_INTERRUPTED
                record["reason"] = "backend_restarted"
                record["message"] = "The backend restarted while this snippet was running."
                record["finished_at"] = _now()
                record["current_step"] = None
                # What was dispatched and never confirmed stays indeterminate.
                for entry in [*record.get("sent", []), *record.get("restore", [])]:
                    if entry.get("status") == DISPATCH_PENDING:
                        entry["status"] = DISPATCH_UNKNOWN
                _write_private(directory, RUN_RECORD_NAME, json.dumps(record, ensure_ascii=False, indent=2))
                changed += 1
            except OSError:
                _logger.warning("Could not mark snippet run %s as interrupted", directory.name, exc_info=True)
        return changed

    def list_runs(self, *, lab_file: Path, lab_id: str) -> list[dict[str, Any]]:
        try:
            root = runs_root(lab_file, lab_id)
        except ValueError:
            return []
        self._interrupt_stale(root, lab_file, lab_id)
        records = [record for record in (_read_record(directory) for directory in run_directories(root)) if record]
        records.sort(key=lambda record: str(record.get("started_at") or ""), reverse=True)
        return [_public(record) for record in records[:MAX_RUNS_LISTED]]

    def get_run(self, *, lab_file: Path, lab_id: str, run_id: str) -> dict[str, Any]:
        run = self._active_run(lab_file, lab_id, run_id)
        if run is not None:
            return _public(run.record)
        if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
            raise FileNotFoundError(run_id)
        root = runs_root(lab_file, lab_id)
        record = _read_record(root / run_id)
        if record is None:
            raise FileNotFoundError(run_id)
        if record.get("status") == STATUS_RUNNING:
            # A record still marked running belongs to no live run of this
            # process: the process that started it is gone.
            self._interrupt_stale(root, lab_file, lab_id)
            record = _read_record(root / run_id) or record
        return _public(record)

    def artifact_path(self, *, lab_file: Path, lab_id: str, run_id: str, name: str) -> Path:
        """Server-selected path of one *published* capture.

        Only a capture the run record commits to its artifact manifest is
        downloadable, whatever else may be lying in the run directory: a
        file written just before a crash is not a published capture.
        """
        record = self.get_run(lab_file=lab_file, lab_id=lab_id, run_id=run_id)
        entry = next((item for item in record.get("artifacts") or [] if item.get("name") == name), None)
        if entry is None:
            raise FileNotFoundError(name)
        filename = capture_filename(name)
        if entry.get("filename") != filename:
            raise FileNotFoundError(name)
        path = runs_root(lab_file, lab_id) / run_id / filename
        if path.resolve() != path or not path.is_file():
            raise FileNotFoundError(name)
        return path

    def delete_run(self, *, lab_file: Path, lab_id: str, run_id: str) -> dict[str, Any]:
        record = self.get_run(lab_file=lab_file, lab_id=lab_id, run_id=run_id)
        if self.is_active(run_id, lab_file=lab_file, lab_id=lab_id):
            raise ValueError("The snippet run is still running. Cancel it before deleting it.")
        directory = runs_root(lab_file, lab_id) / run_id
        if directory.resolve() != directory or not directory.is_dir():
            raise FileNotFoundError(run_id)
        shutil.rmtree(directory)
        return record

    def reconcile_interrupted(self, labs_dir: Path) -> int:
        """After a restart, close out every run an earlier process left running."""
        changed = 0
        root_dir = labs_dir.resolve()
        for lab_file in iter_lab_json_files(root_dir):
            try:
                data = read_canonical_lab(root_dir, lab_file) or {}
                lab_id = str(data.get("id") or lab_file.name)
                root = runs_root(lab_file, lab_id)
            except (OSError, ValueError, RuntimeError):
                continue
            if root.is_dir():
                changed += self._interrupt_stale(root, lab_file, lab_id)
        return changed


_service: SnippetRunService | None = None


def get_snippet_runner() -> SnippetRunService:
    global _service
    if _service is None:
        _service = SnippetRunService()
    return _service
