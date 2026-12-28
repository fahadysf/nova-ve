# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Console profiles (#561): loading, command classification, redaction,
synthesized definitions and the template ``console_profile`` field."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app.services import console_profiles
from app.services.console_profiles import (
    BLOCKED,
    CONFIG,
    DIAGNOSTIC,
    READ_ONLY,
    REDACTED,
    GENERIC_REDACT,
    REDACTED_KEY_BLOCK,
    WITHHELD_LINE,
    ConsoleProfileError,
    build_command_definition,
    classify_command,
    explain_command,
    get_profile,
    load_profile_text,
    load_profiles,
    normalize_command,
    profile_for_node,
    redact_generic,
    redact_output,
)
from app.services.snippet_definitions import (
    _compile_pattern,
    _definition_from_mapping,
    _StrictLoader,
    parse_snippet_definition,
)
from app.services.template_service import TemplateError, TemplateService

REPO_ROOT = Path(__file__).resolve().parents[2]
SHIPPED = REPO_ROOT / "backend" / "console_profiles"
IOS_TEXT = (SHIPPED / "ios.yml").read_text()


@pytest.fixture(scope="module")
def ios():
    return load_profiles(SHIPPED)["ios"]


@pytest.fixture(scope="module")
def vyos():
    return load_profiles(SHIPPED)["vyos"]


def _mutated(**changes) -> str:
    document = yaml.load(IOS_TEXT, Loader=_StrictLoader)
    for dotted, value in changes.items():
        target = document
        *parents, last = dotted.split("__")
        for key in parents:
            target = target[key]
        target[last] = value
    return yaml.safe_dump(document, sort_keys=False)


# ------------------------------------------------------------------ loading


def test_shipped_profiles_load(ios, vyos):
    assert set(load_profiles(SHIPPED)) == {"ios", "paloalto", "vyos"}
    assert ios.console == vyos.console == "primary"
    assert ios.flows.paging_off == ("terminal length 0",)
    assert ios.flows.paging_restore == ("terminal length 24",)
    assert vyos.flows.paging_off == ("set terminal length 0",)
    assert vyos.flows.paging_restore == ("set terminal length 24",)
    assert dict(vyos.defaults) == {"username": "vyos", "password": "vyos"}
    assert dict(ios.defaults) == {}
    assert {step.when for step in ios.flows.ready} == {"setup", "autoinstall", "press-return", "exec", "password"}
    (enable,) = [step for step in ios.flows.ready if step.variable == "enable_secret"]
    assert enable.secret and enable.optional
    assert [(step.variable, step.secret) for step in vyos.flows.login] == [("username", False), ("password", True)]
    assert get_profile("ios") is not None and get_profile("vyos") is not None
    assert get_profile("nope") is None and get_profile("../ios") is None


def test_revision_is_stable_and_tracks_content(ios):
    again = load_profile_text(IOS_TEXT, source="again")
    assert again.revision == ios.revision
    assert len(ios.revision) == 16
    changed = load_profile_text(IOS_TEXT.replace("step_timeout: 110", "step_timeout: 109"), source="changed")
    assert changed.revision != ios.revision
    no_deny = load_profile_text(_mutated(verbs__deny=[]), source="no deny")
    assert no_deny.deny == () and no_deny.revision != ios.revision


def test_profiles_are_cached_until_a_file_changes(tmp_path):
    (tmp_path / "ios.yml").write_text(IOS_TEXT)
    first = load_profiles(tmp_path)
    assert load_profiles(tmp_path)["ios"] is first["ios"]
    (tmp_path / "ios.yml").write_text(IOS_TEXT.replace("Cisco IOS family", "Cisco IOS"))
    import os

    stat = (tmp_path / "ios.yml").stat()
    os.utime(tmp_path / "ios.yml", ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert load_profiles(tmp_path)["ios"].name.startswith("Cisco IOS (")


def test_file_name_must_match_the_id(tmp_path):
    (tmp_path / "cisco.yml").write_text(IOS_TEXT)
    with pytest.raises(ConsoleProfileError, match="must match the file name"):
        load_profiles(tmp_path)


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        (IOS_TEXT + "extra: 1\n", "unknown key 'extra'"),
        (_mutated(verbs__surprise=[]), "unknown key 'surprise'"),
        (_mutated(flows__ready=[{"when": "exec", "send": "enable", "expect": "x"}]), "unknown key 'expect'"),
        (_mutated(limits={"step_timeout": 1, "run_timeout": 1, "max_output_bytes": 4096}), "missing per_command_chars"),
        (_mutated(version=2), "version must be 1"),
        (_mutated(id="IOS"), "id must match"),
        (_mutated(console="aux"), "console must be one of"),
        (_mutated(prompt="(unclosed"), "not a valid regular expression"),
        (_mutated(errors=["(a+)+$"]), "must not nest"),
        (_mutated(verbs__read_only=["^show(.*)*$"]), "must not nest"),
        (_mutated(redact=["a*a*"]), "same atom twice"),
        (_mutated(redact=["(?i)password \\S+"]), "must capture"),
        (_mutated(modes={"prompt": "x"}), "must not declare 'prompt'"),
        (_mutated(flows__login=[{"when": "nowhere", "send": "x"}]), "must name a mode"),
        (_mutated(flows__login=[{"when": "password", "send": "{{password}}"}]), "secret: true"),
        (_mutated(flows__login=[{"when": "password", "send": "{{token}}", "secret": True}]), "literal text"),
        (_mutated(flows__ready=[{"when": "exec", "send": "enable", "optional": True}]), "optional applies"),
        (_mutated(flows__paging_off=["terminal length {{n}}"]), "placeholders"),
        (_mutated(flows__paging_off=["a"] * 9), "between 0 and 8"),
        (_mutated(verbs__blocked_words=["Reload"]), "blocked_words"),
        (_mutated(verbs__blocked_words=["reload", "reload"]), "repeats"),
        (_mutated(verbs__read_only=[f"^show{n}$" for n in range(33)]), "between 1 and 32"),
        (_mutated(verbs__deny=["^show(.*)*$"]), "must not nest"),
        (_mutated(verbs__deny=[f"^show{n}$" for n in range(33)]), "between 0 and 32"),
        (_mutated(defaults={"token": "x"}), "unknown key 'token'"),
        ("a: &x 1\nb: *x\n", "anchors"),
        ("version: 1\nversion: 1\n", "Duplicate key"),
        (IOS_TEXT + "---\n" + IOS_TEXT, "exactly one profile"),
    ],
    ids=lambda value: value if len(value) < 40 else "-",
)
def test_invalid_profiles_are_rejected(text, problem):
    with pytest.raises(ConsoleProfileError, match=problem):
        load_profile_text(text, source="test")


# ----------------------------------------------------------- normalisation


def test_normalize_collapses_whitespace():
    assert normalize_command("  show \t ip   interface brief  ") == "show ip interface brief"


@pytest.mark.parametrize(
    "command",
    ["", "   ", "show version\nreload", "show version\r", "show\x1bversion", "show vérsion", "show ​", "x" * 257, None],
)
def test_normalize_refuses_unsafe_text(command):
    with pytest.raises(ConsoleProfileError):
        normalize_command(command)


def test_classify_refuses_unsafe_text(ios):
    with pytest.raises(ConsoleProfileError):
        classify_command(ios, "show version\x03")
    with pytest.raises(ConsoleProfileError):
        classify_command(ios, "show versión")


# ------------------------------------------------------- IOS classification

SIXTEEN = " ".join(f"w{n}" for n in range(16))


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("show version", READ_ONLY),
        ("  show   ip  interface brief ", READ_ONLY),
        ("show running-config interface GigabitEthernet0/0/1.100", READ_ONLY),
        ("show ip route 10.0.0.0 255.0.0.0 longer-prefixes", READ_ONLY),
        ("show running-config | include password", READ_ONLY),
        ("show running-config | section router ospf", READ_ONLY),
        ("show interfaces | begin Gig", READ_ONLY),
        ("show log | exclude LINK-3", READ_ONLY),
        ("show " + " ".join(f"w{n}" for n in range(15)), READ_ONLY),
        ("show " + SIXTEEN, CONFIG),
        ("show", CONFIG),
        ("SHOW version", CONFIG),
        ("sh run", CONFIG),
        ("hostname R9", CONFIG),
        ("interface Loopback0", CONFIG),
        # Pipes that write files or are not display filters.
        ("show running-config | redirect flash:x", BLOCKED),
        ("show running-config | append flash:x", BLOCKED),
        ("show running-config | tee flash:x", BLOCKED),
        ("show run | include a | include b", BLOCKED),
        ("show running-config > flash:x", BLOCKED),
        ("show ?", BLOCKED),
        ("show running-config | include ^interface", BLOCKED),
        ("show version; reload", BLOCKED),
        ("show 'version'", BLOCKED),
        # Blocked first words, abbreviations and case variants.
        ("reload", BLOCKED),
        ("  reload in 5", BLOCKED),
        ("RELOAD", BLOCKED),
        ("Reload", BLOCKED),
        ("rel", BLOCKED),
        ("wr", BLOCKED),
        ("write memory", BLOCKED),
        ("copy running-config startup-config", BLOCKED),
        ("conf t", BLOCKED),
        ("configure terminal", BLOCKED),
        ("terminal length 0", BLOCKED),
        ("term len 0", BLOCKED),
        ("debug all", BLOCKED),
        ("clear counters", BLOCKED),
        ("erase startup-config", BLOCKED),
        ("tclsh", BLOCKED),
        ("do show version", BLOCKED),
        ("end", BLOCKED),
        ("exit", BLOCKED),
        ("enable", BLOCKED),
        ("telnet 10.0.0.1", BLOCKED),
        ("no debug all", BLOCKED),
        ("1show version", BLOCKED),
        # Diagnostics with bounded options only.
        ("ping 10.0.0.1", DIAGNOSTIC),
        ("ping 10.0.0.1 repeat 20 timeout 5 source Loopback0 size 1500", DIAGNOSTIC),
        ("ping 2001:db8::1 repeat 3", DIAGNOSTIC),
        ("ping r2.lab.example", DIAGNOSTIC),
        ("traceroute 10.0.0.1", DIAGNOSTIC),
        ("traceroute 10.0.0.1 probe 1 timeout 2 ttl 1 10 numeric", DIAGNOSTIC),
        ("ping 10.0.0.1 repeat 21", CONFIG),
        ("ping 10.0.0.1 repeat 100000", CONFIG),
        ("ping 10.0.0.1 timeout 6", CONFIG),
        ("ping", CONFIG),
        ("ping ip", CONFIG),
        ("ping ipv6", CONFIG),
        ("ping vrf MGMT 10.0.0.1", CONFIG),
        ("traceroute ip", CONFIG),
        ("traceroute 10.0.0.1 probe 9", CONFIG),
    ],
)
def test_ios_classification(ios, command, expected):
    assert classify_command(ios, command) == expected


# ------------------------------------------------------ VyOS classification


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("show version", READ_ONLY),
        ("show interfaces ethernet eth0", READ_ONLY),
        ("show ip route 10.0.0.0/8", READ_ONLY),
        ("show interfaces | count", READ_ONLY),
        ("show " + SIXTEEN, CONFIG),
        ("show log | grep x", BLOCKED),
        ("show log | match -f/etc/shadow", BLOCKED),
        ("show log | match a b", BLOCKED),
        ("show version | sudo reboot", BLOCKED),
        ("show version; reboot", BLOCKED),
        ("show version && reboot", BLOCKED),
        ("show $(id)", BLOCKED),
        ("show `id`", BLOCKED),
        ("show version > /tmp/x", BLOCKED),
        ("/bin/sh", BLOCKED),
        ("./x", BLOCKED),
        # Paging is driven by the profile flows only.
        ("set terminal length 0", BLOCKED),
        ("  SET terminal length 0", BLOCKED),
        ("reboot now", BLOCKED),
        ("Reboot", BLOCKED),
        ("poweroff", BLOCKED),
        ("configure", BLOCKED),
        ("conf", BLOCKED),
        ("commit", BLOCKED),
        ("save", BLOCKED),
        ("delete system image", BLOCKED),
        ("install image http://x/y.iso", BLOCKED),
        ("sudo su", BLOCKED),
        ("bash", BLOCKED),
        ("sh", BLOCKED),
        ("exit", BLOCKED),
        ("monitor log", BLOCKED),
        ("generate pki ca", BLOCKED),
        ("reset ip bgp all", BLOCKED),
        ("restart dhcp server", BLOCKED),
        ("clear interfaces counters", BLOCKED),
        ("s", BLOCKED),
        ("ping 10.0.0.1 count 3", DIAGNOSTIC),
        ("ping 10.0.0.1 count 20 interface eth0", DIAGNOSTIC),
        ("ping 10.0.0.1 count 5 source-address 192.0.2.1 interface eth1", DIAGNOSTIC),
        ("ping r2 count 1", DIAGNOSTIC),
        ("ping 10.0.0.1", CONFIG),
        ("ping 10.0.0.1 count 21", CONFIG),
        ("ping 10.0.0.1 count 0", CONFIG),
        ("ping 10.0.0.1 interface eth0 count 3", CONFIG),
        ("traceroute 10.0.0.1", DIAGNOSTIC),
        ("traceroute 10.0.0.1 max-ttl 99", CONFIG),
        ("cat /config/config.boot", CONFIG),
    ],
)
def test_vyos_classification(vyos, command, expected):
    assert classify_command(vyos, command) == expected


def test_every_allowed_form_survives_the_deny_rules(ios, vyos):
    # A shipped allow pattern whose first word were blocked could never match.
    for profile, words in ((ios, ("show", "ping", "traceroute")), (vyos, ("show", "ping", "traceroute"))):
        for word in words:
            assert not any(blocked.startswith(word) for blocked in profile.blocked_words)


DENIED_REASON = "denies this command"


@pytest.mark.parametrize(
    "command",
    [
        # Secret tables, including the abbreviations IOS accepts.
        "show crypto isakmp key", "sho crypto isakmp key", "sh cry isa key", "SHOW CRYPTO ISAKMP KEY",
        "show crypto isakmp key | include 10.0", "show snmp community", "sh snmp comm", "show vtp password",
        "show snmp host", "sh snmp ho", "show snmp group", "sho snm gr", "SHOW SNMP GROUP",
        "sh vtp pass",
        # Huge output in any form.
        "show tech-support", "sh tech", "sho tec", "show tech-support ospf", "show tech-support | include x",
        # Writing to a file, in any position.
        "show logging | redirect flash:x", "show logging | append x", "show logging | tee x",
        "show logging | format x", "show logging to-file x", "show running-config redirect x",
        "show archive config differences flash:a", "show archive config differences a",
        "show archive config incremental-diffs a",
        # URLs and file system prefixes.
        "show flash:", "show bootflash:/x", "show file information nvram:startup-config",
        "show running-config tftp://192.0.2.1/x", "show logging ftp://x", "show version abc://x",
    ],
)
def test_ios_denied_commands(ios, command):
    assert classify_command(ios, command) == BLOCKED
    kind, reason = explain_command(ios, command)
    assert kind == BLOCKED and DENIED_REASON in reason, reason


@pytest.mark.parametrize(
    "command",
    [
        "show logging", "show logging | include LINK", "show snmp", "show snmp contact",
        "show crypto isakmp sa", "show crypto ipsec sa", "show vtp status", "show terminal",
        "show archive config differences", "show archive log config all", "show ipv6 route 2001:db8::/32",
        "show ipv6 route fe80::1", "show ipv6 neighbors abcd:1::2", "show interfaces Serial0/0/0:0",
        "show mpls ldp neighbor 192.0.2.1:0", "show ip route vrf red", "show ip bgp community 65000:1",
        "show ip interface brief",
    ],
)
def test_ios_deny_keeps_ordinary_show_commands(ios, command):
    assert explain_command(ios, command) == (READ_ONLY, "The command only displays state.")


@pytest.mark.parametrize(
    "command",
    [
        "show log tail", "show log tail 10", "show log follow", "show log ta", "sho log tail",
        "show log dhcp server tail", "show log file ../../etc/shadow", "show log file x/../../etc/shadow",
        "show log file /etc/shadow", "show log file a/b", "show tech-support", "show tech-support report",
        "show configuration json", "show configuration json pretty", "show conf json",
        "show configuration commands json", "show configuration json | strip-private",
        "show snmp community-mapping", "show snmp community", "sho snmp comm",
        "show pki certificate C1 private", "show pki key-pair K1 private", "show pki ca CA private",
        "show pki openvpn shared-secret", "show pki openvpn shared-secret S1", "show pki certificate C1 pr",
        "show wireguard keypairs privkey wg0", "show wireguard keypairs priv", "sho wire key privkey wg0",
        "show vpn ike secrets", "sho vpn ik sec", "SHOW VPN IKE SECRETS",
    ],
)
def test_vyos_denied_commands(vyos, command):
    kind, reason = explain_command(vyos, command)
    assert kind == BLOCKED and DENIED_REASON in reason, reason


@pytest.mark.parametrize(
    "command",
    [
        "show log", "show log file messages", "show log dhcp", "show log | no-match dhcp",
        "show configuration", "show configuration commands", "show configuration | strip-private",
        "show configuration commands | match ospf", "show vrrp", "show ip route", "show snmp",
        "show pki certificate", "show pki certificate C1", "show pki ca", "show wireguard keypairs pubkey wg0",
        "show vpn ike sa",
    ],
)
def test_vyos_deny_keeps_ordinary_show_commands(vyos, command):
    assert classify_command(vyos, command) == READ_ONLY


def test_explain_command_reasons_tell_the_rules_apart(ios, vyos):
    cases = {
        "show version; reload": BLOCKED,
        "1show version": BLOCKED,
        "reload": BLOCKED,
        "show tech-support": BLOCKED,
        "show version": READ_ONLY,
        "ping 10.0.0.1": DIAGNOSTIC,
        "show run | include a | include b": BLOCKED,
        "hostname R9": CONFIG,
    }
    reasons = set()
    for command, expected in cases.items():
        kind, reason = explain_command(ios, command)
        assert kind == expected == classify_command(ios, command), command
        assert reason, command
        reasons.add(reason)
    assert len(reasons) == len(cases)
    assert "'rel'" in explain_command(ios, "rel")[1]
    # Deny beats an earlier allow: the read-only pattern alone would allow it.
    assert explain_command(vyos, "show log tail")[0] == BLOCKED
    with pytest.raises(ConsoleProfileError):
        explain_command(ios, "show version\x03")


# ------------------------------------------------------------------ redaction

IOS_RUNNING_CONFIG = """\
R1#show running-config
Building configuration...
!
service password-encryption
no service password-recovery
security passwords min-length 8
hostname R1
!
enable secret 9 $9$abcdefghijkl$mnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOPQ
enable password 7 0822455D0A16
username admin privilege 15 secret 9 $9$S3cr3tHash
username ops password 0 Plaintext123
!
key chain OSPF
 key 1
  key-string 7 045802150C2E
crypto isakmp key IsakmpKey1 address 0.0.0.0
crypto keyring KR
  pre-shared-key address 10.0.0.2 key KeyringKey2
interface GigabitEthernet1
 ip ospf authentication-key 7 110A1016141D
 ip ospf message-digest-key 1 md5 7 0822455D0A16
 standby 1 authentication text HsrpText
router bgp 65000
 neighbor 10.0.0.2 password 7 BgpPass7
snmp-server community PublicRO RO
snmp-server community PrivateRW RW
tacacs-server host 10.1.1.1 key 7 TacacsKey
radius server RAD1
 address ipv4 10.1.1.2 auth-port 1812 acct-port 1813
 key 7 RadiusKey
line con 0
 password 7 LinePass
 login
end
"""

IOS_SECRETS = (
    "$9$abcdefghijkl", "0822455D0A16", "$9$S3cr3tHash", "Plaintext123", "045802150C2E", "IsakmpKey1",
    "KeyringKey2", "110A1016141D", "HsrpText", "BgpPass7", "PublicRO", "PrivateRW", "TacacsKey",
    "RadiusKey", "LinePass",
)


def test_ios_running_config_is_redacted(ios):
    redacted = redact_output(ios, IOS_RUNNING_CONFIG.replace("\n", "\r\n"))
    for secret in IOS_SECRETS:
        assert secret not in redacted, secret
    lines = redacted.split("\r\n")
    assert "enable secret [redacted]" in lines
    assert "username admin privilege 15 secret [redacted]" in lines
    assert "  key-string [redacted]" in lines
    assert "crypto isakmp key [redacted]" in lines
    assert "snmp-server community [redacted]" in lines
    assert " neighbor 10.0.0.2 password [redacted]" in lines
    assert " key [redacted]" in lines
    # Keywords that are not followed by a value, and other lines, are kept.
    for kept in (
        "R1#show running-config", "service password-encryption", "no service password-recovery",
        "security passwords min-length 8", "hostname R1", "key chain OSPF",
        " address ipv4 10.1.1.2 auth-port 1812 acct-port 1813", " login", "end",
    ):
        assert kept in lines, kept
    assert redacted.count("\r\n") == IOS_RUNNING_CONFIG.count("\n")


VYOS_COMMANDS = """\
vyos@vyos:~$ show configuration commands
set interfaces ethernet eth0 address '192.0.2.1/24'
set interfaces wireguard wg0 private-key 'WgPrivKey='
set interfaces wireguard wg0 peer R2 preshared-key 'WgPsk='
set protocols bgp neighbor 192.0.2.2 password 'BgpSecret'
set protocols ospf area 0 network '192.0.2.0/24'
set service snmp community SnmpComm authorization 'ro'
set system login user vyos authentication encrypted-password '$6$rounds$VyosHash'
set system login user vyos authentication plaintext-password 'PlainPw'
set vpn ipsec authentication psk PEER secret 'IpsecSecret'
set vpn ipsec site-to-site peer 192.0.2.9 authentication pre-shared-secret 'OldPsk'
set pki certificate C1 private key 'MIIEvPrivate'
set system host-name 'vyos'
"""

VYOS_CURLY = """\
vyos@vyos:~$ show configuration
service {
    snmp {
        community SnmpCurly {
            authorization ro
        }
    }
}
system {
    login {
        user vyos {
            authentication {
                encrypted-password $6$CurlyHash
                plaintext-password ""
            }
        }
    }
}
"""


def test_vyos_configuration_is_redacted(vyos):
    redacted = redact_output(vyos, VYOS_COMMANDS)
    for secret in ("WgPrivKey", "WgPsk", "BgpSecret", "SnmpComm", "VyosHash", "PlainPw", "IpsecSecret", "OldPsk",
                   "MIIEvPrivate"):
        assert secret not in redacted, secret
    lines = redacted.split("\n")
    assert "set system login user vyos authentication encrypted-password [redacted]" in lines
    assert "set service snmp community [redacted]" in lines
    assert "set interfaces ethernet eth0 address '192.0.2.1/24'" in lines
    assert "set protocols ospf area 0 network '192.0.2.0/24'" in lines
    assert "set system host-name 'vyos'" in lines

    curly = redact_output(vyos, VYOS_CURLY)
    assert "SnmpCurly" not in curly and "CurlyHash" not in curly
    assert "                encrypted-password [redacted]" in curly.split("\n")
    assert "            authorization ro" in curly.split("\n")


def test_redaction_withholds_overlong_lines_and_keeps_plain_text(ios):
    long_line = "x" * 5000 + " password secret"
    assert redact_output(ios, f"a\n{long_line}\nb") == f"a\n{WITHHELD_LINE}\nb"
    assert redact_output(ios, "") == ""
    plain = "Cisco IOS XE Software, Version 17.03.04a\nuptime is 1 hour"
    assert redact_output(ios, plain) == plain
    assert REDACTED == "[redacted]"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # Show-command tables (the commands are also denied).
        ("VTP Password: VtpSecret", "VTP Password: [redacted]"),
        ("Community name: CommSecret", "Community name: [redacted]"),
        ("Community SecurityName: CommSecret", "Community SecurityName: [redacted]"),
        ('  Authentication text, string "HsrpShow"', "  Authentication text, string [redacted]"),
        ('  Authentication MD5, key-string "HsrpMd5"', "  Authentication MD5, key-string [redacted]"),
        # Configuration lines.
        ("snmp-server host 10.0.0.1 version 2c HostComm", "snmp-server host 10.0.0.1 [redacted]"),
        ("snmp-server host 10.0.0.1 HostComm", "snmp-server host 10.0.0.1 [redacted]"),
        ("snmp-server user U G v3 auth sha AuthPw priv aes 128 PrivPw", "snmp-server user U [redacted]"),
        (" ip nhrp authentication NhrpKey", " ip nhrp authentication [redacted]"),
        ("  authentication local pre-share key Ikev2Key", "  authentication local pre-share key [redacted]"),
        ("  authentication remote pre-share key 0 Ikev2Rem", "  authentication remote pre-share key [redacted]"),
        ("  pre-shared-key Ikev2Psk", "  pre-shared-key [redacted]"),
        ("  pre-shared-key local Ikev2Local", "  pre-shared-key [redacted]"),
        (" server-private 10.0.0.1 key 7 SpKey", " server-private 10.0.0.1 key [redacted]"),
        (" client 10.0.0.9 server-key CsKey", " client 10.0.0.9 server-key [redacted]"),
        ("  wpa-psk ascii 0 WpaKey", "  wpa-psk [redacted]"),
        (" standby 1 authentication HsrpPlain", " standby 1 authentication [redacted]"),
        (" standby authentication HsrpGroup0", " standby authentication [redacted]"),
        (" standby 1 authentication text HsrpText", " standby 1 authentication [redacted]"),
        (" ip ospf authentication-key 7 OspfKey", " ip ospf authentication-key [redacted]"),
        (" ip ospf message-digest-key 1 md5 7 OspfMd5", " ip ospf message-digest-key 1 md5 [redacted]"),
        (" neighbor 10.0.0.2 password 7 BgpPw", " neighbor 10.0.0.2 password [redacted]"),
        ("  key-string 7 KcKey", "  key-string [redacted]"),
        ("username ops secret 9 UserSecret", "username ops secret [redacted]"),
        ("username ops privilege 15 password 0 UserPw", "username ops privilege 15 password [redacted]"),
        ("enable secret 9 EnSecret", "enable secret [redacted]"),
        ("enable password EnPw", "enable password [redacted]"),
        ("tacacs-server key TacKey", "tacacs-server key [redacted]"),
        ("radius-server key RadKey", "radius-server key [redacted]"),
        ("radius-server host 10.0.0.3 key RadHostKey", "radius-server host 10.0.0.3 key [redacted]"),
        (" key 7 BlockKey", " key [redacted]"),
        ("crypto isakmp key IsaKey address 0.0.0.0", "crypto isakmp key [redacted]"),
        ("ntp authentication-key 1 md5 NtpKey 7", "ntp authentication-key [redacted]"),
        # Prefixed lines: echoed configuration, archive differences and log.
        ("R1(config)#snmp-server community EchoComm RO", "R1(config)#snmp-server [redacted]"),
        ("R1(config-if)#ip ospf authentication-key EchoOspf", "R1(config-if)#ip [redacted]"),
        ("R1(config-radius-server)#key 7 EchoKey", "R1(config-radius-server)#key [redacted]"),
        ("+snmp-server community DiffComm RO", "+snmp-server community [redacted]"),
        ("-tacacs-server key DiffTac", "-tacacs-server key [redacted]"),
        ("+enable secret 5 DiffSecret", "+enable secret [redacted]"),
        ("   1     1   console@console  |snmp-server community LogComm RO",
         "   1     1   console@console  |snmp-server [redacted]"),
        ("  2 2 console@console |  key 7 LogKey", "  2 2 console@console |  key [redacted]"),
        # Abbreviated commands echoed at a configuration prompt or in the archive log.
        ("R1(config)#enable sec 0 AbbrEn", "R1(config)#enable [redacted]"),
        ("R1(config)#username a pass AbbrUser", "R1(config)#username [redacted]"),
        ("R1(config)#snmp-server comm AbbrComm RO", "R1(config)#snmp-server [redacted]"),
        ("R1(config-if)#standby 1 auth AbbrHsrp", "R1(config-if)#standby [redacted]"),
        ("R1(config)#tacacs-server ke AbbrTac", "R1(config)#tacacs-server [redacted]"),
        ("R1(config-if)#ip ospf auth AbbrOspf", "R1(config-if)#ip [redacted]"),
        ("R1(config-if)#interface Gi1", "R1(config-if)#interface [redacted]"),
        ("R1(config)#end", "R1(config)#end"),
        ("   3     3   console@console  |enable sec 0 AbbrLog", "   3     3   console@console  |enable [redacted]"),
        # Two-word abbreviated secrets: prompt, archive column, history, CFGLOG.
        ("R1(config-line)#pass cisco123", "R1(config-line)#pass [redacted]"),
        ("R1(config-radius-server)#ke Secret1", "R1(config-radius-server)#ke [redacted]"),
        ("R1(config-keychain-key)#key-str Secret1", "R1(config-keychain-key)#key-str [redacted]"),
        ("R1(config-ikev2-keyring-peer)#pre Secret1", "R1(config-ikev2-keyring-peer)#pre [redacted]"),
        ("   4     4   console@console  |pass cisco123", "   4     4   console@console  |pass [redacted]"),
        ("   CMD: 'pass x' 10:14:48 UTC Fri Mar 1 2024", "   CMD: 'pass [redacted]"),
        ("   CMD: 'show version' 10:14:48 UTC", "   CMD: 'show [redacted]"),
        ("*Mar  1 00:01:02.003: %PARSER-5-CFGLOG_LOGGEDCMD: User:console  logged command:snmp-server comm Public RO",
         "*Mar  1 00:01:02.003: %PARSER-5-CFGLOG_LOGGEDCMD: User:console  logged command:snmp-server [redacted]"),
        ("%PARSER-5-CFGLOG_LOGGEDCMD: User:admin  logged command:pass x", "%PARSER-5-CFGLOG_LOGGEDCMD: User:admin  logged command:pass [redacted]"),
        # Manual crypto map session keys.
        (" set session-key inbound esp 256 cipher ABCDEF0123 authenticator 0123ABCD",
         " set session-key [redacted]"),
        # OSPFv3 IPsec, SNMP community maps and wireless set-key.
        (" ipv6 ospf authentication ipsec spi 256 sha1 Ospf3Auth", " ipv6 ospf authentication ipsec spi 256 [redacted]"),
        (" ipv6 ospf encryption ipsec spi 300 esp aes-cbc 128 Ospf3Enc sha1 Ospf3Mac",
         " ipv6 ospf encryption ipsec spi 300 [redacted]"),
        (" ospfv3 authentication ipsec spi 500 md5 7 Ospf3V3", " ospfv3 authentication ipsec spi 500 [redacted]"),
        (" area 1 encryption ipsec spi 501 esp null sha1 AreaKey", " area 1 encryption ipsec spi 501 [redacted]"),
        ("snmp mib community-map MapComm context c", "snmp mib community-map [redacted]"),
        (" set-key ascii 0 SetKey", " set-key [redacted]"),
        # JSON form.
        ('{"password": "JsonPw", "key": "JsonKey", "name": "R1"}',
         '{"password": "[redacted]", "key": "[redacted]", "name": "R1"}'),
        ('  "pre-shared-key": "a\\"b\\\\c",', '  "pre-shared-key": "[redacted]",'),
        ('  "password": "",', '  "password": "",'),
    ],
)
def test_ios_redaction_matrix(ios, line, expected):
    assert redact_output(ios, line) == expected
    assert redact_output(ios, line + "\r\nnext") == expected + "\r\nnext"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('        "plaintext-password": "JsonPlain",', '        "plaintext-password": "[redacted]",'),
        ('{"encrypted-password": "$6$x", "community": "TrapJson", "address": "192.0.2.1"}',
         '{"encrypted-password": "[redacted]", "community": "[redacted]", "address": "192.0.2.1"}'),
        ('"cak": "CakJson", "ckn": "CknJson", "token": "TokJson"',
         '"cak": "[redacted]", "ckn": "[redacted]", "token": "[redacted]"'),
        ("set service snmp trap-target 192.0.2.1 community TrapComm",
         "set service snmp trap-target 192.0.2.1 community [redacted]"),
        ("            community TrapCurly", "            community [redacted]"),
        ("        community SnmpCurly {", "        community [redacted]"),
        ("set interfaces macsec macsec0 security mka cak CakKey", "set interfaces macsec macsec0 security mka cak [redacted]"),
        ("set interfaces macsec macsec0 security mka ckn CknKey", "set interfaces macsec macsec0 security mka ckn [redacted]"),
        ("set service monitoring telegraf influxdb authentication token TokKey",
         "set service monitoring telegraf influxdb authentication token [redacted]"),
        ("set interfaces openvpn vtun0 tls passphrase PassP", "set interfaces openvpn vtun0 tls passphrase [redacted]"),
        ("set protocols ospf area 0 authentication md5 key-id 1 md5-key Md5Key",
         "set protocols ospf area 0 authentication md5 key-id 1 md5-key [redacted]"),
        ("set protocols ospf interface eth0 authentication plaintext-password OspfPlain",
         "set protocols ospf interface eth0 authentication plaintext-password [redacted]"),
        ("set protocols rip interface eth0 authentication-key RipKey",
         "set protocols rip interface eth0 authentication-key [redacted]"),
        ("set vpn ipsec authentication psk P secret Psk", "set vpn ipsec authentication psk P secret [redacted]"),
        ("set vpn ipsec site-to-site peer P authentication pre-shared-secret Old",
         "set vpn ipsec site-to-site peer P authentication pre-shared-secret [redacted]"),
        ("set system login user x authentication encrypted-password $6$h",
         "set system login user x authentication encrypted-password [redacted]"),
        ("set system login user x authentication otp key OtpKey", "set system login user x authentication otp key [redacted]"),
        ("set interfaces wireguard wg0 private-key WgKey", "set interfaces wireguard wg0 private-key [redacted]"),
        ("vyos@vyos# set service snmp community EchoV", "vyos@vyos# set [redacted]"),
        ("vyos@vyos# set sys login user x auth plain AbbrPw", "vyos@vyos# set [redacted]"),
        ("+        password NewPw", "+        password [redacted]"),
        ("Password: TablePw", "Password: [redacted]"),
    ],
)
def test_vyos_redaction_matrix(vyos, line, expected):
    assert redact_output(vyos, line) == expected


IOS_BENIGN = """\
R1#show ip route
Codes: L - local, C - connected, S - static, R - RIP, M - mobile, B - BGP
Gateway of last resort is 10.0.0.2 to network 0.0.0.0
S*    0.0.0.0/0 [1/0] via 10.0.0.2
      10.0.0.0/8 is variably subnetted, 2 subnets, 2 masks
C        10.0.0.0/30 is directly connected, GigabitEthernet1
O        192.0.2.0/24 [110/2] via 10.0.0.2, 00:01:02, GigabitEthernet1
router ospf 1
 passive-interface default
 no passive-interface GigabitEthernet1
 network 10.0.0.0 0.0.0.3 area 0
key chain OSPF
service password-encryption
security passwords min-length 8
R1#show vrrp brief
Interface          Grp Pri Time  Own Pre State   Master addr     Group addr
Gi1                1   110 3570       Y  Master  10.0.0.1        10.0.0.254
R1#show standby brief
Interface   Grp  Pri P State   Active          Standby         Virtual IP
Gi1         1    110 P Active  local           10.0.0.2        10.0.0.254
Password:
"""

VYOS_BENIGN = """\
vyos@vyos:~$ show vrrp
Name      Interface      VRID  State      Priority  Last Transition
--------  -----------  ------  -------  ----------  -----------------
LAN       eth1             10  MASTER          200  1h2m3s
vyos@vyos:~$ show ip route
Codes: K - kernel route, C - connected, S - static, R - RIP,
       O - OSPF, I - IS-IS, B - BGP, E - EIGRP, N - NHRP,
S>* 0.0.0.0/0 [1/0] via 192.0.2.254, eth0, weight 1, 00:10:00
O   10.0.0.0/30 [110/1] is directly connected, eth1, weight 1, 00:05:00
set protocols ospf passive-interface 'default'
set protocols ospf interface eth1 passive disable
    Community: 65000:1 no-export
set policy community-list CL rule 10 action 'permit'
set policy large-community-list LCL rule 10 regex '65000:1:1'
set service snmp trap-target 192.0.2.1 port '162'
"""


PEM_BLOCK = """\
-----BEGIN {label}-----
MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7PemBody
-----END {label}-----"""


@pytest.mark.parametrize(
    "label",
    ["RSA PRIVATE KEY", "EC PRIVATE KEY", "PRIVATE KEY", "ENCRYPTED PRIVATE KEY", "OPENSSH PRIVATE KEY",
     "PGP PRIVATE KEY BLOCK", "OpenVPN Static key V1"],
)
@pytest.mark.parametrize("profile_id", ["ios", "vyos", None])
def test_private_key_blocks_are_withheld(ios, vyos, label, profile_id):
    redact = {"ios": lambda t: redact_output(ios, t), "vyos": lambda t: redact_output(vyos, t),
              None: redact_generic}[profile_id]
    text = "before\n" + PEM_BLOCK.format(label=label) + "\nafter"
    assert redact(text) == f"before\n{REDACTED_KEY_BLOCK}\nafter"
    crlf = text.replace("\n", "\r\n")
    assert redact(crlf) == f"before\r\n{REDACTED_KEY_BLOCK}\r\nafter"


def test_private_key_block_edge_cases(ios, vyos):
    # Without its END line, the block is withheld to the end of the text.
    unterminated = "a\n-----BEGIN RSA PRIVATE KEY-----\nMIIsecret\nMIImore"
    assert redact_output(vyos, unterminated) == f"a\n{REDACTED_KEY_BLOCK}"
    # Another type's END line does not close the block.
    mismatched = "-----BEGIN EC PRIVATE KEY-----\nMIIsecret\n-----END RSA PRIVATE KEY-----\nMIIleak\n" \
        "-----END EC PRIVATE KEY-----\nafter"
    assert redact_output(ios, mismatched) == f"{REDACTED_KEY_BLOCK}\nafter"
    # BEGIN and END on one line, with a prefix; and a BEGIN on an overlong line.
    one_line = "key: -----BEGIN PRIVATE KEY-----MIIsecret-----END PRIVATE KEY-----\nafter"
    assert redact_output(ios, one_line) == f"{REDACTED_KEY_BLOCK}\nafter"
    overlong = "x" * 3000 + "-----BEGIN RSA PRIVATE KEY-----\nMIIsecret\n-----END RSA PRIVATE KEY-----\nb"
    assert redact_output(ios, overlong) == f"{REDACTED_KEY_BLOCK}\nb"
    # An END line whose BEGIN scrolled out of a console tail withholds
    # every line before it.
    tail = "MIIEtail1\nMIIEtail2\n-----END RSA PRIVATE KEY-----\nR1#"
    assert redact_output(ios, tail) == f"{REDACTED_KEY_BLOCK}\nR1#"
    assert redact_generic("abc\r\n-----END OpenVPN Static key V1-----\r\nok") == f"{REDACTED_KEY_BLOCK}\r\nok"
    # Certificates and public keys are kept.
    public = "-----BEGIN CERTIFICATE-----\nMIIcert\n-----END CERTIFICATE-----\n-----BEGIN PUBLIC KEY-----\nMIIpub"
    assert redact_output(ios, public) == public


def test_redact_generic_applies_every_shipped_profile():
    text = "\n".join([
        "enable secret 9 IosSecret",
        "R1(config)#snmp-server comm AbbrComm RO",
        "set interfaces macsec macsec0 security mka cak CakKey",
        "vyos@vyos# set sys login user x auth plain AbbrPw",
        '{"plaintext-password": "JsonPw"}',
        "-----BEGIN OpenVPN Static key V1-----", "abcdef0123", "-----END OpenVPN Static key V1-----",
        "show ip route",
    ])
    redacted = redact_generic(text)
    for secret in ("IosSecret", "AbbrComm", "CakKey", "AbbrPw", "JsonPw", "abcdef0123"):
        assert secret not in redacted, secret
    assert redacted.split("\n")[-2:] == [REDACTED_KEY_BLOCK, "show ip route"]
    assert redact_generic("") == ""
    # The union is stricter than either profile: VyOS's `key` rule also takes
    # the IOS `key chain NAME` line. Everything else stays readable.
    assert redact_generic("key chain OSPF") == "key [redacted]"
    for benign in (IOS_BENIGN.replace("key chain OSPF\n", ""), VYOS_BENIGN):
        assert redact_generic(benign) == benign


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("export DB_PASSWORD=hunter2", "export DB_PASSWORD=[redacted]"),
        ("AWS_SECRET_ACCESS_KEY=abc123", "AWS_SECRET_ACCESS_KEY=[redacted]"),
        ("API_TOKEN = t0k", "API_TOKEN = [redacted]"),
        ("db_passwd=pw", "db_passwd=[redacted]"),
        ("GIT_CREDENTIALS=c", "GIT_CREDENTIALS=[redacted]"),
        ("WIFI_PSK=w", "WIFI_PSK=[redacted]"),
        ("docker run -e MYSQL_ROOT_PASSWORD=pw img", "docker run -e MYSQL_ROOT_PASSWORD=[redacted]"),
        ('    psk="wifi-secret"', "    psk=[redacted]"),
        ("wpa_passphrase=wifi2", "wpa_passphrase=[redacted]"),
        ("root:$6$salt$hash:19000:0:99999:7:::", "root:[redacted]:19000:0:99999:7:::"),
        ("vyos:!$y$j9T$hash:19000::::::", "vyos:[redacted]:19000::::::"),
        ('{"pre_shared_key": "x1", "api_token": "x2", "Client_Secret": "x3", "name": "n"}',
         '{"pre_shared_key": "[redacted]", "api_token": "[redacted]", "Client_Secret": "[redacted]", "name": "n"}'),
        # Benign names and lines are kept.
        ("KEYBOARD=us", "KEYBOARD=us"),
        ("PATH=/usr/bin:/bin", "PATH=/usr/bin:/bin"),
        ("MONKEY=1", "MONKEY=1"),
        ("KEYMAP=us HOME=/root", "KEYMAP=us HOME=/root"),
        ("daemon:*:19000:0:99999:7:::", "daemon:*:19000:0:99999:7:::"),
        ('{"keyboard": "us", "monkey": "x"}', '{"keyboard": "us", "monkey": "x"}'),
    ],
)
def test_redact_generic_linux_and_container_secrets(line, expected):
    assert redact_generic(line) == expected


def test_generic_patterns_pass_the_pattern_rules():
    for index, pattern in enumerate(GENERIC_REDACT):
        assert _compile_pattern(pattern, f"GENERIC_REDACT[{index}]").groups >= 1


HOSTILE_LINES = {
    name: (unit * (MAX_LINE // len(unit) + 1))[:MAX_LINE]
    for MAX_LINE in (2048,)
    for name, unit in {
        "vyos-prompt": "@a#", "ios-prompt": "R1(config", "prompt-words": "R1(config)#a ", "key": "key ",
        "tacacs": "tacacs-server ", "archive": "1 1 a@", "at": "@", "json": '"x-', "json-us": '"a_',
        "env": "A_", "env-words": "a_b ", "logged": "logged command:", "cmd": "CMD: '", "words": "ab ",
        "community": " community", "spi": "ipsec spi 1 ", "auth": "authentication ", "colon": "a:",
        "backslash": "\\", "password-colon": "password:", "end": "-----END ", "begin": "-----BEGIN ",
        "env-key-no-value": "key_",
        "brace-value": "{ value ", "set-words": "set a ",
        "open-quote": '{ value ""' + "a" * 2040,
    }.items()
}


def _best_of(runs: int, action) -> float:
    import time

    best = float("inf")
    for _ in range(runs):
        started = time.perf_counter()
        action()
        best = min(best, time.perf_counter() - started)
    return best


def test_every_redact_pattern_is_cheap_on_hostile_lines():
    import re

    patterns = list(dict.fromkeys(
        [
            pattern for profile in load_profiles(SHIPPED).values()
            for pattern in (*profile.redact, *profile.redact_local)
        ] + list(GENERIC_REDACT)
    ))
    for pattern in patterns:
        compiled = re.compile(pattern)
        for name, line in HOSTILE_LINES.items():
            cost = _best_of(3, lambda: compiled.sub(lambda match: "", line))
            # Linear patterns cost microseconds; the quadratic one this guards against cost ~7 ms.
            # The bound leaves room for slower CI runners.
            assert cost < 0.002, (pattern, name, cost)


def test_the_value_rules_do_not_rescan_a_run_of_spaces():
    import re

    for pattern in load_profiles(SHIPPED)["paloalto"].redact_local:
        compiled, line = re.compile(pattern), "value" + " " * 2043
        assert _best_of(3, lambda: compiled.sub("", line)) < 0.0005, pattern


def test_redact_generic_handles_512_kib_of_hostile_text_quickly():
    for name, line in HOSTILE_LINES.items():
        text = "\n".join([line] * (512 * 1024 // (len(line) + 1)))
        assert len(text) > 500_000
        cost = _best_of(3, lambda: redact_generic(text))
        # ~0.12 s locally; a quadratic pattern took seconds. Headroom for slower CI runners.
        assert cost < 1.5, (name, cost)


def test_limits_fit_the_batch_budget(ios, vyos):
    # A 20-probe IOS ping with a 5 second timeout (100 s) fits one step, and
    # one run stays well inside the 300 second multi-node batch budget.
    assert (ios.limits.step_timeout, ios.limits.run_timeout) == (110, 150)
    assert (vyos.limits.step_timeout, vyos.limits.run_timeout) == (60, 150)


def test_benign_output_is_unchanged(ios, vyos):
    assert redact_output(ios, IOS_BENIGN) == IOS_BENIGN
    assert redact_output(ios, IOS_BENIGN.replace("\n", "\r\n")) == IOS_BENIGN.replace("\n", "\r\n")
    assert redact_output(vyos, VYOS_BENIGN) == VYOS_BENIGN


def test_redaction_stays_fast_on_hostile_lines(ios, vyos):
    import time

    hostile = [
        ("key " * 500)[:2000], ("tacacs-server " * 150)[:2000], ('"password":' * 200)[:2000],
        ("a" * 1999) + "\\", ('"key": "' + "\\x" * 990)[:2000], (" community" * 200)[:2000],
        "1 1 " + "@" * 1996, ("(config" * 290)[:2000], ("@a" * 1000)[:2000], ("a@b " * 500)[:2000],
        "-----BEGIN " * 180,
    ]
    started = time.monotonic()
    for profile in (ios, vyos):
        for line in hostile:
            redact_output(profile, "\n".join([line] * 20))
    assert time.monotonic() - started < 5


# ------------------------------------------------------ configuration rules


def test_shipped_configuration_rules(ios, vyos):
    from app.services.console_profiles import FlowCommand

    assert ios.flows.config_enter == (FlowCommand("configure terminal", "config"),)
    assert ios.flows.config_exit == (FlowCommand("end", "ready"),)
    assert ios.flows.save == (FlowCommand("write memory", "ready"),)
    assert ios.config.allow is None and ios.config.commit == ()
    assert ios.config.discard == (FlowCommand("end", "ready"),)
    assert ios.config.forbidden_chars == "[?]" and len(ios.config.errors) == 1
    assert (ios.config.max_lines, ios.config.max_line_chars) == (50, 240)
    assert vyos.flows.config_enter == (FlowCommand("configure", "config"),)
    assert vyos.flows.config_exit == (FlowCommand("exit", "ready"),)
    # From the operational prompt back to it.
    assert vyos.flows.save == (
        FlowCommand("configure", "config"), FlowCommand("save", "config"), FlowCommand("exit", "ready"),
    )
    assert vyos.config.commit == (FlowCommand("commit", "config"),)
    assert vyos.config.discard == (FlowCommand("exit discard", "ready"),)
    assert len(vyos.config.allow) == 3 and len(vyos.config.errors) == 4
    assert (vyos.config.max_lines, vyos.config.max_line_chars) == (50, 240)


@pytest.mark.parametrize("prompt", [
    "R1(config)#", "R1(config-if)#", "R1(config-router)#", "R1(dhcp-config)#", "R1(ca-trustpoint)#",
    "R1(cfg-crypto-trans)#", "R1(conf-isa-prof)#", "R1(conf-isa-pol)#", "R1(conf-keyring)#", "R1(ipsec-profile)#",
    "R1(config-ext-nacl)# ",
])
def test_every_ios_configuration_sub_mode_prompt_is_configuration_mode(ios, prompt):
    import re

    assert re.fullmatch(ios.modes["config"], prompt)
    assert not re.fullmatch(ios.prompt, prompt)


@pytest.mark.parametrize("line", ["R1#", "R1>", "R1(config)>", "R1()#", "R1(config)# show", "Username: ", "R1(tcl)#"])
def test_other_ios_lines_are_not_configuration_mode(ios, line):
    import re

    assert not re.fullmatch(ios.modes["config"], line)


def test_ios_config_errors_match_errors_but_not_information(ios):
    import re

    errors = [re.compile(pattern) for pattern in ios.config.errors]
    failing = [
        "% Invalid input detected at '^' marker.", "% Incomplete command.", "% Ambiguous command:  \"in\"",
        "% 10.0.0.0 overlaps with Ethernet0/0", "% Bad mask /33 for address 10.0.0.1", "% Unrecognized command",
        "% Duplicate sequence number", "% Command rejected: Bad VRF name",
    ]
    passing = [
        "% Generating 2048 bit RSA keys, keys will be non-exportable...",
        "% The key modulus size is 2048 bits", "% Key pair was generated at: 10:00:00 UTC Dec 2 2026",
        "% You already have RSA keys defined named R1.lab.",
        "% Interface Ethernet0/1 IP address 10.0.0.1 removed due to enabling VRF x",
        "%LINK-3-UPDOWN: Interface Ethernet0/1, changed state to up", "[OK]",
    ]
    assert all(any(pattern.fullmatch(line) for pattern in errors) for line in failing)
    assert not any(pattern.fullmatch(line) for pattern in errors for line in passing)


def test_vyos_config_errors_match_vyos_failure_lines(vyos):
    import re

    errors = [re.compile(pattern) for pattern in vyos.config.errors]
    failing = [
        "  Set failed", "  Delete failed", "Commit failed", "  Configuration path: [interfaces foo] is not valid",
        "[[interfaces ethernet eth1]] failed",
    ]
    passing = ["No configuration changes to commit", "[edit]", "vyos@R1# ", "Done", "  Value validation passed"]
    assert all(any(pattern.fullmatch(line) for pattern in errors) for line in failing)
    assert not any(pattern.fullmatch(line) for pattern in errors for line in passing)


def test_revision_tracks_configuration_rules(ios):
    changed = load_profile_text(_mutated(config__max_lines=10), source="changed")
    assert changed.config.max_lines == 10 and changed.revision != ios.revision
    # A snapshot section needs the configuration rules (#563): both go together.
    without = load_profile_text(_mutated(config=None, snapshot=None), source="without")
    assert without.config is None and without.revision != ios.revision


def test_revision_tracks_snapshot_rules(ios):
    changed = load_profile_text(_mutated(snapshot__max_chars=4096), source="changed")
    assert changed.snapshot.max_chars == 4096 and changed.revision != ios.revision
    without = load_profile_text(_mutated(snapshot=None), source="without")
    assert without.snapshot is None and without.config is not None and without.revision != ios.revision


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        (_mutated(config__surprise=1), "unknown key 'surprise'"),
        (_mutated(config={"deny": []}), "is missing discard"),
        (_mutated(config__discard=[]), "config.discard must have between 1 and 8"),
        (_mutated(config__discard=[{"send": "end", "expect": "config"}]), "must end with a step that expects ready"),
        (_mutated(config__commit=["commit"]), "every step must expect config"),
        (_mutated(config__commit=[{"send": "commit", "expect": "maybe"}]), "expect must be one of"),
        (_mutated(config__commit=[{"send": "commit {{x}}", "expect": "config"}]), "placeholders"),
        (_mutated(config__commit=[{"send": "commit", "when": "config"}]), "unknown key 'when'"),
        (_mutated(config__forbidden_chars="ab"), "one character class"),
        (_mutated(config__forbidden_chars="[a]b"), "one character class"),
        (_mutated(config__allow=[]), "between 1 and 32"),
        (_mutated(config__allow=["^(a+)+$"]), "must not nest"),
        (_mutated(config__deny=["^set( .*)*$"]), "must not nest"),
        (_mutated(config__errors=["a*a*"]), "same atom twice"),
        (_mutated(config__max_lines=51), "between 1 and 50"),
        (_mutated(config__max_lines=0), "between 1 and 50"),
        (_mutated(config__max_line_chars=257), "between 16 and 256"),
        (_mutated(config__max_lines=True), "must be an integer"),
        (_mutated(config__session_check={"send": "show users"}), "is missing pass"),
        (_mutated(config__deny_paths=["set System login"]), "lowercase keywords"),
        (_mutated(config__deny_paths=["set a||b"]), "lowercase keywords"),
        (_mutated(config__deny_paths=[" ".join(["a"] * 17)]), "1 to 16 words"),
        (_mutated(config__deny_paths=["x"] * 65), "between 0 and 64"),
        (_mutated(config__deny_words=["script"]), "unknown key 'deny_words'"),
        (_mutated(config__session_check={"send": "show users", "pass": "(a+)+"}), "must not nest"),
        (_mutated(config__session_check={"send": "show {{x}}", "pass": "x"}), "placeholders"),
        (_mutated(config__session_check={"send": "show users", "pass": "x", "when": "y"}), "unknown key 'when'"),
        (_mutated(flows__config_enter=["configure terminal"]), "config_enter must end with a step that expects config"),
        (_mutated(flows__config_enter=[]), "needs flows.config_enter"),
        (_mutated(flows__config_exit=[{"send": "end", "expect": "config"}]), "config_exit must end"),
        (_mutated(flows__save=[{"send": "write memory", "expect": "config"}]), "flows.save must end"),
        (_mutated(flows__paging_off=["terminal length 0"] * 8, flows__save=["write memory"] * 8),
         "must stay within 64"),
        (_mutated(modes={"exec": "x"}, flows__ready=[], flows__login=[]), "config mode declared under modes"),
    ],
    ids=lambda value: value if len(value) < 40 else "-",
)
def test_invalid_configuration_rules_are_rejected(text, problem):
    with pytest.raises(ConsoleProfileError, match=problem):
        load_profile_text(text, source="test")


# ----------------------------------------------------- synthesized definitions


def test_build_command_definition_ios(ios):
    definition = build_command_definition(ios, ["show version", "  show ip   route"], definition_id="assistant-1")
    assert definition.id == "assistant-1"
    assert definition.console == "primary"
    assert definition.prompt == ios.prompt
    assert definition.pager == ios.pager
    assert definition.errors == ios.errors
    assert [(step.command, step.capture, step.ends_with) for step in definition.steps] == [
        ("terminal length 0", None, None),
        ("show version", "c1", None),
        ("show ip route", "c2", None),
    ]
    assert [step.command for step in definition.restore] == ["terminal length 24"]
    assert definition.limits.step_timeout == ios.limits.step_timeout
    assert definition.limits.run_timeout == ios.limits.run_timeout
    assert definition.limits.max_output_bytes == ios.limits.max_output_bytes
    # The snippet engine's reserved meanings: exec = not privileged,
    # login = waiting for credentials (both the username and password prompts).
    assert list(definition.modes)[:3] == ["exec", "config", "login"]
    assert "password" not in definition.modes
    import re

    login = re.compile(definition.modes["login"])
    for line in ("Username: ", "login:", "Password: ", "password:"):
        assert login.fullmatch(line), line
    assert not login.fullmatch("R1#")
    assert re.compile(definition.modes["setup"]).fullmatch(
        "Would you like to enter the initial configuration dialog? [yes/no]: "
    )
    assert re.compile(definition.prompt).fullmatch("R1#")
    assert not re.compile(definition.prompt).fullmatch("R1(config)#")
    assert re.compile(definition.modes["config"]).fullmatch("R1(config-if)#")
    # Deterministic: the same commands give the same revision.
    assert build_command_definition(ios, ["show version", "show ip route"], definition_id="assistant-1").revision == (
        definition.revision
    )


def test_build_command_definition_vyos(vyos):
    definition = build_command_definition(
        vyos, ["show interfaces", "ping 10.0.0.1 count 3"], definition_id="assistant-2"
    )
    assert [step.command for step in definition.steps] == [
        "set terminal length 0", "show interfaces", "ping 10.0.0.1 count 3",
    ]
    assert definition.captures == ("c1", "c2")
    assert [step.command for step in definition.restore] == ["set terminal length 24"]
    assert set(definition.modes) == {"config", "login"}
    import re

    assert re.compile(definition.prompt).fullmatch("vyos@vyos:~$ ")
    assert not re.compile(definition.prompt).fullmatch("vyos@vyos# ")
    assert re.compile(definition.modes["config"]).fullmatch("vyos@vyos# ")
    assert re.compile(definition.modes["login"]).fullmatch("vyos login: ")
    assert re.compile(definition.modes["login"]).fullmatch("Password: ")


def test_build_command_definition_matches_the_yaml_path(vyos):
    definition = build_command_definition(vyos, ["show version"], definition_id="assistant-3")
    text = yaml.safe_dump({
        "version": 1, "id": "assistant-3", "name": definition.name, "description": definition.description,
        "console": "primary", "prompt": definition.prompt, "modes": dict(definition.modes),
        "errors": list(definition.errors), "pager": definition.pager,
        "limits": definition.limits.as_json(),
        "steps": [{"command": "set terminal length 0"}, {"command": "show version", "capture": "c1"}],
        "restore": [{"command": "set terminal length 24", "label": "paging"}],
    }, sort_keys=False)
    assert parse_snippet_definition(text).revision == definition.revision


@pytest.mark.parametrize(
    ("commands", "problem"),
    [
        (["reboot"], "not allowed"),
        (["show version", "set terminal length 0"], "not allowed"),
        (["show version | sudo reboot"], "not allowed"),
        (["show {{x}}"], "not allowed"),
        ([], "At least one"),
        ("show version", "At least one"),
        (["show version\nreload"], "printable ASCII"),
        ([f"show w{n}" for n in range(64)], "between 1 and 64"),
    ],
)
def test_build_command_definition_refuses(vyos, commands, problem):
    with pytest.raises(ConsoleProfileError, match=problem):
        build_command_definition(vyos, commands, definition_id="assistant-4")


def test_build_command_definition_validates_the_id(ios):
    with pytest.raises(ConsoleProfileError, match="id"):
        build_command_definition(ios, ["show version"], definition_id="Not Valid")


# ----------------------------------------------------------- templates


@pytest.fixture()
def settings(tmp_path, monkeypatch):
    config = SimpleNamespace(
        LABS_DIR=tmp_path / "labs",
        IMAGES_DIR=tmp_path / "images",
        TMP_DIR=tmp_path / "tmp",
        TEMPLATES_DIR=tmp_path / "templates",
        USER_TEMPLATES_DIR=tmp_path / "user-templates",
    )
    for path in (config.LABS_DIR, config.IMAGES_DIR, config.TMP_DIR, config.TEMPLATES_DIR, config.USER_TEMPLATES_DIR):
        path.mkdir(parents=True, exist_ok=True)
    for module in (
        "app.services.template_service.get_settings",
        "app.services.image_library_service.get_settings",
        "app.services.icon_library_service.get_settings",
    ):
        monkeypatch.setattr(module, lambda: config)
    return config


def _seed(settings, key, extra=""):
    path = settings.TEMPLATES_DIR / "qemu" / f"{key}.yml"
    path.parent.mkdir(exist_ok=True)
    path.write_text("type: qemu\nname: test\nram: 1024\nethernet: 4\nconsole_type: telnet\n" + extra)
    return path


def test_template_console_profile_loads_and_is_exposed(settings):
    _seed(settings, "csrx", "console_profile: ios\n")
    template = TemplateService().get_template("qemu", "csrx")
    assert template.console_profile == "ios"
    assert template.as_response()["console_profile"] == "ios"


@pytest.mark.parametrize("extra", ["", "console_profile:\n", "console_profile: null\n", "console_profile: ''\n"])
def test_template_without_a_console_profile(settings, extra):
    _seed(settings, "plain", extra)
    template = TemplateService().get_template("qemu", "plain")
    assert template.console_profile is None
    assert template.as_response()["console_profile"] is None


@pytest.mark.parametrize("value", ["IOS", "'../ios'", "[ios]", "7", "{id: ios}"])
def test_template_rejects_a_malformed_console_profile(settings, value):
    _seed(settings, "bad", f"console_profile: {value}\n")
    with pytest.raises(TemplateError, match="console_profile"):
        TemplateService().get_template("qemu", "bad")


def test_a_user_template_shadowing_a_builtin_keeps_its_console_profile(settings):
    """#569: an operator-imported template that overrides a builtin of the same key
    and says nothing about its console keeps the builtin's profile; one that names
    its own profile keeps that."""
    _seed(settings, "vyos", "console_profile: vyos\n")
    _seed(settings, "csrx", "console_profile: ios\n")
    user = settings.USER_TEMPLATES_DIR
    (user / "vyos.yml").write_text("type: qemu\nname: VyOS (imported)\nram: 2048\nethernet: 4\nconsole_type: telnet\n")
    (user / "csrx.yml").write_text(
        "type: qemu\nname: CSR (imported)\nram: 4096\nethernet: 4\nconsole_type: telnet\nconsole_profile: vyos\n"
    )

    vyos = TemplateService().get_template("qemu", "vyos")
    assert vyos.name == "VyOS (imported)" and vyos.console_profile == "vyos"
    assert profile_for_node({"type": "qemu", "template": "vyos"}).id == "vyos"
    assert TemplateService().get_template("qemu", "csrx").console_profile == "vyos"


def test_an_explicitly_empty_console_profile_opts_out_of_inheritance(settings):
    _seed(settings, "vyos", "console_profile: vyos\n")
    (settings.USER_TEMPLATES_DIR / "vyos.yml").write_text(
        "type: qemu\nname: VyOS (no console automation)\nram: 2048\nethernet: 4\nconsole_type: telnet\n"
        "console_profile:\n"
    )
    assert TemplateService().get_template("qemu", "vyos").console_profile is None
    assert profile_for_node({"type": "qemu", "template": "vyos"}) is None


def test_template_naming_an_unknown_profile_loads_with_a_warning(settings, caplog):
    _seed(settings, "future", "console_profile: junos\n")
    with caplog.at_level("WARNING"):
        template = TemplateService().get_template("qemu", "future")
    assert template.console_profile == "junos"
    assert "unknown profile 'junos'" in caplog.text
    assert profile_for_node({"type": "qemu", "template": "future"}) is None


def test_profile_for_node_uses_the_server_side_template(settings):
    _seed(settings, "csrx", "console_profile: ios\n")
    _seed(settings, "plain")
    assert profile_for_node({"type": "qemu", "template": "csrx"}).id == "ios"
    # Whatever the node itself claims is ignored.
    assert profile_for_node({"type": "qemu", "template": "plain", "console_profile": "ios"}) is None
    assert profile_for_node({"type": "qemu", "template": "missing"}) is None
    assert profile_for_node({"type": "nonsense", "template": "csrx"}) is None
    assert profile_for_node({"type": "qemu"}) is None
    assert profile_for_node({}) is None


def test_shipped_templates_name_the_shipped_profiles(settings):
    shipped = REPO_ROOT / "backend" / "templates"
    expected = {
        ("iol", "iol"): "ios",
        ("qemu", "csr"): "ios",
        ("qemu", "csr1000v"): "ios",
        ("qemu", "csr1000vng"): "ios",
        ("qemu", "vios"): "ios",
        ("qemu", "viosl2"): "ios",
        ("qemu", "c8000v"): "ios",
        ("qemu", "cat9kv"): "ios",
        ("dynamips", "c7200"): "ios",
        ("qemu", "vyos"): "vyos",
        ("qemu", "paloalto"): "paloalto",
    }
    for (kind, key), profile_id in expected.items():
        target = settings.TEMPLATES_DIR / kind / f"{key}.yml"
        target.parent.mkdir(exist_ok=True)
        target.write_text((shipped / kind / f"{key}.yml").read_text())
    service = TemplateService()
    for (kind, key), profile_id in expected.items():
        assert service.get_template(kind, key).console_profile == profile_id
        assert profile_for_node({"type": kind, "template": key}).id == profile_id
    # Every shipped template that names a profile names a shipped one.
    for path in shipped.rglob("*.yml"):
        value = yaml.safe_load(path.read_text()).get("console_profile")
        if value is not None:
            assert get_profile(value) is not None, path


def test_module_constants():
    assert console_profiles.PROFILES_DIR == SHIPPED


# ------------------------------------------------------------------ PAN-OS


@pytest.fixture(scope="module")
def paloalto():
    return load_profiles(SHIPPED)["paloalto"]


@pytest.mark.parametrize("command", [
    "show clock", "show ntp", "show jobs all", "show jobs id 12", "show system info", "show system info | match model",
    "show system resources", "show system logdb-quota", "show system software status", "show system disk-space",
    "show system disk-space files", "show system environmentals", "show system environmentals fans",
    "show interface all", "show interface ethernet1/1", "show arp all", "show mac all", "show vlan all",
    "show virtual-wire all", "show neighbor interface all", "show lldp neighbors all", "show counter global",
    "show counter global filter severity drop", "show dhcp server lease interface all", "show routing route",
    "show routing protocol bgp summary", "show advanced-routing route", "show high-availability state",
    "show vpn gateway", "show vpn ike-sa", "show vpn ipsec-sa tunnel t1", "show session info", "show session all",
    "show session id 12", "show session all filter source 192.0.2.1", "show running security-policy",
    "show running nat-policy | except disabled", "show user ip-user-mapping all",
    "show user ip-user-mapping all option count", "show user ip-user-mapping all option detail type XMLAPI",
    "show user ip-user-mapping ip 192.0.2.1", "show user group list", "show user group name lab/admins",
    "show user group-mapping statistics", "show user group-mapping state all",
    "show log system receive_time in last-15-minutes", "show log config receive_time in last-hour | match admin",
    "show log traffic direction equal backward receive_time in last-60-seconds src in 192.0.2.1",
    "show log threat receive_time in last-hour severity equal critical",
])
def test_paloalto_read_only_commands(paloalto, command):
    assert explain_command(paloalto, command) == (READ_ONLY, "The command only displays state.")


@pytest.mark.parametrize("command", [
    "ping count 3 host 192.0.2.1", "ping source 192.0.2.2 count 20 host 2001:db8::1",
    "ping count 1 interval 2 size 100 host r1.example.com", "ping count 5 inet6 yes host 2001:db8::1",
    "traceroute host 192.0.2.1", "traceroute max-ttl 30 wait 5 host r1",
])
def test_paloalto_diagnostic_commands(paloalto, command):
    assert classify_command(paloalto, command) == DIAGNOSTIC


@pytest.mark.parametrize("command", [
    # Unbounded or out of bounds, then outside the named forms.
    "ping host 192.0.2.1", "ping count 0 host 192.0.2.1", "ping count 21 host 192.0.2.1",
    "ping count 3 interval 3 host 192.0.2.1", "traceroute max-ttl 31 host 192.0.2.1", "traceroute wait 6 host r1",
    "show log system", "show log system receive_time in last-24-hrs",
    "show log config receive_time in last-hour csv-output equal yes",
    "show log url receive_time in last-hour",
    # Outside the named subtrees.
    "show", "show devices connected", "show admins", "show interface all | match a | match b",
    "show interface all | count", "show user user-id-agent config name a1", "show user server-monitor state all",
    "show user ip-port-user-mapping all", "show user ts-agent state", "show user group-mapping naming",
    "show user group-mapping naming-c server 192.0.2.1", "show user group-m naming-context server 192.0.2.1",
    # Other commands, their abbreviations and chaining.
    "configure", "conf", "set cli scripting-mode off", "request restart system", "debug cli on",
    "test security-policy-match", "show system info; configure", "show system info > x", "show system info ?",
])
def test_paloalto_blocked_commands(paloalto, command):
    # A command that matches no allow pattern counts as configuration, which
    # command runs refuse and this profile has no rules to apply.
    assert classify_command(paloalto, command) in (BLOCKED, CONFIG)


@pytest.mark.parametrize("command", [
    "show config running", "SHOW CONFIG candidate", "show config pushed-shared-policy", "show system state",
    "show system state filter cfg.general", "show system resources follow", "show netstat all yes",
    "show user group-selection list", "show user group-mapping naming-context server 192.0.2.1",
    "show vpn ike-sa cookie", "show session id 1 | match cookie extra", "show system setting ssl-decrypt certificate",
])
def test_paloalto_denied_commands(paloalto, command):
    kind, reason = explain_command(paloalto, command)
    assert kind == BLOCKED
    if "extra" not in command:
        assert DENIED_REASON in reason, reason


@pytest.mark.parametrize(("line", "expected"), [
    ("    phash $1$fakesalt$FakeHashValue00;", "    phash [redacted]"),
    ("set mgt-config users u1 phash $5$fakesalt$FakeHashValue00", "set mgt-config users u1 phash [redacted]"),
    ("<phash>$1$fakesalt$FakeHashValue00</phash>", "<phash>[redacted]</phash>"),
    ("    password -AQ==RmFrZVZhbHVl;", "    password [redacted]"),
    ("    private-key -AQ==RmFrZVZhbHVl;", "    private-key [redacted]"),
    ("    some-new-field -AQ==RmFrZVZhbHVl;", "    some-new-field -AQ==[redacted];"),
    ("+       snmp-community-string FakeComm1;", "+       snmp-community-string [redacted]"),
    ("set deviceconfig system snmp-setting access-setting version v2c snmp-community-string FakeComm1",
     "set deviceconfig system snmp-setting access-setting version v2c snmp-community-string [redacted]"),
    ("set network ike gateway g1 authentication pre-shared-key key FakePsk1",
     "set network ike gateway g1 authentication pre-shared-key key [redacted]"),
    ("set shared server-profile ldap l1 bind-password FakeBind1",
     "set shared server-profile ldap l1 bind-password [redacted]"),
    ("set shared server-profile radius r1 server s1 secret FakeRad1",
     "set shared server-profile radius r1 server s1 secret [redacted]"),
    ("set shared log-settings snmptrap t1 version v3 server s1 authpwd FakeAuth1 privpwd FakePriv1",
     "set shared log-settings snmptrap t1 version v3 server s1 authpwd [redacted]"),
    ("set shared log-settings snmptrap t1 version v2c server s1 community FakeTrap1",
     "set shared log-settings snmptrap t1 version v2c server s1 community [redacted]"),
    ("  authentication-key FakeNtp1;", "  authentication-key [redacted]"),
    ("set deviceconfig system secure-proxy-password FakeProxy1",
     "set deviceconfig system secure-proxy-password [redacted]"),
    ("set shared server-profile ldap l1 wmi-password FakeWmi1",
     "set shared server-profile ldap l1 wmi-password [redacted]"),
    ("set deviceconfig setting management admin-override-password FakeOver1",
     "set deviceconfig setting management admin-override-password [redacted]"),
    ("set deviceconfig system new-master-key FakeMaster1", "set deviceconfig system new-master-key [redacted]"),
    ("set user-id-agent a1 agent-user-override-key FakeKey1",
     "set user-id-agent a1 agent-user-override-key [redacted]"),
    ("request license otp FakeOtp1", "request license otp [redacted]"),
    ("<snmp-community-string>FakeComm2</snmp-community-string>",
     "<snmp-community-string>[redacted]</snmp-community-string>"),
    ('  "snmp-community-string": "FakeComm3",', '  "snmp-community-string": "[redacted]",'),
    ('"authpwd": "FakeAuth3", "privpwd": "FakePriv3", "phash": "FakeHash3"',
     '"authpwd": "[redacted]", "privpwd": "[redacted]", "phash": "[redacted]"'),
    ("Community String: FakeComm4", "Community [redacted]"),
    ("SNMP community    : FakeComm5", "SNMP community    [redacted]"),
    ("Password : FakePw4", "Password [redacted]"),
    ("scp export configuration from running-config.xml to u1:FakeFtp1@192.0.2.9/path",
     "scp export configuration from running-config.xml to u1:[redacted]@192.0.2.9/path"),
    ("admin@PA-VM(active)# set shared scep p1 scep-challenge fixed FakeScep1",
     "admin@PA-VM(active)# set shared scep p1 scep-challenge fixed [redacted]"),
    ("+     fixed FakeScep2;", "+     fixed [redacted]"),
    ("<fixed>FakeScep3</fixed>", "<fixed>[redacted]</fixed>"),
    ('  "fixed": "FakeScep4"', '  "fixed": "[redacted]"'),
    ("set shared log-settings http h1 format config headers Authorization value FakeToken1",
     "set shared log-settings http h1 format config headers Authorization value [redacted]"),
    ('set shared log-settings http h1 format system headers "X Token" value FakeToken2',
     'set shared log-settings http h1 format system headers "X Token" value [redacted]'),
])
def test_paloalto_redaction_matrix(paloalto, line, expected):
    assert redact_output(paloalto, line) == expected
    # The same when the node's platform is unknown.
    assert "Fake" not in redact_generic(line) and "RmFrZVZhbHVl" not in redact_generic(line)


PALOALTO_BENIGN = """\
admin@PA-VM> show system info
hostname: PA-VM
ip-address: 192.0.2.10
netmask: 255.255.255.0
model: PA-VM
sw-version: 11.2.5
app-version: 8000-1234
operational-mode: normal
flags: A:active, ?:loose, C:connect, H:host, S:static, ~:internal, R:rip, O:ospf, B:bgp,
ethernet1/1            16    1     untrust          vr:default       0      192.0.2.1/24
application/service [0:any/any/any/any];
2026/01/01 00:00:00 general informational User admin logged in via CLI
admin@PA-VM> ping count 1 host 192.0.2.1
"""


def test_paloalto_benign_output_is_unchanged(paloalto, ios, vyos):
    assert redact_output(paloalto, PALOALTO_BENIGN) == PALOALTO_BENIGN
    assert redact_generic(PALOALTO_BENIGN) == PALOALTO_BENIGN
    assert redact_output(paloalto, VYOS_BENIGN) == VYOS_BENIGN


# How PAN-OS 11.2 prints an uncommitted change in the JSON output format.
PALOALTO_DIRTY_JSON = """\
admin@PA-VM# show deviceconfig system snmp-setting
{
"@dirtyId":"1",
"access-setting":
{
"version":
{
"v2c":
{
"@dirtyId":"1",
"snmp-community-string":
{
"@dirtyId":"1",
"FakeJson1"}
}
}
}
}

[edit]
admin@PA-VM# """


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_a_secret_on_its_own_json_line_is_redacted(paloalto, newline):
    text = PALOALTO_DIRTY_JSON.replace("\n", newline)
    expected = text.replace('"FakeJson1"}', "[redacted]}")

    assert redact_output(paloalto, text) == expected
    assert "FakeJson1" not in redact_generic(text)


@pytest.mark.parametrize(("text", "expected"), [
    # The brace on the key's line, a nested object and a list; what follows the object is left alone.
    ('"key": {\n"@dirtyId":"1",\n"key":\n{\n"FakeJson2"\n}\n}\n"name": "r1"',
     '"key": {\n"@dirtyId":"1",\n"key":\n{\n[redacted]\n}\n}\n"name": "r1"'),
    ('"community":\n[\n"FakeJson3",\n"FakeJson4"\n]\n"name": "r1"',
     '"community":\n[\n[redacted],\n[redacted]\n]\n"name": "r1"'),
    # Without braces: the value is the next line.
    ('"phash":\n\n"FakeJson5",\n"name": "r1"', '"phash":\n\n[redacted],\n"name": "r1"'),
    # A pager's line inside the object does not end it.
    ('"secret":\n{\nlines 1-23 \n"FakeJson6"}\nmodel: PA-VM',
     '"secret":\n{\n[redacted]\n[redacted]}\nmodel: PA-VM'),
    # Only the key was matched, or the output was cut off: the prompt ends it.
    ('"authpwd":\n\n[edit]\nadmin@PA-VM# ', '"authpwd":\n\n[edit]\nadmin@PA-VM# '),
    ('"privpwd":\n{\nadmin@PA-VM# show clock\nmodel: PA-VM', '"privpwd":\n{\nadmin@PA-VM# show clock\nmodel: PA-VM'),
])
def test_secret_json_objects_over_several_lines(paloalto, text, expected):
    assert redact_output(paloalto, text) == expected
    # A run redacts more than once, and the brackets of a marker are not JSON.
    assert redact_output(paloalto, expected) == expected


@pytest.mark.parametrize("prompt", [
    "admin@PA-VM> ", "vyos@vyos:~$ ", "root@h1:~# ", "Router# ", "Router(config-if)#", "R1>",
])
def test_a_cut_off_secret_object_ends_at_any_prompt(prompt):
    text = f'"secret": {{\n"FakeJson7"\n{prompt}\nhostname r1'

    assert redact_generic(text) == f'"secret": {{\n[redacted]\n{prompt}\nhostname r1'


@pytest.mark.parametrize("line", [
    "admin@PA-VM> ", "admin@PA-VM(active)> ", "admin@PA-VM(passive)(vsys1)> ", "lab.admin@fw-1>",
])
def test_paloalto_operational_prompts(paloalto, line):
    import re

    assert re.fullmatch(paloalto.prompt, line)
    assert not re.fullmatch(paloalto.modes["config"], line)
    assert re.fullmatch(paloalto.modes["config"], line.replace(">", "#"))


def test_paloalto_sign_in_and_question_lines(paloalto):
    import re

    modes = {name: re.compile(pattern) for name, pattern in paloalto.modes.items()}
    assert modes["login"].fullmatch("PA-VM login: ").group("host") == "PA-VM"
    assert modes["password"].fullmatch("Password: ")
    # Printed after a sign-in; it is not a sign-in prompt.
    assert not any(pattern.search("Last login: ") for pattern in modes.values())
    for question in (
        "Do you want to continue? (y or n)", "Do you want to exit Zero Touch Provisioning mode (y/n)[n]?",
        "Continue? (yes/no) ", "Enter old password : ", "Enter new password : ", "Confirm password   : ",
        "New password:", "Retype new password: ",
    ):
        assert modes["confirm"].fullmatch(question), question
    assert not modes["confirm"].search("Password complexity: disabled")


def test_paloalto_runs_in_scripting_mode_and_offers_no_configuration(paloalto):
    definition = build_command_definition(paloalto, ["show system info"], definition_id="assistant-5")
    assert [step.command for step in definition.steps] == ["set cli scripting-mode on", "show system info"]
    assert [step.command for step in definition.restore] == ["set cli scripting-mode off"]
    assert paloalto.config is None and paloalto.snapshot is None
    assert paloalto.flows.config_enter == () and paloalto.flows.save == ()
    assert (paloalto.limits.step_timeout, paloalto.limits.run_timeout) == (60, 150)


@pytest.mark.parametrize("text", [
    # An HTTP server header or SCEP fixed challenge as the other output formats print it.
    "          value FakeHdr7;",
    "          value FakeHdr7",  # read before its ``;`` arrives
    '          value "Bearer FakeHdr7";',
    "          fixed FakeHdr7",
    '<value admin="admin" dirtyId="1">Bearer FakeHdr7</value>',
    '"value":\n{\n"@dirtyId":"1",\n"Bearer FakeHdr7"}',
    '+"snmp-community-string":\n+{\n+"FakeHdr7"}',
    '+"fixed":\n+"FakeHdr7"}\nadmin@PA-VM# ',
    # Without the key line: ``| match``, or scrolled out of the tail that is read.
    '"FakeHdr7"}\nadmin@PA-VM# ',
    '"Bearer FakeHdr7",\n"x": "y"',
    '"FakeHdr7"',
    # Inline in a CSV config log field, and relative commands in an edit context.
    '1,set,"X-Auth-Token  { value FakeHdr7; }",ok',
    '1,set,"scep-challenge { fixed FakeHdr7; }",ok',
    "admin@PA-VM(active)# set fixed FakeHdr7",
    'set value "Bearer FakeHdr7"',
])
def test_panos_header_and_challenge_values_in_every_format(paloalto, text):
    redacted = redact_generic(redact_output(paloalto, text))

    assert "FakeHdr7" not in redacted
    assert redact_generic(redact_output(paloalto, redacted)) == redacted


@pytest.mark.parametrize("text", [
    '"member": [\n"ethernet1/1",\n"ethernet1/2"]\n}',
    '"name": "fw1",\n"model": "PA-VM"',
])
def test_ordinary_values_survive_the_header_rules(paloalto, text):
    assert redact_generic(redact_output(paloalto, text)) == text


@pytest.mark.parametrize("text", [
    # The second value of a diff, or a second ``| match`` hit, after a comma.
    '"community":\n-"FakeOld7",\n+"FakeHdr7",\n"manager":\n"192.0.2.1"}',
    '"community":\n"FakeOld7",\n"FakeHdr7"}',
    # Filtered output: the key line above belongs to something else.
    'admin@PA-VM# show shared | except fixed\n"v2c":\n{\n"@dirtyId":"1",\n"FakeHdr7"}',
    'admin@PA-VM(active)# set Authorization value "Bearer FakeHdr7"',
    'set Authorization value "Bearer FakeHdr7"',
    # A quoted value keeps its ``;`` and ``{``.
    '1,set,"X-Auth  { value ""sid=a; tok=FakeHdr7""; }",ok',
    '1,set,"X-Auth  { value ""{FakeHdr7}""; }",ok',
    '1,set,"X-Auth  { value ""Token token=\\""FakeHdr7\\""""; } ",ok',
    '{ value token="FakeHdr7"; }',
    '{ fixed Fake"FakeHdr7; }',
    '          fixed "Fake FakeHdr7 pass";',
])
def test_panos_secrets_the_key_line_does_not_reach(paloalto, text):
    redacted = redact_generic(redact_output(paloalto, text))

    assert "FakeHdr7" not in redacted
    assert redact_generic(redact_output(paloalto, redacted)) == redacted


@pytest.mark.parametrize("text", [
    '[\n  "PATH=/usr/bin",\n  "LANG=C",\n  "TZ=UTC"\n]\nroot@h:~# ',
    'install_requires=[\n    "requests",\n    "flask",\n]\n',
    '{\n  "items": [\n    {\n      "a": 1\n    },\n    "eth0",\n    "eth1"\n  ]\n}\n',
    'args:\n  - "--verbose"',
    '    "172.17.0.2",\n    "172.17.0.3"\n  ]\n}\nubuntu@h:~$ ',
    '"running"',
    'ubuntu@h:~$ cat motd\n"Hello, world"',
    '{\n  "value": {\n    "type": "counter",\n    "packets": 10\n  },\n  "name": "c1"\n}\n',
    "awk '{ value = $1 } END { print value }' f",
    "msg: {{ value | default('a') }}",
    "mysql> UPDATE t set value = 5 WHERE id = 1;",
    "Errors:\n  fixed  12\n  total  14\n",
    "<value>4096</value>",
    "     value 4096;",
    " bridge-priority {\n     value 4096\n }",
])
def test_the_panos_only_rules_leave_other_platforms_alone(text):
    vyos = load_profiles(SHIPPED)["vyos"]

    assert redact_generic(text) == text
    assert redact_generic(redact_output(vyos, text)) == text


def test_the_local_redaction_keys_are_validated_and_leave_other_revisions_alone():
    profiles = load_profiles(SHIPPED)

    assert [name for name, profile in profiles.items() if profile.keyless_json or profile.redact_local] == ["paloalto"]
    document = (SHIPPED / "paloalto.yml").read_text()
    with pytest.raises(ConsoleProfileError, match="keyless_json"):
        load_profile_text(document.replace("keyless_json: true", "keyless_json: 1"), source="x")
    with pytest.raises(ConsoleProfileError, match=r"redact_local\[0\]"):
        load_profile_text(
            document.replace("redact_local:\n", "redact_local:\n  - 'no group'\n"), source="x",
        )
