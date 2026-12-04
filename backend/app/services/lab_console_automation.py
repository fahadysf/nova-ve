# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Headless console automation (#438): reviewed snippet runs without a browser.

A headless run drives a node's console through the same pieces a browser run
(#429) uses, unchanged in their safety model:

* the relay (``RecordingSession``) with its single upstream connection to the
  node console and its exclusive console-input ownership
  (``acquire_console`` / ``endpoint_leased``), so keystrokes from any browser
  console on the same physical console are dropped while the run owns it;
* the snippet engine (``SnippetRunService``): a validated idle prompt before
  every command, a validated prompt after it, error/pager/login detection,
  output and time limits, session-setting restore, a durable run record,
  published captures and the ``snippet.finish`` audit event.

What this module adds is only the *attachment*. The service starts a relay
bound to loopback only and connects to it over loopback as the attached
client — the position guacd holds for a browser — then hands the relay to the
engine exactly as the snippets router does for a browser. The attachment never
writes keystrokes itself except at most one fixed *wake* keystroke before the
first prompt is verified (``_arm``), and it is always closed when the run ends.
Prompt probes use the same relay and exclusive input ownership without a
snippet definition, plan or wake keystroke.

Safety rules, in order:

* Nothing reaches the console before every precondition holds: the feature
  switch, a running node hosted on this controller, a telnet console that
  resolves on loopback, the node's image matching the snippet's filters,
  the definition passing the headless grammar, no browser relay on
  the same console and the concurrency bounds.
* The endpoint is never a request field: it comes from
  ``NodeRuntimeService.console_info`` on loopback. A cluster-routed node is
  refused before anything asks for its console.
* Only two kinds of definition run headlessly (:func:`classify_definition`):
  **read-only** ones (``show`` commands, session ``terminal`` settings and
  ``end``) through the read-only operations, and **configuration writes**
  (``configure terminal`` plus configuration lines) only under a reviewed
  approval (:class:`ConfigApproval`) bound to the actor, the credential, the
  lab identity and revision, the node identity, the snippet id and revision,
  the rendered variables and a digest of the exact rendered plan. The whole
  binding is re-checked before the first guest write; a repeat apply replays
  the recorded outcome.
* Audit events carry ids, revisions, statuses and counts — never commands,
  variable values or console output.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, TypeVar

import telnetlib3

from app.config import get_settings
from app.services.console_recording import (
    ConsoleRecordingService,
    RecordingSession,
    get_console_recorder,
)
from app.services.console_snippets import (
    LEASE_SNIPPET,
    RESTORE_TIMEOUT,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    ConsoleMatcher,
    SnippetRunService,
    SnippetStartError,
    clean_console_text,
    get_snippet_runner,
    tail_line,
)
from app.services.node_runtime_service import NodeRuntimeService
from app.services.snippet_definitions import (
    PLACEHOLDER_RE,
    RenderedPlan,
    SnippetDefinition,
)
from app.services.snippet_library import BUILTIN

_logger = logging.getLogger("nova-ve.lab_console_automation")

#: The packaged read-only snippet the export operation runs, by id.
EXPORT_SNIPPET_ID = "ios-running-config"

READ_ONLY = "read_only"
CONFIG_WRITE = "config_write"

# Where a headless relay listens and is reached: loopback only.
RELAY_LISTEN_HOST = "127.0.0.1"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

# Time bounds, in seconds.
ATTACH_TIMEOUT = 10.0          # connecting to the relay, and the relay reaching the console
INITIAL_WINDOW = 2.0           # longest wait for whatever the console prints on attach
MIN_SETTLE = 0.5               # never classify faster than this, whatever the definition says
PROMPT_TIMEOUT = 8.0           # one wake, then this long for a recognized idle prompt
SEND_TIMEOUT = 5.0             # one wake keystroke must drain in this time
CLOSE_TIMEOUT = 5.0            # closing the attachment
FINISH_SLACK = 10.0            # beyond the definition's run timeout and the restore window
POLL = 0.02

# Request and output bounds.
MAX_WAIT_SECONDS = 110            # a request waits at most this long for a run
DEFAULT_WAIT_SECONDS = 60
INLINE_CAPTURE_BYTES = 128 * 1024

# Concurrency: headless attachments per actor and per process, on top of the
# engine's own run limits.
MAX_ACTIVE = 2
MAX_ACTIVE_PER_ACTOR = 1

# Approvals: in-process, expiring, bounded.
APPROVAL_TTL_SECONDS = 600
RETENTION_SECONDS = 3600
MAX_APPROVALS = 200
LIST_LIMIT = 50
APPROVAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,80}$")

# The one wake keystroke, and the only line for which RETURN is sent instead.
WAKE_INTERRUPT = "\x03"
WAKE_RETURN = "\r"
IOS_STARTUP_BANNER = re.compile(r"[ \t]*Press RETURN to get started![ \t]*")

# HTTP status of each refusal reason; 409 (a state conflict) otherwise.
_CODES = {
    "feature_disabled": 409,
    "node_missing": 404,
    "node_stopped": 400,
    "node_not_local": 422,
    "console_unavailable": 422,
    "console_not_telnet": 422,
    "console_not_local": 422,
    "console_unreachable": 409,
    "snippet_ineligible": 404,
    "snippet_unsupported": 422,
    "not_a_config_write": 422,
    "approval_required": 403,
    "console_busy": 409,
    "invalid_variables": 400,
    "stale_revision": 409,
    "export_unavailable": 404,
    "approvals_full": 503,
    "approval_unknown": 404,
    "approval_forbidden": 403,
    "approval_lab_mismatch": 409,
    "approval_busy": 409,
    "approval_pending": 409,
    "approval_denied": 409,
    "approval_expired": 409,
    "approval_stale": 409,
    "approval_not_pending": 409,
}

_MESSAGES = {
    "node_missing": "Node does not exist.",
    "node_not_local": (
        "Headless console runs reach only nodes this controller hosts. The node is placed on a cluster host."
    ),
    "console_not_local": (
        "The node's console does not resolve on this controller's loopback interface, so it cannot be reached headlessly."
    ),
    "console_unreachable": (
        "The node's console did not accept a headless connection. "
        "Make sure the node is running and no other console is open on it."
    ),
    "console_not_idle": (
        "The node's console did not show an idle command prompt. Open the console once, "
        "sign in and return to the privileged prompt, then try again."
    ),
    "snippet_unsupported": (
        "This snippet is not one the headless console may run: its commands are outside "
        "the read-only or the configuration grammar."
    ),
    "not_a_config_write": "This snippet is read-only; run it through the read-only headless operations.",
    "approval_required": (
        "A configuration write needs a human-reviewed approval. Request one with "
        "POST /api/labs/{lab}/nodes/{node}/console/headless/config/approvals, have the account's "
        "signed-in user approve it, then apply it with POST /api/labs/{lab}/nodes/{node}/console/headless/config. "
        "Nothing was changed."
    ),
    "export_unavailable": "The packaged running-configuration snippet is not available on this instance.",
    "console_busy_browser": "A browser console is open on this node's console. Close it, then run headlessly.",
    "console_busy_actor": "You already have a headless console operation running. Wait for it to finish.",
    "console_busy_global": "Too many headless console operations are running on this instance. Try again shortly.",
    "approvals_full": "Too many console approvals are waiting. Retry shortly.",
    "approval_unknown": "No such approval for this credential.",
    "approval_forbidden": "This approval belongs to another account.",
    "approval_lab_mismatch": "The approval was requested for another lab.",
    "approval_busy": "This configuration write is being applied. Retry shortly to read its outcome.",
    "approval_pending": "The configuration write is still waiting for the account's signed-in user.",
    "approval_denied": "The account's signed-in user denied this configuration write.",
    "approval_expired": "The approval expired. Request a new one.",
    "approval_not_pending": "This approval was already decided or is no longer waiting.",
}


class HeadlessRefusal(SnippetStartError):
    """A headless operation was refused; nothing reached the console.

    Reuses the snippets' refusal shape (``reason``, ``message``, ``code`` and,
    for invalid input, the variable ``field``/``fields``) so one router maps
    both to the same error envelope. ``data`` is the refusal's extra payload.
    """

    def __init__(
        self, reason: str, message: str | None = None, *, code: int | None = None,
        data: Mapping[str, Any] | None = None, field: str | None = None, fields: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(reason, message or _MESSAGES.get(reason), code=code or _CODES.get(reason, 409), field=field, fields=fields)
        self.data = dict(data) if data else None


class ApprovalsFull(Exception):
    """The store holds only live approvals; nothing could be evicted."""


# ---------------------------------------------------------------------------
# Headless grammar
# ---------------------------------------------------------------------------

# One CLI token as #429 allows a variable value to be: no whitespace, quotes
# or shell metacharacters. A numeric value may start with a sign.
_TOKEN = r"-?[A-Za-z0-9][A-Za-z0-9._:/+-]*"
_SHOW = re.compile(rf"show(?:\s+{_TOKEN}){{0,15}}")
_SESSION_SETTING = re.compile(r"terminal\s+(?:length|width)\s+[0-9]{1,5}")
_CONFIG_LINE = re.compile(rf"{_TOKEN}(?:\s+{_TOKEN}){{0,15}}")
_ENTER_CONFIG = frozenset({"configure terminal", "conf t"})
# First words that never start a configuration line: EXEC commands that
# change the device beyond its running configuration, reach another system or
# leave the configuration session (``do`` escapes to EXEC, ``end`` returns to it).
_EXEC_EFFECT = frozenset(
    {
        "do", "reload", "copy", "write", "erase", "format", "delete", "rename", "mkdir", "rmdir",
        "archive", "install", "license", "request", "telnet", "ssh", "scp", "sftp", "ftp", "tftp",
        "rlogin", "connect", "resume", "suspend", "logout", "ping", "traceroute", "trace", "debug",
        "undebug", "clear", "terminal", "more", "verify", "test", "end", "exit",
    }
)


def _template(command: str) -> str:
    """The command with every variable replaced by one plain token.

    A rendered value is always one such token (#429), so a template that
    matches with the stand-in matches for every valid rendering. The rendered
    plan is checked again with the same functions before it runs.
    """
    return PLACEHOLDER_RE.sub("x", command)


def _is_read_only(command: str) -> bool:
    text = _template(command)
    return text == "end" or _SHOW.fullmatch(text) is not None or _SESSION_SETTING.fullmatch(text) is not None


def _is_config_line(command: str) -> bool:
    text = _template(command)
    if text == "!":
        return True
    if _CONFIG_LINE.fullmatch(text) is None:
        return False
    return text.split()[0].lower() not in _EXEC_EFFECT


def _commands(definition: SnippetDefinition) -> list[Any]:
    return [step for step in definition.steps if step.kind == "command"]


def classify_definition(definition: SnippetDefinition) -> str | None:
    """``"read_only"``, ``"config_write"`` or ``None`` for a definition the
    headless console never runs. Performs no I/O.

    * read-only: every step and restore step is ``show …``,
      ``terminal length <n>`` / ``terminal width <n>`` or ``end``;
    * configuration write: restore steps read-only; an optional leading
      ``end`` for a console left in configuration mode; then
      ``configure terminal``; then the configuration lines; optionally one
      final ``end``. No line carries ``when_mode`` and no first word is in
      the EXEC-effect list.
    """
    if not all(_is_read_only(step.command) for step in definition.restore):
        return None
    commands = _commands(definition)
    if commands and all(_is_read_only(step.command) for step in commands):
        return READ_ONLY
    if "config" not in definition.modes:
        return None
    index = 1 if commands and commands[0].command == "end" and commands[0].when_mode == "config" else 0
    if index >= len(commands) or commands[index].command not in _ENTER_CONFIG:
        return None
    body = commands[index + 1 :]
    if body and body[-1].command == "end":
        body = body[:-1]
    if not body or any(step.when_mode is not None or not _is_config_line(step.command) for step in body):
        return None
    return CONFIG_WRITE


def classify_plan(kind: str, plan: RenderedPlan) -> bool:
    """Whether the *rendered* plan still is what ``kind`` says.

    :func:`classify_definition` works on templates; this applies the same
    rules to the exact commands that would be sent, so nothing rides on the
    assumption that a value renders to one plain token.
    """
    if not all(_is_read_only(command) for command in plan.restore):
        return False
    commands = [step.command or "" for step in plan.steps if step.kind == "command"]
    if kind == READ_ONLY:
        return bool(commands) and all(_is_read_only(command) for command in commands)
    index = 1 if commands and commands[0] == "end" else 0
    if index >= len(commands) or commands[index] not in _ENTER_CONFIG:
        return False
    body = commands[index + 1 :]
    if body and body[-1] == "end":
        body = body[:-1]
    return bool(body) and all(_is_config_line(command) for command in body)


def plan_digest(definition: SnippetDefinition, plan: RenderedPlan) -> str:
    """A digest of the exact rendered plan: every step in order, the restore
    commands and the rendered variable values."""
    payload = {
        "id": definition.id,
        "revision": definition.revision,
        "steps": [[step.index, step.kind, step.command, step.seconds, step.when_mode] for step in plan.steps],
        "restore": list(plan.restore),
        "values": {name: str(value) for name, value in plan.values.items()},
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def plan_effects(plan: RenderedPlan) -> list[str]:
    """What the person reads before deciding: every command exactly as it is
    sent, in order, and what the run does around them."""
    effects = [
        "Takes exclusive control of the node's console until the run ends; keystrokes from an open "
        "browser console on it are dropped meanwhile."
    ]
    for step in plan.steps:
        if step.kind == "wait":
            effects.append(f"Waits {step.seconds} second{'s' if step.seconds != 1 else ''}.")
        else:
            effects.append(step.command or "")
    if plan.restore:
        effects.append("Restores afterwards: " + "; ".join(plan.restore) + ".")
    else:
        effects.append("Restores nothing afterwards.")
    effects.append("Changes only the running configuration; nothing is saved to the startup configuration.")
    return effects


def _last_shown_line(session: RecordingSession) -> str:
    """The console's last line as a screen shows it.

    A prompt is never terminated, so it is the text after the last line
    break. Output that *ends* with a line break — a banner — leaves that
    text empty; the line above is what the screen shows last.
    """
    text = clean_console_text(session.console_tail)
    head, _, last = text.rpartition("\n")
    return last if last.strip() else head.rpartition("\n")[2]


def _at_startup_banner(session: RecordingSession) -> bool:
    """Whether the console sits at the IOS post-boot banner, the one line
    RETURN is sent for: no command line is being edited there."""
    return IOS_STARTUP_BANNER.fullmatch(_last_shown_line(session)) is not None


# ---------------------------------------------------------------------------
# Targets, attachments, approvals
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Target:
    lab_file: Path
    lab_id: str
    lab_data: Mapping[str, Any]
    node_id: int
    console: str
    username: str
    node: dict[str, Any]
    host: str
    port: int
    runtime_lab_id: str
    lab_name: str


def node_identity(node: Mapping[str, Any]) -> tuple:
    """The fields that tell a node from a later one that reused its id
    (the same fields ``routers.labs._node_identity`` compares)."""
    extras = node.get("extras") if isinstance(node.get("extras"), dict) else {}
    return (node.get("type"), node.get("template"), node.get("uuid") or extras.get("uuid"))


def lab_revision(data: Mapping[str, Any]) -> int:
    """The lab file's machine-owned revision (``routers.labs._lab_revision``)."""
    meta = data.get("meta")
    if not isinstance(meta, dict):
        return 0
    try:
        return int(meta.get("revision") or 0)
    except (TypeError, ValueError):
        return 0


@dataclass
class _ConsoleAttachment:
    """The relay and its loopback client, closed exactly once by :meth:`aclose`."""

    service: "LabConsoleAutomationService"
    target: _Target
    session: RecordingSession
    generation: str = ""
    writer: Any = None
    drain: asyncio.Task | None = None
    bytes_seen: int = 0
    closed: bool = False
    owner: object | None = None

    async def aclose(self) -> None:
        """Close the loopback client and the relay. Idempotent."""
        if self.closed:
            return
        self.closed = True
        if self.owner is not None:
            self.session.release_console(self.owner)
            self.owner = None
        if self.drain is not None:
            self.drain.cancel()
        try:
            if self.writer is not None:
                try:
                    self.writer.close()
                except Exception:  # noqa: BLE001 — closing must never fail the cleanup
                    pass
                # Let the relay end as it does for a browser that disconnects.
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._await_closed(), CLOSE_TIMEOUT)
        finally:
            try:
                await asyncio.wait_for(self.session.close(), CLOSE_TIMEOUT)
            except Exception:  # noqa: BLE001 — reported, never raised: cleanup runs in a finally
                _logger.warning("headless console %s: the relay did not close cleanly", self.session.session_id, exc_info=True)
            finally:
                self.service._active.pop(self.session.session_id, None)

    async def _await_closed(self) -> None:
        while self.session.status()["console_active"]:
            await asyncio.sleep(POLL)
        await asyncio.sleep(2 * POLL)


@dataclass(kw_only=True)
class AttachedConsole(_ConsoleAttachment):
    """A headless relay prepared for a rendered snippet plan."""

    definition: SnippetDefinition
    kind: str
    plan: RenderedPlan
    revision: object
    wake: str | None = None


_Attachment = TypeVar("_Attachment", bound=_ConsoleAttachment)


@dataclass
class _Active:
    username: str
    attached: _ConsoleAttachment
    run_id: str | None = None
    task: asyncio.Task | None = None


@dataclass
class ConfigApproval:
    """One reviewed configuration write request and everything it is bound to."""

    id: str
    state: str
    actor: str
    credential_id: str
    credential_name: str
    lab: str
    lab_id: str
    lab_name: str
    revision: int
    console: str
    node: dict[str, Any]
    node_identity: tuple
    snippet_id: str
    snippet_name: str
    snippet_revision: str
    variables: dict[str, Any]
    digest: str
    effects: list[str]
    created_at: float
    expires_at: float
    decision: dict[str, Any] | None = None
    stale_reason: str | None = None
    finished_at: float | None = None
    run_id: str | None = None
    apply_body: dict[str, Any] | None = None

    def public(self) -> dict[str, Any]:
        """The JSON shape, with the outcome of an applied write."""
        outcome = (self.apply_body or {}).get("outcome") if self.state == "applied" else None
        return {
            "id": self.id,
            "operation": "console_config",
            "state": self.state,
            "actor": self.actor,
            "credential_id": self.credential_id,
            "credential_name": self.credential_name,
            "lab": self.lab,
            "lab_id": self.lab_id,
            "lab_name": self.lab_name,
            "revision": self.revision,
            "console": self.console,
            "node": dict(self.node),
            "snippet": {"id": self.snippet_id, "name": self.snippet_name, "revision": self.snippet_revision},
            "variables": dict(self.variables),
            "plan_digest": self.digest,
            "effects": list(self.effects),
            "created_at": _iso(self.created_at),
            "expires_at": _iso(self.expires_at),
            "decision": dict(self.decision) if self.decision else None,
            "stale_reason": self.stale_reason,
            "outcome": outcome,
        }


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


_Reader = Callable[[], dict[str, Any] | None]


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


async def audit_start(run: Mapping[str, Any], actor: str, context: Mapping[str, Any]) -> None:
    """Record accepted work without sending commands, variables or output to the audit log."""
    from app.services import audit_service

    await audit_service.record(
        "snippet.run", actor=actor, **{key: value for key, value in context.items() if key != "detail"},
        detail={
            **dict(context.get("detail") or {}), "headless": True,
            "run_id": run["id"], "snippet_name": run["snippet_name"],
            "revision": run["snippet_revision"], "step_count": run["step_count"],
        },
    )


class LabConsoleAutomationService:
    """Headless attachments on the existing relay and snippet engine, and
    the reviewed approvals that configuration writes need."""

    #: Extra seconds a run may take beyond its own limits before its
    #: attachment gives up on it (a view whose runs back out after a failure).
    finish_slack = 0.0

    def __init__(self, *, runner: SnippetRunService | None = None, recorder: ConsoleRecordingService | None = None) -> None:
        # Injected once by tests; production resolves the process singletons
        # on every call so the router's own lookups stay overridable.
        self._runner_service = runner
        self._recorder_service = recorder
        self._active: dict[str, _Active] = {}
        self._pending: dict[tuple[str, int], str] = {}
        self._approvals: dict[str, ConfigApproval] = {}

    # -- collaborators -----------------------------------------------------

    def _runner(self) -> SnippetRunService:
        return self._runner_service if self._runner_service is not None else get_snippet_runner()

    def _recorder(self) -> ConsoleRecordingService:
        return self._recorder_service if self._recorder_service is not None else get_console_recorder()

    def active_count(self, username: str | None = None) -> int:
        """Live headless attachments — one actor's, or everyone's."""
        return sum(1 for active in self._active.values() if username is None or active.username == username) + sum(
            1 for actor in self._pending.values() if username is None or actor == username
        )

    def snippet_revision(self, snippet_id: str) -> str | None:
        """The current revision of a valid definition, or ``None``. Reads no console."""
        definition = getattr(self._runner().definitions().find(snippet_id), "definition", None)
        return definition.revision if definition is not None else None

    # -- capability --------------------------------------------------------

    def capability(
        self, *, lab_file: Path, lab_id: str, lab_data: Mapping[str, Any], node_id: int, console: str, username: str
    ) -> dict[str, Any]:
        """What the node's console may run headlessly. Reports no endpoint.

        ``reason`` is the first unmet precondition, or ``None``. ``snippets``
        lists the read-only definitions with their revision;
        ``config_snippets`` the ids of configuration-write definitions, which
        run only under an approval. ``busy`` says a browser console is open
        on this console.
        """
        answer: dict[str, Any] = {
            "enabled": bool(get_settings().CONSOLE_SNIPPETS_ENABLED),
            "supported": False,
            "reason": None,
            "running": False,
            "console_type": None,
            "snippets": [],
            "config_snippets": [],
            "busy": False,
        }
        if not answer["enabled"]:
            return {**answer, "reason": "feature_disabled"}
        try:
            target = self._target(lab_file, lab_id, lab_data, node_id, console, username)
        except SnippetStartError as exc:
            return {**answer, "reason": exc.reason}
        answer.update(supported=True, running=True, console_type="telnet")
        runner = self._runner()
        for definition in runner._applicable(target.node, console, runner.definitions()):
            kind = classify_definition(definition)
            if kind == READ_ONLY:
                answer["snippets"].append({**definition.summary(), "headless": READ_ONLY})
            elif kind == CONFIG_WRITE:
                answer["config_snippets"].append(definition.id)
        if not answer["snippets"] and not answer["config_snippets"]:
            answer.update(supported=False, reason="snippet_unsupported")
        answer["busy"] = self._recorder().endpoint_attached(target.host, target.port) is not None
        return answer

    # -- shared preflight ---------------------------------------------------

    def _target(
        self, lab_file: Path, lab_id: str, lab_data: Mapping[str, Any], node_id: int, console: str, username: str,
        *, require_running: bool = True, require_snippet: bool = True,
    ) -> _Target:
        """Resolve the node and its loopback console endpoint, or refuse.

        Every precondition that needs no attachment is checked here, in the
        order the module docstring lists, so an attachment and an approval
        request refuse for the same reasons. Without ``require_running`` the
        runtime is not asked: an approval can be requested for a node that is
        started later, and the attach re-checks everything. A probe skips
        snippet discovery with ``require_snippet=False``.
        """
        if not get_settings().CONSOLE_SNIPPETS_ENABLED:
            raise HeadlessRefusal("feature_disabled")
        runner = self._runner()
        try:
            node = runner._node(lab_data, node_id)
        except KeyError:
            raise HeadlessRefusal("node_missing") from None
        runtime_lab_id = str(lab_data.get("id") or lab_id)
        # Before anything asks for a console: a node another host owns is
        # never reached from here, and its console would be asked of the cluster.
        runtime = NodeRuntimeService()
        if runtime.remote_placement(runtime_lab_id, node_id) is not None:
            raise HeadlessRefusal("node_not_local")
        lab_name = str((lab_data.get("meta") or {}).get("name") or lab_file.stem)
        common: dict[str, Any] = dict(
            lab_file=lab_file, lab_id=lab_id, lab_data=lab_data, node_id=node_id, console=console,
            username=username, node=node, runtime_lab_id=runtime_lab_id, lab_name=lab_name,
        )
        if not require_running:
            if str(node.get("console") or "telnet") != "telnet":
                raise HeadlessRefusal("console_not_telnet")
            if console == "second" and not node.get("second_console"):
                raise HeadlessRefusal("console_unavailable")
            return _Target(host=RELAY_LISTEN_HOST, port=0, **common)
        if require_snippet:
            summary = runner.eligible(
                lab_file=lab_file, lab_id=lab_id, lab_data=lab_data, node_id=node_id, console=console,
                username=username, recorder=self._recorder(), library=runner.definitions(),
            )
            if summary["reason"] is not None:
                # For a named snippet, an empty console list means ineligible.
                raise HeadlessRefusal("snippet_ineligible" if summary["reason"] == "no_snippets" else summary["reason"])
        elif not runtime.is_node_running(runtime_lab_id, node_id):
            raise HeadlessRefusal("node_stopped")
        info = runner._console_info(lab_data, node_id, console) or {}
        if not require_snippet:
            if not info:
                raise HeadlessRefusal("console_unavailable")
            if info["console"] != "telnet":
                raise HeadlessRefusal("console_not_telnet")
        host, port = str(info.get("host") or ""), int(info.get("port") or 0)
        if host not in LOOPBACK_HOSTS or not 0 < port < 65536:
            raise HeadlessRefusal("console_not_local")
        return _Target(host=host, port=port, **common)

    def _definition(
        self, target: _Target, snippet_id: str, kinds: tuple[str, ...], *, builtin_only: bool = False
    ) -> tuple[SnippetDefinition, str]:
        """The image-matched definition with ``snippet_id`` and its
        headless kind, or the refusal that says why not."""
        runner = self._runner()
        library = runner.definitions()
        record = library.find(snippet_id)
        if builtin_only and getattr(record, "source", None) != BUILTIN:
            raise HeadlessRefusal("export_unavailable")
        found = next((item for item in runner._applicable(target.node, target.console, library) if item.id == snippet_id), None)
        if found is None:
            raise SnippetStartError(
                "snippet_ineligible", runner._ineligible(target.console, snippet_id, library), code=404
            )
        kind = classify_definition(found)
        if kind is None:
            raise HeadlessRefusal("snippet_unsupported")
        if kind not in kinds:
            # A configuration write through a read-only operation, or the reverse.
            raise HeadlessRefusal("approval_required" if kind == CONFIG_WRITE else "not_a_config_write")
        return found, kind

    def _plan(
        self, target: _Target, snippet_id: str, revision: object, variables: object, kinds: tuple[str, ...],
        *, builtin_only: bool = False,
    ) -> tuple[SnippetDefinition, str, RenderedPlan]:
        definition, kind = self._definition(target, snippet_id, kinds, builtin_only=builtin_only)
        plan = SnippetRunService._render(definition, revision, variables)
        if not classify_plan(kind, plan):
            raise HeadlessRefusal("snippet_unsupported")
        return definition, kind, plan

    def _check_active(self, username: str) -> None:
        if self.active_count(username) >= MAX_ACTIVE_PER_ACTOR:
            raise HeadlessRefusal("console_busy", _MESSAGES["console_busy_actor"])
        if self.active_count() >= MAX_ACTIVE:
            raise HeadlessRefusal("console_busy", _MESSAGES["console_busy_global"])

    # -- attachment ---------------------------------------------------------

    async def attach(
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
        kinds: tuple[str, ...] = (READ_ONLY,),
        builtin_only: bool = False,
    ) -> AttachedConsole:
        """Resolve, render, then attach to the node's console headlessly.

        Returns with the console at a verified idle prompt and nothing sent
        except at most one wake keystroke. On any refusal the attachment is
        closed again; nothing stays open. ``builtin_only`` restricts the run
        to a shipped definition (the export operation).
        """
        target = self._target(lab_file, lab_id, lab_data, node_id, console, username)
        definition, kind, plan = self._plan(target, snippet_id, revision, variables, kinds, builtin_only=builtin_only)

        def make_attachment(session: RecordingSession) -> AttachedConsole:
            return AttachedConsole(
                service=self, target=target, session=session, definition=definition, kind=kind, plan=plan, revision=revision,
            )

        return await self._attach_relay(target, make_attachment, prepare=self._arm)

    async def attach_for_probe(self, target: _Target) -> _ConsoleAttachment:
        """Lease the target relay without arming it or sending any keystrokes."""
        return await self._attach_relay(target, lambda session: _ConsoleAttachment(self, target, session))

    async def _attach_relay(
        self, target: _Target, make_attachment: Callable[[RecordingSession], _Attachment], *,
        prepare: Callable[[_Attachment], Awaitable[None]] | None = None,
    ) -> _Attachment:
        """Reserve the endpoint until the session is registered, then connect and take input."""
        recorder = self._recorder()
        endpoint = (target.host, target.port)
        if (endpoint in self._pending
                or any((active.attached.target.host, active.attached.target.port) == endpoint
                       for active in self._active.values())
                or recorder.endpoint_attached(*endpoint) is not None):
            raise HeadlessRefusal("console_busy", _MESSAGES["console_busy_browser"])
        self._check_active(target.username)
        self._pending[endpoint] = target.username
        try:
            session = await recorder.start_session(
                lab_id=target.lab_id, lab_file=target.lab_file, lab_name=target.lab_name, node_id=target.node_id,
                node_name=str(target.node.get("name") or f"node-{target.node_id}"), target_host=target.host,
                target_port=target.port, username=target.username, mode=target.console, listen_host=RELAY_LISTEN_HOST,
                attachment=secrets.token_hex(16), headless=True,
            )
            if session is None:
                raise HeadlessRefusal("console_unavailable", "The console relay is not available on this instance.")
            attached = make_attachment(session)
            self._active[session.session_id] = _Active(username=target.username, attached=attached)
        finally:
            self._pending.pop(endpoint, None)
        try:
            try:
                reader, writer = await asyncio.wait_for(
                    telnetlib3.open_connection(host=RELAY_LISTEN_HOST, port=session.listen_port, term="xterm"),
                    ATTACH_TIMEOUT,
                )
            except (TimeoutError, OSError) as exc:
                raise HeadlessRefusal("console_unreachable") from exc
            attached.writer = writer
            attached.drain = asyncio.create_task(self._drain(reader, attached))
            await self._await_ready(attached)
            owner = object()
            if recorder.endpoint_attached(*endpoint, exclude=session) is not None or not session.acquire_console(owner):
                raise HeadlessRefusal("console_busy", _MESSAGES["console_busy_browser"])
            attached.owner = owner
            if prepare is not None:
                await prepare(attached)
            generation = NodeRuntimeService().runtime_generation(target.runtime_lab_id, target.node_id)
            if generation is None:
                raise HeadlessRefusal("node_stopped")
            attached.generation = generation
        except BaseException:
            await attached.aclose()
            raise
        return attached

    async def _drain(self, reader: Any, attached: _ConsoleAttachment) -> None:
        """Read the relay's output so it never blocks on an unread client.

        Nothing is kept: the run's own stream observes the same output. Only
        a byte count remains, for the log line.
        """
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    return
                attached.bytes_seen += len(data)
        except (ConnectionError, OSError):
            return

    @staticmethod
    async def _quiet(session: RecordingSession, settle: float, window: float) -> None:
        """Let the console settle: return once it has been quiet for
        ``settle`` seconds, or when ``window`` seconds have passed."""
        loop = asyncio.get_running_loop()
        window = max(window, 0.0)
        deadline = loop.time() + window
        await asyncio.sleep(min(settle, window))
        while loop.time() < deadline:
            age = session.console_output_age
            if age is None or age >= settle:
                return
            await asyncio.sleep(min(POLL, max(deadline - loop.time(), 0.0)))

    @staticmethod
    async def _await_ready(attached: _ConsoleAttachment) -> None:
        session = attached.session
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ATTACH_TIMEOUT
        while not session.ready:
            if not session.status()["console_active"]:
                raise HeadlessRefusal("console_unreachable")
            if loop.time() >= deadline:
                raise HeadlessRefusal("console_unreachable")
            await asyncio.sleep(POLL)

    @staticmethod
    def _classify(session: RecordingSession, matcher: ConsoleMatcher, *, config_write: bool = False) -> str | None:
        """The mode of the console's quiet tail line, or ``None`` when it is
        not a recognized prompt. Refuses login, user-EXEC and paging without
        sending anything, exactly as the engine would."""
        if session.console_input_pending:
            return None
        kind = matcher.classify(tail_line(session.console_tail) or "", prefer_modes=config_write)
        if kind == "pager":
            raise HeadlessRefusal("unexpected_paging")
        if kind == "login":
            raise HeadlessRefusal("login_required")
        if kind == "exec":
            raise HeadlessRefusal("privilege_required")
        return kind

    async def _arm(self, attached: AttachedConsole) -> None:
        """Bring the console to a verified idle prompt with at most one wake.

        The engine never probes a console a person may be typing on. Here the
        attachment is exclusive, but the device may still hold a line from an
        earlier session, so no *command* is ever sent before a prompt is
        verified. Only when the quiet tail shows no recognized prompt is one
        wake keystroke sent — never RETURN, unless the tail is exactly the
        IOS post-boot banner — so a half-typed line is discarded instead of
        submitted. The console then has ``PROMPT_TIMEOUT`` to settle at a
        recognized prompt; anything else is refused.
        """
        session, definition = attached.session, attached.definition
        matcher = ConsoleMatcher.for_definition(definition)
        settle = max(definition.limits.settle_seconds, MIN_SETTLE)
        await self._quiet(session, settle, INITIAL_WINDOW)
        if self._classify(session, matcher, config_write=attached.kind == CONFIG_WRITE) is not None:
            return
        attached.wake = WAKE_RETURN if _at_startup_banner(session) else WAKE_INTERRUPT
        if self._recorder().endpoint_attached(
            attached.target.host, attached.target.port, exclude=session,
        ) is not None:
            raise HeadlessRefusal("console_busy", _MESSAGES["console_busy_browser"])
        try:
            await asyncio.wait_for(session.send_console(attached.owner, attached.wake), SEND_TIMEOUT)
        except Exception as exc:
            raise HeadlessRefusal("console_unreachable") from exc
        loop = asyncio.get_running_loop()
        deadline = loop.time() + PROMPT_TIMEOUT
        while True:
            await self._quiet(session, settle, max(deadline - loop.time(), 0.0))
            if self._classify(session, matcher, config_write=attached.kind == CONFIG_WRITE) is not None:
                return
            if loop.time() >= deadline:
                raise HeadlessRefusal("console_not_idle")
            await asyncio.sleep(POLL)

    # -- running -------------------------------------------------------------

    def start(
        self, attached: AttachedConsole, *, audit: Mapping[str, Any], lease_owner: str | None = LEASE_SNIPPET,
    ) -> dict[str, Any]:
        """Start the snippet run on the attachment through the engine.

        Synchronous like the engine's own start: the attachment sits at a
        verified prompt and nothing can slip in between. A background task
        then waits for the run and closes the attachment when it ends. On a
        refusal the caller must close the attachment.
        """
        target = attached.target
        if self._recorder().endpoint_attached(target.host, target.port, exclude=attached.session) is not None:
            raise HeadlessRefusal("console_busy", _MESSAGES["console_busy_browser"])
        if attached.owner is not None:
            attached.session.release_console(attached.owner)
            attached.owner = None
        record = self._runner().start(
            lab_file=target.lab_file, lab_id=target.lab_id, lab_data=target.lab_data, node_id=target.node_id,
            console=target.console, username=target.username, snippet_id=attached.definition.id,
            revision=attached.revision, variables=dict(attached.plan.values),
            console_session=attached.session.session_id, runtime_generation=attached.generation,
            recorder=self._recorder(), audit=dict(audit), headless=True, config_write=attached.kind == CONFIG_WRITE,
            lease_owner=lease_owner,
        )
        active = self._active.get(attached.session.session_id)
        if active is not None:
            active.run_id = record["id"]
            active.task = asyncio.get_running_loop().create_task(self._finish(active))
        return record

    async def _finish(self, active: _Active) -> None:
        """Wait for the run, bounded by the definition's own limits, then
        always close the attachment."""
        attached = active.attached
        run_id = active.run_id
        try:
            if run_id is not None and isinstance(attached, AttachedConsole):
                runner = self._runner()
                task = runner.run_task(lab_file=attached.target.lab_file, lab_id=attached.target.lab_id, run_id=run_id)
                if task is not None:
                    limit = (attached.definition.limits.run_timeout + RESTORE_TIMEOUT + FINISH_SLACK
                             + self.finish_slack)
                    with suppress(TimeoutError):
                        await asyncio.wait_for(asyncio.shield(task), limit)
                    if not task.done():
                        _logger.warning("headless run %s did not end in time; cancelling it", run_id)
                        runner.cancel(lab_file=attached.target.lab_file, lab_id=attached.target.lab_id, run_id=run_id)
                        with suppress(TimeoutError):
                            await asyncio.wait_for(asyncio.shield(task), CLOSE_TIMEOUT)
        except Exception:  # noqa: BLE001 — the attachment must close whatever happened
            _logger.exception("headless run %s: waiting failed", run_id)
        finally:
            await attached.aclose()
        _logger.info("headless run %s finished; attachment closed after %d console bytes", run_id, attached.bytes_seen)

    async def wait(self, *, lab_file: Path, lab_id: str, run_id: str, wait_seconds: float) -> dict[str, Any]:
        """The run's outcome, waiting up to ``wait_seconds`` for it to end.

        ``outcome`` is ``pending`` while the run is still going: the caller
        can come back with the run id. Once the run has ended, the relay is
        closed before the answer is built, so a run that follows right after
        never meets a leftover attachment on the console.
        """
        task = self._runner().run_task(lab_file=lab_file, lab_id=lab_id, run_id=run_id)
        if task is not None and wait_seconds > 0:
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), wait_seconds)
        if task is None or task.done():
            await self._closed(lab_file=lab_file, lab_id=lab_id, run_id=run_id)
        return self.outcome(lab_file=lab_file, lab_id=lab_id, run_id=run_id)

    async def _closed(self, *, lab_file: Path, lab_id: str, run_id: str) -> None:
        """Wait for the attachment of an ended run to finish closing."""
        active = next((item for item in self._active.values() if item.run_id == run_id), None)
        if active is None or active.task is None:
            return
        with suppress(TimeoutError, Exception):
            await asyncio.wait_for(asyncio.shield(active.task), CLOSE_TIMEOUT + FINISH_SLACK)

    def outcome(self, *, lab_file: Path, lab_id: str, run_id: str) -> dict[str, Any]:
        """The run record with its outcome and the head of every capture."""
        runner = self._runner()
        record = runner.get_run(lab_file=lab_file, lab_id=lab_id, run_id=run_id)
        status = record.get("status")
        outcome = "pending" if status == STATUS_RUNNING else "success" if status == STATUS_SUCCEEDED else "fail"
        captures: list[dict[str, Any]] = []
        budget = INLINE_CAPTURE_BYTES
        for item in record.get("artifacts") or []:
            name = str(item.get("name"))
            if budget <= 0:
                captures.append({"name": name, "text": "", "truncated": True, "size": item.get("size")})
                continue
            try:
                path = runner.artifact_path(lab_file=lab_file, lab_id=lab_id, run_id=run_id, name=name)
                with path.open("rb") as handle:
                    raw = handle.read(budget + 1)
            except (OSError, ValueError):
                continue
            text = raw[:budget]
            budget -= len(text)
            captures.append({
                "name": name, "text": text.decode("utf-8", errors="replace"),
                "truncated": len(raw) > len(text), "size": item.get("size"),
            })
        return {"outcome": outcome, "run": record, "captures": captures}

    def cancel_all(self) -> None:
        """End every headless run (backend shutdown)."""
        for active in list(self._active.values()):
            if active.run_id is not None:
                self._runner().cancel(
                    lab_file=active.attached.target.lab_file, lab_id=active.attached.target.lab_id, run_id=active.run_id
                )

    # -- approvals for configuration writes -----------------------------------

    def request_config(
        self,
        *,
        lab_path: str,
        lab_file: Path,
        lab_id: str,
        lab_data: Mapping[str, Any],
        node_id: int,
        console: str,
        username: str,
        snippet_id: str,
        revision: object,
        variables: object,
        credential_id: str,
        credential_name: str,
    ) -> dict[str, Any]:
        """Draft an approval for exactly this rendered plan. Touches no console.

        The node need not be running yet; everything else an attach would
        check is checked here, so the person reads what can actually run.
        """
        target = self._target(lab_file, lab_id, lab_data, node_id, console, username, require_running=False)
        definition, kind, plan = self._plan(target, snippet_id, revision, variables, (CONFIG_WRITE,))
        node = target.node
        now = time.time()
        approval = ConfigApproval(
            id=secrets.token_urlsafe(24), state="pending", actor=username, credential_id=credential_id,
            credential_name=credential_name, lab=lab_path, lab_id=lab_id, lab_name=target.lab_name,
            revision=lab_revision(lab_data), console=console,
            node={
                "id": node_id, "name": str(node.get("name") or f"node-{node_id}"), "type": str(node.get("type") or ""),
                "template": str(node.get("template") or ""), "image": str(node.get("image") or ""),
            },
            node_identity=node_identity(node), snippet_id=definition.id, snippet_name=definition.name,
            snippet_revision=definition.revision, variables=dict(plan.values), digest=plan_digest(definition, plan),
            effects=plan_effects(plan), created_at=now, expires_at=now + APPROVAL_TTL_SECONDS,
        )
        try:
            self._add_approval(approval)
        except ApprovalsFull:
            raise HeadlessRefusal("approvals_full") from None
        return approval.public()

    def _add_approval(self, approval: ConfigApproval) -> None:
        self._expire_approvals()
        while len(self._approvals) >= MAX_APPROVALS:
            oldest = next((key for key, item in self._approvals.items() if item.finished_at is not None), None)
            if oldest is None:
                raise ApprovalsFull
            del self._approvals[oldest]
        self._approvals[approval.id] = approval

    def _expire_approvals(self) -> None:
        now = time.time()
        for key, approval in list(self._approvals.items()):
            if approval.finished_at is not None and now - approval.finished_at > RETENTION_SECONDS:
                del self._approvals[key]
            elif approval.finished_at is None and approval.state in ("pending", "approved") and now > approval.expires_at:
                approval.state, approval.finished_at = "expired", now

    def _approval_for(self, approval_id: str, *, username: str | None = None, credential_id: str | None = None) -> ConfigApproval:
        """One approval for its token (``credential_id``) or its account's
        signed-in session (``username``); refused for anyone else."""
        approval = self._approvals.get(approval_id) if APPROVAL_ID_RE.fullmatch(approval_id or "") else None
        allowed = approval is not None and (
            approval.credential_id == credential_id if credential_id is not None
            else username is not None and approval.actor == username
        )
        if not allowed:
            raise HeadlessRefusal("approval_unknown")
        self._expire_approvals()
        return approval

    def get_approval(self, approval_id: str, *, username: str | None = None, credential_id: str | None = None) -> dict[str, Any]:
        return self._approval_for(approval_id, username=username, credential_id=credential_id).public()

    def approval_lab(self, approval_id: str, *, username: str) -> str:
        """The lab path (leading slash) of one of ``username``'s approvals.

        The decision route reads the lab the approval names only after this
        ownership check, so one account's decision can never read another's.
        """
        return self._approval_for(approval_id, username=username).lab

    def approvals_for(self, username: str) -> list[dict[str, Any]]:
        """The signed-in user's approvals: waiting first, soonest to expire."""
        self._expire_approvals()
        approvals = [item for item in self._approvals.values() if item.actor == username]
        approvals.sort(
            key=lambda item: (item.state != "pending", item.expires_at if item.state == "pending" else -(item.finished_at or 0))
        )
        return [item.public() for item in approvals[:LIST_LIMIT]]

    def _binding_problem(self, approval: ConfigApproval, lab_data: Mapping[str, Any]) -> str | None:
        """Why the lab is no longer what the person approved, or ``None``."""
        if str(lab_data.get("id") or "").strip() != approval.lab_id:
            return "lab_identity"
        if lab_revision(lab_data) != approval.revision:
            return "revision"
        node = (lab_data.get("nodes") or {}).get(str(approval.node["id"]))
        if not isinstance(node, dict):
            return "node_missing"
        if node_identity(node) != approval.node_identity or str(node.get("name") or "") != approval.node["name"]:
            return "node_changed"
        runner = self._runner()
        library = runner.definitions()
        definition = getattr(library.find(approval.snippet_id), "definition", None)
        if definition is None or definition.revision != approval.snippet_revision:
            return "snippet_changed"
        if all(item.id != approval.snippet_id for item in runner._applicable(node, approval.console, library)):
            return "image_mismatch"
        try:
            plan = SnippetRunService._render(definition, approval.snippet_revision, approval.variables)
        except SnippetStartError:
            return "plan_changed"
        if plan_digest(definition, plan) != approval.digest or not classify_plan(CONFIG_WRITE, plan):
            return "plan_changed"
        return None

    def _binding_now(self, approval: ConfigApproval, read_lab: _Reader) -> str | None:
        try:
            lab_data = read_lab()
        except Exception:  # noqa: BLE001 — an unreadable lab is a stale approval, never a crash
            lab_data = None
        return "lab_unreadable" if lab_data is None else self._binding_problem(approval, lab_data)

    def decide(
        self, approval_id: str, *, username: str, approve: bool, note: str, read_lab: _Reader
    ) -> tuple[dict[str, Any], str | None]:
        """Approve or deny a waiting request of the signed-in account.

        Returns the approval and the stale reason when approving found the
        lab no longer what was requested (the approval is then ``stale``).
        """
        approval = self._approval_for(approval_id, username=username)
        if approval.state != "pending":
            raise HeadlessRefusal("approval_not_pending")
        decision = {"approve": bool(approve), "by": username, "at": _iso(time.time()), "note": note}
        approval.decision = decision
        problem = self._binding_now(approval, read_lab) if approve else None
        if problem is not None:
            approval.stale_reason = problem
            approval.state, approval.finished_at = "stale", time.time()
            return approval.public(), problem
        approval.state, approval.finished_at = ("approved", None) if approve else ("denied", time.time())
        return approval.public(), None

    async def apply_config(
        self,
        *,
        approval_id: str,
        lab_path: str,
        lab_file: Path,
        username: str,
        credential_id: str,
        wait_seconds: float,
        audit: Mapping[str, Any],
        read_lab: _Reader,
    ) -> dict[str, Any]:
        """Run the approved plan once, as the credential that requested it.

        The whole binding is re-checked before the attachment and again right
        before the first guest write. The approval is single-use; a repeated
        apply replays the recorded outcome. When the caller stops waiting
        before the run ends, the approval is settled once the run does.
        """
        approval = self._approval_for(approval_id, credential_id=credential_id)
        if approval.actor != username:
            raise HeadlessRefusal("approval_forbidden")
        if approval.lab != lab_path:
            raise HeadlessRefusal("approval_lab_mismatch", data={"lab": approval.lab})
        state = approval.state
        if state == "applying":
            raise HeadlessRefusal("approval_busy")
        if state == "applied":
            return {**(approval.apply_body or {"outcome": "fail"}), "replayed": True}
        if state in ("pending", "denied", "expired", "stale"):
            raise HeadlessRefusal(
                f"approval_{state}", None, data={"reason": approval.stale_reason} if state == "stale" else None
            )
        approval.state = "applying"
        try:
            problem = self._binding_now(approval, read_lab)
            if problem is not None:
                await self._stale(approval, problem, audit)
                raise HeadlessRefusal(
                    "approval_stale",
                    "The lab changed after this configuration write was requested and approved, so nothing was "
                    "written. Request a new approval.",
                    data={"reason": problem, "approval_id": approval.id},
                )
            lab_data = read_lab() or {}
            attached = await self.attach(
                lab_file=lab_file, lab_id=approval.lab_id, lab_data=lab_data, node_id=approval.node["id"],
                console=approval.console, username=username, snippet_id=approval.snippet_id,
                revision=approval.snippet_revision, variables=approval.variables, kinds=(CONFIG_WRITE,),
            )
        except BaseException:
            if approval.state == "applying":
                approval.state = "approved"
            raise
        try:
            # The lab and approval may have changed while attaching.
            if time.time() >= approval.expires_at:
                approval.state, approval.finished_at = "expired", time.time()
                raise HeadlessRefusal("approval_expired")
            problem = self._binding_now(approval, read_lab)
            if problem is not None:
                await self._stale(approval, problem, audit)
                raise HeadlessRefusal(
                    "approval_stale",
                    "The lab changed after this configuration write was requested and approved, so nothing was "
                    "written. Request a new approval.",
                    data={"reason": problem, "approval_id": approval.id},
                )
            record = self.start(attached, audit=audit)
        except BaseException:
            await attached.aclose()
            if approval.state == "applying":
                approval.state = "approved"
            raise
        approval.run_id = record["id"]
        # Schedule outcome collection before a disconnected caller can cancel its wait.
        active = next((item for item in self._active.values() if item.run_id == record["id"]), None)
        if active is not None and active.task is not None:
            asyncio.get_running_loop().create_task(self._settle_after(active, approval, audit))
        await audit_start(record, username, audit)
        result = await self.wait(lab_file=lab_file, lab_id=approval.lab_id, run_id=record["id"], wait_seconds=wait_seconds)
        if result["outcome"] != "pending":
            await self._settle(approval, result, audit)
        return {**result, "replayed": False}

    async def _settle_after(self, active: _Active, approval: ConfigApproval, audit: Mapping[str, Any]) -> None:
        """Settle a pending apply once its run has ended and the attachment closed."""
        if active.task is not None:
            with suppress(Exception):
                await asyncio.shield(active.task)
        run_id = approval.run_id
        if run_id is None:
            return
        try:
            result = self.outcome(lab_file=active.attached.target.lab_file, lab_id=active.attached.target.lab_id, run_id=run_id)
        except Exception:  # noqa: BLE001
            _logger.exception("console approval %s: could not read the run outcome", approval.id)
            return
        await self._settle(approval, result, audit)

    async def _settle(self, approval: ConfigApproval, result: dict[str, Any], audit: Mapping[str, Any]) -> None:
        if approval.state != "applying":
            return
        approval.state, approval.finished_at = "applied", time.time()
        approval.apply_body = dict(result)
        await self._audit("console_approval.applied", approval, audit, {"outcome": result["outcome"]})

    async def _stale(self, approval: ConfigApproval, problem: str, audit: Mapping[str, Any]) -> None:
        approval.state, approval.finished_at = "stale", time.time()
        approval.stale_reason = problem
        await self._audit("console_approval.stale", approval, audit, {"reason": problem})

    @staticmethod
    async def _audit(event: str, approval: ConfigApproval, audit: Mapping[str, Any], detail: Mapping[str, Any]) -> None:
        from app.services import audit_service

        context = dict(audit)
        merged = {**(context.pop("detail", None) or {}), **dict(detail)}
        try:
            await audit_service.record(
                event, actor=approval.actor, **context,
                detail={
                    "approval_id": approval.id, "credential_id": approval.credential_id,
                    "snippet_id": approval.snippet_id, "revision": approval.snippet_revision, **merged,
                },
            )
        except Exception:  # noqa: BLE001 — the audit writer must never fail the operation
            _logger.exception("console approval %s: audit write failed", approval.id)


_service: LabConsoleAutomationService | None = None


def get_console_automation() -> LabConsoleAutomationService:
    """The process-wide service (relays and runs are process-wide too)."""
    global _service
    if _service is None:
        _service = LabConsoleAutomationService()
    return _service
