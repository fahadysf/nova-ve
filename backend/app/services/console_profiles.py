# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Console profiles (#561).

A console profile describes how to drive one platform family's serial
console: the idle prompt and the other modes a console can be in, the pager
and error lines, the keystroke flows that reach the prompt or sign in, the
commands that switch paging off and back on, and — most importantly — which
ad hoc commands may run at all. The server classifies every command against
the profile; a model or a browser never decides that a command is safe.

Profiles are strict, versioned YAML documents under
``backend/console_profiles``. They are parsed with the same safe loader and
validators as console snippet definitions
(:mod:`app.services.snippet_definitions`): unknown keys are errors, lists are
bounded and every pattern must compile and stay simple, because patterns are
matched on the event loop against device output.

Commands are classified in this order, and deny always beats allow:

1. the command is normalised (outer whitespace stripped, inner whitespace
   collapsed); control characters, non-ASCII text and commands longer than
   :data:`COMMAND_MAX` characters are refused with :class:`ConsoleProfileError`;
2. :data:`BLOCKED` when a character is outside :data:`SAFE_CHARACTERS`, the
   first word is not a plain word, or the first word (case-folded) is a
   blocked word or an abbreviation of one (IOS accepts unique prefixes);
3. :data:`BLOCKED` when a ``deny`` pattern matches the whole command — commands
   that dump secrets, write files or never end, whatever the allow patterns say;
4. :data:`READ_ONLY` or :data:`DIAGNOSTIC` when a profile pattern matches the
   whole command;
5. :data:`BLOCKED` when the command pipes output (``|``) without matching an
   allowed form — a pipe can write files on IOS or start processes on VyOS;
6. :data:`CONFIG` otherwise.

:func:`explain_command` returns the class with the reason for it.

Configuration lines (#562) are checked separately, against the profile's
optional ``config`` section (:func:`classify_config_line`): a line that is
not one printable line, is too long, uses a forbidden character, matches a
``deny`` pattern, or (when ``allow`` is set) matches no ``allow`` pattern is
refused. :func:`build_config_definition` turns accepted lines into the
synthesized run that enters configuration mode, types them, commits, leaves
configuration mode and optionally saves.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
# The parser behind ``re`` (Python 3.11+): one pattern can be checked to be a
# single character class without hand-parsing it.
import re._parser as _sre_parser
import threading
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Sequence

from app.services.snippet_definitions import (
    CONSOLE_ROLES,
    MODE_NAME_RE,
    PROMPT_MODE,
    SNIPPET_ID_RE,
    SnippetDefinition,
    SnippetDefinitionError,
    _command,
    _compile_pattern,
    _definition_from_mapping,
    _integer,
    _load_documents,
    _mapping,
    _sequence,
    _text,
    snippet_id_problem,
)

READ_ONLY = "read_only"
DIAGNOSTIC = "diagnostic"
CONFIG = "config"
BLOCKED = "blocked"

SCHEMA_VERSION = 1
PROFILE_ID_RE = SNIPPET_ID_RE
PROFILES_DIR = Path(__file__).resolve().parents[2] / "console_profiles"
MAX_PROFILES = 64

COMMAND_MAX = 256
# Raw input is refused before normalising when it is this long.
RAW_COMMAND_MAX = 4096
#: Every character an ad hoc command may use. Anything else — quotes, ``;``,
#: ``&``, ``$``, backticks, redirections, brackets, ``?`` (IOS help leaves
#: the typed line pending), ``*`` and ``!`` — makes the command BLOCKED.
SAFE_CHARACTERS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ._:/+-|"
)
_FIRST_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*$")
_WHITESPACE_RE = re.compile(r"[ \t]+")
_QUOTED_RE = re.compile(r'"[^"]*+"|\'[^\']*+\'')
_BLOCKED_WORD_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")

#: Placeholders a flow step may send, and those that are credentials.
FLOW_VARIABLES = ("username", "password", "enable_secret")
SECRET_VARIABLES = frozenset({"password", "enable_secret"})
_FLOW_PLACEHOLDER_RE = re.compile(r"^\{\{(username|password|enable_secret)\}\}$")

REDACTED = "[redacted]"
#: Lines longer than this are withheld whole instead of being searched.
MAX_REDACT_LINE = 2048
WITHHELD_LINE = "[line withheld: too long to check for secrets]"
#: What a private key block (BEGIN through END) becomes.
REDACTED_KEY_BLOCK = "[redacted private key]"

_FLOW_STEP_KEYS = ("when", "send", "secret", "optional")
_FLOW_KEYS = (
    "ready", "login", "paging_off", "paging_restore", "config_enter", "config_exit", "save", "export",
)
_FLOW_STEP_LISTS = ("ready", "login")
#: Flows whose commands may say which prompt they end at (``expect``).
_FLOW_COMMAND_LISTS = ("config_enter", "config_exit", "save")

#: Where a flow command leaves the console: the idle prompt or configuration mode.
EXPECT_READY = "ready"
EXPECT_CONFIG = "config"
_EXPECTATIONS = (EXPECT_READY, EXPECT_CONFIG)
#: The mode name configuration flows require under ``modes``.
CONFIG_MODE = "config"

CONFIG_MAX_LINES = 50
CONFIG_MAX_LINE_CHARS = 240
_CONFIG_KEYS = (
    "allow", "deny", "forbidden_chars", "commit", "discard", "errors", "max_lines", "max_line_chars",
    "session_check", "deny_paths",
)
#: A keyword of a ``deny_paths`` entry.
_KEYWORD_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
#: The words of a line as a shell hands them over: a quoted value is one word
#: without its quotes (vbash removes them before the device sees the words).
_SHELL_WORD_RE = re.compile(r'"([^"]*)"|\'([^\']*)\'|(\S+)')
#: A synthesized snippet definition holds at most this many steps.
_MAX_DEFINITION_STEPS = 64
_LIMIT_KEYS = ("step_timeout", "run_timeout", "max_output_bytes", "per_command_chars")
_SD_LOGIN = "login"
_SD_PASSWORD = "password"


class ConsoleProfileError(ValueError):
    """A profile or a command is invalid; ``str()`` says where and why."""


@dataclass(frozen=True)
class FlowStep:
    """When the console's last line is in mode ``when``, type ``send`` and Enter.

    ``send`` is literal text (empty means Enter alone) or exactly one of
    ``{{username}}``, ``{{password}}`` or ``{{enable_secret}}``. ``secret``
    marks a credential that must never be recorded, logged or shown;
    credentials always carry it. ``optional`` means the variable may have no
    value: the flow is not refused up front, and if the device asks for it
    anyway the flow stops without typing anything.
    """

    when: str
    send: str
    secret: bool = False
    optional: bool = False

    @property
    def variable(self) -> str | None:
        match = _FLOW_PLACEHOLDER_RE.fullmatch(self.send)
        return match.group(1) if match else None


@dataclass(frozen=True)
class FlowCommand:
    """A command a configuration flow types, and the prompt it must end at.

    ``expect`` is :data:`EXPECT_READY` (the idle prompt, the default) or
    :data:`EXPECT_CONFIG` (a configuration-mode prompt).
    """

    send: str
    expect: str = EXPECT_READY


@dataclass(frozen=True)
class ProfileFlows:
    ready: tuple[FlowStep, ...]
    login: tuple[FlowStep, ...]
    paging_off: tuple[str, ...]
    paging_restore: tuple[str, ...]
    config_enter: tuple[FlowCommand, ...]
    config_exit: tuple[FlowCommand, ...]
    save: tuple[FlowCommand, ...]
    export: tuple[str, ...]


@dataclass(frozen=True)
class SessionCheck:
    """A command run at the idle prompt before configuration, and a pattern
    one line of its answer must fully match for the session to be the
    device's own console (not a session opened from it to another device)."""

    send: str
    passes: str


@dataclass(frozen=True)
class ConfigRules:
    """Which configuration lines may be typed, and how a run commits or backs out.

    ``allow`` is ``None`` when absent: any line no other rule refuses is
    allowed. ``commit`` runs in configuration mode after the lines; an empty
    ``commit`` means the platform applies each line as it is typed.
    ``discard`` leaves configuration mode without keeping uncommitted
    changes after a failure. ``errors``, when set, replace the profile's
    ``errors`` for every step that runs in or around configuration mode
    (entering, lines, commit, leaving, save, discard); paging keeps the
    profile's ``errors``.
    """

    allow: tuple[str, ...] | None
    deny: tuple[str, ...]
    forbidden_chars: str | None
    commit: tuple[FlowCommand, ...]
    discard: tuple[FlowCommand, ...]
    errors: tuple[str, ...]
    max_lines: int
    max_line_chars: int
    session_check: SessionCheck | None = None
    #: Paths of keywords: a line whose words match one from its start is
    #: denied. A line word matches a keyword when it is a non-empty prefix of
    #: it (the device expands abbreviations); ``None`` matches any one word.
    deny_paths: tuple[tuple[tuple[str, ...] | None, ...], ...] = ()


@dataclass(frozen=True)
class ConfigStep:
    """What one step of a synthesized configuration run is for.

    ``phase`` is ``paging_off``, ``session_check``, ``config_enter``, ``line``, ``commit``,
    ``config_exit`` or ``save``; ``expect`` the prompt it must end at; ``line``
    the index of the configuration line a ``line`` step types.
    """

    phase: str
    expect: str
    line: int | None = None


@dataclass(frozen=True)
class ProfileLimits:
    step_timeout: int
    run_timeout: int
    max_output_bytes: int
    per_command_chars: int


@dataclass(frozen=True)
class ConsoleProfile:
    id: str
    name: str
    console: str
    prompt: str
    modes: Mapping[str, str]
    pager: str | None
    errors: tuple[str, ...]
    flows: ProfileFlows
    read_only: tuple[str, ...]
    diagnostic: tuple[str, ...]
    deny: tuple[str, ...]
    blocked_words: frozenset[str]
    redact: tuple[str, ...]
    limits: ProfileLimits
    defaults: Mapping[str, str]
    revision: str
    config: ConfigRules | None = None


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _patterns(value: object, where: str, *, low: int, high: int) -> tuple[str, ...]:
    entries = _sequence(value, where, low=low, high=high)
    return tuple(_compile_pattern(entry, f"{where}[{index}]").pattern for index, entry in enumerate(entries))


def _commands(value: object, where: str) -> tuple[str, ...]:
    entries = _sequence(value if value is not None else [], where, low=0, high=8)
    commands = []
    for index, entry in enumerate(entries):
        command = _command(entry, f"{where}[{index}]")
        if "{" in command or "}" in command:
            raise SnippetDefinitionError(f"{where}[{index}] must not use placeholders.")
        commands.append(command)
    return tuple(commands)


def _flow_commands(value: object, where: str, modes: Mapping[str, str]) -> tuple[FlowCommand, ...]:
    """Commands that are plain text (ending at the idle prompt) or ``{send, expect}``."""
    entries = _sequence(value if value is not None else [], where, low=0, high=8)
    commands = []
    for index, entry in enumerate(entries):
        at = f"{where}[{index}]"
        if isinstance(entry, dict):
            _mapping(entry, at, allowed=("send", "expect"), required=("send",))
            send, expect = entry["send"], entry.get("expect", EXPECT_READY)
            if expect not in _EXPECTATIONS:
                raise SnippetDefinitionError(f"{at}.expect must be one of {', '.join(_EXPECTATIONS)}.")
            if expect == EXPECT_CONFIG and CONFIG_MODE not in modes:
                raise SnippetDefinitionError(f"{at}.expect: config needs a config mode declared under modes.")
            at = f"{at}.send"
        else:
            send, expect = entry, EXPECT_READY
        command = _command(send, at)
        if "{" in command or "}" in command:
            raise SnippetDefinitionError(f"{at} must not use placeholders.")
        commands.append(FlowCommand(send=command, expect=expect))
    return tuple(commands)


def _ends(commands: Sequence[FlowCommand], expect: str, where: str) -> None:
    """``commands``, when there are any, must leave the console at ``expect``."""
    if commands and commands[-1].expect != expect:
        raise SnippetDefinitionError(f"{where} must end with a step that expects {expect}.")


def _character_class(value: object, where: str) -> str:
    """A pattern that is exactly one character class, such as ``[;&|]``."""
    pattern = _compile_pattern(value, where).pattern
    tree = _sre_parser.parse(pattern)
    if len(tree) != 1 or tree[0][0] not in (_sre_parser.IN, _sre_parser.LITERAL):
        raise SnippetDefinitionError(f"{where} must be one character class, such as '[;&|]'.")
    return pattern


def _parse_config(body: object, modes: Mapping[str, str], flows: ProfileFlows) -> ConfigRules:
    _mapping(body, "config", allowed=_CONFIG_KEYS, required=("discard",))
    if CONFIG_MODE not in modes:
        raise SnippetDefinitionError("config needs a config mode declared under modes.")
    if not flows.config_enter or not flows.config_exit:
        raise SnippetDefinitionError("config needs flows.config_enter and flows.config_exit.")
    allow = _patterns(body["allow"], "config.allow", low=1, high=32) if "allow" in body else None
    forbidden = None
    if body.get("forbidden_chars") is not None:
        forbidden = _character_class(body["forbidden_chars"], "config.forbidden_chars")
    commit = _flow_commands(body.get("commit"), "config.commit", modes)
    if any(step.expect != EXPECT_CONFIG for step in commit):
        raise SnippetDefinitionError("config.commit runs in configuration mode: every step must expect config.")
    discard = _flow_commands(body["discard"], "config.discard", modes)
    if not discard:
        raise SnippetDefinitionError("config.discard must have between 1 and 8 entries.")
    _ends(discard, EXPECT_READY, "config.discard")
    deny_paths = []
    for index, entry in enumerate(_sequence(body.get("deny_paths") or [], "config.deny_paths", low=0, high=64)):
        where = f"config.deny_paths[{index}]"
        tokens = _text(entry, where, max_length=256).split()
        if not 1 <= len(tokens) <= 16:
            raise SnippetDefinitionError(f"{where} must have 1 to 16 words.")
        path: list[tuple[str, ...] | None] = []
        for token in tokens:
            if token == "*":
                path.append(None)
                continue
            keywords = tuple(token.split("|"))
            if not all(_KEYWORD_RE.fullmatch(keyword) for keyword in keywords):
                raise SnippetDefinitionError(
                    f"{where} must use lowercase keywords (a|b alternatives) or * for any word."
                )
            path.append(keywords)
        deny_paths.append(tuple(path))
    check = None
    if body.get("session_check") is not None:
        _mapping(body["session_check"], "config.session_check", allowed=("send", "pass"), required=("send", "pass"))
        send = _command(body["session_check"]["send"], "config.session_check.send")
        if "{" in send or "}" in send:
            raise SnippetDefinitionError("config.session_check.send must not use placeholders.")
        check = SessionCheck(
            send=send, passes=_compile_pattern(body["session_check"]["pass"], "config.session_check.pass").pattern,
        )
    rules = ConfigRules(
        allow=allow,
        deny=_patterns(body.get("deny") or [], "config.deny", low=0, high=32),
        forbidden_chars=forbidden,
        commit=commit,
        discard=discard,
        errors=_patterns(body.get("errors") or [], "config.errors", low=0, high=32),
        max_lines=_integer(body.get("max_lines", CONFIG_MAX_LINES), "config.max_lines", low=1, high=CONFIG_MAX_LINES),
        max_line_chars=_integer(
            body.get("max_line_chars", CONFIG_MAX_LINE_CHARS), "config.max_line_chars", low=16, high=COMMAND_MAX,
        ),
        session_check=check,
        deny_paths=tuple(deny_paths),
    )
    steps = (
        len(flows.paging_off) + (1 if check else 0) + len(flows.config_enter) + rules.max_lines + len(rules.commit)
        + len(flows.config_exit) + len(flows.save)
    )
    if steps > _MAX_DEFINITION_STEPS:
        raise SnippetDefinitionError(
            f"config.max_lines leaves a run of {steps} steps; paging, configuration and save flows "
            f"plus max_lines must stay within {_MAX_DEFINITION_STEPS}."
        )
    return rules


def _flow_steps(value: object, where: str, modes: Mapping[str, str]) -> tuple[FlowStep, ...]:
    entries = _sequence(value if value is not None else [], where, low=0, high=8)
    steps = []
    for index, body in enumerate(entries):
        at = f"{where}[{index}]"
        _mapping(body, at, allowed=_FLOW_STEP_KEYS, required=("when", "send"))
        when = body["when"]
        if not isinstance(when, str) or when not in modes:
            raise SnippetDefinitionError(f"{at}.when must name a mode declared under modes.")
        send = body["send"]
        if not isinstance(send, str):
            raise SnippetDefinitionError(f"{at}.send must be text.")
        if send:
            _command(send, f"{at}.send")
        flags = {}
        for key in ("secret", "optional"):
            flag = body.get(key, False)
            if not isinstance(flag, bool):
                raise SnippetDefinitionError(f"{at}.{key} must be true or false.")
            flags[key] = flag
        step = FlowStep(when=when, send=send, **flags)
        if step.variable is None and ("{" in send or "}" in send):
            raise SnippetDefinitionError(
                f"{at}.send may only be literal text or one of "
                + ", ".join("{{%s}}" % name for name in FLOW_VARIABLES) + "."
            )
        if step.variable in SECRET_VARIABLES and not step.secret:
            raise SnippetDefinitionError(f"{at} sends a credential and must set secret: true.")
        if step.optional and step.variable is None:
            raise SnippetDefinitionError(f"{at}.optional applies only to a step that sends a variable.")
        steps.append(step)
    return tuple(steps)


def _parse_limits(body: object) -> ProfileLimits:
    _mapping(body, "limits", allowed=_LIMIT_KEYS, required=_LIMIT_KEYS)
    step_timeout = _integer(body["step_timeout"], "limits.step_timeout", low=1, high=300)
    run_timeout = _integer(body["run_timeout"], "limits.run_timeout", low=1, high=900)
    if run_timeout < step_timeout:
        raise SnippetDefinitionError("limits.run_timeout must be at least step_timeout.")
    return ProfileLimits(
        step_timeout=step_timeout,
        run_timeout=run_timeout,
        max_output_bytes=_integer(body["max_output_bytes"], "limits.max_output_bytes", low=4096, high=4_194_304),
        per_command_chars=_integer(body["per_command_chars"], "limits.per_command_chars", low=256, high=262_144),
    )


def _profile_from_mapping(document: object, source: str) -> ConsoleProfile:
    if not isinstance(document, dict):
        raise SnippetDefinitionError(f"{source} must be a mapping at the document root.")
    _mapping(
        document, source,
        allowed=(
            "version", "id", "name", "console", "prompt", "modes", "pager", "errors",
            "flows", "verbs", "redact", "limits", "defaults", "config",
        ),
        required=("version", "id", "name", "console", "prompt", "modes", "errors", "flows", "verbs", "limits"),
    )
    if type(document["version"]) is not int or document["version"] != SCHEMA_VERSION:
        raise SnippetDefinitionError(f"version must be {SCHEMA_VERSION}.")
    problem = snippet_id_problem(document["id"])
    if problem:
        raise SnippetDefinitionError(f"id {problem}")
    name = _text(document["name"], "name", max_length=80)
    console = document["console"]
    if console not in CONSOLE_ROLES:
        raise SnippetDefinitionError(f"console must be one of {', '.join(CONSOLE_ROLES)}.")
    prompt = _compile_pattern(document["prompt"], "prompt").pattern

    declared_modes = document["modes"]
    if not isinstance(declared_modes, dict) or not 1 <= len(declared_modes) <= 16:
        raise SnippetDefinitionError("modes must map 1 to 16 mode names to patterns.")
    modes: dict[str, str] = {}
    for key, body in declared_modes.items():
        if not MODE_NAME_RE.fullmatch(key):
            raise SnippetDefinitionError(f"modes has an invalid mode name {key!r}.")
        if key == PROMPT_MODE:
            raise SnippetDefinitionError("modes must not declare 'prompt'; it already names the expected prompt.")
        modes[key] = _compile_pattern(body, f"modes.{key}").pattern

    pager = None
    if document.get("pager") is not None:
        pager = _compile_pattern(document["pager"], "pager").pattern
    errors = _patterns(document["errors"], "errors", low=1, high=32)

    flows_body = _mapping(document["flows"], "flows", allowed=_FLOW_KEYS, required=())
    flows = ProfileFlows(
        **{key: _flow_steps(flows_body.get(key), f"flows.{key}", modes) for key in _FLOW_STEP_LISTS},
        **{key: _flow_commands(flows_body.get(key), f"flows.{key}", modes) for key in _FLOW_COMMAND_LISTS},
        **{
            key: _commands(flows_body.get(key), f"flows.{key}")
            for key in _FLOW_KEYS if key not in _FLOW_STEP_LISTS + _FLOW_COMMAND_LISTS
        },
    )
    _ends(flows.config_enter, EXPECT_CONFIG, "flows.config_enter")
    _ends(flows.config_exit, EXPECT_READY, "flows.config_exit")
    # From the idle prompt back to the idle prompt.
    _ends(flows.save, EXPECT_READY, "flows.save")

    verbs = _mapping(
        document["verbs"], "verbs", allowed=("read_only", "diagnostic", "deny", "blocked_words"),
        required=("read_only", "blocked_words"),
    )
    read_only = _patterns(verbs["read_only"], "verbs.read_only", low=1, high=32)
    diagnostic = _patterns(verbs.get("diagnostic") or [], "verbs.diagnostic", low=0, high=32)
    deny = _patterns(verbs.get("deny") or [], "verbs.deny", low=0, high=32)
    words = _sequence(verbs["blocked_words"], "verbs.blocked_words", low=1, high=128)
    for index, word in enumerate(words):
        if not isinstance(word, str) or not _BLOCKED_WORD_RE.fullmatch(word):
            raise SnippetDefinitionError(f"verbs.blocked_words[{index}] must match ^[a-z][a-z0-9-]{{0,31}}$.")
    if len(set(words)) != len(words):
        raise SnippetDefinitionError("verbs.blocked_words repeats a word.")

    redact = _patterns(document.get("redact") or [], "redact", low=0, high=32)
    for index, pattern in enumerate(redact):
        if re.compile(pattern).groups < 1:
            raise SnippetDefinitionError(
                f"redact[{index}] must capture the text to keep (group 1); the rest of the match is redacted."
            )

    limits = _parse_limits(document["limits"])
    config = _parse_config(document["config"], modes, flows) if document.get("config") is not None else None

    defaults_body = document.get("defaults") or {}
    _mapping(defaults_body, "defaults", allowed=FLOW_VARIABLES, required=())
    defaults = {
        key: _text(value, f"defaults.{key}", max_length=64)
        for key, value in defaults_body.items()
    }
    for key, value in defaults.items():
        if any(not 0x20 <= ord(char) <= 0x7E for char in value):
            raise SnippetDefinitionError(f"defaults.{key} must be printable ASCII.")

    canonical = {
        "version": SCHEMA_VERSION, "id": document["id"], "name": name, "console": console,
        "prompt": prompt, "modes": modes, "pager": pager, "errors": list(errors),
        "flows": {
            key: (
                [vars(step) for step in getattr(flows, key)]
                if key in _FLOW_STEP_LISTS + _FLOW_COMMAND_LISTS else list(getattr(flows, key))
            )
            for key in _FLOW_KEYS
        },
        "verbs": {
            "read_only": list(read_only), "diagnostic": list(diagnostic), "deny": list(deny),
            "blocked_words": sorted(words),
        },
        "redact": list(redact), "limits": vars(limits), "defaults": defaults,
    }
    if config is not None:
        canonical["config"] = {
            **vars(config),
            "allow": None if config.allow is None else list(config.allow),
            "deny": list(config.deny), "errors": list(config.errors),
            "commit": [vars(step) for step in config.commit], "discard": [vars(step) for step in config.discard],
            "session_check": vars(config.session_check) if config.session_check else None,
            "deny_paths": [[list(token) if token else None for token in path] for path in config.deny_paths],
        }
    revision = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return ConsoleProfile(
        id=document["id"], name=name, console=console, prompt=prompt,
        modes=MappingProxyType(modes), pager=pager, errors=errors, flows=flows,
        read_only=read_only, diagnostic=diagnostic, deny=deny, blocked_words=frozenset(words),
        redact=redact, limits=limits, defaults=MappingProxyType(defaults), revision=revision, config=config,
    )


def load_profile_text(text: str, *, source: str) -> ConsoleProfile:
    """Parse and validate exactly one profile from YAML ``text``."""
    try:
        documents = _load_documents(text, source)
        if len(documents) != 1:
            raise SnippetDefinitionError(f"{source} must contain exactly one profile.")
        return _profile_from_mapping(documents[0], source)
    except SnippetDefinitionError as exc:
        raise ConsoleProfileError(f"{source}: {exc}") from exc


_CACHE_LOCK = threading.Lock()
_CACHE: dict[Path, tuple[tuple, dict[str, ConsoleProfile]]] = {}


def _fingerprint(directory: Path) -> tuple:
    try:
        stat = directory.stat()
    except FileNotFoundError:
        return ()
    files = tuple(
        sorted((path.name, path.stat().st_mtime_ns, path.stat().st_size) for path in directory.glob("*.yml"))
    )
    return (stat.st_mtime_ns, files)


def load_profiles(directory: Path | None = None) -> dict[str, ConsoleProfile]:
    """Every profile in ``directory`` (default: the shipped profiles) by id.

    Cached until a file is added, removed or changed. A file whose name
    (without ``.yml``) differs from its id, or any invalid file, is an error.
    """
    directory = (directory or PROFILES_DIR).resolve()
    fingerprint = _fingerprint(directory)
    with _CACHE_LOCK:
        cached = _CACHE.get(directory)
    if cached is not None and cached[0] == fingerprint:
        return dict(cached[1])
    profiles: dict[str, ConsoleProfile] = {}
    paths = sorted(directory.glob("*.yml")) if fingerprint else []
    if len(paths) > MAX_PROFILES:
        raise ConsoleProfileError(f"{directory} holds more than {MAX_PROFILES} console profiles.")
    for path in paths:
        profile = load_profile_text(path.read_text(encoding="utf-8"), source=f"console profile {path.name}")
        if profile.id != path.stem:
            raise ConsoleProfileError(f"console profile {path.name}: id {profile.id!r} must match the file name.")
        profiles[profile.id] = profile
    with _CACHE_LOCK:
        _CACHE[directory] = (fingerprint, profiles)
    return dict(profiles)


def get_profile(profile_id: str) -> ConsoleProfile | None:
    """The shipped profile ``profile_id``, or ``None``."""
    if not isinstance(profile_id, str) or not PROFILE_ID_RE.fullmatch(profile_id):
        return None
    return load_profiles().get(profile_id)


def profile_for_node(node: Mapping) -> ConsoleProfile | None:
    """The profile the node's server-side template names, or ``None``.

    The node only supplies its type and template key; the profile id comes
    from the template on the server, never from the node or the caller.
    """
    from app.services.template_service import TemplateError, TemplateService

    node_type, template_key = node.get("type"), node.get("template")
    if not isinstance(node_type, str) or not isinstance(template_key, str) or not template_key:
        return None
    try:
        template = TemplateService().get_template(node_type, template_key)
    except (TemplateError, ValueError):
        return None
    profile_id = getattr(template, "console_profile", None)
    return get_profile(profile_id) if profile_id else None


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def normalize_command(command: str) -> str:
    """``command`` stripped, with runs of spaces and tabs collapsed to one space.

    Raises :class:`ConsoleProfileError` for anything that is not one line of
    printable ASCII of 1 to :data:`COMMAND_MAX` characters.
    """
    if not isinstance(command, str):
        raise ConsoleProfileError("The command must be text.")
    if len(command) > RAW_COMMAND_MAX:
        raise ConsoleProfileError(f"The command must be at most {COMMAND_MAX} characters.")
    if any(char != "\t" and not 0x20 <= ord(char) <= 0x7E for char in command):
        raise ConsoleProfileError("The command must be one line of printable ASCII without control characters.")
    normalized = _WHITESPACE_RE.sub(" ", command).strip(" ")
    if not normalized:
        raise ConsoleProfileError("The command is empty.")
    if len(normalized) > COMMAND_MAX:
        raise ConsoleProfileError(f"The command must be at most {COMMAND_MAX} characters.")
    return normalized


def _first_word_blocked(profile: ConsoleProfile, word: str) -> bool:
    folded = word.casefold()
    # IOS (and other CLIs) accept any unique prefix: "wr" is "write".
    return any(blocked.startswith(folded) for blocked in profile.blocked_words)


def explain_command(profile: ConsoleProfile, command: str) -> tuple[str, str]:
    """The class of ``command`` (as :func:`classify_command`) and why, as one sentence.

    The reason tells the rules apart, so a caller can say why a command was
    refused. Raises :class:`ConsoleProfileError` for a command that is not one
    printable line.
    """
    normalized = normalize_command(command)
    if any(char not in SAFE_CHARACTERS for char in normalized):
        return BLOCKED, "The command uses a character other than letters, digits, space and . _ : / + - |."
    first = normalized.split(" ", 1)[0]
    if not _FIRST_WORD_RE.fullmatch(first):
        return BLOCKED, "The command must start with a plain word."
    if _first_word_blocked(profile, first):
        return BLOCKED, f"{first!r} is a blocked command word on this console, or an abbreviation of one."
    if any(re.fullmatch(pattern, normalized) for pattern in profile.deny):
        return BLOCKED, (
            "The console profile denies this command: it can reveal secrets, write files or run without end."
        )
    if any(re.fullmatch(pattern, normalized) for pattern in profile.read_only):
        return READ_ONLY, "The command only displays state."
    if any(re.fullmatch(pattern, normalized) for pattern in profile.diagnostic):
        return DIAGNOSTIC, "The command is a bounded diagnostic."
    if "|" in normalized:
        return BLOCKED, "The command pipes output through something other than an allowed display filter."
    return CONFIG, "The command matches no read-only or diagnostic form, so it counts as configuration."


def classify_command(profile: ConsoleProfile, command: str) -> str:
    """:data:`READ_ONLY`, :data:`DIAGNOSTIC`, :data:`CONFIG` or :data:`BLOCKED`.

    See the module docstring for the order, and :func:`explain_command` for
    the reason. Raises :class:`ConsoleProfileError` for a command that is not
    one printable line.
    """
    return explain_command(profile, command)[0]


# ---------------------------------------------------------------------------
# Configuration lines
# ---------------------------------------------------------------------------


def _config_line(profile: ConsoleProfile, line: object) -> tuple[str | None, str]:
    """``(normalized line, "")`` when ``line`` may be typed, else ``(None, reason)``.

    Rules in order: one line of printable ASCII (control characters are
    always refused, whatever the profile says), at most ``max_line_chars``
    after normalising, no ``{{``/``}}`` (the engine's placeholders), no
    character of ``forbidden_chars``, no ``deny`` match on the line or on the
    line with its quotes removed (deny beats allow),
    and — when ``allow`` is set — an ``allow`` match.
    """
    rules = profile.config
    if rules is None:
        return None, "This console profile does not allow configuration."
    if not isinstance(line, str):
        return None, "The line must be text."
    if len(line) > RAW_COMMAND_MAX:
        return None, f"The line is longer than {RAW_COMMAND_MAX} characters."
    if any(char != "\t" and not 0x20 <= ord(char) <= 0x7E for char in line):
        return None, "The line must be one line of printable ASCII without control characters."
    if any("\t" in value or "  " in value for value in _QUOTED_RE.findall(line)):
        # Normalising would change the value: the line is never altered silently.
        return None, "A quoted value in the line has tabs or repeated spaces."
    normalized = _WHITESPACE_RE.sub(" ", line).strip(" ")
    if not normalized:
        return None, "The line is empty."
    if len(normalized) > rules.max_line_chars:
        return None, f"The line is longer than {rules.max_line_chars} characters."
    if "{{" in normalized or "}}" in normalized:
        return None, "The line must not contain {{ or }}."
    if rules.forbidden_chars is not None:
        found = re.search(rules.forbidden_chars, normalized)
        if found is not None:
            return None, f"The line uses {found.group(0)!r}, a character this console would interpret."
    # A shell (vbash) removes quotes before the device sees the words, so
    # `delete system login 'user'` is `delete system login user`.
    unquoted = normalized.replace("'", "").replace('"', "")
    if any(re.fullmatch(pattern, text) for pattern in rules.deny for text in {normalized, unquoted}):
        return None, "The console profile denies this line."
    if _denied_by_keywords(rules, normalized):
        return None, "The console profile denies this line."
    if rules.allow is not None and not any(re.fullmatch(pattern, normalized) for pattern in rules.allow):
        return None, "The line matches none of the forms this console profile allows."
    return normalized, ""


def _denied_by_keywords(rules: ConfigRules, line: str) -> bool:
    """Whether ``line`` reaches a ``deny_paths`` path from its start.

    Each word counts as any keyword it is a prefix of, as the device would
    expand it, so an abbreviation of a denied path is denied even where it
    might resolve to an allowed one. Checked twice: on the words the shell
    hands over (a quoted value is one word without its quotes), and on the
    line with its quotes removed and split on spaces, so a quoted chunk that
    would complete a denied path is refused too. Linear in the line.
    """
    if not rules.deny_paths:
        return False
    shell_words = [next(part for part in match.groups() if part is not None).casefold()
                   for match in _SHELL_WORD_RE.finditer(line)]
    split_words = line.replace("'", " ").replace('"', " ").casefold().split()
    return any(
        len(words) >= len(path) and all(
            keywords is None or (word != "" and any(keyword.startswith(word) for keyword in keywords))
            for word, keywords in zip(words, path)
        )
        for path in rules.deny_paths for words in (shell_words, split_words)
    )


def classify_config_line(profile: ConsoleProfile, line: object) -> tuple[bool, str]:
    """Whether ``line`` may be typed in configuration mode, and why (one sentence).

    Pure: nothing is compiled per profile beyond Python's own pattern cache,
    and every pattern sees a line of at most ``max_line_chars`` characters.
    """
    normalized, reason = _config_line(profile, line)
    return (True, "The line is allowed.") if normalized is not None else (False, reason)


def explain_config_lines(profile: ConsoleProfile, lines: Sequence[object]) -> list[dict[str, Any]]:
    """``[{index, line, allowed, reason}]`` for every entry of ``lines``.

    ``line`` is the normalized line when it is one printable line, else the
    entry as given (text cut to :data:`COMMAND_MAX` characters). Entries past
    the profile's ``max_lines`` are refused for that reason alone.
    """
    if isinstance(lines, (str, bytes)) or not isinstance(lines, Sequence):
        raise ConsoleProfileError("Configuration lines must be a list of text.")
    limit = profile.config.max_lines if profile.config is not None else 0
    explained = []
    for index, line in enumerate(lines):
        normalized, reason = _config_line(profile, line)
        if normalized is not None and index >= limit:
            normalized, reason = None, f"This console profile takes at most {limit} lines in one run."
        if normalized is None:
            shown = line[:COMMAND_MAX] if isinstance(line, str) else line
            try:
                shown = normalize_command(shown) if isinstance(shown, str) else shown
            except ConsoleProfileError:
                pass
            explained.append({"index": index, "line": shown, "allowed": False, "reason": reason})
        else:
            explained.append({"index": index, "line": normalized, "allowed": True, "reason": "The line is allowed."})
    return explained


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


#: A line that opens a private key block: PEM (any key type) or an OpenVPN
#: static key. Group 1 is the label its END line repeats.
_KEY_BLOCK_BEGIN_RE = re.compile(
    r"-----BEGIN ([A-Za-z0-9 ]{0,64}PRIVATE KEY[A-Za-z ]{0,16}|OpenVPN Static key V1)-----", re.IGNORECASE
)
_KEY_BLOCK_END_RE = re.compile(
    r"-----END ([A-Za-z0-9 ]{0,64}PRIVATE KEY[A-Za-z ]{0,16}|OpenVPN Static key V1)-----", re.IGNORECASE
)

#: Patterns :func:`redact_generic` adds to the shipped profiles' for Linux
#: and container consoles: ``NAME=value`` where a ``_``-separated part of
#: NAME names a secret (``DB_PASSWORD``, ``AWS_SECRET_ACCESS_KEY``,
#: ``psk``, ``wpa_passphrase``, but not ``KEYBOARD``), ``/etc/shadow``
#: hashes, and JSON keys with underscores (``"pre_shared_key"``). The
#: lookaheads reject a name not followed by ``=`` or ``":`` cheaply.
GENERIC_REDACT = (
    r"(?i)((?<![A-Za-z0-9_])(?=[A-Za-z0-9_]*+[ \t]*+=[ \t]*+\S)([A-Za-z0-9_]*_)?"
    r"(password|passwd|passphrase|secret|token|key|psk|credential)s?"
    r"(_[A-Za-z0-9_]*+)?[ \t]*+=[ \t]*+)\S.*$",
    r"^([A-Za-z0-9._-]++:)[!*]*+\$[^:]*+",
    r'(?i)("(?=[a-z0-9_-]*+"[ \t]*+:)([a-z0-9_-]*[_-])?(password|passwd|passphrase|secret|token|key|psk|credential|community)s?"'
    r'[ \t]*:[ \t]*")([^"\\]|\\.)*',
)


def _withhold_key_blocks(lines: list[str]) -> list[str]:
    """``lines`` with each private key block, BEGIN through END, as one line.

    A block without its END line is withheld to the end of the text, and an
    END line without its BEGIN (scrolled out of a console tail) withholds
    every line before it. One pass, so the work is linear in the output size.
    """
    kept: list[str] = []
    end_marker: str | None = None
    for line in lines:
        if end_marker is not None:
            if end_marker in line.casefold():
                end_marker = None
            continue
        # Searched on long lines too: a withheld BEGIN line must still
        # withhold the key lines after it. The literal prefix keeps it linear.
        begin = _KEY_BLOCK_BEGIN_RE.search(line)
        if begin is not None:
            kept.append(REDACTED_KEY_BLOCK + ("\r" if line.endswith("\r") else ""))
            marker = f"-----end {begin.group(1).casefold()}-----"
            if marker not in line[begin.end():].casefold():
                end_marker = marker
            continue
        if _KEY_BLOCK_END_RE.search(line) is not None:
            kept = [REDACTED_KEY_BLOCK + ("\r" if line.endswith("\r") else "")]
            continue
        kept.append(line)
    return kept


def _redact(patterns: Sequence[str], text: str) -> str:
    if not text:
        return text
    compiled = [re.compile(pattern) for pattern in patterns]

    def replace(match: re.Match[str]) -> str:
        return match.group(1) + REDACTED if match.end() > match.end(1) else match.group(0)

    lines = _withhold_key_blocks(text.split("\n"))
    for position, line in enumerate(lines):
        ending = "\r" if line.endswith("\r") else ""
        body = line[: len(line) - len(ending)]
        if len(body) > MAX_REDACT_LINE:
            lines[position] = WITHHELD_LINE + ending
            continue
        for pattern in compiled:
            body = pattern.sub(replace, body)
        lines[position] = body + ending
    return "\n".join(lines)


def redact_output(profile: ConsoleProfile, text: str) -> str:
    """``text`` with private key blocks and the profile's secrets removed.

    First every private key block (a PEM ``-----BEGIN ... PRIVATE KEY-----``
    of any type, or an OpenVPN static key) becomes one
    :data:`REDACTED_KEY_BLOCK` line, through its END line. Then each
    ``redact`` pattern replaces every match on each line in turn; group 1
    (the keyword and whatever precedes it) is kept and the rest of the match
    becomes ``[redacted]``. Lines longer than :data:`MAX_REDACT_LINE` are
    withheld whole, so the work stays linear in the output size.
    """
    return _redact(profile.redact, text)


def redact_generic(text: str) -> str:
    """``text`` redacted with the patterns of every shipped profile and :data:`GENERIC_REDACT`.

    For output whose console profile is unknown. Raises
    :class:`ConsoleProfileError` when the shipped profiles do not load, so
    unredacted text is never returned.
    """
    patterns: dict[str, None] = {}
    for profile_id in sorted(profiles := load_profiles()):
        patterns.update(dict.fromkeys(profiles[profile_id].redact))
    patterns.update(dict.fromkeys(GENERIC_REDACT))
    return _redact(tuple(patterns), text)


# ---------------------------------------------------------------------------
# Synthesized snippet definitions
# ---------------------------------------------------------------------------


def _scoped(pattern: str) -> str:
    """``pattern`` as a group whose leading global flags apply only inside it."""
    match = re.match(r"^((?:\(\?[aimsux]+\))+)", pattern)
    if match is None:
        return f"(?:{pattern})"
    flags = "".join(sorted(set("".join(re.findall(r"\(\?([aimsux]+)\)", match.group(1))))))
    return f"(?{flags}:{pattern[match.end():]})"


#: A question a configuration line may ask. Command runs leave it out: an
#: output line that happens to end in ``[confirm]`` must not end a ``show``.
CONFIRM_MODE = "confirm"


def _definition_modes(profile: ConsoleProfile, *, exclude: tuple[str, ...] = ()) -> dict[str, str]:
    """Profile modes in snippet terms.

    Snippet definitions reserve ``login`` for "waiting for credentials" and
    ``exec`` for "not privileged enough", so the profile's ``login`` and
    ``password`` prompts become one ``login`` mode. Other modes keep their
    names, which the engine reports as "not at the expected prompt".
    """
    credentials = [profile.modes[name] for name in (_SD_LOGIN, _SD_PASSWORD) if name in profile.modes]
    modes: dict[str, str] = {}
    for name, pattern in profile.modes.items():
        if name in exclude:
            continue
        if name in (_SD_LOGIN, _SD_PASSWORD):
            if _SD_LOGIN not in modes:
                modes[_SD_LOGIN] = (
                    credentials[0] if len(credentials) == 1 else "|".join(_scoped(item) for item in credentials)
                )
            continue
        modes[name] = pattern
    return modes


def build_command_definition(
    profile: ConsoleProfile, commands: Sequence[str], *, definition_id: str
) -> SnippetDefinition:
    """A snippet definition that runs ``commands`` with the profile's settings.

    Steps: the profile's ``paging_off`` commands, then each command with
    capture ``c1`` … ``cN`` (the engine reads each response up to the idle
    prompt), restoring paging afterwards. The result passes the same
    validation as a YAML definition. Callers classify commands first; a
    BLOCKED command is still refused here.
    """
    if isinstance(commands, str) or not commands:
        raise ConsoleProfileError("At least one command is required.")
    normalized = []
    for command in commands:
        if classify_command(profile, command) == BLOCKED:
            raise ConsoleProfileError(f"The command {normalize_command(command)!r} is not allowed on this console.")
        normalized.append(normalize_command(command))
    document: dict[str, Any] = {
        "version": 1,
        "id": definition_id,
        "name": profile.name,
        "description": f"Ad hoc commands (console profile {profile.id} revision {profile.revision}).",
        "console": profile.console,
        "prompt": profile.prompt,
        "modes": _definition_modes(profile, exclude=(CONFIRM_MODE,)),
        "errors": list(profile.errors),
        "limits": {
            "step_timeout": profile.limits.step_timeout,
            "run_timeout": profile.limits.run_timeout,
            "max_output_bytes": profile.limits.max_output_bytes,
        },
        "steps": [{"command": command} for command in profile.flows.paging_off]
        + [{"command": command, "capture": f"c{index}"} for index, command in enumerate(normalized, 1)],
        "restore": [{"command": command, "label": "paging"} for command in profile.flows.paging_restore],
    }
    if profile.pager is not None:
        document["pager"] = profile.pager
    try:
        return _definition_from_mapping(document, f"console profile {profile.id} commands")
    except SnippetDefinitionError as exc:
        raise ConsoleProfileError(str(exc)) from exc


def build_config_definition(
    profile: ConsoleProfile, lines: Sequence[str], *, definition_id: str, save: bool,
) -> tuple[SnippetDefinition, tuple[ConfigStep, ...]]:
    """The snippet definition that applies ``lines``, and what each step is for.

    Steps: the ``session_check`` command, if any; ``paging_off``; ``config_enter``; each line with capture ``l1`` …
    ``lN``; the ``commit`` flow; ``config_exit``; and, with ``save``, the
    ``save`` flow. Without lines (only with ``save``) the run saves the
    running configuration: ``paging_off`` then the ``save`` flow, never
    entering configuration mode for lines or committing. Paging is restored
    afterwards. The definition passes the
    same validation as a YAML definition. Every line must pass
    :func:`classify_config_line`; a refused line raises
    :class:`ConsoleProfileError` naming its index.
    """
    rules = profile.config
    if rules is None:
        raise ConsoleProfileError("This console profile does not allow configuration.")
    if isinstance(lines, str) or (not lines and not save):
        raise ConsoleProfileError("At least one configuration line is required.")
    if save and not profile.flows.save:
        raise ConsoleProfileError("This console profile has no save flow.")
    refused = [item for item in explain_config_lines(profile, lines) if not item["allowed"]]
    if refused:
        raise ConsoleProfileError(f"Line {refused[0]['index'] + 1} is not allowed: {refused[0]['reason']}")
    normalized = [_config_line(profile, line)[0] for line in lines]

    steps: list[dict[str, Any]] = []
    layout: list[ConfigStep] = []

    def add(phase: str, command: str, expect: str, line: int | None = None) -> None:
        step: dict[str, Any] = {"command": command}
        if line is not None:
            step["capture"] = f"l{line + 1}"
        steps.append(step)
        layout.append(ConfigStep(phase=phase, expect=expect, line=line))

    if rules.session_check is not None:
        # Every run, first: on a session to another device nothing but the
        # check itself is typed.
        add("session_check", rules.session_check.send, EXPECT_READY)
    for command in profile.flows.paging_off:
        add("paging_off", command, EXPECT_READY)
    if normalized:
        for flow in profile.flows.config_enter:
            add("config_enter", flow.send, flow.expect)
        for index, line in enumerate(normalized):
            add("line", line, EXPECT_CONFIG, index)
        for flow in rules.commit:
            add("commit", flow.send, flow.expect)
        for flow in profile.flows.config_exit:
            add("config_exit", flow.send, flow.expect)
    if save:
        for flow in profile.flows.save:
            add("save", flow.send, flow.expect)
    document: dict[str, Any] = {
        "version": 1,
        "id": definition_id,
        "name": profile.name,
        # A random part per run: the revision (stored in run records and the
        # audit log) hashes the lines and must not let anyone test guesses.
        "description": (
            f"Configuration lines (console profile {profile.id} revision {profile.revision}, "
            f"run {secrets.token_hex(16)})."
        ),
        "console": profile.console,
        "prompt": profile.prompt,
        "modes": _definition_modes(profile),
        "errors": list(profile.errors),
        "limits": {
            "step_timeout": profile.limits.step_timeout,
            "run_timeout": profile.limits.run_timeout,
            "max_output_bytes": profile.limits.max_output_bytes,
        },
        "steps": steps,
        "restore": [{"command": command, "label": "paging"} for command in profile.flows.paging_restore],
    }
    if profile.pager is not None:
        document["pager"] = profile.pager
    try:
        return _definition_from_mapping(document, f"console profile {profile.id} configuration"), tuple(layout)
    except SnippetDefinitionError as exc:
        raise ConsoleProfileError(str(exc)) from exc
