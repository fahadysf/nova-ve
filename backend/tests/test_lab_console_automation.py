# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Headless console automation (#438): grammar, attachment, approvals, routes.

The console behind the relay is the IOS-XE stand-in the engine tests use
(``tests/test_console_snippets.py``), extended only where headless arming
depends on device behaviour (RETURN past the post-boot banner, ``^C``
discarding a pending line, configuration commands). The real relay and the
real snippet engine sit in between; nothing here reaches a host, a device or
a database.
"""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
import telnetlib3
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.dependencies import get_current_user
from app.routers import labs
from app.routers import lab_console_automation as routes
from app.services import console_snippets as cs
from app.services import lab_console_automation as lca
from app.services.console_recording import ConsoleRecordingService
from app.services.node_runtime_service import NodeRuntimeService
from app.services.snippet_definitions import SnippetRenderError, parse_snippet_definition, render_plan
from app.services.snippet_library import BUILTIN, SnippetLibraryService
from app.services.template_service import TemplateService
from tests.test_console_snippets import (
    EXPECTED_CONFIG,
    LAB_ID,
    NODE_ID,
    PROMPT,
    RUNNING,
    FakeIos,
    FakeLibrary,
    definition,
    seed_runtime,
    until,
)

BUILTINS = Path(__file__).resolve().parents[1] / "snippets"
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

WRITE = """
version: 1
id: ios-interface-address
name: Interface address
console: primary
images: ['csr1000v*']
<PROFILE>
variables:
  interface:
    type: string
    description: Interface name as entered on the device
    default: GigabitEthernet2
  address:
    type: string
    pattern: '^[0-9]{1,3}(\\.[0-9]{1,3}){3}$'
  mask:
    type: string
    pattern: '^[0-9]{1,3}(\\.[0-9]{1,3}){3}$'
steps:
  - command: end
    when_mode: config
  - command: configure terminal
  - command: interface {{interface}}
  - command: ip address {{address}} {{mask}}
  - command: no shutdown
  - command: end
restore:
  - command: terminal length 24
    label: terminal length
""".replace("<PROFILE>", PROFILE.strip("\n"))

# What the device receives, in order, for an approved ``WRITE``.
WRITE_LINES = [
    "configure terminal", "interface GigabitEthernet2", "ip address 10.0.0.1 255.255.255.0", "no shutdown", "end",
    "terminal length 24",
]
READ_LINES = ["terminal length 0", "show running-config", "terminal length 24"]
ALLOWED = ("ios-running-config", "ios-interface-config", "ios-interface-address")
AUDIT = {"lab_path": "/test-lab.json", "lab_name": "Test Lab", "target_type": "node", "target_id": NODE_ID,
         "target_name": "r1", "detail": {}}


def write_definition(body: str = WRITE):
    return parse_snippet_definition(body.lstrip("\n"))


class ShippedLibrary(FakeLibrary):
    """The definition library as the run engine sees it, with every
    definition reported as shipped (``source``), as the packaged ones are."""

    def find(self, snippet_id):
        item = self.definitions.get(snippet_id)
        source = getattr(self, "sources", {}).get(snippet_id, BUILTIN)
        return SimpleNamespace(definition=item, source=source, path=Path(f"{snippet_id}.yml")) if item else None


# ---------------------------------------------------------------------------
# Device stand-in
# ---------------------------------------------------------------------------


class WakeReader:
    """The console's input as the device sees it, with ``^C`` answered.

    IOS-XE discards the pending line on ``^C`` and reprints the prompt; it
    never submits what was typed.
    """

    def __init__(self, reader, writer, ios):
        self.reader = reader
        self.writer = writer
        self.ios = ios
        self.first = True

    async def read(self, size):
        if self.first:
            # FakeIos prints its banner before the first read; from here it answers.
            self.first = False
            self.ios.silent = self.ios.quiet
        while True:
            data = await self.reader.read(size)
            if "\x03" not in data:
                return data
            self.ios.received.append("\x03")
            self.ios.interrupts += 1
            if not self.ios.ignore_interrupt:
                self.ios.typed = ""
                self.ios.column = len(self.ios.prompt_text())
                self.writer.write("\r\n" + self.ios.prompt_text())
                await self.writer.drain()
            data = data.replace("\x03", "")
            if data:
                return data


class HeadlessIos(FakeIos):
    """IOS-XE console: optional text shown on attach (``initial``), the
    post-boot banner (``banner``), an optional line an earlier session left
    half-typed, configuration commands, ``^C``. ``quiet`` is a device that
    never answers anything.

    ``submitted`` holds every completed command line the device received.
    """

    def __init__(self, *, preset="", initial=None, banner=False, quiet=False, ignore_interrupt=False,
                 mode="privileged", **kwargs):
        kwargs.setdefault("silent", not banner)
        super().__init__(**kwargs)
        self.quiet = quiet
        self.mode = mode
        self.preset = preset
        self.initial = initial
        self.ignore_interrupt = ignore_interrupt
        self.interrupts = 0
        self.submitted: list[str] = []
        self.applied: list[str] = []
        self.pause_command: dict[str, float] = {}

    async def shell(self, reader, writer):
        if self.initial:
            writer.write(self.initial)
            await writer.drain()
        self.typed = self.preset
        await super().shell(WakeReader(reader, writer, self), writer)

    def prompt_text(self):
        if self.mode == "config-if":
            return "r1(config-if)# "
        return super().prompt_text()

    async def _answer(self, line, send):
        self.submitted.append(line)
        word = line.split(" ", 1)[0]
        if self.mode == "config" and word == "interface":
            self.mode = "config-if"
            await self.prompt(send)
        elif self.mode in ("config", "config-if") and word in ("ip", "no", "description", "hostname"):
            self.applied.append(line)
            await self.prompt(send)
        elif self.mode == "config-if" and line == "exit":
            self.mode = "config"
            await self.prompt(send)
        elif self.mode == "config-if" and line == "end":
            self.mode = "privileged"
            await self.prompt(send)
        else:
            self.commands.append(line)
            await asyncio.sleep(self.pause_command.get(word, 0))
            await super()._answer(line, send)
            return
        self.commands.append(line)
        self.times.append(time.monotonic())
        await asyncio.sleep(self.pause_command.get(word, 0))


class QuietServer:
    """Accepts TCP connections and never says a word."""

    def __init__(self):
        self.server = None
        self.connections = []

    async def start(self):
        self.server = await asyncio.start_server(
            lambda _reader, writer: self.connections.append(writer), "127.0.0.1", 0,
        )
        return self.server.sockets[0].getsockname()[1]

    async def close(self):
        self.server.close()
        for writer in self.connections:
            writer.close()
        await asyncio.wait_for(self.server.wait_closed(), 3)


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------


def lab_document(revision=3):
    return {
        "schema": 2, "id": LAB_ID, "meta": {"name": "Test Lab", "revision": revision},
        "nodes": {str(NODE_ID): {
            "id": NODE_ID, "name": "r1", "type": "qemu", "template": "csr", "uuid": "node-uuid-1",
            "image": "csr1000v-universalk9.16.09.01", "console": "telnet",
        }},
    }


def allow(patch, *snippet_ids):
    patch.setattr(
        TemplateService, "get_template",
        lambda self, node_type, key: SimpleNamespace(console_snippets=list(snippet_ids), key=key),
    )


def write_lab(name="test-lab.json", revision=3):
    path = get_settings().LABS_DIR / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(lab_document(revision)))
    return path


def make_service(*definitions):
    recorder = ConsoleRecordingService()
    runner = cs.SnippetRunService(library=ShippedLibrary(*definitions))
    return recorder, runner, lca.LabConsoleAutomationService(runner=runner, recorder=recorder)


async def attach_browser(recorder, lab_file, node_port, username="browser"):
    """A browser's relay, attached and ready, on the same node console."""
    session = await recorder.start_session(
        lab_id=LAB_ID, lab_file=lab_file, lab_name="Test Lab", node_id=NODE_ID, node_name="r1",
        target_host="127.0.0.1", target_port=node_port, username=username, mode="primary",
        listen_host="127.0.0.1", attachment="a" * 32,
    )
    _reader, writer = await telnetlib3.open_connection(host="127.0.0.1", port=session.listen_port, term="xterm")
    assert await until(lambda: session.ready)
    return session, writer


async def settled(service, recorder):
    """Every run ended and every relay closed."""
    assert await until(lambda: not service._active and not recorder._sessions, timeout=10), (
        list(service._active), list(recorder._sessions),
    )


class Env:
    def __init__(self, lab_file, node, recorder, runner, service, tmp_path):
        self.lab_file = lab_file
        self.lab_data = lab_document()
        self.node = node
        self.recorder = recorder
        self.runner = runner
        self.service = service
        self.tmp_path = tmp_path

    @property
    def port(self):
        return self.node.server.sockets[0].getsockname()[1]

    def rewrite_lab(self, *, revision=3, **changes):
        """Write the lab again from the fixture document plus ``changes``."""
        self.lab_data = {**lab_document(revision=revision), **changes}
        self.lab_file.write_text(json.dumps(self.lab_data))
        return self.lab_data

    def revision(self, snippet_id="ios-running-config"):
        record = self.runner.definitions().find(snippet_id)
        return record.definition.revision if record is not None else "missing"

    async def attach(self, snippet_id="ios-running-config", *, revision=None, variables=None, **target):
        return await self.service.attach(
            **{"lab_file": self.lab_file, "lab_id": LAB_ID, "lab_data": self.lab_data, "node_id": NODE_ID,
               "console": "primary", "username": "admin", "snippet_id": snippet_id,
               "revision": revision or self.revision(snippet_id), "variables": {} if variables is None else variables,
               **target},
        )

    async def run(self, wait_seconds=15, **kwargs):
        attached = await self.attach(**kwargs)
        record = self.service.start(attached, audit=dict(AUDIT))
        return attached, record, await self.service.wait(
            lab_file=self.lab_file, lab_id=LAB_ID, run_id=record["id"], wait_seconds=wait_seconds
        )


@pytest.fixture()
def console_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LABS_DIR", str(tmp_path / "labs"))
    monkeypatch.setenv("RECORDINGS_DIR", str(tmp_path / "recordings"))
    monkeypatch.setenv("RECORDINGS_ENABLED", "true")
    monkeypatch.setenv("CONSOLE_SNIPPETS_ENABLED", "true")
    # Keep the suite quick; ``test_shipped_bounds`` pins the shipped values.
    monkeypatch.setattr(lca, "INITIAL_WINDOW", 0.6)
    monkeypatch.setattr(lca, "MIN_SETTLE", 0.2)
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@pytest_asyncio.fixture()
async def env(console_env, monkeypatch):
    lab_file = write_lab()
    NodeRuntimeService.reset_registry()
    allow(monkeypatch, *ALLOWED)
    node = HeadlessIos()
    seed_runtime(monkeypatch, await node.start())
    recorder, runner, service = make_service(definition(RUNNING), write_definition())
    yield Env(lab_file, node, recorder, runner, service, console_env)
    service.cancel_all()
    await recorder.close_all()
    await node.close()
    NodeRuntimeService.reset_registry()


# ---------------------------------------------------------------------------
# Grammar
# ---------------------------------------------------------------------------


def test_the_packaged_snippets_are_read_only():
    records = SnippetLibraryService().load().definitions
    assert {record.definition.id for record in records} == {"ios-running-config", "ios-interface-config"}
    for record in records:
        assert record.source == BUILTIN
        assert lca.classify_definition(record.definition) == lca.READ_ONLY, record.definition.id
        assert lca.classify_plan(lca.READ_ONLY, render_plan(record.definition, {}))


def probe_definition(steps, restore):
    def quoted(command):
        return "'" + command.replace("'", "''") + "'"

    restore_block = ("restore:\n" + "".join(f"  - command: {quoted(command)}\n" for command in restore)) if restore else ""
    step_lines = "".join(
        f"  - command: {quoted(command)}\n" + ("    when_mode: config\n" if command == "end" and index == 0 else "")
        for index, command in enumerate(steps)
    )
    body = f"""
version: 1
id: probe
name: Probe
console: primary
{PROFILE}
variables:
  interface:
    type: string
    default: GigabitEthernet2
steps:
{step_lines}{restore_block}"""
    return parse_snippet_definition(body.lstrip("\n"))


@pytest.mark.parametrize(
    "steps,restore,expected",
    [
        (["show running-config", "terminal length 0", "end"], ["terminal length 24"], lca.READ_ONLY),
        (["show running-config interface {{interface}}"], [], lca.READ_ONLY),
        (["end"], ["terminal width 512"], lca.READ_ONLY),
        (["show run | include interface"], [], None),
        (["show run > flash:x"], [], None),
        (["terminal length 0; reload"], [], None),
        (["reload"], [], None),
        (["write memory"], ["terminal length 24"], None),
        (["copy running-config startup-config"], [], None),
        (["ping 10.0.0.1"], [], None),
        (["enable"], [], None),
        (["exit"], [], None),
        (["configure terminal"], [], None),
        (["configure terminal", "end"], [], None),
        (["configure memory"], [], None),
        (["conf t", "interface GigabitEthernet2", "end"], [], lca.CONFIG_WRITE),
        (["end", "configure terminal", "hostname r2", "end"], ["terminal length 24"], lca.CONFIG_WRITE),
        (["configure terminal", "!", "ip route 0.0.0.0 0.0.0.0 10.0.0.254", "exit", "end"], [], None),
        (["configure terminal", "do reload"], [], None),
        (["configure terminal", "do write memory"], [], None),
        (["configure terminal", "reload"], [], None),
        (["configure terminal", "interface Gi1", "end", "interface Gi2"], [], None),
        (["configure terminal", "interface Gi1", "ssh 10.0.0.1"], [], None),
        (["configure terminal", "interface Gi1 | in x"], [], None),
        (["configure terminal", "interface Gi1", "end extra"], [], None),
        (["configure terminal", "interface Gi1", 'description "up"'], [], None),
        (["terminal length 0", "show run", "copy run start"], ["terminal length 24"], None),
        (["show run"], ["write memory"], None),
    ],
)
def test_classification_of_definition_shapes(steps, restore, expected):
    snippet = probe_definition(steps, restore)
    assert lca.classify_definition(snippet) == expected, steps
    plan = render_plan(snippet, {})
    if expected is None:
        assert not lca.classify_plan(lca.READ_ONLY, plan)
        assert not lca.classify_plan(lca.CONFIG_WRITE, plan)
    else:
        assert lca.classify_plan(expected, plan)


def test_classification_holds_for_every_valid_rendering():
    snippet = write_definition()
    assert lca.classify_definition(snippet) == lca.CONFIG_WRITE
    for values in ({"address": "10.0.0.1", "mask": "255.255.255.0"},
                   {"interface": "Gi2", "address": "10.9.9.9", "mask": "255.255.0.0"}):
        assert lca.classify_plan(lca.CONFIG_WRITE, render_plan(snippet, values))
    # A value that is not one plain token never renders at all (#429).
    for bad in ("Gi2; reload", "Gi2 reload", "Gi2|in x", "Gi2>x", "Gi2\nreload", "-Gi2"):
        with pytest.raises(SnippetRenderError):
            render_plan(snippet, {"interface": bad})
    # A negative number renders with its sign and still is one token.
    numbered = parse_snippet_definition(f"""
version: 1
id: numbered
name: Numbered
console: primary
{PROFILE}
variables:
  unit:
    type: integer
    min: -5
    max: 48
steps:
  - command: show interfaces Gi{{{{unit}}}}
""")
    assert lca.classify_definition(numbered) == lca.READ_ONLY
    for unit in (-5, 0, 48):
        plan = render_plan(numbered, {"unit": unit})
        assert plan.steps[0].command == f"show interfaces Gi{unit}"
        assert lca.classify_plan(lca.READ_ONLY, plan)
    with pytest.raises(SnippetRenderError):
        render_plan(numbered, {"unit": -6})


def test_digest_binds_every_command_and_value_and_effects_list_them():
    snippet = write_definition()
    values = {"address": "10.0.0.1", "mask": "255.255.255.0"}
    first = render_plan(snippet, values)
    assert lca.plan_digest(snippet, first) == lca.plan_digest(snippet, render_plan(snippet, values))
    assert lca.plan_digest(snippet, first) != lca.plan_digest(snippet, render_plan(snippet, {"address": "10.0.0.2", "mask": "255.255.255.0"}))
    assert lca.plan_digest(snippet, first).startswith("sha256:")
    effects = lca.plan_effects(first)
    assert effects[1:7] == ["end", *WRITE_LINES[:5]]
    assert effects[7] == "Restores afterwards: terminal length 24."
    assert "nothing is saved to the startup configuration" in effects[8]
    assert lca.plan_effects(render_plan(definition(RUNNING), {}))[-2] == "Restores afterwards: terminal length 24."
    bare = parse_snippet_definition(f"""
version: 1
id: bare
name: Bare
console: primary
{PROFILE}
steps:
  - command: show clock
  - wait: 2
""")
    assert lca.plan_effects(render_plan(bare, {})) == [
        effects[0], "show clock", "Waits 2 seconds.", "Restores nothing afterwards.", effects[8],
    ]


def test_shipped_bounds():
    assert lca.RELAY_LISTEN_HOST == "127.0.0.1" and lca.LOOPBACK_HOSTS == {"127.0.0.1", "::1", "localhost"}
    assert (lca.ATTACH_TIMEOUT, lca.INITIAL_WINDOW, lca.MIN_SETTLE) == (10.0, 2.0, 0.5)
    assert (lca.PROMPT_TIMEOUT, lca.SEND_TIMEOUT, lca.CLOSE_TIMEOUT) == (8.0, 5.0, 5.0)
    assert (lca.MAX_WAIT_SECONDS, lca.DEFAULT_WAIT_SECONDS, lca.INLINE_CAPTURE_BYTES) == (110, 60, 128 * 1024)
    assert (lca.MAX_ACTIVE, lca.MAX_ACTIVE_PER_ACTOR) == (2, 1)
    assert (lca.WAKE_INTERRUPT, lca.WAKE_RETURN, lca.EXPORT_SNIPPET_ID) == ("\x03", "\r", "ios-running-config")
    assert (lca.APPROVAL_TTL_SECONDS, lca.MAX_APPROVALS, lca.LIST_LIMIT) == (600, 200, 50)
    from app.services.console_recording import UPSTREAM_CONNECT_TIMEOUT

    assert UPSTREAM_CONNECT_TIMEOUT == 5.0


# ---------------------------------------------------------------------------
# Attachment and read-only runs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_export_wakes_the_post_boot_console_with_return_and_closes_everything(env, monkeypatch):
    node = HeadlessIos(banner=True)  # prints "Press RETURN to get started!" on attach
    seed_runtime(monkeypatch, await node.start())
    listened = []
    original = env.recorder.start_session

    async def spy(**kwargs):
        session = await original(**kwargs)
        listened.append((kwargs["listen_host"], session._server.sockets[0].getsockname(), kwargs["headless"]))
        return session

    monkeypatch.setattr(env.recorder, "start_session", spy)
    attached, record, result = await env.run()
    assert listened == [("127.0.0.1", ("127.0.0.1", listened[0][1][1]), True)]
    # RETURN past the banner, then exactly the snippet's commands.
    assert "".join(node.received[:1]) == "\r" and node.submitted == ["", *READ_LINES]
    assert attached.wake == "\r" and result["outcome"] == "success" and record["headless"] is True
    assert result["captures"] == [{"name": "running-config", "text": EXPECTED_CONFIG, "truncated": False,
                                   "size": len(EXPECTED_CONFIG.encode())}]
    assert result["run"]["status"] == "succeeded" and "attachment" not in json.dumps(result)
    assert attached.closed is True and env.service.active_count() == 0
    await settled(env.service, env.recorder)
    stored = env.runner.get_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=record["id"])
    assert stored["headless"] is True and stored["artifacts"][0]["name"] == "running-config"
    assert env.runner.artifact_path(lab_file=env.lab_file, lab_id=LAB_ID, run_id=record["id"], name="running-config").read_text() == EXPECTED_CONFIG
    await node.close()


@pytest.mark.asyncio
async def test_ctrl_c_discards_a_half_typed_line_instead_of_submitting_it(env):
    env.node.preset = "reload"
    attached, _record, result = await env.run()
    assert "".join(env.node.received[:1]) == "\x03" and env.node.interrupts == 1
    assert "reload" not in env.node.submitted and env.node.submitted == READ_LINES
    assert attached.wake == "\x03" and result["outcome"] == "success"
    await settled(env.service, env.recorder)


@pytest.mark.asyncio
async def test_a_console_already_at_a_prompt_is_not_woken(env):
    env.node.initial = "\r\n" + PROMPT
    attached, _record, result = await env.run()
    assert attached.wake is None
    assert "".join(env.node.received) == "".join(line + "\r" for line in READ_LINES)
    assert result["outcome"] == "success"
    await settled(env.service, env.recorder)


@pytest.mark.asyncio
async def test_login_user_and_paging_consoles_are_refused_without_a_command(env, monkeypatch):
    for mode, initial, reason, wakes in (
        ("login", None, "login_required", ["\x03"]),
        ("user", None, "privilege_required", ["\x03"]),
        ("login", "\r\nUsername: ", "login_required", []),
        ("user", "\r\nr1> ", "privilege_required", []),
        ("privileged", "\r\n--More-- ", "unexpected_paging", []),
    ):
        node = HeadlessIos(mode=mode, initial=initial)
        seed_runtime(monkeypatch, await node.start())
        with pytest.raises(lca.HeadlessRefusal) as refused:
            await env.attach()
        assert (refused.value.reason, refused.value.code) == (reason, 409), (mode, initial)
        assert node.received == wakes and node.submitted == [], (mode, initial)
        assert not env.recorder._sessions and not env.runner._runs
        await node.close()


@pytest.mark.asyncio
async def test_a_console_that_does_not_answer_the_wake_fails_closed(env, monkeypatch):
    monkeypatch.setattr(lca, "PROMPT_TIMEOUT", 0.6)
    node = HeadlessIos(ignore_interrupt=True, quiet=True)
    seed_runtime(monkeypatch, await node.start())
    started = time.monotonic()
    with pytest.raises(lca.HeadlessRefusal) as refused:
        await env.attach()
    assert refused.value.reason == "console_not_idle" and refused.value.code == 409
    assert time.monotonic() - started < 5
    assert node.received == ["\x03"] and node.interrupts == 1 and node.submitted == []
    assert not env.runner._runs and not env.recorder._sessions and env.service.active_count() == 0
    await node.close()


@pytest.mark.asyncio
async def test_refusals_before_any_console_contact(env):
    port = env.port

    def unsupported(patch):
        reload = parse_snippet_definition(f"""
version: 1
id: reload-now
name: Reload
console: primary
{PROFILE}
steps:
  - command: reload
""")
        env.runner._library.definitions["reload-now"] = reload
        allow(patch, "ios-running-config", "reload-now")

    def foreign_host(patch):
        patch.setattr(NodeRuntimeService, "console_info", lambda self, data, node_id, host="127.0.0.1", mode="primary": {
            "host": "10.0.0.9", "port": port, "console": "telnet", "name": "r1", "mode": "primary",
            "lab_id": LAB_ID, "node_id": NODE_ID, "url": "",
        })

    def second_console(patch):
        pass

    cases = [
        ("node_stopped", 400, lambda patch: patch.setattr(NodeRuntimeService, "_is_runtime_alive", lambda self, runtime: False), {}),
        ("node_not_local", 422, lambda patch: patch.setattr(
            NodeRuntimeService, "remote_placement", lambda self, lab_id, node_id: {"host_id": "h2"}), {}),
        ("console_not_telnet", 422, lambda patch: seed_runtime(patch, port, console="vnc"), {}),
        ("console_not_local", 422, foreign_host, {}),
        ("feature_disabled", 409, lambda patch: (patch.setenv("CONSOLE_SNIPPETS_ENABLED", "false"), get_settings.cache_clear()), {}),
        ("snippet_ineligible", 404, lambda patch: allow(patch, "ios-interface-config"), {}),
        ("snippet_unsupported", 422, unsupported, {"snippet_id": "reload-now"}),
        ("console_unavailable", 422, second_console, {"console": "second"}),
        ("node_missing", 404, lambda patch: None, {"node_id": 99}),
    ]
    for reason, code, mutate, overrides in cases:
        with pytest.MonkeyPatch.context() as patch:
            mutate(patch)
            with pytest.raises(lca.HeadlessRefusal) as refused:
                await env.attach(**overrides)
            assert (refused.value.reason, refused.value.code) == (reason, code), reason
        get_settings.cache_clear()
        with pytest.MonkeyPatch.context() as restore:
            seed_runtime(restore, port)  # a case may have rewritten the runtime record
    assert env.node.received == [] and env.node.submitted == []
    assert not env.recorder._sessions and not env.runner._runs and env.service.active_count() == 0


@pytest.mark.asyncio
async def test_snippet_level_refusals_send_nothing(env):
    for overrides, reason, code in (
        ({"revision": "0" * 16}, "stale_revision", 409),
        ({"variables": {"nope": 1}}, "invalid_variables", 400),
        ({"snippet_id": "ios-interface-address"}, "approval_required", 403),
        ({"snippet_id": "nope"}, "snippet_ineligible", 404),
        ({"snippet_id": "ios-interface-address", "kinds": (lca.READ_ONLY,)}, "approval_required", 403),
        ({"kinds": (lca.CONFIG_WRITE,)}, "not_a_config_write", 422),
        ({"builtin_only": True, "snippet_id": "ios-interface-config"}, "export_unavailable", 404),
    ):
        with pytest.raises(cs.SnippetStartError) as refused:
            await env.attach(**overrides)
        assert (refused.value.reason, refused.value.code) == (reason, code), overrides
    assert env.node.received == [] and not env.recorder._sessions and not env.runner._runs


@pytest.mark.asyncio
async def test_a_browser_console_on_the_same_console_refuses_headless(env):
    browser, writer = await attach_browser(env.recorder, env.lab_file, env.port)
    try:
        with pytest.raises(lca.HeadlessRefusal) as refused:
            await env.attach()
        assert refused.value.reason == "console_busy"
        assert set(env.recorder._sessions) == {browser.session_id}
        assert env.node.received == []
    finally:
        writer.close()
        await until(lambda: browser._closed)


@pytest.mark.asyncio
async def test_concurrency_caps(env):
    env.service._check_active("alice")
    first = lca._Active(username="alice", attached=SimpleNamespace(session=SimpleNamespace(session_id="a")))
    env.service._active["a"] = first
    with pytest.raises(lca.HeadlessRefusal) as refused:
        env.service._check_active("alice")
    assert refused.value.reason == "console_busy" and "already have a headless" in refused.value.message
    env.service._check_active("bob")
    env.service._active["b"] = lca._Active(username="bob", attached=SimpleNamespace(session=SimpleNamespace(session_id="b")))
    with pytest.raises(lca.HeadlessRefusal) as refused:
        env.service._check_active("carol")
    assert refused.value.reason == "console_busy" and "Too many headless console operations" in refused.value.message
    assert env.service.active_count() == 2 and env.service.active_count("bob") == 1


@pytest.mark.asyncio
async def test_wait_returns_pending_then_the_outcome_and_closes_the_relay(env):
    env.node.pause_inside[2] = 1.2
    attached, record, pending = await env.run(wait_seconds=0)
    assert pending["outcome"] == "pending" and pending["run"]["id"] == record["id"] and pending["captures"] == []
    # While the run owns the console, no browser lookup resolves to its relay.
    assert env.recorder.find_attached(env.lab_file, LAB_ID, NODE_ID, "primary", "admin") is None
    assert env.recorder.endpoint_attached("127.0.0.1", env.port) is attached.session
    assert env.service.active_count("admin") == 1 and attached.closed is False
    final = await env.service.wait(lab_file=env.lab_file, lab_id=LAB_ID, run_id=record["id"], wait_seconds=15)
    assert final["outcome"] == "success" and final["captures"][0]["text"] == EXPECTED_CONFIG
    await settled(env.service, env.recorder)
    assert attached.closed is True and env.recorder.endpoint_attached("127.0.0.1", env.port) is None


@pytest.mark.asyncio
async def test_device_errors_are_reported_and_captures_are_capped(env, monkeypatch):
    broken = parse_snippet_definition(f"""
version: 1
id: broken
name: Broken
console: primary
{PROFILE}
steps:
  - command: show nonexistent
""")
    env.runner._library.definitions["broken"] = broken
    allow(monkeypatch, *ALLOWED, "broken")
    _attached, record, result = await env.run(snippet_id="broken", revision=broken.revision)
    assert result["outcome"] == "fail" and result["run"]["status"] == "failed"
    assert result["run"]["reason"] == "command_error" and result["captures"] == [] and record["headless"] is True
    await settled(env.service, env.recorder)
    monkeypatch.setattr(lca, "INLINE_CAPTURE_BYTES", 64)
    _attached, _record, result = await env.run()
    assert result["outcome"] == "success"
    assert result["captures"][0]["text"] == EXPECTED_CONFIG[:64]
    assert result["captures"][0]["truncated"] is True and result["captures"][0]["size"] == len(EXPECTED_CONFIG.encode())
    await settled(env.service, env.recorder)


# ---------------------------------------------------------------------------
# Relay helper changes (console_recording)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_headless_relay_is_never_returned_to_a_browser_lookup(console_env):
    lab_file = console_env / "x.json"
    recorder = ConsoleRecordingService()
    node = HeadlessIos()
    port = await node.start()
    session = await recorder.start_session(
        lab_id=LAB_ID, lab_file=lab_file, lab_name="x", node_id=NODE_ID, node_name="n", target_host="127.0.0.1",
        target_port=port, username="u", listen_host="127.0.0.1", attachment="b" * 32, headless=True,
    )
    _reader, writer = await telnetlib3.open_connection(host="127.0.0.1", port=session.listen_port, term="xterm")
    try:
        assert await until(lambda: session.ready)
        assert recorder.find_attached(lab_file, LAB_ID, NODE_ID, "primary", "u") is None
        assert recorder.find_attached(lab_file, LAB_ID, NODE_ID, "primary", "u", "b" * 32) is None
        assert recorder.endpoint_attached("127.0.0.1", port) is session
        assert recorder.endpoint_attached("127.0.0.1", port, exclude=session) is None
        assert recorder.endpoint_attached("127.0.0.1", port + 1) is None
    finally:
        writer.close()
        await until(lambda: session._closed)
        await recorder.close_all()
        await node.close()
    assert recorder.endpoint_attached("127.0.0.1", port) is None


@pytest.mark.asyncio
async def test_a_browser_relay_is_still_found_with_or_without_its_nonce(console_env):
    lab_file = console_env / "x.json"
    recorder = ConsoleRecordingService()
    node = HeadlessIos()
    port = await node.start()
    browser = await recorder.start_session(
        lab_id=LAB_ID, lab_file=lab_file, lab_name="x", node_id=NODE_ID, node_name="n", target_host="127.0.0.1",
        target_port=port, username="v", listen_host="127.0.0.1", attachment="c" * 32,
    )
    _reader, writer = await telnetlib3.open_connection(host="127.0.0.1", port=browser.listen_port, term="xterm")
    try:
        assert await until(lambda: browser.ready)
        assert browser.headless is False
        assert recorder.find_attached(lab_file, LAB_ID, NODE_ID, "primary", "v") is browser
        assert recorder.find_attached(lab_file, LAB_ID, NODE_ID, "primary", "v", "c" * 32) is browser
        assert recorder.endpoint_attached("127.0.0.1", port) is browser
    finally:
        writer.close()
        await recorder.close_all()
        await node.close()


@pytest.mark.asyncio
async def test_upstream_connect_is_bounded_and_a_refused_console_closes_the_relay(console_env, monkeypatch):
    from app.services import console_recording as cr

    seen = []
    real_open = telnetlib3.open_connection

    async def spying_open_connection(*args, **kwargs):
        if kwargs.get("connect_timeout") is not None:
            seen.append(kwargs["connect_timeout"])
        return await real_open(*args, **kwargs)

    monkeypatch.setattr(cr.telnetlib3, "open_connection", spying_open_connection)
    quiet = QuietServer()
    port = await quiet.start()
    recorder = ConsoleRecordingService()
    lab_file = console_env / "x.json"
    session = await recorder.start_session(
        lab_id=LAB_ID, lab_file=lab_file, lab_name="x", node_id=NODE_ID, node_name="n", target_host="127.0.0.1",
        target_port=port, username="u", listen_host="127.0.0.1",
    )
    _reader, writer = await telnetlib3.open_connection(host="127.0.0.1", port=session.listen_port, term="xterm")
    try:
        # A console that accepts but never negotiates: the relay is ready once
        # telnetlib3's own bounded negotiation wait passes, never hanging.
        assert await until(lambda: session.ready, timeout=10)
        assert seen == [cr.UPSTREAM_CONNECT_TIMEOUT]
    finally:
        writer.close()
        await recorder.close_all()
        await quiet.close()
    # A console port that refuses the connection reports it and closes.
    closed = await recorder.start_session(
        lab_id=LAB_ID, lab_file=lab_file, lab_name="x", node_id=NODE_ID, node_name="n", target_host="127.0.0.1",
        target_port=port, username="u", listen_host="127.0.0.1",
    )
    reader, writer = await telnetlib3.open_connection(host="127.0.0.1", port=closed.listen_port, term="xterm")
    try:
        assert "Console is not reachable" in await asyncio.wait_for(reader.read(4096), 10)
        assert await until(lambda: closed._closed)
        assert recorder.session_by_id(closed.session_id) is None
    finally:
        writer.close()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

BASE = "/api/labs/test-lab.json"
HEADLESS = f"{BASE}/nodes/{NODE_ID}/console/headless"
DECISIONS = "/api/labs/_/console-approvals"
CREDENTIAL = SimpleNamespace(credential_id="nova_test1", name="ci")
OTHER_CREDENTIAL = SimpleNamespace(credential_id="nova_test2", name="other")


def make_app(monkeypatch, service, *, username="admin", role="admin", folder="/", html5=True, token=None,
             authenticated=True):
    """A private app: the headless router, then a stand-in for the labs
    catch-all, which answers 200 to anything that reaches it."""
    application = FastAPI()
    application.include_router(routes.router)
    application.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)

    @application.api_route("/api/labs/{lab_path:path}", methods=["GET", "POST"])
    async def catch_all(lab_path: str):
        return {"catch_all": lab_path}

    if token is not None:
        @application.middleware("http")
        async def stamp(request, call_next):
            request.state.api_token = token
            return await call_next(request)

    user = SimpleNamespace(username=username, role=role, folder=folder, html5=html5)

    def current_user():
        if not authenticated:
            raise HTTPException(status_code=401, detail={"code": 401, "status": "unauthorized", "message": "Sign in."})
        return user

    application.dependency_overrides[get_current_user] = current_user
    monkeypatch.setattr(routes, "get_console_automation", lambda: service)
    return application


def client(application):
    return AsyncClient(transport=ASGITransport(app=application), base_url="http://testserver")


EVERY_ROUTE = [
    ("GET", HEADLESS, None),
    ("POST", f"{HEADLESS}/export", {}),
    ("POST", f"{HEADLESS}/snippets/ios-running-config/runs", {"revision": "x"}),
    ("POST", f"{HEADLESS}/config/approvals", {"snippet_id": "ios-interface-address", "revision": "x"}),
    ("GET", f"{HEADLESS}/config/approvals/" + "a" * 24, None),
    ("POST", f"{HEADLESS}/config", {"approval_id": "a" * 24}),
    ("GET", DECISIONS, None),
    ("POST", f"{DECISIONS}/{'a' * 24}/decision", {"approve": True}),
]


@pytest.mark.asyncio
async def test_every_route_precedes_the_catch_all_and_needs_authentication(env, monkeypatch):
    application = make_app(monkeypatch, env.service, authenticated=False)
    async with client(application) as http:
        responses = [await http.request(method, path, json=body) for method, path, body in EVERY_ROUTE]
    assert [response.status_code for response in responses] == [401] * len(EVERY_ROUTE), [r.text for r in responses]
    assert not any("catch_all" in response.text for response in responses)
    assert env.node.received == [] and not env.recorder._sessions


@pytest.mark.asyncio
async def test_capability_reports_no_endpoint(env, monkeypatch):
    async with client(make_app(monkeypatch, env.service)) as http:
        response = await http.get(HEADLESS)
        assert response.status_code == 200 and response.json()["message"] == "OK"
        data = response.json()["data"]

        def keys(value):
            yield from (set(value) if isinstance(value, dict) else set())
            for item in (value.values() if isinstance(value, dict) else value if isinstance(value, list) else []):
                yield from keys(item)

        assert not set(keys(data)) & {"host", "port", "url", "console_session", "attachment", "session_id"}
        assert "127.0.0.1" not in json.dumps(data) and str(env.port) not in json.dumps(data)
        assert data["supported"] is True and data["reason"] is None and data["busy"] is False
        assert data["console_type"] == "telnet" and data["config_snippets"] == ["ios-interface-address"]
        assert [item["id"] for item in data["snippets"]] == ["ios-running-config"]
        assert data["snippets"][0]["headless"] == "read_only" and data["snippets"][0]["revision"]
        browser, writer = await attach_browser(env.recorder, env.lab_file, env.port)
        try:
            assert (await http.get(HEADLESS)).json()["data"]["busy"] is True
        finally:
            writer.close()
            await until(lambda: browser._closed)
        stopped = (await http.get(f"{BASE}/nodes/99/console/headless")).json()
    assert stopped == {"code": 404, "status": "fail", "message": "Node does not exist."}
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CONSOLE_SNIPPETS_ENABLED", "false")
        get_settings.cache_clear()
        async with client(make_app(monkeypatch, env.service)) as http:
            disabled = await http.get(HEADLESS)
    get_settings.cache_clear()
    NodeRuntimeService.reset_registry()
    async with client(make_app(monkeypatch, env.service)) as http:
        gone = await http.get(HEADLESS)
    assert disabled.json() == {
        "code": 200, "status": "success", "message": "Headless console runs are unavailable.",
        "data": {"enabled": False, "supported": False, "reason": "feature_disabled", "running": False,
                 "console_type": None, "snippets": [], "config_snippets": [], "busy": False},
    }
    assert gone.json()["data"]["reason"] == "node_stopped"


@pytest.mark.asyncio
async def test_export_route_returns_the_capture_inline(env, monkeypatch):
    async with client(make_app(monkeypatch, env.service)) as http:
        response = await http.post(f"{HEADLESS}/export", json={})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["code"] == 200 and body["status"] == "success"
        assert body["message"] == "Running configuration exported."
        assert body["data"]["outcome"] == "success" and body["data"]["run"]["headless"] is True
        assert body["data"]["captures"] == [{"name": "running-config", "text": EXPECTED_CONFIG, "truncated": False,
                                             "size": len(EXPECTED_CONFIG.encode())}]
        assert "attachment" not in json.dumps(body)
        run_id = body["data"]["run"]["id"]
        # The record is the one the existing runs API serves.
        assert env.runner.get_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=run_id)["id"] == run_id
        missing = await http.post("/api/labs/nowhere.json/nodes/3/console/headless/export", json={})
        node_missing = await http.post(f"{BASE}/nodes/99/console/headless/export", json={})
    assert missing.json() == {"code": 404, "status": "fail", "message": "Lab does not exist (60038)."}
    assert node_missing.json() == {"code": 404, "status": "fail", "message": "Node does not exist."}
    assert env.node.submitted == READ_LINES
    await settled(env.service, env.recorder)


@pytest.mark.asyncio
async def test_snippet_route_runs_read_only_snippets_and_refuses_writes(env, monkeypatch):
    revision = env.revision()
    async with client(make_app(monkeypatch, env.service)) as http:
        started = await http.post(f"{HEADLESS}/snippets/ios-running-config/runs",
                                  json={"revision": revision, "variables": {}, "wait_seconds": 0})
        assert started.status_code == 200 and started.json()["message"] == "The headless snippet run is still running."
        run_id = started.json()["data"]["run"]["id"]
        assert started.json()["data"]["outcome"] == "pending"
        finished = await env.service.wait(lab_file=env.lab_file, lab_id=LAB_ID, run_id=run_id, wait_seconds=15)
        assert finished["outcome"] == "success"
        final = (await http.post(f"{HEADLESS}/snippets/ios-running-config/runs",
                                 json={"revision": revision, "wait_seconds": 15})).json()
        assert final["data"]["outcome"] == "success" and final["message"] == "Headless snippet run finished."
        assert final["data"]["run"]["id"] != run_id and final["data"]["captures"][0]["text"] == EXPECTED_CONFIG
        write = await http.post(f"{HEADLESS}/snippets/ios-interface-address/runs",
                                json={"revision": env.revision("ios-interface-address")})
        assert write.status_code == 403 and write.json()["reason"] == "approval_required"
        assert "console/headless/config/approvals" in write.json()["message"]
        failed = (await http.post(f"{HEADLESS}/snippets/ios-running-config/runs", json={"revision": revision, "wait_seconds": 0}))
        assert failed.json()["data"]["run"]["headless"] is True
    await settled(env.service, env.recorder)
    assert env.node.applied == [] and env.node.submitted[-3:] == READ_LINES


@pytest.mark.asyncio
async def test_bodies_cannot_carry_commands_hosts_ports_or_unknown_fields(env, monkeypatch):
    revision = env.revision()
    async with client(make_app(monkeypatch, env.service)) as http:
        bodies = [
            ("POST", f"{HEADLESS}/snippets/ios-running-config/runs", {"revision": revision, "command": "reload"}),
            ("POST", f"{HEADLESS}/snippets/ios-running-config/runs", {"revision": revision, "commands": ["reload"]}),
            ("POST", f"{HEADLESS}/snippets/ios-running-config/runs", {"revision": revision, "host": "10.0.0.5"}),
            ("POST", f"{HEADLESS}/snippets/ios-running-config/runs", {"revision": revision, "port": 23}),
            ("POST", f"{HEADLESS}/snippets/ios-running-config/runs", {"revision": revision, "console_session": "ffffffff"}),
            ("POST", f"{HEADLESS}/snippets/ios-running-config/runs", {"revision": revision, "attachment": "a" * 32}),
            ("POST", f"{HEADLESS}/snippets/ios-running-config/runs", {"revision": revision, "variables": {"interface": "Gi1; reload"}}),
            ("POST", f"{HEADLESS}/snippets/ios-running-config/runs", {"revision": revision, "console": "aux"}),
            ("POST", f"{HEADLESS}/export", {"target": "10.0.0.5"}),
            ("POST", f"{HEADLESS}/export", {"command": "show run"}),
            ("POST", f"{HEADLESS}/export", {"wait_seconds": 111}),
            ("POST", f"{HEADLESS}/export", {"wait_seconds": -1}),
            ("POST", f"{HEADLESS}/config", {"approval_id": "a" * 24, "commands": ["reload"]}),
            ("POST", f"{HEADLESS}/config", {"approval_id": "a" * 24, "variables": {"interface": "Gi9"}}),
            ("POST", f"{HEADLESS}/config", {"approval_id": "short"}),
            ("POST", f"{HEADLESS}/config", {"approval_id": "a" * 24, "wait_seconds": "110"}),
            ("POST", f"{HEADLESS}/config/approvals", {"snippet_id": "ios-interface-address", "revision": "x", "command": "reload"}),
            ("POST", f"{HEADLESS}/config/approvals", {"snippet_id": "ios-interface-address", "revision": "x", "host": "10.0.0.5"}),
            ("POST", f"{DECISIONS}/{'a' * 24}/decision", {"approve": "yes"}),
            ("POST", f"{DECISIONS}/{'a' * 24}/decision", {"approve": True, "approved": True}),
            ("POST", f"{DECISIONS}/{'a' * 24}/decision", {"note": "x" * 501}),
        ]
        for method, path, body in bodies:
            response = await http.request(method, path, json=body)
            invalid_variables = path.endswith("/runs") and "variables" in body
            assert response.status_code == (400 if invalid_variables else 422), (path, body, response.text)
            if invalid_variables:
                assert response.json()["reason"] == "invalid_variables"
    assert env.node.received == [] and not env.recorder._sessions and not env.service._approvals


@pytest.mark.asyncio
async def test_lab_scope_and_html5_entitlement_apply_to_every_lab_route(env, monkeypatch):
    lab_routes = EVERY_ROUTE[:6]
    application = make_app(monkeypatch, env.service, username="outsider", role="user", folder="/users/outsider")
    async with client(application) as http:
        responses = [await http.request(method, path, json=body) for method, path, body in lab_routes]
    assert [response.status_code for response in responses] == [403] * len(lab_routes), [r.text for r in responses]
    application = make_app(monkeypatch, env.service, html5=False, token=CREDENTIAL)
    async with client(application) as http:
        denied = [await http.request(method, path, json=body) for method, path, body in lab_routes]
    assert [response.json()["reason"] for response in denied] == ["html5_disabled"] * len(lab_routes)
    # The signed-in screen is not a lab route: the entitlement does not apply.
    async with client(make_app(monkeypatch, env.service, html5=False)) as http:
        assert (await http.get(DECISIONS)).status_code == 200
    assert env.node.received == [] and not env.recorder._sessions


@pytest.mark.asyncio
async def test_route_refusals_carry_a_reason_and_send_nothing(env, monkeypatch):
    revision = env.revision()
    async with client(make_app(monkeypatch, env.service)) as http:
        cases = [
            ("POST", f"{HEADLESS}/snippets/ios-running-config/runs", {"revision": "0" * 16}, 409, "stale_revision"),
            ("POST", f"{HEADLESS}/snippets/ios-running-config/runs", {"revision": revision, "variables": {"nope": 1}}, 400, "invalid_variables"),
            ("POST", f"{HEADLESS}/snippets/ios-interface-address/runs", {"revision": env.revision("ios-interface-address")}, 403, "approval_required"),
            ("POST", f"{HEADLESS}/snippets/missing/runs", {"revision": revision}, 404, "snippet_ineligible"),
            ("GET", f"{HEADLESS}/config/approvals/" + "a" * 24, None, 404, "approval_unknown"),
            ("POST", f"{HEADLESS}/config", {"approval_id": "a" * 24}, 403, "credential_required"),
            ("GET", f"{HEADLESS}/config/approvals/short", None, 404, "approval_unknown"),
            ("POST", f"{HEADLESS}/config/approvals", {"snippet_id": "ios-interface-address", "revision": "x"}, 403, "credential_required"),
            ("POST", f"{DECISIONS}/{'a' * 24}/decision", {"approve": True}, 404, "approval_unknown"),
        ]
        for method, path, body, code, reason in cases:
            response = await http.request(method, path, json=body)
            assert response.status_code == code, (path, response.text)
            failure = response.json()
            assert (failure["code"], failure["status"], failure["reason"]) == (code, "fail", reason), failure
            assert failure["message"]
        invalid = await http.post(f"{HEADLESS}/snippets/ios-running-config/runs", json={"revision": revision, "variables": {"nope": 1}})
    assert invalid.json()["data"] == {"field": "nope",
                                      "fields": {"nope": "This variable is not declared by the snippet."}}
    assert env.node.received == [] and not env.recorder._sessions


# ---------------------------------------------------------------------------
# Configuration approvals
# ---------------------------------------------------------------------------


def approval_body(env, **overrides):
    return {"snippet_id": "ios-interface-address", "revision": env.revision("ios-interface-address"),
            "variables": {"address": "10.0.0.1", "mask": "255.255.255.0"}, **overrides}


async def request(http, env, **overrides):
    response = await http.post(f"{HEADLESS}/config/approvals", json=approval_body(env, **overrides))
    assert response.status_code == 201, response.text
    return response.json()["data"]


@pytest.mark.asyncio
async def test_a_configuration_write_runs_only_under_a_reviewed_approval(env, monkeypatch, audit_events):
    token = client(make_app(monkeypatch, env.service, token=CREDENTIAL))
    async with token as ci, client(make_app(monkeypatch, env.service)) as person:
        # A session cannot request; a token cannot decide or list.
        session_request = await person.post(f"{HEADLESS}/config/approvals", json=approval_body(env))
        assert session_request.status_code == 403 and session_request.json()["reason"] == "credential_required"
        session_apply = await person.post(f"{HEADLESS}/config", json={"approval_id": "a" * 24})
        assert session_apply.json()["reason"] == "credential_required"
        requested = await ci.post(f"{HEADLESS}/config/approvals", json=approval_body(env))
        assert requested.status_code == 201
        assert requested.json()["message"].startswith("Approval requested. A signed-in user of this account must approve")
        approval = requested.json()["data"]
        assert approval["operation"] == "console_config" and approval["state"] == "pending"
        assert approval["actor"] == "admin" and approval["credential_id"] == "nova_test1" and approval["credential_name"] == "ci"
        assert approval["lab"] == "/test-lab.json" and approval["lab_id"] == LAB_ID and approval["lab_name"] == "Test Lab"
        assert approval["revision"] == 3 and approval["console"] == "primary"
        assert approval["node"] == {"id": NODE_ID, "name": "r1", "type": "qemu", "template": "csr",
                                    "image": "csr1000v-universalk9.16.09.01"}
        assert approval["snippet"] == {"id": "ios-interface-address", "name": "Interface address",
                                       "revision": env.revision("ios-interface-address")}
        assert approval["variables"] == {"interface": "GigabitEthernet2", "address": "10.0.0.1", "mask": "255.255.255.0"}
        assert approval["effects"][1:7] == ["end", *WRITE_LINES[:5]]
        assert approval["effects"][7:] == ["Restores afterwards: terminal length 24.",
                                           "Changes only the running configuration; nothing is saved to the startup configuration."]
        assert approval["plan_digest"].startswith("sha256:") and approval["decision"] is None
        assert approval["expires_at"] > approval["created_at"] and approval["outcome"] is None
        assert env.node.received == [] and not env.recorder._sessions  # nothing attached
        approval_id = approval["id"]
        pending = await ci.post(f"{HEADLESS}/config", json={"approval_id": approval_id})
        assert pending.status_code == 409 and pending.json()["reason"] == "approval_pending"
        refused = await ci.post(f"{DECISIONS}/{approval_id}/decision", json={"approve": True})
        assert refused.status_code == 403 and refused.json()["reason"] == "session_required"
        assert (await ci.get(DECISIONS)).json()["reason"] == "session_required"
        # Only the account's signed-in user sees and decides it.
        queue = (await person.get(DECISIONS)).json()["data"]["approvals"]
        assert [item["id"] for item in queue] == [approval_id] and queue[0]["state"] == "pending"
        read = (await person.get(f"{HEADLESS}/config/approvals/{approval_id}")).json()
        assert read["message"] == "Approval fetched." and read["data"]["state"] == "pending"
        own = (await ci.get(f"{HEADLESS}/config/approvals/{approval_id}")).json()["data"]
        assert own["id"] == approval_id
        decided = await person.post(f"{DECISIONS}/{approval_id}/decision", json={"approve": True, "note": "  ok  "})
        assert decided.status_code == 200 and decided.json()["message"].startswith("Approved.")
        approved = decided.json()["data"]
        assert approved["state"] == "approved" and approved["decision"]["note"] == "ok"
        assert approved["decision"]["by"] == "admin" and approved["decision"]["approve"] is True
        again = await person.post(f"{DECISIONS}/{approval_id}/decision", json={"approve": True})
        assert again.status_code == 409 and again.json()["reason"] == "approval_not_pending"
        assert env.node.received == []  # approving alone writes nothing
        applied = await ci.post(f"{HEADLESS}/config", json={"approval_id": approval_id})
        assert applied.status_code == 200, applied.text
        body = applied.json()
        assert body["approval_id"] == approval_id and body["replayed"] is False
        assert body["message"] == "Approved configuration write applied.", body
        assert body["data"]["outcome"] == "success" and body["data"]["run"]["headless"] is True
        assert body["data"]["run"]["snippet_id"] == "ios-interface-address" and body["data"]["captures"] == []
        wake_count = env.node.interrupts
        assert wake_count <= 1
        assert env.node.submitted == WRITE_LINES and env.node.applied == ["ip address 10.0.0.1 255.255.255.0", "no shutdown"]
        replay = await ci.post(f"{HEADLESS}/config", json={"approval_id": approval_id})
        assert replay.status_code == 200 and replay.json()["replayed"] is True
        assert replay.json()["message"] == "The approved configuration write replayed."
        assert replay.json()["data"]["outcome"] == "success"
        final = (await ci.get(f"{HEADLESS}/config/approvals/{approval_id}")).json()["data"]
        assert final["state"] == "applied" and final["outcome"] == "success"
    assert env.node.submitted == WRITE_LINES and env.node.interrupts == wake_count  # the replay sent nothing
    await settled(env.service, env.recorder)
    events = [event for event in audit_events if event.event.startswith(("snippet.", "console_approval."))]
    assert [event.event for event in events] == [
        "console_approval.requested", "console_approval.approved", "snippet.run", "snippet.finish", "console_approval.applied",
    ]
    requested_event = events[0]
    assert requested_event.actor == "admin" and requested_event.target_name == "r1" and requested_event.lab_name == "Test Lab"
    assert requested_event.detail["approval_id"] == approval_id and requested_event.detail["credential_id"] == "nova_test1"
    assert requested_event.detail["step_count"] == 9 and requested_event.detail["revision"] == approval["snippet"]["revision"]
    assert events[2].detail["headless"] is True and events[2].detail["console_mode"] == "primary"
    assert events[4].detail["outcome"] == "success" and events[4].detail["approval_id"] == approval_id
    dumped = json.dumps([vars(event) for event in audit_events], default=str)
    for secret in ("configure terminal", "ip address", "10.0.0.1", "no shutdown", "GigabitEthernet2", "255.255.255.0"):
        assert secret not in dumped, secret


@pytest.mark.asyncio
async def test_denied_expired_and_stale_approvals_never_write(env, monkeypatch, audit_events):
    async with client(make_app(monkeypatch, env.service, token=CREDENTIAL)) as ci, \
            client(make_app(monkeypatch, env.service)) as person:
        # Denied.
        first = await request(ci, env)
        denied = await person.post(f"{DECISIONS}/{first['id']}/decision", json={"approve": False})
        assert denied.status_code == 200 and denied.json()["data"]["state"] == "denied"
        assert denied.json()["message"] == "Denied. The token cannot apply it."
        refused = await ci.post(f"{HEADLESS}/config", json={"approval_id": first["id"]})
        assert refused.status_code == 409 and refused.json()["reason"] == "approval_denied"
        # Expired.
        second = await request(ci, env)
        env.service._approvals[second["id"]].expires_at = time.time() - 1
        expired = await ci.post(f"{HEADLESS}/config", json={"approval_id": second["id"]})
        assert expired.status_code == 409 and expired.json()["reason"] == "approval_expired"
        # The lab changed after the request: approving marks it stale.
        third = await request(ci, env)
        env.rewrite_lab(revision=4)
        stale = await person.post(f"{DECISIONS}/{third['id']}/decision", json={"approve": True})
        assert stale.status_code == 409 and stale.json()["reason"] == "approval_stale"
        assert stale.json()["data"] == {"reason": "revision", "approval_id": third["id"]}
        late = await ci.post(f"{HEADLESS}/config", json={"approval_id": third["id"]})
        assert late.status_code == 409 and late.json()["reason"] == "approval_stale"
        assert late.json()["data"] == {"reason": "revision"}
        env.rewrite_lab(revision=3)
        # The lab changed after the approval.
        fourth = await request(ci, env)
        assert (await person.post(f"{DECISIONS}/{fourth['id']}/decision", json={"approve": True})).status_code == 200
        env.rewrite_lab(revision=5)
        changed = await ci.post(f"{HEADLESS}/config", json={"approval_id": fourth["id"]})
        assert changed.status_code == 409 and changed.json()["reason"] == "approval_stale"
        assert changed.json()["data"] == {"reason": "revision", "approval_id": fourth["id"]}
        env.rewrite_lab(revision=3)
        # The node was replaced under the same id.
        fifth = await request(ci, env)
        await person.post(f"{DECISIONS}/{fifth['id']}/decision", json={"approve": True})
        data = lab_document()
        data["nodes"][str(NODE_ID)]["uuid"] = "node-uuid-2"
        env.lab_file.write_text(json.dumps(data))
        replaced = await ci.post(f"{HEADLESS}/config", json={"approval_id": fifth["id"]})
        assert replaced.status_code == 409 and replaced.json()["data"]["reason"] == "node_changed"
        env.rewrite_lab()
        # The definition changed after the approval.
        sixth = await request(ci, env)
        await person.post(f"{DECISIONS}/{sixth['id']}/decision", json={"approve": True})
        env.runner._library.definitions["ios-interface-address"] = write_definition(
            WRITE.replace("  - command: no shutdown\n", "  - command: no shutdown\n  - command: description uplink\n")
        )
        edited = await ci.post(f"{HEADLESS}/config", json={"approval_id": sixth["id"]})
        assert edited.status_code == 409 and edited.json()["data"]["reason"] == "snippet_changed"
        env.runner._library.definitions["ios-interface-address"] = write_definition()
        # The template stopped allowing the snippet.
        seventh = await request(ci, env)
        await person.post(f"{DECISIONS}/{seventh['id']}/decision", json={"approve": True})
        allow(monkeypatch, "ios-running-config")
        dropped = await ci.post(f"{HEADLESS}/config", json={"approval_id": seventh["id"]})
        assert dropped.status_code == 409 and dropped.json()["data"]["reason"] == "template_changed"
        allow(monkeypatch, *ALLOWED)
        # Every one of them stays refused; nothing is ever sent.
        assert (await ci.post(f"{HEADLESS}/config", json={"approval_id": seventh["id"]})).json()["data"]["reason"] == "template_changed"
        states = [item["state"] for item in env.service.approvals_for("admin")]
        assert states.count("stale") == 5 and "denied" in states and "expired" in states
    assert env.node.received == [] and env.node.submitted == [] and not env.recorder._sessions
    stale_events = [event for event in audit_events if event.event == "console_approval.stale"]
    assert [event.detail["reason"] for event in stale_events] == ["revision", "revision", "node_changed", "snippet_changed", "template_changed"]
    assert all(event.actor == "admin" for event in stale_events)
    assert {event.event for event in audit_events} >= {"console_approval.requested", "console_approval.denied"}
    assert not any(event.event.startswith("approval.") for event in audit_events)  # the wipe trail is untouched


@pytest.mark.asyncio
async def test_approvals_are_bound_to_the_requesting_token_account_and_lab(env, monkeypatch):
    write_lab("other-lab.json")
    async with client(make_app(monkeypatch, env.service, token=CREDENTIAL)) as ci, \
            client(make_app(monkeypatch, env.service, token=OTHER_CREDENTIAL)) as stranger, \
            client(make_app(monkeypatch, env.service, username="mallory")) as mallory, \
            client(make_app(monkeypatch, env.service)) as person:
        approval = await request(ci, env)
        approval_id = approval["id"]
        # Another credential of the same account cannot read or apply it.
        unknown = await stranger.post(f"{HEADLESS}/config", json={"approval_id": approval_id})
        assert unknown.status_code == 404 and unknown.json()["reason"] == "approval_unknown"
        assert (await stranger.get(f"{HEADLESS}/config/approvals/{approval_id}")).status_code == 404
        # Another account cannot list, read or decide it.
        assert (await mallory.get(DECISIONS)).json()["data"] == {"approvals": []}
        decided = await mallory.post(f"{DECISIONS}/{approval_id}/decision", json={"approve": True})
        assert decided.status_code == 404 and decided.json()["reason"] == "approval_unknown"
        assert (await mallory.get(f"{HEADLESS}/config/approvals/{approval_id}")).status_code == 404
        assert env.service.get_approval(approval_id, username="admin")["state"] == "pending"
        # The account's session approves; applying through another lab or node is refused.
        assert (await person.post(f"{DECISIONS}/{approval_id}/decision", json={"approve": True})).status_code == 200
        elsewhere = await ci.post("/api/labs/other-lab.json/nodes/3/console/headless/config", json={"approval_id": approval_id})
        assert elsewhere.status_code == 409 and elsewhere.json()["reason"] == "approval_lab_mismatch"
        assert elsewhere.json()["data"] == {"lab": "/test-lab.json"}
        wrong_node = await ci.get(f"{BASE}/nodes/99/console/headless/config/approvals/{approval_id}")
        assert wrong_node.status_code == 404 and wrong_node.json()["reason"] == "approval_unknown"
        # Still approved, and it applies on its own lab.
        applied = await ci.post(f"{HEADLESS}/config", json={"approval_id": approval_id})
        assert applied.status_code == 200 and applied.json()["data"]["outcome"] == "success"
    assert env.node.submitted == WRITE_LINES
    await settled(env.service, env.recorder)


@pytest.mark.asyncio
async def test_approval_requests_refuse_anything_but_an_allowlisted_config_write(env, monkeypatch):
    async with client(make_app(monkeypatch, env.service, token=CREDENTIAL)) as ci:
        read_only = await ci.post(f"{HEADLESS}/config/approvals", json={"snippet_id": "ios-running-config", "revision": env.revision()})
        assert read_only.status_code == 422 and read_only.json()["reason"] == "not_a_config_write"
        unknown = await ci.post(f"{HEADLESS}/config/approvals", json={"snippet_id": "nope", "revision": "x"})
        assert unknown.status_code == 404 and unknown.json()["reason"] == "snippet_ineligible"
        stale = await ci.post(f"{HEADLESS}/config/approvals", json=approval_body(env, revision="0" * 16))
        assert stale.status_code == 409 and stale.json()["reason"] == "stale_revision"
        bad = await ci.post(f"{HEADLESS}/config/approvals", json=approval_body(env, variables={"address": "10.0.0.1; reload"}))
        assert bad.status_code == 400 and bad.json()["reason"] == "invalid_variables"
        assert bad.json()["data"]["field"] == "address"
        assert bad.json()["data"]["fields"]["mask"] == "Enter a value for mask."
        missing = await ci.post(f"{HEADLESS}/config/approvals", json={"snippet_id": "ios-interface-address", "revision": env.revision("ios-interface-address")})
        assert missing.status_code == 400 and missing.json()["data"]["field"] == "address"
        second = await ci.post(f"{HEADLESS}/config/approvals", json=approval_body(env, console="second"))
        assert second.status_code == 422 and second.json()["reason"] == "console_unavailable"
        unknown_node = await ci.post(f"{BASE}/nodes/99/console/headless/config/approvals", json=approval_body(env))
        assert unknown_node.json() == {"code": 404, "status": "fail", "message": "Node does not exist."}
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(NodeRuntimeService, "remote_placement", lambda self, lab_id, node_id: {"host_id": "h2"})
            remote = await ci.post(f"{HEADLESS}/config/approvals", json=approval_body(env))
        assert remote.status_code == 422 and remote.json()["reason"] == "node_not_local"
    assert env.node.received == [] and not env.recorder._sessions and not env.service._approvals


@pytest.mark.asyncio
async def test_the_export_route_runs_only_the_packaged_snippet(env, monkeypatch):
    async with client(make_app(monkeypatch, env.service)) as http:
        # A definition that merely carries the packaged id is not it.
        env.runner._library.definitions["ios-running-config"] = definition(RUNNING.replace("show running-config", "show clock"))
        env.runner._library.sources = {"ios-running-config": "user"}
        response = await http.post(f"{HEADLESS}/export", json={})
        assert response.status_code == 404 and response.json()["reason"] == "export_unavailable"
        del env.runner._library.definitions["ios-running-config"]
        gone = await http.post(f"{HEADLESS}/export", json={})
        assert gone.status_code == 404 and gone.json()["reason"] == "export_unavailable"
    assert env.node.received == [] and not env.recorder._sessions


def test_the_packaged_export_is_always_a_shipped_definition():
    """``builtin_only`` keys on the library's ``source``: a custom file can
    never pose as the packaged snippet (the library forbids the id anyway)."""
    library = FakeLibrary(definition(RUNNING))
    service = lca.LabConsoleAutomationService(runner=cs.SnippetRunService(library=library), recorder=ConsoleRecordingService())
    target = lca._Target(
        lab_file=Path("x.json"), lab_id=LAB_ID, lab_data={}, node_id=NODE_ID, console="primary", username="u",
        node={"type": "qemu", "template": "csr", "image": "csr1000v"}, host="127.0.0.1", port=1, runtime_lab_id=LAB_ID,
        lab_name="x",
    )
    with pytest.MonkeyPatch.context() as patch:
        allow(patch, "ios-running-config")
        with pytest.raises(lca.HeadlessRefusal) as refused:
            service._plan(target, "ios-running-config", definition(RUNNING).revision, {}, (lca.READ_ONLY,), builtin_only=True)
        assert refused.value.reason == "export_unavailable"
        found, kind, plan = service._plan(target, "ios-running-config", definition(RUNNING).revision, {}, (lca.READ_ONLY,))
        assert (found.id, kind, plan.steps[-1].command) == ("ios-running-config", lca.READ_ONLY, "show running-config")
        with pytest.raises(cs.SnippetStartError) as ineligible:
            service._plan(target, "ios-running-config", definition(RUNNING).revision, {}, (lca.READ_ONLY,), builtin_only=True)
        assert ineligible.value.reason == "export_unavailable"


@pytest.mark.asyncio
async def test_an_apply_that_waits_nothing_is_settled_when_the_run_ends(env, monkeypatch):
    env.node.pause_command["interface"] = 1.2
    async with client(make_app(monkeypatch, env.service, token=CREDENTIAL)) as ci, \
            client(make_app(monkeypatch, env.service)) as person:
        approval = await request(ci, env)
        await person.post(f"{DECISIONS}/{approval['id']}/decision", json={"approve": True})
        pending = await ci.post(f"{HEADLESS}/config", json={"approval_id": approval["id"], "wait_seconds": 0})
        assert pending.status_code == 200
        assert pending.json()["message"] == "The approved configuration write is still running."
        assert pending.json()["data"]["outcome"] == "pending" and pending.json()["replayed"] is False
        record = env.service._approvals[approval["id"]]
        assert record.state == "applying"
        busy = await ci.post(f"{HEADLESS}/config", json={"approval_id": approval["id"]})
        assert busy.status_code == 409 and busy.json()["reason"] == "approval_busy"
        assert await until(lambda: record.state == "applied", timeout=15)
        assert record.apply_body["outcome"] == "success"
        replay = await ci.post(f"{HEADLESS}/config", json={"approval_id": approval["id"]})
        assert replay.json()["replayed"] is True and replay.json()["data"]["outcome"] == "success"
        final = (await ci.get(f"{HEADLESS}/config/approvals/{approval['id']}")).json()["data"]
        assert final["state"] == "applied" and final["outcome"] == "success"
    assert env.node.submitted == WRITE_LINES
    await settled(env.service, env.recorder)


@pytest.mark.asyncio
async def test_a_failed_write_is_settled_as_failed_and_never_retried_silently(env, monkeypatch):
    env.node.ignore_interrupt = False
    env.node.preset = "reload"
    async with client(make_app(monkeypatch, env.service, token=CREDENTIAL)) as ci, \
            client(make_app(monkeypatch, env.service)) as person:
        approval = await request(ci, env)
        await person.post(f"{DECISIONS}/{approval['id']}/decision", json={"approve": True})
        # The device rejects a command: the run fails after the lines it took.
        original = env.node.answer

        async def rejecting(line, send):
            if line == "no shutdown":
                env.node.submitted.append(line)
                env.node.commands.append(line)
                await send("\r\n% Invalid input detected at '^' marker.\r\n\r\n")
                await env.node.prompt(send)
                return
            await original(line, send)

        env.node.answer = rejecting
        applied = await ci.post(f"{HEADLESS}/config", json={"approval_id": approval["id"]})
        assert applied.status_code == 200, applied.text
        assert applied.json()["message"] == "The approved configuration write did not succeed.", (applied.json(), env.node.submitted, env.node.applied)
        assert applied.json()["data"]["outcome"] == "fail" and applied.json()["data"]["run"]["reason"] == "command_error"
        assert env.node.applied == ["ip address 10.0.0.1 255.255.255.0"] and "reload" not in env.node.submitted
        replay = await ci.post(f"{HEADLESS}/config", json={"approval_id": approval["id"]})
        assert replay.json()["replayed"] is True and replay.json()["data"]["outcome"] == "fail"
    assert env.node.submitted.count("no shutdown") == 1  # never retried
    await settled(env.service, env.recorder)


def test_config_guard_checks_command_words_case_insensitively():
    assert not lca._is_config_line("DO show clock")
    assert not lca._is_config_line("Do\tshow clock")
