# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Console snippet runs (#429): relay arbitration and the execution engine.

A small IOS-XE console stand-in sits behind the real recording relay; a
telnet client stands in for the browser. Tests drive the same path a run
takes in production: the relay's single upstream, its input arbitration and
the run engine on top of it.
"""

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
import telnetlib3

from app.config import get_settings
from app.services import console_snippets as cs
from app.services.console_recording import ConsoleRecordingService, ConsoleUnavailable, lab_recordings_dir
from app.services.lab_paths import iter_lab_json_files
from app.services.node_runtime_service import NodeRuntimeService
from app.services.snippet_definitions import SnippetDefinitionError, parse_snippet_definition, parse_snippet_stream
from app.services.template_service import TemplateService

LAB_ID = "lab-uuid-1"
NODE_ID = 3
NONCE = "0123456789abcdef0123456789abcdef"
PROMPT = "r1# "
SETTLE = 0.1
BUILTINS = Path(__file__).resolve().parents[1] / "snippets"

CONFIG = [
    "Building configuration...",
    "",
    "Current configuration : 3271 bytes",
    "!",
    "! Last configuration change at 09:41:12 UTC Sun Nov 29 2026",
    "version 16.9",
    "service timestamps debug datetime msec",
    "!",
    "hostname r1",
    "boot-start-marker",
    "boot-end-marker",
    "!",
    "enable secret 5 $1$mERr$xxxxxxxxxxxxxxxxxxxxxxxx",
    "!",
    "interface GigabitEthernet1",
    " description   uplink   with   spaces",
    " ip address 10.0.0.1 255.255.255.0",
    " negotiation auto",
    "!",
    "line con 0",
    " logging synchronous",
    " login local",
    "!",
    "end",
]
EXPECTED_CONFIG = "\n".join(CONFIG) + "\n"

PROFILE = """
prompt: '(?m)^[A-Za-z0-9_.-]+#[ \\t]*$'
modes:
  exec: '(?m)^[A-Za-z0-9_.-]+>[ \\t]*$'
  config: '(?m)^[A-Za-z0-9_.-]+\\(config(-[A-Za-z0-9_-]+)?\\)#?[ \\t]*$'
  login: '(?im)^[ \\t]*(username|user name|password|login)[^\\n]*:[ \\t]*$'
errors:
  - '(?m)^[ \\t]*% .*$'
pager: '(?im)^[ \\t]*--more.*$'
limits:
  step_timeout: 3
  run_timeout: 10
  settle_seconds: 0.1
"""

RUNNING = f"""
version: 1
id: ios-running-config
name: Running configuration
console: primary
images: ['csr1000v*']
{PROFILE}
steps:
  - command: end
    when_mode: config
  - command: terminal length 0
  - command: show running-config
    capture: running-config
    ends_with: '^end$'
restore:
  - command: terminal length 24
    label: terminal length
"""


TWO_CAPTURES = f"""
version: 1
id: ios-running-config
name: Two captures
console: primary
images: ['csr1000v*']
{PROFILE}
steps:
  - command: terminal length 0
  - command: show running-config
    capture: first
  - command: show clock
    capture: second
restore:
  - command: terminal length 24
    label: terminal length
"""

BROKEN = f"""
version: 1
id: broken
name: Broken
console: primary
{PROFILE}
steps:
  - command: show nonexistent
"""


def definition(body: str):
    return parse_snippet_definition(body.lstrip("\n"))


class FakeLibrary:
    """Stands in for ``SnippetLibraryService().load()``."""

    def __init__(self, *definitions):
        self.items = {item.id: item for item in definitions}

    @property
    def definitions(self):
        return tuple(SimpleNamespace(definition=item) for item in self.items.values())

    def find(self, snippet_id):
        item = self.items.get(snippet_id)
        return SimpleNamespace(definition=item) if item is not None else None


class FakeIos:
    """An IOS-XE console: echoes each character, answers each command line."""

    def __init__(self, *, lines=None, pause_after=None, pause_inside=None, page_after=None, silent=False,
                 split_prompt=False, trailing=None, echo_wrap=None, split_crlf=False, echo_input=True):
        self.lines = CONFIG if lines is None else list(lines)
        self.pause_after = pause_after or {}     # line index -> seconds to pause after it
        self.pause_inside = pause_inside or {}   # line index -> seconds between the text and its CRLF
        self.page_after = page_after             # stop at --More-- after this many lines
        self.silent = silent
        self.split_prompt = split_prompt
        self.trailing = trailing or []           # async messages printed after each prompt
        self.echo_input = echo_input
        self.echo_wrap = echo_wrap               # terminal width that wraps the echoed command
        self.split_crlf = split_crlf             # send CR and LF of each line in separate writes
        self.answer = self._answer
        self.release = asyncio.Event()          # lets tests end a hanging answer
        self.received: list[str] = []            # every character the relay sent
        self.commands: list[str] = []            # completed command lines
        self.times: list[float] = []             # when each command line completed
        self.typed = ""
        self.column = 0
        self.mode = "privileged"
        self.terminal_length = None
        self.server = None

    async def start(self):
        self.server = await telnetlib3.create_server(
            host="127.0.0.1", port=0, shell=self.shell, term="xterm"
        )
        return self.server.sockets[0].getsockname()[1]

    async def close(self):
        self.server.close()

    async def shell(self, reader, writer):
        async def send(text):
            writer.write(text)
            await writer.drain()

        try:
            # Like a device that finished booting: a banner, then silence
            # until someone presses RETURN.
            if not self.silent:
                await send("\r\nPress RETURN to get started!\r\n")
            while True:
                data = await reader.read(256)
                if not data:
                    return
                for char in data:
                    self.received.append(char)
                    if char in "\r\n":
                        line, self.typed = self.typed, ""
                        self.column = 0
                        await send("\r\n")
                        await self.answer(line, send)
                    elif char == "\x7f":
                        if self.typed:
                            self.typed = self.typed[:-1]
                            await send("\b \b")
                    elif char == "\x15":  # Ctrl-U kills the line and reprints the prompt
                        self.typed = ""
                        self.column = len(self.prompt_text())
                        await send("\r\n" + self.prompt_text())
                    elif char >= " ":
                        self.typed += char
                        if self.echo_input:
                            await send(char)
                            self.column += 1
                            if self.echo_wrap and self.column >= self.echo_wrap:
                                self.column = 0
                                await send("\r\n")
        except (ConnectionError, BrokenPipeError):
            pass  # the relay went away (teardown) while an answer was pending
        finally:
            writer.close()

    def prompt_text(self):
        return {"config": "r1(config)# ", "user": "r1> ", "login": "Username: "}.get(self.mode, PROMPT)

    async def prompt(self, send):
        if self.split_prompt:
            await send(self.prompt_text()[:3])
            await asyncio.sleep(0.03)
            await send(self.prompt_text()[3:])
        else:
            await send(self.prompt_text())
        self.column = len(self.prompt_text())
        for message in self.trailing:
            await asyncio.sleep(0.03)
            await send(message + self.prompt_text())

    async def _answer(self, line, send):
        self.commands.append(line)
        self.times.append(time.monotonic())
        if self.silent:
            return
        if self.mode == "login":
            self.mode = "privileged"
            await self.prompt(send)
        elif line == "" or line.startswith("terminal length ") or line in ("disable", "enable", "logout"):
            if line == "disable":
                self.mode = "user"
            elif line == "logout":
                self.mode = "login"
            elif line.startswith("terminal length "):
                self.terminal_length = int(line.rsplit(" ", 1)[1])
            await self.prompt(send)
        elif line == "configure terminal":
            self.mode = "config"
            await self.prompt(send)
        elif line == "end" and self.mode == "config":
            self.mode = "privileged"
            await self.prompt(send)
        elif line == "show running-config" or line.startswith("show running-config interface "):
            await self.emit(send)
            await self.prompt(send)
        else:
            await send("% Invalid input detected at '^' marker.\r\n\r\n")
            await self.prompt(send)

    async def emit(self, send):
        for index, text in enumerate(self.lines):
            if self.page_after is not None and index >= self.page_after:
                # A paged console stops at --More-- until a key is pressed.
                await send("\r\n--More-- ")
                return
            line = f"\x1b[32m{text}\x1b[0m" if index == 4 else text  # devices do send framing
            if self.split_crlf:
                await send(line + "\r")
                await asyncio.sleep(0.01)
                await send("\n")
            elif index in self.pause_inside:
                await send(line)
                await asyncio.sleep(self.pause_inside[index])
                await send("\r\n")
            else:
                await send(line + "\r\n")
            await asyncio.sleep(self.pause_after.get(index, 0))


class Browser:
    """The client side of the relay — guacd's position."""

    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.seen = ""
        self.closed = False

    async def type(self, text):
        self.writer.write(text)
        await self.writer.drain()

    def mark(self):
        return len(self.seen)

    async def read_until(self, needle, timeout=5.0, start=0):
        """Wait for ``needle`` in output received after position ``start``."""
        deadline = time.monotonic() + timeout
        while needle not in self.seen[start:]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f"console never showed {needle!r}; saw {self.seen[start:]!r}")
            data = await asyncio.wait_for(self.reader.read(4096), timeout=remaining)
            if not data:
                raise AssertionError("console closed")
            self.seen += data
        return self.seen

    def close(self):
        if not self.closed:
            self.closed = True
            self.writer.close()


async def until(predicate, timeout=5.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return False


class Harness:
    def __init__(self, lab_file, lab_data, node, recorder, session, browser, service):
        self.lab_file = lab_file
        self.lab_data = lab_data
        self.node = node
        self.recorder = recorder
        self.session = session
        self.browser = browser
        self.service = service

    async def press_return(self):
        """Reach a clean prompt the way a person would, then let it settle."""
        await self.browser.type("\r")
        await self.browser.read_until(PROMPT)
        await asyncio.sleep(SETTLE + 0.05)

    def start(self, snippet_id="ios-running-config", **overrides):
        record = self.service.definitions().find(snippet_id)
        body = {
            "revision": record.definition.revision if record is not None else "missing",
            "variables": {},
            "console_session": self.session.session_id,
            "runtime_generation": NodeRuntimeService().runtime_generation(LAB_ID, NODE_ID),
            **overrides,
        }
        return self.service.start(
            lab_file=self.lab_file,
            lab_id=LAB_ID,
            lab_data=self.lab_data,
            node_id=NODE_ID,
            console="primary",
            username="admin",
            snippet_id=snippet_id,
            recorder=self.recorder,
            audit={"lab_path": "/test-lab.json", "lab_name": "Test Lab", "target_type": "node",
                   "target_id": NODE_ID, "target_name": "r1", "detail": {}},
            **body,
        )

    async def run(self, snippet_id="ios-running-config", **overrides):
        return await self.finished(self.start(snippet_id, **overrides)["id"])

    async def finished(self, run_id):
        await asyncio.wait_for(asyncio.shield(self.service._runs[run_id].task), timeout=15)
        return self.service.get_run(lab_file=self.lab_file, lab_id=LAB_ID, run_id=run_id)

    def artifact(self, record, name="running-config"):
        return self.service.artifact_path(
            lab_file=self.lab_file, lab_id=LAB_ID, run_id=record["id"], name=name
        ).read_text(encoding="utf-8")

    async def stop(self):
        self.browser.close()
        await until(lambda: self.session._closed)
        await self.recorder.close_all()


@pytest.fixture()
def snippet_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LABS_DIR", str(tmp_path / "labs"))
    monkeypatch.setenv("RECORDINGS_DIR", str(tmp_path / "recordings"))
    monkeypatch.setenv("RECORDINGS_ENABLED", "true")
    monkeypatch.setenv("CONSOLE_SNIPPETS_ENABLED", "true")
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@pytest.fixture()
def lab_file(snippet_env):
    path = get_settings().LABS_DIR / "test-lab.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "schema": 2, "id": LAB_ID, "meta": {"name": "Test Lab"},
        "nodes": {str(NODE_ID): {
            "id": NODE_ID, "name": "r1", "type": "qemu", "template": "csr",
            "image": "csr1000v-universalk9.16.09.01", "console": "telnet",
        }},
    }))
    return path


def read_lab(lab_file):
    from app.services.lab_service import LabService

    relative_path = lab_file.relative_to(get_settings().LABS_DIR).as_posix()
    return LabService.read_lab_json_static(relative_path)


def seed_runtime(monkeypatch, console_port, **changes):
    monkeypatch.setattr(NodeRuntimeService, "_is_runtime_alive", lambda self, runtime: True)
    runtime_service = NodeRuntimeService()
    record = {
        "lab_id": LAB_ID, "node_id": NODE_ID, "kind": "qemu", "console": "telnet",
        "console_port": console_port, "pid": 4321, "pid_create_time": 111.0, "started_at": 1000.0,
        **changes,
    }
    with runtime_service._lock:
        runtime_service._registry[runtime_service._key(LAB_ID, NODE_ID)] = record
    return runtime_service


def change_runtime(seed, **changes):
    key = seed._key(LAB_ID, NODE_ID)
    with seed._lock:
        seed._registry[key] = {**seed._registry[key], **changes}


async def attach(*, lab_file, node, library, attachment=NONCE, username="admin"):
    """A relay with its upstream and a browser attached, plus a run service."""
    recorder = ConsoleRecordingService()
    node_port = await node.start()
    session = await recorder.start_session(
        lab_id=LAB_ID, lab_file=lab_file, lab_name="Test Lab", node_id=NODE_ID, node_name="r1",
        target_host="127.0.0.1", target_port=node_port, username=username, mode="primary",
        listen_host="127.0.0.1", attachment=attachment,
    )
    assert session is not None
    reader, writer = await telnetlib3.open_connection(
        host="127.0.0.1", port=session.listen_port, term="xterm"
    )
    browser = Browser(reader, writer)
    assert await until(lambda: session.ready)
    return recorder, session, browser, cs.SnippetRunService(library=library)


async def make_harness(lab_file, monkeypatch, library, node):
    """A console behind a relay with a browser attached, ready for a run."""
    NodeRuntimeService.reset_registry()
    recorder, session, browser, service = await attach(lab_file=lab_file, node=node, library=library)
    seed_runtime(monkeypatch, session.target_port)
    harness = Harness(lab_file, read_lab(lab_file), node, recorder, session, browser, service)
    await browser.read_until("Press RETURN")
    return harness


async def teardown(harness):
    harness.node.release.set()
    await harness.stop()
    NodeRuntimeService.reset_registry()


@pytest_asyncio.fixture()
async def harness(lab_file, monkeypatch):
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(RUNNING)), FakeIos())
    yield harness
    await teardown(harness)


# ---------------------------------------------------------------------------
# Relay: snippets-only mode, attachment nonce, input arbitration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_relay_exists_for_snippets_when_recording_is_disabled_and_refuses_to_record(
    snippet_env, monkeypatch
):
    monkeypatch.setenv("RECORDINGS_ENABLED", "false")
    get_settings.cache_clear()
    recorder = ConsoleRecordingService()
    session = await recorder.start_session(
        lab_id=LAB_ID, lab_file=snippet_env / "x.json", lab_name="x", node_id=1, node_name="n",
        target_host="127.0.0.1", target_port=1, username="u", listen_host="127.0.0.1",
    )
    try:
        assert session is not None
        assert session.recording_allowed is False
        assert session.status() == {
            "console_active": True, "recording": False, "recording_enabled": False,
            "recording_id": None, "started_at": None,
        }
        with pytest.raises(ValueError, match="disabled"):
            session.start_recording()
        assert not list((snippet_env / "x.json").parent.rglob("*.cast"))
    finally:
        await recorder.close_all()


@pytest.mark.asyncio
async def test_no_relay_when_both_features_are_off(snippet_env, monkeypatch):
    monkeypatch.setenv("RECORDINGS_ENABLED", "false")
    monkeypatch.setenv("CONSOLE_SNIPPETS_ENABLED", "false")
    get_settings.cache_clear()
    assert await ConsoleRecordingService().start_session(
        lab_id=LAB_ID, lab_file=snippet_env / "x.json", lab_name="x", node_id=1, node_name="n",
        target_host="127.0.0.1", target_port=1, username="u", listen_host="127.0.0.1",
    ) is None


@pytest.mark.asyncio
async def test_find_attached_resolves_the_exact_nonce_and_only_ready_sessions(lab_file):
    recorder = ConsoleRecordingService()
    first_node, second_node = FakeIos(), FakeIos()
    common = dict(lab_id=LAB_ID, lab_file=lab_file, lab_name="T", node_id=NODE_ID, node_name="r1",
                  target_host="127.0.0.1", username="admin", mode="primary", listen_host="127.0.0.1")
    first = await recorder.start_session(target_port=await first_node.start(), attachment=NONCE, **common)
    # A second launch of the same console (a reload) gets its own relay and nonce.
    second = await recorder.start_session(target_port=await second_node.start(), attachment="f" * 32, **common)
    lookup = dict(lab_file=lab_file, lab_id=LAB_ID, node_id=NODE_ID, mode="primary", username="admin")
    try:
        # Nothing attached yet: never reported as a console to drive.
        assert recorder.find_attached(**lookup, attachment=NONCE) is None
        for relay in (first, second):
            _, writer = await telnetlib3.open_connection(host="127.0.0.1", port=relay.listen_port, term="xterm")
            assert await until(lambda: relay.ready)
        assert recorder.find_attached(**lookup, attachment=NONCE) is first
        assert recorder.find_attached(**lookup, attachment="f" * 32) is second
        assert recorder.find_attached(**lookup, attachment="a" * 32) is None
        # Another account's or another console role's relay is not this caller's.
        assert recorder.find_attached(**{**lookup, "username": "someone"}, attachment=NONCE) is None
        assert recorder.find_attached(**{**lookup, "mode": "second"}, attachment=NONCE) is None
        # Legacy callers without a nonce get the latest relay, as before.
        assert recorder.find_attached(**lookup) is second
        assert recorder.find_attached(**lookup, attachment=None) is second
        assert recorder.session_by_id(first.session_id) is first
        assert recorder.session_by_id("nope") is None
        # An ended relay is no longer any caller's console.
        await recorder.close_all()
        assert recorder.find_attached(**lookup) is None
        assert recorder.session_by_id(first.session_id) is None
    finally:
        await recorder.close_all()


@pytest.mark.asyncio
async def test_relay_tracks_console_output_and_pending_keystrokes(harness):
    session = harness.session
    # Only the banner so far: its last line is empty, not a prompt.
    assert cs.tail_line(session.console_tail) == ""
    assert session.console_output_age is not None
    await harness.press_return()
    assert cs.tail_line(session.console_tail) == PROMPT
    assert session.console_input_pending is False

    # A keystroke that was forwarded but whose echo has not arrived yet.
    session._tail_dirty = True
    assert session.console_input_pending is True
    await harness.browser.type("rel")
    await harness.browser.read_until("r1# rel")
    assert session.console_input_pending is False
    assert cs.tail_line(session.console_tail) == "r1# rel"

    # The tail stays bounded no matter how much the console prints.
    session._observe_output("x" * 10_000)
    assert len(session.console_tail) <= 4096


@pytest.mark.asyncio
async def test_keystrokes_are_dropped_while_a_run_owns_the_console_and_never_replayed(harness):
    session, node, browser = harness.session, harness.node, harness.browser
    owner = object()
    await harness.press_return()
    sent_before = len(node.received)
    assert session.acquire_console(owner) is True
    assert session.console_busy is True
    assert session.acquire_console(object()) is False

    await browser.type("reload\rconfirm\r")
    await asyncio.sleep(0.1)
    assert len(node.received) == sent_before  # nothing reached the device
    with pytest.raises(ConsoleUnavailable):
        await session.send_console(object(), "show version\r")  # not the owner
    await session.send_console(owner, "show version\r")
    await browser.read_until("Invalid input")

    session.release_console(owner)
    assert session.console_busy is False
    session.release_console(object())  # releasing someone else's lease changes nothing
    assert session.console_busy is False
    await browser.type("\r")
    await browser.read_until("r1# \r\nr1# ")
    assert "".join(node.received[sent_before:]).startswith("show version\r\r")
    assert "reload" not in node.commands and "confirm" not in node.commands


# ---------------------------------------------------------------------------
# Arming: a run starts only from a recognized idle prompt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manual_partial_input_before_execution_is_refused_without_touching_the_console(harness):
    """Regression: a half-typed command must never be submitted by the run."""
    node, session = harness.node, harness.session
    await harness.press_return()
    before = len(node.received)
    for index, typed in enumerate(("reload", "wr", "configure terminal")):
        start = harness.browser.mark()
        if index:
            await harness.browser.type("\x15")  # Ctrl-U kills the line and reprints the prompt
            await harness.browser.read_until("\r\nr1# ", start=start)
            before = len(node.received)
            start = harness.browser.mark()
        await harness.browser.type(typed)
        await harness.browser.read_until(typed, start=start)  # the device echoes it
        await asyncio.sleep(SETTLE + 0.05)  # quiet, but the line is not a bare prompt
        with pytest.raises(cs.SnippetStartError) as refused:
            harness.start()
        assert refused.value.reason == "console_not_idle"
        assert refused.value.code == 409
        assert "Press Enter" in refused.value.message
        # Only the person's keystrokes reached the device: no probe newline.
        assert "".join(node.received[before:]) == typed
        assert not session.console_busy
        assert harness.service.list_runs(lab_file=harness.lab_file, lab_id=LAB_ID) == []
    assert node.commands == [""]  # the single RETURN the test sent by hand


@pytest.mark.asyncio
async def test_in_flight_keystroke_without_echo_refuses_the_run(harness):
    session = harness.session
    await harness.press_return()
    session._tail_dirty = True  # forwarded a moment ago; its echo is still on the way
    with pytest.raises(cs.SnippetStartError) as refused:
        harness.start()
    assert refused.value.reason == "console_not_idle"
    assert harness.node.commands == [""]


@pytest.mark.asyncio
async def test_no_prompt_no_run(harness):
    # Only the boot banner so far: nothing recognized to arm from.
    with pytest.raises(cs.SnippetStartError) as refused:
        harness.start()
    assert refused.value.reason == "console_not_idle"
    assert harness.node.commands == []

    # A prompt that just appeared is still live until the console is quiet.
    await harness.browser.type("\r")
    await harness.browser.read_until(PROMPT)
    with pytest.raises(cs.SnippetStartError) as refused:
        harness.start()
    assert refused.value.reason == "console_not_idle"
    assert harness.node.commands == [""]


@pytest.mark.parametrize(("typed", "reason"), [("disable", "privilege_required"), ("logout", "login_required")])
@pytest.mark.asyncio
async def test_missing_privilege_or_login_prompt_is_an_actionable_refusal(harness, typed, reason):
    await harness.press_return()
    await harness.browser.type(typed + "\r")
    await harness.browser.read_until(harness.node.prompt_text())
    await asyncio.sleep(SETTLE + 0.05)
    before = len(harness.node.received)
    with pytest.raises(cs.SnippetStartError) as refused:
        harness.start()
    assert refused.value.reason == reason
    assert "console" in refused.value.message
    assert len(harness.node.received) == before
    assert harness.service.list_runs(lab_file=harness.lab_file, lab_id=LAB_ID) == []


# ---------------------------------------------------------------------------
# Execution and capture
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_captures_running_config_without_echo_prompt_or_framing(harness, audit_events):
    await harness.press_return()
    record = await harness.run()
    assert record["status"] == "succeeded", record
    assert record["reason"] is None and record["message"] is None
    assert record["sent"] == [{"index": index, "status": "done"} for index in (1, 2)]  # `end` was skipped
    assert record["current_step"] is None and record["finished_at"]
    assert record["artifacts"] == [{"name": "running-config", "filename": "running-config.txt",
                                    "size": len(EXPECTED_CONFIG)}]
    assert record["unresolved_settings"] == []
    assert [step["index"] for step in record["plan"]] == [0, 1, 2]  # the rendered plan is kept whole
    assert harness.node.commands == ["", "terminal length 0", "show running-config", "terminal length 24"]
    assert harness.artifact(record) == EXPECTED_CONFIG
    assert "enable secret 5" in EXPECTED_CONFIG            # configuration data, verbatim
    assert "   uplink   with   spaces" in EXPECTED_CONFIG  # inner whitespace preserved
    for noise in ("\x1b", "show running-config", "r1#", "terminal length 0", "\r"):
        assert noise not in harness.artifact(record)

    run_dir = cs.runs_root(harness.lab_file, LAB_ID) / record["id"]
    assert run_dir == lab_recordings_dir(harness.lab_file, LAB_ID) / "snippets" / record["id"]
    assert run_dir.stat().st_mode & 0o777 == 0o700
    assert (run_dir / "run.meta").stat().st_mode & 0o777 == 0o600
    assert (run_dir / "running-config.txt").stat().st_mode & 0o777 == 0o600
    assert not list(run_dir.glob("*.json")) and not list(run_dir.glob(".tmp-*"))
    persisted = (run_dir / "run.meta").read_text()
    assert NONCE not in persisted and "attachment" not in persisted
    assert json.loads(persisted)["id"] == record["id"]

    assert not harness.session.console_busy
    await asyncio.sleep(SETTLE + 0.05)
    assert cs.tail_line(harness.session.console_tail) == PROMPT  # idle again for the next run

    # The engine reports the outcome; the API layer writes the start event.
    assert [event.event for event in audit_events] == ["snippet.finish"]
    finished = audit_events[0]
    assert finished.detail["snippet_id"] == "ios-running-config" and finished.detail["run_id"] == record["id"]
    assert finished.detail["status"] == "succeeded" and finished.detail["captures"] == 1
    assert finished.detail["sent"] == 2 and finished.detail["duration"] >= 0
    assert finished.target_id == NODE_ID and finished.lab_path == "/test-lab.json" and finished.lab_name == "Test Lab"
    # Metadata only: no command text, variable values, console output or nonce.
    trail = json.dumps([vars(event) for event in audit_events], default=str)
    for private in ("enable secret", "show running-config", "terminal length 0", "Building configuration", NONCE):
        assert private not in trail


@pytest.mark.asyncio
async def test_verified_profile_leaves_config_mode_first(harness):
    await harness.press_return()
    await harness.browser.type("configure terminal\r")
    await harness.browser.read_until("r1(config)# ")
    await asyncio.sleep(SETTLE + 0.05)
    record = await harness.run()
    assert record["status"] == "succeeded", record
    assert [step["index"] for step in record["sent"]] == [0, 1, 2]
    assert harness.node.commands == [
        "", "configure terminal", "end", "terminal length 0", "show running-config", "terminal length 24",
    ]
    assert harness.artifact(record) == EXPECTED_CONFIG


PANOS_PROMPT = "operator@firewall> "
PANOS_COMMAND = "show routing route"
PANOS_CAPTURE = r"""
version: 1
id: firewall-routes
name: Firewall routes
console: primary
prompt: '^[a-z]+@[a-z]+>[ \t]*$'
errors: ['^Invalid syntax\.$']
pager: '^--More--[ \t]*$'
limits:
  step_timeout: 1
  settle_seconds: 0.1
steps:
  - command: show routing route
    capture: routes
    ends_with: '^end of table$'
"""


class FakePanOs(FakeIos):
    """A CLI that sends full terminal redraws or answers without input echo."""

    def __init__(self, response):
        super().__init__(echo_input=False)
        self.response = response

    def prompt_text(self):
        return PANOS_PROMPT

    async def _answer(self, line, send):
        self.commands.append(line)
        if line:
            await self.response(send)
        else:
            await self.prompt(send)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("echo", "require_echo", "status"),
    [
        ("", False, "succeeded"),
        ("", True, "failed"),
        ("show routing route\r\n", False, "succeeded"),
        ("\x1b[2Koperator@firewall> show routing ro\r\nute\r\n", False, "succeeded"),
        ("\x1b[2Koperator@firewall> show routing ro\r\nute\r\n", True, "succeeded"),
        (PANOS_PROMPT + PANOS_PROMPT + "show routing ro\r\nute\r\n", True, "succeeded"),
    ],
)
async def test_capture_handles_pan_os_echo_variants(lab_file, monkeypatch, echo, require_echo, status):
    table = "Routes\nshow routing route\nend of table\n"

    async def answer(send):
        await send(echo + table.replace("\n", "\r\n") + PANOS_PROMPT)

    yaml = PANOS_CAPTURE + ("require_echo: true\n" if require_echo else "")
    node = FakePanOs(answer)
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(yaml)), node)
    try:
        await harness.browser.type("\r")
        await harness.browser.read_until(PANOS_PROMPT)
        await asyncio.sleep(SETTLE + 0.05)
        record = await harness.run("firewall-routes")
        assert node.commands == ["", PANOS_COMMAND]
        assert record["status"] == status, record
        if status == "succeeded":
            assert harness.artifact(record, "routes") == table
        else:
            assert record["reason"] == "echo_missing"
            assert not record["artifacts"]
    finally:
        await teardown(harness)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ("", "prompt_timeout"),
        ("Routes\r\nwrong@firewall> ", "prompt_timeout"),
        ("Routes\r\n" + PANOS_PROMPT, "incomplete_capture"),
        ("Invalid syntax.\r\n" + PANOS_PROMPT, "command_error"),
        ("Routes\r\n--More-- ", "unexpected_paging"),
        ("Routes\r\nend of table\r\n" + PANOS_PROMPT, None),
    ],
)
async def test_capture_waits_past_prompt_redraw_and_preserves_checks(lab_file, monkeypatch, answer, reason):
    async def respond(send):
        await send("\x1b[2K" + PANOS_PROMPT)
        # An unchanged prompt can sit on screen well past the quiet window
        # while the device is still preparing the actual response.
        await asyncio.sleep(SETTLE * 2)
        if answer:
            await send("\r\n" + answer)

    node = FakePanOs(respond)
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(PANOS_CAPTURE)), node)
    try:
        await harness.browser.type("\r")
        await harness.browser.read_until(PANOS_PROMPT)
        await asyncio.sleep(SETTLE + 0.05)
        record = await harness.run("firewall-routes")
        assert record["reason"] == reason, record
        if reason is None:
            assert record["status"] == "succeeded"
            assert harness.artifact(record, "routes") == "Routes\nend of table\n"
        else:
            assert record["status"] == "failed"
            assert not record["artifacts"]
    finally:
        await teardown(harness)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "redraw",
    [
        "\x1b[2Koperator@firewall> show routing rout\r\n",
        "show routing route\r\noperator@firewall> \r\n",
        "show routing route\r\n\x1b[2Kshow routing route\r\n",
        "operator@firewall> \x1b[2Koperator@firewall> \r\n",
    ],
)
@pytest.mark.parametrize("has_output", [False, True])
async def test_echo_and_redraws_are_not_captured_as_output(lab_file, monkeypatch, redraw, has_output):
    async def respond(send):
        await send(redraw + PANOS_PROMPT)
        await asyncio.sleep(SETTLE * 2)
        if has_output:
            # Preserve a matching prompt line in the middle of the table and
            # remove redisplays before its first line and after its last line.
            await send("\r\nRoutes\r\noperator@firewall> \r\nend of table\r\n" + PANOS_PROMPT)
            await send("\r\n" + PANOS_PROMPT)

    yaml = PANOS_CAPTURE.replace("    ends_with: '^end of table$'\n", "")
    node = FakePanOs(respond)
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(yaml)), node)
    try:
        await harness.browser.type("\r")
        await harness.browser.read_until(PANOS_PROMPT)
        await asyncio.sleep(SETTLE + 0.05)
        record = await harness.run("firewall-routes")
        if has_output:
            assert record["status"] == "succeeded", record
            assert harness.artifact(record, "routes") == "Routes\noperator@firewall> \nend of table\n"
        else:
            assert record["reason"] == "prompt_timeout", record
            assert not record["artifacts"]
    finally:
        await teardown(harness)


def test_headless_capture_still_requires_an_echo():
    run = SimpleNamespace(record={"headless": True})
    step = definition(PANOS_CAPTURE).steps[0]
    with pytest.raises(cs.RunFailure) as failure:
        cs.SnippetRunService()._capture(run, step, "Routes\nend of table\n")
    assert failure.value.reason == "echo_missing"


@pytest.mark.asyncio
async def test_capture_sees_the_prompt_through_log_lines_and_keeps_them(lab_file, monkeypatch):
    """#616: asynchronous log lines after the prompt do not hide it. The
    capture keeps the log lines and never the prompt itself."""
    table = "Routes\nend of table\n"
    log = "*Dec  2 10:00:00.000: %SYS-5-CONFIG_I: Configured from console by console"
    yaml = PANOS_CAPTURE.replace("    ends_with: '^end of table$'\n", "")

    async def respond(send):
        await send("\x1b[2K" + PANOS_PROMPT)
        # The answer arrives together with a log line printed after the prompt.
        await asyncio.sleep(SETTLE * 2)
        await send("\r\n" + table.replace("\n", "\r\n") + PANOS_PROMPT + "\r\n" + log + "\r\n")

    node = FakePanOs(respond)
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(yaml)), node)
    try:
        await harness.browser.type("\r")
        await harness.browser.read_until(PANOS_PROMPT)
        await asyncio.sleep(SETTLE + 0.05)
        record = await harness.run("firewall-routes")
        assert record["status"] == "succeeded", record
        assert harness.artifact(record, "routes") == table + log + "\n"
    finally:
        await teardown(harness)


@pytest.mark.asyncio
async def test_long_configuration_is_captured_to_its_known_ending(lab_file, monkeypatch):
    # A representative long configuration: every line different, known ending.
    lines = [f"interface GigabitEthernet{index}" for index in range(1, 1501)]
    lines += [f" ip address 10.{index // 250}.{index % 250}.1 255.255.255.0" for index in range(1500)]
    lines += ["!", "end"]
    node = FakeIos(lines=lines, split_prompt=True, echo_wrap=20)  # the echoed command wraps
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(RUNNING)), node)
    try:
        await harness.press_return()
        record = await harness.run()
        assert record["status"] == "succeeded", record
        text = harness.artifact(record)
        assert text == "\n".join(lines) + "\n"
        assert text.rstrip("\n").endswith("!\nend")
        assert record["artifacts"][0]["size"] == len(text)
        assert "show running-config" not in text
    finally:
        await teardown(harness)


@pytest.mark.asyncio
async def test_split_reads_slow_output_and_async_messages_do_not_split_the_capture(lab_file, monkeypatch):
    node = FakeIos(
        lines=CONFIG, pause_after={10: 0.3}, split_prompt=True,
        trailing=["\r\n%LINK-3-UPDOWN: Interface GigabitEthernet1, changed state to up\r\n"],
    )
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(RUNNING)), node)
    try:
        await harness.press_return()
        record = await harness.run()
        assert record["status"] == "succeeded", record
        assert harness.artifact(record) == EXPECTED_CONFIG  # trailing async noise excluded
        assert harness.node.commands == ["", "terminal length 0", "show running-config", "terminal length 24"]
    finally:
        await teardown(harness)


@pytest.mark.asyncio
async def test_cut_off_response_is_a_failure_and_never_published(lab_file, monkeypatch):
    """A prompt-like line followed by a pause ends the response early; without
    its `end` line that response is incomplete, so nothing is saved."""
    lines = CONFIG[:12] + ["r1#", *CONFIG[12:]]
    # The line's CRLF arrives after a pause longer than the settle window.
    node = FakeIos(lines=lines, pause_inside={12: 0.35})
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(RUNNING)), node)
    try:
        await harness.press_return()
        record = await harness.run()
        assert record["status"] == "failed" and record["reason"] == "incomplete_capture"
        assert record["artifacts"] == [] and record["pending_capture"] == "running-config"
        assert record["sent"][-1] == {"index": 2, "status": "failed"}
        assert record["unresolved_settings"] == ["terminal length"]
        assert not list(cs.runs_root(lab_file, LAB_ID).rglob("*.txt"))
        assert not (cs.runs_root(lab_file, LAB_ID) / record["id"] / "running-config.txt").exists()
        assert harness.node.commands[-1] == "show running-config"  # nothing sent after the failure
        assert not harness.session.console_busy
    finally:
        await teardown(harness)


@pytest.mark.asyncio
async def test_command_error_fails_the_step_with_the_device_message(harness):
    await harness.press_return()
    harness.service._library.items["broken"] = definition(BROKEN)
    record = await harness.run("broken")
    assert record["status"] == "failed" and record["reason"] == "command_error"
    assert "Step 1 (show nonexistent) reported an error: % Invalid input detected at '^' marker." in record["message"]
    assert record["artifacts"] == [] and record["pending_capture"] is None
    assert harness.node.commands[-1] == "show nonexistent"


@pytest.mark.asyncio
async def test_paging_output_fails_explicitly(lab_file, monkeypatch):
    node = FakeIos(lines=CONFIG, page_after=8)
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(RUNNING)), node)
    try:
        await harness.press_return()
        record = await harness.run()
        assert record["status"] == "failed" and record["reason"] == "unexpected_paging"
        assert "Press q or Space" in record["message"]
        assert record["artifacts"] == []
        assert harness.node.commands == ["", "terminal length 0", "show running-config"]  # no key pressed
    finally:
        await teardown(harness)


@pytest.mark.asyncio
async def test_timeout_when_the_device_stops_answering(lab_file, monkeypatch):
    quiet = RUNNING.replace("step_timeout: 3", "step_timeout: 1")
    node = FakeIos()
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(quiet)), node)
    try:
        # The console never showed a prompt: the run must not start.
        with pytest.raises(cs.SnippetStartError) as refused:
            harness.start()
        assert refused.value.reason == "console_not_idle"
        assert node.commands == []

        await harness.press_return()
        node.silent = True  # the device goes quiet mid-run
        started = time.monotonic()
        record = await harness.run()
        assert time.monotonic() - started < 4
        assert record["status"] == "failed" and record["reason"] == "prompt_timeout"
        assert "within 1 seconds" in record["message"]
        assert not harness.session.console_busy
        assert harness.service.is_active(record["id"]) is False
        assert harness.service._runs == {}
    finally:
        await teardown(harness)


@pytest.mark.asyncio
async def test_cancel_returns_the_console_and_keeps_completed_captures(lab_file, monkeypatch):
    node = FakeIos()
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(TWO_CAPTURES)), node)
    try:
        await harness.press_return()
        answer = node.answer

        async def hanging(line, send):
            if line == "show clock":
                await node.release.wait()
                return
            await answer(line, send)

        node.answer = hanging
        record = harness.start()
        run = harness.service._runs[record["id"]]
        assert await until(lambda: "show clock\r" in "".join(node.received)), node.received
        assert [item["name"] for item in run.record["artifacts"]] == ["first"]
        # While the run owns the console, keystrokes are dropped…
        await harness.browser.type("reload\r")
        await asyncio.sleep(0.05)
        assert "reload" not in node.commands
        assert harness.session.console_busy is True
        _, was_running = harness.service.cancel(lab_file=lab_file, lab_id=LAB_ID, run_id=record["id"])
        assert was_running is True
        await asyncio.wait_for(asyncio.shield(run.task), timeout=10)
        final = harness.service.get_run(lab_file=lab_file, lab_id=LAB_ID, run_id=record["id"])
        assert final["status"] == "cancelled" and final["reason"] == "cancelled"
        assert [item["name"] for item in final["artifacts"]] == ["first"]
        assert final["pending_capture"] == "second"
        assert final["sent"] == [
            {"index": 0, "status": "done"}, {"index": 1, "status": "done"}, {"index": 2, "status": "unknown"},
        ]  # `show clock` was dispatched; nobody confirmed it before the cancel
        assert final["unresolved_settings"] == ["terminal length"]
        assert harness.artifact(final, "first") == EXPECTED_CONFIG
        assert not harness.session.console_busy
        # …and they are not replayed once it is released.
        start = harness.browser.mark()
        await harness.browser.type("\r")
        await harness.browser.read_until("\r\nr1# ", start=start)
        assert "reload" not in node.commands
        assert "terminal length 24" not in node.commands  # nothing is sent after a cancel
        assert harness.service.cancel(lab_file=lab_file, lab_id=LAB_ID, run_id=record["id"])[1] is False
    finally:
        await teardown(harness)


@pytest.mark.asyncio
async def test_console_disconnect_ends_the_run(harness, audit_events):
    node = harness.node
    await harness.press_return()
    answer = node.answer

    async def hanging(line, send):
        if line == "show running-config":
            await asyncio.sleep(30)
            return
        await answer(line, send)

    node.answer = hanging
    record = harness.start()
    run = harness.service._runs[record["id"]]
    assert await until(lambda: "show running-config\r" in "".join(node.received))
    harness.browser.close()
    await asyncio.wait_for(asyncio.shield(run.task), timeout=10)
    final = harness.service.get_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=record["id"])
    assert final["status"] == "failed" and final["reason"] == "console_disconnected"
    assert final["sent"] == [{"index": 1, "status": "done"}, {"index": 2, "status": "unknown"}]  # dispatched, unconfirmed
    assert final["pending_capture"] == "running-config"
    assert final["unresolved_settings"] == ["terminal length"]
    assert any(event.event == "snippet.finish" and event.detail["reason"] == "console_disconnected" for event in audit_events)


@pytest.mark.asyncio
async def test_node_restart_or_stop_during_a_run_ends_it(harness):
    await harness.press_return()
    seed = NodeRuntimeService()
    record = harness.start()
    run = harness.service._runs[record["id"]]
    change_runtime(seed, pid=9999, started_at=2000.0)
    await asyncio.wait_for(asyncio.shield(run.task), timeout=10)
    final = harness.service.get_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=record["id"])
    assert final["status"] == "failed" and final["reason"] == "runtime_changed"
    assert "show running-config" not in harness.node.commands
    assert not harness.session.console_busy

    with seed._lock:
        seed._registry.pop(seed._key(LAB_ID, NODE_ID))
    with pytest.raises(cs.SnippetStartError) as refused:
        harness.start()
    assert refused.value.reason == "node_stopped"


# ---------------------------------------------------------------------------
# Start-time refusals: nothing is sent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_revision_bad_binding_and_ineligible_snippet_never_write(harness):
    node = harness.node
    await harness.press_return()
    before = len(node.received)
    cases = [
        (dict(revision="0000000000000000"), "stale_revision"),
        (dict(console_session="0" * 8), "console_replaced"),
        (dict(console_session=None), "console_replaced"),
        (dict(runtime_generation="f" * 16), "runtime_changed"),
        (dict(snippet_id="not-allowed"), "snippet_ineligible"),
    ]
    for overrides, reason in cases:
        with pytest.raises(cs.SnippetStartError) as refused:
            harness.start(**overrides)
        assert refused.value.reason == reason, overrides
    assert len(node.received) == before
    assert harness.service.list_runs(lab_file=harness.lab_file, lab_id=LAB_ID) == []
    assert not harness.session.console_busy


@pytest.mark.asyncio
async def test_start_binds_the_exact_relay_of_the_same_actor(lab_file, monkeypatch):
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(RUNNING)), FakeIos())
    other = await harness.recorder.start_session(
        lab_id=LAB_ID, lab_file=lab_file, lab_name="T", node_id=NODE_ID, node_name="r1",
        target_host="127.0.0.1", target_port=await FakeIos().start(), username="mallory",
        mode="primary", listen_host="127.0.0.1", attachment=NONCE,
    )
    mallory_browser = await telnetlib3.open_connection(host="127.0.0.1", port=other.listen_port, term="xterm")
    assert await until(lambda: other.ready)
    try:
        await harness.press_return()
        before = len(harness.node.received)
        # Another account's relay id — even with a matching nonce — is refused…
        with pytest.raises(cs.SnippetStartError) as refused:
            harness.start(console_session=other.session_id)
        assert refused.value.reason == "console_not_attached"
        stranger = harness.service.eligible(
            lab_file=lab_file, lab_id=LAB_ID, lab_data=harness.lab_data, node_id=NODE_ID, console="primary",
            username="mallory", recorder=harness.recorder, attachment=NONCE,
        )
        assert stranger["console_session"] == other.session_id  # mallory's nonce resolves mallory's relay
        mine = harness.service.eligible(
            lab_file=lab_file, lab_id=LAB_ID, lab_data=harness.lab_data, node_id=NODE_ID, console="primary",
            username="admin", recorder=harness.recorder, attachment=NONCE,
        )
        assert mine["console_session"] == harness.session.session_id
        assert len(harness.node.received) == before
        # …and an ended relay id is "replaced", never substituted by a live one.
        await other.close()
        with pytest.raises(cs.SnippetStartError) as refused:
            harness.start(console_session=other.session_id)
        assert refused.value.reason == "console_replaced"
        assert (await harness.run())["status"] == "succeeded"
    finally:
        await teardown(harness)


@pytest.mark.asyncio
async def test_busy_console_and_actor_limits_refuse_a_second_run(lab_file, monkeypatch):
    node = FakeIos()
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(RUNNING)), node)
    try:
        await harness.press_return()
        answer = node.answer

        async def hanging(line, send):
            if line == "show running-config":
                await node.release.wait()
                return
            await answer(line, send)

        node.answer = hanging
        first = harness.start()
        run = harness.service._runs[first["id"]]
        assert await until(lambda: "show running-config\r" in "".join(node.received))
        with pytest.raises(cs.SnippetStartError) as refused:
            harness.start()
        assert refused.value.reason == "console_busy"
        # One run per actor, even on another console of theirs.
        harness.recorder._sessions["another-relay"] = SimpleNamespace(
            session_id="another-relay", _closed=False, ready=True, console_busy=False, endpoint_busy=False,
            username="admin", mode="primary", lab_file=lab_file, lab_id=LAB_ID, node_id=NODE_ID,
        )
        try:
            with pytest.raises(cs.SnippetStartError) as refused:
                harness.start(console_session="another-relay")
            assert refused.value.reason == "console_busy"
            assert "already have a snippet running" in refused.value.message
        finally:
            harness.recorder._sessions.pop("another-relay", None)
        harness.service.cancel(lab_file=lab_file, lab_id=LAB_ID, run_id=first["id"])
        await asyncio.wait_for(asyncio.shield(run.task), timeout=10)
    finally:
        await teardown(harness)


@pytest.mark.asyncio
async def test_typed_variable_is_rendered_into_one_command(lab_file, monkeypatch):
    library = FakeLibrary(*parse_snippet_stream(
        (BUILTINS / "ios-interface-config.yml").read_text() + "---\n" + (BUILTINS / "ios-running-config.yml").read_text()
    ))
    interface_block = ["Building configuration...", "", "Current configuration : 150 bytes", "!",
                       "interface GigabitEthernet2", " ip address 10.0.0.2 255.255.255.0", "end"]
    node = FakeIos(lines=interface_block)
    harness = await make_harness(lab_file, monkeypatch, library, node)
    try:
        await harness.press_return()
        await asyncio.sleep(0.45)  # the shipped recipes validate a prompt after 0.5 s of silence
        revision = library.find("ios-interface-config").definition.revision
        preview = harness.service.preview(
            lab_data=harness.lab_data, node_id=NODE_ID, console="primary", snippet_id="ios-interface-config",
            revision=revision, variables={"interface": "GigabitEthernet2"},
        )
        assert [step["command"] for step in preview["steps"]] == [
            "end", "terminal length 0", "show running-config interface GigabitEthernet2",
        ]
        assert [step["when_mode"] for step in preview["steps"]] == ["config", None, None]
        assert preview["restore"] == ["terminal length 24"]
        for bad in ({"interface": "GigabitEthernet2; reload"}, {"interface": "a\nb"}, {"interface": ""},
                    {"interface": 5}, {"other": "x"}):
            with pytest.raises(cs.SnippetStartError) as refused:
                harness.service.preview(
                    lab_data=harness.lab_data, node_id=NODE_ID, console="primary", snippet_id="ios-interface-config",
                    revision=revision, variables=bad,
                )
            assert refused.value.code == 400 and refused.value.reason == "invalid_variables"
            assert refused.value.field == next(iter(bad))  # the bare variable name, for the form
            assert refused.value.field in refused.value.fields
        assert node.commands == [""]  # previews never touch the console

        record = await harness.run("ios-interface-config", variables={"interface": "GigabitEthernet2"})
        assert record["status"] == "succeeded", record
        assert record["variables"] == {"interface": "GigabitEthernet2"}
        # `end` only runs from configuration mode; the console was at the prompt.
        assert harness.node.commands[1:3] == ["terminal length 0", "show running-config interface GigabitEthernet2"]
        assert [step["index"] for step in record["sent"]] == [1, 2]
        assert harness.artifact(record, "interface-config") == "\n".join(interface_block) + "\n"
        # Without a value the declared default is used.
        record = await harness.run("ios-interface-config")
        assert record["status"] == "succeeded", record
        assert harness.node.commands[-2] == "show running-config interface GigabitEthernet1"
        assert record["variables"] == {"interface": "GigabitEthernet1"}
    finally:
        await teardown(harness)


@pytest.mark.asyncio
async def test_whole_session_recording_keeps_working_during_a_run(harness):
    session = harness.session
    session.start_recording()
    await harness.press_return()
    record = await harness.run()
    assert record["status"] == "succeeded", record
    assert session.status()["recording"] is True
    status = session.stop_recording()
    assert status["recording"] is False

    cast = session._cast_path
    events = [json.loads(line) for line in cast.read_text(encoding="utf-8").splitlines()[1:]]
    output = "".join(event[2] for event in events if event[1] == "o")
    keystrokes = "".join(event[2] for event in events if event[1] == "i")
    assert "enable secret 5" in output  # the browser kept seeing everything
    for command in ("terminal length 0\r", "show running-config\r", "terminal length 24\r"):
        assert command in keystrokes  # the run's own commands are recorded like typed input
    assert cast.stat().st_mode & 0o777 == 0o600
    assert len(list(cast.parent.glob("*.cast"))) == 1


# ---------------------------------------------------------------------------
# Eligibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_eligibility_is_resolved_from_template_image_and_console(harness, monkeypatch):
    await harness.press_return()
    service, data = harness.service, harness.lab_data
    common = dict(lab_file=harness.lab_file, lab_id=LAB_ID, lab_data=data, node_id=NODE_ID,
                  username="admin", recorder=harness.recorder)

    listed = service.eligible(console="primary", **common)
    assert [item["id"] for item in listed["snippets"]] == ["ios-running-config"]
    assert listed["console_attached"] is True and listed["console_session"] == harness.session.session_id
    assert listed["console_busy"] is False and listed["reason"] is None and listed["enabled"] is True
    assert listed["running"] is True and listed["console_type"] == "telnet"
    assert listed["runtime_generation"] == NodeRuntimeService().runtime_generation(LAB_ID, NODE_ID)
    summary = listed["snippets"][0]
    assert summary["variables"] == [] and summary["captures"] == ["running-config"] and summary["revision"]
    # With the nonce, only the relay launched with it is reported.
    nonce_none = service.eligible(console="primary", attachment="a" * 32, **common)
    assert nonce_none["console_session"] is None and nonce_none["console_attached"] is False
    assert nonce_none["snippets"] == listed["snippets"]

    # The snippet is declared for the primary console only.
    second = service.eligible(console="second", **common)
    assert second["snippets"] == [] and second["reason"] == "console_unavailable"
    # The definition still appears when the image doesn't match.
    data["nodes"][str(NODE_ID)]["image"] = "iosv-15.6"
    narrowed = service.eligible(console="primary", **common)
    assert [item["out_of_scope"] for item in narrowed["snippets"]] == [["image"]]
    assert narrowed["reason"] is None
    data["nodes"][str(NODE_ID)]["image"] = "CSR1000V-17.03.04a"
    assert [item["out_of_scope"] for item in service.eligible(console="primary", **common)["snippets"]] == [[]]

    # A console with no definitions still reports a reason.
    service._library = FakeLibrary(clock("second-clock", console="second"))
    empty = service.eligible(console="primary", **common)
    assert empty["snippets"] == [] and empty["reason"] == "no_snippets"
    # A non-telnet console is named as such.
    monkeypatch.setattr(NodeRuntimeService, "console_info", lambda self, lab_data, node_id, host="127.0.0.1", mode="primary": {
        "console": "vnc", "port": 5900,
    })
    vnc = service.eligible(console="primary", **common)
    assert vnc == {**vnc, "console_type": "vnc", "reason": "console_not_telnet", "snippets": [], "console_session": None}
    # The instance switch wins over everything.
    monkeypatch.setenv("CONSOLE_SNIPPETS_ENABLED", "false")
    get_settings.cache_clear()
    disabled = service.eligible(console="primary", **common)
    assert disabled == {**disabled, "enabled": False, "reason": "feature_disabled", "snippets": []}
    with pytest.raises(cs.SnippetStartError) as refused:
        harness.start()
    assert refused.value.reason == "feature_disabled"
    assert "disabled on this instance" in refused.value.message
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Image matching for discovery, preview and runs (#638)
# ---------------------------------------------------------------------------


def clock(snippet_id, *, console="primary", extra=""):
    return definition(f"""
version: 1
id: {snippet_id}
name: Clock {snippet_id}
console: {console}
{extra}
{PROFILE}
steps:
  - command: show clock
    capture: clock
""")


@pytest.mark.asyncio
async def test_node_discovery_and_preview_use_image_filters_without_template_lookup(harness, monkeypatch):
    await harness.press_return()
    service, data = harness.service, harness.lab_data
    service._library = FakeLibrary(
        clock("eos-clock", extra="images: ['veos*']"), definition(RUNNING),
        clock("any-clock"), clock("aux-clock", console="second"),
    )

    def unexpected_lookup(*args, **kwargs):
        pytest.fail("Snippet applicability must not look up a template")

    monkeypatch.setattr(TemplateService, "get_template", unexpected_lookup)
    common = dict(lab_file=harness.lab_file, lab_id=LAB_ID, lab_data=data, node_id=NODE_ID,
                  console="primary", username="admin", recorder=harness.recorder)

    def listed():
        return [(item["id"], item["out_of_scope"]) for item in service.eligible(**common)["snippets"]]

    assert listed() == [("ios-running-config", []), ("any-clock", []), ("eos-clock", ["image"])]

    data["nodes"][str(NODE_ID)]["image"] = "i86bi_linux-l3"
    answer = service.eligible(**common)
    assert answer["reason"] is None and answer["console_attached"] is True
    assert listed() == [("any-clock", []), ("eos-clock", ["image"]), ("ios-running-config", ["image"])]

    def preview(snippet_id):
        found = service.definitions().find(snippet_id)
        return service.preview(
            lab_data=data, node_id=NODE_ID, console="primary", snippet_id=snippet_id,
            revision=found.definition.revision if found else "missing", variables={},
        )

    plan = preview("ios-running-config")
    assert plan["out_of_scope"] == ["image"] and plan["steps"][-1]["command"] == "show running-config"
    assert preview("any-clock")["out_of_scope"] == []
    for snippet_id, message in (("aux-clock", "second console"), ("gone", "not in the library")):
        with pytest.raises(cs.SnippetStartError) as refused:
            preview(snippet_id)
        assert refused.value.reason == "snippet_ineligible" and message in refused.value.message
    monkeypatch.setenv("CONSOLE_SNIPPETS_ENABLED", "false")
    get_settings.cache_clear()
    disabled = service.eligible(**common)
    assert disabled == {**disabled, "reason": "feature_disabled", "snippets": []}
    for refused_call in (lambda: preview("any-clock"), harness.start):
        with pytest.raises(cs.SnippetStartError) as refused:
            refused_call()
        assert refused.value.reason == "feature_disabled"
    get_settings.cache_clear()
    assert harness.node.commands == [""]


@pytest.mark.asyncio
async def test_image_mismatched_manual_run_keeps_console_checks_and_automation_refuses(harness):
    await harness.press_return()
    harness.lab_data["nodes"][str(NODE_ID)]["image"] = "i86bi_linux-l3"
    for overrides, reason in (
        ({"headless": True}, "snippet_ineligible"),
        ({"revision": "0" * 16}, "stale_revision"),
        ({"console_session": "f" * 8}, "console_replaced"),
        ({"runtime_generation": "f" * 16}, "runtime_changed"),
    ):
        with pytest.raises(cs.SnippetStartError) as refused:
            harness.start(**overrides)
        assert refused.value.reason == reason
    assert harness.node.commands == [""]

    record = await harness.run()
    assert record["status"] == "succeeded", record
    assert record["out_of_scope"] == ["image"]
    assert harness.artifact(record) == EXPECTED_CONFIG

    await asyncio.sleep(0.16)
    await harness.browser.type("reload")
    await asyncio.sleep(0.16)
    sent = list(harness.node.commands)
    with pytest.raises(cs.SnippetStartError) as refused:
        harness.start()
    assert refused.value.reason == "console_not_idle"
    assert harness.node.commands == sent


# ---------------------------------------------------------------------------
# Durable history
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_history_survives_a_lab_move_and_isolates_labs_that_reuse_a_name(harness, monkeypatch):
    await harness.press_return()
    first = await harness.run()
    second = await harness.run()
    service, lab_id = harness.service, LAB_ID

    listed = service.list_runs(lab_file=harness.lab_file, lab_id=lab_id)
    assert [run["id"] for run in listed] == [second["id"], first["id"]]  # newest first
    assert service.get_run(lab_file=harness.lab_file, lab_id=lab_id, run_id=first["id"])["status"] == "succeeded"
    assert service.artifact_path(lab_file=harness.lab_file, lab_id=lab_id, run_id=first["id"], name="running-config").is_file()
    for bad in ("../" + first["id"], "not-a-run-id", first["id"] + "/x", "", None):
        with pytest.raises(FileNotFoundError):
            service.get_run(lab_file=harness.lab_file, lab_id=lab_id, run_id=bad)
    with pytest.raises(FileNotFoundError):
        service.artifact_path(lab_file=harness.lab_file, lab_id=lab_id, run_id=first["id"], name="running-config.txt")
    with pytest.raises((FileNotFoundError, ValueError)):
        service.artifact_path(lab_file=harness.lab_file, lab_id=lab_id, run_id=first["id"], name="../run.meta")

    # The lab is renamed/moved: the JSON and its sidecar travel together.
    await harness.stop()
    monkeypatch.setattr(harness, "stop", lambda: asyncio.sleep(0))
    moved = harness.lab_file.parent / "archive" / "renamed.json"
    moved.parent.mkdir()
    target_root = lab_recordings_dir(moved, lab_id)
    target_root.parent.mkdir(parents=True)
    lab_recordings_dir(harness.lab_file, lab_id).rename(target_root)
    harness.lab_file.rename(moved)
    moved_list = service.list_runs(lab_file=moved, lab_id=lab_id)
    assert [run["id"] for run in moved_list] == [second["id"], first["id"]]
    assert service.artifact_path(lab_file=moved, lab_id=lab_id, run_id=first["id"], name="running-config").is_file()

    # A different lab that reuses the file name sees none of it…
    other_lab = get_settings().LABS_DIR / "test-lab.json"
    other_lab.write_text(json.dumps({"schema": 2, "id": "another-lab-id", "nodes": {}}))
    assert service.list_runs(lab_file=other_lab, lab_id="another-lab-id") == []
    assert service.list_runs(lab_file=other_lab, lab_id=lab_id) == []
    assert service.list_runs(lab_file=get_settings().LABS_DIR / "missing.json", lab_id=lab_id) == []
    # …recordings listings never mistake runs for recordings…
    assert [path.name for path in target_root.iterdir()] == ["snippets"]
    # …and lab scanners never see a JSON record under the labs tree. (They do
    # list the `.recordings/<lab file>` sidecar *directories*, as before this
    # change; reading those as labs fails harmlessly.)
    scanned = iter_lab_json_files(get_settings().LABS_DIR)
    assert sorted(path.name for path in scanned if path.is_file()) == ["renamed.json", "test-lab.json"]
    assert not [path for path in get_settings().LABS_DIR.rglob("run*.json")]

    # Deleting one run removes only its directory.
    removed = service.delete_run(lab_file=moved, lab_id=lab_id, run_id=first["id"])
    assert removed["id"] == first["id"]
    assert [run["id"] for run in service.list_runs(lab_file=moved, lab_id=lab_id)] == [second["id"]]
    assert not (cs.runs_root(moved, lab_id) / first["id"]).exists()
    assert (cs.runs_root(moved, lab_id) / second["id"] / "running-config.txt").is_file()
    with pytest.raises(FileNotFoundError):
        service.delete_run(lab_file=moved, lab_id=lab_id, run_id=first["id"])


@pytest.mark.asyncio
async def test_a_running_run_cannot_be_deleted(harness):
    await harness.press_return()
    node = harness.node
    answer = node.answer

    async def hanging(line, send):
        if line == "show running-config":
            await asyncio.sleep(30)
            return
        await answer(line, send)

    node.answer = hanging
    record = harness.start()
    run = harness.service._runs[record["id"]]
    assert await until(lambda: "show running-config\r" in "".join(node.received))
    with pytest.raises(ValueError, match="still running"):
        harness.service.delete_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=record["id"])
    assert (cs.runs_root(harness.lab_file, LAB_ID) / record["id"] / "run.meta").is_file()
    harness.service.cancel(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=record["id"])
    await asyncio.wait_for(asyncio.shield(run.task), timeout=10)
    harness.service.delete_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=record["id"])
    assert harness.service.list_runs(lab_file=harness.lab_file, lab_id=LAB_ID) == []


@pytest.mark.asyncio
async def test_runs_left_running_by_an_earlier_process_become_interrupted(harness):
    await harness.press_return()
    record = await harness.run()
    stale = cs.runs_root(harness.lab_file, LAB_ID) / record["id"]
    crashed = {**json.loads((stale / "run.meta").read_text()), "status": "running", "reason": None,
               "message": None, "finished_at": None, "current_step": 2, "sent": [{"index": 1, "status": "done"}]}
    (stale / "run.meta").write_text(json.dumps(crashed))
    fresh = cs.SnippetRunService(harness.service.definitions())

    # Listing after a restart closes the orphan out lazily…
    listed = fresh.list_runs(lab_file=harness.lab_file, lab_id=LAB_ID)
    assert listed[0]["status"] == "interrupted" and listed[0]["reason"] == "backend_restarted"
    assert listed[0]["finished_at"] and listed[0]["current_step"] is None and listed[0]["sent"] == crashed["sent"]

    # …as does reading it, and the startup sweep counts only what it changed.
    (stale / "run.meta").write_text(json.dumps(crashed))
    assert fresh.get_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=record["id"])["status"] == "interrupted"
    (stale / "run.meta").write_text(json.dumps(crashed))
    assert fresh.reconcile_interrupted(get_settings().LABS_DIR) == 1
    assert fresh.reconcile_interrupted(get_settings().LABS_DIR) == 0

    # A run that is live in this process is never reconciled away.
    (stale / "run.meta").write_text(json.dumps(crashed))
    fresh._runs[record["id"]] = SimpleNamespace(
        task=asyncio.get_running_loop().create_future(), record=crashed,
        lab_id=LAB_ID, session=SimpleNamespace(lab_file=harness.lab_file),
    )
    try:
        assert fresh.is_active(record["id"]) is True
        assert fresh.reconcile_interrupted(get_settings().LABS_DIR) == 0
        assert fresh.get_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=record["id"])["status"] == "running"
    finally:
        fresh._runs.clear()
    assert fresh.reconcile_interrupted(get_settings().LABS_DIR) == 1


@pytest.mark.asyncio
async def test_an_active_run_is_scoped_to_its_lab_in_the_service(harness):
    """Regression: lookups by id never cross labs, not even internally."""
    node = harness.node
    answer = node.answer

    async def hanging(line, send):
        if line == "show running-config":
            await node.release.wait()
            return
        await answer(line, send)

    node.answer = hanging
    await harness.press_return()
    live = harness.start()
    run = harness.service._runs[live["id"]]
    assert await until(lambda: "show running-config\r" in "".join(node.received))
    service = harness.service
    other_file = get_settings().LABS_DIR / "lab-a.json"
    other_file.write_text(json.dumps({"schema": 2, "id": "lab-a", "nodes": {}}))

    wrong_lab = dict(lab_file=other_file, lab_id="lab-a", run_id=live["id"])
    wrong_id = dict(lab_file=harness.lab_file, lab_id="lab-a", run_id=live["id"])
    wrong_file = dict(lab_file=other_file, lab_id=LAB_ID, run_id=live["id"])
    right_lab = dict(lab_file=harness.lab_file, lab_id=LAB_ID)
    for scope in (wrong_lab, wrong_id, wrong_file):
        for call in (service.get_run, service.delete_run, service.cancel):
            with pytest.raises(FileNotFoundError):
                call(**scope)
        with pytest.raises(FileNotFoundError):
            service.artifact_path(**scope, name="running-config")
        assert service.is_active(live["id"], lab_file=scope["lab_file"], lab_id=scope["lab_id"]) is False
    assert service.list_runs(lab_file=other_file, lab_id="lab-a") == []
    assert service.list_runs(lab_file=other_file, lab_id=LAB_ID) == []
    assert service.is_active(live["id"]) is True and service.is_active(**right_lab, run_id=live["id"]) is True
    assert run.cancel_requested is False
    assert service.get_run(**right_lab, run_id=live["id"])["status"] == "running"

    # A lab move keeps the run reachable under its new path only.
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(harness, "stop", lambda: asyncio.sleep(0))
        moved = harness.lab_file.parent / "moved.json"
        target_root = lab_recordings_dir(moved, LAB_ID)
        target_root.parent.mkdir(parents=True, exist_ok=True)
        lab_recordings_dir(harness.lab_file, LAB_ID).rename(target_root)
        harness.lab_file.rename(moved)
        run.session.lab_file = moved  # what the recorder does on a lab move
        assert service.is_active(live["id"], lab_file=moved, lab_id=LAB_ID) is True
        with pytest.raises(FileNotFoundError):
            service.get_run(lab_file=get_settings().LABS_DIR / "test-lab.json", lab_id=LAB_ID, run_id=live["id"])
        record, was_running = service.cancel(lab_file=moved, lab_id=LAB_ID, run_id=live["id"])
        assert was_running is True and record["status"] == "running"
        await asyncio.wait_for(asyncio.shield(run.task), timeout=10)
        assert service.get_run(lab_file=moved, lab_id=LAB_ID, run_id=live["id"])["status"] == "cancelled"
    finally:
        monkeypatch.undo()
        run.session.lab_file = get_settings().LABS_DIR / "test-lab.json"


# ---------------------------------------------------------------------------
# Release-review regressions
# ---------------------------------------------------------------------------

GAPPED = f"""
version: 1
id: ios-running-config
name: Gapped
console: primary
images: ['csr1000v*']
{PROFILE}
steps:
  - command: terminal length 0
  - wait: 1
  - command: show running-config
    capture: running-config
    ends_with: '^end$'
restore:
  - command: terminal length 24
    label: terminal length
"""


@pytest.mark.asyncio
async def test_the_library_is_read_again_for_every_operation(harness, monkeypatch):
    """An edited or deleted definition applies at once; no restart needed."""
    live = FakeLibrary(definition(RUNNING))
    monkeypatch.setattr(cs, "load_library", lambda: live)
    service = harness.service = cs.SnippetRunService()  # no injected stand-in: the production path
    await harness.press_return()
    before = live.find("ios-running-config").definition.revision

    # Edited: the revision moves, so a start that still holds the old one is stale.
    live.items["ios-running-config"] = definition(RUNNING.replace("name: Running configuration", "name: Running config"))
    assert service.definitions().find("ios-running-config").definition.revision != before
    with pytest.raises(cs.SnippetStartError) as refused:
        harness.start(revision=before)
    assert refused.value.reason == "stale_revision"
    record = await harness.run()
    assert record["status"] == "succeeded" and record["snippet_name"] == "Running config"

    # Deleted: no longer offered, and starting it by id is refused.
    del live.items["ios-running-config"]
    await asyncio.sleep(0.16)
    listed = service.eligible(
        lab_file=harness.lab_file, lab_id=LAB_ID, lab_data=harness.lab_data, node_id=NODE_ID,
        console="primary", username="admin", recorder=harness.recorder,
    )
    assert listed["snippets"] == [] and listed["reason"] == "no_snippets"
    with pytest.raises(cs.SnippetStartError) as refused:
        harness.start()
    assert refused.value.reason == "no_snippets"
    assert harness.node.commands.count("show running-config") == 1


@pytest.mark.asyncio
async def test_a_download_requires_a_committed_artifact_manifest_entry(harness):
    await harness.press_return()
    record = await harness.run()
    run_dir = cs.runs_root(harness.lab_file, LAB_ID) / record["id"]
    lookup = dict(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=record["id"])
    assert harness.service.artifact_path(**lookup, name="running-config").name == "running-config.txt"

    # Files on disk that the record never committed are not published captures.
    (run_dir / "stray.txt").write_text("left over")
    (run_dir / "late.txt").write_text("written just before a crash")
    for name in ("stray", "late"):
        with pytest.raises(FileNotFoundError):
            harness.service.artifact_path(**lookup, name=name)

    # The manifest is the gate, not the directory: an entry must name its own file.
    stored = json.loads((run_dir / "run.meta").read_text())
    (run_dir / "run.meta").write_text(json.dumps({**stored, "artifacts": [
        {"name": "gone", "filename": "gone.txt", "size": 3},
        {"name": "elsewhere", "filename": "../run.meta", "size": 10},
    ]}))
    for name in ("gone", "elsewhere", "running-config", "stray"):
        with pytest.raises(FileNotFoundError):
            harness.service.artifact_path(**lookup, name=name)


@pytest.mark.asyncio
async def test_every_send_is_on_disk_as_pending_before_it_leaves_and_confirmed_after(harness):
    node = harness.node
    await harness.press_return()
    answer = node.answer
    observed = []

    async def observing(line, send):
        run = harness.service._runs[run_id]
        on_disk = json.loads((cs.runs_root(harness.lab_file, LAB_ID) / run_id / "run.meta").read_text())
        observed.append((line, [e["status"] for e in on_disk["sent"]], [e["status"] for e in on_disk["restore"]]))
        if line == "show running-config":
            await node.release.wait()
        return await answer(line, send)

    node.answer = observing
    run_id = harness.start()["id"]
    run = harness.service._runs[run_id]
    assert await until(lambda: "show running-config\r" in "".join(node.received))
    # The dispatch of the step in flight is durable, as "pending".
    assert observed == [
        ("terminal length 0", ["pending"], ["not_sent"]),
        ("show running-config", ["done", "pending"], ["not_sent"]),
    ]
    node.release.set()
    await asyncio.wait_for(asyncio.shield(run.task), timeout=15)
    # Restore commands are dispatched the same way, then confirmed like steps.
    assert observed[2] == ("terminal length 24", ["done", "done"], ["pending"])
    final = harness.service.get_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=run_id)
    assert final["sent"] == [{"index": 1, "status": "done"}, {"index": 2, "status": "done"}]
    assert final["restore"] == [{"index": 0, "command": "terminal length 24", "label": "terminal length",
                                 "status": "done"}]
    assert final["unresolved_settings"] == [] and final["status"] == "succeeded"


@pytest.mark.asyncio
async def test_a_dispatched_command_cancelled_or_interrupted_unconfirmed_is_indeterminate(harness):
    node = harness.node
    await harness.press_return()
    answer = node.answer

    async def hanging(line, send):
        if line == "show running-config":
            await node.release.wait()
        return await answer(line, send)

    node.answer = hanging
    run_id = harness.start()["id"]
    run = harness.service._runs[run_id]
    assert await until(lambda: "show running-config\r" in "".join(node.received))
    harness.service.cancel(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=run_id)
    await asyncio.wait_for(asyncio.shield(run.task), timeout=15)
    cancelled = harness.service.get_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=run_id)
    assert cancelled["status"] == "cancelled"
    assert cancelled["sent"] == [{"index": 1, "status": "done"}, {"index": 2, "status": "unknown"}]
    assert cancelled["restore"][0]["status"] == "not_sent"
    assert cancelled["unresolved_settings"] == ["terminal length"]

    # A crash between dispatch and confirmation: the next start marks the
    # run interrupted and the dispatch unknown, on disk.
    stale = cs.runs_root(harness.lab_file, LAB_ID) / run_id / "run.meta"
    stale.write_text(json.dumps({"schema": 1, **cancelled, "status": "running", "reason": None,
                                 "finished_at": None,
                                 "sent": [{"index": 1, "status": "done"}, {"index": 2, "status": "pending"}],
                                 "restore": [{"index": 0, "command": "terminal length 24", "label": "terminal length",
                                              "status": "pending"}]}))
    fresh = cs.SnippetRunService(harness.service.definitions())
    after = fresh.get_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=run_id)
    assert after["status"] == "interrupted" and after["reason"] == "backend_restarted"
    assert [entry["status"] for entry in after["sent"]] == ["done", "unknown"]
    assert [entry["status"] for entry in after["restore"]] == ["unknown"]


@pytest.mark.parametrize("reset,reason", [(False, "console_unresponsive"), (True, "console_disconnected")])
@pytest.mark.asyncio
async def test_a_console_that_stops_reading_fails_the_run_within_the_bound(harness, monkeypatch, reset, reason):
    from app.services import console_recording

    monkeypatch.setattr(console_recording, "CONSOLE_SEND_TIMEOUT", 0.2)
    await harness.press_return()

    class Stalled:
        def write(self, text):
            pass

        async def drain(self):
            if reset:
                raise ConnectionResetError()
            await asyncio.sleep(30)

        def close(self):
            pass

    harness.session._up_writer = Stalled()
    started = time.monotonic()
    record = await harness.run()
    assert time.monotonic() - started < 5
    assert (record["status"], record["reason"]) == ("failed", reason)
    assert record["sent"] == [{"index": 1, "status": "unknown"}]  # left the relay; the device never took it
    assert harness.service._runs == {} and not harness.session.console_busy
    harness.session._up_writer = None


@pytest.mark.asyncio
async def test_the_run_is_finalized_once_however_cancel_and_disconnect_race(harness, audit_events):
    node = harness.node
    await harness.press_return()
    answer = node.answer

    async def hanging(line, send):
        if line == "show running-config":
            await node.release.wait()
        return await answer(line, send)

    node.answer = hanging
    run_id = harness.start()["id"]
    run = harness.service._runs[run_id]
    assert await until(lambda: "show running-config\r" in "".join(node.received))
    for _ in range(3):
        harness.service.cancel(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=run_id)
    run.task.cancel()
    harness.browser.close()
    await asyncio.gather(run.task, return_exceptions=True)

    assert run.finalized is True and harness.service._runs == {}
    assert not harness.session.console_busy
    assert harness.service.is_active(run_id) is False
    final = harness.service.get_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=run_id)
    assert final["status"] in ("cancelled", "interrupted")
    assert all(entry["status"] != "pending" for entry in final["sent"])
    # Cancellation reached the caller: the task ended cancelled, not failed.
    assert run.task.cancelled()
    assert [event.event for event in audit_events].count("snippet.finish") == 0  # the sync path writes no event
    # Finalizing again changes nothing.
    harness.service._finalize(run, "succeeded", None, None)
    assert harness.service.get_run(lab_file=harness.lab_file, lab_id=LAB_ID, run_id=run_id)["status"] == final["status"]


@pytest.mark.asyncio
@pytest.mark.parametrize("leaves_mode", [False, True])
async def test_the_console_is_revalidated_before_the_next_send_after_a_wait(lab_file, monkeypatch, leaves_mode):
    """Output during a wait neither shortens the wait nor slips past unseen."""
    async_message = "\r\n%SYS-5-CONFIG_I: Configured from console by console on r1\r\n"

    def make_node():
        return FakeIos(lines=CONFIG)

    node = make_node()
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(GAPPED)), node)
    try:
        await harness.press_return()
        answer = node.answer

        async def then_unsolicited(line, send):
            await answer(line, send)
            if line == "terminal length 0":
                await asyncio.sleep(0.3)  # after the step's boundary, during the wait step
                await send(async_message)
                if leaves_mode:
                    node.mode = "user"  # the device leaves enable mode on its own
                await send(node.prompt_text())

        node.answer = then_unsolicited
        started = time.monotonic()
        record = await harness.run()
        # The wait lasted its full second although the console printed meanwhile.
        elapsed = datetime.fromisoformat(record["finished_at"]) - datetime.fromisoformat(record["started_at"])
        assert elapsed.total_seconds() >= 1.0
        if leaves_mode:
            assert record["status"] == "failed" and record["reason"] == "privilege_required"
            assert "Step 3 (show running-config) was not sent" in record["message"]
            assert "show running-config" not in node.commands
            assert record["sent"] == [{"index": 0, "status": "done"}]
            assert record["restore"][0]["status"] == "not_sent"
            assert record["unresolved_settings"] == ["terminal length"]
        else:
            assert record["status"] == "succeeded", record
            assert harness.artifact(record) == EXPECTED_CONFIG
            assert time.monotonic() - started >= 1.3
    finally:
        await teardown(harness)


@pytest.mark.asyncio
async def test_a_prompt_needs_the_whole_settle_window_inside_the_step_timeout(lab_file, monkeypatch):
    """A prompt that arrives too late to be confirmed is a timeout, not a boundary."""
    tight = RUNNING.replace("settle_seconds: 0.1", "settle_seconds: 0.4").replace("step_timeout: 3", "step_timeout: 1")
    node = FakeIos(lines=CONFIG, pause_after={4: 0.75})  # the prompt appears with 0.2 s left
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(tight)), node)
    try:
        await asyncio.sleep(0.45)  # the shipped-style settle window before arming
        await harness.press_return()
        await asyncio.sleep(0.45)
        record = await harness.run()
        assert record["status"] == "failed" and record["reason"] == "prompt_timeout"
        assert "too late to confirm it within 1 seconds" in record["message"]
        assert record["artifacts"] == [] and record["pending_capture"] == "running-config"
    finally:
        await teardown(harness)


@pytest.mark.asyncio
async def test_line_endings_split_across_reads_do_not_add_blank_lines(lab_file, monkeypatch):
    node = FakeIos(lines=CONFIG, split_crlf=True)
    harness = await make_harness(lab_file, monkeypatch, FakeLibrary(definition(RUNNING)), node)
    try:
        await harness.press_return()
        record = await harness.run()
        assert record["status"] == "succeeded", record
        assert harness.artifact(record) == EXPECTED_CONFIG  # no doubled newlines
        assert "\n\n\n" not in harness.artifact(record)
    finally:
        await teardown(harness)


@pytest.mark.asyncio
async def test_one_run_per_physical_console_across_relays(lab_file, monkeypatch):
    """Two relays to the same host:port: a run on one leases the console for all."""
    NodeRuntimeService.reset_registry()
    node = FakeIos()
    recorder = ConsoleRecordingService()
    common = dict(lab_id=LAB_ID, lab_file=lab_file, lab_name="T", node_id=NODE_ID, node_name="r1",
                  target_host="127.0.0.1", target_port=await node.start(), mode="primary", listen_host="127.0.0.1")
    first = await recorder.start_session(username="admin", attachment=NONCE, **common)
    second = await recorder.start_session(username="admin", attachment="f" * 32, **common)
    browsers = []
    for relay in (first, second):
        reader, writer = await telnetlib3.open_connection(host="127.0.0.1", port=relay.listen_port, term="xterm")
        browsers.append(Browser(reader, writer))
        assert await until(lambda: relay.ready)
    seed_runtime(monkeypatch, common["target_port"])
    library = FakeLibrary(definition(RUNNING))
    service = cs.SnippetRunService(library=library)
    lab_data = read_lab(lab_file)
    a = Harness(lab_file, lab_data, node, recorder, first, browsers[0], service)
    b = Harness(lab_file, lab_data, node, recorder, second, browsers[1], service)
    try:
        await browsers[0].read_until("Press RETURN")
        await browsers[1].read_until("Press RETURN")
        await a.press_return()
        # Nobody runs a snippet: both are ordinary consoles.
        assert first.endpoint_busy is False and second.endpoint_busy is False
        assert recorder.endpoint_leased(first) is False

        node.answer = hanging_after(node, "show running-config")
        active = a.start()
        run = service._runs[active["id"]]
        assert await until(lambda: "show running-config\r" in "".join(node.received))
        assert first.endpoint_busy and second.endpoint_busy
        # The other relay cannot start a run on the same console…
        with pytest.raises(cs.SnippetStartError) as refused:
            b.start()
        assert refused.value.reason == "console_busy"
        assert second.acquire_console(object()) is False
        through_b = service.eligible(
            lab_file=lab_file, lab_id=LAB_ID, lab_data=lab_data, node_id=NODE_ID, console="primary",
            username="admin", recorder=recorder, attachment="f" * 32,
        )
        assert through_b["console_attached"] is True and through_b["console_busy"] is True
        # …and its keystrokes do not land inside the macro either.
        sent_before = len(node.received)
        await browsers[1].type("reload\r")
        await asyncio.sleep(0.1)
        assert len(node.received) == sent_before and "reload" not in node.commands

        service.cancel(lab_file=lab_file, lab_id=LAB_ID, run_id=active["id"])
        await asyncio.wait_for(asyncio.shield(run.task), timeout=15)
        assert first.endpoint_busy is False and second.endpoint_busy is False
        # Released: the second relay is an ordinary console again and may run.
        start = browsers[1].mark()
        await browsers[1].type("\r")
        await browsers[1].read_until("\r\nr1# ", start=start)
        await asyncio.sleep(0.16)
        node.answer = node._answer
        assert (await b.run())["status"] == "succeeded"
    finally:
        for browser in browsers:
            browser.close()
        await until(lambda: first._closed and second._closed)
        await recorder.close_all()
        NodeRuntimeService.reset_registry()


def hanging_after(node, command):
    answer = node.answer

    async def hanging(line, send):
        if line == command:
            await node.release.wait()
        return await answer(line, send)

    return hanging


# ---------------------------------------------------------------------------
# Pure helpers and the shipped definitions
# ---------------------------------------------------------------------------


def test_console_text_cleaning_preserves_whitespace_and_lines():
    raw = "interface Gi1\r\n description\t a   b \r\n\x1b[32m ip address 1.1.1.1 255.255.255.0\x1b[0m\r\nend\r\nr1# "
    assert cs.clean_console_text(raw) == "interface Gi1\n description\t a   b \n ip address 1.1.1.1 255.255.255.0\nend\nr1# "
    assert cs.clean_console_text("\x1b]0;title\x07text\x1b[K\rrest\x00\b\x7f") == "text\nrest"
    assert cs.tail_line("a\nb\nr1# ") == "r1# "
    assert cs.tail_line("a\nb\n") == "" and cs.tail_line("") is None


def test_console_text_cleaning_drops_keypad_mode_sequences():
    # A pager switches the keypad mode with ESC= and ESC>.
    assert cs.clean_console_text("\x1b[?1h\x1b=\r\r\nrow\r\n\r\x1b[K\x1b[?1l\x1b>u@h> ") == "\n\nrow\n\nu@h> "


@pytest.mark.parametrize(("raw", "expected"), [
    # A typed line wraps at the screen edge with " \b" or " \r", also inside a word.
    ("set x snm \x08p-community-string v", "set x snmp-community-string v"),
    ("set x " + "y" * 60 + " snm \rp-community-string v", "set x " + "y" * 60 + " snmp-community-string v"),
    ("set x " + "y" * 60 + " a-very-long-name \r bind-password v",
     "set x " + "y" * 60 + " a-very-long-name bind-password v"),
    ("set x " + "y" * 60 + " source  \r10.0.0.1", "set x " + "y" * 60 + " source 10.0.0.1"),
    ("y" * 40 + "> \rz", "y" * 40 + ">z"),
])
def test_console_text_cleaning_joins_wrapped_lines(raw, expected):
    assert cs.clean_console_text(raw) == expected


@pytest.mark.parametrize(("raw", "expected"), [
    ("end \r\nr1# ", "end \nr1# "),
    ("exit\r\n\r\r\nlogin: ", "exit\n\n\nlogin: "),
    ("u@h> show x \r\x1b[Ku@h> ", "u@h> show x \nu@h> "),
    # A short prompt redrawn after a bare CR stays on a line of its own.
    ("u@h:~$ \ru@h:~$ ", "u@h:~$ \nu@h:~$ "),
    ("r1# \rr1# ", "r1# \nr1# "),
    # No screen edge is this close: a prompt drawn after a bare CR keeps its own line.
    ("Press RETURN to get started. \rRouter>", "Press RETURN to get started. \nRouter>"),
    ("Building configuration \rR1#", "Building configuration \nR1#"),
    # A pager erasing its own line, with backspaces or with spaces and CR.
    ("\n --More-- " + "\x08" * 9 + " " * 8 + "\x08" * 9 + "next", "\n --More-- " + " " * 8 + "next"),
    ("\n --More-- \r        \rnext", "\n --More-- \n        \nnext"),
    ("ab \x08 \x08c", "ab  c"),
])
def test_console_text_cleaning_leaves_other_redraws_alone(raw, expected):
    assert cs.clean_console_text(raw) == expected


def test_clipped_console_text_loses_its_first_line():
    assert cs.clean_clipped_text("cret 0 x\r\nr1# ") == "r1# "
    # Cut just before the CR of a wrap: the rest of the word is still the first line.
    assert cs.clean_clipped_text("\rp-community-string v\r\nu@h> ") == "u@h> "
    assert cs.clean_clipped_text(" \rp-community-string v\r\nu@h> ") == "u@h> "
    # Cut shortly before a wrap: what follows it still belongs to the first line.
    assert cs.clean_clipped_text("rd snm \rp-community-string v\r\nu@h> ") == "u@h> "


@pytest.mark.parametrize("wrap", [" \r", " \x08"])
def test_stream_joins_a_wrap_that_two_reads_split(wrap):
    raw = "set x " + "y" * 60 + " snm" + wrap + "p-community-string v\r\nu@h> "
    whole = cs.clean_console_text(raw)
    assert "snmp-community-string" in whole

    async def scenario():
        for first in range(1, len(raw)):
            for second in (first + 1, len(raw)):
                stream = cs._Stream()
                for chunk in (raw[:first], raw[first:second], raw[second:]):
                    stream.feed(chunk)
                assert stream.text == whole, (first, second)

    asyncio.run(scenario())


def test_stream_holds_back_partial_escape_sequences_and_wakes_on_cancel():
    async def scenario():
        stream = cs._Stream()
        stream.feed("abc\x1b")
        assert stream.text == "abc"
        stream.feed("[2Kdef\r\n")
        assert stream.text == "abcdef\n"
        version = stream.version
        assert await stream.wait_change(version, 0.01) is False  # a quiet timeout
        stream.feed("x")
        assert await stream.wait_change(version, 0.5) is True
        waking = asyncio.ensure_future(stream.wait_change(stream.version, 5))
        await asyncio.sleep(0.01)
        stream.wake()
        assert await asyncio.wait_for(waking, 1) is True  # a cancel or close wakes the reader
        stream.mark()
        assert stream.text == "" and stream.version > 0
        await stream.pause(0.01)

    asyncio.run(scenario())


def test_shipped_definitions_follow_the_verified_profile():
    by_id = {item.id: item for item in parse_snippet_stream(
        "\n---\n".join(path.read_text() for path in sorted(BUILTINS.glob("*.yml")))
    )}
    assert set(by_id) == {"ios-running-config", "ios-interface-config"}
    running = by_id["ios-running-config"]
    assert running.console == "primary" and running.images == ("csr1000v*",)
    assert [step.command for step in running.steps] == ["end", "terminal length 0", "show running-config"]
    assert [step.when_mode for step in running.steps] == ["config", None, None]
    assert running.captures == ("running-config",) and running.steps[2].ends_with == "^end$"
    assert [(step.command, step.label) for step in running.restore] == [("terminal length 24", "terminal length")]
    assert set(running.modes) == {"exec", "config", "login"} and len(running.errors) == 1 and running.pager
    interface = by_id["ios-interface-config"]
    assert interface.variables[0].type == "string" and interface.variables[0].default == "GigabitEthernet1"
    assert interface.steps[2].command == "show running-config interface {{interface}}"
    for image in ("csr1000v-universalk9.16.09.01", "CSR1000V"):
        assert running.matches_image(image)
    for image in ("iosv-15.6", "csr8000v", "", None):
        assert not running.matches_image(image)


def test_parser_rejects_a_mode_named_after_the_expected_prompt():
    with pytest.raises(SnippetDefinitionError, match="must not declare 'prompt'"):
        definition(
            "version: 1\nid: x\nname: n\nconsole: primary\nprompt: 'a'\nerrors: ['a']\n"
            "steps: [{command: a}]\nmodes: {prompt: 'b'}\n"
        )
