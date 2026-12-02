# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Console configuration through profile flows (#562).

Line classification runs against the shipped ``ios`` and ``vyos`` profiles.
Configuration runs drive the IOL and VyOS console stand-ins
(``tests/console_fakes.py``) through the real relay, headless attachment and
snippet engine, with the shipped profiles' configuration rules and short
time limits.
"""

import asyncio
import json
import re
import time
from pathlib import Path

import pytest

from app.services import console_profiles
from app.services import console_snippets as cs
from app.services import lab_console_commands as lcc
from app.services.console_profiles import (
    ConsoleProfileError,
    build_config_definition,
    classify_config_line,
    explain_config_lines,
    load_profiles,
)
from app.services.ws_hub import ws_hub
from tests.console_fakes import FakeIol, FakeVyos
from tests.test_console_snippets import LAB_ID, NODE_ID, until
from tests.test_lab_console_commands import (  # noqa: F401 — fixtures used by name
    ADMIN,
    EVENT_KEY,
    cmd_env,
    lease_events,
    make_env,
)

SHIPPED = Path(console_profiles.__file__).resolve().parents[2] / "console_profiles"
SHORT_LIMITS = "limits: {step_timeout: 2, run_timeout: 30, max_output_bytes: 65536, per_command_chars: 20000}"


@pytest.fixture(scope="module")
def ios():
    return load_profiles(SHIPPED)["ios"]


@pytest.fixture(scope="module")
def vyos():
    return load_profiles(SHIPPED)["vyos"]


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "allowed"),
    [
        ("interface Ethernet0/1", True),
        ("  ip   address 10.0.0.1 255.255.255.0 ", True),
        ("no shutdown", True),
        ("exit", True),
        ("bandwidth 1000", True),
        ("ban 1000", True),
        ("line vty 0 4", True),
        ("crypto key generate rsa modulus 2048", True),
        ("username admin secret 0 Foo", True),
        ("router ospf 1", True),
        ("description uplink to R2", True),
        ("!", True),
        ("do show running-config", False),
        ("DO show ip route", False),
        ("end", False),
        ("End", False),
        ("boot system flash:x.bin", False),
        ("boo system flash:x.bin", False),
        ("no boot system", False),
        ("default boot system", False),
        ("config-register 0x2142", False),
        ("config-reg 0x2142", False),
        ("no config-register", False),
        ("banner motd #Hello#", False),
        ("ban motd #Hello#", False),
        ("bann login ^x^", False),
        ("no banner exec", False),
        ("macro name x", False),
        ("line con 0", False),
        ("line console 0", False),
        ("lin c 0", False),
        ("line 0", False),
        ("tclsh", False),
        ("shell processing full", False),
        ("alias exec x show run", False),
        ("kron policy-list x", False),
        ("event manager applet x", False),
        ("eve man applet x", False),
        ("crypto key zeroize rsa", False),
        ("cry k zer", False),
        ("description what?", False),
    ],
)
def test_ios_config_lines(ios, line, allowed):
    ok, reason = classify_config_line(ios, line)
    assert ok is allowed, reason


@pytest.mark.parametrize(
    ("line", "allowed"),
    [
        ("set system host-name R1", True),
        ("set interfaces ethernet eth1 address 10.0.0.1/24", True),
        ('set interfaces ethernet eth1 description "Link to R2"', True),
        ("set interfaces ethernet eth1 description 'Link to R2'", True),
        ("set high-availability vrrp group LAN vrid 1", True),
        ("delete interfaces ethernet eth1 address 10.0.0.1/24", True),
        ("delete interfaces ethernet", True),
        ('comment interfaces ethernet eth1 "uplink"', True),
        ("set system login user ops authentication plaintext-password Pw-1", True),
        ("delete interfaces", False),
        ("delete", False),
        ("set", False),
        ("comment interfaces ethernet eth1", False),
        ("commit", False),
        ("save", False),
        ("exit", False),
        ("run show version", False),
        ("load /config/x", False),
        ("edit interfaces", False),
        ("set system image default-boot x", False),
        ("delete system image x", False),
        ("set system console device ttyS0 speed 9600", False),
        ("delete system console", False),
        ("set system host-name $(id)", False),
        ("set system host-name `id`", False),
        ("set system host-name a;reboot", False),
        ("set system host-name a&&b", False),
        ("set system host-name a|b", False),
        ("set system host-name a>b", False),
        ("set system host-name a<b", False),
        ("set system host-name !!", False),
        ("set system host-name a*", False),
        ("set system host-name a?", False),
        ("set system host-name ~", False),
        ("set system host-name {a,b}", False),
        ("set system host-name (a)", False),
        ("set system host-name a\\b", False),
        ("set system host-name [ab]", False),
        ("set system host-name a #b", False),
        ('set interfaces ethernet eth1 description "a" b', False),
        ('set interfaces ethernet eth1 description "unterminated', False),
        ("set interfaces ethernet eth1 description 'a' 'b'", False),
    ],
)
def test_vyos_config_lines(vyos, line, allowed):
    ok, reason = classify_config_line(vyos, line)
    assert ok is allowed, reason


@pytest.mark.parametrize("profile_id", ["ios", "vyos"])
@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ("set a b\x03", "control characters"),
        ("set a b\r\nset c d", "control characters"),
        ("set a b\x1b[A", "control characters"),
        ("set a é", "printable ASCII"),
        ("   ", "empty"),
        ("", "empty"),
        ("set " + "a" * 237, "longer than 240"),
        ("set " + "a " * 3000, "longer than 240"),
        ("set a {{b}}", "{{ or }}"),
        (42, "must be text"),
    ],
)
def test_lines_that_are_not_one_printable_line_are_refused(ios, vyos, profile_id, line, reason):
    profile = ios if profile_id == "ios" else vyos
    ok, why = classify_config_line(profile, line)
    assert ok is False and reason in why


def test_a_line_at_the_length_limit_is_allowed(vyos):
    line = "set system host-name " + "a" * (240 - len("set system host-name "))
    assert len(line) == 240 and classify_config_line(vyos, line)[0] is True
    # Whitespace collapses before the length is checked.
    assert classify_config_line(vyos, line.replace("set system", "set   \t system"))[0] is True


def test_deny_beats_allow(vyos):
    assert classify_config_line(vyos, "set system host-name R1")[0] is True
    ok, reason = classify_config_line(vyos, "set system image foo")
    assert ok is False and reason == "The console profile denies this line."


def test_a_profile_without_config_rules_refuses_every_line(tmp_path):
    text = (SHIPPED / "ios.yml").read_text()
    bare = console_profiles.load_profile_text(text[: text.index("\nconfig:")] + "\n" + text[text.index("\n# A ping"):],
                                              source="bare")
    assert bare.config is None
    assert classify_config_line(bare, "interface Ethernet0/0") == (
        False, "This console profile does not allow configuration."
    )


def test_explain_config_lines_reports_every_line(vyos):
    explained = explain_config_lines(vyos, ["set  system host-name R1", "commit", "set a\x07", 7])
    assert explained == [
        {"index": 0, "line": "set system host-name R1", "allowed": True, "reason": "The line is allowed."},
        {"index": 1, "line": "commit", "allowed": False,
         "reason": "The line matches none of the forms this console profile allows."},
        {"index": 2, "line": "set a\x07", "allowed": False,
         "reason": "The line must be one line of printable ASCII without control characters."},
        {"index": 3, "line": 7, "allowed": False, "reason": "The line must be text."},
    ]
    with pytest.raises(ConsoleProfileError):
        explain_config_lines(vyos, "set system host-name R1")


def test_lines_past_max_lines_are_refused(ios):
    explained = explain_config_lines(ios, [f"interface Loopback{n}" for n in range(51)])
    assert [item["allowed"] for item in explained] == [True] * 50 + [False]
    assert explained[50]["reason"] == "This console profile takes at most 50 lines in one run."


HOSTILE_CONFIG_LINES = [
    (unit * (4096 // len(unit) + 1))[:limit]
    for limit in (240, 4096)
    for unit in ("set ", "a ", '"', "' ", " #", "#", "ban ", "line c", "cr k z ", "no ", "de ", "$", "a" * 7 + " ")
]


def test_config_patterns_are_cheap_on_hostile_lines(ios, vyos):
    patterns = [
        pattern
        for profile in (ios, vyos)
        for pattern in (*(profile.config.allow or ()), *profile.config.deny, *profile.config.errors)
    ]
    for pattern in patterns:
        compiled = re.compile(pattern)
        for line in HOSTILE_CONFIG_LINES:
            best = float("inf")
            for _ in range(3):
                started = time.perf_counter()
                compiled.fullmatch(line)
                best = min(best, time.perf_counter() - started)
            # Linear patterns take microseconds; headroom for slower CI runners.
            assert best < 0.002, (pattern, line[:20], best)


def test_classifying_many_hostile_lines_stays_fast(ios, vyos):
    started = time.perf_counter()
    for profile in (ios, vyos):
        for line in HOSTILE_CONFIG_LINES * 20:
            classify_config_line(profile, line)
    assert time.perf_counter() - started < 1.0


# ---------------------------------------------------------------------------
# Synthesized definitions
# ---------------------------------------------------------------------------


def test_build_config_definition_ios(ios):
    definition, layout = build_config_definition(
        ios, ["interface Ethernet0/1", " no  shutdown"], definition_id="assistant-config", save=True,
    )
    assert [step.command for step in definition.steps] == [
        "terminal length 0", "configure terminal", "interface Ethernet0/1", "no shutdown", "end", "write memory",
    ]
    assert definition.captures == ("l1", "l2")
    assert [(item.phase, item.expect, item.line) for item in layout] == [
        ("paging_off", "ready", None), ("config_enter", "config", None), ("line", "config", 0),
        ("line", "config", 1), ("config_exit", "ready", None), ("save", "ready", None),
    ]
    assert [step.command for step in definition.restore] == ["terminal length 24"]


def test_build_config_definition_vyos(vyos):
    definition, layout = build_config_definition(
        vyos, ["set system host-name R1"], definition_id="assistant-config", save=True,
    )
    assert [step.command for step in definition.steps] == [
        "set terminal length 0", "configure", "set system host-name R1", "commit", "exit",
        "configure", "save", "exit",
    ]
    assert [item.expect for item in layout] == [
        "ready", "config", "config", "config", "ready", "config", "config", "ready",
    ]
    unsaved, _ = build_config_definition(vyos, ["set system host-name R1"], definition_id="assistant-config", save=False)
    assert [step.command for step in unsaved.steps][-2:] == ["commit", "exit"]


def test_build_config_definition_refuses(ios, vyos):
    with pytest.raises(ConsoleProfileError, match="Line 2 is not allowed"):
        build_config_definition(vyos, ["set a b", "commit"], definition_id="x", save=False)
    with pytest.raises(ConsoleProfileError, match="At least one"):
        build_config_definition(ios, [], definition_id="x", save=False)


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


@pytest.fixture()
def shipped_profiles(cmd_env):
    """The shipped ios and vyos profiles, with short time limits."""
    for name in ("ios", "vyos"):
        text = re.sub(r"(?m)^limits: .*$", SHORT_LIMITS, (SHIPPED / f"{name}.yml").read_text())
        (cmd_env / "profiles" / f"{name}.yml").write_text(text)
    profiles = load_profiles(cmd_env / "profiles")
    assert profiles["ios"].config is not None and profiles["ios"].limits.step_timeout == 2
    return profiles


@pytest.fixture()
def config_env(shipped_profiles, make_env):
    return make_env


async def apply(env, lines, *, save=False, user=ADMIN):
    return await env.service.apply_config(
        user=user, credential_id=None, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data,
        node_id=NODE_ID, lines=lines, save=save, audit=env.audit,
    )


def statuses(result):
    return [line.status for line in result.lines]


async def released(head):
    """Exactly one lease announcement pair since ``head``."""
    assert await until(lambda: len(lease_events(head)) == 2)
    assert [event["active"] for event in lease_events(head)] == [True, False]
    assert all(event["owner"] == "assistant" for event in lease_events(head))


@pytest.mark.asyncio
async def test_ios_lines_are_applied_and_saved(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))
    head = ws_hub.head_seq(EVENT_KEY)
    lines = ["interface Ethernet0/1", "ip address 10.0.0.1 255.255.255.0", "no shutdown", "exit", "router ospf 1"]

    result = await apply(env, lines, save=True)

    assert (result.status, result.reason, result.via) == ("applied", None, "headless"), result
    assert (result.committed, result.saved, result.discarded) == (None, True, None)
    assert statuses(result) == ["ok"] * 5
    assert [line.line for line in result.lines] == lines
    assert env.fake.submitted == ["terminal length 0", "configure terminal", *lines, "end", "write memory",
                                  "terminal length 24"]
    assert env.fake.config_lines == ["interface Ethernet0/1", "ip address 10.0.0.1 255.255.255.0", "no shutdown",
                                     "router ospf 1"]
    assert env.fake.saved == env.fake.config_lines
    assert env.fake.mode == "privileged" and env.fake.terminal_length == 24
    await released(head)
    await env.settled()
    (event, detail), = env.reports
    assert event == "console.config"
    assert detail["status"] == "applied" and detail["lines"] == 5 and detail["ok"] == 5 and detail["saved"] is True
    assert "interface" not in json.dumps(detail)
    record = env.runner.get_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=result.run_id)
    assert record["status"] == "succeeded" and record["snippet_id"] == lcc.CONFIG_DEFINITION_ID


@pytest.mark.asyncio
async def test_vyos_signs_in_then_commits_and_saves(config_env):
    env = await config_env(FakeVyos(banner=True), template="vyos", node_type="qemu")
    head = ws_hub.head_seq(EVENT_KEY)
    lines = ["set system host-name R1", 'set interfaces ethernet eth1 description "to R2"',
             "delete interfaces ethernet eth2 address"]

    result = await apply(env, lines, save=True)

    assert (result.status, result.reason) == ("applied", None), result
    assert (result.committed, result.saved) == (True, True)
    assert statuses(result) == ["ok"] * 3
    assert env.fake.submitted == [
        "vyos", "set terminal length 0", "configure", *lines, "commit", "exit",
        "configure", "save", "exit", "set terminal length 24",
    ]
    assert env.fake.secrets == ["vyos"]  # the sign-in password, typed unrecorded
    assert env.fake.committed == lines and env.fake.saved == lines and env.fake.pending == []
    assert env.fake.mode == "op" and env.fake.terminal_length == 24
    await released(head)
    await env.settled()


@pytest.mark.asyncio
async def test_vyos_without_save_commits_only(config_env):
    env = await config_env(FakeVyos(banner=True), template="vyos", node_type="qemu")

    result = await apply(env, ["set system host-name R1"])

    assert (result.status, result.committed, result.saved) == ("applied", True, None)
    assert "save" not in env.fake.submitted and env.fake.saved is None
    await env.settled()


@pytest.mark.asyncio
async def test_ios_line_error_stops_discards_and_leaves_the_rest_unsent(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))
    head = ws_hub.head_seq(EVENT_KEY)

    result = await apply(env, ["interface Ethernet0/1", "bad command", "no shutdown"], save=True)

    assert (result.status, result.reason) == ("failed", "line_error"), result
    assert statuses(result) == ["ok", "error", "not_sent"]
    assert "% Invalid input detected" in result.lines[1].output
    assert result.lines[2].output == ""
    assert result.discarded is True and result.saved is False and result.committed is None
    assert "Line" not in (result.message or "") or "Invalid input" in result.message
    assert env.fake.submitted == ["terminal length 0", "configure terminal", "interface Ethernet0/1", "bad command",
                                  "end", "terminal length 24"]
    assert env.fake.mode == "privileged" and env.fake.terminal_length == 24 and env.fake.saved is None
    await released(head)
    await env.settled()
    record = env.runner.get_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=result.run_id)
    assert record["status"] == "failed" and record["discard"] == [{"command": "end", "status": "done"}]
    assert record["unresolved_settings"] == []


@pytest.mark.asyncio
async def test_vyos_line_error_discards_uncommitted_lines(config_env):
    env = await config_env(FakeVyos(banner=True), template="vyos", node_type="qemu")
    head = ws_hub.head_seq(EVENT_KEY)

    result = await apply(env, ["set system host-name R1", "set bad path", "set system time-zone UTC"])

    assert (result.status, result.reason, result.committed) == ("failed", "line_error", False), result
    assert statuses(result) == ["ok", "error", "not_sent"]
    assert "Set failed" in result.lines[1].output
    assert result.discarded is True
    assert env.fake.submitted[-2:] == ["exit discard", "set terminal length 24"]
    assert "commit" not in env.fake.submitted
    assert env.fake.pending == [] and env.fake.committed == [] and env.fake.mode == "op"
    await released(head)
    await env.settled()


@pytest.mark.asyncio
async def test_vyos_commit_failure_discards(config_env):
    device = FakeVyos(banner=True)
    device.commit_fails = True
    env = await config_env(device, template="vyos", node_type="qemu")
    head = ws_hub.head_seq(EVENT_KEY)

    result = await apply(env, ["set interfaces ethernet eth1 address 10.0.0.1/24"], save=True)

    assert (result.status, result.reason) == ("failed", "commit_failed"), result
    assert statuses(result) == ["ok"]
    assert (result.committed, result.saved, result.discarded) == (False, False, True)
    assert "[[interfaces ethernet eth1]] failed" in result.message
    assert env.fake.submitted[-3:] == ["commit", "exit discard", "set terminal length 24"]
    assert env.fake.pending == [] and env.fake.committed == [] and env.fake.saved is None
    await released(head)
    await env.settled()


@pytest.mark.asyncio
async def test_vyos_save_failure_keeps_the_applied_commit(config_env):
    device = FakeVyos(banner=True)
    device.save_fails = True
    env = await config_env(device, template="vyos", node_type="qemu")

    result = await apply(env, ["set system host-name R1"], save=True)

    assert (result.status, result.reason) == ("applied", "save_failed"), result
    assert (result.committed, result.saved) == (True, False)
    assert env.fake.committed == ["set system host-name R1"] and env.fake.saved is None
    # Configuration mode left again (nothing uncommitted to lose), paging restored.
    assert env.fake.submitted[-3:] == ["save", "exit discard", "set terminal length 24"]
    assert env.fake.mode == "op" and env.fake.terminal_length == 24
    await env.settled()


@pytest.mark.asyncio
async def test_a_line_that_leaves_configuration_mode_aborts(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))
    head = ws_hub.head_seq(EVENT_KEY)

    result = await apply(env, ["exit", "interface Ethernet0/1"])

    assert (result.status, result.reason) == ("failed", "left_config_mode"), result
    assert statuses(result) == ["error", "not_sent"]
    assert result.discarded is None  # already out of configuration mode: nothing to discard
    assert env.fake.submitted == ["terminal length 0", "configure terminal", "exit", "terminal length 24"]
    assert env.fake.mode == "privileged" and env.fake.config_lines == []
    await released(head)
    await env.settled()


@pytest.mark.asyncio
async def test_a_refused_line_means_nothing_is_typed(config_env, audit_events):
    env = await config_env(FakeVyos(banner=False), template="vyos", node_type="qemu")
    head = ws_hub.head_seq(EVENT_KEY)

    result = await apply(env, ["set system host-name R1", "set system host-name $(reboot)", "commit"], save=True)

    assert (result.status, result.reason, result.run_id, result.via) == ("not_run", "lines_refused", None, None)
    assert [dict(item) for item in result.refused] == [
        {"index": 1, "reason": "The line uses '$', a character this console would interpret."},
        {"index": 2, "reason": "The line matches none of the forms this console profile allows."},
    ]
    assert statuses(result) == ["not_sent"] * 3
    await asyncio.sleep(0.3)
    assert env.fake.received == []
    assert lease_events(head) == []
    assert not env.recorder._sessions and not env.runner._runs
    assert not cs.runs_root(env.lab_file, LAB_ID).exists() or not any(cs.runs_root(env.lab_file, LAB_ID).iterdir())
    assert env.reports == []


@pytest.mark.asyncio
async def test_too_many_lines_are_refused_with_their_indexes(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))

    result = await apply(env, [f"interface Loopback{n}" for n in range(52)])

    assert result.status == "not_run"
    assert [item["index"] for item in result.refused] == [50, 51]
    assert env.fake.received == []


@pytest.mark.asyncio
@pytest.mark.parametrize("lines", [[], "interface Ethernet0/1", None])
async def test_lines_must_be_a_non_empty_list(config_env, lines):
    env = await config_env(FakeIol(setup=False, mode="privileged"))

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await apply(env, lines)

    assert refused.value.reason == "invalid_lines" and refused.value.code == 400
    assert env.fake.received == []


@pytest.mark.asyncio
async def test_a_profile_without_config_rules_is_refused(config_env):
    env = await config_env(FakeVyos(banner=True), template="vyos-bare", node_type="qemu")

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await apply(env, ["set system host-name R1"])

    assert refused.value.reason == "config_unsupported" and refused.value.code == 422
    assert env.fake.received == []


@pytest.mark.asyncio
async def test_on_a_shared_console_at_the_prompt_the_run_uses_it(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await asyncio.sleep(0.3)
    head = ws_hub.head_seq(EVENT_KEY)

    result = await apply(env, ["interface Ethernet0/1", "no shutdown"])

    assert (result.status, result.via) == ("applied", "shared"), result
    assert "Router(config-if)#" in viewer.seen  # the user watched the run
    assert not session.console_busy and not session.endpoint_busy
    await released(head)
    await viewer.type("show vrrp\r")  # input is the user's again
    assert await until(lambda: "show vrrp" in env.fake.submitted)


@pytest.mark.asyncio
async def test_a_shared_console_in_configuration_mode_is_refused_untouched(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))
    session, viewer = await env.browser()
    await viewer.type("configure terminal\r")
    await viewer.wait_for("Router(config)#")
    await asyncio.sleep(0.3)
    received = list(env.fake.received)
    head = ws_hub.head_seq(EVENT_KEY)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await apply(env, ["interface Ethernet0/1"])

    assert refused.value.reason == "user_busy"
    assert env.fake.received == received and env.fake.mode == "config"
    assert not session.console_busy
    await released(head)


@pytest.mark.asyncio
async def test_a_hung_line_is_interrupted_then_discarded(config_env):
    device = FakeIol(setup=False, mode="privileged")
    device.pause["interface Ethernet0/2"] = 30
    env = await config_env(device)
    head = ws_hub.head_seq(EVENT_KEY)

    result = await apply(env, ["interface Ethernet0/1", "interface Ethernet0/2", "no shutdown"], save=True)

    assert (result.status, result.reason) == ("failed", "prompt_timeout"), result
    assert statuses(result) == ["ok", "error", "not_sent"]
    assert device.aborts == 1  # the profile's interrupt key (Ctrl-^) stopped it
    assert result.discarded is True and result.saved is False
    assert env.fake.submitted[-2:] == ["end", "terminal length 24"]
    assert env.fake.mode == "privileged" and env.fake.terminal_length == 24 and env.fake.saved is None
    await released(head)
    await env.settled()


@pytest.mark.asyncio
async def test_a_hung_vyos_line_is_interrupted_then_discarded(config_env):
    device = FakeVyos(banner=True)
    device.pause["set system host-name R2"] = 30
    env = await config_env(device, template="vyos", node_type="qemu")

    result = await apply(env, ["set system host-name R1", "set system host-name R2"])

    assert (result.status, result.reason, result.committed) == ("failed", "prompt_timeout", False), result
    assert device.aborts == 1 and result.discarded is True
    assert device.pending == [] and device.committed == [] and device.mode == "op"
    assert env.fake.submitted[-2:] == ["exit discard", "set terminal length 24"]
    await env.settled()


@pytest.mark.asyncio
async def test_a_log_message_after_the_prompt_is_answered_with_the_redisplay_key(config_env, monkeypatch):
    """IOS without ``logging synchronous`` prints %SYS-5-CONFIG_I after ``end``
    and no new prompt: Ctrl-R redraws it."""
    monkeypatch.setattr(lcc, "NUDGE_QUIET", 0.5)  # the test profile's step timeout is 2 s
    env = await config_env(FakeIol(setup=False, mode="privileged", config_log=True))

    result = await apply(env, ["interface Ethernet0/1"], save=True)

    assert (result.status, result.reason, result.saved) == ("applied", None, True), result
    keys = "".join(env.fake.received)
    assert "\x12" in keys[keys.index("end\r"):keys.index("write memory")]
    await env.settled()


@pytest.mark.asyncio
async def test_lines_are_redacted_in_the_run_record_and_captures(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))
    secret = "Foo-Secr3t-9"

    result = await apply(env, [f"username admin secret 0 {secret}", f"enable secret {secret}"])

    assert result.status == "applied", result
    assert f"username admin secret 0 {secret}" in env.fake.submitted  # the device got the real line
    record = env.runner.get_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=result.run_id)
    commands = [step["command"] for step in record["plan"]]
    assert "username admin secret [redacted]" in commands and "enable secret [redacted]" in commands
    assert secret not in json.dumps(record)
    run_dir = cs.runs_root(env.lab_file, LAB_ID) / result.run_id
    files = [path for path in run_dir.iterdir() if path.is_file()]
    assert files and all(secret not in path.read_text() for path in files)
    assert all(secret not in line.output for line in result.lines)
    assert secret not in repr(env.reports)
    await env.settled()


@pytest.mark.asyncio
async def test_cancelling_the_caller_discards_and_releases(config_env):
    device = FakeVyos(banner=True)
    device.pause["set system host-name R2"] = 30
    env = await config_env(device, template="vyos", node_type="qemu")
    head = ws_hub.head_seq(EVENT_KEY)

    task = asyncio.create_task(apply(env, ["set system host-name R1", "set system host-name R2"]))
    assert await until(lambda: "set system host-name R2" in device.submitted, timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await env.settled()
    assert device.aborts == 1
    assert device.pending == [] and device.committed == [] and device.mode == "op"
    assert device.submitted[-2:] == ["exit discard", "set terminal length 24"]
    await released(head)
    (record,) = env.runner.list_runs(lab_file=env.lab_file, lab_id=LAB_ID)
    assert record["status"] == "cancelled"


@pytest.mark.asyncio
async def test_a_second_run_of_the_same_user_is_refused(config_env):
    device = FakeIol(setup=False, mode="privileged")
    device.pause["interface Ethernet0/2"] = 1.0
    env = await config_env(device)

    task = asyncio.create_task(apply(env, ["interface Ethernet0/2"]))
    assert await until(lambda: "interface Ethernet0/2" in device.submitted, timeout=10)
    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await apply(env, ["interface Ethernet0/3"])
    assert refused.value.reason == "run_in_progress"
    device.release.set()
    result = await task
    assert result.status == "applied", result
    await env.settled()
