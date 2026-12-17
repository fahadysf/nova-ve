# Copyright (c) 2026 Fahad Yousuf
# SPDX-License-Identifier: Apache-2.0

"""Template-aware startup configuration (#438): read it, and save it under review.

The guest's own saved configuration is authoritative. nova-ve keeps no copy of
its own and injects none at boot, so both workflows go to the device console
through the headless relay and the snippet engine
(:mod:`app.services.lab_console_automation`):

* **read** runs ``show running-config`` and ``show startup-config`` in one
  exclusive attachment and reports the two separately, with a digest each and
  whether they match;
* **save** makes the *reviewed* running configuration the startup
  configuration. A token requests an approval from a completed read; the
  account's signed-in user reads the startup → running changes and decides; the
  token applies it once. Applying reads the running configuration again and
  writes nothing unless it still is what was reviewed, then runs the one write
  command and reads both back to verify what was saved.

Startup configuration uses the fixed commands below on the declared template
family with an image matching the startup recipe. No request carries a command, an endpoint or configuration text. To put
new lines into the startup configuration, change the running configuration
through the reviewed console configuration write first, then read and save.

Configuration text reaches the run captures, the read answer and the approval's
review lines (the owning account and the requesting token only); audit events
carry ids, digests, counts and statuses.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import logging
import re
import secrets
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Mapping

from app.config import get_settings
from app.services.console_recording import recording_lab_id
from app.services.console_snippets import (
    DISPATCH_NOT_SENT,
    RESTORE_TIMEOUT,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    SnippetRunService,
    SnippetStartError,
)
from app.services.lab_console_automation import (
    CLOSE_TIMEOUT,
    FINISH_SLACK,
    READ_ONLY,
    AttachedConsole,
    HeadlessRefusal,
    LabConsoleAutomationService,
    audit_start,
    get_console_automation,
    lab_revision,
    node_identity,
)
from app.services.snippet_definitions import RenderedPlan, SnippetDefinition, parse_snippet_definition
from app.services.snippet_library import BUILTIN
from app.services.template_service import TemplateService

_logger = logging.getLogger("nova-ve.lab_startup_config")

# ---------------------------------------------------------------------------
# Template capability: explicitly declared, nothing inferred from a guest
# ---------------------------------------------------------------------------

PROFILE_ID = "cisco-iosxe-csr"
SUPPORTED_TYPE = "qemu"
SUPPORTED_TEMPLATES = frozenset({"csr", "csr1000v", "csr1000vng"})
CONSOLE = "primary"

READ_SNIPPET_ID = "nova-startup-config-read"
SAVE_SNIPPET_ID = "nova-startup-config-save"
SAVE_COMMAND = "write memory"
RUNNING_CAPTURE = "running-config"
STARTUP_CAPTURE = "startup-config"

_CAPTURES = f"""\
  - command: show running-config
    capture: {RUNNING_CAPTURE}
    ends_with: '^end$'
  - command: show startup-config
    capture: {STARTUP_CAPTURE}
    ends_with: '^end$'
"""


def _definition(snippet_id: str, name: str, description: str, steps: str) -> SnippetDefinition:
    # The console profile of the shipped ``ios-running-config`` recipe.
    return parse_snippet_definition(f"""\
version: 1
id: {snippet_id}
name: {name}
description: {description}
console: {CONSOLE}
images:
  - csr1000v*
prompt: '(?m)^[A-Za-z0-9_.-]+#[ \\t]*$'
modes:
  exec: '(?m)^[A-Za-z0-9_.-]+>[ \\t]*$'
  config: '(?m)^[A-Za-z0-9_.-]+\\(config(-[A-Za-z0-9_-]+)?\\)#?[ \\t]*$'
  login: '(?im)^[ \\t]*(username|user name|password|login)[^\\n]*:[ \\t]*$'
errors:
  - '(?m)^[ \\t]*% .*$'
pager: '(?im)^[ \\t]*--more.*$'
limits:
  step_timeout: 60
  run_timeout: 240
  max_output_bytes: 1048576
steps:
  - command: end
    when_mode: config
  - command: terminal length 0
{steps}restore:
  - command: terminal length 24
    label: terminal length
""")


#: Private to this workflow: not in the snippet library, so neither the browser
#: runner nor the general headless routes can name them.
DEFINITIONS: dict[str, SnippetDefinition] = {
    READ_SNIPPET_ID: _definition(
        READ_SNIPPET_ID, "Running and startup configuration",
        "Reads the running and the saved startup configuration.", _CAPTURES,
    ),
    SAVE_SNIPPET_ID: _definition(
        SAVE_SNIPPET_ID, "Save startup configuration",
        "Saves the running configuration as the startup configuration and reads both back.",
        f"  - command: {SAVE_COMMAND}\n" + _CAPTURES,
    ),
}

# Bounds.
CONTENT_LIMIT = 64 * 1024
CAPTURE_LIMIT = 1024 * 1024 + 1024
DIFF_MAX_LINES = 200
DIFF_MAX_BYTES = 16 * 1024
DIFF_LINE_MAX = 256
READ_FRESH_SECONDS = 600
APPROVAL_TTL_SECONDS = 600
RETENTION_SECONDS = 3600
MAX_APPROVALS = 100
LIST_LIMIT = 50
APPROVAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,80}$")

SEMANTICS = {
    "authority": "The saved startup configuration on the node's disk is what the node boots from. "
                 "nova-ve stores and injects no startup configuration of its own.",
    "read": "Reports the running and the startup configuration separately.",
    "set": "Saves the reviewed running configuration as the startup configuration. "
           "Arbitrary startup configuration text cannot be written.",
    "wipe": "Wiping the node discards its disk and with it the saved startup configuration. "
            "Platform-held configuration backups survive wipe unless explicitly purged.",
}

_MESSAGES: dict[str, tuple[int, str]] = {
    "startup_config_unsupported": (
        422, "Startup configuration is not supported for this node's template and image."),
    "read_unknown": (404, "No such startup configuration read of yours for this node."),
    "read_not_successful": (409, "That read did not complete successfully. Read the configuration again."),
    "read_expired": (409, "That read is too old to review. Read the configuration again."),
    "read_stale": (409, "The node changed after that read. Read the configuration again."),
    "already_in_sync": (409, "The startup configuration already matches the running configuration."),
    "approvals_full": (503, "Too many startup configuration approvals are waiting. Retry shortly."),
    "approval_unknown": (404, "No such approval for this credential."),
    "approval_forbidden": (403, "This approval belongs to another account."),
    "approval_lab_mismatch": (409, "The approval was requested for another lab."),
    "approval_busy": (409, "This save is being applied. Read the approval for its outcome."),
    "approval_pending": (409, "The save is still waiting for the account's signed-in user."),
    "approval_denied": (409, "The account's signed-in user denied this save."),
    "approval_expired": (409, "The approval expired. Request a new one."),
    "approval_not_pending": (409, "This approval was already decided or is no longer waiting."),
    "approval_stale": (
        409, "The node changed after this save was requested, so nothing was written. "
             "Read the configuration and request a new approval."),
    "credential_revoked": (403, "The requesting credential is no longer allowed to do this. Nothing was written."),
    "guard_failed": (
        409, "The running configuration could not be re-read, so nothing was written. The approval is still valid."),
    "console_busy": (409, "Another console took the node's console. Nothing was written."),
}


class StartupRefusal(HeadlessRefusal):
    """A refused startup configuration operation, in the headless refusal shape."""

    def __init__(self, reason: str, *, data: Mapping[str, Any] | None = None) -> None:
        code, message = _MESSAGES[reason]
        super().__init__(reason, message, code=code, data=data)


def supports(node: Mapping[str, Any]) -> bool:
    """Whether this node's server-side template and image are declared here."""
    return (
        str(node.get("type") or "") == SUPPORTED_TYPE
        and str(node.get("template") or "") in SUPPORTED_TEMPLATES
        and DEFINITIONS[READ_SNIPPET_ID].matches_image(node.get("image"))
    )


# ---------------------------------------------------------------------------
# Comparing configurations
# ---------------------------------------------------------------------------

# Lines the device prints about a configuration rather than as part of it.
_HEADER = re.compile(
    r"(?:Building configuration\.\.\."
    r"|Current configuration\s*:\s*\d+ bytes"
    r"|Using \d+ out of \d+ bytes(?:, uncompressed size = \d+ bytes)?"
    r"|! (?:Last configuration change|NVRAM config last updated|No configuration change since).*"
    r"|!"
    r"|)"
)
_VOLATILE_BODY = re.compile(r"ntp clock-period \d+")


def normalize_config(text: str) -> str:
    """The configuration without the device's preamble and clock noise.

    Only the leading size/timestamp/comment lines and ``ntp clock-period`` are
    dropped; every other line, blank or not, stays as the device printed it.
    """
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    start = 0
    while start < len(lines) and _HEADER.fullmatch(lines[start]):
        start += 1
    body = [line for line in lines[start:] if not _VOLATILE_BODY.fullmatch(line)]
    while body and not body[-1]:
        body.pop()
    return "\n".join(body) + "\n"


def config_digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(normalize_config(text).encode("utf-8")).hexdigest()


def config_diff(startup: str, running: str) -> dict[str, Any]:
    """The bounded changes saving would make: startup → running."""
    raw = difflib.unified_diff(
        normalize_config(startup).split("\n"), normalize_config(running).split("\n"),
        "startup-config", "running-config", n=2, lineterm="",
    )
    lines: list[str] = []
    size = added = removed = 0
    truncated = False
    for index, line in enumerate(raw):
        if index < 2:  # the two file name lines
            continue
        added += line.startswith("+")
        removed += line.startswith("-")
        if len(line) > DIFF_LINE_MAX:
            line, truncated = line[:DIFF_LINE_MAX] + "…", True
        size += len(line.encode("utf-8")) + 1
        if len(lines) >= DIFF_MAX_LINES or size > DIFF_MAX_BYTES:
            truncated = True
            continue
        lines.append(line)
    return {"lines": lines, "added": added, "removed": removed, "truncated": truncated}


def _source(text: str | None) -> dict[str, Any] | None:
    if text is None:
        return None
    raw = text.encode("utf-8")
    return {
        "digest": config_digest(text), "bytes": len(raw), "lines": len(text.splitlines()),
        "content": raw[:CONTENT_LIMIT].decode("utf-8", errors="ignore"), "truncated": len(raw) > CONTENT_LIMIT,
    }


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _age(finished_at: object) -> float | None:
    try:
        return time.time() - datetime.fromisoformat(str(finished_at).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# The engine and the attachment, limited to the two definitions above
# ---------------------------------------------------------------------------


class _Library:
    def find(self, snippet_id: str) -> Any:
        definition = DEFINITIONS.get(snippet_id)
        if definition is None:
            return None
        return SimpleNamespace(definition=definition, source=BUILTIN, path=Path(f"{snippet_id}.yml"))


class _StartupRunner(SnippetRunService):
    """The run engine seeing only this module's definitions.

    It *shares* the process runner's live-run table, so run limits, history,
    cancel and shutdown treat these runs exactly like every other run.
    """

    def __init__(self, base: SnippetRunService) -> None:
        super().__init__(library=_Library())
        self.base = base
        self._runs = base._runs

    @staticmethod
    def _offered(
        node: Mapping[str, Any], console: str, library: Any,
    ) -> list[tuple[SnippetDefinition, list[str]]]:
        if console != CONSOLE or not supports(node):
            return []
        return [(definition, []) for definition in DEFINITIONS.values()]


class _StartupAutomation(LabConsoleAutomationService):
    """Headless attachments for this workflow, sharing the process service's
    attachment table (concurrency limits and console exclusivity).

    A *held* attachment stays open when its run ends, so the guard read and the
    write that depends on it use one connection to the console.
    """

    def __init__(self, base: LabConsoleAutomationService) -> None:
        super().__init__()
        self.base = base
        self._active = base._active
        self._pending = base._pending
        self._view: _StartupRunner | None = None
        self.held: set[str] = set()

    def _runner(self) -> SnippetRunService:
        runner = self.base._runner()
        if self._view is None or self._view.base is not runner:
            self._view = _StartupRunner(runner)
        return self._view

    def _recorder(self):
        return self.base._recorder()

    def _plan(
        self, target: Any, snippet_id: str, revision: object, variables: object, kinds: tuple[str, ...],
        *, builtin_only: bool = False,
    ) -> tuple[SnippetDefinition, str, RenderedPlan]:
        # The general grammar refuses ``write memory``; these two fixed
        # definitions are the whole vocabulary of this service.
        definition = DEFINITIONS[snippet_id]
        return definition, READ_ONLY, SnippetRunService._render(definition, revision, variables)

    async def _finish(self, active: Any) -> None:
        attached = active.attached
        if attached.session.session_id not in self.held:
            await super()._finish(active)
            return
        runner = self._runner()
        where = {"lab_file": attached.target.lab_file, "lab_id": attached.target.lab_id, "run_id": active.run_id}
        task = runner.run_task(**where)
        if task is None:
            return
        limit = attached.definition.limits.run_timeout + RESTORE_TIMEOUT + FINISH_SLACK
        with suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), limit)
        if not task.done():
            runner.cancel(**where)
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), CLOSE_TIMEOUT)


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------


@dataclass
class StartupApproval:
    """One reviewed save request and everything it is bound to."""

    id: str
    state: str
    actor: str
    credential_id: str
    credential_name: str
    lab: str
    lab_id: str
    lab_name: str
    revision: int
    node: dict[str, Any]
    node_identity: tuple
    read_run_id: str
    running_digest: str
    startup_digest: str
    diff: dict[str, Any]
    effects: list[str]
    created_at: float
    expires_at: float
    decision: dict[str, Any] | None = None
    stale_reason: str | None = None
    finished_at: float | None = None
    run_id: str | None = None
    result: dict[str, Any] | None = None

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "operation": "startup_config_save",
            "state": self.state,
            "actor": self.actor,
            "credential_id": self.credential_id,
            "credential_name": self.credential_name,
            "lab": self.lab,
            "lab_id": self.lab_id,
            "lab_name": self.lab_name,
            "revision": self.revision,
            "console": CONSOLE,
            "node": dict(self.node),
            "profile": PROFILE_ID,
            "read_run_id": self.read_run_id,
            "running_digest": self.running_digest,
            "startup_digest": self.startup_digest,
            "diff": {**self.diff, "lines": list(self.diff["lines"])},
            "effects": list(self.effects),
            "created_at": _iso(self.created_at),
            "expires_at": _iso(self.expires_at),
            "decision": dict(self.decision) if self.decision else None,
            "stale_reason": self.stale_reason,
            "run_id": self.run_id,
            "result": dict(self.result) if self.result else None,
        }


def _effects(diff: Mapping[str, Any], running_digest: str, read_run_id: str) -> list[str]:
    """Everything the person reads before deciding, including the changes."""
    effects = [
        "Takes exclusive control of the node's console while it works; keystrokes from an open browser "
        "console on it are dropped meanwhile.",
        f"Reads the running configuration again and writes nothing unless it still is {running_digest}.",
        f"Runs `{SAVE_COMMAND}`: the node's saved startup configuration is replaced by the running "
        "configuration, and the node boots from it next time. The previous startup configuration is not backed up.",
        "Reads both configurations back to verify what was saved.",
        f"Changes from the saved startup configuration: {diff['added']} lines added, {diff['removed']} removed.",
        *diff["lines"],
    ]
    if diff["truncated"]:
        effects.append(
            "The list of changes above is cut off. Review the complete running-config and startup-config "
            f"captures of console run {read_run_id} before approving."
        )
    return effects


_Reader = Callable[[], "dict[str, Any] | None"]
#: Re-checks the requesting credential; ``None`` while it may still write.
_Authorize = Callable[[], Awaitable["str | None"]]


class StartupConfigService:
    """Startup configuration reads, and the reviewed saves."""

    def __init__(self, automation: LabConsoleAutomationService | None = None) -> None:
        self._base = automation
        self._view: _StartupAutomation | None = None
        self._approvals: dict[str, StartupApproval] = {}
        self._tasks: set[asyncio.Task] = set()

    def automation(self) -> _StartupAutomation:
        base = self._base if self._base is not None else get_console_automation()
        if self._view is None or self._view.base is not base:
            self._view = _StartupAutomation(base)
        return self._view

    @staticmethod
    def _node(lab_data: Mapping[str, Any], node_id: int) -> dict[str, Any]:
        node = (lab_data.get("nodes") or {}).get(str(node_id))
        if not isinstance(node, dict):
            raise HeadlessRefusal("node_missing")
        return node

    def _supported_node(self, lab_data: Mapping[str, Any], node_id: int) -> dict[str, Any]:
        node = self._node(lab_data, node_id)
        if not get_settings().CONSOLE_SNIPPETS_ENABLED:
            raise HeadlessRefusal("feature_disabled")
        if not supports(node):
            raise StartupRefusal("startup_config_unsupported")
        return node

    # -- capability and reading -----------------------------------------------

    def capability(
        self, *, lab_file: Path, lab_id: str, lab_data: Mapping[str, Any], node_id: int, username: str
    ) -> dict[str, Any]:
        """What this node supports. Reads no console and reports no endpoint."""
        node = self._node(lab_data, node_id)
        enabled = bool(get_settings().CONSOLE_SNIPPETS_ENABLED)
        supported = supports(node)
        axes = TemplateService().config_capabilities_for_node(node)
        answer: dict[str, Any] = {
            "enabled": enabled, "supported": supported, "reason": None, "ready": False, "busy": False,
            "template": str(node.get("template") or ""), "profile": PROFILE_ID if supported else None,
            "operations": ["read", "save_running_as_startup"] if supported else [],
            "semantics": dict(SEMANTICS),
            "config": axes.as_dict(),
            "config_reasons": {
                "save": "save_not_declared" if axes.save == "none" else None,
                "snapshot": "snapshot_not_declared" if axes.snapshot == "none" else None,
                "checkpoint": (
                    "checkpoint_engine_pending" if axes.checkpoint == "none"
                    else "checkpoint_not_implemented"
                ),
            },
        }
        if not enabled:
            return {**answer, "reason": "feature_disabled"}
        if not supported:
            return {**answer, "reason": "startup_config_unsupported"}
        automation = self.automation()
        try:
            target = automation._target(lab_file, lab_id, lab_data, node_id, CONSOLE, username)
        except SnippetStartError as exc:
            return {**answer, "reason": exc.reason}
        answer["ready"] = True
        answer["busy"] = automation._recorder().endpoint_attached(target.host, target.port) is not None
        return answer

    async def _attach(
        self, *, lab_file: Path, lab_id: str, lab_data: Mapping[str, Any], node_id: int, username: str
    ) -> AttachedConsole:
        return await self.automation().attach(
            lab_file=lab_file, lab_id=lab_id, lab_data=lab_data, node_id=node_id, console=CONSOLE,
            username=username, snippet_id=READ_SNIPPET_ID, revision=DEFINITIONS[READ_SNIPPET_ID].revision,
            variables={},
        )

    async def read(
        self, *, lab_file: Path, lab_id: str, lab_data: Mapping[str, Any], node_id: int, username: str,
        wait_seconds: float, audit: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Read both configurations. A caller that stops waiting comes back
        with the run id (:meth:`report`)."""
        self._supported_node(lab_data, node_id)
        attached = await self._attach(
            lab_file=lab_file, lab_id=lab_id, lab_data=lab_data, node_id=node_id, username=username,
        )
        automation = self.automation()
        try:
            record = automation.start(attached, audit=audit)
        except BaseException:
            await attached.aclose()
            raise
        await audit_start(record, username, audit)
        await automation.wait(lab_file=lab_file, lab_id=lab_id, run_id=record["id"], wait_seconds=wait_seconds)
        return self.report(
            lab_file=lab_file, lab_id=lab_id, node_id=node_id, username=username, run_id=record["id"],
        )

    def _read_record(
        self, *, lab_file: Path, lab_id: str, node_id: int, username: str, run_id: str
    ) -> dict[str, Any]:
        try:
            record = self.automation()._runner().get_run(lab_file=lab_file, lab_id=lab_id, run_id=run_id)
        except (OSError, ValueError):
            raise StartupRefusal("read_unknown") from None
        if (record.get("snippet_id") != READ_SNIPPET_ID or record.get("actor") != username
                or record.get("node_id") != node_id or record.get("lab_id") != lab_id):
            raise StartupRefusal("read_unknown")
        return record

    def _capture(self, lab_file: Path, lab_id: str, run_id: str, name: str) -> str | None:
        """One published capture in full (the engine bounds its size)."""
        try:
            path = self.automation()._runner().artifact_path(
                lab_file=lab_file, lab_id=lab_id, run_id=run_id, name=name
            )
            with path.open("rb") as handle:
                raw = handle.read(CAPTURE_LIMIT + 1)
        except (OSError, ValueError):
            return None
        return None if len(raw) > CAPTURE_LIMIT else raw.decode("utf-8", errors="replace")

    def report(
        self, *, lab_file: Path, lab_id: str, node_id: int, username: str, run_id: str
    ) -> dict[str, Any]:
        """One read's outcome. ``running``/``startup`` are ``None`` when that
        configuration was not captured; nothing is guessed about the guest."""
        record = self._read_record(
            lab_file=lab_file, lab_id=lab_id, node_id=node_id, username=username, run_id=run_id
        )
        status = record.get("status")
        running = _source(self._capture(lab_file, lab_id, run_id, RUNNING_CAPTURE))
        startup = _source(self._capture(lab_file, lab_id, run_id, STARTUP_CAPTURE))
        return {
            "outcome": "pending" if status == STATUS_RUNNING else "success" if status == STATUS_SUCCEEDED else "fail",
            "run_id": run_id, "node_id": node_id, "profile": PROFILE_ID, "status": status,
            "reason": record.get("reason"), "message": record.get("message"),
            "finished_at": record.get("finished_at"), "running": running, "startup": startup,
            "in_sync": running["digest"] == startup["digest"] if running and startup else None,
        }

    # -- approvals ---------------------------------------------------------------

    def request_save(
        self, *, lab_path: str, lab_file: Path, lab_id: str, lab_data: Mapping[str, Any], node_id: int,
        username: str, read_run_id: str, credential_id: str, credential_name: str,
    ) -> dict[str, Any]:
        """Draft an approval to save exactly what a completed read showed as
        running. Touches no console."""
        node = self._supported_node(lab_data, node_id)
        record = self._read_record(
            lab_file=lab_file, lab_id=lab_id, node_id=node_id, username=username, run_id=read_run_id
        )
        if record.get("status") != STATUS_SUCCEEDED:
            raise StartupRefusal("read_not_successful")
        age = _age(record.get("finished_at"))
        if age is None or age > READ_FRESH_SECONDS:
            raise StartupRefusal("read_expired")
        name = str(node.get("name") or f"node-{node_id}")
        if record.get("node_name") != name:
            raise StartupRefusal("read_stale")
        running = self._capture(lab_file, lab_id, read_run_id, RUNNING_CAPTURE)
        startup = self._capture(lab_file, lab_id, read_run_id, STARTUP_CAPTURE)
        if running is None or startup is None:
            raise StartupRefusal("read_not_successful")
        running_digest, startup_digest = config_digest(running), config_digest(startup)
        if running_digest == startup_digest:
            raise StartupRefusal("already_in_sync")
        diff = config_diff(startup, running)
        now = time.time()
        approval = StartupApproval(
            id=secrets.token_urlsafe(24), state="pending", actor=username, credential_id=credential_id,
            credential_name=credential_name, lab=lab_path, lab_id=lab_id,
            lab_name=str((lab_data.get("meta") or {}).get("name") or lab_file.stem),
            revision=lab_revision(lab_data),
            node={
                "id": node_id, "name": name, "type": str(node.get("type") or ""),
                "template": str(node.get("template") or ""), "image": str(node.get("image") or ""),
            },
            node_identity=node_identity(node), read_run_id=read_run_id, running_digest=running_digest,
            startup_digest=startup_digest, diff=diff,
            effects=_effects(diff, running_digest, read_run_id),
            created_at=now, expires_at=now + APPROVAL_TTL_SECONDS,
        )
        self._expire()
        while len(self._approvals) >= MAX_APPROVALS:
            oldest = next((key for key, item in self._approvals.items() if item.finished_at is not None), None)
            if oldest is None:
                raise StartupRefusal("approvals_full")
            del self._approvals[oldest]
        self._approvals[approval.id] = approval
        return approval.public()

    def _expire(self) -> None:
        now = time.time()
        for key, approval in list(self._approvals.items()):
            if approval.finished_at is not None and now - approval.finished_at > RETENTION_SECONDS:
                del self._approvals[key]
            elif approval.state in ("pending", "approved") and now > approval.expires_at:
                approval.state, approval.finished_at = "expired", now

    def _approval_for(
        self, approval_id: str, *, username: str | None = None, credential_id: str | None = None
    ) -> StartupApproval:
        """One approval for its token or its account's signed-in session."""
        approval = self._approvals.get(approval_id) if APPROVAL_ID_RE.fullmatch(approval_id or "") else None
        allowed = approval is not None and (
            approval.credential_id == credential_id if credential_id is not None
            else username is not None and approval.actor == username
        )
        if not allowed:
            raise StartupRefusal("approval_unknown")
        self._expire()
        return approval

    def get_approval(
        self, approval_id: str, *, username: str | None = None, credential_id: str | None = None
    ) -> dict[str, Any]:
        return self._approval_for(approval_id, username=username, credential_id=credential_id).public()

    def approvals_for(self, username: str) -> list[dict[str, Any]]:
        """The signed-in user's approvals: waiting first, soonest to expire."""
        self._expire()
        approvals = [item for item in self._approvals.values() if item.actor == username]
        approvals.sort(key=lambda item: (
            item.state != "pending", item.expires_at if item.state == "pending" else -(item.finished_at or 0),
        ))
        return [item.public() for item in approvals[:LIST_LIMIT]]

    @staticmethod
    def _binding_problem(approval: StartupApproval, read_lab: _Reader) -> str | None:
        """Why the node is no longer what the person reviewed, or ``None``."""
        try:
            lab_data = read_lab()
        except Exception:  # noqa: BLE001 — an unreadable lab is a stale approval
            lab_data = None
        if lab_data is None:
            return "lab_unreadable"
        # A lab without an id of its own is bound by its file name.
        if recording_lab_id(Path(approval.lab), lab_data) != approval.lab_id:
            return "lab_identity"
        if lab_revision(lab_data) != approval.revision:
            return "revision"
        node = (lab_data.get("nodes") or {}).get(str(approval.node["id"]))
        if not isinstance(node, dict):
            return "node_missing"
        if (node_identity(node) != approval.node_identity
                or str(node.get("name") or f"node-{approval.node['id']}") != approval.node["name"]
                or str(node.get("image") or "") != approval.node["image"]):
            return "node_changed"
        if not supports(node):
            return "template_changed"
        return None

    def decide(
        self, approval_id: str, *, username: str, approve: bool, note: str, read_lab: _Reader
    ) -> tuple[dict[str, Any], str | None]:
        """Approve or deny a waiting request of the signed-in account."""
        approval = self._approval_for(approval_id, username=username)
        if approval.state != "pending":
            raise StartupRefusal("approval_not_pending")
        approval.decision = {"approve": bool(approve), "by": username, "at": _iso(time.time()), "note": note}
        problem = self._binding_problem(approval, read_lab) if approve else None
        if problem is not None:
            approval.stale_reason = problem
            approval.state, approval.finished_at = "stale", time.time()
            return approval.public(), problem
        approval.state, approval.finished_at = ("approved", None) if approve else ("denied", time.time())
        return approval.public(), None

    # -- applying ------------------------------------------------------------------

    async def apply(
        self, *, approval_id: str, lab_path: str, lab_file: Path, username: str, credential_id: str,
        wait_seconds: float, audit: Mapping[str, Any], read_lab: _Reader, authorize: _Authorize,
    ) -> dict[str, Any]:
        """Apply an approved save once, as the credential that requested it.

        The work runs as its own task, so a lost response neither interrupts it
        nor repeats it: the approval keeps the result and a repeated apply
        replays it. A refusal before the write leaves the approval usable,
        unless what was reviewed changed (``stale``) or it expired.
        """
        approval = self._approval_for(approval_id, credential_id=credential_id)
        if approval.actor != username:
            raise StartupRefusal("approval_forbidden")
        if approval.lab != lab_path:
            raise StartupRefusal("approval_lab_mismatch", data={"lab": approval.lab})
        if approval.state == "applying":
            raise StartupRefusal("approval_busy")
        if approval.state == "applied":
            return {**(approval.result or {}), "replayed": True}
        if approval.state != "approved":
            raise StartupRefusal(
                f"approval_{approval.state}",
                data={"reason": approval.stale_reason} if approval.state == "stale" else None,
            )
        approval.state = "applying"
        task = asyncio.get_running_loop().create_task(
            self._apply(approval, lab_file, dict(audit), read_lab, authorize)
        )
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        done, _ = await asyncio.wait({task}, timeout=wait_seconds)
        if not done:
            return {"outcome": "pending", "approval_id": approval.id, "replayed": False}
        return {**task.result(), "replayed": False}

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()  # retrieved even when no caller is waiting any more
        if error is not None and not isinstance(error, SnippetStartError):
            _logger.error("startup configuration save failed unexpectedly", exc_info=error)

    async def drain(self) -> None:
        """Wait for every save in flight."""
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def wait_for_saves(self, timeout: float) -> None:
        """Allow in-flight saves to finish before their console is closed."""
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=timeout)

    async def _check_current(
        self, approval: StartupApproval, read_lab: _Reader, authorize: _Authorize, audit: Mapping[str, Any]
    ) -> None:
        """Refuse unless credential, approval and node are all still good."""
        denial = await authorize()
        if denial is not None:
            raise StartupRefusal("credential_revoked", data={"reason": denial})
        if time.time() >= approval.expires_at:
            approval.state, approval.finished_at = "expired", time.time()
            raise StartupRefusal("approval_expired")
        problem = self._binding_problem(approval, read_lab)
        if problem is not None:
            await self._stale(approval, problem, audit)

    async def _stale(self, approval: StartupApproval, problem: str, audit: Mapping[str, Any]) -> None:
        """Retire the approval and refuse."""
        approval.state, approval.finished_at = "stale", time.time()
        approval.stale_reason = problem
        await self._audit("startup_config_approval.stale", approval, audit, {"reason": problem})
        raise StartupRefusal("approval_stale", data={"reason": problem, "approval_id": approval.id})

    async def _await_run(self, lab_file: Path, lab_id: str, run_id: str, snippet_id: str) -> dict[str, Any]:
        limit = DEFINITIONS[snippet_id].limits.run_timeout + RESTORE_TIMEOUT + FINISH_SLACK + CLOSE_TIMEOUT
        result = await self.automation().wait(lab_file=lab_file, lab_id=lab_id, run_id=run_id, wait_seconds=limit)
        return result["run"]

    async def _apply(
        self, approval: StartupApproval, lab_file: Path, audit: dict[str, Any], read_lab: _Reader,
        authorize: _Authorize,
    ) -> dict[str, Any]:
        automation = self.automation()
        attached: AttachedConsole | None = None
        try:
            await self._check_current(approval, read_lab, authorize, audit)
            attached = await self._attach(
                lab_file=lab_file, lab_id=approval.lab_id, lab_data=read_lab() or {},
                node_id=approval.node["id"], username=approval.actor,
            )
            automation.held.add(attached.session.session_id)
            # 1. The guard: what would be saved must still be what was reviewed.
            guard = automation.start(attached, audit=audit)
            await audit_start(guard, approval.actor, audit)
            run = await self._await_run(lab_file, approval.lab_id, guard["id"], READ_SNIPPET_ID)
            running = self._capture(lab_file, approval.lab_id, guard["id"], RUNNING_CAPTURE)
            if run.get("status") != STATUS_SUCCEEDED or running is None:
                raise StartupRefusal("guard_failed", data={"reason": run.get("reason"), "run_id": guard["id"]})
            if config_digest(running) != approval.running_digest:
                await self._stale(approval, "running_config_changed", audit)
            await self._check_current(approval, read_lab, authorize, audit)
            # 2. The write, on the same connection. No await between the last
            # check's return and the run taking the console.
            owner = object()
            if not attached.session.acquire_console(owner):
                raise StartupRefusal("console_busy")
            attached.owner = owner
            definition = DEFINITIONS[SAVE_SNIPPET_ID]
            attached.definition = definition
            attached.revision = definition.revision
            attached.plan = SnippetRunService._render(definition, definition.revision, {})
            save = automation.start(attached, audit=audit)
            # From here the approval is spent, whatever happens.
            approval.run_id = save["id"]
            await audit_start(save, approval.actor, audit)
            await self._await_run(lab_file, approval.lab_id, save["id"], SAVE_SNIPPET_ID)
            result = self._verify(approval, lab_file, save["id"])
            await self._settle(approval, result, audit)
            return result
        finally:
            try:
                if approval.state == "applying":
                    if approval.run_id is None:
                        approval.state = "approved"  # nothing was written
                    else:
                        await self._settle(approval, self._unconfirmed(approval), audit)
            finally:
                if attached is not None:
                    automation.held.discard(attached.session.session_id)
                    await attached.aclose()

    @staticmethod
    def _unconfirmed(approval: StartupApproval) -> dict[str, Any]:
        return {
            "outcome": "fail", "approval_id": approval.id, "run_id": approval.run_id,
            "startup_state": "unconfirmed", "reason": "interrupted",
            "message": "The save was interrupted. Read the configuration to see what the node holds.",
            "running_digest": None, "startup_digest": None, "in_sync": None,
        }

    def _verify(self, approval: StartupApproval, lab_file: Path, run_id: str) -> dict[str, Any]:
        """What the device shows after the write; success means the saved
        startup configuration is exactly the reviewed one."""
        run = self.automation()._runner().get_run(lab_file=lab_file, lab_id=approval.lab_id, run_id=run_id)
        running = self._capture(lab_file, approval.lab_id, run_id, RUNNING_CAPTURE)
        startup = self._capture(lab_file, approval.lab_id, run_id, STARTUP_CAPTURE)
        running_digest = config_digest(running) if running is not None else None
        startup_digest = config_digest(startup) if startup is not None else None
        write_index = next(
            step.index for step in DEFINITIONS[SAVE_SNIPPET_ID].steps if step.command == SAVE_COMMAND
        )
        sent = next((entry for entry in run.get("sent") or [] if entry.get("index") == write_index), None)
        dispatched = sent is not None and sent.get("status") != DISPATCH_NOT_SENT
        succeeded = run.get("status") == STATUS_SUCCEEDED
        reason, message = run.get("reason"), run.get("message")
        if not dispatched:
            # Matching digests here would not be this run's doing.
            state = "not_written"
        elif startup_digest == approval.running_digest:
            state = "saved"
        elif startup_digest is not None and succeeded:
            state = "differs"
            reason = "saved_content_differs"
            message = ("The node's startup configuration is not the reviewed one; the running configuration "
                       "may have changed during the save. Read it and review again.")
        else:
            state = "unconfirmed"
        return {
            "outcome": "success" if state == "saved" and succeeded else "fail",
            "approval_id": approval.id, "run_id": run_id, "startup_state": state, "reason": reason,
            "message": message, "running_digest": running_digest, "startup_digest": startup_digest,
            "in_sync": running_digest == startup_digest if running_digest and startup_digest else None,
        }

    async def _settle(self, approval: StartupApproval, result: dict[str, Any], audit: Mapping[str, Any]) -> None:
        if approval.state != "applying":
            return
        approval.state, approval.finished_at = "applied", time.time()
        approval.result = dict(result)
        await self._audit(
            "startup_config_approval.applied", approval, audit,
            {"outcome": result["outcome"], "startup_state": result["startup_state"], "run_id": result["run_id"]},
        )

    @staticmethod
    async def _audit(
        event: str, approval: StartupApproval, audit: Mapping[str, Any], detail: Mapping[str, Any]
    ) -> None:
        from app.services import audit_service

        context = dict(audit)
        merged = {**(context.pop("detail", None) or {}), **dict(detail)}
        try:
            await audit_service.record(
                event, actor=approval.actor, **context,
                detail={
                    "approval_id": approval.id, "credential_id": approval.credential_id,
                    "running_digest": approval.running_digest, **merged,
                },
            )
        except Exception:  # noqa: BLE001 — the audit writer must never fail the operation
            _logger.exception("startup approval %s: audit write failed", approval.id)


_service: StartupConfigService | None = None


def get_startup_config() -> StartupConfigService:
    """The process-wide service (approvals and relays are process-wide)."""
    global _service
    if _service is None:
        _service = StartupConfigService()
    return _service
