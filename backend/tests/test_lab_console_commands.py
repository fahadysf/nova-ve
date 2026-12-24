# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Console commands for the lab assistant (#561).

An IOL and a VyOS console stand-in (``tests/console_fakes.py``) sit behind the
real recording relay, the real headless attachment and the real snippet
engine. Console profiles are test-local YAML loaded by the real profile
loader, so the tests pin this module's behaviour, not the shipped profiles.
"""

import asyncio
import json
import logging
import secrets
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
import telnetlib3

from app.config import get_settings
from app.schemas.user import UserRead
from app.services import console_logins, console_profiles
from app.services import console_snippets as cs
from app.services import lab_console_automation as lca
from app.services import lab_console_commands as lcc
from app.services import mcp_tools
from app.services import snippet_definitions as sd
from app.services.console_recording import CONSOLE_TAIL_CHARS, ConsoleRecordingService, lab_recordings_dir
from app.services.lab_assistant import LabAssistantService
from app.services.node_runtime_service import NodeRuntimeService
from app.services.template_service import TemplateService
from app.services.ws_hub import ws_hub
from tests.console_fakes import IOL_BANNER as IOL_BANNER_TEXT
from tests.console_fakes import IOS_CONFIG_LOG
from tests.console_fakes import IOL_VRRP
from tests.console_fakes import FakeIol, FakePanos, FakeVyos
from tests.test_console_snippets import LAB_ID, NODE_ID, FakeLibrary, seed_runtime, until

OBSERVE = frozenset({console_profiles.READ_ONLY, console_profiles.DIAGNOSTIC})
ADMIN = UserRead(username="admin", email="admin@example.test", name="Admin", role="admin")
OTHER = UserRead(username="other", email="other@example.test", name="Other", role="user")
NODE_UUID = "node-uuid-1"
EVENT_KEY = "test-lab.json"

IOS_PROFILE = r"""
version: 1
id: ios
name: Cisco IOS family
console: primary
prompt: '(?m)^[A-Za-z0-9_.-]+#[ \t]*$'
modes:
  exec: '(?m)^[A-Za-z0-9_.-]+>[ \t]*$'
  config: '(?m)^[A-Za-z0-9_.-]+\(config[^)]*\)#[ \t]*$'
  login: '(?im)^[ \t]*(username|login)[ \t]*:[ \t]*$'
  password: '(?im)^[ \t]*password[ \t]*:[ \t]*$'
  setup: '(?i)^.*initial configuration dialog\? \[yes/no\]:[ \t]*$'
pager: '(?i)^[ \t]*--[ \t]*more[ \t]*--[ \t]*$'
errors:
  - '^[ \t]*% .*$'
flows:
  ready:
    - {when: setup, send: "no"}
    - {when: exec, send: enable}
    - {when: password, send: "{{enable_secret}}", secret: true, optional: true}
  login:
    - {when: login, send: "{{username}}"}
    - {when: password, send: "{{password}}", secret: true}
  paging_off: [terminal length 0]
  paging_restore: [terminal length 24]
  config_exit: [end]
verbs:
  read_only: ['^show( [A-Za-z0-9._:/-]+){0,15}$']
  diagnostic: ['^ping \S+( repeat ([1-9]|1[0-9]|20))?$', '^traceroute \S+$']
  blocked_words: [reload, erase, delete, configure, write, copy, debug, clear, terminal]
redact:
  - '(?i)^([ \t]*(enable (secret|password)|username \S+ (privilege [0-9]+ )?(secret|password))[ \t]+)\S.*$'
limits: {step_timeout: 2, run_timeout: 30, max_output_bytes: 65536, per_command_chars: 400}
"""

VYOS_PROFILE = r"""
version: 1
id: <ID>
name: VyOS
console: primary
prompt: '(?m)^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:[^\n$#]*\$[ \t]*$'
modes:
  config: '(?m)^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+#[ \t]*$'
  login: '(?im)^(?P<host>\S+) login:[ \t]*$'
  password: '(?im)^password:[ \t]*$'
pager: '(?i)^[ \t]*--[ \t]*more[ \t]*--[ \t]*$'
errors:
  - '^[ \t]*Invalid command:.*$'
flows:
  login:
    - {when: login, send: "{{username}}"}
    - {when: password, send: "{{password}}", secret: true}
  paging_off: [set terminal length 0]
  paging_restore: [set terminal length 24]
verbs:
  read_only: ['^show( [A-Za-z0-9._:/-]+){0,15}$']
  diagnostic: ['^ping \S+ count ([1-9]|1[0-9]|20)$', '^traceroute \S+$']
  blocked_words: [reboot, poweroff, delete, configure, set, commit, save, sudo, bash]
limits: {step_timeout: 2, run_timeout: 30, max_output_bytes: 65536, per_command_chars: 20000}
<DEFAULTS>
"""

TEMPLATE_PROFILES = {"iol": "ios", "vyos": "vyos", "vyos-bare": "vyos-bare", "paloalto": "paloalto"}
SHIPPED_PROFILES = Path(console_profiles.__file__).resolve().parents[2] / "console_profiles"
SHIPPED_SILENT_WAKE_WAIT = lcc.SILENT_WAKE_WAIT


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------


class Viewer:
    """A browser on the relay (guacd's position) that keeps reading."""

    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.seen = ""
        self.task = asyncio.create_task(self._pump())

    async def _pump(self):
        while True:
            data = await self.reader.read(4096)
            if not data:
                return
            self.seen += data

    async def type(self, text):
        self.writer.write(text)
        await self.writer.drain()

    async def wait_for(self, needle, timeout=5.0):
        assert await until(lambda: needle in self.seen, timeout), f"never saw {needle!r}; saw {self.seen!r}"

    def close(self):
        self.task.cancel()
        self.writer.close()


class Env:
    def __init__(self, lab_file, lab_data, fake, recorder, runner, automation):
        self.lab_file = lab_file
        self.lab_data = lab_data
        self.fake = fake
        self.recorder = recorder
        self.runner = runner
        self.automation = automation
        self.service = lcc.ConsoleCommandService(automation=automation)
        self.viewers: list[Viewer] = []
        self.reports: list[tuple[str, dict]] = []

    async def audit(self, event, detail):
        self.reports.append((event, detail))

    async def run(self, commands, *, allowed=OBSERVE, user=ADMIN):
        return await self.service.run_commands(
            user=user, credential_id=None, lab_file=self.lab_file, lab_id=LAB_ID, lab_data=self.lab_data,
            node_id=NODE_ID, commands=commands, allowed=allowed, audit=self.audit,
        )

    async def browser(self, username="admin", mode="primary"):
        session = await self.recorder.start_session(
            lab_id=LAB_ID, lab_file=self.lab_file, lab_name="Test Lab", node_id=NODE_ID, node_name="r1",
            target_host="127.0.0.1", target_port=self.fake.port, username=username, mode=mode,
            listen_host="127.0.0.1", attachment=secrets.token_hex(16),
        )
        reader, writer = await telnetlib3.open_connection(host="127.0.0.1", port=session.listen_port, term="xterm")
        viewer = Viewer(reader, writer)
        self.viewers.append(viewer)
        assert await until(lambda: session.ready)
        return session, viewer

    async def settled(self):
        """Every run ended and every headless relay closed."""
        assert await until(
            lambda: not self.automation._active and not self.runner._runs
            and not any(session.headless for session in self.recorder._sessions.values()),
            timeout=10,
        )


@pytest.fixture()
def cmd_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LABS_DIR", str(tmp_path / "labs"))
    monkeypatch.setenv("RECORDINGS_DIR", str(tmp_path / "recordings"))
    monkeypatch.setenv("RECORDINGS_ENABLED", "true")
    monkeypatch.setenv("CONSOLE_SNIPPETS_ENABLED", "true")
    monkeypatch.setenv("BASE_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "ios.yml").write_text(IOS_PROFILE.lstrip("\n"))
    (profiles / "vyos.yml").write_text(
        VYOS_PROFILE.replace("<ID>", "vyos").replace("<DEFAULTS>", "defaults: {username: vyos, password: vyos}").lstrip("\n")
    )
    (profiles / "vyos-bare.yml").write_text(
        VYOS_PROFILE.replace("<ID>", "vyos-bare").replace("<DEFAULTS>", "").lstrip("\n")
    )
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", profiles)
    monkeypatch.setattr(
        TemplateService, "get_template",
        lambda self, node_type, key: SimpleNamespace(
            console_profile=TEMPLATE_PROFILES.get(key), key=key,
        ),
    )
    # Loopback stand-ins answer promptly unless a test schedules a delay.
    monkeypatch.setattr(sd, "DEFAULT_SETTLE_SECONDS", 0.1)
    monkeypatch.setattr(lcc, "PREPARE_SETTLE", 0.15)
    monkeypatch.setattr(lcc, "SILENT_WAKE_WAIT", 0.2)
    NodeRuntimeService.reset_registry()
    yield tmp_path
    NodeRuntimeService.reset_registry()
    get_settings.cache_clear()


def write_lab(template, node_type):
    data = {
        "schema": 2, "id": LAB_ID, "meta": {"name": "Test Lab", "revision": 1},
        "nodes": {str(NODE_ID): {
            "id": NODE_ID, "name": "r1", "type": node_type, "template": template, "uuid": NODE_UUID,
            "image": "test-image", "console": "telnet",
        }},
    }
    path = get_settings().LABS_DIR / EVENT_KEY
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path, data


@pytest_asyncio.fixture()
async def make_env(cmd_env, monkeypatch):
    made: list[Env] = []

    async def make(fake, template="iol", node_type="iol"):
        lab_file, lab_data = write_lab(template, node_type)
        seed_runtime(monkeypatch, await fake.start())
        recorder = ConsoleRecordingService()
        runner = cs.SnippetRunService(library=FakeLibrary())
        automation = lca.LabConsoleAutomationService(runner=runner, recorder=recorder)
        env = Env(lab_file, lab_data, fake, recorder, runner, automation)
        made.append(env)
        return env

    yield make
    for env in made:
        env.fake.release.set()
        for viewer in env.viewers:
            viewer.close()
        env.automation.cancel_all()
        await env.recorder.close_all()
        await env.fake.close()


def lease_events(after=0):
    events, _ = ws_hub.replay_since(EVENT_KEY, after, identity=LAB_ID)
    return [event.payload for event in events if event.type == cs.CONSOLE_LEASE_EVENT]


# ---------------------------------------------------------------------------
# Headless: prepare flows, then the commands
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_iol_headless_answers_setup_wakes_enables_then_captures_show_vrrp(make_env):
    env = await make_env(FakeIol(setup=True))

    result = await env.run(["show   vrrp"])

    assert result.via == lcc.VIA_HEADLESS
    assert (result.status, result.reason) == ("succeeded", None)
    assert [output.command for output in result.outputs] == ["show vrrp"]
    output = result.outputs[0]
    assert "Ethernet0/0 - Group 1" in output.output and "State is Master" in output.output
    assert "Router#" not in output.output and output.truncated is False
    assert result.prompt == "Router#"
    # Setup answered, RETURN past the banner, enable, then the run itself.
    assert env.fake.submitted == ["no", "", "enable", "terminal length 0", "show vrrp", "terminal length 24"]
    assert env.fake.secrets == []
    await env.settled()
    assert env.reports and env.reports[0][0] == "console.commands"
    assert env.reports[0][1]["via"] == "headless" and env.reports[0][1]["commands"] == 1


@pytest.mark.asyncio
async def test_iol_enable_secret_comes_from_the_saved_sign_in(make_env):
    env = await make_env(FakeIol(setup=False, enable_secret="En-Secr3t"))
    console_logins.set_login(LAB_ID, NODE_UUID, enable_secret="En-Secr3t")

    result = await env.run(["show vrrp"])

    assert result.status == "succeeded"
    assert env.fake.secrets == ["En-Secr3t"]
    # One ^C wakes the silent console at user EXEC; then enable and the secret.
    assert env.fake.received[0] == "\x03"
    assert env.fake.submitted[:2] == ["enable", "terminal length 0"]


@pytest.mark.asyncio
async def test_a_rejected_enable_secret_asked_again_is_login_failed_after_one_attempt(make_env):
    """IOS asks for the enable secret again after a wrong one: the run reports
    the rejection (it did type a secret) and types nothing more."""
    env = await make_env(FakeIol(setup=False, enable_secret="En-Right", enable_reprompt=True))
    console_logins.set_login(LAB_ID, NODE_UUID, enable_secret="En-Wrong")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "login_failed"
    assert env.fake.secrets == ["En-Wrong"] and env.fake.mode == "enable_password"
    await env.settled()
    assert "".join(env.fake.received) == "\x03enable\rEn-Wrong\r"


@pytest.mark.asyncio
async def test_iol_enable_password_without_a_saved_secret_is_refused(make_env):
    env = await make_env(FakeIol(setup=False, enable_secret="En-Secr3t"))

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "privilege_required"
    assert env.fake.secrets == [] and "show vrrp" not in env.fake.submitted
    await env.settled()


@pytest.mark.asyncio
async def test_vyos_headless_signs_in_with_profile_defaults_then_runs_show_and_ping(make_env):
    env = await make_env(FakeVyos(banner=True), template="vyos", node_type="qemu")

    result = await env.run(["show vrrp", "ping 10.0.0.2 count 3"])

    assert (result.via, result.status) == ("headless", "succeeded")
    vrrp, ping = result.outputs
    assert "LAN     eth1              1  MASTER" in vrrp.output
    assert "3 packets transmitted, 3 received" in ping.output and ping.command == "ping 10.0.0.2 count 3"
    assert result.prompt == "vyos@R1:~$"
    assert env.fake.submitted == [
        "vyos", "set terminal length 0", "show vrrp", "ping 10.0.0.2 count 3", "set terminal length 24",
    ]
    assert env.fake.secrets == ["vyos"]
    await env.settled()


@pytest.mark.parametrize("banner,typed", [(True, []), (False, ["\x03"])])
@pytest.mark.asyncio
async def test_login_required_without_saved_or_default_sign_in_types_nothing(make_env, banner, typed):
    env = await make_env(FakeVyos(banner=banner), template="vyos-bare", node_type="qemu")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "login_required"
    assert refused.value.message == (
        "The console is at a sign-in prompt and no console sign-in is saved for this node."
    )
    # At most the wake keystroke reached the device: no username, no password.
    assert env.fake.received == typed
    await env.settled()


@pytest.mark.asyncio
async def test_rejected_sign_in_stops_after_one_attempt(make_env):
    env = await make_env(FakeVyos(banner=True, password="right"), template="vyos", node_type="qemu")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "login_failed"
    assert env.fake.submitted == ["vyos"] and env.fake.secrets == ["vyos"]
    await env.settled()


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_password_keystrokes_never_reach_recordings_logs_records_or_audit(
    make_env, audit_events, caplog,
):
    caplog.set_level(logging.DEBUG)
    password = "Pw-Sekr1t-77"
    env = await make_env(FakeVyos(banner=True, username="ops", password=password), template="vyos", node_type="qemu")
    console_logins.set_login(LAB_ID, NODE_UUID, username="ops", password=password)
    assert console_logins.has_login(LAB_ID, NODE_UUID) == {"username": True, "password": True, "enable_secret": False}

    result = await env.run(["show vrrp"])

    assert (result.via, result.status) == ("headless", "succeeded")
    assert env.fake.secrets == [password]
    run_files = [path for path in cs.runs_root(env.lab_file, LAB_ID).rglob("*") if path.is_file()]
    assert run_files and all(password not in path.read_text() for path in run_files)
    assert audit_events and all(password not in repr(event) for event in audit_events)
    assert password not in repr(env.reports) and password not in repr(result)
    assert password not in caplog.text


@pytest.mark.asyncio
async def test_a_secret_keystroke_reaches_the_device_but_not_the_recording(make_env):
    env = await make_env(FakeVyos(banner=True))
    session, viewer = await env.browser()
    await viewer.wait_for("R1 login:")
    session.start_recording()
    owner = object()
    assert session.acquire_console(owner)
    await session.send_console(owner, "vyos\r")
    assert await until(lambda: env.fake.mode == "password")
    await session.send_console(owner, "Pw-Sekr1t-77\r", record=False)
    assert await until(lambda: env.fake.secrets == ["Pw-Sekr1t-77"])
    session.release_console(owner)
    session.stop_recording()

    recordings = list((lab_recordings_dir(env.lab_file, LAB_ID) / str(NODE_ID)).iterdir())
    cast = next(path for path in recordings if path.suffix == ".cast").read_text()
    log = next(path for path in recordings if path.suffix == ".log").read_text()
    inputs = [json.loads(line)[2] for line in cast.splitlines()[1:] if json.loads(line)[1] == "i"]
    assert "vyos\r" in inputs                                # keystrokes are recorded...
    assert "Pw-Sekr1t-77" not in cast and "Pw-Sekr1t-77" not in log  # ...except the secret
    assert "Pw-Sekr1t-77" not in viewer.seen


@pytest.mark.asyncio
async def test_an_idle_ios_console_that_ignores_ctrl_c_is_woken_with_ctrl_r(make_env):
    """A real IOL prints nothing for ^C at an idle prompt; Ctrl-R redraws it without side effects."""
    device = FakeIol(setup=False, mode="privileged", silent_interrupt=True)
    env = await make_env(device)

    result = await env.run(["show vrrp"])

    assert (result.via, result.status) == ("headless", "succeeded"), result
    keys = "".join(device.received)
    first_command = keys.index("terminal length 0")
    assert keys[:first_command] == "\x03\x12"  # ^C, then Ctrl-R; no RETURN before a prompt was seen


@pytest.mark.asyncio
async def test_ctrl_r_is_not_sent_after_ctrl_c_printed_something_unknown(make_env):
    """Output after ^C that the profile does not know (another system's shell)
    is not redrawn with Ctrl-R: that key means something else there."""
    class OtherShell(FakeIol):
        async def interrupt(self, send):
            await send("^C\r\nuser@linux-host:~$ ")

    env = await make_env(OtherShell(setup=False, mode="privileged"))

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "console_not_idle"
    assert env.fake.received == ["\x03"]
    await env.settled()


@pytest.mark.asyncio
async def test_a_vyos_console_silent_at_its_sign_in_prompt_gets_one_return_and_no_ctrl_r(make_env):
    """#572: the login prompt was printed before this attachment and ^C gets no
    reply, so no line is active: one RETURN redraws the prompt and sign-in follows."""
    class Silent(FakeVyos):
        async def interrupt(self, send):
            return

    env = await make_env(Silent(banner=False), template="vyos", node_type="qemu")

    result = await env.run(["show vrrp"])

    assert (result.via, result.status) == ("headless", "succeeded"), result
    keys = "".join(env.fake.received)
    assert keys.startswith("\x03\rvyos\r") and "\x12" not in keys
    await env.settled()


@pytest.mark.asyncio
async def test_unknown_output_after_ctrl_r_is_refused_without_return(make_env):
    class Odd(FakeIol):
        async def redisplay(self, send):
            await send("\r\n?? something unknown\r\n")

    env = await make_env(Odd(setup=False, mode="privileged", silent_interrupt=True))

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "console_not_idle"
    assert env.fake.received == ["\x03", "\x12"]  # no RETURN
    await env.settled()


@pytest.mark.asyncio
async def test_a_late_answer_to_ctrl_c_counts_and_stops_the_silent_wake_sequence(make_env, monkeypatch):
    monkeypatch.setattr(lcc, "SILENT_WAKE_WAIT", 0.05)

    class Slow(FakeIol):
        async def interrupt(self, send):
            await asyncio.sleep(0.15)  # after the short wait, inside the settle window
            await send("\r\n?? late and unknown\r\n")

    env = await make_env(Slow(setup=False, mode="privileged"))

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "console_not_idle"
    assert env.fake.received == ["\x03"]  # neither Ctrl-R nor RETURN
    await env.settled()


@pytest.mark.asyncio
async def test_an_ended_ios_session_is_started_with_return_after_silent_wake_keys(make_env):
    """#572: after its exec timeout IOS printed its banner while nobody was attached;
    ^C and Ctrl-R get no reply, so one RETURN starts a session."""
    device = FakeIol(setup=False, mode="banner", silent_interrupt=True)
    env = await make_env(device)

    result = await env.run(["show vrrp"])

    assert (result.via, result.status) == ("headless", "succeeded"), result
    keys = "".join(device.received)
    assert keys.startswith("\x03\x12\renable\r")


# ---------------------------------------------------------------------------
# A sign-in prompt printed before the attachment, and slow sign-ins (#610)
# ---------------------------------------------------------------------------


def _keys(env):
    return "".join(env.fake.received)


@pytest.mark.parametrize("logout_screen,typed", [(False, "\x03\r"), (True, "")])
@pytest.mark.asyncio
async def test_a_live_vyos_sign_in_prompt_without_any_sign_in_is_login_required(make_env, logout_screen, typed):
    """#610: the live console redraws ``R1 login:`` one byte at a time after
    a silent ^C and one RETURN; with the sign-out screen still in the relay's
    tail no key is needed at all. No user name is ever typed."""
    fake = FakeVyos(banner=False, agetty=True, logout_screen=logout_screen)
    env = await make_env(fake, template="vyos-bare", node_type="qemu")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "login_required"
    assert refused.value.message == "The console is at a sign-in prompt and no console sign-in is saved for this node."
    assert _keys(env) == typed and env.fake.secrets == []
    await env.settled()


@pytest.mark.asyncio
async def test_a_slow_password_prompt_is_awaited_and_the_profile_defaults_sign_in(make_env, monkeypatch):
    """#610: ``login`` asks for the password well after the user name's echo.
    The run waits for it instead of sending wake keys into the sign-in."""
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    fake = FakeVyos(banner=False, agetty=True, password_delay=0.6)
    env = await make_env(fake, template="vyos", node_type="qemu")

    result = await env.run(["show vrrp"])

    assert (result.via, result.status, result.reason) == ("headless", "succeeded", None), result
    assert _keys(env).startswith("\x03\rvyos\rvyos\rset terminal length 0\r")
    assert _keys(env).count("\x03") == 1 and env.fake.secrets == ["vyos"]
    await env.settled()


@pytest.mark.asyncio
async def test_profile_defaults_rejected_after_the_pam_delay_end_in_login_failed_with_nothing_more_typed(
    make_env, monkeypatch,
):
    """#610: a rejected password is answered only after PAM's delay. The run
    waits for ``Login incorrect`` and the new sign-in prompt, then stops: no
    wake key, no second attempt."""
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    fake = FakeVyos(banner=False, agetty=True, password="Random-Pw-1", password_delay=0.3, reject_delay=1.2)
    env = await make_env(fake, template="vyos", node_type="qemu")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "login_failed"
    assert refused.value.message == (
        "The console rejected the sign-in or enable secret (saved, or the profile's defaults). "
        "Nothing more was typed."
    )
    await env.settled()
    assert _keys(env) == "\x03\rvyos\rvyos\r"
    assert env.fake.submitted == ["", "vyos"] and env.fake.secrets == ["vyos"]


@pytest.mark.parametrize("device_password,expected", [("Pw-Sl0w-610", "succeeded"), ("Other-Pw-9", "login_failed")])
@pytest.mark.asyncio
async def test_a_saved_sign_in_on_a_slow_console_never_leaks_its_password(
    make_env, cmd_env, audit_events, caplog, device_password, expected,
):
    caplog.set_level(logging.DEBUG)
    password = "Pw-Sl0w-610"
    fake = FakeVyos(banner=False, agetty=True, username="ops", password=device_password,
                    password_delay=0.6, reject_delay=1.2)
    env = await make_env(fake, template="vyos-bare", node_type="qemu")
    console_logins.set_login(LAB_ID, NODE_UUID, username="ops", password=password)

    if expected == "succeeded":
        result = await env.run(["show vrrp"])
        assert (result.via, result.status) == ("headless", "succeeded"), result
        assert password not in repr(result)
    else:
        with pytest.raises(lcc.ConsoleCommandError) as refused:
            await env.run(["show vrrp"])
        assert refused.value.reason == expected
        assert password not in repr(refused.value) and password not in str(refused.value.message)

    assert env.fake.secrets == [password] and env.fake.submitted == ["", "ops", *env.fake.submitted[2:]]
    await env.settled()
    written = [path for path in cmd_env.rglob("*") if path.is_file()]
    assert written and all(password.encode() not in path.read_bytes() for path in written)
    assert all(password not in repr(event) for event in audit_events)
    assert password not in repr(env.reports)
    assert password not in caplog.text


@pytest.mark.asyncio
async def test_a_redraw_that_pauses_after_ctrl_c_is_awaited_without_more_keys(make_env):
    """^C answered with a new line, and the prompt drawn a second later (agetty
    restarting): the run waits for it instead of judging the blank line."""
    class Restarting(FakeVyos):
        async def interrupt(self, send):
            await send("\r\n")
            await asyncio.sleep(1.0)
            await send("\r\r\nWelcome to VyOS - R1 ttyS0\r\n\r\nR1 login: ")

    env = await make_env(Restarting(banner=False), template="vyos-bare", node_type="qemu")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "login_required"
    assert _keys(env) == "\x03"
    await env.settled()


@pytest.mark.parametrize("logout_screen,typed", [(False, "\x03\rvyos\r"), (True, "vyos\r")])
@pytest.mark.asyncio
async def test_a_sign_in_step_left_unanswered_ends_the_run_without_wake_keys(
    make_env, monkeypatch, logout_screen, typed,
):
    """After the user name the console prints something unknown and stops:
    no ^C or RETURN follows into a sign-in in progress."""
    monkeypatch.setattr(lcc, "PREPARE_STEP_TIMEOUT", 1.0)

    class Stuck(FakeVyos):
        async def answer(self, line, send):
            if self.mode == "login" and line:
                await send("pam: something unexpected\r\n")
                return
            await super().answer(line, send)

    env = await make_env(Stuck(banner=False, agetty=True, logout_screen=logout_screen), template="vyos",
                         node_type="qemu")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "console_not_idle"
    assert refused.value.message == (
        "After the sign-in or enable step the console's last line is not a prompt it recognizes. "
        "Nothing more was typed."
    )
    assert _keys(env) == typed and env.fake.secrets == []
    await env.settled()


@pytest.mark.parametrize("secret,expected", [(None, "privilege_required"), ("En-1", "succeeded")])
@pytest.mark.asyncio
async def test_a_slow_enable_password_prompt_is_awaited_without_wake_keys(make_env, secret, expected):
    """``enable`` asks for its secret late (slow AAA): no ^C or RETURN goes into
    that prompt while it is being drawn."""
    fake = FakeIol(setup=False, enable_secret="En-1", password_delay=0.6)
    env = await make_env(fake)
    if secret:
        console_logins.set_login(LAB_ID, NODE_UUID, enable_secret=secret)

    if expected == "succeeded":
        result = await env.run(["show vrrp"])
        assert result.status == "succeeded", result
        assert env.fake.secrets == ["En-1"]
        assert _keys(env).startswith("\x03enable\rEn-1\rterminal length 0\r")
    else:
        with pytest.raises(lcc.ConsoleCommandError) as refused:
            await env.run(["show vrrp"])
        assert refused.value.reason == expected
        await env.settled()
        assert _keys(env) == "\x03enable\r" and env.fake.secrets == []
    await env.settled()


# ---------------------------------------------------------------------------
# After a rejected sign-in: ^C ends login(1) and agetty redraws (#618)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_saved_sign_in_after_a_rejected_one_signs_in_once_agetty_redraws(
    make_env, cmd_env, monkeypatch, audit_events, caplog,
):
    """#618, as reproduced live: the profile's defaults are rejected, a sign-in
    is saved, and the next run's ^C is echoed and ends login(1). The run waits
    for agetty's prompt instead of judging the echo, then signs in."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    password = "Pw-618-Saved"
    fake = FakeVyos(banner=False, agetty=True, password=password, password_delay=0.6, reject_delay=3.0)
    env = await make_env(fake, template="vyos", node_type="qemu")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])
    assert refused.value.reason == "login_failed"
    await env.settled()
    assert _keys(env) == "\x03\rvyos\rvyos\r" and env.fake.login1

    before = len(env.fake.received)
    console_logins.set_login(LAB_ID, NODE_UUID, username="vyos", password=password)
    result = await env.run(["show vrrp"])

    assert (result.via, result.status, result.reason) == ("headless", "succeeded", None), result
    assert "".join(env.fake.received[before:]) == (
        f"\x03vyos\r{password}\rset terminal length 0\rshow vrrp\rset terminal length 24\r"
    )
    assert env.fake.secrets == ["vyos", password]
    await env.settled()
    written = [path for path in cmd_env.rglob("*") if path.is_file()]
    assert written and all(password.encode() not in path.read_bytes() for path in written)
    assert all(password not in repr(event) for event in audit_events)
    assert password not in repr(env.reports) and password not in repr(result) and password not in caplog.text


@pytest.mark.asyncio
async def test_after_a_rejected_sign_in_without_a_saved_one_the_defaults_are_tried_once(make_env, monkeypatch):
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    fake = FakeVyos(banner=False, agetty=True, after_failure=True, password="Random-Pw-618", reject_delay=1.0)
    env = await make_env(fake, template="vyos", node_type="qemu")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "login_failed"
    await env.settled()
    assert _keys(env) == "\x03vyos\rvyos\r"
    assert env.fake.submitted == ["vyos"] and env.fake.secrets == ["vyos"]


@pytest.mark.asyncio
async def test_a_ctrl_c_echo_with_no_redraw_is_refused_after_the_wake_wait_with_nothing_more_typed(
    make_env, monkeypatch,
):
    """#618: the echo of ^C is no prompt, so the run waits for the redraw; when
    none comes the echo still counts as ^C's answer: no RETURN follows."""
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    fake = FakeVyos(banner=False, agetty=True, after_failure=True, redraw_delay=None)
    env = await make_env(fake, template="vyos", node_type="qemu")
    console_logins.set_login(LAB_ID, NODE_UUID, username="vyos", password="Pw-1")
    loop = asyncio.get_running_loop()

    started = loop.time()
    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])
    elapsed = loop.time() - started

    assert refused.value.reason == "console_not_idle"
    assert refused.value.message == "The console did not show a prompt it recognizes after the wake keys."
    assert lcc.WAKE_REDRAW_WAIT <= elapsed < lcc.WAKE_REDRAW_WAIT + 1.5
    await env.settled()
    assert _keys(env) == "\x03" and env.fake.secrets == []


@pytest.mark.asyncio
async def test_a_password_prompt_after_the_ctrl_c_echo_gets_no_secret(make_env, monkeypatch):
    """#618: the wait after the echo only lets a prompt arrive; a ``Password:``
    the run did not cause by typing a user name is still refused."""
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)

    class PasswordAfterEcho(FakeVyos):
        async def _agetty(self, send):
            self.restarting, self.mode = False, "password"
            await send("\r\n" + self.prompt())

    fake = PasswordAfterEcho(banner=False, agetty=True, after_failure=True, password="Pw-1")
    env = await make_env(fake, template="vyos", node_type="qemu")
    console_logins.set_login(LAB_ID, NODE_UUID, username="vyos", password="Pw-1")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "console_not_idle"
    assert refused.value.message == "The console asks for a password and it is not clear what for. Nothing was typed."
    await env.settled()
    assert _keys(env) == "\x03" and env.fake.secrets == []


@pytest.mark.asyncio
async def test_after_a_rejected_sign_in_without_any_sign_in_or_defaults_is_login_required(
    make_env, cmd_env, monkeypatch,
):
    """#618 on the shipped VyOS profile without its ``defaults``: agetty's
    prompt after the echo is refused before anything more is typed."""
    text = (SHIPPED_PROFILES / "vyos.yml").read_text()
    defaults = "defaults: {username: vyos, password: vyos}\n"
    assert text.count(defaults) == 1
    profiles = cmd_env / "shipped-without-defaults"
    profiles.mkdir()
    (profiles / "vyos.yml").write_text(text.replace(defaults, ""))
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", profiles)
    fake = FakeVyos(banner=False, agetty=True, after_failure=True, password="Pw-1")
    env = await make_env(fake, template="vyos", node_type="qemu")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "login_required"
    await env.settled()
    assert _keys(env) == "\x03" and env.fake.secrets == []


class _LogsAfterPrompt(FakeIol):
    """IOS without ``logging synchronous``: a log line right after the
    privileged prompt (once), or already on screen when the run attaches."""

    def __init__(self, *, on_attach: bool = False, **kwargs):
        super().__init__(**kwargs)
        self.on_attach = on_attach
        self.logged = False

    async def on_connect(self, send):
        if self.on_attach:
            self.logged = True
            await send("\r\nRouter#" + IOS_CONFIG_LOG)

    async def answer(self, line, send):
        await super().answer(line, send)
        if self.mode == "privileged" and not self.logged:
            self.logged = True
            await asyncio.sleep(0.05)
            await send(IOS_CONFIG_LOG)


@pytest.mark.parametrize(
    "make_fake,saved,keys",
    [
        # After the sign-in's password.
        (lambda: _LogsAfterPrompt(setup=False, console_login=("admin", "Pw-1"), silent_interrupt=True),
         ("admin", "Pw-1"), "\x03\x12\radmin\rPw-1\r\x12terminal length 0\r"),
        # After enable.
        (lambda: _LogsAfterPrompt(setup=False, silent_interrupt=True), None, "\x03\x12enable\r\x12terminal length 0\r"),
        # Already on screen at attach.
        (lambda: _LogsAfterPrompt(setup=False, mode="privileged", silent_interrupt=True, on_attach=True), None,
         "\x12terminal length 0\r"),
    ],
)
@pytest.mark.asyncio
async def test_a_log_line_after_the_prompt_is_seen_through_and_the_prompt_redrawn(make_env, make_fake, saved, keys):
    """A log line printed after a prompt the profile knows does not hide it:
    the run redraws the idle prompt with Ctrl-R and goes on at once, after a
    sign-in or enable step too (Ctrl-R only redraws the line)."""
    env = await make_env(make_fake())
    if saved:
        console_logins.set_login(LAB_ID, NODE_UUID, username=saved[0], password=saved[1])
    loop = asyncio.get_running_loop()
    started = loop.time()

    result = await env.run(["show vrrp"])

    assert (result.status, result.reason) == ("succeeded", None), result
    assert _keys(env).startswith(keys)
    # A redraw should continue without waiting out the sign-in step timeout.
    assert loop.time() - started < (8.0 if keys.startswith("\x03") else 2.0)
    await env.settled()


@pytest.mark.asyncio
async def test_a_log_line_after_the_prompt_of_an_ios_sign_in_is_redrawn_at_once_on_the_shipped_profile(
    make_env, monkeypatch,
):
    """The shipped IOS profile with the production step timeout: a log line
    (%SEC_LOGIN, PRIV_AUTH) after ``Router#`` that follows the password is
    redrawn with Ctrl-R at once, not after the step timeout."""
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    monkeypatch.setattr(lcc, "SILENT_WAKE_WAIT", SHIPPED_SILENT_WAKE_WAIT)
    assert lcc.PREPARE_STEP_TIMEOUT == 15.0
    env = await make_env(_LogsAfterPrompt(setup=False, console_login=("admin", "Pw-1"), silent_interrupt=True))
    console_logins.set_login(LAB_ID, NODE_UUID, username="admin", password="Pw-1")
    loop = asyncio.get_running_loop()
    started = loop.time()

    result = await env.run(["show vrrp"])

    assert (result.status, result.reason) == ("succeeded", None), result
    assert _keys(env).startswith("\x03\x12\radmin\rPw-1\r\x12terminal length 0\r")
    # ^C and Ctrl-R wait 2 s each for an answer; the step timeout is 15 s.
    assert loop.time() - started < 8.0
    await env.settled()


class _LogsAfterEveryPrompt(FakeIol):
    """IOS without ``logging synchronous``: a log line prints after every
    prompt, while the run's commands run (#616)."""

    async def answer(self, line, send):
        await super().answer(line, send)
        if self.mode == "privileged":
            await asyncio.sleep(0.05)
            await send(IOS_CONFIG_LOG)


@pytest.mark.asyncio
async def test_log_lines_after_every_command_s_prompt_complete_a_run_on_the_shipped_profile(
    make_env, monkeypatch,
):
    """#616: a log line after each command's prompt does not time the run out.
    The command loop sees the prompt through the log lines, so the run
    completes promptly with every command's output, and the log lines stay in
    the result (redacted), while the prompt itself does not."""
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    env = await make_env(_LogsAfterEveryPrompt(setup=False, mode="privileged"))
    loop = asyncio.get_running_loop()
    started = loop.time()

    result = await env.run(["show vrrp", "show running-config"])

    assert (result.status, result.reason) == ("succeeded", None), result
    assert [output.command for output in result.outputs] == ["show vrrp", "show running-config"]
    assert "State is Master" in result.outputs[0].output and "%SYS-5-CONFIG_I" in result.outputs[0].output
    assert "Building configuration" in result.outputs[1].output
    assert all("Router#" not in output.output for output in result.outputs)
    assert result.prompt == "Router#"
    # The shipped step timeout is 110 s: the run must not wait it out.
    assert loop.time() - started < 30.0
    await env.settled()


class _LogInsideOutput(FakeIol):
    """A log line the device prints in the middle of a command's output,
    before its prompt."""

    async def answer(self, line, send):
        if line == "show vrrp":
            await self.emit(send, IOL_VRRP[:4])
            await send(IOS_CONFIG_LOG)
            await self.emit(send, IOL_VRRP[4:])
            await send(self.prompt())
            return
        await super().answer(line, send)


@pytest.mark.asyncio
async def test_a_log_line_inside_a_command_s_output_stays_part_of_it(make_env):
    """#616: a log line inside a command's output, before its prompt, is not
    read as the end: the run waits for the prompt and the log line stays part
    of the output."""
    env = await make_env(_LogInsideOutput(setup=False, mode="privileged"))

    result = await env.run(["show vrrp"])

    assert (result.status, result.reason) == ("succeeded", None), result
    output = result.outputs[0].output
    assert "Ethernet0/0 - Group 1" in output and "Preemption enabled" in output
    assert "%SYS-5-CONFIG_I" in output
    assert output.index("%SYS-5-CONFIG_I") < output.index("Preemption enabled")
    await env.settled()


class _LogsAfterVyosPrompt(FakeVyos):
    """An asynchronous log line printed after the operational prompt."""

    async def answer(self, line, send):
        await super().answer(line, send)
        if self.mode == "op":
            await asyncio.sleep(0.05)
            await send(IOS_CONFIG_LOG)


@pytest.mark.asyncio
async def test_a_log_line_after_the_vyos_prompt_counts_as_its_prompt(make_env):
    """#616 on VyOS: the same rule applies to its prompt — a log line printed
    after it does not time the run out, and the output is intact."""
    env = await make_env(_LogsAfterVyosPrompt(banner=True), template="vyos", node_type="qemu")

    result = await env.run(["show vrrp"])

    assert (result.status, result.reason) == ("succeeded", None), result
    assert "MASTER" in result.outputs[0].output
    assert result.prompt == "vyos@R1:~$"
    await env.settled()


@pytest.mark.asyncio
async def test_a_line_the_profile_does_not_know_after_the_prompt_still_times_out(make_env):
    """#616: only log-format lines are seen through. On a profile without a
    redisplay key (VyOS), anything else the device prints after the prompt
    keeps the read waiting out its step timeout; IOS redraws such a line with
    the bounded redisplay key instead."""

    class _StrayLine(FakeVyos):
        async def answer(self, line, send):
            await super().answer(line, send)
            if self.mode == "op" and line == "show vrrp":
                await asyncio.sleep(0.05)
                await send("\r\nsome line the profile does not know\r\n")

    env = await make_env(_StrayLine(banner=True), template="vyos", node_type="qemu")

    result = await env.run(["show vrrp"])

    assert (result.status, result.reason) == ("failed", "prompt_timeout"), result
    await env.settled()


@pytest.mark.asyncio
async def test_a_banner_after_a_sign_in_step_gets_no_return(make_env, monkeypatch):
    """After the user name the console shows the IOS post-boot banner and stops.
    RETURN there is the banner's own wake key, but here it would submit a line
    of the sign-in this run started: the run ends instead."""
    monkeypatch.setattr(lcc, "PREPARE_STEP_TIMEOUT", 1.0)

    class Banner(FakeIol):
        async def answer(self, line, send):
            if self.mode == "console_user" and line:
                await send(IOL_BANNER_TEXT)
                return
            await super().answer(line, send)

    env = await make_env(Banner(setup=False, console_login=("admin", "Pw-1")))
    console_logins.set_login(LAB_ID, NODE_UUID, username="admin", password="Pw-1")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "console_not_idle"
    await env.settled()
    assert _keys(env) == "\x03\x12\radmin\r" and env.fake.secrets == []


@pytest.mark.asyncio
async def test_an_enable_left_unanswered_gets_no_wake_key(make_env, monkeypatch):
    """After ``enable`` the console prints something unknown and stops: a
    password prompt may still be coming, so no ^C or RETURN follows."""
    monkeypatch.setattr(lcc, "PREPARE_STEP_TIMEOUT", 1.0)

    class Stuck(FakeIol):
        async def on_connect(self, send):
            await send("\r\nRouter>")

        async def answer(self, line, send):
            if line == "enable":
                await send("AAA: contacting server")
                return
            await super().answer(line, send)

    env = await make_env(Stuck(setup=False, enable_secret="En-1"))
    console_logins.set_login(LAB_ID, NODE_UUID, enable_secret="En-1")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "console_not_idle"
    assert "enable step" in refused.value.message
    assert _keys(env) == "enable\r" and env.fake.secrets == []
    await env.settled()


@pytest.mark.asyncio
async def test_a_boot_banner_and_a_log_line_after_the_user_name_get_no_return_on_the_shipped_ios_profile(
    make_env, monkeypatch,
):
    """The shipped IOS profile answers ``Press RETURN to get started!`` with
    RETURN. After the user name that banner, with a log line printed after
    it as IOS boots, is waited past: RETURN would submit a line of the
    sign-in this run started."""
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    monkeypatch.setattr(lcc, "PREPARE_STEP_TIMEOUT", 1.0)

    class Booting(FakeIol):
        async def answer(self, line, send):
            if self.mode == "console_user" and line:
                await send(IOL_BANNER_TEXT + IOS_CONFIG_LOG)
                return
            await super().answer(line, send)

    env = await make_env(Booting(setup=False, console_login=("admin", "Pw-1")))
    console_logins.set_login(LAB_ID, NODE_UUID, username="admin", password="Pw-1")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    await env.settled()
    assert _keys(env) == "\x03\x12\radmin\r" and env.fake.secrets == []
    assert refused.value.reason == "console_not_idle"
    assert refused.value.message == (
        "After the sign-in or enable step the console's last line is not a prompt it recognizes. "
        "Nothing more was typed."
    )


@pytest.mark.asyncio
async def test_user_exec_behind_a_log_line_after_the_sign_in_still_gets_enable(make_env):
    """A sign-in that lands at user EXEC with a log line after its prompt:
    the run goes on with ``enable`` as at the prompt itself."""

    class UserExec(FakeIol):
        async def answer(self, line, send):
            if self.mode == "console_password" and (self.login_name, line) == self.console_login:
                self.mode = "exec"
                await send(self.prompt() + IOS_CONFIG_LOG)
                return
            await super().answer(line, send)

    env = await make_env(UserExec(setup=False, console_login=("admin", "Pw-1")))
    console_logins.set_login(LAB_ID, NODE_UUID, username="admin", password="Pw-1")

    result = await env.run(["show vrrp"])

    assert (result.status, result.reason) == ("succeeded", None), result
    assert _keys(env).startswith("\x03\x12\radmin\rPw-1\renable\r")
    await env.settled()


class _LogBeforeSlowPrompt(FakeIol):
    """A secret the device accepts, then a log line, then the prompt only
    after a pause longer than the settle time (slow AAA)."""

    async def answer(self, line, send):
        accepted = (
            (self.mode == "console_password" and (self.login_name, line) == self.console_login)
            or (self.mode == "enable_password" and line == self.enable_secret)
        )
        if not accepted:
            await super().answer(line, send)
            return
        self.mode = "privileged"
        await send(IOS_CONFIG_LOG)
        await asyncio.sleep(1.0)
        await send(self.prompt())


@pytest.mark.parametrize(
    "make_fake,saved,secret,keys",
    [
        # The sign-in's password.
        (lambda: _LogBeforeSlowPrompt(setup=False, console_login=("admin", "Pw-1")),
         {"username": "admin", "password": "Pw-1"}, "Pw-1", "\x03\x12\radmin\rPw-1\rterminal length 0\r"),
        # The enable secret.
        (lambda: _LogBeforeSlowPrompt(setup=False, enable_secret="En-1"),
         {"enable_secret": "En-1"}, "En-1", "\x03enable\rEn-1\rterminal length 0\r"),
    ],
)
@pytest.mark.asyncio
async def test_a_log_line_before_a_slow_prompt_after_a_secret_is_not_a_rejection(
    make_env, make_fake, saved, secret, keys,
):
    """The ``Password:`` line the secret was typed at stays on screen behind
    a log line until the slow prompt comes. It is not the device asking
    again: the run waits for the prompt instead of reporting login_failed."""
    env = await make_env(make_fake())
    console_logins.set_login(LAB_ID, NODE_UUID, **saved)

    result = await env.run(["show vrrp"])

    assert (result.status, result.reason) == ("succeeded", None), result
    assert _keys(env).startswith(keys)
    assert env.fake.secrets == [secret]
    await env.settled()


class _VyosBannerBeforeSlowShell(FakeVyos):
    """A post-login banner (motd) holding ``banner`` lines, then the shell's
    prompt only after a pause longer than the settle time."""

    def __init__(self, *, banner_lines, **kwargs):
        super().__init__(**kwargs)
        self.banner_lines = banner_lines

    async def answer(self, line, send):
        if self.mode == "password" and (self.login_name, line) == (self.username, self.password):
            self.mode = "op"
            await send("Welcome to VyOS!\r\n" + "".join(text + "\r\n" for text in self.banner_lines))
            await asyncio.sleep(1.0)
            await send(self.prompt())
            return
        await super().answer(line, send)


@pytest.mark.parametrize(
    "banner_lines",
    [
        # Looks like configuration mode: its config_exit (`exit`) must not follow the password.
        ["vyos@R1# ", "Dec  3 10:00:00: x"],
        # Looks like the idle prompt: its redraw (^C) must not follow the password.
        ["vyos@R1:~$ ", "Dec  3 10:00:00: x"],
    ],
)
@pytest.mark.asyncio
async def test_a_post_login_banner_with_a_prompt_and_a_log_line_gets_no_key_on_the_shipped_vyos_profile(
    make_env, monkeypatch, banner_lines,
):
    """After the password a banner line that the shipped VyOS profile reads
    as a prompt, then a log-format line, then a slow shell: nothing is typed
    until the shell draws its own prompt."""
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    env = await make_env(_VyosBannerBeforeSlowShell(banner_lines=banner_lines), template="vyos", node_type="qemu")

    result = await env.run(["show vrrp"])

    assert (result.via, result.status, result.reason) == ("headless", "succeeded", None), result
    assert _keys(env).startswith("vyos\rvyos\rset terminal length 0\r")
    assert env.fake.secrets == ["vyos"] and "exit" not in env.fake.submitted
    await env.settled()


@pytest.mark.parametrize("log", [False, True])
@pytest.mark.asyncio
async def test_a_pager_is_unexpected_paging_with_or_without_a_log_line_after_it(make_env, log):
    """A console left at ``--More--`` refuses with the same reason whether or
    not a log line printed after it, with nothing typed."""

    class Paging(FakeIol):
        async def on_connect(self, send):
            await send("\r\n -- More -- " + (IOS_CONFIG_LOG if log else ""))

    env = await make_env(Paging(setup=False, mode="pager"))

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "unexpected_paging"
    await env.settled()
    assert _keys(env) == ""


@pytest.mark.parametrize(
    "saved,expected,keys",
    [
        (None, "login_required", "\x03\x12\r"),
        (("admin", "Pw-1"), "succeeded", "\x03\x12\radmin\rPw-1\rterminal length 0\r"),
        (("admin", "Wrong-1"), "login_failed", "\x03\x12\radmin\rWrong-1\r"),
    ],
)
@pytest.mark.asyncio
async def test_an_ios_console_sign_in_at_username_and_password(make_env, saved, expected, keys):
    """The IOS equivalent: a ``login local`` console line waits at ``Username:``
    printed before the attachment; AAA is slow to ask for the password and to
    reject it."""
    fake = FakeIol(setup=False, console_login=("admin", "Pw-1"), password_delay=0.6, reject_delay=1.2)
    env = await make_env(fake)
    if saved:
        console_logins.set_login(LAB_ID, NODE_UUID, username=saved[0], password=saved[1])

    if expected == "succeeded":
        result = await env.run(["show vrrp"])
        assert (result.status, result.reason) == ("succeeded", None), result
        assert env.fake.secrets == ["Pw-1"]
    else:
        with pytest.raises(lcc.ConsoleCommandError) as refused:
            await env.run(["show vrrp"])
        assert refused.value.reason == expected
    await env.settled()
    assert _keys(env).startswith(keys)
    if expected != "succeeded":
        assert _keys(env) == keys


@pytest.mark.asyncio
async def test_a_shared_run_while_recording_reads_back_redacted_through_read_recording(make_env, monkeypatch):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await asyncio.sleep(0.3)
    session.start_recording()

    result = await env.run(["show running-config"])

    session.stop_recording()
    assert (result.via, result.status) == ("shared", "succeeded")
    log = next(path for path in (lab_recordings_dir(env.lab_file, LAB_ID) / str(NODE_ID)).iterdir()
               if path.suffix == ".log")
    assert "$9$" in log.read_text()  # the stored recording keeps what the console showed

    async def rest(request, credential, method, path, **kwargs):
        return {"data": {"text": log.read_text(), "truncated": False}}

    monkeypatch.setattr(mcp_tools, "_rest", rest)
    monkeypatch.setattr(mcp_tools, "_filename", lambda principal, lab: EVENT_KEY)
    read = await mcp_tools._read_recording(None, SimpleNamespace(user=ADMIN), None, SimpleNamespace(
        lab=EVENT_KEY, recording_id=f"{NODE_ID}--{log.with_suffix('.cast').name}", offset=0, limit=20000,
    ))

    assert "enable secret [redacted]" in read["text"] and "$9$" not in read["text"]


def test_console_logins_store_fields_and_report_only_which_are_set(cmd_env):
    assert console_logins.get_login(LAB_ID, NODE_UUID) is None
    console_logins.set_login(LAB_ID, NODE_UUID, username="ops", password="pw-1")
    console_logins.set_login(LAB_ID, NODE_UUID, enable_secret="en-1")
    assert console_logins.get_login(LAB_ID, NODE_UUID) == {"username": "ops", "password": "pw-1", "enable_secret": "en-1"}
    console_logins.set_login(LAB_ID, NODE_UUID, password="")
    assert console_logins.has_login(LAB_ID, NODE_UUID) == {"username": True, "password": False, "enable_secret": True}
    assert "en-1" not in repr(console_logins.has_login(LAB_ID, NODE_UUID))
    with pytest.raises(ValueError):
        console_logins.set_login(LAB_ID, NODE_UUID, password="two\rlines")
    with pytest.raises(ValueError):
        console_logins.set_login("lab:1", NODE_UUID, username="ops")
    console_logins.clear_login(LAB_ID, NODE_UUID)
    assert console_logins.get_login(LAB_ID, NODE_UUID) is None
    assert console_logins.has_login(LAB_ID, NODE_UUID) == {"username": False, "password": False, "enable_secret": False}
    console_logins.clear_login(LAB_ID, NODE_UUID)  # idempotent


def test_console_passwords_share_the_signin_record_and_stay_out_of_its_flags(cmd_env):
    console_logins.set_login(LAB_ID, NODE_UUID, username="ops", password="pw-1")

    console_logins.set_console_passwords(LAB_ID, NODE_UUID, vnc_password="vnc-1", rdp_password="rdp-1")

    assert console_logins.get_login(LAB_ID, NODE_UUID) == {
        "username": "ops", "password": "pw-1", "vnc_password": "vnc-1", "rdp_password": "rdp-1",
    }
    assert console_logins.has_login(LAB_ID, NODE_UUID) == {"username": True, "password": True, "enable_secret": False}


def test_clearing_the_signin_keeps_the_console_passwords(cmd_env):
    console_logins.set_login(LAB_ID, NODE_UUID, username="ops", password="pw-1")
    console_logins.set_console_passwords(LAB_ID, NODE_UUID, rdp_password="rdp-1")

    console_logins.clear_login(LAB_ID, NODE_UUID)

    assert console_logins.get_login(LAB_ID, NODE_UUID) == {"rdp_password": "rdp-1"}


def test_forgetting_a_node_drops_the_signin_and_the_console_passwords(cmd_env):
    console_logins.set_login(LAB_ID, NODE_UUID, username="ops", password="pw-1")
    console_logins.set_console_passwords(LAB_ID, NODE_UUID, vnc_password="vnc-1")

    console_logins.forget_node(LAB_ID, NODE_UUID)

    assert console_logins.get_login(LAB_ID, NODE_UUID) is None


def test_console_passwords_follow_the_signin_value_rules(cmd_env):
    with pytest.raises(ValueError):
        console_logins.set_console_passwords(LAB_ID, NODE_UUID, vnc_password="two\nlines")
    assert console_logins.get_login(LAB_ID, NODE_UUID) is None

    console_logins.set_console_passwords(LAB_ID, NODE_UUID, vnc_password="vnc-1", rdp_password="rdp-1")
    console_logins.set_console_passwords(LAB_ID, NODE_UUID, vnc_password="")

    assert console_logins.get_login(LAB_ID, NODE_UUID) == {"rdp_password": "rdp-1"}


# ---------------------------------------------------------------------------
# Shared console
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_relay_runs_on_the_users_console_drops_their_keys_and_releases(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    env.fake.pause["show vrrp"] = 0.8
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await asyncio.sleep(0.3)
    head = ws_hub.head_seq(EVENT_KEY)

    task = asyncio.create_task(env.run(["show vrrp"]))
    assert await until(lambda: "show vrrp" in env.fake.submitted)
    assert session.console_busy
    await viewer.type("reload\r")       # dropped while the run holds the input
    result = await task

    assert (result.via, result.status) == ("shared", "succeeded")
    assert "State is Master" in result.outputs[0].output
    assert "reload" not in "".join(env.fake.received)
    assert not session.console_busy and not session.endpoint_busy
    assert "State is Master" in viewer.seen  # the user watched the run
    assert await until(lambda: len(lease_events(head)) == 2)
    taken, released = lease_events(head)
    assert taken == {
        "node_id": NODE_ID, "console": "primary", "owner": "assistant", "active": True, "lease_id": taken["lease_id"],
    }
    assert taken["lease_id"]
    assert released == {**taken, "active": False}
    await viewer.type("show vrrp\r")    # input is the user's again
    assert await until(lambda: env.fake.submitted.count("show vrrp") == 2)
    assert not env.recorder._sessions[session.session_id].headless


@pytest.mark.asyncio
async def test_half_typed_line_on_the_users_console_is_refused_untouched(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await viewer.type("sh")
    await viewer.wait_for("Router#sh")
    await asyncio.sleep(0.3)
    received = list(env.fake.received)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "user_typing"
    assert env.fake.received == received
    assert not session.console_busy


@pytest.mark.asyncio
async def test_unsent_input_on_the_users_console_is_refused(make_env):
    env = await make_env(FakeIol(setup=False, mode="exec", enable_secret="x"))
    session, viewer = await env.browser()
    await viewer.type("enable\r")
    await viewer.wait_for("Password:")
    await viewer.type("abc")            # no echo at a password prompt
    assert await until(lambda: session.console_input_pending)
    head = ws_hub.head_seq(EVENT_KEY)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "user_typing"
    assert env.fake.typed == "abc" and env.fake.secrets == []
    assert not session.console_busy and lease_events(head) == []


@pytest.mark.asyncio
async def test_a_shared_console_in_configuration_mode_is_refused_untouched(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    session, viewer = await env.browser()
    await viewer.type("configure terminal\r")
    await viewer.wait_for("Router(config)#")
    await asyncio.sleep(0.3)
    received = list(env.fake.received)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "user_busy"
    assert env.fake.received == received and env.fake.mode == "config"
    assert not session.console_busy


@pytest.mark.asyncio
async def test_a_log_line_after_the_users_partial_input_does_not_hide_it(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await viewer.type("sh")
    await viewer.wait_for("Router#sh")
    await env.fake.log("*Mar  1 00:00:01.000: %LINK-3-UPDOWN: Interface Ethernet0/1, changed state to up")
    await viewer.wait_for("UPDOWN")
    await asyncio.sleep(0.3)
    assert not session.console_input_pending  # the log line cleared the old marker
    received = list(env.fake.received)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "user_typing"
    assert env.fake.received == received and env.fake.typed == "sh"  # no ^C discarded it
    assert not session.console_busy


@pytest.mark.asyncio
async def test_an_enable_password_prompt_this_run_did_not_cause_gets_no_secret(make_env):
    env = await make_env(FakeIol(setup=False, mode="exec", enable_secret="En-1"))
    console_logins.set_login(LAB_ID, NODE_UUID, username="admin", password="Pw-1", enable_secret="En-1")
    _session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router>")
    await viewer.type("enable\r")
    await viewer.wait_for("Password:")
    await asyncio.sleep(0.3)
    received = list(env.fake.received)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "privilege_required"
    assert env.fake.received == received and env.fake.secrets == []


@pytest.mark.asyncio
async def test_an_enable_prompt_of_a_device_reached_from_the_console_never_gets_the_enable_secret(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    console_logins.set_login(LAB_ID, NODE_UUID, username="admin", password="Pw-1", enable_secret="En-1")
    _session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await viewer.type("telnet 10.0.0.2\r")
    await viewer.wait_for("Password:")
    await viewer.type("r2\r")
    await viewer.wait_for("R2>")
    await viewer.type("enable\r")
    assert await until(lambda: env.fake.mode == "remote_enable")
    await asyncio.sleep(0.3)
    received = list(env.fake.received)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "privilege_required"
    assert env.fake.received == received and env.fake.secrets == ["r2"]  # only what the user typed


@pytest.mark.asyncio
async def test_a_shared_console_at_user_exec_is_refused_without_typing_enable(make_env):
    env = await make_env(FakeIol(setup=False, mode="exec"))
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router>")
    await asyncio.sleep(0.3)
    received = list(env.fake.received)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "privilege_required"
    assert refused.value.message == (
        "Your console is not in privileged mode; enter enable yourself or close the console so the assistant can "
        "sign in headlessly."
    )
    assert env.fake.received == received and env.fake.mode == "exec" and not session.console_busy


@pytest.mark.parametrize("remote_login", [False, True])
@pytest.mark.asyncio
async def test_a_session_opened_to_another_device_never_gets_the_saved_sign_in(make_env, remote_login):
    env = await make_env(FakeIol(setup=False, mode="privileged", remote_login=remote_login))
    console_logins.set_login(LAB_ID, NODE_UUID, username="admin", password="Pw-1", enable_secret="En-1")
    _session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await viewer.type("telnet 10.0.0.2\r")
    await viewer.wait_for("Username:" if remote_login else "Password:")
    await asyncio.sleep(0.3)
    received = list(env.fake.received)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "privilege_required"
    assert env.fake.received == received and env.fake.secrets == []


class _NestedLoginScreen(FakeVyos):
    """The console was left inside a session to another device: that device's
    sign-in prompt is the one shown on attach (or redrawn by the wake keys)."""

    def __init__(self, *, after_wake: bool = False, **kwargs):
        super().__init__(**kwargs)
        self.after_wake = after_wake

    async def on_connect(self, send) -> None:
        if self.after_wake:
            await send("\r\nTrying 10.0.0.2 ... Open\r\n\r\nConnection closed by foreign host.\r\n")
        else:
            await send("\r\nTrying 10.0.0.2 ... Open\r\n\r\nother login: ")

    async def interrupt(self, send) -> None:
        await send("\r\nother login: ")


@pytest.mark.asyncio
async def test_a_sign_in_prompt_for_another_host_gets_nothing_typed(make_env):
    """#619: the console was left inside a session to another device and its
    sign-in prompt is the one shown. A fresh headless tail holds no command
    that opened the session, so the prompt's host is the check that remains:
    the saved sign-in is never typed at another host's prompt."""
    env = await make_env(_NestedLoginScreen(banner=False), template="vyos", node_type="qemu")
    console_logins.set_login(LAB_ID, NODE_UUID, username="vyos", password="Pw-1")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "console_not_idle"
    assert "does not name this node" in refused.value.message
    assert env.fake.received == [] and env.fake.secrets == []
    await env.settled()


@pytest.mark.asyncio
async def test_a_redrawn_sign_in_prompt_for_another_host_gets_no_secret(make_env):
    """#619: the wake keys redraw the other device's sign-in prompt, the reach
    the #572 wake sequence had. The host check refuses it after the wake keys:
    no user name, no secret."""
    env = await make_env(_NestedLoginScreen(banner=False, after_wake=True), template="vyos", node_type="qemu")
    console_logins.set_login(LAB_ID, NODE_UUID, username="vyos", password="Pw-1")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "console_not_idle"
    assert "".join(env.fake.received) == "\x03" and env.fake.secrets == []
    await env.settled()


@pytest.mark.asyncio
async def test_the_node_s_own_sign_in_prompt_still_signs_in(make_env):
    """#619: a saved sign-in at the node's own sign-in prompt — its host names
    the node — still signs in."""
    env = await make_env(FakeVyos(banner=True, username="ops", password="Pw-1"), template="vyos", node_type="qemu")
    console_logins.set_login(LAB_ID, NODE_UUID, username="ops", password="Pw-1")

    result = await env.run(["show vrrp"])

    assert (result.status, result.reason) == ("succeeded", None), result
    assert env.fake.secrets == ["Pw-1"] and env.fake.login_name == "ops"
    await env.settled()


@pytest.mark.parametrize(
    "make_fake,template,node_type,shown",
    [
        (lambda: FakeVyos(banner=True), "vyos", "qemu", "R1 login:"),
        (lambda: FakeIol(setup=True), "iol", "iol", "[yes/no]:"),
    ],
)
@pytest.mark.asyncio
async def test_a_shared_console_not_at_its_idle_prompt_gets_no_keystroke(make_env, make_fake, template, node_type, shown):
    env = await make_env(make_fake(), template=template, node_type=node_type)
    session, viewer = await env.browser()
    await viewer.wait_for(shown)
    await asyncio.sleep(0.3)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "privilege_required"
    assert env.fake.received == [] and not session.console_busy


def test_a_password_prompt_is_answered_only_from_its_own_flow_and_never_for_another_device():
    profile = console_profiles.load_profile_text(IOS_PROFILE.lstrip("\n"), source="test")
    definition = console_profiles.build_command_definition(profile, ["show vrrp"], definition_id="probe")
    prepare = lcc._Prepare(profile, definition, {"username": "admin", "password": "Pw-1", "enable_secret": "En-1"})

    def console(text):
        return SimpleNamespace(console_tail=text)

    # The sign-in flow, from the saved user name at the node's sign-in prompt.
    flow, index, step = prepare.answered_flow(console("\r\nUsername: admin\r\nPassword: "), "password")
    assert (flow, index) == ("login", 1) and step.send == "{{password}}"
    # An enable prompt this run did not cause, on the node or another device: never.
    assert prepare.answered_flow(console("Router>enable\r\nPassword: "), "password") is None
    assert prepare.answered_flow(console("R2>enable\r\nPassword: "), "password") is None
    # Another user name, or no context at all: ambiguous.
    assert prepare.answered_flow(console("Username: bob\r\nPassword: "), "password") is None
    assert prepare.answered_flow(console("Password: "), "password") is None
    # A sign-in prompt after a command that may open a session elsewhere.
    assert prepare.maybe_nested(console("Router#telnet 10.0.0.2\r\nTrying ... Open\r\n\r\nUsername: "))
    assert prepare.maybe_nested(console("Router#10.0.0.2\r\nUsername: "))
    assert not prepare.maybe_nested(console("Router#exit\r\n\r\nUsername: "))
    assert not prepare.maybe_nested(console("Router#ssh 10.0.0.2\r\nPress RETURN to get started!\r\nUsername: "))
    assert not prepare.maybe_nested(console("\r\nUsername: "))


def test_a_saved_sign_in_is_bound_to_the_node_s_own_host():
    """#619: the profile's ``login`` pattern extracts the prompt's host where
    it carries one (VyOS ``<hostname> login:``); a saved sign-in is typed only
    at a prompt that names the node. IOS ``Username:`` carries no host and
    stays unbound."""
    ios_profile = console_profiles.load_profile_text(IOS_PROFILE.lstrip("\n"), source="test")
    ios_definition = console_profiles.build_command_definition(ios_profile, ["show vrrp"], definition_id="probe")
    vyos_profile = console_profiles.load_profile_text(
        VYOS_PROFILE.replace("<ID>", "vyos").replace("<DEFAULTS>", "defaults: {username: vyos, password: vyos}").lstrip("\n"),
        source="test",
    )
    vyos_definition = console_profiles.build_command_definition(vyos_profile, ["show vrrp"], definition_id="probe-v")
    vyos = lcc._Prepare(vyos_profile, vyos_definition, {"username": "admin", "password": "Pw-1"},
                        node_name="r1", saved_sign_in=True)

    def console(text):
        return SimpleNamespace(console_tail=text)

    assert vyos.bindable_sign_in("R1 login: ")  # the node's own host, in any case
    assert not vyos.bindable_sign_in("other login: ")
    assert not vyos.bindable_sign_in("r2 login: ")
    assert vyos.prompt_host("R1 login: ") == "R1"
    # The saved user name at the node's own sign-in prompt explains its password prompt.
    flow, index, step = vyos.answered_flow(console("R1 login: admin\r\nPassword: "), "password")
    assert (flow, index) == ("login", 1) and step.send == "{{password}}"
    # The same context at another host's sign-in prompt: never.
    assert vyos.answered_flow(console("other login: admin\r\nPassword: "), "password") is None
    # Without a saved sign-in the prompt is not bound (the profile's public defaults).
    defaults = lcc._Prepare(vyos_profile, vyos_definition, {"username": "vyos", "password": "vyos"})
    assert defaults.bindable_sign_in("other login: ")
    flow, index, _step = defaults.answered_flow(console("other login: vyos\r\nPassword: "), "password")
    assert (flow, index) == ("login", 1)
    # A profile whose ``login`` prompt carries no host: unbound, as before.
    ios = lcc._Prepare(ios_profile, ios_definition, {"username": "admin", "password": "Pw-1"},
                       node_name="r1", saved_sign_in=True)
    assert ios.prompt_host("Username: ") is None and ios.bindable_sign_in("Username: ")


@pytest.mark.asyncio
async def test_an_unknown_line_after_one_interrupt_is_refused_without_return(make_env):
    class Stuck(FakeIol):
        async def interrupt(self, send):
            await send("\r\n% something the profile does not know\r\n")

    env = await make_env(Stuck(setup=False, mode="exec"))

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "console_not_idle"
    # ^C printed something unknown: no redisplay key and never RETURN.
    assert env.fake.received == ["\x03"]
    await env.settled()


@pytest.mark.asyncio
async def test_another_users_console_on_the_node_is_refused(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    session, _viewer = await env.browser(username="other")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert refused.value.reason == "console_in_use"
    assert env.fake.received == []
    assert list(env.recorder._sessions) == [session.session_id]


# ---------------------------------------------------------------------------
# Classification, redaction, truncation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "commands,allowed,refused",
    [
        (["show vrrp", "reload"], OBSERVE, [{"index": 1, "class": "blocked"}]),
        (["interface Ethernet0/0"], OBSERVE, [{"index": 0, "class": "config"}]),
        (["wr"], OBSERVE, [{"index": 0, "class": "blocked"}]),
        (["show run | redirect flash:x"], OBSERVE, [{"index": 0, "class": "blocked"}]),
        (["ping 10.0.0.1"], frozenset({console_profiles.READ_ONLY}), [{"index": 0, "class": "diagnostic"}]),
        (["show vrrp", "two\nlines"], OBSERVE, [{"index": 1, "class": "invalid"}]),
    ],
)
@pytest.mark.asyncio
async def test_commands_outside_the_allowed_classes_are_refused_before_any_console(
    make_env, commands, allowed, refused,
):
    env = await make_env(FakeIol(setup=False, mode="privileged"))

    with pytest.raises(lcc.ConsoleCommandError) as error:
        await env.run(commands, allowed=allowed)

    assert error.value.reason == "command_not_allowed"
    assert error.value.data == {"refused": refused}
    assert "Nothing was sent" in error.value.message
    assert env.fake.received == [] and not env.recorder._sessions


@pytest.mark.parametrize("commands", [[], ["show vrrp"] * 11, "show vrrp"])
@pytest.mark.asyncio
async def test_command_count_is_bounded(make_env, commands):
    env = await make_env(FakeIol(setup=False, mode="privileged"))

    with pytest.raises(lcc.ConsoleCommandError) as error:
        await env.run(commands)

    assert error.value.reason == "invalid_commands" and env.fake.received == []


@pytest.mark.asyncio
async def test_node_without_a_profile_is_refused(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"), template="unknown")

    with pytest.raises(lcc.ConsoleCommandError) as error:
        await env.run(["show vrrp"])

    assert error.value.reason == "console_unsupported" and env.fake.received == []


@pytest.mark.asyncio
async def test_output_is_redacted_and_clipped_per_command(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))

    result = await env.run(["show running-config", "show vrrp"])

    assert result.status == "succeeded"
    config, vrrp = result.outputs
    assert "enable secret [redacted]" in config.output
    assert "username admin privilege 15 secret [redacted]" in config.output
    assert "$9$" not in config.output
    assert config.truncated is True and len(config.output) == 400
    assert vrrp.truncated is False and "State is Master" in vrrp.output
    # Redacted before it was written: the capture on disk, the run record and
    # every file of the run never hold the secret.
    raw = env.runner.artifact_path(lab_file=env.lab_file, lab_id=LAB_ID, run_id=result.run_id, name="c1").read_text()
    assert "enable secret [redacted]" in raw and "$9$" not in raw
    run_files = [path for path in cs.runs_root(env.lab_file, LAB_ID).rglob("*") if path.is_file()]
    assert run_files and all("$9$" not in path.read_text() for path in run_files)
    record = env.runner.get_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=result.run_id)
    assert "$9$" not in json.dumps(record)
    await env.settled()


# ---------------------------------------------------------------------------
# Lease events, cancellation, reading
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_headless_run_publishes_the_lease_and_no_command_text(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    head = ws_hub.head_seq(EVENT_KEY)

    await env.run(["show vrrp"])

    assert await until(lambda: len(lease_events(head)) == 2)
    assert [event["active"] for event in lease_events(head)] == [True, False]
    assert all(set(event) == {"node_id", "console", "owner", "active", "lease_id"} for event in lease_events(head))
    assert {event["owner"] for event in lease_events(head)} == {"assistant"}


@pytest.mark.asyncio
async def test_cancelling_the_caller_mid_run_releases_the_console_and_the_lease(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    env.fake.pause["show tech-support"] = 30
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await asyncio.sleep(0.3)
    head = ws_hub.head_seq(EVENT_KEY)

    task = asyncio.create_task(env.run(["show tech-support"]))
    assert await until(lambda: "show tech-support" in env.fake.submitted)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not session.console_busy and not env.runner._runs
    assert await until(lambda: len(lease_events(head)) == 2)
    assert [event["active"] for event in lease_events(head)] == [True, False]
    runs = env.runner.list_runs(lab_file=env.lab_file, lab_id=LAB_ID)
    assert [(run["status"], run["reason"]) for run in runs] == [("cancelled", "cancelled")]
    # The cancelled command was interrupted and paging restored before the release.
    assert env.fake.aborts == 1 and env.fake.terminal_length == 24


@pytest.mark.asyncio
async def test_the_lease_is_released_only_after_the_engine_lets_go_of_the_input(make_env, monkeypatch):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    env.fake.pause["show tech-support"] = 30
    monkeypatch.setattr(lcc, "CLOSE_TIMEOUT", 0.01)  # the caller stops waiting before the run ends
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await asyncio.sleep(0.3)
    head = ws_hub.head_seq(EVENT_KEY)

    task = asyncio.create_task(env.run(["show tech-support"]))
    assert await until(lambda: "show tech-support" in env.fake.submitted)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert session.console_busy  # still recovering the console
    assert [event["active"] for event in lease_events(head)] == [True]
    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])
    assert refused.value.reason == "run_in_progress"
    assert await until(lambda: not session.console_busy and len(lease_events(head)) == 2)
    assert [event["active"] for event in lease_events(head)] == [True, False]
    assert await until(lambda: "admin" not in env.service._busy)


@pytest.mark.asyncio
async def test_cancelling_a_headless_run_closes_its_relay(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    env.fake.pause["show tech-support"] = 30

    task = asyncio.create_task(env.run(["show tech-support"]))
    assert await until(lambda: "show tech-support" in env.fake.submitted)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await env.settled()
    assert not env.recorder._sessions


# ---------------------------------------------------------------------------
# Stop from the console (#611)
# ---------------------------------------------------------------------------


def stop(env, user=ADMIN, console="primary"):
    context = next(iter(env.service._live.values()), None)
    return env.service.stop_run(
        user=user, lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID, console=console,
        lease_id=context.lease.id if context else None,
    )


async def shared_run(env, commands):
    """A run on the user's own open console, once its command reached the device."""
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await asyncio.sleep(0.3)
    head = ws_hub.head_seq(EVENT_KEY)
    task = asyncio.create_task(env.run(commands))
    assert await until(lambda: commands[0] in env.fake.submitted)
    return session, viewer, head, task


@pytest.mark.asyncio
async def test_stop_interrupts_the_command_restores_paging_and_releases_without_replaying_keys(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    env.fake.pause["show tech-support"] = 30
    session, viewer, head, task = await shared_run(env, ["show tech-support", "show vrrp"])
    await viewer.type("reload\r")       # dropped while the run holds the input

    context, stopped = stop(env)
    result = await task

    assert stopped and context.run_id == result.run_id
    assert (result.status, result.reason) == ("cancelled", "cancelled")
    assert result.not_run == ("show tech-support", "show vrrp")
    # The running command was interrupted and paging restored before the release.
    assert env.fake.aborts == 1 and env.fake.terminal_length == 24
    assert env.fake.submitted[-1] == "terminal length 24"
    assert await until(lambda: len(lease_events(head)) == 2)
    assert [event["active"] for event in lease_events(head)] == [True, False]
    assert not session.console_busy and not env.service._live and not env.service._busy
    # Keys typed during the run were dropped, not held: nothing of them reaches the device afterwards.
    await viewer.type("show vrrp\r")
    assert await until(lambda: "show vrrp" in env.fake.submitted)
    await asyncio.sleep(0.3)
    assert "reload" not in "".join(env.fake.received)
    assert "reload" not in env.fake.submitted
    # Stopped once: the console is no one's now.
    with pytest.raises(lcc.ConsoleCommandError) as gone:
        stop(env)
    assert (gone.value.reason, gone.value.code) == ("no_active_run", 404)


@pytest.mark.asyncio
async def test_a_second_stop_while_the_run_backs_out_changes_nothing(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    env.fake.pause["show tech-support"] = 30
    env.fake.pause["terminal length 24"] = 0.5  # the backing out takes a while
    _session, _viewer, _head, task = await shared_run(env, ["show tech-support"])

    first, stopped = stop(env)
    assert stopped
    assert await until(lambda: env.fake.aborts == 1)
    again, repeated = stop(env)        # while the run still backs out

    assert again is first and not repeated
    result = await task
    assert result.status == "cancelled"
    # The repeat did not cut the backing out short: paging was still restored.
    assert env.fake.terminal_length == 24 and result.unresolved_settings == ()
    assert await until(lambda: not first.lease.active)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_first", [False, True], ids=["normal-restore", "panel-cancel-first"])
async def test_stop_during_paging_restore_allows_it_to_finish(make_env, cancel_first):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    env.fake.pause["terminal length 24"] = 0.5
    command = "show tech-support" if cancel_first else "show vrrp"
    if cancel_first:
        env.fake.pause[command] = 30
    session, _viewer, _head, task = await shared_run(env, [command])
    if cancel_first:
        run_id = env.service._live[ADMIN.username].run_id
        assert env.service.cancel_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=run_id)

    assert await until(lambda: "terminal length 24" in env.fake.submitted)
    assert session.console_busy and stop(env)[1]
    result = await task

    assert result.status == ("cancelled" if cancel_first else "succeeded")
    assert env.fake.terminal_length == 24 and result.unresolved_settings == ()
    assert not session.console_busy


@pytest.mark.asyncio
async def test_a_stop_and_the_cancelled_turn_back_out_once(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    env.fake.pause["show tech-support"] = 30
    env.fake.pause["terminal length 24"] = 0.5
    _session, _viewer, head, task = await shared_run(env, ["show tech-support"])

    context, _stopped = stop(env)
    assert await until(lambda: env.fake.aborts == 1)
    task.cancel()   # the assistant turn the run belongs to is cancelled as well
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await until(lambda: not context.lease.active, timeout=10)
    assert env.fake.terminal_length == 24
    runs = env.runner.list_runs(lab_file=env.lab_file, lab_id=LAB_ID)
    assert [(run["status"], run["unresolved_settings"]) for run in runs] == [("cancelled", [])]
    assert [event["active"] for event in lease_events(head)] == [True, False]


@pytest.mark.asyncio
async def test_only_the_runs_user_or_an_administrator_may_stop_it(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    env.fake.pause["show tech-support"] = 30
    task = asyncio.create_task(env.run(["show tech-support"], user=OTHER))
    assert await until(lambda: "show tech-support" in env.fake.submitted)
    third = UserRead(username="third", email="third@example.test", name="Third", role="user")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        stop(env, user=third)
    assert (refused.value.reason, refused.value.code) == ("not_your_run", 403)
    assert env.fake.aborts == 0 and not task.done()

    context, stopped = stop(env, user=ADMIN)

    assert stopped and context.user.username == "other"
    assert (await task).status == "cancelled"
    await env.settled()


@pytest.mark.asyncio
async def test_no_run_or_a_run_on_another_console_or_lab_is_no_active_run(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    with pytest.raises(lcc.ConsoleCommandError) as none:
        stop(env)
    assert none.value.reason == "no_active_run"

    env.fake.pause["show tech-support"] = 30
    task = asyncio.create_task(env.run(["show tech-support"]))
    assert await until(lambda: "show tech-support" in env.fake.submitted)
    with pytest.raises(lcc.ConsoleCommandError) as other_console:
        stop(env, console="second")
    assert other_console.value.reason == "no_active_run"
    lease_id = env.service._live[ADMIN.username].lease.id
    with pytest.raises(lcc.ConsoleCommandError) as elsewhere:
        env.service.stop_run(user=ADMIN, lab_file=env.lab_file.with_name("other.json"), lab_id=LAB_ID,
                             node_id=NODE_ID, console="primary", lease_id=lease_id)
    assert elsewhere.value.reason == "no_active_run"
    with pytest.raises(lcc.ConsoleCommandError) as replaced:
        env.service.stop_run(user=ADMIN, lab_file=env.lab_file, lab_id="replacement", node_id=NODE_ID,
                             console="primary", lease_id=lease_id)
    assert replaced.value.reason == "no_active_run"
    assert stop(env)[1]
    await task
    await env.settled()


@pytest.mark.asyncio
async def test_a_stop_racing_the_end_of_the_run_is_clean(make_env, monkeypatch):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    audit_started = asyncio.Event()
    audit_done = asyncio.Event()

    async def audit(action, **fields):
        if action == "snippet.finish":
            audit_started.set()
            await audit_done.wait()

    monkeypatch.setattr(cs.audit_service, "record", audit)
    task = asyncio.create_task(env.run(["show vrrp"]))
    try:
        # The engine has released the input; the service still awaits its audit.
        await asyncio.wait_for(audit_started.wait(), 10)
        assert env.service._live[ADMIN.username].lease.active
        with pytest.raises(lcc.ConsoleCommandError) as gone:
            stop(env)
        assert gone.value.reason == "no_active_run"
    finally:
        audit_done.set()
        result = await task
    assert result.status == "succeeded" and "State is Master" in result.outputs[0].output
    await env.settled()
    assert (await env.run(["show vrrp"])).status == "succeeded"


@pytest.mark.asyncio
async def test_a_stop_while_the_console_is_prepared_types_nothing_more(make_env):
    env = await make_env(FakeIol(setup=False, mode="exec"))
    env.fake.pause["enable"] = 30       # the prepare phase waits for the privileged prompt
    head = ws_hub.head_seq(EVENT_KEY)
    task = asyncio.create_task(env.run(["show vrrp"]))
    assert await until(lambda: "enable" in env.fake.submitted)

    context, stopped = stop(env)
    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await task

    assert stopped and context.run_id is None
    assert (refused.value.reason, refused.value.code) == ("stopped_by_user", 409)
    assert "show vrrp" not in env.fake.submitted and not env.runner._runs
    assert await until(lambda: len(lease_events(head)) == 2)
    assert [event["active"] for event in lease_events(head)] == [True, False]
    await env.settled()
    assert not env.service._live and not env.service._busy


@pytest.mark.asyncio
async def test_stop_wins_a_same_step_prepare_timeout_and_types_nothing_more(make_env, monkeypatch):
    env = await make_env(FakeIol(setup=False, mode="privileged", silent_interrupt=True))
    wait_for = asyncio.wait_for
    stops = []

    async def wait_for_with_stop(awaitable, timeout):
        if timeout != lcc.SILENT_WAKE_WAIT or stops:
            return await wait_for(awaitable, timeout)
        context = env.service._live[ADMIN.username]

        def stop_preparing():
            stops.append(context.stop(env.lab_file))

        # The positive wait_for uses a timeout context. Expire it immediately
        # and schedule Stop behind it in the same event-loop iteration.
        async with asyncio.timeout(0):
            asyncio.get_running_loop().call_soon(stop_preparing)
            return await awaitable

    monkeypatch.setattr(lcc.asyncio, "wait_for", wait_for_with_stop)
    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    await env.settled()
    assert stops == [True]
    assert refused.value.reason == "stopped_by_user"
    assert "".join(env.fake.received) == "\x03"  # no Ctrl-R after the silent Ctrl-C


@pytest.mark.asyncio
async def test_a_cancelled_caller_during_the_prepare_phase_is_still_cancelled(make_env):
    env = await make_env(FakeIol(setup=False, mode="exec"))
    env.fake.pause["enable"] = 30
    task = asyncio.create_task(env.run(["show vrrp"]))
    assert await until(lambda: "enable" in env.fake.submitted)

    stop(env)
    task.cancel()   # the assistant turn is cancelled too
    with pytest.raises(asyncio.CancelledError):
        await task
    await env.settled()
    assert "show vrrp" not in env.fake.submitted


@pytest.mark.asyncio
async def test_read_console_reads_only_the_users_own_open_console(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    read = dict(user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID)

    assert env.service.read_console(**read, lab_data=env.lab_data) == {
        "open": False, "text": "", "output_age_s": None, "input_pending": False, "leased": False,
        "profile": "ios", "note": None,
    }
    _session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await viewer.type("show running-config\r")
    await viewer.wait_for("--More--")
    await asyncio.sleep(0.2)

    state = env.service.read_console(**read, lab_data=env.lab_data)
    assert state["open"] is True and state["leased"] is False and state["input_pending"] is False
    assert isinstance(state["output_age_s"], float)
    assert "\x1b" not in state["text"] and "\r" not in state["text"]
    assert "enable secret [redacted]" in state["text"] and "$9$" not in state["text"]
    assert len(state["text"]) <= lcc.READ_CONSOLE_CHARS
    # Another user's view of the node: nothing is open for them, nothing is attached.
    assert env.service.read_console(
        user=OTHER, lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID, lab_data=env.lab_data,
    )["open"] is False
    assert len(env.recorder._sessions) == 1


@pytest.mark.asyncio
async def test_read_console_drops_a_first_line_cut_by_the_full_tail(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await asyncio.sleep(0.2)
    # A full tail whose first line starts inside ``enable secret``.
    head = "cret 9 TOPSECRET-VALUE\r\n"
    filler = "Router#\r\n" * (CONSOLE_TAIL_CHARS // 9 + 1)
    session._tail = (head + filler)[:CONSOLE_TAIL_CHARS - len("Router#")] + "Router#"
    assert len(session.console_tail) == CONSOLE_TAIL_CHARS and session.console_tail.startswith("cret 9")

    state = env.service.read_console(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID, lab_data=env.lab_data,
    )

    assert "TOPSECRET" not in state["text"] and "cret 9" not in state["text"]
    assert state["text"].endswith("Router#")


@pytest.mark.asyncio
async def test_output_is_redacted_by_every_shipped_profile_after_the_nodes_own(make_env, monkeypatch):
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    # A VyOS-format line no IOS pattern covers.
    env.fake.extra["show version"] = ["Cisco IOS Software", "    community Pub-C0mm {", "    }"]

    result = await env.run(["show version"])

    assert result.status == "succeeded"
    assert "Cisco IOS Software" in result.outputs[0].output and "Pub-C0mm" not in result.outputs[0].output
    raw = env.runner.artifact_path(lab_file=env.lab_file, lab_id=LAB_ID, run_id=result.run_id, name="c1").read_text()
    assert "community [redacted]" in raw and "Pub-C0mm" not in raw
    await env.settled()

    _session, viewer = await env.browser()
    await viewer.type("show version\r")
    await viewer.wait_for("Pub-C0mm")
    await asyncio.sleep(0.2)
    state = env.service.read_console(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID, lab_data=env.lab_data,
    )
    assert "community [redacted]" in state["text"] and "Pub-C0mm" not in state["text"]


@pytest.mark.asyncio
async def test_read_console_redacts_a_node_without_a_profile(make_env, monkeypatch):
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    env = await make_env(FakeIol(setup=False, mode="privileged"), template="unknown")
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    session._tail = "\r\n".join([
        "Link is up",
        "DB_PASSWORD=db-value",
        "MY_SECRET=secret-value",
        "API_TOKEN=token-value",
        "PRIVATE_KEY=key-value",
        "-----BEGIN RSA PRIVATE KEY-----",
        "pem-value",
        "-----END RSA PRIVATE KEY-----",
        "enable secret 9 ios-enable-value",
        "username bob password 7 ios-user-value",
        "snmp-server community ios-community-value RO",
        "set system login user admin authentication encrypted-password 'vyos-value'",
        "Router#",
    ])
    read = dict(lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID, lab_data=env.lab_data)
    sent = list(env.fake.received)

    state = env.service.read_console(user=ADMIN, **read)

    assert state["open"] is True and state["profile"] is None
    assert "commands" in state["note"] and "generic" in state["note"]
    assert state["text"].splitlines() == [
        "Link is up",
        "DB_PASSWORD=[redacted]",
        "MY_SECRET=[redacted]",
        "API_TOKEN=[redacted]",
        "PRIVATE_KEY=[redacted]",
        "[redacted private key]",
        "enable secret [redacted]",
        "username bob password [redacted]",
        "snmp-server community [redacted]",
        "set system login user admin authentication encrypted-password [redacted]",
        "Router#",
    ]
    assert env.service.read_console(user=OTHER, **read)["open"] is False
    assert env.fake.received == sent and len(env.recorder._sessions) == 1


@pytest.mark.asyncio
async def test_read_console_for_an_unattached_node_without_a_profile(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"), template="unknown")

    state = env.service.read_console(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID, lab_data=env.lab_data,
    )

    assert state["open"] is False and state["text"] == "" and state["profile"] is None
    assert "no console profile" in state["note"]
    assert state["output_age_s"] is None and state["input_pending"] is False and state["leased"] is False
    assert not env.fake.received and not env.recorder._sessions


def test_read_console_refuses_when_node_profile_lookup_fails(tmp_path, monkeypatch):
    def broken_profile(node):
        raise console_profiles.ConsoleProfileError("Invalid node profile.")

    def get_recorder():
        pytest.fail("The console must not be read when profile lookup fails.")

    monkeypatch.setattr(console_profiles, "profile_for_node", broken_profile)
    service = lcc.ConsoleCommandService(automation=SimpleNamespace(_recorder=get_recorder))

    with pytest.raises(lcc.ConsoleCommandError) as error:
        service.read_console(
            user=ADMIN, lab_file=tmp_path / EVENT_KEY, lab_id=LAB_ID, node_id=NODE_ID,
            lab_data={"nodes": {str(NODE_ID): {"type": "iol", "template": "iol"}}},
        )

    assert (error.value.code, error.value.reason) == (503, "redaction_unavailable")
    assert "Invalid node profile." not in error.value.message


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [console_profiles.ConsoleProfileError, OSError, UnicodeError])
async def test_read_console_without_a_profile_withholds_text_when_redaction_fails(make_env, monkeypatch, failure):
    env = await make_env(FakeIol(setup=False, mode="privileged"), template="unknown")
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    session._tail = "API_TOKEN=token-value"

    def broken_profiles():
        raise failure("Could not load redaction profiles.")

    monkeypatch.setattr(console_profiles, "load_profiles", broken_profiles)
    with pytest.raises(lcc.ConsoleCommandError) as error:
        env.service.read_console(
            user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID, lab_data=env.lab_data,
        )

    assert (error.value.code, error.value.reason) == (503, "redaction_unavailable")
    assert "token-value" not in error.value.message


# ---------------------------------------------------------------------------
# Ordinary snippet runs announce their lease too
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_snippet_runs_publish_a_snippet_lease(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await asyncio.sleep(0.3)
    profile = console_profiles.get_profile("ios")
    definition = console_profiles.build_command_definition(profile, ["show vrrp"], definition_id="probe")
    env.runner._library = FakeLibrary(definition)
    head = ws_hub.head_seq(EVENT_KEY)
    record = env.runner.start(
        lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data, node_id=NODE_ID, console="primary",
        username="admin", snippet_id="probe", revision=definition.revision, variables={},
        console_session=session.session_id,
        runtime_generation=NodeRuntimeService().runtime_generation(LAB_ID, NODE_ID),
        recorder=env.recorder, audit={"detail": {}},
    )
    assert session.console_busy
    with pytest.raises(lcc.ConsoleCommandError, match="No assistant run") as refused:
        stop(env)
    assert refused.value.reason == "no_active_run"
    await asyncio.wait_for(asyncio.shield(env.runner._runs[record["id"]].task), 10)

    assert await until(lambda: len(lease_events(head)) == 2)
    assert [(event["owner"], event["active"]) for event in lease_events(head)] == [("snippet", True), ("snippet", False)]


# ---------------------------------------------------------------------------
# Diagnostics that do not end, and the shipped profiles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "make_fake,template,node_type,key,restore",
    [
        (lambda: FakeIol(setup=False, mode="privileged"), "iol", "iol", "\x1e", "terminal length 24"),
        (lambda: FakeVyos(banner=True), "vyos", "qemu", "\x03", "set terminal length 24"),
    ],
)
@pytest.mark.asyncio
async def test_diagnostic_outliving_its_step_timeout_is_interrupted_and_the_run_goes_on(
    make_env, make_fake, template, node_type, key, restore,
):
    env = await make_env(make_fake(), template=template, node_type=node_type)

    result = await env.run(["traceroute 10.9.9.9", "show vrrp"])

    assert result.status == "succeeded"
    trace, vrrp = result.outputs
    assert "1 10.0.0.1 1 msec" in trace.output and "*  *  *" in trace.output
    assert (trace.truncated, trace.reason) == (True, lcc.COMMAND_TIMEOUT)
    assert (vrrp.truncated, vrrp.reason) == (False, None) and vrrp.output.strip()
    assert env.fake.aborts == 1 and env.fake.received.count(key) == 1
    assert env.fake.submitted[-2:] == ["show vrrp", restore]  # paging restored after the interrupt
    await env.settled()
    assert not env.runner._runs


@pytest.mark.parametrize(
    "make_fake,template,node_type,commands,expected",
    [
        (lambda: FakeIol(setup=True), "iol", "iol", ["show vrrp"], "State is Master"),
        (lambda: FakeVyos(banner=False), "vyos", "qemu", ["show vrrp", "ping 10.0.0.2 count 3"], "MASTER"),
    ],
)
@pytest.mark.asyncio
async def test_shipped_profiles_prepare_and_run_on_the_fakes(
    make_env, monkeypatch, make_fake, template, node_type, commands, expected,
):
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    env = await make_env(make_fake(), template=template, node_type=node_type)

    result = await env.run(commands)

    assert (result.status, result.reason) == ("succeeded", None)
    assert len(result.outputs) == len(commands) and expected in result.outputs[0].output
    await env.settled()


# ---------------------------------------------------------------------------
# Commands that print nothing, and commands that did not run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "make_fake,template,node_type",
    [
        (lambda: FakeIol(setup=False, mode="privileged"), "iol", "iol"),
        (lambda: FakeVyos(banner=True), "vyos", "qemu"),
    ],
)
@pytest.mark.asyncio
async def test_a_command_that_prints_nothing_is_an_empty_output_not_a_failure(
    make_env, make_fake, template, node_type,
):
    env = await make_env(make_fake(), template=template, node_type=node_type)

    alone = await env.run(["show ip bgp summary"])
    await env.settled()
    both = await env.run(["show ip bgp summary", "show vrrp"])

    assert (alone.status, alone.reason, alone.not_run) == ("succeeded", None, ())
    assert alone.outputs == (lcc.CommandOutput(command="show ip bgp summary", output="", truncated=False),)
    assert (both.status, both.not_run) == ("succeeded", ())
    assert [(output.command, output.truncated) for output in both.outputs] == [
        ("show ip bgp summary", False), ("show vrrp", False),
    ]
    assert both.outputs[0].output == "" and both.outputs[1].output.strip()
    await env.settled()


@pytest.mark.asyncio
async def test_commands_after_a_failure_are_reported_as_not_run(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))

    result = await env.run(["show vrrp", "show bogus", "show ip bgp summary"])

    assert (result.status, result.reason) == ("failed", "command_error")
    assert [output.command for output in result.outputs] == ["show vrrp"]
    assert result.not_run == ("show bogus", "show ip bgp summary")
    assert "show ip bgp summary" not in env.fake.submitted
    # The error left the console at its prompt: no interrupt, paging restored.
    assert env.fake.submitted[-1] == "terminal length 24" and env.fake.terminal_length == 24
    assert "\x1e" not in env.fake.received and result.unresolved_settings == ()
    await env.settled()


@pytest.mark.parametrize(
    "make_fake,template,node_type,key,restore",
    [
        (lambda: FakeIol(setup=False, mode="privileged"), "iol", "iol", "\x1e", "terminal length 24"),
        (lambda: FakeVyos(banner=True), "vyos", "qemu", "\x03", "set terminal length 24"),
    ],
)
@pytest.mark.asyncio
async def test_a_read_only_command_that_never_ends_is_interrupted_and_paging_restored(
    make_env, make_fake, template, node_type, key, restore,
):
    env = await make_env(make_fake(), template=template, node_type=node_type)
    env.fake.pause["show vrrp"] = 60  # a read-only command that never answers

    result = await env.run(["show vrrp", "show ip bgp summary"])

    assert (result.status, result.reason) == ("failed", "prompt_timeout")
    assert result.outputs == () and result.not_run == ("show vrrp", "show ip bgp summary")
    assert env.fake.aborts == 1 and env.fake.received.count(key) == 1
    assert env.fake.submitted[-1] == restore and env.fake.terminal_length == 24
    assert result.unresolved_settings == ()
    await env.settled()


@pytest.mark.asyncio
async def test_unresolved_settings_are_reported_when_the_console_never_comes_back(make_env, monkeypatch):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    env.fake.pause["show vrrp"] = 60
    env.fake.ABORT_KEY = "\x00"  # the interrupt keystroke does nothing here
    monkeypatch.setattr(lcc, "INTERRUPT_WAIT", 0.5)

    result = await env.run(["show vrrp"])

    assert (result.status, result.reason) == ("failed", "prompt_timeout")
    assert env.fake.received.count("\x1e") == lcc.INTERRUPT_ATTEMPTS
    assert result.unresolved_settings == ("paging",)
    assert "terminal length 24" not in env.fake.submitted
    await env.settled()


@pytest.mark.asyncio
async def test_a_second_run_of_the_same_user_is_refused_before_anything_is_typed(make_env):
    env = await make_env(FakeIol(setup=False, mode="exec"))
    env.fake.pause["show vrrp"] = 0.8

    first = asyncio.create_task(env.run(["show vrrp"]))
    assert await until(lambda: ADMIN.username in env.service._busy), "the first run never claimed its slot"
    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"])

    assert (refused.value.reason, refused.value.code) == ("run_in_progress", 409)
    assert refused.value.message == "Another console command run of yours is still in progress."
    result = await first
    assert result.status == "succeeded"
    assert env.fake.submitted.count("enable") == 1 and env.fake.submitted.count("show vrrp") == 1
    await env.settled()
    # Once the first run ended, the next one runs.
    assert (await env.run(["show vrrp"])).status == "succeeded"


@pytest.mark.asyncio
async def test_another_users_run_is_not_blocked_by_the_per_user_limit(make_env):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    env.service._busy.add("other")

    assert (await env.run(["show vrrp"])).status == "succeeded"
    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show vrrp"], user=OTHER)
    assert refused.value.reason == "run_in_progress"


def test_a_missing_echo_still_fails_the_capture():
    profile_text = IOS_PROFILE.lstrip("\n")
    profile = console_profiles.load_profile_text(profile_text, source="test")
    definition = console_profiles.build_command_definition(profile, ["show vrrp"], definition_id="probe")
    runner = lcc._CommandRunner(cs.SnippetRunService(library=FakeLibrary()), definition, profile=profile)
    step = SimpleNamespace(command="show vrrp", capture="c1", ends_with=None, index=0)

    assert runner._capture(None, step, "show vrrp\n") == ""
    with pytest.raises(cs.RunFailure) as failure:
        runner._capture(None, step, "something else\n")
    assert failure.value.reason == "echo_missing"


# ---------------------------------------------------------------------------
# The telnet console, first or second (#790)
# ---------------------------------------------------------------------------


def second_telnet_console(env, monkeypatch, primary):
    """Give the node a ``primary`` console that is not telnet and the stand-in as its second console."""
    env.lab_data["nodes"][str(NODE_ID)].update(console=primary, second_console="telnet")
    env.lab_file.write_text(json.dumps(env.lab_data))
    seed_runtime(monkeypatch, 1, console=primary, second_console="telnet", second_console_port=env.fake.port)


@pytest.mark.asyncio
@pytest.mark.parametrize("primary", ["https", "vnc"])
async def test_a_telnet_second_console_is_used_to_run_probe_read_and_configure(make_env, monkeypatch, primary):
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    second_telnet_console(env, monkeypatch, primary)
    head = ws_hub.head_seq(EVENT_KEY)

    headless = await env.run(["show vrrp"])
    probed = await env.service.probe_prompt(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data, node_id=NODE_ID,
    )
    assert (headless.via, headless.status) == (lcc.VIA_HEADLESS, "succeeded")
    assert (probed["console"], probed["via"], probed["observed_line"]) == ("second", "headless", "Router#")
    await env.settled()

    session, viewer = await env.browser(mode="second")
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    shared = await env.run(["show vrrp"])
    read = env.service.read_console(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID, lab_data=env.lab_data,
    )
    configured = await env.service.apply_config(
        user=ADMIN, credential_id=None, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data,
        node_id=NODE_ID, lines=["interface Loopback0"], save=False,
    )

    assert (shared.via, shared.status) == (lcc.VIA_SHARED, "succeeded")
    assert read["open"] is True and "Router#" in read["text"]
    assert (configured.status, env.fake.config_lines) == (lcc.CONFIG_APPLIED, ["interface Loopback0"])
    assert await until(lambda: not session.console_busy)
    assert {event["console"] for event in lease_events(head)} == {"second"}


@pytest.mark.asyncio
async def test_a_node_without_a_telnet_console_is_refused_as_before(make_env, monkeypatch):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    env.lab_data["nodes"][str(NODE_ID)].update(console="https", second_console="vnc")
    seed_runtime(monkeypatch, env.fake.port, console="https", second_console="vnc", second_console_port=env.fake.port)

    with pytest.raises(lcc.ConsoleCommandError) as run:
        await env.run(["show vrrp"])
    with pytest.raises(lcc.ConsoleCommandError) as probed:
        await env.service.probe_prompt(
            user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data, node_id=NODE_ID,
        )
    with pytest.raises(lcc.ConsoleCommandError) as opened:
        await env.service.open_console(
            user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data, node_id=NODE_ID,
            request_open=None,
        )
    read = env.service.read_console(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID, lab_data=env.lab_data,
    )

    assert {error.value.reason for error in (run, probed, opened)} == {"console_not_telnet"}
    assert read["open"] is False and not env.fake.received


# ------------------------------------------------------------------ PAN-OS


async def panos_env(make_env, monkeypatch) -> Env:
    """A node on the shipped PAN-OS profile, with the shipped profiles loaded."""
    monkeypatch.setattr(console_profiles, "PROFILES_DIR", SHIPPED_PROFILES)
    return await make_env(FakePanos(), template="paloalto", node_type="qemu")


async def panos_sign_in(env):
    session, viewer = await env.browser()
    await viewer.wait_for("r1 login:")
    await viewer.type("admin\r")
    await viewer.wait_for("Password:")
    await viewer.type("Pw-1\r")
    await viewer.wait_for("admin@r1> ")
    return session, viewer


@pytest.mark.asyncio
async def test_panos_headless_signs_in_and_runs_in_scripting_mode(make_env, monkeypatch):
    env = await panos_env(make_env, monkeypatch)
    console_logins.set_login(LAB_ID, NODE_UUID, username="admin", password="Pw-1")

    result = await env.run(["show system info", "ping count 1 host 192.0.2.1"])

    assert (result.via, result.status) == ("headless", "succeeded"), result
    info, ping = result.outputs
    assert "sw-version: 11.2.5" in info.output and "1 received" in ping.output
    assert result.prompt == "admin@r1>"
    assert env.fake.submitted == [
        "admin", "set cli scripting-mode on", "show system info", "ping count 1 host 192.0.2.1",
        "set cli scripting-mode off",
    ]
    assert env.fake.secrets == ["Pw-1"] and env.fake.scripting is False
    await env.settled()


@pytest.mark.asyncio
async def test_panos_without_a_saved_sign_in_is_login_required(make_env, monkeypatch):
    env = await panos_env(make_env, monkeypatch)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await env.run(["show system info"])

    assert refused.value.reason == "login_required"
    assert env.fake.submitted == [] and env.fake.secrets == []
    await env.settled()


@pytest.mark.asyncio
async def test_panos_shared_console_runs_after_paged_output(make_env, monkeypatch):
    env = await panos_env(make_env, monkeypatch)
    _session, viewer = await panos_sign_in(env)
    # Default mode: the pager leaves its keypad sequences around the output.
    await viewer.type("show system info\r")
    await viewer.wait_for("sw-version")
    await asyncio.sleep(0.2)

    result = await env.run(["show system info"])

    assert (result.via, result.status) == ("shared", "succeeded"), result
    assert "sw-version: 11.2.5" in result.outputs[0].output
    assert env.fake.submitted[-3:] == ["set cli scripting-mode on", "show system info", "set cli scripting-mode off"]
    await env.settled()


@pytest.mark.asyncio
async def test_panos_console_left_in_configuration_mode_gets_no_keystroke(make_env, monkeypatch):
    env = await panos_env(make_env, monkeypatch)
    session, viewer = await panos_sign_in(env)
    await viewer.type("configure\r")
    await viewer.wait_for("admin@r1# ")
    await asyncio.sleep(0.2)
    typed = list(env.fake.received)

    with pytest.raises(lcc.ConsoleCommandError):
        await env.run(["show system info"])

    assert env.fake.received == typed and not session.console_busy
    assert env.fake.mode == "config"


@pytest.mark.asyncio
async def test_read_console_redacts_a_keyword_split_by_a_panos_line_wrap(make_env, monkeypatch):
    env = await panos_env(make_env, monkeypatch)
    _session, viewer = await panos_sign_in(env)
    await viewer.type("configure\r")
    await viewer.wait_for("admin@r1# ")
    await viewer.type(
        "set deviceconfig system snmp-setting access-setting version v2c snmp-community-string zzMadeUp1\r"
    )
    await viewer.wait_for("Invalid syntax.")
    await asyncio.sleep(0.2)
    # The echo wrapped inside the keyword.
    assert "snmp-c \rommunity-string" in viewer.seen.replace("\r\x00", "\r")

    state = env.service.read_console(
        user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID, lab_data=env.lab_data,
    )

    assert "zzMadeUp1" not in state["text"]
    assert "[redacted]" in state["text"]


@pytest.mark.asyncio
async def test_the_device_view_reads_the_second_telnet_console(make_env, monkeypatch):
    env = await make_env(FakeIol(setup=False, mode="privileged"))
    second_telnet_console(env, monkeypatch, "vnc")
    _session, viewer = await env.browser(mode="second")
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await asyncio.sleep(0.2)
    monkeypatch.setattr(lcc, "get_console_command_service", lambda: env.service)
    assistant = SimpleNamespace(_node_hosts={}, _host_key=LabAssistantService._host_key)

    view = LabAssistantService._device_view(
        assistant, ADMIN, env.lab_file.relative_to(get_settings().LABS_DIR).as_posix(), env.lab_data, NODE_ID,
        console_profiles.get_profile("ios"),
    )

    assert (view["host"], view["source"]) == ("Router", "your open console")
    # A caller cannot leave the lab data out and silently read the first console.
    with pytest.raises(TypeError):
        env.service.read_console(user=ADMIN, lab_file=env.lab_file, lab_id=LAB_ID, node_id=NODE_ID)
