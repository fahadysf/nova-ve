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

from types import SimpleNamespace

from app.services import console_profiles, mcp_tools
from app.services import console_snippets as cs
from app.services import lab_console_commands as lcc
from app.services.console_profiles import (
    ConsoleProfileError,
    build_config_definition,
    classify_config_line,
    explain_config_lines,
    load_profiles,
)
from app.services.console_recording import lab_recordings_dir
from app.services.ws_hub import ws_hub
from app.services.node_runtime_service import NodeRuntimeService
from tests.console_fakes import IOS_INVALID, FakeIol, FakeVyos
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
        ("ban 1000", False),  # any `ban` abbreviation: write `bandwidth` in full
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
        # Free text, interactive questions and prompt changes (#562 review).
        ("certificate ca 01", False),
        ("cert ca 01", False),
        ("crypto pki import TP pem terminal", False),
        ("crypto key import rsa K pem terminal", False),
        ("cry k imp rsa K terminal", False),
        ("menu M title ^x^", False),
        ("menu M command 1 show ver", False),
        ("crypto key generate rsa", False),
        ("crypto key generate rsa general-keys", False),
        ("crypto key generate rsa modulus 2048", True),
        ("crypto key generate rsa general-keys modulus 2048", True),
        ("crypto pki authenticate TP", False),
        ("key config-key password-encrypt", False),
        ("key chain K1", True),
        ("prompt R1-%p", False),
        ("no service prompt config", False),
        ("service password-encryption", True),
        # The shortest abbreviations IOS accepts.
        ("sh processing full", False),
        ("li c 0", False),
        ("li con 0", False),
        ("shutdown", True),
        ("sh", True),
        ("no sh", True),
        # Shorter abbreviations (security review).
        ("ban #", False),
        ("ban x", False),
        ("men M title #", False),
        ("c 01", False),
        ("cer 01", False),
        ("config- 0x2142", False),
        ("arp 10.0.0.9 0000.1111.2222 arpa", True),
        # Copies off the device.
        ("archive", False),
        ("arc path flash:x", False),
        ("tftp-server flash:x.bin", False),
        ("ip ftp username x", True),
        ("logging host 10.0.0.9", True),
        ("kron policy-list x", False),
        ("ip http client source-interface Loopback0", True),
        ("event x tftp://10.0.0.9/x", False),
        ("snmp-server host 10.0.0.9 version 2c x", True),
        ("description see https://example.test/x", False),
        ("description tftp: x", False),
        ("description scp:x", False),
        ("description ftp://x", False),
        # Sign-in lockout (re-review).
        ("aaa new-model", False),
        ("aaa authentication login default group tacacs+", False),
        ("aa new-model", False),
        ("no aaa new-model", False),
        ("no username bob", False),
        ("no user bob", False),
        ("username bob privilege 15 secret 0 x", True),
        ("ba 1000", False),
        ("bandwidth 1000", True),
        ("hostn R9", True),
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
        # Commands run as root, and sign-in lockout (#562 review).
        ("set system task-scheduler task t executable path /bin/sh", False),
        ("delete system task-scheduler task t", False),
        ("set service event-handler event e script path /config/x", False),
        ("set container name c image alpine", False),
        ("delete container name c", False),
        ("delete system login", False),
        ("delete system login user vyos", False),
        ("delete system login user vyos authentication public-keys k", False),
        ("set system login user ops authentication plaintext-password Pw-2", True),
        ("set service ssh port 22", True),
        # No shell options; quoted values are never altered by normalising.
        ("set -o vi", False),
        ("set x -e", False),
        ("delete interfaces -x", False),
        ('set interfaces ethernet eth1 description "a  b"', False),
        ('set interfaces ethernet eth1 description "a\tb"', False),
        ('set interfaces ethernet eth1 description "a b"', True),
        ("set interfaces   ethernet eth1  description 'x y'", True),
        # Settings that run a program as root (security review).
        ("set high-availability vrrp group G health-check script /config/x", False),
        ("set high-availability vrrp group G transition-script master /config/x", False),
        ('set interfaces openvpn vtun9 openvpn-option "--script-security 2"', False),
        ('set interfaces openvpn vtun9 openvpn-option "--up /config/x"', False),
        ("set load-balancing wan hook /config/x", False),
        ("set service snmp script-extensions extension-name x script /config/x", False),
        ("set service pppoe-server extended-scripts on-up /config/x", False),
        ("set system sysctl parameter kernel.modprobe value /tmp/x", False),
        ("set service salt-minion master 10.0.0.9", False),
        ("set service https api keys id k key K", False),
        ("set service ids ddos-protection alert-script /config/x", False),
        ("set service https listen-address 10.0.0.1", True),
        ("delete high-availability vrrp group G health-check", True),
        # vbash removes quotes before the words reach VyOS.
        ("delete system login 'user'", False),
        ('delete system "login"', False),
        ("set system 'task-scheduler'", False),
        # Copies off the device.
        ("set system config-management commit-archive location x", False),
        ('set system config-management commit-archive location "scp://u@h/x"', False),
        ('set service monitoring telegraf influxdb url "http://10.0.0.9"', False),
        # Sign-in lockout and copies off the device (re-review).
        ("delete system login user vyos authentication", False),
        ("delete system login user vyos authentication plaintext-password", False),
        ("set system login user vyos authentication otp key K", False),
        ("set system login user vyos authentication plaintext-password Pw-3", True),
        ("set service tftp-server directory /config", False),
        ("set service config-sync secondary address 10.0.0.2", False),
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
        ("set " + "a " * 3000, "longer than 4096"),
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


async def apply(env, lines, *, save=False, user=ADMIN, expected_host=None):
    return await env.service.apply_config(
        user=user, credential_id=None, lab_file=env.lab_file, lab_id=LAB_ID, lab_data=env.lab_data,
        node_id=NODE_ID, lines=lines, save=save, audit=env.audit, expected_host=expected_host,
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
    assert result.rolled_back is False  # IOS: the first line stays applied
    assert "bad command" not in result.message and result.message.startswith("Line 2 reported an error")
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
    assert result.discarded is True and result.rolled_back is True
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
    # Parts of a failed commit may have been committed: unknown.
    assert (result.committed, result.saved, result.discarded, result.rolled_back) == (False, False, True, None)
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
    assert (result.committed, result.saved, result.rolled_back) == (True, False, None)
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
    assert statuses(result) == ["ok", "unknown", "not_sent"]
    assert result.rolled_back is False  # IOS: the first line stays applied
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


ABBREVIATED_SECRETS = [
    ("username admin secret 0 Foo-Secr3t-9", "Foo-Secr3t-9"),
    ("username admin pass 0 hunter2", "hunter2"),
    ("username ops sec 0 Hunt3r-sec", "Hunt3r-sec"),
    ("enable sec 0 Topsecret", "Topsecret"),
    ("enable pass Enpass-77", "Enpass-77"),
    ("snmp-server comm PUBLIC-RO RO", "PUBLIC-RO"),
    ("tacacs-server ke Tac-K3y", "Tac-K3y"),
]


@pytest.mark.asyncio
async def test_lines_are_redacted_in_the_record_captures_and_recording(config_env, monkeypatch):
    env = await config_env(FakeIol(setup=False, mode="privileged"))
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await asyncio.sleep(0.3)
    session.start_recording()
    lines = [line for line, _secret in ABBREVIATED_SECRETS]
    secrets = [secret for _line, secret in ABBREVIATED_SECRETS]

    result = await apply(env, [*lines, "bad line"])

    session.stop_recording()
    assert (result.status, result.reason, result.via) == ("failed", "line_error", "shared"), result
    start = env.fake.submitted.index("configure terminal") + 1
    assert env.fake.submitted[start:start + len(lines)] == lines  # the device got the real lines
    record = env.runner.get_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=result.run_id)
    commands = [step["command"] for step in record["plan"]]
    assert commands[2:2 + len(lines)] == [line.split()[0] + " [redacted]" for line in lines]
    # Step labels and messages name the line by number, never by its text.
    assert record["message"].startswith("Line 8 reported an error: % Invalid input")
    run_dir = cs.runs_root(env.lab_file, LAB_ID) / result.run_id
    files = [path for path in run_dir.iterdir() if path.is_file()]
    for secret in secrets:
        assert secret not in json.dumps(record)
        assert all(secret not in path.read_text() for path in files)
        assert all(secret not in line.output for line in result.lines)
        assert secret not in repr(env.reports)
    # The recording's keystrokes hold the redacted lines; the device's echo is
    # kept as the console showed it, and redacted when the assistant reads it.
    recordings = list((lab_recordings_dir(env.lab_file, LAB_ID) / str(NODE_ID)).iterdir())
    cast = next(path for path in recordings if path.suffix == ".cast")
    inputs = "".join(json.loads(line)[2] for line in cast.read_text().splitlines()[1:] if json.loads(line)[1] == "i")
    assert "username [redacted]\r" in inputs
    assert not any(secret in inputs for secret in secrets)
    log = next(path for path in recordings if path.suffix == ".log")
    assert "hunter2" in log.read_text()

    async def rest(request, credential, method, path, **kwargs):
        return {"data": {"text": log.read_text(), "truncated": False}}

    monkeypatch.setattr(mcp_tools, "_rest", rest)
    monkeypatch.setattr(mcp_tools, "_filename", lambda principal, lab: EVENT_KEY)
    read = await mcp_tools._read_recording(None, None, None, SimpleNamespace(
        lab=EVENT_KEY, recording_id=f"{NODE_ID}--{cast.name}", offset=0, limit=20000,
    ))
    assert "Router(config)#username [redacted]" in read["text"]
    assert not any(secret in read["text"] for secret in secrets)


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
    record = env.runner.list_runs(lab_file=env.lab_file, lab_id=LAB_ID)[0]
    assert [entry["status"] for entry in record["sent"]][-1] == "unknown"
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


@pytest.mark.asyncio
async def test_an_ios_sub_mode_outside_config_is_configuration_mode(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))

    result = await apply(env, ["ip dhcp pool LAN", "network 10.0.0.0 255.255.255.0", "exit", "interface Ethernet0/1"])

    assert (result.status, result.reason) == ("applied", None), result
    assert env.fake.config_lines == ["ip dhcp pool LAN", "network 10.0.0.0 255.255.255.0", "interface Ethernet0/1"]
    await env.settled()


@pytest.mark.asyncio
async def test_an_unknown_configuration_prompt_is_still_backed_out(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))

    result = await apply(env, ["interface Ethernet0/1", "odd-mode", "no shutdown"])

    assert (result.status, result.reason) == ("failed", "prompt_timeout"), result
    assert statuses(result) == ["ok", "unknown", "not_sent"]
    # Its prompt ends in ")#": discard ran without a recognized prompt.
    assert result.discarded is True and result.rolled_back is False
    assert env.fake.submitted[-2:] == ["end", "terminal length 24"]
    assert env.fake.mode == "privileged" and env.fake.terminal_length == 24
    await env.settled()


@pytest.mark.asyncio
async def test_an_unreachable_prompt_reports_discarded_false(config_env):
    class Stuck(FakeIol):
        async def abort(self, send):
            return None

        async def redisplay(self, send):
            return None

    device = Stuck(setup=False, mode="privileged")
    device.pause["interface Ethernet0/2"] = 30
    device.ABORT_KEY = "\x00"  # nothing stops the hung line
    env = await config_env(device)

    result = await apply(env, ["interface Ethernet0/2"])

    assert (result.status, result.reason, result.discarded) == ("failed", "prompt_timeout", False), result
    assert result.unresolved_settings == ("paging",)
    await env.settled()


@pytest.mark.asyncio
async def test_information_lines_starting_with_percent_are_not_errors(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))

    result = await apply(env, ["crypto key generate rsa modulus 2048", "ip http secure-server"])

    assert (result.status, result.reason) == ("applied", None), result
    assert "% Generating 2048 bit RSA keys" in result.lines[0].output
    await env.settled()


@pytest.mark.asyncio
async def test_a_question_fails_the_line_then_is_answered_no(config_env):
    device = FakeIol(setup=False, mode="privileged")
    device.rsa_keys = 1  # keys exist: generating asks whether to replace them
    env = await config_env(device)

    result = await apply(env, ["interface Ethernet0/1", "crypto key generate rsa modulus 2048", "no shutdown"])

    assert (result.status, result.reason) == ("failed", "needs_confirmation"), result
    assert statuses(result) == ["ok", "error", "not_sent"]
    assert "[yes/no]" in result.lines[1].output
    # Answered no, then backed out: the keys were not replaced.
    crypto = env.fake.submitted.index("crypto key generate rsa modulus 2048")
    assert env.fake.submitted[crypto + 1:] == ["no", "end", "terminal length 24"]
    assert device.rsa_keys == 1 and env.fake.mode == "privileged"
    assert result.discarded is True
    await env.settled()


@pytest.mark.asyncio
async def test_a_slow_commit_is_waited_for_not_interrupted(config_env):
    device = FakeVyos(banner=True)
    device.pause["commit"] = 3.0  # longer than the 2 s step timeout
    env = await config_env(device, template="vyos", node_type="qemu")

    result = await apply(env, ["set system host-name R1"], save=True)

    assert (result.status, result.reason) == ("failed", "prompt_timeout"), result
    assert result.committed is None and result.saved is False and result.rolled_back is None
    assert device.aborts == 0 and "\x03" not in "".join(device.received)
    # The commit finished on its own; nothing was left uncommitted to discard.
    assert device.committed == ["set system host-name R1"] and device.pending == []
    assert device.submitted[-2:] == ["exit discard", "set terminal length 24"] and device.mode == "op"
    await env.settled()


@pytest.mark.asyncio
async def test_a_failing_paging_restore_is_reported(config_env):
    class NoRestore(FakeIol):
        async def answer(self, line, send):
            if line == "terminal length 24":
                await send(IOS_INVALID + self.prompt())
                return
            await super().answer(line, send)

    env = await config_env(NoRestore(setup=False, mode="privileged"))

    result = await apply(env, ["interface Ethernet0/1"])

    assert (result.status, result.unresolved_settings) == ("applied", ("paging",)), result
    await env.settled()


@pytest.mark.asyncio
async def test_a_request_far_over_the_line_limit_is_refused_unread(config_env, monkeypatch):
    env = await config_env(FakeIol(setup=False, mode="privileged"))
    checked = []
    monkeypatch.setattr(console_profiles, "explain_config_lines", lambda *args: checked.append(args))

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await apply(env, ["interface Ethernet0/1"] * 101)

    assert refused.value.reason == "invalid_lines" and checked == []


@pytest.mark.asyncio
async def test_a_definition_that_cannot_be_built_is_invalid_lines(config_env, monkeypatch):
    env = await config_env(FakeIol(setup=False, mode="privileged"))

    def broken(*args, **kwargs):
        raise ConsoleProfileError("steps must have between 1 and 64 entries.")

    monkeypatch.setattr(console_profiles, "build_config_definition", broken)
    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await apply(env, ["interface Ethernet0/1"])

    assert (refused.value.reason, refused.value.code) == ("invalid_lines", 400)
    assert env.fake.received == []

IOS_AMBIGUOUS = '% Ambiguous command:  "{line}"\r\n'


class QuotingIol(FakeIol):
    """Answers ``snmp-server c ...`` as real IOS does: quoting the line."""

    async def answer(self, line, send):
        if self.mode == "config" and line.startswith("snmp-server c "):
            await send(IOS_AMBIGUOUS.format(line=line) + self.prompt())
            return
        await super().answer(line, send)


class ScrollingIol(FakeIol):
    """Echoes a long line as IOS does past the terminal width: ``$`` and the
    line shifted, so the echo never matches the line."""

    async def echo(self, char, send):
        if len(self.typed) == 30:
            await send("\x08" * 10 + "$" + self.typed[-19:])
        await send(char)


def _no_secret_anywhere(env, result, secret):
    record = env.runner.get_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=result.run_id)
    run_dir = cs.runs_root(env.lab_file, LAB_ID) / result.run_id
    assert secret not in json.dumps(record)
    assert secret not in (result.message or "")
    assert all(secret not in path.read_text() for path in run_dir.iterdir() if path.is_file())
    assert all(secret not in line.output for line in result.lines)
    assert all(secret not in line.line for line in result.redacted().lines)


@pytest.mark.asyncio
async def test_device_output_quoting_a_line_is_scrubbed_everywhere(config_env):
    env = await config_env(QuotingIol(setup=False, mode="privileged"))

    result = await apply(env, ["snmp-server c Pub1ic-X9 RO", "interface Ethernet0/1"])

    assert (result.status, result.reason) == ("failed", "line_error"), result
    assert '% Ambiguous command:  "snmp-server [redacted]"' in result.lines[0].output
    assert result.message == 'Line 1 reported an error: % Ambiguous command: "snmp-server [redacted]"'
    _no_secret_anywhere(env, result, "Pub1ic-X9")
    assert result.lines[0].line == "snmp-server c Pub1ic-X9 RO"  # the caller's own line
    assert result.redacted().lines[0].line == "snmp-server [redacted]"
    await env.settled()


@pytest.mark.asyncio
async def test_a_garbled_echo_is_dropped_not_kept(config_env):
    env = await config_env(ScrollingIol(setup=False, mode="privileged"))
    line = "username ops privilege 15 sec 0 Hx7-lon$g-value-1234".replace("$", "S")

    result = await apply(env, [line])

    assert (result.status, result.reason) == ("applied", None), result
    assert "Hx7-lonSg-value-1234" in env.fake.submitted[-3]
    _no_secret_anywhere(env, result, "Hx7-lonSg-value-1234")
    _no_secret_anywhere(env, result, "value-1234")
    await env.settled()


@pytest.mark.asyncio
async def test_the_result_names_the_prompt_and_a_hostname_line_may_change_it(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))

    result = await apply(env, ["hostname R9", "interface Ethernet0/1"])

    assert (result.status, result.reason, result.prompt) == ("applied", None, "Router#"), result
    assert env.fake.hostname == "R9"
    await env.settled()


@pytest.mark.asyncio
async def test_another_devices_prompt_stops_the_run_and_types_nothing_more(config_env):
    class Nested(FakeIol):
        async def answer(self, line, send):
            if self.mode == "config" and line == "jump":
                self.hostname = "R2"
                await send(self.prompt())
                return
            await super().answer(line, send)

    env = await config_env(Nested(setup=False, mode="privileged"))

    result = await apply(env, ["interface Ethernet0/1", "exit", "jump", "no shutdown"])

    assert (result.status, result.reason, result.prompt) == ("failed", "prompt_changed", "Router#"), result
    assert statuses(result) == ["ok", "ok", "error", "not_sent"]
    # Backed out from the recognized prompt only, with no interrupt keys.
    assert result.discarded is True
    assert env.fake.submitted[-3:] == ["jump", "end", "terminal length 24"]
    assert "\x1e" not in env.fake.received and "\x12" not in env.fake.received
    await env.settled()


@pytest.mark.asyncio
async def test_a_failed_vyos_commit_is_not_reported_rolled_back(config_env):
    device = FakeVyos(banner=True)
    device.commit_fails = True
    env = await config_env(device, template="vyos", node_type="qemu")

    result = await apply(env, ["set system host-name R1"])

    assert (result.reason, result.committed, result.discarded, result.rolled_back) == (
        "commit_failed", False, True, None,
    )
    await env.settled()


@pytest.mark.asyncio
async def test_a_headless_console_at_a_question_is_refused(config_env):
    device = FakeIol(setup=False, mode="confirm")
    env = await config_env(device)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await apply(env, ["interface Ethernet0/1"])

    assert refused.value.reason == "console_needs_answer"
    assert "Answer it in the console" in refused.value.message
    assert device.mode == "confirm" and device.submitted == []
    await env.settled()


@pytest.mark.asyncio
async def test_a_shared_console_at_a_question_is_refused_untouched(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))
    session, viewer = await env.browser()
    await viewer.type("configure terminal\r")
    await viewer.wait_for("Router(config)#")
    await viewer.type("no username bob\r")
    await viewer.wait_for("[confirm]")
    await asyncio.sleep(0.3)
    received = list(env.fake.received)

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await apply(env, ["interface Ethernet0/1"])

    assert refused.value.reason == "console_needs_answer"
    assert env.fake.received == received and env.fake.mode == "confirm"


@pytest.mark.asyncio
async def test_a_failure_entering_configuration_mode(config_env):
    class Locked(FakeIol):
        async def answer(self, line, send):
            if line == "configure terminal":
                await send("% Configuration mode is locked by another session\r\n" + self.prompt())
                return
            await super().answer(line, send)

    env = await config_env(Locked(setup=False, mode="privileged"))

    result = await apply(env, ["interface Ethernet0/1"])

    assert (result.status, result.reason, result.rolled_back) == ("failed", "config_enter_failed", None), result
    assert statuses(result) == ["not_sent"]
    assert env.fake.submitted[-1] == "terminal length 24" and env.fake.mode == "privileged"
    await env.settled()


@pytest.mark.asyncio
async def test_a_console_that_closes_mid_run_stops_without_backing_out(config_env):
    device = FakeIol(setup=False, mode="privileged")
    device.pause["interface Ethernet0/2"] = 30
    env = await config_env(device)
    head = ws_hub.head_seq(EVENT_KEY)

    task = asyncio.create_task(apply(env, ["interface Ethernet0/1", "interface Ethernet0/2", "no shutdown"]))
    assert await until(lambda: "interface Ethernet0/2" in device.submitted, timeout=10)
    (session,) = [item for item in env.recorder._sessions.values() if item.headless]
    await session.close()
    result = await task

    assert (result.status, result.reason) == ("failed", "console_disconnected"), result
    assert statuses(result) == ["ok", "unknown", "not_sent"]
    assert "end" not in device.submitted
    await released(head)
    await env.settled()


@pytest.mark.asyncio
async def test_a_node_that_stops_mid_run_stops_without_backing_out(config_env, monkeypatch):
    device = FakeIol(setup=False, mode="privileged")
    device.pause["interface Ethernet0/2"] = 30
    env = await config_env(device)

    task = asyncio.create_task(apply(env, ["interface Ethernet0/1", "interface Ethernet0/2"]))
    assert await until(lambda: "interface Ethernet0/2" in device.submitted, timeout=10)
    monkeypatch.setattr(NodeRuntimeService, "runtime_generation", lambda self, lab_id, node_id: None)
    result = await task

    assert (result.status, result.reason) == ("failed", "node_stopped"), result
    assert statuses(result) == ["ok", "unknown"]
    assert "end" not in device.submitted and device.aborts == 0
    await env.settled()


@pytest.mark.asyncio
async def test_a_second_cancel_stops_backing_out(config_env):
    device = FakeIol(setup=False, mode="privileged")
    device.ABORT_KEY = "\x00"  # the interrupt key does not stop the hung line
    device.pause["interface Ethernet0/2"] = 30
    env = await config_env(device)

    task = asyncio.create_task(apply(env, ["interface Ethernet0/2"]))
    assert await until(lambda: "interface Ethernet0/2" in device.submitted, timeout=10)
    (run_id,) = list(env.runner._runs)
    task.cancel()
    assert await until(lambda: "\x1e" in device.received, timeout=10)  # backing out began
    started = time.monotonic()
    env.runner.cancel(lab_file=env.lab_file, lab_id=LAB_ID, run_id=run_id)
    with pytest.raises(asyncio.CancelledError):
        await task
    await env.settled()

    assert time.monotonic() - started < 5
    assert "end" not in device.submitted and "\x12" not in device.received
    record = env.runner.get_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=run_id)
    assert record["status"] == "cancelled" and record["unresolved_settings"] == ["paging"]


@pytest.mark.asyncio
async def test_an_exhausted_cleanup_budget_ends_the_run(config_env, monkeypatch):
    device = FakeIol(setup=False, mode="privileged")
    device.pause["interface Ethernet0/2"] = 30
    env = await config_env(device)
    monkeypatch.setattr(lcc._ConfigRunner, "cleanup_budget", property(lambda self: 0.3))

    started = time.monotonic()
    result = await apply(env, ["interface Ethernet0/2"])

    assert (result.status, result.reason, result.discarded) == ("failed", "prompt_timeout", False), result
    assert result.unresolved_settings == ("paging",)
    assert time.monotonic() - started < 10
    await env.settled()


@pytest.mark.asyncio
async def test_a_run_outliving_the_wait_is_reported_pending(config_env, monkeypatch):
    device = FakeIol(setup=False, mode="privileged")
    device.pause["interface Ethernet0/2"] = 1.0
    env = await config_env(device)
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await asyncio.sleep(0.3)
    device.ABORT_KEY = "\x00"  # backing out then takes seconds
    # The caller stops waiting at once, then gives the run a tenth of a second to end.
    await_run = lcc.ConsoleCommandService._await_run

    async def impatient(self, context, run_id, *, slack=0.0):
        await asyncio.sleep(0.3)
        await await_run(self, context, run_id, slack=-10_000)

    monkeypatch.setattr(lcc.ConsoleCommandService, "_await_run", impatient)
    monkeypatch.setattr(lcc, "CLOSE_TIMEOUT", 0.1)

    result = await apply(env, ["interface Ethernet0/2"])

    assert (result.status, result.via) == ("pending", "shared") and result.run_id, result
    assert await until(lambda: not env.runner._runs, timeout=15)
    record = env.runner.get_run(lab_file=env.lab_file, lab_id=LAB_ID, run_id=result.run_id)
    assert record["status"] in ("cancelled", "failed", "succeeded")


def test_fragments_of_a_line_cover_word_suffixes_and_quoted_values():
    assert lcc._fragments("snmp-server community Pub1ic-X9 RO") == {"community Pub1ic-X9 RO", "Pub1ic-X9 RO"}
    assert "x" not in lcc._fragments("set a b x")
    assert "My Secret" in lcc._fragments('set interfaces ethernet eth1 description "My Secret"')


@pytest.mark.asyncio
async def test_device_output_quoting_part_of_a_line_is_scrubbed(config_env):
    class Fragment(FakeIol):
        async def answer(self, line, send):
            if self.mode == "config" and line.startswith("snmp-server community "):
                await send(f'% Invalid value "{line.split(" ", 2)[2]}"\r\n' + self.prompt())
                return
            await super().answer(line, send)

    env = await config_env(Fragment(setup=False, mode="privileged"))

    result = await apply(env, ["snmp-server community Pub1ic-X9 RO"])

    assert (result.status, result.reason) == ("failed", "line_error"), result
    assert result.lines[0].output.strip() == '% Invalid value "[redacted]"'
    _no_secret_anywhere(env, result, "Pub1ic-X9")
    await env.settled()


@pytest.mark.asyncio
async def test_expected_host_is_checked_before_anything_of_the_run_is_typed(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await apply(env, ["interface Ethernet0/1"], expected_host="R2")

    assert refused.value.reason == "wrong_device"
    assert "terminal length 0" not in env.fake.submitted and "configure terminal" not in env.fake.submitted
    await env.settled()
    result = await apply(env, ["interface Ethernet0/1"], expected_host="router")
    assert result.status == "applied", result
    await env.settled()


@pytest.mark.asyncio
async def test_an_abbreviated_hostname_line_may_change_the_prompt(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))

    result = await apply(env, ["hostn R9", "interface Ethernet0/1"])

    assert (result.status, result.reason, result.prompt) == ("applied", None, "Router#"), result
    assert env.fake.hostname == "R9"
    await env.settled()


def test_command_runs_do_not_treat_confirm_as_a_mode(shipped_profiles):
    ios = shipped_profiles["ios"]
    commands = console_profiles.build_command_definition(ios, ["show version"], definition_id="x")
    config, _layout = build_config_definition(ios, ["interface Ethernet0/1"], definition_id="y", save=False)
    assert "confirm" not in commands.modes and "confirm" in config.modes


def test_configuration_definitions_carry_a_per_run_nonce(ios):
    first, _ = build_config_definition(ios, ["enable secret 0 x"], definition_id="z", save=False)
    second, _ = build_config_definition(ios, ["enable secret 0 x"], definition_id="z", save=False)
    assert first.revision != second.revision


@pytest.mark.asyncio
async def test_a_show_line_ending_in_confirm_does_not_end_a_command_run(config_env):
    class Description(FakeIol):
        async def answer(self, line, send):
            if line == "show interfaces description":
                await send("Interface  Status  Protocol Description\r\nEt0/0  up  up  ask [confirm]")
                await asyncio.sleep(0.4)
                await send("\r\nEt0/1  up  up  uplink\r\n" + self.prompt())
                return
            await super().answer(line, send)

    env = await config_env(Description(setup=False, mode="privileged"))

    result = await env.run(["show interfaces description"])

    assert (result.status, result.reason) == ("succeeded", None), result
    assert "Et0/1  up  up  uplink" in result.outputs[0].output
    await env.settled()
