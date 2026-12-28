# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Assistant console opening through the real relay, with in-memory transport."""

import asyncio
from collections import deque
from contextlib import contextmanager

import pytest
import pytest_asyncio

from app.config import get_settings
from app.services import lab_console_automation as lca
from app.services import lab_console_commands as lcc
from app.services.console_recording import ConsoleRecordingService, RecordingSession
from app.services.ws_hub import ws_hub
from tests.test_console_snippets import LAB_ID, NODE_ID, seed_runtime
from tests.test_lab_console_commands import ADMIN, EVENT_KEY, OTHER, lease_events, write_lab
from tests.test_lab_console_commands import cmd_env  # noqa: F401

pytestmark = pytest.mark.asyncio

PRIMARY_PORT = 8123
SECOND_PORT = 8124
PORTS = {"primary": PRIMARY_PORT, "second": SECOND_PORT}


class Stream:
    def __init__(self):
        self.chunks = asyncio.Queue()
        self.eof = False

    def feed(self, *chunks):
        for chunk in chunks:
            self.chunks.put_nowait(chunk)

    async def read(self, _size):
        chunk = await self.chunks.get()
        self.eof = not chunk
        return chunk

    def at_eof(self):
        return self.eof


class Writer:
    def __init__(self, output=None, replies=()):
        self.received = []
        self.output = output
        self.replies = deque(replies)
        self.written = asyncio.Event()
        self.unblock = asyncio.Event()
        self.unblock.set()
        self.fail = False

    def write(self, text):
        self.received.append(text)
        self.written.set()
        if self.replies and (reply := self.replies.popleft()):
            self.output.feed(reply)

    async def drain(self):
        await self.unblock.wait()
        if self.fail:
            raise ConnectionResetError("test device disconnected")


class ConsoleLab:
    def __init__(self, template):
        self.lab_file, self.lab_data = write_lab(template, "iol")
        self.recorder = ConsoleRecordingService()
        self.automation = lca.LabConsoleAutomationService(recorder=self.recorder)
        self.service = lcc.ConsoleCommandService(automation=self.automation)
        self.events = []
        self.reports = []
        self.requested = asyncio.Event()
        self.output_tasks = []

    def attach(self, *, username=ADMIN.username, mode="primary", initial="", replies=()):
        session = RecordingSession(
            self.recorder, lab_id=LAB_ID, lab_file=self.lab_file, lab_name="Test Lab", node_id=NODE_ID,
            node_name="r1", target_host="127.0.0.1", target_port=PORTS[mode], username=username, mode=mode,
        )
        output = Stream()
        device = Writer(output, replies)
        session._attached = session._up_ready = True
        session._up_writer = device
        session._client_writer = Writer()
        self.recorder._sessions[session.session_id] = session
        self.recorder._by_key[self.recorder._key(session)] = session
        if initial:
            session._observe_output(initial)
        self.output_tasks.append(asyncio.create_task(session._pump_output(output)))
        return session, device

    async def open(self, *, node_id=NODE_ID, user=ADMIN, mode="primary"):
        """Open the node's telnet console; ``mode="second"`` gives the node a graphical primary console first."""
        if mode == "second":
            self.lab_data["nodes"][str(NODE_ID)].update(console="vnc", second_console="telnet")

        @contextmanager
        def request_open(payload):
            self.events.append(payload)
            self.requested.set()
            yield

        return await self.service.open_console(
            user=user, lab_file=self.lab_file, lab_id=LAB_ID, lab_data=self.lab_data, node_id=node_id,
            request_open=request_open, audit=self.audit,
        )

    def audit(self, action, detail):
        self.reports.append((action, detail))


@pytest_asyncio.fixture
async def make_console(cmd_env, monkeypatch):
    monkeypatch.setattr(lcc, "OPEN_CONSOLE_WAIT", 1.0)
    monkeypatch.setattr(lcc, "OPEN_CONSOLE_POLL", 0.005)
    monkeypatch.setattr(lcc, "PREPARE_SETTLE", 0.01)
    monkeypatch.setattr(lcc, "PROBE_REPLY_TIMEOUT", 0.04)
    labs = []

    def make(template="iol", *, running=True):
        if running:
            seed_runtime(monkeypatch, PRIMARY_PORT, second_console="telnet", second_console_port=SECOND_PORT)
        lab = ConsoleLab(template)
        labs.append(lab)
        return lab

    yield make
    tasks = [task for lab in labs for task in lab.output_tasks]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def assert_audit(lab, outcome, *, mode="primary", already_open=False, presses=0):
    assert lab.reports == [("console.assistant_open", {
        "node_id": NODE_ID, "console": mode, "outcome": outcome, "already_open": already_open, "presses": presses,
    })]


@pytest.mark.parametrize("reason", ["html5_disabled", "node_not_found", "node_stopped"])
async def test_open_requires_console_permission_and_a_running_node_in_the_lab(make_console, reason):
    lab = make_console(running=reason != "node_stopped")
    node_id = NODE_ID + 1 if reason == "node_not_found" else NODE_ID
    user = ADMIN.model_copy(update={"html5": False}) if reason == "html5_disabled" else ADMIN

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await lab.open(node_id=node_id, user=user)

    assert refused.value.reason == reason
    assert not lab.events


@pytest.mark.parametrize("attached", [False, True])
async def test_open_requires_console_snippets_even_with_an_attached_console(make_console, monkeypatch, attached):
    lab = make_console()
    if attached:
        lab.attach(initial="R1#")
    monkeypatch.setattr(get_settings(), "CONSOLE_SNIPPETS_ENABLED", False)

    with pytest.raises(lcc.ConsoleCommandError, match="Console automation is disabled") as refused:
        await lab.open()

    assert refused.value.reason == "feature_disabled"
    assert not lab.events
    assert_audit(lab, "feature_disabled")


@pytest.mark.parametrize("kind", ["vnc", "rdp"])
async def test_open_refuses_graphical_consoles_without_an_open_request(make_console, monkeypatch, kind):
    lab = make_console()
    seed_runtime(monkeypatch, PRIMARY_PORT, console=kind)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await lab.open()

    assert refused.value.reason == "console_not_telnet"
    assert not lab.events
    assert_audit(lab, "console_not_telnet")


@pytest.mark.parametrize(("template", "profile"), [("iol", "ios"), ("unknown", None)])
async def test_open_already_attached_console_only_reads_its_redacted_screen(make_console, template, profile):
    lab = make_console(template)
    session, device = lab.attach(initial="enable secret 9 device-secret\r\nAPI_TOKEN=token-secret\r\nR1#")
    owner = object()
    assert session.acquire_console(owner)  # Reading an already-open console does not take its input lease.
    head = ws_hub.head_seq(EVENT_KEY)

    result = await lab.open()

    read = lab.service.read_console(user=ADMIN, lab_file=lab.lab_file, lab_id=LAB_ID, node_id=NODE_ID, lab_data=lab.lab_data)
    assert result == {
        "opened": False, "already_open": True, "presses": 0, "reason": None,
        "screen": {key: read[key] for key in ("text", "profile", "note")},
    }
    assert result["screen"]["text"] == "enable secret [redacted]\nAPI_TOKEN=[redacted]\nR1#"
    assert result["screen"]["profile"] == profile
    if profile is None:
        assert "generic" in result["screen"]["note"]
    else:
        assert result["screen"]["note"] is None
    assert not lab.events and not device.received and not lease_events(head)
    assert session.console_busy
    session.release_console(owner)
    assert_audit(lab, "already_open", already_open=True)


async def test_open_never_wakes_an_already_attached_blank_console(make_console):
    lab = make_console()
    _, device = lab.attach()

    result = await lab.open()

    assert not result["opened"] and result["already_open"]
    assert result["presses"] == 0 and result["screen"]["text"] == ""
    assert not lab.events and not device.received
    assert_audit(lab, "already_open", already_open=True)


async def test_open_times_out_without_a_panel_and_requests_the_second_console(make_console, monkeypatch):
    lab = make_console()
    monkeypatch.setattr(lcc, "OPEN_CONSOLE_WAIT", 0.02)

    result = await asyncio.wait_for(lab.open(mode="second"), 0.5)

    assert result == {
        "opened": False, "already_open": False, "presses": 0, "reason": "not_opened",
        "screen": {"text": "", "profile": "ios", "note": None},
    }
    assert lab.events == [{"node_id": NODE_ID, "console": "second", "lab_id": LAB_ID}]
    assert_audit(lab, "not_opened", mode="second")


@pytest.mark.parametrize("during_wait", [False, True])
async def test_open_refuses_an_endpoint_held_by_another_viewer(make_console, during_wait):
    lab = make_console()
    with pytest.raises(lcc.ConsoleCommandError) as refused:
        if during_wait:
            task = asyncio.create_task(lab.open())
            await asyncio.wait_for(lab.requested.wait(), 1)
            _, device = lab.attach(username=OTHER.username)
            await task
        else:
            _, device = lab.attach(username=OTHER.username)
            await lab.open()

    assert refused.value.reason == "console_in_use"
    assert bool(lab.events) is during_wait and not device.received
    assert_audit(lab, "console_in_use")


@pytest.mark.parametrize(("replies", "text", "presses"), [
    ((), "", 3),
    (("\r\n", "\x1b[32mrouter login:\x1b[0m"), "\nrouter login:", 2),
    (("router# ",), "router# ", 1),
])
async def test_open_wakes_with_only_enter_and_stops_at_the_first_visible_line(make_console, replies, text, presses):
    lab = make_console()
    lab.attach()  # The primary relay must not satisfy a request for the secondary.
    task = asyncio.create_task(lab.open(mode="second"))
    await asyncio.wait_for(lab.requested.wait(), 1)
    second, device = lab.attach(mode="second", replies=replies)

    result = await task

    assert result["opened"] and not result["already_open"] and result["reason"] is None
    assert result["presses"] == presses and device.received == ["\r"] * presses
    assert result["screen"]["text"] == text
    assert lab.events == [{"node_id": NODE_ID, "console": "second", "lab_id": LAB_ID}]
    assert not second.console_busy and not lab.service.busy(ADMIN.username)
    assert_audit(lab, "opened", mode="second", presses=presses)


async def test_read_console_reads_the_telnet_second_console(make_console):
    lab = make_console()
    lab.lab_data["nodes"][str(NODE_ID)].update(console="https", second_console="telnet")
    lab.attach(mode="second", initial="R1#")

    read = lab.service.read_console(user=ADMIN, lab_file=lab.lab_file, lab_id=LAB_ID, node_id=NODE_ID, lab_data=lab.lab_data)

    assert (read["open"], read["text"]) == (True, "R1#")


async def test_open_redacts_output_that_appears_after_the_wake(make_console):
    lab = make_console("unknown")
    task = asyncio.create_task(lab.open())
    await asyncio.wait_for(lab.requested.wait(), 1)
    _, device = lab.attach(replies=("API_TOKEN=device-secret\r\nR1#",))

    result = await task

    assert result["opened"] and result["presses"] == 1 and device.received == ["\r"]
    assert result["screen"]["text"] == "API_TOKEN=[redacted]\nR1#"
    assert result["screen"]["profile"] is None and "generic" in result["screen"]["note"]
    assert_audit(lab, "opened", presses=1)


@pytest.mark.parametrize("line", [
    "Erase the startup config? [confirm]",
    "Continue? [yes/no]:",
    "--More--",
    "router login: ",
    "Password: ",
    "R1# show running-config",
    "R1# show running-config\r\n",
])
async def test_open_leaves_a_visible_unsafe_line_alone(make_console, line):
    lab = make_console()
    task = asyncio.create_task(lab.open())
    await asyncio.wait_for(lab.requested.wait(), 1)
    session, device = lab.attach(initial=line)

    result = await task

    assert result["opened"] and not result["already_open"]
    assert result["reason"] == "unsafe_line" and result["presses"] == 0 and not device.received
    assert not session.console_busy and not lab.service.busy(ADMIN.username)
    assert_audit(lab, "unsafe_line")


async def test_open_does_not_wake_a_blank_console_after_browser_input(make_console):
    lab = make_console()
    task = asyncio.create_task(lab.open())
    await asyncio.wait_for(lab.requested.wait(), 1)
    session, device = lab.attach()
    browser = Stream()
    browser.feed("partial command", "")
    await session._pump_input(browser, device)
    session._observe_output("\r\n")
    assert not session.console_input_pending and session.console_input_position == 0

    result = await task

    assert result["opened"] and result["presses"] == 0 and result["reason"] == "user_typing"
    assert not result["screen"]["text"].strip() and device.received == ["partial command"]
    assert not session.console_busy and not lab.service.busy(ADMIN.username)
    assert_audit(lab, "user_typing")


async def test_open_does_not_wake_a_console_when_the_user_has_a_run_in_progress(make_console):
    lab = make_console()
    lab.service._busy.add(ADMIN.username)
    task = asyncio.create_task(lab.open())
    await asyncio.wait_for(lab.requested.wait(), 1)
    session, device = lab.attach()

    result = await task

    assert result["opened"] and result["presses"] == 0 and result["reason"] == "run_in_progress"
    assert not device.received and not session.console_busy and lab.service.busy(ADMIN.username)
    assert_audit(lab, "run_in_progress")


@pytest.mark.parametrize(("ending", "outcome"), [
    ("success", "opened"), ("error", "console_disconnected"), ("cancel", "cancelled"),
])
async def test_open_drops_browser_keys_under_the_lease_and_releases_it(make_console, ending, outcome):
    lab = make_console()
    head = ws_hub.head_seq(EVENT_KEY)
    task = asyncio.create_task(lab.open())
    await asyncio.wait_for(lab.requested.wait(), 1)
    session, device = lab.attach()
    device.unblock.clear()
    await asyncio.wait_for(device.written.wait(), 1)
    assert session.console_busy and lab.service.busy(ADMIN.username)
    assert [event["active"] for event in lease_events(head)] == [True]

    browser = Stream()
    browser.feed("discard this browser input\r", "")
    await session._pump_input(browser, device)
    assert device.received == ["\r"]

    if ending == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        if ending == "success":
            device.output.feed("R1#")
        device.fail = ending == "error"
        device.unblock.set()
        result = await task
        assert result["opened"] and result["presses"] == 1
        assert result["reason"] == (None if ending == "success" else outcome)

    assert not session.console_busy and not lab.service.busy(ADMIN.username)
    assert session._output_tap is None
    assert [event["active"] for event in lease_events(head)] == [True, False]
    assert_audit(lab, outcome, presses=1)

    device.fail = False
    device.unblock.set()
    browser.feed("next browser input\r", "")
    await session._pump_input(browser, device)
    assert device.received == ["\r", "next browser input\r"]
