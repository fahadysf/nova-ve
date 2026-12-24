# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Console commands and console sign-in for the lab assistant (#561).

Routes live under ``/api/labs`` and must be included BEFORE ``labs.router``
(like the headless console routes): the suffixes below would otherwise be
swallowed by the lab catch-all. The module does not mount itself; ``main.py``
includes it.

* ``POST …/console/commands`` runs up to ten commands on a node's console. The
  node's console profile classifies each one; only ``read_only`` and
  ``diagnostic`` commands may run here, and a command of any other class
  refuses the whole request before anything is sent.
* ``GET …/console/screen`` reads the tail of the caller's own open console.
* ``GET …/console/profile`` tells what the node's console profile allows.
* ``POST …/console/stop`` stops the assistant run that holds the node's
  console (#611): its user or an administrator, signed-in session only.
* ``GET/PUT/DELETE …/console-login`` manage the node's saved console sign-in.
  Values are write-only: ``GET`` reports which fields are saved, never what
  they are, and ``PUT``/``DELETE`` need a signed-in session.

All routes need the lab and the HTML5 console entitlement: the commands drive
the same console the built-in console does. Audit events carry ids and counts,
never commands, output or sign-in values.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.dependencies import get_current_user
from app.openapi import COMMON_RESPONSES
from app.routers.labs import LAB_ACCESS
from app.routers.lab_console_automation import (
    _failure,
    _html5_denied,
    _lab,
    _node,
)
from app.config import get_settings
from app.schemas.user import UserRead
from app.services import audit_service, console_logins, console_profiles
from app.services.console_recording import recording_lab_id
from app.services.lab_assistant import lab_assistant
from app.services.lab_console_automation import node_identity
from app.services.lab_console_commands import (
    MAX_COMMANDS,
    NO_PROFILE_READ_NOTE,
    ConsoleCommandError,
    get_console_command_service,
    text_console,
)

_logger = logging.getLogger("nova-ve.lab_console_commands")

router = APIRouter(prefix="/api/labs", tags=["labs"], responses=COMMON_RESPONSES)

# The classes this API lets run. Configuration is never one of them.
ALLOWED_CLASSES = (console_profiles.READ_ONLY, console_profiles.DIAGNOSTIC)
MAX_COMMAND_CHARS = 256
MAX_LOGIN_CHARS = console_logins.MAX_VALUE_CHARS
_PRINTABLE = r"^[\x20-\x7e]*$"

_NODE_MISSING = "Node does not exist."
_SESSION_REQUIRED = "A console sign-in is managed by a signed-in user; a personal access token cannot change it."
_NO_NODE_IDENTITY = "This node has no stored identity yet, so a console sign-in cannot be saved for it."

# Commands tried against a profile to show what it allows: what a person
# might type. Only those the profile really classes read-only or diagnostic
# are listed.
_EXAMPLES = (
    "show version", "show ip interface brief", "show interfaces", "show ip route", "show vrrp", "show vrrp brief",
    "show running-config", "show configuration commands", "show log",
    "ping 10.0.0.1", "ping 10.0.0.1 repeat 3", "ping 10.0.0.1 count 3", "traceroute 10.0.0.1",
)
# Platforms whose command syntax the list above does not fit, by profile id.
_PLATFORM_EXAMPLES = {
    "paloalto": (
        "show system info", "show interface all", "show routing route", "show arp all", "show session info",
        "show log system receive_time in last-15-minutes", "ping count 3 host 10.0.0.1", "traceroute host 10.0.0.1",
    ),
}
_BLOCKED_WORDS_SHOWN = 200
# How long a stop waits for the run to back out before it answers (#611).
_STOP_SETTLE = 2.0

# Refusals the REST layer words itself, whatever text the service attached.
_REFUSAL_WORDING = {
    "run_in_progress": (409, "Another console command run of yours is still in progress."),
    "user_busy": (
        409, "You are typing or in configuration mode on this console; the assistant will not interrupt you.",
    ),
    "no_profile": (422, "No console profile covers this node's template, so commands cannot run on it."),
}

_REFUSALS = {
    code: {"description": text}
    for code, text in (
        (400, "Invalid commands, or the node is stopped."),
        (403, "Lab access denied, HTML5 console access disabled, or a command that is not allowed."),
        (404, "The lab or node does not exist."),
        (409, "Refused by state: the console is in use, busy, or at a prompt that needs a sign-in."),
        (422, "Unsupported: no console profile, cluster host, or a non-telnet console."),
    )
}

_STOP_REFUSALS = {
    code: {"description": text}
    for code, text in (
        (401, "Sign-in required."),
        (403, "Lab access denied, a personal access token, or another user's run (not_your_run)."),
        (404, "The lab or node does not exist, or lease_id does not match an active assistant run (no_active_run)."),
    )
}


# ---------------------------------------------------------------------------
# Requests and responses
# ---------------------------------------------------------------------------


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CommandsBody(_Body):
    commands: list[str] = Field(min_length=1, max_length=MAX_COMMANDS)
    allow: list[Literal["read_only", "diagnostic"]] = Field(
        default_factory=lambda: list(ALLOWED_CLASSES), min_length=1, max_length=len(ALLOWED_CLASSES),
    )

    @model_validator(mode="after")
    def _plain_commands(self) -> "CommandsBody":
        # The profile decides what a command may be; this only bounds the input.
        if any(not command.strip() or len(command) > MAX_COMMAND_CHARS * 2 for command in self.commands):
            raise ValueError(f"each command must be 1 to {MAX_COMMAND_CHARS} characters")
        return self


class LoginBody(_Body):
    """Fields left out keep their saved value; an empty string clears one."""

    username: str | None = Field(None, max_length=MAX_LOGIN_CHARS, pattern=_PRINTABLE)
    password: str | None = Field(None, max_length=MAX_LOGIN_CHARS, pattern=_PRINTABLE)
    enable_secret: str | None = Field(None, max_length=MAX_LOGIN_CHARS, pattern=_PRINTABLE)

    @model_validator(mode="after")
    def _something_to_save(self) -> "LoginBody":
        if self.username is None and self.password is None and self.enable_secret is None:
            raise ValueError("send at least one of username, password and enable_secret")
        return self


class CommandOutputView(BaseModel):
    command: str
    output: str
    truncated: bool
    reason: str | None = None


class CommandRunView(BaseModel):
    node_id: int
    via: Literal["shared", "headless"]
    status: str
    reason: str | None = None
    run_id: str | None = None
    outputs: list[CommandOutputView]
    prompt: str | None = None
    not_run: list[str] = Field(default_factory=list)
    unresolved_settings: list[str] = Field(default_factory=list)


class CommandRunResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: CommandRunView


class ScreenView(BaseModel):
    open: bool
    text: str
    output_age_s: float | None = None
    input_pending: bool
    leased: bool
    profile: str | None = None
    note: str | None = None


class ScreenResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: ScreenView


class StopView(BaseModel):
    node_id: int
    console: str
    run_id: str | None = None
    stopped: bool
    turn_cancelled: bool
    released: bool


class StopResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: StopView


class LoginFlags(BaseModel):
    username: bool
    password: bool
    enable_secret: bool


class LoginResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: LoginFlags


class ProfileView(BaseModel):
    supported: bool
    id: str | None = None
    name: str | None = None
    read_only_examples: list[str]
    diagnostic_examples: list[str]
    never_allowed_first_words: list[str]
    login: LoginFlags | None = None
    note: str | None = None


class ProfileResponse(BaseModel):
    code: int = 200
    status: Literal["success"] = "success"
    message: str
    data: ProfileView


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _token(request: Request) -> Any | None:
    return getattr(request.state, "api_token", None)


def _session_required(request: Request) -> JSONResponse | None:
    if _token(request) is not None:
        return _failure(403, _SESSION_REQUIRED, reason="session_required")
    return None


def _error(exc: ConsoleCommandError) -> JSONResponse:
    code, message = _REFUSAL_WORDING.get(exc.reason, (exc.code, exc.message))
    return _failure(code, message, reason=exc.reason, data=exc.data)


def _target(current_user: UserRead, lab_path: str, node_id: int):
    """``(scoped, lab_file, lab_id, lab_data, node)`` or the response to return."""
    if (denied := _html5_denied(current_user)) is not None:
        return denied
    lab = _lab(current_user, lab_path)
    if isinstance(lab, JSONResponse):
        return lab
    scoped, lab_file, lab_data = lab
    node = _node(lab_data, node_id)
    if node is None:
        return _failure(404, _NODE_MISSING)
    return scoped, lab_file, recording_lab_id(lab_file, lab_data), lab_data, node


def _flags(lab_id: str, node: dict) -> LoginFlags:
    uuid = node_identity(node)[2]
    saved: dict[str, bool] = {}
    if uuid:
        try:
            saved = console_logins.has_login(lab_id, str(uuid))
        except ValueError:
            saved = {}
    return LoginFlags(**{field: bool(saved.get(field)) for field in console_logins.FIELDS})


def _auditor(current_user: UserRead, lab_data: dict, node_id: int, scoped: str):
    """The hook the service calls once per run with ids and counts only."""

    async def record(action: str, detail: dict[str, Any]) -> None:
        context = audit_service.node_context(lab_data, node_id, scoped, detail=detail)
        await audit_service.record(action, actor=current_user.username, **context)

    return record


def _profile_view(node: dict, lab_id: str) -> ProfileView:
    profile = console_profiles.profile_for_node(node)
    if profile is None:
        return ProfileView(
            supported=False, read_only_examples=[], diagnostic_examples=[], never_allowed_first_words=[],
            login=_flags(lab_id, node), note=NO_PROFILE_READ_NOTE,
        )
    shown: dict[str, list[str]] = {console_profiles.READ_ONLY: [], console_profiles.DIAGNOSTIC: []}
    for example in _PLATFORM_EXAMPLES.get(profile.id, _EXAMPLES):
        try:
            kind = console_profiles.classify_command(profile, example)
        except ValueError:
            continue
        if kind in shown:
            shown[kind].append(example)
    return ProfileView(
        supported=True, id=profile.id, name=profile.name,
        read_only_examples=shown[console_profiles.READ_ONLY],
        diagnostic_examples=shown[console_profiles.DIAGNOSTIC],
        never_allowed_first_words=sorted(profile.blocked_words)[:_BLOCKED_WORDS_SHOWN],
        login=_flags(lab_id, node),
    )


# ---------------------------------------------------------------------------
# Commands and the screen
# ---------------------------------------------------------------------------


@router.post("/{lab_path:path}/nodes/{node_id}/console/commands", dependencies=[LAB_ACCESS],
             response_model=CommandRunResponse, responses=_REFUSALS)
async def run_console_commands(
    lab_path: str, node_id: int, body: CommandsBody, request: Request,
    current_user: UserRead = Depends(get_current_user),
):
    """Run read-only and diagnostic commands on the node's console.

    The node's console profile classifies every command first; a command of a
    class this request does not allow (configuration, or anything the profile
    does not recognize) refuses the whole request with nothing sent.
    """
    target = _target(current_user, lab_path, node_id)
    if isinstance(target, JSONResponse):
        return target
    scoped, lab_file, lab_id, lab_data, _node_record = target
    principal = _token(request)
    try:
        result = await get_console_command_service().run_commands(
            user=current_user, credential_id=getattr(principal, "credential_id", None) if principal else None,
            lab_file=lab_file, lab_id=lab_id, lab_data=lab_data, node_id=node_id, commands=body.commands,
            allowed=frozenset(body.allow), audit=_auditor(current_user, lab_data, node_id, scoped),
        )
    except ConsoleCommandError as exc:
        if exc.reason == "console_unsupported":
            return _error(ConsoleCommandError("no_profile"))
        return _error(exc)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — a JSON envelope, never a stack trace
        _logger.exception("Console commands failed for node %s of %s", node_id, scoped)
        return _failure(500, "Unexpected error; see the server log.")
    view = CommandRunView(**dataclasses.asdict(result))
    return CommandRunResponse(
        message="Commands ran." if view.status in ("success", "succeeded") else f"The commands did not finish ({view.reason or view.status}).",
        data=view,
    )


@router.get(
    "/{lab_path:path}/nodes/{node_id}/console/screen", dependencies=[LAB_ACCESS], response_model=ScreenResponse,
    responses={
        409: {"description": "Console snippets are disabled."},
        503: {"description": "Console text cannot be redacted."},
    },
)
async def read_console_screen(
    lab_path: str, node_id: int, current_user: UserRead = Depends(get_current_user),
):
    """The tail of the caller's own open console on the node. Attaches nothing."""
    target = _target(current_user, lab_path, node_id)
    if isinstance(target, JSONResponse):
        return target
    scoped, lab_file, lab_id, lab_data, _node_record = target
    # The same switch as the command route: a console's live text is console automation's to read.
    if not get_settings().CONSOLE_SNIPPETS_ENABLED:
        return _error(ConsoleCommandError("feature_disabled"))
    try:
        screen = get_console_command_service().read_console(
            user=current_user, lab_file=lab_file, lab_id=lab_id, node_id=node_id, lab_data=lab_data,
        )
    except ConsoleCommandError as exc:
        return _error(exc)
    # Ids only: never the text that was read.
    await _auditor(current_user, lab_data, node_id, scoped)("console.screen", {"node_id": node_id, "open": bool(screen.get("open"))})
    return ScreenResponse(
        message="The console is open." if screen.get("open") else "No console of yours is open on this node.",
        data=ScreenView(**screen),
    )


@router.post("/{lab_path:path}/nodes/{node_id}/console/stop", dependencies=[LAB_ACCESS],
             response_model=StopResponse, responses=_STOP_REFUSALS)
async def stop_console_run(
    lab_path: str, node_id: int, request: Request, console: Literal["primary", "second"] | None = None,
    lease_id: str | None = None,
    current_user: UserRead = Depends(get_current_user),
):
    """Stop the assistant run that holds the node's console, as Stop in the assistant panel does.

    The running command is interrupted, console settings are restored and the
    console is released; the assistant turn the run belongs to is cancelled
    too. Only the run's user or an administrator may stop it. Safe to repeat:
    a call while the run is still backing out answers ``stopped: false``.
    Without ``console`` it is the node's telnet console, the one such a run
    holds. Supply the ``lease_id`` from the console lease event. An omitted or stale
    id answers ``404 no_active_run``. Signed-in session only.
    """
    if (refusal := _session_required(request)) is not None:
        return refusal
    lab = _lab(current_user, lab_path)
    if isinstance(lab, JSONResponse):
        return lab
    scoped, lab_file, lab_data = lab
    node = _node(lab_data, node_id)
    if node is None:
        return _failure(404, _NODE_MISSING)
    console = console or text_console(node)
    try:
        context, stopped = get_console_command_service().stop_run(
            user=current_user, lab_file=lab_file, lab_id=recording_lab_id(lab_file, lab_data),
            node_id=node_id, console=console, lease_id=lease_id,
        )
    except ConsoleCommandError as exc:
        return _error(exc)
    turn = lab_assistant.cancel_turn_running_in(context.turn_task) if stopped else None
    if stopped:
        await _auditor(current_user, lab_data, node_id, scoped)("console_run.stopped_by_user", {
            "node_id": node_id, "console": console, "run_id": context.run_id, "run_user": context.user.username,
            "phase": "run" if context.run_id else "prepare", "turn_cancelled": turn is not None,
        })
    # Let the backing out settle briefly, so the answer usually reports the console released.
    waiting = {task for task in (context.owner_task, turn) if task is not None and task is not asyncio.current_task()}
    if waiting:
        await asyncio.wait(waiting, timeout=_STOP_SETTLE)
    return StopResponse(
        message="The assistant run was stopped." if stopped else "The assistant run is already stopping.",
        data=StopView(node_id=node_id, console=console, run_id=context.run_id, stopped=stopped,
                      turn_cancelled=turn is not None, released=not context.lease.active),
    )


@router.get("/{lab_path:path}/nodes/{node_id}/console/profile", dependencies=[LAB_ACCESS],
            response_model=ProfileResponse)
async def get_console_profile(
    lab_path: str, node_id: int, current_user: UserRead = Depends(get_current_user),
):
    """What the node's console allows, including screen reads when no profile is available."""
    target = _target(current_user, lab_path, node_id)
    if isinstance(target, JSONResponse):
        return target
    _, _, lab_id, _, node = target
    view = await asyncio.to_thread(_profile_view, node, lab_id)
    return ProfileResponse(message="Console profile read.", data=view)


# ---------------------------------------------------------------------------
# Console sign-in
# ---------------------------------------------------------------------------


@router.get("/{lab_path:path}/nodes/{node_id}/console-login", dependencies=[LAB_ACCESS],
            response_model=LoginResponse, responses=_REFUSALS)
async def get_console_login(
    lab_path: str, node_id: int, current_user: UserRead = Depends(get_current_user),
):
    """Which console sign-in fields are saved for the node. Never their values."""
    target = _target(current_user, lab_path, node_id)
    if isinstance(target, JSONResponse):
        return target
    _, _, lab_id, _, node = target
    return LoginResponse(message="Console sign-in read.", data=_flags(lab_id, node))


@router.put("/{lab_path:path}/nodes/{node_id}/console-login", dependencies=[LAB_ACCESS],
            response_model=LoginResponse, responses=_REFUSALS)
async def put_console_login(
    lab_path: str, node_id: int, body: LoginBody, request: Request,
    current_user: UserRead = Depends(get_current_user),
):
    """Save console sign-in fields for the node (write-only). Signed-in session only."""
    if (refusal := _session_required(request)) is not None:
        return refusal
    target = _target(current_user, lab_path, node_id)
    if isinstance(target, JSONResponse):
        return target
    scoped, _, lab_id, lab_data, node = target
    uuid = node_identity(node)[2]
    if not uuid:
        return _failure(422, _NO_NODE_IDENTITY, reason="node_unidentified")
    try:
        await asyncio.to_thread(
            console_logins.set_login, lab_id, str(uuid),
            username=body.username, password=body.password, enable_secret=body.enable_secret,
        )
    except ValueError as exc:
        return _failure(422, str(exc), reason="invalid_login")
    changed = sorted(field for field in console_logins.FIELDS if getattr(body, field) is not None)
    context = audit_service.node_context(lab_data, node_id, scoped, detail={"fields": changed})
    await audit_service.record("console_login.saved", actor=current_user.username, **context)
    return LoginResponse(message="Console sign-in saved.", data=_flags(lab_id, node))


@router.delete("/{lab_path:path}/nodes/{node_id}/console-login", dependencies=[LAB_ACCESS],
               response_model=LoginResponse, responses=_REFUSALS)
async def delete_console_login(
    lab_path: str, node_id: int, request: Request, current_user: UserRead = Depends(get_current_user),
):
    """Forget the node's console sign-in. Signed-in session only."""
    if (refusal := _session_required(request)) is not None:
        return refusal
    target = _target(current_user, lab_path, node_id)
    if isinstance(target, JSONResponse):
        return target
    scoped, _, lab_id, lab_data, node = target
    uuid = node_identity(node)[2]
    if uuid:
        try:
            await asyncio.to_thread(console_logins.clear_login, lab_id, str(uuid))
        except ValueError:
            pass
        context = audit_service.node_context(lab_data, node_id, scoped, detail={})
        await audit_service.record("console_login.cleared", actor=current_user.username, **context)
    return LoginResponse(message="Console sign-in cleared.", data=_flags(lab_id, node))
