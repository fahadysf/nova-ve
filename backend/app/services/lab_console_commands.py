# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Console commands for the lab assistant (#561): profile-classified commands
run through the snippet engine on a shared or a headless console.

A request names a node and up to ten CLI commands. The node's console profile
(:mod:`app.services.console_profiles`) classifies every command; only the
classes the caller allows run, and the profile turns them into a snippet
definition at run time (paging off, one capture per command, paging restored).
That definition never enters the snippet library: a private view of the engine
(:class:`_CommandRunner`) offers it for this one run.

Safety rules, in order:

* Nothing reaches the console before every precondition holds: the console
  snippets switch, the node, its profile, every command's class, a running node
  hosted here, a telnet console on loopback and a free console.
* **Which console.** The server picks the node's telnet console, first or
  second (:func:`text_console`), for runs, opening, probing and reading; no
  request and no profile names one.
* **One run per user.** A second run of the same user (or one while their
  snippet run is live) refuses (``run_in_progress``) before anything attaches.
* **Relay.** The caller's own ready browser console on the node is used
  (``shared``): the engine drops the browser's keystrokes while it holds the
  input, as for any snippet run. It is used only as it stands at the
  profile's idle prompt; unsent input, or anything typed that no recognized
  prompt followed, refuses (``user_typing``), configuration mode or an
  unknown line refuses (``user_busy``) and any other mode (user EXEC, a
  sign-in or setup prompt) refuses (``privilege_required``), all with nothing
  typed. Only the run's own commands and the paging restore reach a shared
  console. Anyone else's console, or a run already holding the endpoint,
  refuses (``console_in_use``). Otherwise the run attaches headlessly exactly
  as :mod:`app.services.lab_console_automation` does.
* **Prepare.** Before the engine arms, the profile's ``ready`` and ``login``
  flows bring the console to its idle prompt: a step is sent only when its
  ``when`` mode is the console's classified mode right now, each step waits for
  an answer within bounds, and a sign-in prompt without a saved or default
  sign-in refuses (``login_required``) before anything is typed. A console
  showing no line the profile knows is woken (headless only): RETURN at the
  IOS post-boot banner; otherwise ``^C``, then the profile's redisplay key
  (IOS Ctrl-R) only if ``^C`` drew nothing, then one RETURN only if every
  wake key drew nothing (#572); output the profile does not know is refused
  without RETURN. A wake key answered with a blank line gets a short wait
  for the redraw, and so does a ``^C`` answered only with its echo (#618: at
  login(1)'s prompt after a rejected VyOS sign-in, ``^C`` ends ``login`` and
  agetty redraws its sign-in prompt 0.7 s later). The echo still counts as an
  answer, so without a redraw in that wait the run refuses with no RETURN.
  After a sign-in or enable step the run waits, typing nothing, up to the
  step timeout for the next prompt and never sends a wake
  key (#610): a step left unanswered ends the run, and a rejected secret
  ends it as ``login_failed`` after one attempt. Asynchronous log lines
  printed after a known prompt do not hide it; an idle prompt behind them is
  redrawn with the redisplay key (else ``^C`` on the empty line). After a
  sign-in or enable step, a line behind log lines counts only when its mode
  has a step that types text and is not the mode the run just typed at (user
  EXEC after the sign-in still gets ``enable``); otherwise the run waits as
  for an unknown line. There the idle prompt behind them is redrawn with the
  redisplay key at once, but with ``^C`` only once the step timeout passed
  with nothing more printed. While commands run, a prompt followed only by
  asynchronous log lines counts as the command's prompt too (#616): the
  engine's reads and idle waits see through the lines, and IOS gets the
  bounded redisplay key between slices when the lines do not resolve.
* **Secrets.** Password keystrokes go to the device only: no cast ``"i"``
  event, no log line, no audit field, no result field. The enable secret is
  typed only right after this run's own ``enable``; a sign-in password prompt
  this run did not cause only when the line before it is the saved user name
  at the sign-in prompt, and never when a command typed at the node's own
  prompt may have opened a session to another device. A saved sign-in is
  typed only at a sign-in prompt that names the node itself, where the
  profile's ``login`` pattern can extract the prompt's host (#619); the
  profile's public defaults are typed as before.
* Captures are redacted by the node's profile and then by every shipped
  profile's patterns **before** they are written (off the event loop), so the
  run's files, its record and every read path see redacted text only.
* **Failure.** A run that fails after sending anything is interrupted (the
  profile's interrupt keystroke) until the idle prompt returns, then paging is
  restored best effort; what stayed changed is ``unresolved_settings``.
* **Stop** (#611). The user who owns a run, or an administrator, may stop
  the run that holds a console (:meth:`ConsoleCommandService.stop_run`):
  the prepare phase ends at once (``stopped_by_user``), or the engine
  cancels the run and backs out as on any cancel. Keys typed meanwhile
  stay dropped; nothing is buffered or replayed.

Configuration (#562) uses the same preconditions, relay rules, prepare phase,
lease events and run records (:meth:`ConsoleCommandService.apply_config`).
Every line is checked against the profile's ``config`` rules first; a single
refused line means nothing is attached or typed (``not_run``). The run then
enters configuration mode, types each line and checks its answer, commits,
leaves configuration mode and optionally saves. A line or commit error, a
line that leaves configuration mode, a timeout or a cancel stops the run;
the remaining lines are not sent and the profile's ``discard`` flow leaves
configuration mode before paging is restored. The record's plan keeps the
lines redacted.

Snapshots (#563) run the same way from the profile's ``snapshot`` section
(:meth:`ConsoleCommandService.snapshot`, :meth:`~ConsoleCommandService.export_config`,
:meth:`~ConsoleCommandService.restore_snapshot`): the export's redacted text
is returned to the caller and never written to the run's files; the
checkpoint file name is masked in the record and in every redacted read.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import logging
import re
from contextlib import AbstractContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from uuid import uuid4

from app.config import get_settings
from app.schemas.user import UserRead
from app.services import audit_service, console_logins, console_profiles
from app.services.console_recording import (
    CONSOLE_TAIL_CHARS,
    ConsoleRecordingService,
    ConsoleStalled,
    ConsoleUnavailable,
    RecordingSession,
)
from app.services.console_snippets import (
    DISPATCH_DONE,
    DISPATCH_FAILED,
    DISPATCH_PENDING,
    DISPATCH_UNKNOWN,
    RESTORE_TIMEOUT,
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_INTERRUPTED,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    UNCONFIRMED_REASONS,
    ConsoleMatcher,
    RunCancelled,
    RunFailure,
    SnippetRunService,
    SnippetStartError,
    _sanitize_line,
    clean_clipped_text,
    clean_console_text,
    lab_event_key,
    line_behind_logs,
    publish_console_lease,
    tail_line,
)
from app.services.lab_assistant import console_turn_task
from app.services.lab_console_automation import (
    CLOSE_TIMEOUT,
    FINISH_SLACK,
    IOS_STARTUP_BANNER,
    READ_ONLY,
    AttachedConsole,
    LabConsoleAutomationService,
    get_console_automation,
    node_identity,
)
from app.services.node_runtime_service import NodeRuntimeService
from app.services.snippet_definitions import (
    MAX_LINE_FOR_PATTERN,
    PATTERN_MAX,
    PROMPT_MODE,
    RenderedPlan,
    SnippetDefinition,
    SnippetDefinitionError,
    _compile_pattern,
    _matches_line,
)
from app.services.snippet_library import BUILTIN

_logger = logging.getLogger("nova-ve.lab_console_commands")

DEFINITION_ID = "assistant-console-commands"
CONFIG_DEFINITION_ID = "assistant-console-config"
MAX_COMMANDS = 10
READ_CONSOLE_CHARS = 4000
NO_PROFILE_READ_NOTE = (
    "This node has no console profile. You can read the open console with best-effort generic redaction. "
    "Console commands cannot run."
)
LEASE_ASSISTANT = "assistant"
VIA_SHARED = "shared"
VIA_HEADLESS = "headless"

# Prepare-phase bounds, in seconds.
PREPARE_SETTLE = 0.5        # never classify faster than this
PREPARE_STEP_TIMEOUT = 15.0  # longest wait for the device to answer one step
PREPARE_TIMEOUT = 60.0      # the whole prepare phase
SHARED_QUIET_WINDOW = 2.0   # how long a shared console may keep printing before it is refused
SEND_TIMEOUT = 5.0
PROBE_REPLY_TIMEOUT = 2.0  # no further key if a redraw has not begun by then
MAX_PROBE_PRESSES = 3
OPEN_CONSOLE_WAIT = 15.0
OPEN_CONSOLE_POLL = 0.1
MAX_PREPARE_SENDS = 8
MAX_WAKES = 4  # boot-banner RETURN, ^C, the redisplay key, and one RETURN after silence
MAX_REDRAWS = 2  # redraws of an idle prompt that log lines printed after it hide
WAKE_INTERRUPT = "\x03"
# How a terminal echoes the wake ^C (ECHOCTL). A line holding only this echo
# shows no prompt yet: at login(1)'s prompt after a rejected VyOS sign-in, ^C
# ends ``login`` and agetty redraws its sign-in prompt 0.7 s later (#618).
WAKE_INTERRUPT_ECHO = "^C"
WAKE_RETURN = "\r"
# Stopping a diagnostic command that outlives its step timeout: Ctrl-C on
# Linux-based consoles, the escape sequence (Ctrl-Shift-6) on Cisco IOS.
INTERRUPT_KEY = "\x03"
INTERRUPT_KEYS = {"ios": "\x1e"}
# Waking a headless console that shows nothing: after ^C, a key that only
# redraws the current line, where the platform has one. At an idle IOS prompt
# ^C prints nothing, while Ctrl-R redraws ``Router#`` and changes nothing.
# (Not for Linux shells, where Ctrl-R starts a history search.)
REDISPLAY_KEYS = {"ios": "\x12"}
SILENT_WAKE_WAIT = 2.0      # how long the wake ^C may go unanswered before the redisplay key
# A key the console answered with a blank line: its next line is still to be
# drawn (#610). Agetty pauses 1 s before it redraws an ended sign-in.
WAKE_REDRAW_WAIT = 3.0
INTERRUPT_WAIT = 10.0       # for the prompt after one interrupt keystroke
INTERRUPT_ATTEMPTS = 2
RECOVERY_QUIET = 1.0        # after a failure: how long to wait for an idle prompt before interrupting
COMMAND_TIMEOUT = "command_timeout"
# Configuration runs (#562).
CONFIG_APPLIED = "applied"
CONFIG_FAILED = "failed"
CONFIG_NOT_RUN = "not_run"
CONFIG_PENDING = "pending"   # the run outlived the wait; ask again with its run id
LINE_OK = "ok"
LINE_ERROR = "error"
LINE_NOT_SENT = "not_sent"
LINE_UNKNOWN = "unknown"     # sent, but the run ended before the device confirmed it
# Requests longer than this are refused before any line is checked.
MAX_CONFIG_REQUEST = 100
# The share of a configuration run's time limit kept back for backing out
# (interrupt, discard, paging restore), so the whole run stays near the limit.
CLEANUP_RESERVE = 15.0
CLEANUP_KEY_WAIT = 3.0      # for a prompt after one cleanup keystroke
# A commit or save still running when the run fails is never interrupted:
# backing out waits up to this long for its prompt instead.
COMMIT_WAIT = 60.0
#: Lines from which the prompt that :func:`_redact_line` puts in front is
#: chosen: the first one the profile's ``config`` mode recognizes.
_CONFIG_PROMPTS = ("x(config)#", "u@h# ")
_CONFIRM_MODE = "confirm"
# A console that stays quiet this long without a recognized last line (an
# asynchronous log message printed after the prompt) gets the profile's
# redisplay key, which redraws the prompt; at most MAX_NUDGES per run.
NUDGE_QUIET = 2.0
MAX_NUDGES = 6
# Why a configuration step's own error output fails the run, by phase.
_CONFIG_ERRORS = {
    "paging_off": "command_error", "session_check": "nested_session",
    "config_enter": "config_enter_failed", "line": "line_error",
    "commit": "commit_failed", "config_exit": "config_exit_failed", "save": "save_failed",
    "export": "export_failed", "checkpoint": "checkpoint_failed", "restore": "restore_failed",
}
_WITHHELD = "[line withheld: it could not be redacted]"
_PHASE_LABELS = {
    "paging_off": "Turning paging off", "session_check": "The session check",
    "config_enter": "Entering configuration mode", "commit": "The commit",
    "config_exit": "Leaving configuration mode", "save": "The save",
    "export": "The configuration export", "checkpoint": "The checkpoint", "restore": "The restore",
}
# Snapshot runs (#563).
SNAPSHOT_DEFINITION_ID = "assistant-console-snapshot"
RESTORE_DEFINITION_ID = "assistant-console-restore"
SNAPSHOT_TAKEN = "taken"
SNAPSHOT_FAILED = "failed"
RESTORE_DONE = "restored"
# Phases that change the device's configuration, and those a failure waits for rather than interrupts.
_CHANGING_PHASES = ("line", "commit", "save", "restore")
_AWAITED_PHASES = ("commit", "save", "restore")
# After a failure the console is beyond help: recovery would only fail again.
_NO_RECOVERY = frozenset({"console_disconnected", "console_unresponsive", "node_stopped", "runtime_changed"})
# Commands at the node's own prompt that end its session; any other command
# before a sign-in prompt may have opened a session to another device.
_LOGOUT_WORDS = frozenset({"exit", "logout", "quit"})
_OWN_PROMPT_MODES = ("exec", "config")
_MAX_CONTEXT_LINE = 256
_VARIABLE = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9_]*)\s*\}\}")

_CODES = {
    "feature_disabled": 409,
    "html5_disabled": 403,
    "invalid_commands": 400,
    "invalid_lines": 400,
    "config_unsupported": 422,
    "save_unsupported": 422,
    "node_missing": 404,
    "console_unsupported": 422,
    "command_not_allowed": 403,
    "node_not_local": 422,
    "node_stopped": 409,
    "console_unavailable": 422,
    "console_not_telnet": 422,
    "console_not_local": 422,
    "console_unreachable": 409,
    "console_in_use": 409,
    "run_in_progress": 409,
    "user_typing": 409,
    "user_busy": 409,
    "no_profile": 422,
    "redaction_unavailable": 503,
    "console_not_idle": 409,
    "login_required": 409,
    "login_failed": 409,
    "privilege_required": 409,
    "unexpected_paging": 409,
    "console_needs_answer": 409,
    "wrong_device": 409,
    "nested_session": 409,
    "snapshot_unsupported": 422,
    "console_disconnected": 409,
    "console_unresponsive": 409,
    "no_active_run": 404,
    "not_your_run": 403,
    "stopped_by_user": 409,
}
_MESSAGES = {
    "feature_disabled": "Console automation is disabled on this instance.",
    "html5_disabled": "This account may not use the built-in consoles.",
    "invalid_commands": f"Send between 1 and {MAX_COMMANDS} commands as text.",
    "invalid_lines": f"Send 1 to {MAX_CONFIG_REQUEST} configuration lines, as a list of text.",
    "config_unsupported": "This node's console profile does not allow configuration through the console.",
    "save_unsupported": "This node's console profile has no way to save the configuration.",
    "node_missing": "Node does not exist.",
    "console_unsupported": "No console profile covers this node's template, so commands cannot run on it.",
    "node_not_local": "Console commands reach only nodes this controller hosts. The node is placed on a cluster host.",
    "node_stopped": "Start the node before running console commands.",
    "console_unavailable": "The node has no console of that kind.",
    "console_not_telnet": "This console is not a text (telnet) console.",
    "console_not_local": "The node's console does not resolve on this controller's loopback interface.",
    "console_unreachable": "The node's console did not accept a connection. Make sure the node is running.",
    "console_in_use": (
        "Someone else's console or another run is using this node's console. Wait for it to close, then try again."
    ),
    "run_in_progress": "Another console command run of yours is still in progress.",
    "user_typing": (
        "Your open console on this node has a command line in progress. Finish or clear it, then try again."
    ),
    "user_busy": (
        "Your open console on this node is not at its idle prompt (for example in configuration mode). "
        "Return it to the prompt, then try again."
    ),
    "no_profile": "No console profile covers this node's template, so commands cannot run on it.",
    "redaction_unavailable": "Console text cannot be redacted right now, so it is not returned.",
    "console_not_idle": "The console did not reach its idle command prompt.",
    "login_required": "The console is at a sign-in prompt and no console sign-in is saved for this node.",
    "login_failed": (
        "The console rejected the sign-in or enable secret (saved, or the profile's defaults). "
        "Nothing more was typed."
    ),
    "privilege_required": (
        "The console asks for an enable password and no enable secret is saved for this node."
    ),
    "unexpected_paging": "The console is paging output (--More--). Press q at the console, then try again.",
    "wrong_device": (
        "The console shows another device's prompt than the one expected, so nothing was typed. Close any "
        "session opened from this console, then try again."
    ),
    "nested_session": "This console is inside a session to another device; close it first.",
    "snapshot_unsupported": "This node's console profile declares no configuration snapshot or restore.",
    "console_needs_answer": (
        "The console is waiting for an answer to a question ([confirm] or [yes/no]). Answer it in the console, "
        "then try again."
    ),
    "unsafe_line": "The console may act on Enter. Return it to an idle prompt before probing.",
    "console_disconnected": "The console session closed while it was being prepared.",
    "console_unresponsive": "The console stopped accepting input.",
    "no_active_run": "No assistant run holds this console now. If the banner stays, reload the page and try again.",
    "not_your_run": "Another user's assistant run holds this console. Only they or an administrator can stop it.",
    "stopped_by_user": "The run was stopped from the console before its commands were typed.",
}


_SHARED_EXEC = (
    "Your console is not in privileged mode; enter enable yourself or close the console so the assistant can "
    "sign in headlessly."
)


class ConsoleCommandError(Exception):
    """A console command run was refused or could not be prepared.

    ``data`` carries extra, value-free detail (for ``command_not_allowed``:
    the index and class of every refused command).
    """

    def __init__(self, reason: str, message: str | None = None, *, code: int | None = None,
                 data: Mapping[str, Any] | None = None) -> None:
        self.reason = reason
        self.message = message or _MESSAGES.get(reason) or reason.replace("_", " ")
        self.code = code or _CODES.get(reason, 409)
        self.data = dict(data) if data else None
        super().__init__(self.message)


@dataclass(frozen=True)
class CommandOutput:
    command: str
    output: str
    truncated: bool
    reason: str | None = None  # "command_timeout": interrupted after its step timeout


@dataclass(frozen=True)
class CommandRunResult:
    """How one run on one node went.

    ``outputs`` holds every command that ran to the idle prompt, in order —
    an empty ``output`` is a command that printed nothing. ``not_run`` lists,
    in order, the commands with no output because the run ended before or
    while they ran; ``status`` and ``reason`` say why (``failed`` with the
    engine's reason, ``cancelled``). It is empty after a successful run.
    ``unresolved_settings`` names the settings the run changed (paging) that
    could not be confirmed restored; the console may still have them.
    """

    node_id: int
    via: str  # "shared" | "headless"
    status: str
    reason: str | None
    run_id: str | None
    outputs: tuple[CommandOutput, ...]
    prompt: str | None
    not_run: tuple[str, ...] = ()
    unresolved_settings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConfigLine:
    """One configuration line: ``ok`` (typed, no error), ``error`` (typed and
    reported an error, or left configuration mode), ``unknown`` (typed, but
    the run ended before the device confirmed it) or ``not_sent``. ``output``
    is the device's redacted answer to it."""

    index: int
    line: str
    status: str
    output: str


@dataclass(frozen=True)
class ConfigRunResult:
    """How one configuration run went.

    ``status``: ``applied`` (every line typed without error and committed
    where the profile commits), ``failed``, ``not_run`` (refused lines,
    nothing typed; ``refused`` lists ``{index, reason}``) or ``pending`` (the
    run outlived the wait; read it again by ``run_id``). ``reason`` names
    why a run failed — or, for an applied run, why it did not finish
    (``save_failed``). ``committed`` is ``None`` for profiles without a
    commit flow (IOS applies each line as it is typed, so lines with status
    ``ok`` took effect even in a failed run); ``saved`` is ``None`` unless a
    save was asked for; either is ``None`` too when a commit or save was
    sent but never confirmed. ``discarded`` says whether the discard flow left
    configuration mode after a failure (``None``: it was not needed).
    ``rolled_back`` says whether the typed lines were undone: ``True`` when a
    profile that commits discarded uncommitted lines, ``False`` when lines
    stay applied (IOS applies each line as typed) or the discard failed,
    ``None`` when nothing was typed, the run applied, or it is unknown (a
    commit was sent and failed: parts of it may have been committed).
    ``prompt`` is the device prompt the run started at: the lines went to the
    device that showed it. A run stops (``prompt_changed``) when a later
    prompt names another host than that one or a ``hostname`` line typed.

    ``lines[].line`` holds the lines as sent; use :meth:`redacted` for
    anything stored or shown later.
    """

    node_id: int
    status: str
    reason: str | None
    lines: tuple[ConfigLine, ...]
    committed: bool | None
    saved: bool | None
    run_id: str | None
    via: str | None = None
    discarded: bool | None = None
    rolled_back: bool | None = None
    message: str | None = None
    unresolved_settings: tuple[str, ...] = ()
    refused: tuple[Mapping[str, Any], ...] = ()
    prompt: str | None = None
    #: Whether a line, commit or save was sent. ``False`` on a failed run means
    #: the device's configuration was not touched (only the session check,
    #: paging, or entering configuration mode were), so the same request may
    #: be run again.
    changes_sent: bool = False

    def redacted(self) -> ConfigRunResult:
        """This result with each line's text after its first word replaced by
        ``[redacted]``: for anything stored or shown later."""
        return dataclasses.replace(self, lines=tuple(
            dataclasses.replace(line, line=_line_head(line.line)) for line in self.lines
        ))


@dataclass(frozen=True)
class SnapshotResult:
    """How one snapshot or export run went (#563).

    ``status`` is ``taken`` when the export (and, when asked for, the
    checkpoint) completed, else ``failed`` with ``reason``. ``export_text``
    is the export's redacted output, cut to the profile's ``max_chars`` with
    ``truncated`` set; it lives only in this result. ``checkpoint_ok`` is
    ``None`` when no checkpoint was asked for. ``prompt`` is the prompt the
    run started at.
    """

    node_id: int
    status: str
    reason: str | None
    message: str | None
    export_text: str | None
    truncated: bool
    checkpoint_ok: bool | None
    run_id: str | None
    via: str | None
    prompt: str | None


@dataclass(frozen=True)
class RestoreResult:
    """How one restore run went (#563).

    ``status`` is ``restored`` when every restore step completed (and the
    profile's ``restore_success`` line appeared), ``failed`` or ``pending``
    (the run outlived the wait). ``changes_sent`` says whether a restore step
    reached the device; ``discarded`` whether backing out left configuration
    mode after a failure. ``export_text`` is the redacted configuration
    exported right after the restore (``None`` when it did not run).
    """

    node_id: int
    status: str
    reason: str | None
    message: str | None
    export_text: str | None
    truncated: bool
    run_id: str | None
    via: str | None
    prompt: str | None
    changes_sent: bool
    discarded: bool | None = None


def _line_head(line: str) -> str:
    """``line``'s first word, with ``[redacted]`` for the rest."""
    head, _space, tail = str(line).strip().partition(" ")
    return f"{head} {console_profiles.REDACTED}" if tail.strip() else head


def _fragments(line: str) -> set[str]:
    """What device output may repeat of a configuration line: every
    word-suffix from the second word on (at least 6 characters) and every
    quoted value (at least 3)."""
    words = line.split()
    found = {" ".join(words[index:]) for index in range(1, len(words))}
    found = {fragment for fragment in found if len(fragment) >= 6}
    for match in re.finditer(r'"([^"]*)"|\'([^\']*)\'', line):
        value = (match.group(1) if match.group(1) is not None else match.group(2)).strip()
        if len(value) >= 3:
            found.add(value)
    return found


def _hostname_set_by(line: str) -> set[str]:
    """The host name a line sets: IOS ``hostname X`` (or an abbreviation
    such as ``hostn X``) and VyOS ``set system host-name X``."""
    words = [word.strip("'\"") for word in line.split()]
    if len(words) == 2 and re.fullmatch(r"(?i)ho[a-z]*", words[0]):
        return {words[1]}
    # VyOS expands abbreviated path words: `set system host X` sets the host name too.
    if (len(words) == 4 and words[0] == "set" and words[1] and "system".startswith(words[1])
            and words[2] and "host-name".startswith(words[2])):
        return {words[3]}
    return set()


def _prompt_host(prompt: str) -> str:
    """The host a prompt names: ``R1`` of ``R1(config)#`` and of ``vyos@R1:~$``."""
    line = prompt.strip()
    if "@" in line:
        line = line.split("@", 1)[1]
    return re.split(r"[(:#$> ]", line, maxsplit=1)[0]


def _clean_export(text: str, end: re.Pattern[str] | None, is_prompt: Callable[[str], bool]) -> tuple[str, bool]:
    """An export's (redacted) text as it is kept and compared, and whether it is complete (#601).

    Asynchronous log lines (:data:`console_profiles.ASYNC_LOG_RE`) are dropped
    wherever they are. With ``end``, the text is cut after the last line
    matching it (kept); without such a line the export is incomplete. A log
    line is dropped before ``end`` is looked for, so it can neither be nor
    hide that line. Then trailing blank lines and prompt lines (a prompt the
    console printed again, such as IOS ``Router#`` before a log message) go.
    Lines are only ever dropped, never changed: the result holds nothing the
    redacted ``text`` did not.
    """
    lines = [line for line in text.split("\n") if not console_profiles.ASYNC_LOG_RE.match(line)]
    complete = True
    if end is not None:
        last = None
        for index, line in enumerate(lines):
            if len(line) <= MAX_LINE_FOR_PATTERN and end.fullmatch(line.strip("\r")):
                last = index
        if last is None:
            complete = False
        else:
            del lines[last + 1:]
    while lines and (not lines[-1].strip() or is_prompt(lines[-1].strip("\r"))):
        lines.pop()
    return ("\n".join(lines) + "\n" if lines else ""), complete


def _redact_line(profile: Any, line: str) -> str:
    """A configuration line redacted as its echo at a configuration prompt.

    The prompt in front lets the profiles' patterns for commands echoed at a
    configuration prompt apply, so abbreviated keywords (``enable sec 0 X``)
    are redacted too. Raises :class:`console_profiles.ConsoleProfileError`
    when the shipped profiles do not load.
    """
    pattern = (getattr(profile, "modes", None) or {}).get(console_profiles.CONFIG_MODE)
    prefix = next((item for item in _CONFIG_PROMPTS if pattern and re.fullmatch(pattern, item)), "")
    redacted = _redact(profile, prefix + line)
    return redacted[len(prefix):] if redacted.startswith(prefix) else _WITHHELD


def _redact(profile: console_profiles.ConsoleProfile | None, text: str) -> str:
    """``text`` redacted by the node's profile when known, then by every shipped profile.

    Raises :class:`console_profiles.ConsoleProfileError` when the shipped
    profiles do not load: unredacted text is never returned.
    """
    if profile is not None:
        text = console_profiles.redact_output(profile, text)
    return console_profiles.redact_generic(text)


_HOST_TOKEN = r"[\w.-]+"
_PROMPT_HOST_PATTERNS = tuple(re.compile(rf"{pattern}[ \t]*") for pattern in (
    rf"(?P<host>{_HOST_TOKEN})(?:\(config[^)]*\))?[ \t]*[>#]",
    rf"(?:{_HOST_TOKEN}:)?{_HOST_TOKEN}@(?P<host>{_HOST_TOKEN})(?:\([^)]*\)|:[^\n>#$]*|[ \t]+\[[^\]\n]*\])?[>#$]",
    rf"RP/(?:{_HOST_TOKEN}/)*CPU\d+:(?P<host>{_HOST_TOKEN})(?:\(config[^)]*\))?#",
    rf"\[{_HOST_TOKEN}@(?P<host>{_HOST_TOKEN})(?:[ \t:][^\]]*)?\][ \t]*[>#$]",
    rf"(?P<host>{_HOST_TOKEN}):[^\n>#$]*[#$]",
))
_HOST_LIKE_TOKEN = re.compile(_HOST_TOKEN)
_PROMPT_TERMINATORS = ">#$%]❯"
_PROBE_SHOW_PROMPT = "Open the node's console, return it to a visible idle prompt, and retry with the console open."
_UNSAFE_PROBE_LINE = re.compile(
    r"\[confirm\]|\b(?:yes[ \t]*[/,][ \t]*no|y[ \t]*/[ \t]*n|y(?:es)?[ \t]+or[ \t]+no?)\b"
    r"|(?<!-)-{2,}[ \t(]*more\b|(?:\?|\]:|\?\])[ \t]*$|\s\[[^\[\]]*\][ \t]*$",
    re.IGNORECASE,
)
_PROBE_SIGN_IN_LABEL = re.compile(r"(?<!\S)(?:password|pass[ \t]*phrase|secret|user[ \t]*name|login)\b", re.IGNORECASE)
_PROBE_TEXT_AFTER_MARKER = re.compile(r"[>#$%\]❯][ \t]*\S")


def derive_prompt_patterns(observed_line: str) -> tuple[str | None, str | None, str | None]:
    """Return the exact pattern, hostname-generalized pattern and optional reason for a redacted idle line."""
    if any(marker in observed_line for marker in (
        console_profiles.REDACTED, console_profiles.REDACTED_KEY_BLOCK, console_profiles.WITHHELD_LINE,
    )):
        return None, None, "redacted"
    line = observed_line.rstrip()
    if not line:
        return None, None, "no_prompt"

    def verified(body: str) -> str | None:
        pattern = rf"^{body}\s*$"
        if len(pattern) <= PATTERN_MAX:
            try:
                if _matches_line(_compile_pattern(pattern, "prompt"), observed_line):
                    return pattern
            except SnippetDefinitionError:
                pass
        return None

    exact = verified(re.escape(line))
    span = next((match.span("host") for pattern in _PROMPT_HOST_PATTERNS if (match := pattern.fullmatch(line))), None)
    if span is None and line[-1] in _PROMPT_TERMINATORS:
        stem = line[:-1].rstrip()
        # Keep the terminator literal and favor the host position over token length.
        token = max(_HOST_LIKE_TOKEN.finditer(stem), key=lambda m: (
            m.start() > 0 and stem[m.start() - 1] == "@", m.end() == len(stem), len(m[0]), m.start(),
        ), default=None)
        span = token.span() if token else None
    if span is None:
        return exact, None, "no_host"
    start, end = span
    suggested = verified(re.escape(line[:start]) + _HOST_TOKEN + re.escape(line[end:]))
    return exact, suggested, None if exact and suggested else "pattern_invalid"


def _probe_line_unsafe(line: str, pagers: Sequence[re.Pattern[str]]) -> bool:
    if _UNSAFE_PROBE_LINE.search(line) or any(pager.fullmatch(line) for pager in pagers):
        return True
    if "]" in line.partition("?")[2].partition("[")[2]:
        return True
    label = line.rstrip(" \t")
    if not label.endswith(":"):
        return False
    # Search the final colon-delimited field, preserving the keyword's left boundary.
    colon = len(label) - 1
    return bool(_PROBE_SIGN_IN_LABEL.search(label, max(0, label.rfind(":", 0, colon)), colon))


def _probe_last_content(text: str) -> str | None:
    """Find the last line before trailing blanks and timestamped logs."""
    return next((line for line in reversed(text.split("\n"))
                 if line.strip() and not console_profiles.ASYNC_LOG_RE.match(line)), None)


def _require_probe_idle(
    session: RecordingSession, prompts: Sequence[re.Pattern[str]], pagers: Sequence[re.Pattern[str]],
    *, check_browser_input: bool = False, allow_silent: bool = False,
) -> str | None:
    """Check the input line, allowing silence only when waking a newly opened console."""
    # A clipped line is still visible to the user, even if omitted from a redacted screen read.
    screen = clean_console_text(session.console_tail) if allow_silent else _clean_recording_tail(session.console_tail)
    position = session.console_input_position if check_browser_input else None
    if allow_silent and not screen.strip():
        if position is not None:
            raise ConsoleCommandError("user_typing")
        return None
    current = screen.rsplit("\n", 1)[-1]
    candidate = _probe_last_content(screen)
    if _probe_line_unsafe(current, pagers) or (
        candidate is not None and candidate != current and _probe_line_unsafe(candidate, pagers)
    ):
        raise ConsoleCommandError("unsafe_line")
    startup = known = False
    if candidate is not None:
        startup = _matches_line(IOS_STARTUP_BANNER, candidate)
        known = startup or any(_matches_line(pattern, candidate) for pattern in prompts)
        if known or (allow_silent and (not current.strip() or console_profiles.ASYNC_LOG_RE.match(current))):
            current = candidate
    if position is not None:
        # An echo can clear input_pending. Look for the prompt on a fresh line after the browser input.
        after_input = clean_console_text(session.console_tail[position:]).partition("\n")[2]
        after_line = _probe_last_content(after_input) if known else after_input.rsplit("\n", 1)[-1]
        if after_line != current:
            raise ConsoleCommandError("user_typing")
    line = current.rstrip()
    if startup:
        return current
    if not known and ("?" in line or _PROBE_TEXT_AFTER_MARKER.search(line)):
        raise ConsoleCommandError("unsafe_line")
    if known or (current == candidate and len(current) <= MAX_LINE_FOR_PATTERN and line[-1] in _PROMPT_TERMINATORS):
        # A command can itself end in a prompt character.
        if not any(pattern.fullmatch(line, 0, end) for end in range(1, len(line)) for pattern in prompts):
            return current
    raise ConsoleCommandError("console_not_idle", _PROBE_SHOW_PROMPT)


def _clean_recording_tail(tail: str) -> str:
    """Drop a clipped first line, which may start inside a redaction keyword."""
    return clean_clipped_text(tail) if len(tail) >= CONSOLE_TAIL_CHARS else clean_console_text(tail)


def _probe_patterns(profile: console_profiles.ConsoleProfile | None) -> tuple[
    tuple[re.Pattern[str], ...], tuple[re.Pattern[str], ...],
]:
    prompts = _PROMPT_HOST_PATTERNS
    if profile is not None:
        prompts += tuple(re.compile(pattern) for pattern in (profile.prompt, *profile.modes.values()))
    try:
        pagers = tuple(re.compile(item.pager, re.IGNORECASE) for item in console_profiles.load_profiles().values() if item.pager)
    except (console_profiles.ConsoleProfileError, OSError, UnicodeError):
        raise ConsoleCommandError("redaction_unavailable") from None
    return prompts, pagers


def _screen_profile(node: Any) -> console_profiles.ConsoleProfile | None:
    try:
        return console_profiles.profile_for_node(node) if isinstance(node, dict) else None
    except (console_profiles.ConsoleProfileError, OSError, UnicodeError):
        raise ConsoleCommandError("redaction_unavailable") from None


def _console_screen(profile: console_profiles.ConsoleProfile | None, session: RecordingSession | None = None) -> dict:
    try:
        text = _redact(profile, _clean_recording_tail(session.console_tail)) if session is not None else ""
    except (console_profiles.ConsoleProfileError, OSError, UnicodeError):
        raise ConsoleCommandError("redaction_unavailable") from None
    return {
        "text": text[-READ_CONSOLE_CHARS:],
        "profile": profile.id if profile is not None else None,
        "note": NO_PROFILE_READ_NOTE if profile is None else None,
    }


def text_console(node: Mapping[str, Any] | None) -> str:
    """The role of the node's telnet console (a node's two consoles differ in type).

    ``primary`` for a node without a telnet second console, so a node with no
    telnet console at all is refused (``console_not_telnet``) as before.
    """
    return "second" if str((node or {}).get("second_console") or "") == "telnet" else "primary"


def _endpoint_in_use(
    automation: LabConsoleAutomationService, endpoint: tuple[str, int], *, exclude: RecordingSession | None = None,
) -> bool:
    return endpoint in automation._pending or automation._recorder().endpoint_attached(*endpoint, exclude=exclude) is not None


def _refusal(exc: SnippetStartError) -> ConsoleCommandError:
    """The engine's or the headless attachment's refusal, in this service's terms."""
    if exc.reason == "console_busy":
        return ConsoleCommandError("console_in_use")
    if exc.reason in _MESSAGES and exc.reason not in ("console_not_idle",):
        return ConsoleCommandError(exc.reason)
    return ConsoleCommandError(exc.reason, exc.message, code=exc.code)


# ---------------------------------------------------------------------------
# The engine, limited to one synthesized definition
# ---------------------------------------------------------------------------


class _Library:
    def __init__(self, definition: SnippetDefinition) -> None:
        self.definition = definition

    @property
    def definitions(self) -> tuple[Any, ...]:
        return (self.find(self.definition.id),)

    def find(self, snippet_id: str) -> Any:
        if snippet_id != self.definition.id:
            return None
        return SimpleNamespace(definition=self.definition, source=BUILTIN, path=Path(f"{snippet_id}.yml"))


class _CommandRunner(SnippetRunService):
    """The run engine offering only this run's synthesized definition.

    It shares the process runner's live-run table, so run limits, history,
    cancel and shutdown treat these runs like every other run.
    Every capture is redacted with ``profile`` before it is written, and a run
    that fails after sending anything is brought back to its prompt and has
    paging restored (:meth:`_recover`).
    """

    _internal_capture = True

    def __init__(self, base: SnippetRunService, definition: SnippetDefinition, *, profile: Any,
                 interruptible: frozenset[str] = frozenset(), interrupt_key: str = INTERRUPT_KEY) -> None:
        super().__init__(library=_Library(definition))
        self.base = base
        self.definition = definition
        self.profile = profile
        self._runs = base._runs
        # Captures of DIAGNOSTIC commands, which may run until interrupted,
        # and those that were.
        self.interruptible = interruptible
        self.interrupt_key = interrupt_key
        self.timed_out: set[str] = set()
        # The redisplay key redraws the prompt a log line printed after it
        # hides, when the read cannot see through the lines (#616).
        self.redisplay_key = REDISPLAY_KEYS.get(getattr(profile, "id", ""))
        self.nudges = 0

    def _offered(  # type: ignore[override]
        self, node: Mapping[str, Any], console: str, library: Any,
    ) -> list[tuple[SnippetDefinition, list[str]]]:
        return [(self.definition, [])] if console == self.definition.console else []

    async def _nudge(self, run: Any) -> None:
        """Redraw the prompt of a console that went quiet on a line no pattern
        knows: an asynchronous log message printed after the prompt (IOS
        without ``logging synchronous``) leaves the prompt out of sight."""
        if self.redisplay_key is None or self.nudges >= MAX_NUDGES:
            return
        age = run.session.console_output_age
        if age is None or age < NUDGE_QUIET:
            return
        if run.matcher.classify(tail_line(run.session.console_tail) or "") is not None:
            return
        self.nudges += 1
        await run.session.send_console(run.owner, self.redisplay_key)

    async def _read_until_prompt(self, run: Any, step: Any, timeout: float, *, expected: str = PROMPT_MODE) -> str:
        """As the engine reads, but a diagnostic command (a traceroute, a long
        ping) that outlives its step timeout is interrupted: the profile's
        interrupt keystroke, then the idle prompt again. Its output so far is
        kept and reported truncated; the run goes on and restores paging."""
        try:
            return await self._read_sliced(run, step, timeout, expected=expected)
        except RunFailure as failure:
            capture = getattr(step, "capture", None)
            if failure.reason != "prompt_timeout" or capture not in self.interruptible:
                raise
        for _attempt in range(INTERRUPT_ATTEMPTS):
            await run.session.send_console(run.owner, self.interrupt_key)
            try:
                response = await self._read_sliced(run, step, INTERRUPT_WAIT, expected=expected)
            except RunFailure as failure:
                if failure.reason != "prompt_timeout":
                    raise
                continue
            self.timed_out.add(capture)
            return response
        raise RunFailure(
            "command_timeout", f"{self._label(step)} outlived its time limit and did not stop when interrupted."
        )

    async def _read_sliced(self, run: Any, step: Any, timeout: float, *, expected: str = PROMPT_MODE) -> str:
        """As the engine reads, in slices: between slices a console that went
        quiet without a recognized line gets the redisplay key (:meth:`_nudge`).
        A slice is never shorter than the settle window, or the read inside it
        could never hold the prompt long enough to confirm it."""
        if self.redisplay_key is None:
            return await super()._read_until_prompt(run, step, timeout, expected=expected)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        window = max(NUDGE_QUIET, run.definition.limits.settle_seconds)
        while True:
            remaining = deadline - loop.time()
            try:
                return await super()._read_until_prompt(run, step, max(min(remaining, window), 0.0),
                                                        expected=expected)
            except RunFailure as failure:
                if failure.reason != "prompt_timeout":
                    raise
                if loop.time() >= deadline:
                    # The node may have stopped or the run been cancelled
                    # meanwhile: that, not the timeout, is the reason then.
                    self._check(run)
                    raise RunFailure(
                        "prompt_timeout",
                        f"{self._label(step)} did not return to the prompt within {timeout:g} seconds.",
                    ) from None
            await self._nudge(run)

    async def _await_idle_prompt(self, run: Any, timeout: float, what: str) -> None:
        try:
            await super()._await_idle_prompt(run, timeout, what)
            return
        except RunFailure as failure:
            if failure.reason != "unrecognized_prompt" or self.redisplay_key is None or self.nudges >= MAX_NUDGES:
                raise
        self.nudges += 1
        version = run.stream.version
        await run.session.send_console(run.owner, self.redisplay_key)
        await run.stream.wait_change(version, CLEANUP_KEY_WAIT)
        await super()._await_idle_prompt(run, timeout, what)

    def _capture(self, run: Any, step: Any, response: str) -> str:
        try:
            return super()._capture(run, step, response)
        except RunFailure as failure:
            # The command echoed and the console came back to its idle prompt
            # with nothing in between: an empty answer (``show vrrp`` without
            # VRRP), not a failure. A missing echo still fails the run.
            if failure.reason == "incomplete_capture":
                return ""
            raise

    def start(self, **kwargs: Any) -> dict[str, Any]:  # type: ignore[override]
        """As the engine starts, but a live run of the same user is
        ``run_in_progress`` rather than the engine's ``console_busy``."""
        username = kwargs.get("username")
        if any(run.actor == username for run in self._runs.values()):
            raise SnippetStartError("run_in_progress", _MESSAGES["run_in_progress"])
        return super().start(**kwargs)

    async def _captured(self, run: Any, step: Any, response: str) -> str:
        # Redacted, off the event loop, before it is published: the capture
        # file, its size in the record and every reader (run history, capture
        # reads, this module's result) only ever see the redacted text. A
        # redaction failure fails the run with nothing published.
        text = await super()._captured(run, step, response)
        return await asyncio.to_thread(_redact, self.profile, text)

    def _finalize(self, run: Any, status: str, reason: str | None, message: str | None) -> None:
        # A ``command_error`` message quotes one (short) line of the device's output.
        if message:
            try:
                message = _redact(self.profile, message)
            except console_profiles.ConsoleProfileError:
                message = "The run failed; its message could not be redacted, so it is not kept."
        super()._finalize(run, status, reason, message)

    async def _finish(self, run: Any, status: str, reason: str | None, message: str | None) -> None:
        if (status != STATUS_SUCCEEDED and not run.finalized and run.record.get("sent")
                and reason not in _NO_RECOVERY and run.session.ready):
            try:
                await self._recover(run)
            except asyncio.CancelledError:
                # The event loop is shutting this task down: no more awaits.
                self._finalize(run, STATUS_INTERRUPTED, "backend_restarted",
                               "The backend stopped while this run was running.")
                raise
            except Exception:  # noqa: BLE001 — recovery is best effort; the run still ends
                _logger.exception("assistant console run %s: recovery failed", run.id)
        await super()._finish(run, status, reason, message)

    async def _at_prompt(self, run: Any, timeout: float) -> bool:
        """Whether, within ``timeout``, the console goes quiet at the run's
        prompt. Judged from the run's own output since its last command was
        sent, so a prompt printed before that command never counts; log lines
        printed after the prompt do not hide it (#616)."""
        session = run.session
        settle = run.definition.limits.settle_seconds
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while session.ready and not run.cancel_requested:
            age = session.console_output_age
            if age is not None and age >= settle:
                line = run.stream.text.rsplit("\n", 1)[-1]
                kind = run.matcher.classify(line, prefer_modes=run.config_write)
                if kind != run.mode:
                    behind = line_behind_logs(run.stream.text)
                    if behind is not None:
                        kind = run.matcher.classify(behind, prefer_modes=run.config_write)
                return kind == run.mode
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.02)
        return False

    async def _restore(self, run: Any) -> list[str]:
        # A late stop may end the turn, but the console must finish restoring.
        if run.cancel_requested:
            raise RunCancelled()
        run.restoring_console = True
        return await super()._restore(run)

    async def _recover(self, run: Any) -> None:
        """After a failure: interrupt whatever still runs, whatever its class,
        until the idle prompt returns (bounded), then restore paging best
        effort. An explicit engine cancel can end recovery early. What
        stayed changed ends up in the record's ``unresolved_settings``."""
        loop = asyncio.get_running_loop()
        run.restoring_console = True
        run.cancel_requested = False
        restore_steps = max(len(run.definition.restore), 1)
        run.deadline = loop.time() + RECOVERY_QUIET + INTERRUPT_WAIT + RESTORE_TIMEOUT * restore_steps
        settled = await self._at_prompt(run, RECOVERY_QUIET)
        interrupt_deadline = loop.time() + INTERRUPT_WAIT
        for _attempt in range(INTERRUPT_ATTEMPTS):
            if settled or run.cancel_requested:
                break
            version = run.stream.version
            await run.session.send_console(run.owner, self.interrupt_key)
            await run.stream.wait_change(version, max(interrupt_deadline - loop.time(), 0.0))
            settled = await self._at_prompt(run, max(interrupt_deadline - loop.time(), 0.0))
        if not settled:
            _logger.info("assistant console run %s: the console did not return to its prompt", run.id)
            return
        with suppress(RunCancelled):
            await self._restore(run)


class _ConfigRunner(_CommandRunner):
    """The run engine applying one synthesized configuration definition (#562).

    ``layout`` says what each plan step is for
    (:class:`console_profiles.ConfigStep`). Each step must end at the prompt
    it expects; its answer is checked for errors once the prompt is back (the
    ``config`` errors where the profile sets them, else the profile's), so a
    failing line's whole answer is kept. A line answer is published as
    capture ``l<N>`` (redacted). Lines are sent unrecorded; the recording
    gets their redacted copy. A failure after anything was sent backs out
    (:meth:`_cleanup`): a commit or save is waited for, anything else is
    interrupted; the ``discard`` flow leaves configuration mode; then paging
    is restored.
    """

    def __init__(self, base: SnippetRunService, definition: SnippetDefinition, *, profile: Any,
                 layout: Sequence[Any], interrupt_key: str, redisplay_key: str | None,
                 allowed_hosts: Sequence[str] = ()) -> None:
        super().__init__(base, definition, profile=profile, interrupt_key=interrupt_key)
        rules = profile.config
        self.layout = tuple(layout)
        self.redisplay_key = redisplay_key
        self.profile_errors = tuple(re.compile(pattern) for pattern in profile.errors)
        self.config_errors = (
            tuple(re.compile(pattern) for pattern in rules.errors) if rules.errors else self.profile_errors
        )
        # Snapshot runs (#563): the checkpoint and restore flows' own errors, on top of the configuration errors.
        snapshot = getattr(profile, "snapshot", None)
        self.checkpoint_errors = self.config_errors + tuple(
            re.compile(pattern) for pattern in (snapshot.checkpoint_errors if snapshot else ())
        )
        self.restore_errors = self.config_errors + tuple(
            re.compile(pattern) for pattern in (snapshot.restore_errors if snapshot else ())
        )
        # The export's own rejection lines, looked for only at the start of its answer (never in the configuration);
        # the profile's errors when the snapshot section declares none.
        declared = snapshot.export_errors if snapshot is not None else None
        self.export_errors = (
            self.profile_errors if declared is None else tuple(re.compile(pattern) for pattern in declared)
        )
        self.export_end = re.compile(snapshot.export_end) if snapshot is not None and snapshot.export_end else None
        self.restore_success = (
            re.compile(snapshot.restore_success) if snapshot is not None and snapshot.restore_success else None
        )
        # Hosts besides the one at the start prompt that the console may show (a restore that sets the host name
        # back to the snapshot's is not another device).
        self.allowed_hosts = frozenset(host for host in allowed_hosts if host)
        self.export_text: str | None = None
        self.checkpoint_done = False
        self.restore_done = False
        self._restore_answers: list[str] = []
        self.discard_flow = tuple(rules.discard)
        self.session_pass = re.compile(rules.session_check.passes) if rules.session_check else None
        self.want: str = PROMPT_MODE  # the mode the console should show now
        self.last = {item.phase: index for index, item in enumerate(self.layout)}
        # What the record and the recording show of each step: lines redacted.
        self.shown = {
            step.index: (
                _redact_line(profile, step.command) if item.phase == "line"
                else "" if item.enter
                # A checkpoint file name is masked (console_profiles.GENERIC_REDACT).
                else _redact(profile, step.command) if item.phase in ("checkpoint", "restore")
                else step.command
            )
            for step, item in zip(definition.steps, self.layout, strict=True)
        }
        # The text after each line's first word: replaced wherever device
        # output repeats it (an IOS `% Ambiguous command: "<line>"`), on top
        # of the profile's patterns. Longest first, so no part is left over.
        self.tails = sorted({
            fragment for step, item in zip(definition.steps, self.layout, strict=True)
            if item.phase == "line" for fragment in _fragments(step.command)
        }, key=len, reverse=True)
        self.line_status: dict[int, str] = {}
        self.committed: bool | None = False if "commit" in self.last else None
        self.commit_sent = False
        self.changes_sent = False
        self.paging_sent = False  # paging was turned off, so it is restored
        self.start_prompt: str | None = None
        self.hosts: set[str] = set()
        self.saved: bool | None = False if "save" in self.last else None
        self.applied = False
        self.discarded: bool | None = None
        self.phase: str | None = None  # of the last step sent
        self._matcher: Any = None
        self._plan_redacted = False

    @property
    def cleanup_budget(self) -> float:
        """The longest :meth:`_cleanup` may take, in seconds."""
        limits = self.definition.limits
        waits = min(COMMIT_WAIT, limits.step_timeout) if set(_AWAITED_PHASES) & set(self.last) else 0.0
        steps = len(self.discard_flow) + max(len(self.definition.restore), 1)
        return RECOVERY_QUIET + 2 * CLEANUP_KEY_WAIT + waits + RESTORE_TIMEOUT * steps + 4 * limits.settle_seconds

    # -- reading ---------------------------------------------------------------

    def _label(self, step: Any) -> str:  # type: ignore[override]
        # Never the command: a line may hold a secret.
        if step is None:
            return "The restore step"
        item = self.layout[step.index]
        return f"Line {item.line + 1}" if item.phase == "line" else _PHASE_LABELS[item.phase]

    def _error_line(self, response: str, phase: str) -> str | None:
        patterns = {
            "paging_off": self.profile_errors, "session_check": self.profile_errors, "export": self.export_errors,
            "checkpoint": self.checkpoint_errors, "restore": self.restore_errors,
        }.get(phase, self.config_errors)
        lines = response.split("\n")
        if phase == "export":
            # The configuration printed may hold anything (a banner line `% Authorized access only %`): only the
            # first lines can tell that the device rejected the command. Log messages printed meanwhile do not
            # count, so they cannot push a rejection out of the window.
            lines = [line for line in lines if not console_profiles.ASYNC_LOG_RE.match(line)]
            lines = lines[: console_profiles.EXPORT_ERROR_LINES]
        for line in lines:
            if len(line) <= MAX_LINE_FOR_PATTERN and any(pattern.fullmatch(line) for pattern in patterns):
                return line
        return None

    def _prompt_failure(self, kind: str | None, what: str) -> RunFailure:  # type: ignore[override]
        if kind == _CONFIRM_MODE:
            return RunFailure("needs_confirmation", f"{what}: the console asks for a confirmation; nothing answered it.")
        # While configuration mode is expected, any other recognized prompt
        # (the idle prompt, user EXEC, the IOS Tcl shell, a sign-in) means
        # the console left configuration mode.
        if self.want == console_profiles.CONFIG_MODE and kind not in (None, "pager", console_profiles.CONFIG_MODE):
            return RunFailure("left_config_mode", f"{what}: the console left configuration mode.")
        return SnippetRunService._prompt_failure(kind, what)

    def _scrub(self, text: str) -> str:
        """``text`` with every line's text after its first word replaced."""
        for tail in self.tails:
            text = text.replace(tail, console_profiles.REDACTED)
        return text

    def _capture(self, run: Any, step: Any, response: str) -> str:
        try:
            return self._scrub(super()._capture(run, step, response))
        except RunFailure as failure:
            if failure.reason != "echo_missing":
                raise
        # IOS scrolls a line longer than the terminal sideways (``$`` and
        # backspaces), so its echo is not found: drop the first line, which is
        # that garbled echo, and keep the answer after it.
        body = response.strip("\n").partition("\n")[2].strip("\n")
        return self._scrub(body) + "\n" if body else ""

    def _finalize(self, run: Any, status: str, reason: str | None, message: str | None) -> None:
        if not self.paging_sent:
            # Paging was never turned off: there is nothing to restore or to report unresolved.
            run.record["restore"] = []
        # A message may quote device output that repeats a line.
        super()._finalize(run, status, reason, self._scrub(message) if message else message)

    def _persist(self, run: Any) -> None:
        # The plan lists the configuration lines: redacted as echoed at a
        # configuration prompt, before the record is first written.
        if not self._plan_redacted:
            self._plan_redacted = True
            for entry in run.record.get("plan") or ():
                if entry.get("index") in self.shown:
                    entry["command"] = self.shown[entry["index"]]
        super()._persist(run)

    # -- running ---------------------------------------------------------------

    async def _execute(self, run: Any) -> None:
        # Errors are judged per step once its prompt is back (_step); paging
        # restore keeps the engine's own check (_restore).
        self._matcher = run.matcher
        run.matcher = dataclasses.replace(run.matcher, errors=())
        # The device the lines are meant for: the one at the prompt the run
        # armed from.
        self.start_prompt = (tail_line(run.session.console_tail) or "").strip() or None
        self.hosts = {_prompt_host(self.start_prompt)} | self.allowed_hosts if self.start_prompt else set()
        limit = run.definition.limits.run_timeout
        run.deadline = run.started + max(limit - CLEANUP_RESERVE, limit / 2)
        status, reason, message = STATUS_FAILED, None, None
        try:
            for step, item in zip(run.plan.steps, self.layout, strict=True):
                self._check(run)
                run.record["current_step"] = step.index + 1
                await self._step(run, step, item)
            run.record["unresolved_settings"] = await self._restore(run)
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
            self._finalize(run, STATUS_INTERRUPTED, "backend_restarted", "The backend stopped while this run was running.")
            raise
        except Exception:  # noqa: BLE001 — a run must always end in a known state
            _logger.exception("assistant configuration run %s failed unexpectedly", run.id)
            reason, message = "internal_error", "The run ended because of an unexpected server error."
        finally:
            if not run.finalized:
                await self._finish(run, status, reason, message)

    async def _restore(self, run: Any) -> list[str]:
        self.want = PROMPT_MODE
        if self._matcher is not None:
            run.matcher = self._matcher
        return await super()._restore(run)

    def _unconfirmed(self, item: Any, failure: str | None = None) -> None:
        """A step was sent and the run ended before it was confirmed."""
        if item.phase == "line":
            confirmed = failure in ("left_config_mode", "needs_confirmation")
            self.line_status[item.line] = LINE_ERROR if confirmed else LINE_UNKNOWN
        elif item.phase == "commit":
            self.committed = None
        elif item.phase == "save":
            self.saved = None

    async def _step(self, run: Any, step: Any, item: Any) -> None:
        """Send one step from its verified prompt and check how it ended."""
        limits = run.definition.limits
        record = run.record
        expected = {
            console_profiles.EXPECT_READY: PROMPT_MODE, console_profiles.EXPECT_CONFIG: console_profiles.CONFIG_MODE,
        }.get(item.expect, item.expect)  # else a snapshot step's own answer pattern (a mode of this definition)
        label = self._label(step)
        self.want = run.mode
        await self._await_idle_prompt(run, limits.step_timeout, label)
        self.want = expected
        run.stream.mark()
        run.scanned = 0
        record["pending_capture"] = step.capture
        entry = self._dispatch(run, record["sent"], step.index)
        self.phase = item.phase
        self.commit_sent = self.commit_sent or item.phase == "commit"
        self.changes_sent = self.changes_sent or item.phase in _CHANGING_PHASES
        self.paging_sent = self.paging_sent or item.phase == "paging_off"
        try:
            if item.phase == "line":
                # The recording gets the redacted line, the device the line.
                run.session.record_input(run.owner, self.shown[step.index] + "\r")
                await run.session.send_console(run.owner, step.command + "\r", record=False)
            elif item.enter:
                await run.session.send_console(run.owner, "\r")
            else:
                await run.session.send_console(run.owner, step.command + "\r")
            response = await self._read_until_prompt(run, step, limits.step_timeout, expected=expected)
        except RunFailure as failure:
            entry["status"] = DISPATCH_UNKNOWN if failure.reason in UNCONFIRMED_REASONS else DISPATCH_FAILED
            self._unconfirmed(item, failure.reason)
            if item.phase == "line":
                await self._keep_line(run, step, run.stream.text)
            if item.phase == "config_enter" and failure.reason == "left_config_mode":
                raise RunFailure("config_enter_failed", f"{label}: the console did not enter configuration mode.") from None
            raise
        except (RunCancelled, ConsoleUnavailable, ConsoleStalled):
            entry["status"] = DISPATCH_UNKNOWN  # dispatched, never confirmed
            self._unconfirmed(item)
            raise
        run.mode = expected
        if item.phase == "line":
            self.hosts.update(_hostname_set_by(step.command))
        host = _prompt_host(self._current_line(run))
        # A snapshot step may end at a question of its own (``Destination filename [...]?``): no host there.
        at_prompt = expected in (PROMPT_MODE, console_profiles.CONFIG_MODE)
        if at_prompt and self.hosts and host not in self.hosts:
            entry["status"] = DISPATCH_FAILED
            if item.phase == "line":
                self.line_status[item.line] = LINE_ERROR
                await self._keep_line(run, step, response)
            self._persist(run)
            raise RunFailure(
                "prompt_changed",
                f"{label}: the console now shows another device's prompt; nothing more was typed.",
            )
        if item.phase == "session_check" and not any(
            len(line) <= MAX_LINE_FOR_PATTERN and self.session_pass.fullmatch(line.strip())
            for line in response.split("\n")
        ):
            entry["status"] = DISPATCH_FAILED
            self._persist(run)
            raise RunFailure("nested_session", _MESSAGES["nested_session"])
        error = self._error_line(response, item.phase)
        entry["status"] = DISPATCH_FAILED if error else DISPATCH_DONE
        if item.phase == "line":
            self.line_status[item.line] = LINE_ERROR if error else LINE_OK
            await self._keep_line(run, step, response)
        record["pending_capture"] = None
        self._persist(run)
        if error:
            raise RunFailure(
                _CONFIG_ERRORS[item.phase], f"{label} reported an error: {_sanitize_line(self._scrub(error))}",
            )
        last = self.last.get(item.phase) == step.index
        if item.phase == "export":
            # Redacted, then without log messages and without what the console printed after its last line
            # (#601), off the event loop; kept in memory for the caller only, never published to a file.
            captured = self._capture(run, step, response)
            matcher, end = run.matcher, self.export_end

            def redacted_and_cleaned() -> tuple[str, bool]:
                return _clean_export(
                    _redact(self.profile, captured), end, lambda line: matcher.classify(line) == PROMPT_MODE,
                )

            self.export_text, complete = await asyncio.to_thread(redacted_and_cleaned)
            limit = getattr(getattr(self.profile, "snapshot", None), "max_chars", None)
            if limit is not None and len(self.export_text) > limit:
                # Nothing after it runs (no checkpoint of a configuration the snapshot cannot hold).
                raise RunFailure("export_truncated", f"{label} is longer than the profile's {limit} characters.")
            if not complete:
                # Cut short (no `end` line on IOS): never kept, and nothing after it runs.
                raise RunFailure("export_incomplete", f"{label} ended before its last line.")
        elif item.phase == "restore":
            self._restore_answers.append(response)
            if last:
                self._confirm_restored(label)
        elif last and item.phase == "checkpoint":
            self.checkpoint_done = True
        if last and item.phase == "commit":
            self.committed = True
        # Applied once the last line (or its commit) went through; a save-only run once it saved.
        applied_by = "commit" if "commit" in self.last else "line" if "line" in self.last else "save"
        if last and item.phase == applied_by:
            self.applied = True
        if last and item.phase == "save":
            self.saved = True

    def _confirm_restored(self, label: str) -> None:
        """The last restore step ended without an error: with ``restore_success``, one line of the restore's
        answers must say it finished."""
        if self.restore_success is not None and not any(
            len(line) <= MAX_LINE_FOR_PATTERN and self.restore_success.fullmatch(line.strip("\r"))
            for answer in self._restore_answers for line in answer.split("\n")
        ):
            raise RunFailure("restore_unconfirmed", f"{label} did not report that it finished.")
        self.restore_done = True

    async def _keep_line(self, run: Any, step: Any, response: str) -> None:
        """Publish a line's (redacted) answer as its capture."""
        text = await self._captured(run, step, response)
        self._publish(run, step.capture, text)

    # -- backing out -----------------------------------------------------------

    async def _finish(self, run: Any, status: str, reason: str | None, message: str | None) -> None:
        if (status != STATUS_SUCCEEDED and not run.finalized and run.record.get("sent")
                and reason not in _NO_RECOVERY and reason != "nested_session" and run.session.ready):
            try:
                # Another device's prompt: back out only from a prompt the
                # profile recognizes, without any interrupt or redisplay key.
                await self._cleanup(run, keys=reason != "prompt_changed")
            except asyncio.CancelledError:
                self._finalize(run, STATUS_INTERRUPTED, "backend_restarted",
                               "The backend stopped while this run was running.")
                raise
            except Exception:  # noqa: BLE001 — backing out is best effort; the run still ends
                _logger.exception("assistant configuration run %s: backing out failed", run.id)
        # Not _CommandRunner._finish: its recovery would not leave configuration mode.
        await SnippetRunService._finish(self, run, status, reason, message)

    def _current_line(self, run: Any) -> str:
        """The console's current line, from the run's output since its last
        send; asynchronous log lines printed after it do not hide it (#616)."""
        line = line_behind_logs(run.stream.text)
        if line is not None:
            return line
        return run.stream.text.rsplit("\n", 1)[-1]

    async def _settled_mode(self, run: Any, timeout: float, *, wanted: tuple[str, ...] = ()) -> str | None:
        """The console's mode once it has been quiet for the settle window
        (``None``: not recognized, or still printing at ``timeout``). With
        ``wanted``, keep waiting until the mode is one of them.

        Judged from the run's own output since its last command was sent,
        after one settle window, so an answer still on its way (the echo of a
        line sent just before a cancel) is never mistaken for the prompt
        before it. Never waits past the run's deadline.
        """
        session = run.session
        settle = run.definition.limits.settle_seconds
        loop = asyncio.get_running_loop()
        deadline = min(loop.time() + timeout, run.deadline)
        await asyncio.sleep(max(min(settle, deadline - loop.time()), 0.0))
        mode = None
        while session.ready and not run.cancel_requested:
            age = session.console_output_age
            if age is not None and age >= settle:
                mode = run.matcher.classify(self._current_line(run))
                if not wanted or mode in wanted:
                    return mode
            if loop.time() >= deadline:
                return mode if not wanted else None
            await asyncio.sleep(0.02)
        return None

    async def _cleanup(self, run: Any, *, keys: bool = True) -> None:
        """After a failure or cancel: bring the console back to its prompt and
        out of configuration mode, then restore paging. A commit or save that
        may still run is waited for, never interrupted; anything else gets the
        interrupt key, then the redisplay key. An explicit engine cancel
        can end recovery early."""
        loop = asyncio.get_running_loop()
        config = console_profiles.CONFIG_MODE
        run.restoring_console = True
        run.cancel_requested = False
        run.deadline = loop.time() + self.cleanup_budget
        if self.phase in _AWAITED_PHASES:
            mode = await self._settled_mode(run, min(COMMIT_WAIT, run.definition.limits.step_timeout),
                                            wanted=(PROMPT_MODE, config))
        else:
            mode = await self._settled_mode(run, RECOVERY_QUIET)
            if keys and mode is not None and mode.startswith(console_profiles.SNAPSHOT_MODE_PREFIX):
                # A snapshot step's own question (IOS `Destination filename [nova-….cfg]?`): typed text becomes
                # the answer (`n` would name a file "n") and interrupt keys are ignored there, so the one way back
                # is Enter, which only finishes the checkpoint file the run named. A question it asks next
                # (overwrite? [confirm]) is declined below.
                version = run.stream.version
                await run.session.send_console(run.owner, "\r")
                await run.stream.wait_change(version, max(min(CLEANUP_KEY_WAIT, run.deadline - loop.time()), 0.0))
                mode = await self._settled_mode(run, CLEANUP_KEY_WAIT)
            if mode == _CONFIRM_MODE and keys:
                # A question the failed line asked: answer no, so the console
                # does not stay at it (`[yes/no]` takes a word, `[confirm]` a key).
                answer = "no\r" if "[yes/no]" in self._current_line(run) else "n"
                version = run.stream.version
                await run.session.send_console(run.owner, answer)
                await run.stream.wait_change(version, max(min(CLEANUP_KEY_WAIT, run.deadline - loop.time()), 0.0))
                mode = await self._settled_mode(run, CLEANUP_KEY_WAIT)
            for key in (self.interrupt_key, self.redisplay_key or self.interrupt_key) if keys else ():
                if mode in (PROMPT_MODE, config) or run.cancel_requested or not run.session.ready:
                    break
                if mode == _CONFIRM_MODE or (mode or "").startswith(console_profiles.SNAPSHOT_MODE_PREFIX):
                    # Still at a question: an interrupt is ignored there and the next Enter would confirm it.
                    break
                version = run.stream.version
                await run.session.send_console(run.owner, key)
                await run.stream.wait_change(version, max(min(CLEANUP_KEY_WAIT, run.deadline - loop.time()), 0.0))
                mode = await self._settled_mode(run, CLEANUP_KEY_WAIT)
        if mode == config:
            run.mode = mode
            self.discarded = await self._discard(run, verified=True)
            mode = run.mode
        elif keys and mode != PROMPT_MODE and self._current_line(run).rstrip().endswith(")#"):
            # A configuration sub-mode the profile does not know: back out anyway.
            self.discarded = await self._discard(run, verified=False)
            mode = run.mode if self.discarded else None
        if mode != PROMPT_MODE:
            if self.discarded is None:
                self.discarded = False  # not known to be out of configuration mode
            _logger.info("assistant configuration run %s: the console did not return to its prompt", run.id)
            return
        run.mode = PROMPT_MODE
        if not self.paging_sent:
            return  # paging was never turned off (the run stopped at its session check): nothing to restore
        with suppress(RunCancelled):
            await self._restore(run)

    async def _discard(self, run: Any, *, verified: bool) -> bool:
        """Type the ``discard`` flow; whether it ended at the idle prompt
        without an error. ``verified``: the console sits at a recognized
        configuration prompt (else the first step is sent without that check).
        Each step is recorded under ``discard``."""
        entries = run.record.setdefault("discard", [])
        for index, flow in enumerate(self.discard_flow):
            expected = PROMPT_MODE if flow.expect == console_profiles.EXPECT_READY else console_profiles.CONFIG_MODE
            entry = {"command": flow.send, "status": DISPATCH_PENDING}
            dispatched = False
            try:
                self.want = run.mode
                if verified or index:
                    await self._await_idle_prompt(run, RESTORE_TIMEOUT, f"Discard step {index + 1}")
                self.want = expected
                run.stream.mark()
                run.scanned = 0
                entries.append(entry)
                dispatched = True
                self._persist(run)
                await run.session.send_console(run.owner, flow.send + "\r")
                response = await self._read_until_prompt(run, None, RESTORE_TIMEOUT, expected=expected)
            except (RunFailure, RunCancelled, ConsoleUnavailable, ConsoleStalled) as exc:
                if dispatched:
                    entry["status"] = DISPATCH_UNKNOWN
                self._persist(run)
                _logger.info("assistant configuration run %s: discard failed (%s)", run.id,
                             getattr(exc, "reason", type(exc).__name__))
                return False
            run.mode = expected
            entry["status"] = DISPATCH_FAILED if self._error_line(response, "discard") else DISPATCH_DONE
            self._persist(run)
            if entry["status"] != DISPATCH_DONE:
                return False
        return run.mode == PROMPT_MODE


class _CommandAutomation(LabConsoleAutomationService):
    """Headless attachments for one command run, sharing the process service's
    attachment table (concurrency limits and console exclusivity). Arming is
    this module's prepare phase instead of the single wake keystroke."""

    def __init__(self, base: LabConsoleAutomationService, runner: _CommandRunner,
                 arm: Callable[[AttachedConsole], Any] | None = None) -> None:
        super().__init__()
        self.base = base
        self.view = runner
        self.arm = arm
        self._active = base._active
        self._pending = base._pending

    def _runner(self) -> SnippetRunService:
        return self.view

    def _recorder(self) -> ConsoleRecordingService:
        return self.base._recorder()

    def _plan(
        self, target: Any, snippet_id: str, revision: object, variables: object, kinds: tuple[str, ...],
        *, builtin_only: bool = False,
    ) -> tuple[SnippetDefinition, str, RenderedPlan]:
        # The profile classified every command; the headless grammar does not
        # know profile verbs (``ping … count 3``), so it is not asked again.
        definition = self.view.definition
        return definition, READ_ONLY, SnippetRunService._render(definition, revision, variables)

    async def _arm(self, attached: AttachedConsole) -> None:
        if self.arm is None:
            await super()._arm(attached)
            return
        await self.arm(attached)


# ---------------------------------------------------------------------------
# Prepare phase: reach the idle prompt through the profile's flows
# ---------------------------------------------------------------------------


def _at_startup_banner(session: RecordingSession) -> bool:
    """Whether the last line the console printed, blank lines aside, is the
    IOS post-boot banner: no command line is being edited there."""
    lines = [line for line in clean_console_text(session.console_tail).split("\n") if line.strip()]
    return bool(lines) and IOS_STARTUP_BANNER.fullmatch(lines[-1]) is not None


def _flow(steps: Any) -> list[Any]:
    """A profile flow as steps; a bare command is a step for any mode."""
    return [
        SimpleNamespace(when=None, send=step, secret=False, optional=False) if isinstance(step, str) else step
        for step in (steps or ())
    ]


class _Prepare:
    """Drives one console from wherever it is to the profile's idle prompt."""

    def __init__(self, profile: Any, definition: SnippetDefinition, values: Mapping[str, str], *,
                 node_name: str = "", saved_sign_in: bool = False) -> None:
        self.profile = profile
        self.values = dict(values)
        # The node's own name, and whether the sign-in would type a field the
        # user saved: a sign-in prompt whose host part the profile can extract
        # is signed in only when it names the node (#619).
        self.node_name = node_name
        self.saved_sign_in = saved_sign_in
        self.matcher = ConsoleMatcher(
            prompt=re.compile(profile.prompt),
            modes={name: re.compile(pattern) for name, pattern in (profile.modes or {}).items()},
            errors=(),
            pager=re.compile(profile.pager) if profile.pager else None,
        )
        self.settle = max(float(definition.limits.settle_seconds), PREPARE_SETTLE)
        self.flows = [("ready", _flow(profile.flows.ready)), ("login", _flow(profile.flows.login))]
        self.redisplay_key = REDISPLAY_KEYS.get(getattr(profile, "id", ""))

    def classify(self, session: RecordingSession) -> tuple[str, str | None]:
        """The console's current line and its mode (``None``: not recognized)."""
        line = tail_line(session.console_tail) or ""
        return line, (self.matcher.classify(line) if line.strip() else None)

    def render(self, send: str) -> str | None:
        """``send`` with its variables filled in, or ``None`` when one is missing."""
        missing = False

        def value(match: re.Match[str]) -> str:
            nonlocal missing
            found = self.values.get(match.group(1))
            if not found:
                missing = True
                return ""
            return found

        text = _VARIABLE.sub(value, send)
        return None if missing else text

    def next_step(self, kind: str, last: tuple[str, int] | None) -> tuple[str, int, Any] | None:
        """The flow step for mode ``kind``: the one that follows the last step
        sent in the same flow, else the sign-in flow's, else the first."""
        candidates = [
            (name, index, step)
            for name, steps in self.flows
            for index, step in enumerate(steps)
            if step.when == kind
        ]
        if not candidates:
            return None
        if last is not None:
            for candidate in candidates:
                if candidate[0] == last[0] and candidate[1] == last[1] + 1:
                    return candidate
        return next((item for item in candidates if item[0] == "login"), candidates[0])

    def typed_since_prompt(self, session: RecordingSession) -> bool:
        """Whether the browser typed anything the console has not answered
        with a recognized prompt since: a partial command stays "typed" even
        when a log line printed after it."""
        position = session.console_input_position
        if position is None:
            return False
        after = clean_console_text(session.console_tail[position:]).split("\n")
        return not any(self.matcher.classify(line) is not None for line in after if line.strip())

    def behind_logs(self, session: RecordingSession) -> tuple[str, str] | None:
        """The console's line and mode when only asynchronous log lines
        (:data:`console_profiles.ASYNC_LOG_RE`, such as IOS ``%SYS-5-CONFIG_I``
        without ``logging synchronous``) and blank lines follow a line the
        profile recognizes: the device is still at that line. ``None``
        otherwise."""
        line = line_behind_logs(clean_console_text(session.console_tail))
        if line is None:
            return None
        kind = self.matcher.classify(line)
        return (line, kind) if kind is not None else None

    def _mode_pattern(self, name: str | None) -> re.Pattern[str] | None:
        if name == PROMPT_MODE:
            return self.matcher.prompt
        return self.matcher.modes.get(name) if name else None

    @staticmethod
    def _earlier_lines(session: RecordingSession) -> list[str]:
        """The console's non-blank lines before its current one, oldest first."""
        lines = clean_console_text(session.console_tail).split("\n")
        return [line for line in lines[:-1] if line.strip()]

    def answered_flow(self, session: RecordingSession, kind: str) -> tuple[str, int, Any] | None:
        """The sign-in step for mode ``kind`` whose flow the console's
        previous line shows was in progress: that line is the previous step
        as sent at its own prompt (``Username: admin``). ``None`` when no
        step, or more than one, fits.

        Only the sign-in flow is considered: an enable password prompt is
        answered only right after this run's own ``enable`` (``R2>enable``
        may be a session opened to another device).
        """
        earlier = self._earlier_lines(session)
        if not earlier or len(earlier[-1]) > _MAX_CONTEXT_LINE:
            return None
        previous = earlier[-1].rstrip()
        found = []
        for name, steps in self.flows:
            if name != "login":
                continue
            for index, step in enumerate(steps):
                if step.when != kind or index == 0:
                    continue
                prior = steps[index - 1]
                text = self.render(prior.send) if not prior.secret else None
                pattern = self._mode_pattern(prior.when)
                if not text or pattern is None or not previous.endswith(text):
                    continue
                prompt = previous[: len(previous) - len(text)]
                if pattern.fullmatch(prompt) and not self.bindable_sign_in(prompt):
                    # The sign-in prompt the saved user name was typed at does
                    # not name this node: its password is never typed (#619).
                    continue
                found.append((name, index, step))
        return found[0] if len(found) == 1 else None

    def _own_command(self, line: str) -> str | None:
        """The command typed on ``line`` at the node's own prompt, if it is one."""
        if len(line) > _MAX_CONTEXT_LINE:
            return None
        patterns = [self.matcher.prompt, *(self.matcher.modes[name] for name in _OWN_PROMPT_MODES
                                           if name in self.matcher.modes)]
        for end in range(1, len(line)):
            rest = line[end:].strip()
            if rest and any(pattern.fullmatch(line[:end]) for pattern in patterns):
                return rest
        return None

    def maybe_nested(self, session: RecordingSession) -> bool:
        """Whether the sign-in prompt now shown may belong to another device:
        the last command typed at the node's own prompt (before any post-boot
        banner) is not one that ends the node's session."""
        for line in reversed(self._earlier_lines(session)):
            if IOS_STARTUP_BANNER.fullmatch(line):
                return False
            command = self._own_command(line)
            if command is not None:
                return command.split()[0].lower() not in _LOGOUT_WORDS
        return False

    def prompt_host(self, line: str) -> str | None:
        """The host the console's sign-in prompt names, when the profile's
        ``login`` pattern can extract one (a pattern may name a group
        ``host``, VyOS ``<hostname> login:``). ``None`` when it cannot (IOS
        ``Username:`` carries none), so a sign-in there stays unbound (#619)."""
        pattern = self.matcher.modes.get("login")
        if pattern is None:
            return None
        match = pattern.fullmatch(line.strip())
        if match is None:
            return None
        try:
            return match.group("host")
        except IndexError:  # the pattern names no ``host`` group
            return None

    def bindable_sign_in(self, line: str) -> bool:
        """Whether the sign-in flow may be typed at the console's sign-in
        prompt: where the profile can extract the prompt's host part, a saved
        sign-in is typed only when it names the node itself — a redrawn
        prompt for another device (a console server, a session to a
        neighbour) gets nothing typed (#619). ``True`` when the prompt
        carries no host the profile can extract (IOS ``Username:``), or the
        sign-in would type only the profile's public defaults."""
        host = self.prompt_host(line)
        if host is None or not self.saved_sign_in:
            return True
        return host.casefold() == self.node_name.casefold()

    def login_complete(self, index: int) -> bool:
        """Whether every step of the sign-in flow from ``index`` can be typed."""
        steps = dict(self.flows)["login"]
        return all(step.optional or self.render(step.send) is not None for step in steps[index:])

    @staticmethod
    async def _quiet(session: RecordingSession, settle: float, deadline: float) -> bool:
        """Wait until the console has been quiet ``settle`` seconds; ``False`` at the deadline."""
        loop = asyncio.get_running_loop()
        await asyncio.sleep(min(settle, max(deadline - loop.time(), 0.0)))
        while True:
            if not session.ready:
                raise ConsoleCommandError("console_disconnected")
            age = session.console_output_age
            if age is None or age >= settle:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.02)

    async def _send(self, session: RecordingSession, owner: object, text: str, *, record: bool,
                    answered: asyncio.Event, deadline: float, required: bool = True) -> bool:
        """Type ``text`` and wait for the device to answer. ``required=False``
        (the wake ^C): silence is an answer too — an idle IOS prompt prints
        nothing for ^C — so the wait is short and its timeout is not an error.
        Returns whether the device printed anything."""
        loop = asyncio.get_running_loop()
        answered.clear()
        try:
            await asyncio.wait_for(session.send_console(owner, text, record=record), SEND_TIMEOUT)
        except (ConsoleStalled, TimeoutError):
            raise ConsoleCommandError("console_unresponsive") from None
        except ConsoleUnavailable:
            raise ConsoleCommandError("console_disconnected") from None
        wait = max(min(PREPARE_STEP_TIMEOUT if required else SILENT_WAKE_WAIT, deadline - loop.time()), 0.0)
        try:
            await asyncio.wait_for(answered.wait(), wait)
        except TimeoutError:
            if not required:
                return False
            raise ConsoleCommandError(
                "console_not_idle", "The console did not answer while it was being prepared."
            ) from None
        return True

    async def run(self, session: RecordingSession, owner: object, *, shared: bool) -> None:
        """Bring the console to the idle prompt; ``owner`` holds its input."""
        answered = asyncio.Event()
        session.set_output_tap(owner, lambda _data: answered.set())
        try:
            await self._run(session, owner, shared=shared, answered=answered)
        finally:
            with suppress(ConsoleUnavailable):
                session.set_output_tap(owner, None)

    async def _run(self, session: RecordingSession, owner: object, *, shared: bool, answered: asyncio.Event) -> None:
        """``shared``: the user's own console. It is used only as it stands at
        the profile's idle (privileged) prompt; anything else refuses with
        nothing typed — no wake keystroke, setup answer, sign-in or enable."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + PREPARE_TIMEOUT
        wakes = sends = 0
        interrupted = redisplayed = wake_silent = activated = False
        last: tuple[str, int] | None = None
        sent: set[tuple[str, int]] = set()
        secret_sent = False
        # After a key the console answered: until when to wait for its next
        # prompt, whether that key was a sign-in or enable step, and its echo
        # when it was the wake ^C (#618).
        awaiting: tuple[float, bool, str] | None = None
        redraws = 0
        while True:
            if not await self._quiet(session, self.settle, deadline):
                raise ConsoleCommandError("console_not_idle", "The console kept printing; it never settled at a prompt.")
            line, kind = self.classify(session)
            if shared and (session.console_input_pending or self.typed_since_prompt(session)):
                raise ConsoleCommandError("user_typing")
            if kind == PROMPT_MODE:
                return
            if kind == "pager":
                raise ConsoleCommandError("unexpected_paging")
            if shared:
                # Nothing is typed into the user's console to change its state:
                # it would stay changed (privileged, signed in, past a dialog).
                if kind == _CONFIRM_MODE:
                    raise ConsoleCommandError("console_needs_answer")
                if kind is None or kind in ("config", "tcl"):
                    raise ConsoleCommandError("user_busy")
                raise ConsoleCommandError("privilege_required", _SHARED_EXEC)
            hidden = self.behind_logs(session) if kind is None else None
            if hidden is not None and hidden[1] != PROMPT_MODE and awaiting is not None and awaiting[1]:
                # After a sign-in or enable step this run typed, a line behind
                # log lines may be one the device printed before its answer:
                # the password prompt the secret was typed at, or banner text
                # that looks like a mode. Only a step that types something and
                # answers another prompt (``enable`` at user EXEC) goes on;
                # otherwise the run waits for the next prompt below. A bare
                # RETURN (the IOS boot banner) would submit a line of the
                # sign-in.
                step = self.next_step(hidden[1], last)
                just_typed = last is not None and dict(self.flows)[last[0]][last[1]].when == hidden[1]
                if step is None or just_typed or not step[2].send:
                    hidden = None
            if hidden is not None and hidden[1] != PROMPT_MODE:
                # Log lines printed after a prompt the profile knows: the
                # device is at that prompt, and its step is typed as at the
                # prompt itself. From here on ``hidden`` is only ever the
                # idle prompt.
                awaiting = None
                (line, kind), hidden = hidden, None
                if kind == "pager":
                    raise ConsoleCommandError("unexpected_paging")
            if kind is not None:
                awaiting = None
            elif awaiting is not None and (awaiting[1] or not _at_startup_banner(session)):
                # The console answered the last key this run typed, but its
                # next prompt is not drawn yet: ``login`` and PAM print
                # ``Password:`` well after the user name's echo, and agetty
                # redraws an ended sign-in after a pause (#610). Wait for
                # more output with nothing typed. After a sign-in or enable
                # step no wake key follows (^C or RETURN would land in the
                # sign-in or the enable password prompt): the run ends here
                # instead, even at the IOS post-boot banner (whose RETURN
                # would submit a line of the sign-in). An idle prompt behind
                # log lines is redrawn (below) with the redisplay key at once
                # (IOS Ctrl-R only redraws the line), but with ^C only once
                # the step timeout passed with nothing more printed: a prompt
                # in a post-login banner may come before the shell reads its
                # input. A line holding only the echo of the wake ^C is no
                # prompt either (#618). Otherwise a line the console has
                # finished drawing goes on to the wake keys as before.
                answer_by, sign_in, echo = awaiting
                if (sign_in and (hidden is None or not self.redisplay_key)) or (
                    line.strip() in ("", echo) and hidden is None
                ):
                    if answered.is_set():
                        wake_silent = False  # the last wake key's answer counts (below)
                    answered.clear()
                    remaining = min(answer_by, deadline) - loop.time()
                    if remaining > 0:
                        with suppress(TimeoutError):
                            await asyncio.wait_for(answered.wait(), remaining)
                        if answered.is_set():
                            continue
                    if sign_in and hidden is None:
                        raise ConsoleCommandError(
                            "console_not_idle",
                            "After the sign-in or enable step the console's last line is not a prompt it "
                            "recognizes. Nothing more was typed.",
                        )
                awaiting = None
            if hidden is not None:
                # The idle prompt behind log lines: redrawn (the redisplay
                # key, else ^C on an empty line) so the run starts from it.
                if redraws >= MAX_REDRAWS:
                    raise ConsoleCommandError(
                        "console_not_idle", "Log lines keep hiding the console's prompt; it was not redrawn."
                    )
                redraws += 1
                sends += 1
                await self._send(session, owner, self.redisplay_key or WAKE_INTERRUPT, record=True,
                                 answered=answered, deadline=deadline, required=False)
                continue
            if sends >= MAX_PREPARE_SENDS or loop.time() >= deadline:
                raise ConsoleCommandError("console_not_idle")
            if kind is None:
                # Not a prompt the profile knows. RETURN at the post-boot banner,
                # where no command line can be edited. Otherwise ^C on a headless
                # console; if it drew nothing, the profile's redisplay key; and if
                # every wake key drew nothing, one RETURN (#572): a console that
                # answers neither has no interactive line (an ended IOS session,
                # a sign-in prompt printed before this attachment), so RETURN can
                # only start a session or redraw the prompt. Any output the
                # profile does not know is refused without RETURN. (Known limit:
                # a console left halfway through an IOS raw-text paste, such as a
                # certificate ending "with a blank line", may also stay silent.)
                if wakes >= MAX_WAKES:
                    raise ConsoleCommandError("console_not_idle")
                if answered.is_set():
                    # The last wake key was answered after its short wait (a slow
                    # device): that output counts, so silence no longer holds.
                    wake_silent = False
                silent_key = False
                if _at_startup_banner(session):
                    key = WAKE_RETURN
                elif not interrupted:
                    key, silent_key = WAKE_INTERRUPT, True
                    interrupted = True
                elif self.redisplay_key and not redisplayed and wake_silent:
                    # Ctrl-R means something else outside IOS (e.g. a shell's
                    # history search), so only after a silent ^C.
                    key, silent_key = self.redisplay_key, True
                    redisplayed = True
                elif wake_silent and not activated:
                    key = WAKE_RETURN
                    activated = True
                else:
                    raise ConsoleCommandError(
                        "console_not_idle", "The console did not show a prompt it recognizes after the wake keys."
                    )
                wakes += 1
                sends += 1
                printed = await self._send(session, owner, key, record=True, answered=answered, deadline=deadline,
                                           required=not silent_key)
                if key == WAKE_INTERRUPT:
                    wake_silent = not printed
                elif silent_key:
                    wake_silent = wake_silent and not printed
                echo = WAKE_INTERRUPT_ECHO if key == WAKE_INTERRUPT else ""
                awaiting = (loop.time() + WAKE_REDRAW_WAIT, False, echo) if printed else None
                continue
            found = self.next_step(kind, last)
            if found is not None and found[2].secret and last != (found[0], found[1] - 1):
                if secret_sent:
                    # The password prompt again after this run typed a secret:
                    # the device rejected it (IOS asks for the enable secret
                    # up to three times). One attempt only.
                    raise ConsoleCommandError("login_failed")
                # A password prompt this run did not cause: answer it only
                # when the previous line shows which flow asked.
                found = self.answered_flow(session, kind)
                if found is None:
                    raise ConsoleCommandError(
                        "console_not_idle",
                        "The console asks for a password and it is not clear what for. Nothing was typed.",
                    )
            if found is not None and found[0] == "login" and found[1] == 0 and ("login", 0) not in sent:
                # The sign-in flow's first step, which this run has not typed:
                # after a ready step (an answered boot banner) too, where the
                # banner and the sign-in prompt are the node's own.
                if self.maybe_nested(session):
                    raise ConsoleCommandError(
                        "console_not_idle",
                        "The sign-in prompt may belong to a session opened from this node's console. Nothing was typed.",
                    )
                if not self.bindable_sign_in(line):
                    # A saved sign-in goes only to a sign-in prompt that names
                    # this node; a fresh tail cannot show the command that
                    # opened a session to another device, so its host is the
                    # check that remains (#619).
                    raise ConsoleCommandError(
                        "console_not_idle",
                        "The console shows a sign-in prompt that does not name this node. Nothing was typed; "
                        "sign in on the console yourself, then run the command again.",
                    )
            if found is None:
                if kind == "config":
                    exits = _flow(self.profile.flows.config_exit)
                    if not exits or ("config_exit", 0) in sent:
                        raise ConsoleCommandError("console_not_idle", "The console is in configuration mode.")
                    sent.add(("config_exit", 0))
                    for step in exits:
                        sends += 1
                        await self._send(session, owner, step.send + "\r", record=True,
                                         answered=answered, deadline=deadline)
                        await self._quiet(session, self.settle, deadline)
                    last = None
                    awaiting = (loop.time() + WAKE_REDRAW_WAIT, False, "")
                    continue
                if kind == "exec":
                    raise ConsoleCommandError(
                        "privilege_required", "The console is at user EXEC and its profile has no way to enable."
                    )
                if kind in ("login", "password"):
                    raise ConsoleCommandError("login_required")
                if kind == _CONFIRM_MODE:
                    raise ConsoleCommandError("console_needs_answer")
                raise ConsoleCommandError("console_not_idle", f"The console is in {kind} mode.")
            flow, index, step = found
            if (flow, index) in sent:
                if secret_sent:
                    raise ConsoleCommandError("login_failed")
                raise ConsoleCommandError("console_not_idle", f"The console stayed in {kind} mode.")
            if flow == "login" and not self.login_complete(index):
                raise ConsoleCommandError("login_required")
            text = self.render(step.send)
            if text is None:
                if flow == "login":
                    raise ConsoleCommandError("login_required")
                raise ConsoleCommandError("privilege_required")
            sent.add((flow, index))
            last = (flow, index)
            secret = bool(step.secret)
            secret_sent = secret_sent or secret
            sends += 1
            await self._send(session, owner, text + "\r", record=not secret, answered=answered, deadline=deadline)
            # A sign-in step, a secret, or a step a secret prompt may answer
            # (``enable``): no wake key may follow it.
            steps = dict(self.flows)[flow]
            asks_secret = index + 1 < len(steps) and bool(steps[index + 1].secret)
            awaiting = (loop.time() + PREPARE_STEP_TIMEOUT, flow == "login" or secret or asks_secret, "")


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class _Lease:
    """One ``console_lease`` announcement pair: active once, inactive once."""

    def __init__(self, lab_file: Path, lab_id: str, node_id: int, console: str, *, stoppable: bool = True) -> None:
        self.lab_file, self.lab_id, self.node_id, self.console = lab_file, lab_id, node_id, console
        # Only runs advertise a Stop id. Probes and wakes are cancelled with their caller.
        self.id = uuid4().hex if stoppable else None
        self.active = False

    def take(self) -> None:
        if not self.active:
            self.active = True
            publish_console_lease(
                self.lab_file, self.node_id, self.console, LEASE_ASSISTANT, True, lab_id=self.lab_id, lease_id=self.id,
            )

    def give_back(self) -> None:
        if self.active:
            self.active = False
            publish_console_lease(
                self.lab_file, self.node_id, self.console, LEASE_ASSISTANT, False, lab_id=self.lab_id, lease_id=self.id,
            )


@dataclass
class _Context:
    user: UserRead
    lab_file: Path
    lab_id: str
    lab_data: Mapping[str, Any]
    node_id: int
    console: str
    profile: Any
    commands: list[str]
    definition: SnippetDefinition
    runner: _CommandRunner
    automation: _CommandAutomation
    prepare: _Prepare
    audit: dict[str, Any]
    lease: _Lease
    task: asyncio.Task | None = None  # the engine's run, once it started
    expected_host: str | None = None  # the host the ready prompt must name
    # Called with the run id once the engine started the run (#563: Autonomous mode's Stop cancels it by id).
    on_started: Callable[[str], Any] | None = None
    owner_task: asyncio.Task | None = None
    turn_task: asyncio.Task | None = None
    prepare_task: asyncio.Task | None = None
    session: RecordingSession | None = None
    run_id: str | None = None
    stop_requested: bool = False

    def started(self, run_id: str) -> None:
        self.run_id = run_id
        if self.on_started is None:
            return
        try:
            self.on_started(run_id)
        except Exception:  # noqa: BLE001 — the caller's bookkeeping must never fail a run that started
            _logger.exception("assistant console run %s: on_started failed", run_id)

    async def prepare_console(self, session: RecordingSession, owner: object, *, shared: bool) -> None:
        """The prepare phase, as its own task so that Stop (#611) ends it at
        once. A stopped run refuses (``stopped_by_user``) before the engine
        starts; a cancelled caller is still cancelled."""
        self.session = session
        task = asyncio.create_task(self.prepare.run(session, owner, shared=shared))
        self.prepare_task = task
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if not self.stop_requested or (current is not None and current.cancelling()):
                raise
        finally:
            self.prepare_task = None
        if self.stop_requested:
            raise ConsoleCommandError("stopped_by_user")

    def holds(self, lab_file: Path, lab_id: str, node_id: int, console: str) -> bool:
        if (not self.lease.active or self.session is None or self.session.lab_file != lab_file
                or self.lab_id != lab_id or self.node_id != node_id or self.console != console):
            return False
        if self.run_id is None:
            return self.prepare_task is not None
        return self.runner.is_active(self.run_id, lab_file=lab_file, lab_id=lab_id)

    def stop(self, lab_file: Path) -> bool:
        """Request cancellation once while the console is held."""
        if self.stop_requested:
            return False
        self.stop_requested = True
        if self.run_id is not None:
            self.runner.cancel(lab_file=lab_file, lab_id=self.lab_id, run_id=self.run_id, preserve_cleanup=True)
        elif self.prepare_task is not None:
            # A prepare timeout can already be cancelling the task. Count
            # Stop separately so the timeout cannot consume its cancellation.
            self.prepare_task.cancel()
        return True

    def check_host(self, session: RecordingSession) -> None:
        """Refuse (``wrong_device``) when the ready prompt names another host
        than the expected one: a session opened from this console to another
        device. Called before the run sends anything of its own."""
        if self.expected_host is None:
            return
        host = _prompt_host(tail_line(session.console_tail) or "")
        if host.casefold() != self.expected_host.strip().casefold():
            raise ConsoleCommandError("wrong_device")


class ConsoleCommandService:
    """Profile-classified console commands on a shared or a headless console."""

    def __init__(self, *, automation: LabConsoleAutomationService | None = None) -> None:
        # Injected once by tests; production resolves the process singletons.
        self._automation_service = automation
        # Users with a command run between its first keystroke and the end
        # of its engine run: one at a time each.
        self._busy: set[str] = set()
        # Those runs by user, for Stop on the console a run holds (#611).
        self._live: dict[str, _Context] = {}

    def _automation(self) -> LabConsoleAutomationService:
        return self._automation_service if self._automation_service is not None else get_console_automation()

    # -- preflight -------------------------------------------------------------

    @staticmethod
    def _classified(profile: Any, commands: Sequence[str], allowed: frozenset[str]) -> list[tuple[str, str]]:
        """The normalized commands with their classes, or a refusal naming
        every refused command's class."""
        if isinstance(commands, str) or not 0 < len(commands) <= MAX_COMMANDS:
            raise ConsoleCommandError("invalid_commands")
        normalized: list[tuple[str, str]] = []
        refused: list[dict[str, Any]] = []
        for index, command in enumerate(commands):
            if not isinstance(command, str):
                raise ConsoleCommandError("invalid_commands")
            try:
                text = console_profiles.normalize_command(command)
                kind = console_profiles.classify_command(profile, text)
            except ValueError:
                text, kind = command, "invalid"
            normalized.append((text, kind))
            if kind not in allowed:
                refused.append({"index": index, "class": kind})
        if refused:
            classes = ", ".join(sorted({item["class"] for item in refused}))
            permitted = ", ".join(sorted(allowed)) or "none"
            raise ConsoleCommandError(
                "command_not_allowed",
                f"Nothing was sent: {len(refused)} command(s) classed {classes}; this operation allows {permitted}.",
                data={"refused": refused},
            )
        return normalized

    @staticmethod
    def _login_values(lab_id: str, node: Mapping[str, Any], profile: Any) -> tuple[dict[str, str], bool]:
        """The sign-in values — the node's saved fields over the profile
        defaults — and whether a saved user name or password would be typed."""
        values = {key: str(value) for key, value in dict(getattr(profile, "defaults", None) or {}).items() if value}
        node_uuid = node_identity(node)[2]
        saved = False
        if node_uuid:
            try:
                fields = console_logins.get_login(lab_id, str(node_uuid))
            except ValueError:
                fields = None
            values.update(fields or {})
            saved = bool(fields and (fields.get("username") or fields.get("password")))
        return values, saved

    def _node_profile(self, user: UserRead, lab_data: Mapping[str, Any], node_id: int) -> tuple[dict, Any]:
        """The node and its console profile, bound to the node's telnet console, or the refusal that comes first."""
        if not get_settings().CONSOLE_SNIPPETS_ENABLED:
            raise ConsoleCommandError("feature_disabled")
        if not getattr(user, "html5", True):
            raise ConsoleCommandError("html5_disabled")
        node = (lab_data.get("nodes") or {}).get(str(node_id))
        if not isinstance(node, dict):
            raise ConsoleCommandError("node_missing")
        profile = console_profiles.profile_for_node(node)
        if profile is None:
            raise ConsoleCommandError("console_unsupported")
        return node, dataclasses.replace(profile, console=text_console(node))

    def _context(
        self, *, user: UserRead, credential_id: str | None, lab_file: Path, lab_id: str, lab_data: Mapping[str, Any],
        node_id: int, commands: Sequence[str], allowed: frozenset[str],
    ) -> tuple[_Context, Any]:
        node, profile = self._node_profile(user, lab_data, node_id)
        classified = self._classified(profile, commands, allowed)
        normalized = [text for text, _kind in classified]
        definition = console_profiles.build_command_definition(profile, normalized, definition_id=DEFINITION_ID)
        runner = _CommandRunner(
            self._automation()._runner(), definition, profile=profile,
            interruptible=frozenset(
                capture for (_text, kind), capture in zip(classified, definition.captures, strict=False)
                if kind == console_profiles.DIAGNOSTIC
            ),
            interrupt_key=INTERRUPT_KEYS.get(getattr(profile, "id", ""), INTERRUPT_KEY),
        )
        return self._bind(
            user=user, credential_id=credential_id, lab_file=lab_file, lab_id=lab_id, lab_data=lab_data,
            node_id=node_id, node=node, profile=profile, commands=normalized, runner=runner,
        )

    def _bind(
        self, *, user: UserRead, credential_id: str | None, lab_file: Path, lab_id: str, lab_data: Mapping[str, Any],
        node_id: int, node: Mapping[str, Any], profile: Any, commands: list[str], runner: _CommandRunner,
    ) -> tuple[_Context, Any]:
        """The run's context and console target for ``runner``'s definition."""
        definition = runner.definition
        values, saved_sign_in = self._login_values(lab_id, node, profile)
        console = definition.console
        automation = _CommandAutomation(self._automation(), runner)
        try:
            target = automation._target(lab_file, lab_id, lab_data, node_id, console, user.username)
        except SnippetStartError as exc:
            raise _refusal(exc) from None
        key = lab_event_key(lab_file) or lab_file.name
        audit = audit_service.node_context(
            lab_data, node_id, audit_service.display_path(key),
            detail={"console_mode": console, "assistant": True, "profile": getattr(profile, "id", None),
                    **({"credential_id": credential_id} if credential_id else {})},
        )
        context = _Context(
            user=user, lab_file=lab_file, lab_id=lab_id, lab_data=lab_data, node_id=node_id, console=console,
            profile=profile, commands=commands, definition=definition, runner=runner, automation=automation,
            prepare=_Prepare(
                profile, definition, values, node_name=str(node.get("name") or ""), saved_sign_in=saved_sign_in,
            ),
            audit=audit,
            lease=_Lease(lab_file, lab_id, node_id, console),
        )
        return context, target

    # -- running ---------------------------------------------------------------

    async def run_commands(
        self,
        *,
        user: UserRead,
        credential_id: str | None,
        lab_file: str | Path,
        lab_id: str,
        lab_data: dict,
        node_id: int,
        commands: Sequence[str],
        allowed: frozenset[str],
        audit: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> CommandRunResult:
        """Run ``commands`` on the node's console and return their outputs.

        ``lab_file`` is the lab's recording file (the path the console relays
        are keyed by). Refusals raise :class:`ConsoleCommandError` with nothing
        sent; a run that started returns its status and reason, with the
        output of every command that completed. ``audit``, when given, is
        called once with ``("console.commands", detail)`` — ids, classes and
        counts only — and may be a coroutine function.
        """
        lab_file = Path(lab_file)
        context, target = self._context(
            user=user, credential_id=credential_id, lab_file=lab_file, lab_id=lab_id, lab_data=lab_data,
            node_id=node_id, commands=commands, allowed=allowed,
        )
        via, run_id, session = await self._run(context, target)
        result = self._result(context, via, run_id, session)
        await self._report(audit, context, result, credential_id)
        return result

    async def apply_config(
        self,
        *,
        user: UserRead,
        credential_id: str | None,
        lab_file: str | Path,
        lab_id: str,
        lab_data: dict,
        node_id: int,
        lines: Sequence[str],
        save: bool,
        audit: Callable[[str, dict[str, Any]], Any] | None = None,
        expected_host: str | None = None,
        on_started: Callable[[str], Any] | None = None,
    ) -> ConfigRunResult:
        """Type ``lines`` in the node's configuration mode (#562).

        With no ``lines`` and ``save``, the run only saves the running
        configuration (the profile's ``save`` flow from the idle prompt).

        Every line is checked against the node's console profile first: if
        any is refused, nothing attaches or is typed and the result is
        ``not_run`` with ``refused`` naming each refused line. Other refusals
        raise :class:`ConsoleCommandError` with nothing typed, exactly as
        :meth:`run_commands` (the same relay rules, prepare phase, one run per
        user and lease events). A run that started returns how each line went,
        whether it was committed and saved, and the run id; its record's plan
        keeps the lines redacted. ``expected_host``, when given, must be the
        host the console's ready prompt names (``R1`` of ``R1#``), else the run
        is refused (``wrong_device``) before any command of the run is typed.
        ``audit``, when given, is called once with
        ``("console.config", detail)`` — ids, counts and outcome only.
        ``on_started``, when given, is called with the run id as soon as the
        engine started the run (before it types anything), so the caller can
        cancel it (:meth:`cancel_run`).
        """
        lab_file = Path(lab_file)
        node, profile = self._node_profile(user, lab_data, node_id)
        if profile.config is None:
            raise ConsoleCommandError("config_unsupported")
        # No lines: a save of the running configuration only (``save`` must be asked for).
        if (isinstance(lines, (str, bytes)) or not isinstance(lines, Sequence) or (not lines and not save)
                or len(lines) > max(MAX_CONFIG_REQUEST, 2 * profile.config.max_lines)):
            raise ConsoleCommandError("invalid_lines")
        if save and not profile.flows.save:
            raise ConsoleCommandError("save_unsupported")
        explained = console_profiles.explain_config_lines(profile, lines)
        refused = tuple({"index": item["index"], "reason": item["reason"]} for item in explained if not item["allowed"])
        if refused:
            return ConfigRunResult(
                node_id=node_id, status=CONFIG_NOT_RUN, reason="lines_refused",
                lines=tuple(
                    ConfigLine(index=item["index"], line=str(item["line"]), status=LINE_NOT_SENT, output="")
                    for item in explained
                ),
                committed=None, saved=None, run_id=None, refused=refused,
                message=f"Nothing was sent: {len(refused)} of {len(explained)} line(s) are not allowed on this console.",
            )
        try:
            # Captures and the record are redacted with every shipped profile:
            # refuse now, with nothing typed, if they cannot be.
            _redact(profile, "probe")
        except console_profiles.ConsoleProfileError:
            raise ConsoleCommandError("redaction_unavailable") from None
        normalized = [str(item["line"]) for item in explained]
        try:
            definition, layout = console_profiles.build_config_definition(
                profile, normalized, definition_id=CONFIG_DEFINITION_ID, save=save,
            )
        except console_profiles.ConsoleProfileError as exc:
            raise ConsoleCommandError("invalid_lines", str(exc)) from None
        profile_id = getattr(profile, "id", "")
        try:
            runner = _ConfigRunner(
                self._automation()._runner(), definition, profile=profile, layout=layout,
                interrupt_key=INTERRUPT_KEYS.get(profile_id, INTERRUPT_KEY),
                redisplay_key=REDISPLAY_KEYS.get(profile_id),
            )
        except console_profiles.ConsoleProfileError:
            raise ConsoleCommandError("redaction_unavailable") from None
        context, target = self._bind(
            user=user, credential_id=credential_id, lab_file=lab_file, lab_id=lab_id, lab_data=lab_data,
            node_id=node_id, node=node, profile=profile, commands=normalized, runner=runner,
        )
        context.expected_host = expected_host
        context.on_started = on_started
        via, run_id, _session = await self._run(context, target, slack=runner.cleanup_budget)
        result = self._config_result(context, via, run_id)
        await self._audit(audit, "console.config", {
            "node_id": node_id, "via": via, "run_id": run_id, "status": result.status, "reason": result.reason,
            "lines": len(normalized), "ok": sum(1 for line in result.lines if line.status == LINE_OK),
            "committed": result.committed, "saved": result.saved, "profile": profile_id or None,
            **({"credential_id": credential_id} if credential_id else {}),
        }, run_id)
        return result

    # -- snapshots (#563) ---------------------------------------------------------

    def busy(self, username: str) -> bool:
        """Whether ``username`` has an assistant console run, or any snippet run, going on."""
        return username in self._busy or any(run.actor == username for run in self._automation()._runner()._runs.values())

    def stop_run(self, *, user: UserRead, lab_file: Path, lab_id: str, node_id: int,
                 console: str, lease_id: str | None) -> tuple[_Context, bool]:
        """Stop the assistant run named by the current console lease (#611).

        A missing or stale lease id refuses with ``no_active_run``.
        Only the run's user or an administrator may stop a matching lease.
        Returns the run's context and whether this call stopped it; a repeat
        while the run backs out changes nothing (:meth:`_Context.stop`).
        """
        context = next((
            live for live in self._live.values()
            if live.lease.id == lease_id and live.holds(lab_file, lab_id, node_id, console)
        ), None)
        if context is None:
            raise ConsoleCommandError("no_active_run")
        if context.user.username != user.username and getattr(user, "role", None) != "admin":
            raise ConsoleCommandError("not_your_run")
        return context, context.stop(lab_file)

    def cancel_run(self, *, lab_file: str | Path, lab_id: str, run_id: str) -> bool:
        """Ask a running assistant run to stop (Autonomous mode's Stop); whether it was still running.

        The engine stops before its next step and backs out as on any cancel:
        uncommitted configuration is discarded and paging restored.
        """
        _record, running = self._automation()._runner().cancel(
            lab_file=Path(lab_file), lab_id=lab_id, run_id=run_id, preserve_cleanup=True,
        )
        return running

    async def _snapshot_run(
        self, *, user: UserRead, lab_file: str | Path, lab_id: str, lab_data: dict, node_id: int,
        build: Callable[[Any], tuple[SnippetDefinition, tuple[Any, ...]]], expected_host: str | None,
        allowed_hosts: Sequence[str], on_started: Callable[[str], Any] | None,
    ) -> tuple[Any, _ConfigRunner, dict[str, Any], str, str]:
        """Run a synthesized snapshot or restore definition; ``(profile, runner, record, via, run_id)``.

        The same preconditions, relay rules, prepare phase, one run per user,
        device check and lease events as :meth:`apply_config`; refusals raise
        :class:`ConsoleCommandError` with nothing typed.
        """
        lab_file = Path(lab_file)
        node, profile = self._node_profile(user, lab_data, node_id)
        if getattr(profile, "snapshot", None) is None or profile.config is None:
            raise ConsoleCommandError("snapshot_unsupported")
        try:
            _redact(profile, "probe")
        except console_profiles.ConsoleProfileError:
            raise ConsoleCommandError("redaction_unavailable") from None
        try:
            definition, layout = build(profile)
        except console_profiles.ConsoleProfileError as exc:
            raise ConsoleCommandError("snapshot_unsupported", str(exc)) from None
        profile_id = getattr(profile, "id", "")
        try:
            runner = _ConfigRunner(
                self._automation()._runner(), definition, profile=profile, layout=layout,
                interrupt_key=INTERRUPT_KEYS.get(profile_id, INTERRUPT_KEY),
                redisplay_key=REDISPLAY_KEYS.get(profile_id), allowed_hosts=allowed_hosts,
            )
        except console_profiles.ConsoleProfileError:
            raise ConsoleCommandError("redaction_unavailable") from None
        context, target = self._bind(
            user=user, credential_id=None, lab_file=lab_file, lab_id=lab_id, lab_data=lab_data,
            node_id=node_id, node=node, profile=profile, commands=[], runner=runner,
        )
        context.expected_host = expected_host
        context.on_started = on_started
        via, run_id, _session = await self._run(context, target, slack=runner.cleanup_budget)
        record = runner.get_run(lab_file=lab_file, lab_id=lab_id, run_id=run_id)
        if context.stop_requested and record["status"] == STATUS_SUCCEEDED:
            # Keep the device's completed checkpoint in history, but prevent
            # its caller from continuing with the configuration it prepared.
            record = {**record, "status": STATUS_CANCELLED, "reason": "cancelled"}
        return profile, runner, record, via, run_id

    @staticmethod
    def _export(profile: Any, runner: _ConfigRunner) -> tuple[str | None, bool]:
        """The run's redacted export, cut to the profile's ``max_chars``, and whether it was cut."""
        text = runner.export_text
        if text is None:
            return None, False
        limit = int(profile.snapshot.max_chars)
        return (text[:limit], True) if len(text) > limit else (text, False)

    async def snapshot(
        self, *, user: UserRead, lab_file: str | Path, lab_id: str, lab_data: dict, node_id: int,
        checkpoint_name: str | None, audit: Callable[[str, dict[str, Any]], Any] | None = None,
        on_started: Callable[[str], Any] | None = None, expected_host: str | None = None,
    ) -> SnapshotResult:
        """Export the node's configuration and, with ``checkpoint_name``, write it to that file on the device.

        ``checkpoint_name`` must be a name :func:`console_profiles.new_snapshot_name`
        generated. Nothing of the configuration is typed or changed. The
        result is ``taken`` only when the export completed within the
        profile's ``max_chars`` and, when asked for, the checkpoint completed
        without an error. ``audit`` is called once with
        ``("console.snapshot", detail)`` — ids, counts and outcome only.
        """
        def build(profile: Any) -> tuple[SnippetDefinition, tuple[Any, ...]]:
            return console_profiles.build_snapshot_definition(
                profile, definition_id=SNAPSHOT_DEFINITION_ID, checkpoint_name=checkpoint_name,
            )

        profile, runner, record, via, run_id = await self._snapshot_run(
            user=user, lab_file=lab_file, lab_id=lab_id, lab_data=lab_data, node_id=node_id, build=build,
            expected_host=expected_host, allowed_hosts=(), on_started=on_started,
        )
        text, truncated = self._export(profile, runner)
        succeeded = record.get("status") == STATUS_SUCCEEDED
        reason = None if succeeded else str(record.get("reason") or "failed")
        if record.get("status") == STATUS_RUNNING:
            reason = "outcome_pending"
        elif succeeded and text is None:
            reason = "export_failed"
        elif succeeded and not text.strip():
            reason = "export_empty"
        elif succeeded and truncated:
            reason = "export_truncated"
        elif succeeded and checkpoint_name is not None and not runner.checkpoint_done:
            reason = "checkpoint_failed"
        checkpoint_ok = None if checkpoint_name is None else (runner.checkpoint_done and succeeded)
        result = SnapshotResult(
            node_id=node_id, status=SNAPSHOT_TAKEN if reason is None else SNAPSHOT_FAILED, reason=reason,
            message=None if reason is None else (record.get("message") or _MESSAGES.get(reason) or None),
            export_text=text, truncated=truncated, checkpoint_ok=checkpoint_ok, run_id=run_id, via=via,
            prompt=runner.start_prompt,
        )
        await self._audit(audit, "console.snapshot", {
            "node_id": node_id, "via": via, "run_id": run_id, "status": result.status, "reason": result.reason,
            "chars": len(text or ""), "checkpoint": checkpoint_name is not None, "checkpoint_ok": checkpoint_ok,
            "profile": getattr(profile, "id", None),
        }, run_id)
        return result

    async def export_config(
        self, *, user: UserRead, lab_file: str | Path, lab_id: str, lab_data: dict, node_id: int,
        audit: Callable[[str, dict[str, Any]], Any] | None = None, on_started: Callable[[str], Any] | None = None,
        expected_host: str | None = None,
    ) -> SnapshotResult:
        """The node's configuration as exported now (redacted), with no checkpoint: :meth:`snapshot` without a
        file name."""
        return await self.snapshot(
            user=user, lab_file=lab_file, lab_id=lab_id, lab_data=lab_data, node_id=node_id, checkpoint_name=None,
            audit=audit, on_started=on_started, expected_host=expected_host,
        )

    async def restore_snapshot(
        self, *, user: UserRead, lab_file: str | Path, lab_id: str, lab_data: dict, node_id: int,
        checkpoint_name: str, expected_host: str | None, snapshot_host: str | None,
        audit: Callable[[str, dict[str, Any]], Any] | None = None, on_started: Callable[[str], Any] | None = None,
    ) -> RestoreResult:
        """Replace the node's running configuration with the checkpoint file ``checkpoint_name``, then export it.

        Refused (``wrong_device``) when the console does not show
        ``expected_host``; during the run the console may show it or
        ``snapshot_host`` (a restore sets the host name back), any other host
        stops the run. Nothing is saved. A failed restore backs out as a
        failed configuration run does (uncommitted changes are discarded).
        ``audit`` is called once with ``("console.config", detail)`` with
        ``operation: "restore"`` — ids and outcome only.
        """
        def build(profile: Any) -> tuple[SnippetDefinition, tuple[Any, ...]]:
            return console_profiles.build_restore_definition(
                profile, definition_id=RESTORE_DEFINITION_ID, checkpoint_name=checkpoint_name,
            )

        profile, runner, record, via, run_id = await self._snapshot_run(
            user=user, lab_file=lab_file, lab_id=lab_id, lab_data=lab_data, node_id=node_id, build=build,
            expected_host=expected_host, allowed_hosts=(snapshot_host,) if snapshot_host else (), on_started=on_started,
        )
        text, truncated = self._export(profile, runner)
        if record.get("status") != STATUS_SUCCEEDED:
            # An export that did not complete (cut short, too long, cancelled) is not what the device runs.
            text = None
        if record.get("status") == STATUS_RUNNING:
            status, reason = CONFIG_PENDING, "outcome_pending"
        elif runner.restore_done:
            # Restored; the export after it is best effort (a failure there leaves no text to compare).
            status = RESTORE_DONE
            reason = None if record.get("status") == STATUS_SUCCEEDED else str(record.get("reason") or "failed")
        else:
            status, reason = CONFIG_FAILED, str(record.get("reason") or "failed")
        result = RestoreResult(
            node_id=node_id, status=status, reason=reason,
            message=None if reason is None else (record.get("message") or _MESSAGES.get(reason) or None),
            export_text=text, truncated=truncated, run_id=run_id, via=via, prompt=runner.start_prompt,
            changes_sent=runner.changes_sent, discarded=runner.discarded,
        )
        await self._audit(audit, "console.config", {
            "operation": "restore", "node_id": node_id, "via": via, "run_id": run_id, "status": status,
            "reason": reason, "profile": getattr(profile, "id", None),
        }, run_id)
        return result

    async def _run(self, context: _Context, target: Any, *, slack: float = 0.0) -> tuple[str, str, RecordingSession]:
        """Claim the user's one run, then run on their own console or headlessly.

        Returns how it ran, the run id and the console session it ran on.
        """
        # One run per user, claimed before anything attaches or is typed (no
        # await between the check and the claim).
        username = context.user.username
        if username in self._busy:
            raise ConsoleCommandError("run_in_progress")
        if any(run.actor == username for run in context.runner._runs.values()):
            raise ConsoleCommandError(
                "run_in_progress", "A snippet run of yours is still in progress. Wait for it to end, then try again."
            )
        self._busy.add(username)
        self._live[username] = context
        context.owner_task = asyncio.current_task()
        context.turn_task = console_turn_task.get()
        try:
            recorder = context.automation._recorder()
            own = recorder.find_attached(context.lab_file, context.lab_id, context.node_id, context.console, username)
            if own is not None:
                return await self._run_shared(context, own, target, slack=slack)
            # Anyone else's console (a browser or a headless run) on the endpoint.
            endpoint = (target.host, target.port)
            if recorder.endpoint_attached(*endpoint) is not None or endpoint in context.automation._pending:
                raise ConsoleCommandError("console_in_use")
            return await self._run_headless(context, slack=slack)
        finally:
            self._when_released(context, lambda: self._release(username, context))

    def _release(self, username: str, context: _Context) -> None:
        self._busy.discard(username)
        if self._live.get(username) is context:
            del self._live[username]

    @staticmethod
    def _when_released(context: _Context, callback: Callable[[], None]) -> None:
        """Call ``callback`` once the engine has let go of the console input:
        now, or when a run that outlived its caller ends."""
        task = context.task
        if task is None or task.done():
            callback()
        else:
            task.add_done_callback(lambda _task: callback())

    async def _run_shared(self, context: _Context, session: RecordingSession, target: Any,
                          *, slack: float = 0.0) -> tuple[str, str, RecordingSession]:
        """Run on the caller's browser console, dropping its keystrokes while leased."""
        if session.endpoint_busy:
            raise ConsoleCommandError("console_in_use")
        if session.console_input_pending:
            raise ConsoleCommandError("user_typing")
        loop = asyncio.get_running_loop()
        if not await _Prepare._quiet(session, context.prepare.settle, loop.time() + SHARED_QUIET_WINDOW):
            raise ConsoleCommandError("console_not_idle", "The console is still printing. Try again when it is quiet.")
        if session.console_input_pending:
            raise ConsoleCommandError("user_typing")
        owner = object()
        if not session.acquire_console(owner):
            raise ConsoleCommandError("console_in_use")
        context.lease.take()
        try:
            await context.prepare_console(session, owner, shared=True)
            context.check_host(session)
            generation = NodeRuntimeService().runtime_generation(target.runtime_lab_id, context.node_id)
            if generation is None:
                raise ConsoleCommandError("node_stopped")
            # No await from here to the engine taking the console.
            session.release_console(owner)
            try:
                record = context.runner.start(
                    lab_file=context.lab_file, lab_id=context.lab_id, lab_data=context.lab_data,
                    node_id=context.node_id, console=context.console, username=context.user.username,
                    snippet_id=context.definition.id, revision=context.definition.revision, variables={},
                    console_session=session.session_id, runtime_generation=generation,
                    recorder=context.automation._recorder(), audit=context.audit, headless=False, lease_owner=None,
                    keep_upstream_on_viewer_loss=context.definition.id == RESTORE_DEFINITION_ID,
                )
            except SnippetStartError as exc:
                raise _refusal(exc) from None
            context.started(record["id"])
            await self._await_run(context, record["id"], slack=slack)
        finally:
            session.release_console(owner)
            self._when_released(context, context.lease.give_back)
        return VIA_SHARED, record["id"], session

    async def _run_headless(self, context: _Context, *, slack: float = 0.0) -> tuple[str, str, RecordingSession]:
        """Attach headlessly (as the console automation does) and run there."""
        automation = context.automation
        # The attachment waits for the run's backing out too.
        automation.finish_slack = slack

        async def arm(attached: AttachedConsole) -> None:
            context.lease.take()
            await context.prepare_console(attached.session, attached.owner, shared=False)
            context.check_host(attached.session)

        automation.arm = arm
        try:
            try:
                attached = await automation.attach(
                    lab_file=context.lab_file, lab_id=context.lab_id, lab_data=context.lab_data,
                    node_id=context.node_id, console=context.console, username=context.user.username,
                    snippet_id=context.definition.id, revision=context.definition.revision, variables={},
                )
            except SnippetStartError as exc:
                raise _refusal(exc) from None
            try:
                record = automation.start(attached, audit=context.audit, lease_owner=None)
            except SnippetStartError as exc:
                await attached.aclose()
                raise _refusal(exc) from None
            except BaseException:
                await attached.aclose()
                raise
            context.started(record["id"])
            try:
                await self._await_run(context, record["id"], slack=slack)
            finally:
                # The attachment closes once the run ends; wait for that, so a
                # following run never meets a leftover relay.
                with suppress(Exception):
                    await asyncio.shield(
                        automation._closed(lab_file=context.lab_file, lab_id=context.lab_id, run_id=record["id"])
                    )
        finally:
            self._when_released(context, context.lease.give_back)
        return VIA_HEADLESS, record["id"], attached.session

    async def _await_run(self, context: _Context, run_id: str, *, slack: float = 0.0) -> None:
        """Wait for the run, bounded by its limits; a cancelled caller cancels it."""
        runner = context.runner
        where = {"lab_file": context.lab_file, "lab_id": context.lab_id, "run_id": run_id}
        task = runner.run_task(**where)
        if task is None:
            return
        context.task = task
        limit = (context.definition.limits.run_timeout + RESTORE_TIMEOUT + FINISH_SLACK + RECOVERY_QUIET
                 + INTERRUPT_WAIT + slack)
        try:
            await asyncio.wait_for(asyncio.shield(task), limit)
        except TimeoutError:
            _logger.warning("assistant console run %s did not end in time; cancelling it", run_id)
            runner.cancel(**where, preserve_cleanup=True)
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), CLOSE_TIMEOUT)
        except asyncio.CancelledError:
            # The recording session follows lab moves while the run is active.
            if context.session is not None:
                where["lab_file"] = context.session.lab_file
            if runner.is_active(run_id, lab_file=where["lab_file"], lab_id=context.lab_id):
                runner.cancel(**where, preserve_cleanup=True)
            with suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), CLOSE_TIMEOUT)
            raise

    def _result(self, context: _Context, via: str, run_id: str, session: RecordingSession) -> CommandRunResult:
        runner = context.runner
        record = runner.get_run(lab_file=context.lab_file, lab_id=context.lab_id, run_id=run_id)
        published = {str(item.get("name")) for item in record.get("artifacts") or []}
        limit = int(context.profile.limits.per_command_chars)
        outputs: list[CommandOutput] = []
        not_run: list[str] = []
        for command, capture in zip(context.commands, context.definition.captures, strict=False):
            if capture not in published:
                not_run.append(command)
                continue
            try:
                path = runner.artifact_path(lab_file=context.lab_file, lab_id=context.lab_id, run_id=run_id, name=capture)
                text = path.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                not_run.append(command)
                continue
            # Redacted before it was written (``_CommandRunner._captured``).
            timed_out = capture in runner.timed_out
            outputs.append(CommandOutput(
                command=command, output=text[:limit], truncated=timed_out or len(text) > limit,
                reason=COMMAND_TIMEOUT if timed_out else None,
            ))
        line, kind = context.prepare.classify(session)
        if kind is None:
            # The console may sit at its prompt behind asynchronous log lines (#616).
            hidden = context.prepare.behind_logs(session)
            if hidden is not None:
                line, kind = hidden
        return CommandRunResult(
            node_id=context.node_id, via=via, status=str(record.get("status")), reason=record.get("reason"),
            run_id=run_id, outputs=tuple(outputs), prompt=line.strip() if kind == PROMPT_MODE else None,
            not_run=tuple(not_run),
            unresolved_settings=tuple(str(item) for item in record.get("unresolved_settings") or ()),
        )

    def _config_result(self, context: _Context, via: str, run_id: str) -> ConfigRunResult:
        runner = context.runner
        record = runner.get_run(lab_file=context.lab_file, lab_id=context.lab_id, run_id=run_id)
        published = {str(item.get("name")) for item in record.get("artifacts") or []}
        limit = int(context.profile.limits.per_command_chars)
        lines: list[ConfigLine] = []
        for index, (line, capture) in enumerate(zip(context.commands, context.definition.captures, strict=True)):
            output = ""
            if capture in published:
                try:
                    path = runner.artifact_path(lab_file=context.lab_file, lab_id=context.lab_id, run_id=run_id,
                                                name=capture)
                    # Redacted before it was written (``_CommandRunner._captured``).
                    output = path.read_text(encoding="utf-8", errors="replace")[:limit]
                except (OSError, ValueError):
                    output = ""
            lines.append(ConfigLine(index=index, line=line, status=runner.line_status.get(index, LINE_NOT_SENT),
                                    output=output))
        if record.get("status") == STATUS_RUNNING:
            # Still backing out after the wait: report what is known so far.
            return ConfigRunResult(
                node_id=context.node_id, status=CONFIG_PENDING, reason=None, lines=tuple(lines),
                committed=runner.committed, saved=runner.saved, run_id=run_id, via=via, prompt=runner.start_prompt,
                message="The run is still ending. Read its record again by run id.", changes_sent=runner.changes_sent,
            )
        succeeded = record.get("status") == STATUS_SUCCEEDED
        typed = any(line.status != LINE_NOT_SENT for line in lines)
        rolled_back: bool | None = None
        if typed and not runner.applied:
            if not context.profile.config.commit:
                rolled_back = False  # each line took effect as it was typed
            elif runner.committed is False and not runner.commit_sent:
                # A failed commit may have committed parts: unknown then.
                rolled_back = runner.discarded is True
        return ConfigRunResult(
            node_id=context.node_id, status=CONFIG_APPLIED if runner.applied else CONFIG_FAILED,
            reason=None if succeeded else (record.get("reason") or "failed"), lines=tuple(lines),
            committed=runner.committed, saved=runner.saved, run_id=run_id, via=via, discarded=runner.discarded,
            rolled_back=rolled_back, message=None if succeeded else record.get("message"), prompt=runner.start_prompt,
            changes_sent=runner.changes_sent,
            unresolved_settings=tuple(str(item) for item in record.get("unresolved_settings") or ()),
        )

    async def _report(self, audit: Callable[[str, dict[str, Any]], Any] | None, context: _Context,
                      result: CommandRunResult, credential_id: str | None) -> None:
        await self._audit(audit, "console.commands", {
            "node_id": context.node_id, "via": result.via, "run_id": result.run_id, "status": result.status,
            "reason": result.reason, "commands": len(context.commands), "outputs": len(result.outputs),
            "profile": getattr(context.profile, "id", None),
            **({"credential_id": credential_id} if credential_id else {}),
        }, result.run_id)

    @staticmethod
    async def _audit(audit: Callable[[str, dict[str, Any]], Any] | None, event: str, detail: dict[str, Any],
                     run_id: str | None) -> None:
        if audit is None:
            return
        try:
            outcome = audit(event, detail)
            if inspect.isawaitable(outcome):
                await outcome
        except Exception:  # noqa: BLE001 — the audit hook must never fail the run
            _logger.exception("assistant console run %s: audit hook failed", run_id)

    # -- opening, probing and reading consoles --------------------------------

    async def open_console(
        self, *, user: UserRead, lab_file: str | Path, lab_id: str, lab_data: Mapping[str, Any], node_id: int,
        request_open: Callable[[dict[str, Any]], AbstractContextManager[None]],
        audit: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> dict[str, Any]:
        """Ask the lab page to attach its built-in text console, then wake a silent new relay."""
        lab_file, username = Path(lab_file), user.username
        console = text_console((lab_data.get("nodes") or {}).get(str(node_id)))
        detail = {"node_id": node_id, "console": console, "outcome": "error", "already_open": False, "presses": 0}
        opened = False
        reason = None
        screen = {"text": "", "profile": None, "note": None}
        try:
            if not getattr(user, "html5", True):
                raise ConsoleCommandError("html5_disabled")
            automation = self._automation()
            try:
                target = automation._target(lab_file, lab_id, lab_data, node_id, console, username, require_snippet=False)
            except SnippetStartError as exc:
                if exc.reason == "node_missing":
                    raise ConsoleCommandError("node_not_found", exc.message, code=exc.code) from None
                raise _refusal(exc) from None
            profile = _screen_profile(target.node)
            screen = _console_screen(profile)
            endpoint = (target.host, target.port)
            key = (lab_file, lab_id, node_id, console, username)
            session = automation._recorder().find_attached(*key)
            detail["already_open"] = session is not None
            if session is None:
                if _endpoint_in_use(automation, endpoint):
                    raise ConsoleCommandError("console_in_use")
                with request_open({"node_id": node_id, "console": console, "lab_id": lab_id}):
                    session = await self._wait_for_open_console(automation, endpoint, key)
                opened = session is not None
                if not opened:
                    reason = "not_opened"
            if opened:
                try:
                    prompts, pagers = _probe_patterns(profile)
                    async with self._prompt_console(
                        automation, endpoint, key, session, settle_under_lease=True,
                    ) as (session, owner, _):
                        await self._wake_open_console(session, owner, prompts, pagers, detail)
                except ConsoleCommandError as exc:
                    reason = exc.reason
            if session is not None:
                screen = _console_screen(profile, session)
            detail["outcome"] = reason or ("opened" if opened else "already_open")
        except ConsoleCommandError as exc:
            detail["outcome"] = reason = exc.reason
            if not opened and not detail["already_open"]:
                raise
        except asyncio.CancelledError:
            detail["outcome"] = "cancelled"
            raise
        finally:
            await self._audit(audit, "console.assistant_open", detail, None)
        return {
            "opened": opened, "already_open": detail["already_open"], "presses": detail["presses"],
            "screen": screen, "reason": reason,
        }

    @staticmethod
    async def _wait_for_open_console(
        automation: LabConsoleAutomationService, endpoint: tuple[str, int], key: tuple[Path, str, int, str, str],
    ) -> RecordingSession | None:
        recorder = automation._recorder()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + OPEN_CONSOLE_WAIT
        while True:
            session = recorder.find_attached(*key)
            if session is not None:
                return session
            if _endpoint_in_use(automation, endpoint):
                raise ConsoleCommandError("console_in_use")
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(OPEN_CONSOLE_POLL, remaining))

    @staticmethod
    async def _wake_open_console(
        session: RecordingSession, owner: object, prompts: Sequence[re.Pattern[str]],
        pagers: Sequence[re.Pattern[str]], detail: dict[str, Any],
    ) -> None:
        answered = asyncio.Event()

        def on_output(_data: str) -> None:
            if clean_console_text(session.console_tail).strip():
                answered.set()

        try:
            session.set_output_tap(owner, on_output)
            for _ in range(MAX_PROBE_PRESSES):
                try:
                    line = _require_probe_idle(session, prompts, pagers, check_browser_input=True, allow_silent=True)
                except ConsoleCommandError as exc:
                    if exc.reason == "console_not_idle":
                        return  # Visible output without an idle prompt is still a screen to return.
                    raise
                if line is not None:
                    return
                if not session.ready:
                    raise ConsoleCommandError("console_disconnected")
                detail["presses"] += 1
                try:
                    async with asyncio.timeout(SEND_TIMEOUT):
                        await session.send_console(owner, WAKE_RETURN)
                except (ConsoleStalled, TimeoutError):
                    raise ConsoleCommandError("console_unresponsive") from None
                try:
                    await asyncio.wait_for(answered.wait(), PROBE_REPLY_TIMEOUT)
                except TimeoutError:
                    if not session.ready:
                        raise ConsoleCommandError("console_disconnected") from None
                else:
                    return
        except ConsoleUnavailable:
            raise ConsoleCommandError("console_disconnected") from None

    @asynccontextmanager
    async def _prompt_console(
        self, automation: LabConsoleAutomationService, endpoint: tuple[str, int],
        key: tuple[Path, str, int, str, str], session: RecordingSession | None,
        *, attach: Callable[[], Awaitable[AttachedConsole]] | None = None, settle_under_lease: bool = False,
    ) -> AsyncIterator[tuple[RecordingSession, object, _Lease]]:
        lab_file, lab_id, node_id, console, username = key
        if self.busy(username):
            raise ConsoleCommandError("run_in_progress")
        self._busy.add(username)
        lease = _Lease(lab_file, lab_id, node_id, console, stoppable=False)
        attached = None
        owner = None
        try:
            if _endpoint_in_use(automation, endpoint, exclude=session):
                raise ConsoleCommandError("console_in_use")
            if session is None:
                assert attach is not None
                try:
                    attached = await attach()
                except SnippetStartError as exc:
                    raise _refusal(exc) from None
                session, owner = attached.session, attached.owner
                await self._probe_quiet(session)
            else:
                owner = await self._acquire_probe_console(session, automation, endpoint, settle=not settle_under_lease)
                if settle_under_lease:
                    lease.take()
                    await self._probe_quiet(session)
            yield session, owner, lease
        finally:
            try:
                if attached is not None:
                    await attached.aclose()
                elif owner is not None:
                    session.release_console(owner)
            finally:
                lease.give_back()
                self._busy.discard(username)

    async def probe_prompt(
        self, *, user: UserRead, lab_file: str | Path, lab_id: str, lab_data: Mapping[str, Any], node_id: int,
        audit: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> dict[str, Any]:
        """Observe repeated idle lines with Enter and, on silence, the profile's redisplay key."""
        lab_file, username = Path(lab_file), user.username
        console = text_console((lab_data.get("nodes") or {}).get(str(node_id)))
        detail: dict[str, Any] = {
            "node_id": node_id, "via": None, "presses": 0, "redisplay": False, "outcome": "error", "profile": None,
        }
        try:
            if not getattr(user, "html5", True):
                raise ConsoleCommandError("html5_disabled")
            automation = self._automation()
            try:
                target = automation._target(lab_file, lab_id, lab_data, node_id, console, username, require_snippet=False)
            except SnippetStartError as exc:
                raise _refusal(exc) from None
            profile = _screen_profile(target.node)
            prompts, pagers = _probe_patterns(profile)
            detail["profile"] = profile.id if profile is not None else None
            redisplay_key = REDISPLAY_KEYS.get(profile.id) if profile is not None else None
            key = (lab_file, lab_id, node_id, console, username)
            session = automation._recorder().find_attached(*key)
            shared = session is not None
            detail["via"] = VIA_SHARED if shared else VIA_HEADLESS
            endpoint = (target.host, target.port)
            async with self._prompt_console(
                automation, endpoint, key, session, attach=lambda: automation.attach_for_probe(target),
            ) as (session, owner, lease):
                redisplay = redisplay_key if redisplay_key and not clean_console_text(session.console_tail).strip() else None
                if shared and redisplay is None:
                    _require_probe_idle(session, prompts, pagers, check_browser_input=True)
                lease.take()
                repeated = await self._probe_session(session, owner, prompts, pagers, detail, redisplay=redisplay)
                try:
                    redacted = _redact(profile, _clean_recording_tail(session.console_tail))
                except (console_profiles.ConsoleProfileError, OSError, UnicodeError):
                    raise ConsoleCommandError("redaction_unavailable") from None
                lines = redacted.split("\n")[-10:] if redacted else []
                observed = lines[-1] if repeated and lines else None
                exact, suggested, reason = derive_prompt_patterns(observed) if observed is not None else (
                    None, None, "no_repeated_prompt",
                )
                detail["outcome"] = reason or "success"
                return {
                    "node_id": node_id, "console": console, "via": detail["via"], "observed_line": observed, "exact": exact,
                    "suggested": suggested, "lines": lines, "presses": detail["presses"], "profile": detail["profile"],
                    "note": "This node has no console profile. The probe used best-effort generic redaction."
                    if profile is None else None,
                    **({"reason": reason} if reason else {}),
                }
        except ConsoleCommandError as exc:
            detail["outcome"] = exc.reason
            raise
        except asyncio.CancelledError:
            detail["outcome"] = "cancelled"
            raise
        finally:
            await self._audit(audit, "console.prompt_probe", detail, None)

    @staticmethod
    async def _probe_quiet(session: RecordingSession) -> None:
        deadline = asyncio.get_running_loop().time() + SHARED_QUIET_WINDOW
        if not await _Prepare._quiet(session, PREPARE_SETTLE, deadline):
            raise ConsoleCommandError("console_not_idle", "The console is still printing. Try again when it is quiet.")

    @staticmethod
    async def _acquire_probe_console(
        session: RecordingSession, automation: LabConsoleAutomationService, endpoint: tuple[str, int],
        *, settle: bool = True,
    ) -> object:
        if (session.target_host, session.target_port) != endpoint:
            raise ConsoleCommandError("console_unavailable", "The open console is stale. Reopen it and try again.")
        if not session.ready:
            raise ConsoleCommandError("console_disconnected")
        if session.endpoint_busy:
            raise ConsoleCommandError("console_in_use")
        if session.console_input_pending:
            raise ConsoleCommandError("user_typing")
        if settle:
            await ConsoleCommandService._probe_quiet(session)
            if session.console_input_pending:
                raise ConsoleCommandError("user_typing")
        if _endpoint_in_use(automation, endpoint, exclude=session):
            raise ConsoleCommandError("console_in_use")
        owner = object()
        if not session.acquire_console(owner):
            raise ConsoleCommandError("console_in_use")
        return owner

    @staticmethod
    async def _probe_session(
        session: RecordingSession, owner: object, prompts: Sequence[re.Pattern[str]],
        pagers: Sequence[re.Pattern[str]], detail: dict[str, Any], *, redisplay: str | None,
    ) -> bool:
        """Require two fresh redraws. Silence cannot repeat the line already on screen."""
        loop = asyncio.get_running_loop()
        answered = asyncio.Event()
        response = ""

        def on_output(data: str) -> None:
            nonlocal response
            response = (response + data)[-CONSOLE_TAIL_CHARS:]
            answered.set()

        try:
            # Releasing the console also clears its output tap.
            session.set_output_tap(owner, on_output)
            seen: set[str] = set()
            keys = (WAKE_RETURN,) * MAX_PROBE_PRESSES
            if redisplay is not None:
                keys = (redisplay, *keys)
            for key in keys:
                is_enter = key == WAKE_RETURN
                if is_enter:
                    _require_probe_idle(session, prompts, pagers)
                    detail["presses"] += 1
                else:
                    detail["redisplay"] = True
                answered.clear()
                response = ""
                # Do not yield between the safety check and send_console's write.
                try:
                    async with asyncio.timeout(SEND_TIMEOUT):
                        await session.send_console(owner, key)
                except (ConsoleStalled, TimeoutError):
                    raise ConsoleCommandError("console_unresponsive") from None
                deadline = loop.time() + PROBE_REPLY_TIMEOUT
                while True:
                    try:
                        await asyncio.wait_for(answered.wait(), max(deadline - loop.time(), 0))
                    except TimeoutError:
                        if not session.ready:
                            raise ConsoleCommandError("console_disconnected") from None
                        if not is_enter:
                            raise ConsoleCommandError("console_not_idle", _PROBE_SHOW_PROMPT) from None
                        return False
                    await ConsoleCommandService._probe_quiet(session)
                    reply = clean_console_text(response).split("\n")
                    if any(_probe_line_unsafe(line, pagers) for line in reply):
                        raise ConsoleCommandError("unsafe_line")
                    if not is_enter and not any(line.strip() for line in reply):
                        answered.clear()
                        continue
                    current = _require_probe_idle(session, prompts, pagers)
                    if not is_enter or current == reply[-1]:
                        break
                    # A newline may be the Enter echo. Give the device time to
                    # actually redraw before sending anything again.
                    answered.clear()
                if not is_enter:
                    continue
                if current in seen:
                    return True
                seen.add(current)
            return False
        except ConsoleUnavailable:
            raise ConsoleCommandError("console_disconnected") from None

    def read_console(
        self, *, user: UserRead, lab_file: str | Path, lab_id: str, node_id: int,
        lab_data: Mapping[str, Any] | None = None,
    ) -> dict:
        """Read the caller's own open console with profile or generic redaction.

        With no attached console this returns ``open: false``. A read never
        attaches or sends input, including when the session is leased.
        """
        node = ((lab_data or {}).get("nodes") or {}).get(str(node_id))
        profile = _screen_profile(node)
        recorder = self._automation()._recorder()
        session = recorder.find_attached(Path(lab_file), lab_id, node_id, text_console(node), user.username)
        screen = _console_screen(profile, session)
        if session is None:
            return {"open": False, "output_age_s": None, "input_pending": False, "leased": False, **screen}
        age = session.console_output_age
        return {
            "open": True,
            "output_age_s": None if age is None else round(age, 1),
            "input_pending": session.console_input_pending,
            "leased": session.endpoint_busy,
            **screen,
        }


_service: ConsoleCommandService | None = None


def get_console_command_service() -> ConsoleCommandService:
    """The process-wide service (relays and runs are process-wide too)."""
    global _service
    if _service is None:
        _service = ConsoleCommandService()
    return _service
