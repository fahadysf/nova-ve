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
        ("username admin secret 0 Foo", False),  # users are the user's to change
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
        # `pri` may be `privilege` (IOS-XE); `ke` may be `key`.
        ("pri exec level 0 reload", False),
        ("pri", False),
        ("priority-queue out", True),
        ("ke config-key password-encrypt x", False),
        ("ke co x", False),
        ("keepalive 10", True),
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
        ("username bob privilege 15 secret 0 x", False),
        ("ba 1000", False),
        ("bandwidth 1000", True),
        ("hostn R9", True),
        # Enable credentials: a hash or a value the console sign-in does not
        # hold locks out privileged mode, so the user changes them.
        ("enable secret 9 $9$abcdefghijklmn$opqrstuvwxyz", False),
        ("enable secret 5 $1$abcd$efghijklmnop", False),
        ("enable secret 8 $8$abcd$efghijklmnop", False),
        ("enable secret level 15 9 $9$x", False),
        ("enable password 7 0822455D0A16", False),
        ("enable secret 0 Plain", False),
        ("enable secret Plain", False),
        ("enable password Plain", False),
        ("en sec 0 x", False),
        ("ena pas x", False),
        ("enab secr lev 15 5 $1$x", False),
        ("no enable secret", False),
        ("default enable password", False),
        ("encapsulation dot1q 10", True),
        # Start-up Tcl scripts, hosted applications and Call Home.
        ("scripting tcl init flash:x.tcl", False),
        ("scr tcl init flash:x.tcl", False),
        ("iox", False),
        ("no iox", False),
        ("app-hosting appid x", False),
        ("app appid x", False),
        ("call-home", False),
        ("cal profile x", False),
        ("no call-home", False),
        # Every deny also after `no` and `default` (consistency).
        ("no line con 0", False),
        ("default line console 0", False),
        ("def line 0", False),
        ("no do show run", False),
        ("default end", False),
        ("no crypto key zeroize rsa", False),
        ("no c 01", False),
        ("default crypto pki authenticate TP", False),
        # `description` is not `default`: its text may start with any word.
        ("description boot server", True),
        ("description do not use", True),
        ("description end of link", True),
        ("description aaa servers", True),
        ("description line console", True),
        # `do-exec` (IOS XE) is `do`.
        ("do-exec tclsh", False),
        ("do-ex reload", False),
        ("do-exec delete flash:x", False),
        # Every user and enable credential change is the user's.
        ("username ops privilege 15 secret 9 $9$x", False),
        ("username ops autocommand exit", False),
        ("us ops secret 0 x", False),
        ("default username ops", False),
        ("enable algorithm-type scrypt secret Plain", False),
        ("en alg sha256 secret Plain", False),
        # The console line by any number, CNS agents, privilege levels, network
        # configuration at start-up.
        ("line 00", False),
        ("no line 000", False),
        ("cns exec 80", False),
        ("cns config initial 10.0.0.9", False),
        ("no cns id hostname", False),
        ("privilege exec level 1 reload", False),
        ("priv exec level 1 reload", False),
        ("default privilege exec level 1 reload", False),
        ("private-vlan primary", True),
        ("priority 1000", True),
        ("service config", False),
        ("serv con", False),
        ("no service config", False),
        ("service timestamps log datetime msec", True),
        # The shortest abbreviations IOS could accept (deny audit).
        ("enable s 0 x", False),
        ("enable se 0 x", False),
        ("enable p x", False),
        ("enable pa x", False),
        ("enab s 9 $9$abc", False),
        ("ena a sha256 s x", False),
        ("line con0", False),
        ("li c0", False),
        ("al exec x reload", False),
        ("no al exec x", False),
        ("confi 0x2142", False),
        ("conf 0x2142", False),
        ("c self-signed 01", False),
        ("cer ca 01", False),
        ("cry p i TP terminal", False),
        ("cry k i rsa K terminal", False),
        ("crypto pki a TP", False),
        ("key co password-encrypt", False),
        ("ser pro config", False),
        ("ser con", False),
        ("ap appid x", False),
        ("ca profile x", False),
        # ... while these stay allowed.
        ("control-plane", True),
        ("controller E1 0/0", True),
        ("clock timezone UTC 0", True),
        ("class-map match-any X", True),
        ("access-list 10 permit any", True),
        ("crypto isakmp key K address 0.0.0.0", True),
        ("line vty 0 4", True),
        ("ntp server 10.0.0.9", True),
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
        ("set system login user ops authentication plaintext-password Pw-1", False),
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
        ("set system login user ops authentication plaintext-password Pw-2", False),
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
        ("set system login user vyos authentication plaintext-password Pw-3", False),
        ("set service tftp-server directory /config", False),
        ("set service config-sync secondary address 10.0.0.2", False),
        # Sign-in changes that can lock the console out (any user's
        # authentication: a new user cannot be told from an existing one).
        ("set system login user vyos authentication encrypted-password $6$abc$def", False),
        ("set system login user ops authentication encrypted-password '$6$abc'", False),
        ("set system login user vyos disable", False),
        ("set system login user ops authentication public-keys k key AAAAB3Nza", False),
        ("set system login user ops full-name 'Ops Team'", True),
        ("set system login radius server 10.0.0.9 key K", False),
        ("set system login tacacs server 10.0.0.9 key K", False),
        ("set system login user ops level admin", False),  # the console user must not be demoted
        ("set service console-server device ttyS0 speed 9600", False),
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
        "show users | include ^\\*", "terminal length 0", "configure terminal", "interface Ethernet0/1", "no shutdown", "end",
        "write memory",
    ]
    assert definition.captures == ("l1", "l2")
    assert [(item.phase, item.expect, item.line) for item in layout] == [
        ("session_check", "ready", None), ("paging_off", "ready", None), ("config_enter", "config", None),
        ("line", "config", 0),
        ("line", "config", 1), ("config_exit", "ready", None), ("save", "ready", None),
    ]
    assert [step.command for step in definition.restore] == ["terminal length 24"]


def test_build_config_definition_vyos(vyos):
    definition, layout = build_config_definition(
        vyos, ["set system host-name R1"], definition_id="assistant-config", save=True,
    )
    assert [step.command for step in definition.steps] == [
        "tty", "set terminal length 0", "configure", "set system host-name R1", "commit", "exit",
        "configure", "save", "exit",
    ]
    assert [item.expect for item in layout] == [
        "ready", "ready", "config", "config", "config", "ready", "config", "config", "ready",
    ]
    unsaved, _ = build_config_definition(vyos, ["set system host-name R1"], definition_id="assistant-config", save=False)
    assert [step.command for step in unsaved.steps][-2:] == ["commit", "exit"]


def test_build_config_definition_refuses(ios, vyos):
    with pytest.raises(ConsoleProfileError, match="Line 2 is not allowed"):
        build_config_definition(vyos, ["set interfaces ethernet eth1 mtu 1500", "commit"], definition_id="x", save=False)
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
        # A snapshot's export stays within the run's output limit (#563).
        text = text.replace("max_chars: 200000", "max_chars: 60000")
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
    assert env.fake.submitted == ["show users | include ^\\*", "terminal length 0", "configure terminal", *lines, "end", "write memory",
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
        "vyos", "tty", "set terminal length 0", "configure", *lines, "commit", "exit",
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
    assert statuses(result) == ["ok", "error", "not_sent"] and result.changes_sent is True
    assert "% Invalid input detected" in result.lines[1].output
    assert result.lines[2].output == ""
    assert result.discarded is True and result.saved is False and result.committed is None
    assert result.rolled_back is False  # IOS: the first line stays applied
    assert "bad command" not in result.message and result.message.startswith("Line 2 reported an error")
    assert env.fake.submitted == ["show users | include ^\\*", "terminal length 0", "configure terminal", "interface Ethernet0/1", "bad command",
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
    assert env.fake.submitted == ["show users | include ^\\*", "terminal length 0", "configure terminal", "exit", "terminal length 24"]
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
    ("key-string Foo-Secr3t-9", "Foo-Secr3t-9"),
    ("ip ospf authentication-key hunter2", "hunter2"),
    ("crypto isakmp key Hunt3r-sec address 0.0.0.0", "Hunt3r-sec"),
    ("ntp auth 1 md5 Topsecret", "Topsecret"),
    ("ip ospf message-digest-key 1 md5 Enpass-77", "Enpass-77"),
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
    assert commands[3:3 + len(lines)] == [line.split()[0] + " [redacted]" for line in lines]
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
    assert "key-string [redacted]\r" in inputs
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
    assert "Router(config)#key-string [redacted]" in read["text"]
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
    line = "ip ospf message-digest-key 1 md5 Hx7-lonSg-value-1234"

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
    assert result.changes_sent is False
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
    first, _ = build_config_definition(ios, ["ntp authentication-key 1 md5 x"], definition_id="z", save=False)
    second, _ = build_config_definition(ios, ["ntp authentication-key 1 md5 x"], definition_id="z", save=False)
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


@pytest.mark.asyncio
async def test_ios_save_only_runs_the_save_flow_without_entering_configuration(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))

    result = await apply(env, [], save=True)

    assert (result.status, result.reason, result.lines) == ("applied", None, ()), result
    assert (result.committed, result.saved) == (None, True)
    assert env.fake.submitted == ["show users | include ^\\*", "terminal length 0", "write memory", "terminal length 24"]
    assert env.fake.saved == env.fake.config_lines
    await env.settled()
    (event, detail), = env.reports
    assert detail["lines"] == 0 and detail["saved"] is True and detail["status"] == "applied"


@pytest.mark.asyncio
async def test_vyos_save_only_saves_the_committed_configuration(config_env):
    env = await config_env(FakeVyos(banner=True), template="vyos", node_type="qemu")

    result = await apply(env, [], save=True)

    assert (result.status, result.committed, result.saved) == ("applied", None, True), result
    assert env.fake.submitted == ["vyos", "tty", "set terminal length 0", "configure", "save", "exit", "set terminal length 24"]
    assert env.fake.saved == env.fake.committed
    await env.settled()


@pytest.mark.asyncio
async def test_a_failed_save_only_run_reports_it(config_env):
    fake = FakeVyos(banner=True)
    fake.save_fails = True
    env = await config_env(fake, template="vyos", node_type="qemu")

    result = await apply(env, [], save=True)

    assert result.status == "failed" and result.saved is False and env.fake.saved is None
    assert env.fake.mode == "op"
    await env.settled()


@pytest.mark.asyncio
async def test_no_lines_without_save_is_refused_before_anything_attaches(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))

    with pytest.raises(lcc.ConsoleCommandError) as refused:
        await apply(env, [], save=False)

    assert refused.value.reason == "invalid_lines" and env.fake.submitted == []


def test_a_save_only_definition_never_enters_configuration_mode(ios):
    definition, layout = build_config_definition(ios, [], definition_id="save-only", save=True)
    assert [item.phase for item in layout] == ["session_check", "paging_off", "save"]
    with pytest.raises(ConsoleProfileError):
        build_config_definition(ios, [], definition_id="nothing", save=False)


def test_session_check_patterns(ios, vyos):
    ios_pass, vyos_pass = re.compile(ios.config.session_check.passes), re.compile(vyos.config.session_check.passes)
    assert ios.config.session_check.send == "show users | include ^\\*" and vyos.config.session_check.send == "tty"
    for line in ("*  0 con 0                idle                 00:00:00", "* 0 CTY", "*  0 con 0",
                 "*  0 con 0                idle                 00:00:00   "):  # as a real IOL prints it
        assert ios_pass.fullmatch(line), line
    for line in ("*  2 vty 0     admin      idle", "   0 con 0", "*  1 aux 0", "show users | include ^\\*"):
        assert not ios_pass.fullmatch(line), line
    for line in ("/dev/ttyS0", "/dev/ttyS1 ", "/dev/console"):
        assert vyos_pass.fullmatch(line), line
    for line in ("/dev/pts/0", "/dev/tty1", "not a tty", "tty"):
        assert not vyos_pass.fullmatch(line), line


@pytest.mark.asyncio
async def test_a_console_inside_a_session_to_another_ios_device_is_refused(config_env):
    device = FakeIol(setup=False, mode="privileged")
    device.users_line = "vty"
    env = await config_env(device)
    head = ws_hub.head_seq(EVENT_KEY)

    result = await apply(env, ["interface Ethernet0/1"], save=True)

    assert (result.status, result.reason) == ("failed", "nested_session"), result
    assert result.message == "This console is inside a session to another device; close it first."
    assert statuses(result) == ["not_sent"] and result.discarded is None and result.rolled_back is None
    assert env.fake.submitted == ["show users | include ^\\*"]  # nothing but the check itself
    assert result.changes_sent is False
    await released(head)
    await env.settled()


@pytest.mark.asyncio
async def test_a_vyos_shell_on_a_pseudo_terminal_is_refused(config_env):
    device = FakeVyos(banner=True)
    device.tty = "/dev/pts/0"
    env = await config_env(device, template="vyos", node_type="qemu")

    result = await apply(env, ["set system host-name R1"])

    assert (result.status, result.reason) == ("failed", "nested_session"), result
    assert env.fake.submitted[-1] == "tty" and "set terminal length 0" not in env.fake.submitted
    assert env.fake.pending == []
    await env.settled()


@pytest.mark.asyncio
async def test_the_session_check_runs_on_a_shared_console_too(config_env):
    device = FakeIol(setup=False, mode="privileged")
    device.users_line = "vty"
    env = await config_env(device)
    session, viewer = await env.browser()
    await viewer.type("\r")
    await viewer.wait_for("Router#")
    await asyncio.sleep(0.3)

    result = await apply(env, ["interface Ethernet0/1"])

    assert (result.status, result.reason, result.via) == ("failed", "nested_session", "shared"), result
    assert env.fake.submitted[-1] == "show users | include ^\\*" and "terminal length 0" not in env.fake.submitted
    assert not session.console_busy


@pytest.mark.asyncio
async def test_the_ios_tcl_shell_is_leaving_configuration_mode(config_env):
    env = await config_env(FakeIol(setup=False, mode="privileged"))

    result = await apply(env, ["interface Ethernet0/1", "tcl-mode", "no shutdown"])

    assert (result.status, result.reason) == ("failed", "left_config_mode"), result
    assert statuses(result) == ["ok", "error", "not_sent"]
    assert env.fake.submitted[-2:] == ["end", "terminal length 24"] and env.fake.mode == "privileged"
    await env.settled()


@pytest.mark.asyncio
async def test_a_paging_session_check_never_types_a_paging_restore(config_env, shipped_profiles, cmd_env):
    """With an unfiltered `show users`, 30 sessions page at the default length:
    the run stops before turning paging off, so it never restores it."""
    text = (cmd_env / "profiles" / "ios.yml").read_text().replace(
        "session_check: {send: 'show users | include ^\\*'", "session_check: {send: show users"
    )
    (cmd_env / "profiles" / "ios.yml").write_text(text)
    device = FakeIol(setup=False, mode="privileged")
    device.users_rows = 30
    env = await config_env(device)

    result = await apply(env, ["interface Ethernet0/1"])

    assert (result.status, result.reason) == ("failed", "unexpected_paging"), result
    assert "terminal length 24" not in device.submitted and "terminal length 0" not in device.submitted
    assert result.unresolved_settings == () and result.changes_sent is False
    assert device.terminal_length == 24 and device.mode == "privileged"
    await env.settled()


@pytest.mark.asyncio
async def test_the_filtered_session_check_passes_with_many_sessions(config_env):
    device = FakeIol(setup=False, mode="privileged")
    device.users_rows = 30
    env = await config_env(device)

    result = await apply(env, ["interface Ethernet0/1"])

    assert (result.status, result.reason) == ("applied", None), result
    assert device.submitted[0] == "show users | include ^\\*"
    await env.settled()


#: Ordinary lab configuration the IOS denies must never refuse: each denied
#: command's first word must be a prefix of its own keyword, not any word that
#: shares its first letters (`encapsulation`, `conform-action`, `capability`,
#: `evaluate`, `crypto keyring`).
IOS_ORDINARY = [
    'router ospf 1', 'network 10.0.0.0 0.0.0.255 area 0', 'passive-interface default',
    'no passive-interface Ethernet0/0', 'redistribute connected subnets', 'area 1 stub', 'capability vrf-lite',
    'capability opaque', 'router eigrp 10', 'network 10.0.0.0', 'router bgp 65000',
    'neighbor 10.0.0.2 remote-as 65001', 'router rip', 'version 2', 'no auto-summary', 'interface Ethernet0/1',
    'ip address 10.0.0.1 255.255.255.0', 'encapsulation dot1q 10', 'encapsulation ppp', 'no encapsulation ppp',
    'encapsulation frame-relay', 'ppp authentication chap', 'switchport mode access', 'switchport access vlan 10',
    'switchport trunk encapsulation dot1q', 'channel-group 1 mode active', 'standby 1 ip 10.0.0.254',
    'standby 1 priority 110', 'shutdown', 'no shutdown', 'speed 100', 'duplex full', 'description uplink to R2',
    'bandwidth 1000', 'carrier-delay msec 0', 'keepalive 10', 'clock rate 64000', 'cablelength short 133',
    'vlan 10', 'name USERS', 'vtp mode transparent', 'spanning-tree mode rapid-pvst',
    'spanning-tree vlan 10 priority 4096', 'ip access-list extended OUT', 'permit tcp any any eq 22',
    'deny ip any any log', 'evaluate REFL', 'access-list 10 permit any', 'ip access-list extended IN',
    'ip nat inside source list 10 interface Ethernet0/0 overload', 'ip nat inside', 'ip nat outside',
    'ip dhcp pool LAN', 'network 10.0.0.0 255.255.255.0', 'default-router 10.0.0.1', 'dns-server 8.8.8.8',
    'ip dhcp excluded-address 10.0.0.1 10.0.0.10', 'crypto isakmp policy 10', 'encryption aes',
    'encryption aes 256', 'encr aes', 'hash sha256', 'authentication pre-share', 'group 14', 'lifetime 86400',
    'crypto isakmp key K address 0.0.0.0', 'crypto ipsec transform-set TS esp-aes esp-sha-hmac', 'mode tunnel',
    'crypto map CM 10 ipsec-isakmp', 'set peer 10.0.0.2', 'set transform-set TS', 'match address 101',
    'crypto keyring isp', 'pre-shared-key address 0.0.0.0 key K', 'enrollment selfsigned',
    'enrollment terminal', 'crypto pki trustpoint TP', 'subject-name CN=R1', 'class-map match-any VOICE',
    'match dscp ef', 'policy-map QOS', 'class VOICE', 'priority 1000',
    'police 8000 conform-action transmit exceed-action drop', 'conform-action transmit', 'exceed-action drop',
    'service-policy output QOS', 'ntp server 10.0.0.9', 'logging host 10.0.0.9', 'logging buffered 16384',
    'snmp-server community public RO', 'snmp-server location lab', 'ip route 0.0.0.0 0.0.0.0 10.0.0.254',
    'ipv6 unicast-routing', 'mpls ip', 'ip vrf CUST', 'rd 65000:1', 'vrf definition CUST', 'address-family ipv4',
    'track 1 ip sla 1 reachability', 'ip sla 1', 'icmp-echo 10.0.0.2',
    'ip sla schedule 1 life forever start-time now', 'key chain K1', 'key 1', 'key-string K', 'hostname R1',
    'cdp run', 'lldp run', 'control-plane', 'controller E1 0/0', 'clock timezone UTC 0', 'private-vlan primary',
    'line vty 0 4', 'transport input ssh', 'login local', 'exec-timeout 0 0', 'service password-encryption',
    'service timestamps log datetime msec', 'arp 10.0.0.9 0000.1111.2222 arpa', 'ip ftp username x',
    'ip http server', 'default interface Ethernet0/1', 'exit',
]

#: Every short form of a denied IOS command, down to the shortest abbreviation.
IOS_DENIED_SHORT_FORMS = [
    'do show run', 'do-exec tclsh', 'do-ex reload', 'do-exec delete flash:x', 'no do x', 'end', 'default end',
    'boot system flash:x', 'bo system x', 'no boot system', 'conf 0x2142', 'confi 0x2142',
    'config-register 0x2142', 'configuration mode exclusive', 'ba', 'ban motd #x#', 'ban #', 'ban x', 'bann x',
    'banner motd ^x^', 'ba 1000', 'macr name x', 'macro name x', 'men M title #', 'menu M command 1 x', 'c 01',
    'ce 01', 'cer 01', 'cert ca 01', 'certificate self-signed 01', 'c self-signed 01',
    'crypto pki import TP pem terminal', 'cry p i TP terminal', 'cry k i rsa K terminal',
    'crypto key import rsa K pem terminal', 'crypto key generate rsa', 'crypto key generate rsa general-keys',
    'cr k g r', 'crypto pki authenticate TP', 'crypto pki a TP', 'key config-key password-encrypt',
    'key co password-encrypt', 'prompt R1-%p', 'prom x', 'no service prompt config', 'ser pro config',
    'aaa new-model', 'aa new-model', 'no aaa new-model', 'aaa authentication login default group tacacs+',
    'u admin secret 0 x', 'us ops secret 0 x', 'user ops x', 'usern x', 'username admin secret 0 Foo',
    'username ops autocommand exit', 'no username bob', 'default username ops', 'en s 0 x', 'ena s 0 x',
    'enable s 0 x', 'enable se 0 x', 'enable p x', 'enable pa x', 'enab s 9 $9$abc', 'ena a sha256 s x',
    'enable secret 9 $9$x', 'enable password 7 0822', 'enable algorithm-type scrypt secret P', 'no enable secret',
    'line con 0', 'line console 0', 'line con0', 'li c0', 'lin c 0', 'line 0', 'line 00', 'no line con 0',
    'default line console 0', 'priv exec level 1 reload', 'privilege exec level 1 reload', 'tclsh', 'tcl x',
    'shell processing full', 'she x', 'sh processing full', 'al exec x reload', 'ali x', 'alias exec x',
    'kr policy-list x', 'kron x', 'ev x', 'eve manager applet x', 'event manager applet x',
    'scripting tcl init flash:x', 'scr tcl init x', 'iox', 'io', 'no iox', 'ap appid x', 'app appid x',
    'app-hosting appid x', 'ca profile x', 'cal x', 'call-home', 'no call-home', 'cns exec 80', 'cn x', 'ser con',
    'service config', 'no service config', 'crypto key zeroize rsa', 'cry k z', 'archive', 'arc path x',
    'tftp-server flash:x', 'tf x', 'description see https://x/y', 'event x tftp://10.0.0.9/x',
]


@pytest.mark.parametrize("line", IOS_ORDINARY)
def test_ordinary_ios_lab_configuration_is_allowed(ios, line):
    ok, reason = classify_config_line(ios, line)
    assert ok, (line, reason)


@pytest.mark.parametrize("line", IOS_DENIED_SHORT_FORMS)
def test_every_short_form_of_a_denied_ios_command_stays_denied(ios, line):
    assert classify_config_line(ios, line) == (False, "The console profile denies this line."), line


#: Ordinary VyOS lab configuration that must stay allowed.
VYOS_ORDINARY = [
    'set interfaces ethernet eth1 address 10.0.0.1/24', "set interfaces ethernet eth1 description 'Link to R2'",
    'set interfaces ethernet eth1 vif 10 address 10.10.0.1/24', 'set interfaces dummy dum0 address 192.0.2.1/32',
    'set interfaces loopback lo address 192.0.2.2/32', 'set interfaces bridge br0 member interface eth2',
    'set interfaces bridge br0 address 10.20.0.1/24', 'delete interfaces ethernet eth1 address 10.0.0.1/24',
    'set interfaces ethernet eth1 mtu 1500', 'set protocols static route 0.0.0.0/0 next-hop 10.0.0.254',
    'set protocols ospf area 0 network 10.0.0.0/24', 'set protocols ospf parameters router-id 1.1.1.1',
    'set protocols ospf interface eth1 passive', 'set protocols bgp system-as 65000',
    'set protocols bgp neighbor 10.0.0.2 remote-as 65001',
    'set protocols bgp neighbor 10.0.0.2 address-family ipv4-unicast', 'set protocols rip network 10.0.0.0/8',
    'set protocols rip interface eth1', 'set nat source rule 10 outbound-interface name eth0',
    'set nat source rule 10 source address 10.0.0.0/24', 'set nat source rule 10 translation address masquerade',
    'set nat destination rule 10 destination port 2222', 'set nat destination rule 10 inbound-interface name eth0',
    'set nat destination rule 10 translation address 10.0.0.5', 'set firewall ipv4 name OUT rule 10 action accept',
    'set firewall ipv4 name OUT rule 10 protocol tcp', 'set firewall ipv4 name OUT rule 10 destination port 22',
    'set firewall ipv4 name OUT default-action drop', 'set firewall group address-group SERVERS address 10.0.0.5',
    'set service dhcp-server shared-network-name LAN subnet 10.0.0.0/24 range 0 start 10.0.0.100',
    'set service dhcp-server shared-network-name LAN subnet 10.0.0.0/24 default-router 10.0.0.1',
    'set service ssh port 22', 'set service ssh listen-address 10.0.0.1', 'set service lldp interface all',
    'set service ntp server 10.0.0.9', 'set service https listen-address 10.0.0.1',
    'set service snmp community public authorization ro', 'set system host-name R1',
    'set system name-server 10.0.0.9', 'set system time-zone UTC', 'set system domain-name lab.test',
    "set system login user ops full-name 'Ops Team'", 'set system syslog host 10.0.0.9 facility all level info',
    'set system ntp server 10.0.0.9', 'set policy route-map RM rule 10 action permit',
    'set policy prefix-list PL rule 10 prefix 10.0.0.0/8', 'set policy prefix-list PL rule 10 action permit',
    'set vrf name CUST table 100', 'set interfaces ethernet eth2 vrf CUST',
    'set high-availability vrrp group LAN vrid 1', 'set high-availability vrrp group LAN interface eth1',
    'set high-availability vrrp group LAN address 10.0.0.254/24',
    'set high-availability vrrp group LAN priority 200',
    'set high-availability vrrp group LAN track interface eth0', "comment interfaces ethernet eth1 'uplink'",
    'set interfaces ethernet eth1 description "hook it up"',
    'set system static-host-mapping host-name srv inet 10.0.0.5',
    'set interfaces wireguard wg0 address 10.9.0.1/24', 'set interfaces ethernet eth1 speed auto',
    'set interfaces ethernet eth1 duplex auto',
    # Values never match a denied path (pass 4): names, descriptions, levels.
    'set sys host-name zz', 'set policy route-map TRANSIT rule 10 action permit',
    'set policy prefix-list transit rule 10 action permit',
    'set protocols bgp neighbor 10.0.0.2 address-family ipv4-unicast route-map import transit',
    'set interfaces ethernet eth1 description transit', 'set interfaces openvpn vtun0 mode site-to-site',
    'set interfaces openvpn vtun0 remote-host 10.0.0.2', 'set interfaces openvpn vtun0 local-address 10.10.0.1',
    'set system syslog global facility all level alert', 'set interfaces ethernet eth1 description commit',
    'set interfaces ethernet eth1 description event', 'set interfaces ethernet eth1 description task',
    'set interfaces ethernet eth1 description hook', 'set interfaces ethernet eth1 description scripts',
    'set policy route-map al rule 10 action permit', 'set firewall ipv4 name ex default-action drop',
    'set system host-name sa', 'set service snmp community sa authorization ro',
    'set firewall group network-group sa network 10.0.0.0/8',
    "set interfaces ethernet eth1 description 'uplink to system login host'",
    'set interfaces ethernet eth1 description my-script', 'set policy route-map my-script rule 10 action permit',
    'set high-availability vrrp group LAN rfc3768-compatibility',
    'set load-balancing wan interface-health eth0 nexthop 10.0.0.1',
    'set load-balancing wan interface-health eth0 test 10 type ping', 'set load-balancing wan interface-health eth0 test 10 target 10.0.0.1',
    'set service snmp location lab', 'set system config-management commit-revisions 50',
    'set system login user ops full-name Ops',
    # Pass 5: ping health checks and the other accel-ppp servers.
    'set high-availability vrrp group LAN health-check ping 10.0.0.1', 'set high-availability vrrp group LAN health-check interval 5',
    'set high-availability vrrp group LAN health-check failure-count 3',
    'set high-availability virtual-server web real-server 10.0.0.5 health-check port 80',
    'set service l2tp-server authentication mode local', 'set service sstp-server authentication mode local',
    'set service pptp-server authentication mode local',
]

#: VyOS expands abbreviated path words (checked on a 2026.11 rolling node with
#: `compare`: the first three lines changed the host name, created a user and
#: changed the vyos user's password). Every abbreviation of a denied path or
#: keyword is refused, and every verb but `set`, `delete` and `comment`.
VYOS_DENIED_SHORT_FORMS = [
    'set sys login us zzu auth plaintext-password x',
    'set system login user vyos authen plaintext-password x', 'se system host-name R1',
    'del interfaces ethernet eth1 address', 'edit system login', 'run show version', 'rename interfaces x to y',
    'copy interfaces x to y', 'load /config/x', 'merge /config/x', 'save', 'rollback 1', 'commit-confirm 5',
    'commit', 'discard', 'exit', 'top', 'up', 'compare', 'show', 'loadkey x', 'set', 'delete interfaces',
    'set system image default-boot x', 'set sy i x', 'set system im x', 'delete system con',
    'set system console device ttyS0', 'set sy c x', 'set system task-scheduler task t executable path /bin/sh',
    'set sy t task t', 'set system task t', 'delete system ta x', 'set service event-handler event e',
    'set ser ev event e', 'set service e x', 'set container name c image x', 'set cont name c', 'set c x',
    'delete container name c', 'delete co name c', 'delete system login', 'delete system lo', 'delete sys l u x',
    'delete system login user vyos authentication', "delete system login 'user'",
    'set system login user vyos authentication encrypted-password x',
    'set system login user vyos auth plaintext-password x', 'set system login user ops a plaintext-password x',
    'set system login user vyos disable', 'set system login user vyos d', 'set system login u x a otp key K',
    'set system l u x a p y', 'set system login radius server 10.0.0.9 key K', 'set system login r server x',
    'set system login tacacs server x', 'set system login t server x', 'set service console-server device ttyS0',
    'set service cons x', 'set service tftp-server directory /config', 'set service tf x',
    'set service config-sync secondary address x', 'set service conf x', 'set service https api keys id k key K',
    'set service h a keys', 'set service https a', 'set service c x',
    'set high-availability vrrp group G health-check script /config/x',
    'set high-availability vrrp group G health-check scr /x',
    'set high-availability vrrp group G transition-script master /config/x',
    'set high-availability vrrp group G tr master /x', "set interfaces openvpn vtun9 openvpn-option 'x'",
    "set interfaces openvpn vtun9 o 'x'", 'set load-balancing wan hook /x', 'set load-balancing wan ho /x',
    'set service snmp script-extensions extension-name x script /x',
    'set service pppoe-server extended-scripts on-up /x', 'set service pppoe-server ex on-up /x',
    'set system sysctl parameter kernel.modprobe value /tmp/x', 'set system sysc parameter x',
    'set service salt-minion master x', 'set service sa master x',
    'set system config-management commit-archive location x', 'set system config-management commit-a location x',
    'set service ids ddos-protection alert-script /x', 'set service ids ddos-protection al /x',
    'set x y-script /z', 'set service monitoring telegraf influxdb url "http://10.0.0.9"', 'set a b #c',
    # Pass 4: programs run as root through a test script, at its last word.
    'set load-balancing wan interface-health eth0 test 10 te /sbin/reboot',
    'set load-balancing wan interface-health eth0 test 10 test-script /sbin/reboot',
    'set load-balancing wan interface-health eth0 test 10 test-s /sbin/reboot',
    'set lo w i eth0 te 10 te /sbin/reboot', 'set load-balancing wan h /x',
    # Abbreviations of every anchored path.
    'set int o vtun0 openvpn-o x', 'set i openvpn vtun0 o x', 'set h v g x tr master /x', 'set h v sync-group x h s x',
    'set high-availability vrrp g LAN health-check script /x', 'set h vi x r y h s x', 'set high-availability virtual-server s real-server r health-check script /x',
    'set ser pppoe-server ext on-up /x', 'set service ipoe-server ex on-up /x', 'set ser snmp sc extension-name x',
    'set sys sysc parameter x', 'set system sys x', 'set ser sa master x', 'set service s x',
    'set system config-m commit-a location x', 'set sy co c x', 'set ser i d a /x', 'delete service event-handler event e',
    'del service event-handler x', 'delete ser e event e',
    # Pass 4: a quoted chunk must not complete a denied path.
    "set system 'login user vyos authentication plaintext-password x'",
    'set system login user vyos "authentication plaintext-password x"',
    'set system "task-scheduler task t executable path /sbin/reboot"',
    "set 'system login user vyos auth plaintext-password x'",
    # Pass 4: the console user must not be demoted.
    'set system login user vyos operator-group g', 'set system login user vyos level operator',
    'set system login user vyos o g', 'set system login user vyos l operator', 'set s l u vyos le operator',
    # Pass 5: script leaves only, by any prefix; the other accel-ppp servers.
    'set high-availability vrrp group LAN health-check script /x', 'set high-availability vrrp group LAN he sc /x',
    'set high-availability vrrp group LAN he s /x', 'set high-availability vrrp sync-group S health-check sc /x',
    'set high-availability virtual-server web real-server 10.0.0.5 health-check script /x',
    'set h vi web r 10.0.0.5 he s /x', 'set high-availability vrrp group LAN transition-script master /x',
    'set service l2tp-server ext on-up /bin/true', 'set service sstp-server ext on-up /bin/true',
    'set service pptp-server ext on-up /bin/true',
]


@pytest.mark.parametrize("line", VYOS_ORDINARY)
def test_ordinary_vyos_lab_configuration_is_allowed(vyos, line):
    ok, reason = classify_config_line(vyos, line)
    assert ok, (line, reason)


@pytest.mark.parametrize("line", VYOS_DENIED_SHORT_FORMS)
def test_every_abbreviation_of_a_denied_vyos_path_is_refused(vyos, line):
    assert classify_config_line(vyos, line)[0] is False, line


def test_vyos_host_name_lines_are_tracked_abbreviated_too():
    assert lcc._hostname_set_by("set system host-name R2") == {"R2"}
    assert lcc._hostname_set_by("set system host R2") == {"R2"}
    assert lcc._hostname_set_by("set system name-server 10.0.0.9") == set()


@pytest.mark.asyncio
async def test_a_real_vyos_console_with_bracketed_paste_and_erase_sequences(config_env):
    device = FakeVyos(banner=True, host="vyos", escapes=True)
    env = await config_env(device, template="vyos", node_type="qemu")

    result = await apply(env, ["set interfaces ethernet eth1 address 10.0.0.1/24"], save=True)

    assert (result.status, result.reason, result.prompt) == ("applied", None, "vyos@vyos:~$"), result
    assert (result.committed, result.saved) == (True, True)
    assert device.submitted[1:3] == ["tty", "set terminal length 0"]
    assert device.submitted[-3:] == ["save", "exit", "set terminal length 24"]
    await env.settled()
