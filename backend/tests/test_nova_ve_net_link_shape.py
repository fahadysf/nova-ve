"""#438: link-shaping verbs of ``deploy/nova-ve-net.py``.

``tap-shape-set`` installs one netem root qdisc on a node TAP and reads it
back; ``tap-shape-show`` only reads; ``link-shape-version`` reports support.
These tests cover the helper in isolation: it never runs ``tc``. The helper
module's ``_run_capture`` is replaced so each test records the argv that
WOULD have been spawned and answers with a scripted ``tc`` reply.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = REPO_ROOT / "deploy" / "nova-ve-net.py"
TAP = "nveabcdd12i3"
NESTED = {
    "kind": "netem", "handle": "1:", "root": True, "refcnt": 2,
    "options": {
        "limit": 1000,
        "delay": {"delay": 0.05, "jitter": 0.005, "correlation": 0},
        "loss-random": {"loss": 0.01, "correlation": 0},
        "rate": {"rate": 1250000, "packetoverhead": 0, "cellsize": 0, "celloverhead": 0},
        "ecn": False, "gap": 0,
    },
}
CLEAN = {"kind": "pfifo_fast", "handle": "0:", "root": True, "refcnt": 2, "options": {"bands": 3}}
READBACK = {"qdisc": "netem", "delay_ms": 50, "jitter_ms": 5, "loss_pct": 1, "bandwidth_kbps": 10000}
UNKNOWN = {"qdisc": None, "delay_ms": None, "jitter_ms": None, "loss_pct": None, "bandwidth_kbps": None}


@pytest.fixture
def helper(monkeypatch):
    spec = importlib.util.spec_from_file_location("nova_ve_net_link_shape", HELPER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    calls: list[list[str]] = []
    replies: list[subprocess.CompletedProcess[str]] = []

    def capture(argv):
        calls.append(list(argv))
        if replies:
            return replies.pop(0)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps([CLEAN]), stderr="")

    monkeypatch.setattr(mod, "_run_capture", capture)
    mod._test_capture_calls = calls  # type: ignore[attr-defined]
    mod._test_replies = replies  # type: ignore[attr-defined]
    return mod


def _reply(*, stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def _listing(*items: dict) -> subprocess.CompletedProcess[str]:
    return _reply(stdout=json.dumps(list(items)))


# -- fixed command shape -------------------------------------------------------


def test_version_verb_reports_the_layout_without_a_host_command(helper, capsys):
    assert helper.main(["link-shape-version"]) == 0
    assert capsys.readouterr().out.strip() == "netem-v1"
    assert helper._test_capture_calls == []


@pytest.mark.parametrize(("values", "tail"), [
    ({"delay-ms": "50", "jitter-ms": "5", "loss-pct": "1", "bandwidth-kbps": "10000"},
     ["netem", "limit", "1000", "delay", "50ms", "5ms", "loss", "1%", "rate", "10000kbit"]),
    ({"delay-ms": "0", "jitter-ms": "0", "loss-pct": "0", "bandwidth-kbps": "0"}, None),
    ({"delay-ms": "20", "jitter-ms": "0", "loss-pct": "0", "bandwidth-kbps": "0"},
     ["netem", "limit", "1000", "delay", "20ms"]),
    ({"delay-ms": "0", "jitter-ms": "0", "loss-pct": "0", "bandwidth-kbps": "64"},
     ["netem", "limit", "1000", "rate", "64kbit"]),
    ({"delay-ms": "0", "jitter-ms": "0", "loss-pct": "100", "bandwidth-kbps": "0"},
     ["netem", "limit", "1000", "loss", "100%"]),
])
def test_set_emits_one_fixed_command_from_validated_numbers(helper, capsys, values, tail):
    argv = ["tap-shape-set", TAP] + [part for name, value in values.items() for part in (f"--{name}", value)]
    # The listing before and after is read with the same tc binary; no qdisc is
    # replaced when nothing is impaired and the TAP is already clean.
    helper._test_replies += [_listing(CLEAN), _listing(CLEAN)] if tail is None else [_reply(), _listing(NESTED)]

    assert helper.main(argv) == 0
    commands = helper._test_capture_calls
    clean = dict(UNKNOWN, qdisc="pfifo_fast", delay_ms=0, jitter_ms=0, loss_pct=0, bandwidth_kbps=0)
    if tail is None:
        assert [command[1:] for command in commands] == [["-j", "qdisc", "show", "dev", TAP, "invisible"]] * 2
        assert json.loads(capsys.readouterr().out) == clean
    else:
        assert len(commands) == 2
        # The binary, fixed words, the TAP and the four numbers: nothing else.
        assert commands[0] == [helper.TC_BIN, "qdisc", "replace", "dev", TAP, "root", "handle", "1:", *tail]
        assert commands[1] == [helper.TC_BIN, "-j", "qdisc", "show", "dev", TAP, "invisible"]
        assert json.loads(capsys.readouterr().out) == READBACK


def test_set_reads_back_what_the_kernel_kept(helper, capsys):
    helper._test_replies += [_reply(), _listing(dict(NESTED, options=dict(NESTED["options"], limit=7)))]
    argv = ["tap-shape-set", TAP, "--delay-ms", "50", "--jitter-ms", "5", "--loss-pct", "1",
            "--bandwidth-kbps", "10000"]

    assert helper.main(argv) == 0

    assert json.loads(capsys.readouterr().out) == READBACK


def test_show_only_reads(helper, capsys):
    helper._test_replies.append(_listing(NESTED))

    assert helper.main(["tap-shape-show", TAP]) == 0

    assert helper._test_capture_calls == [[helper.TC_BIN, "-j", "qdisc", "show", "dev", TAP, "invisible"]]
    assert json.loads(capsys.readouterr().out) == READBACK


# -- removing the qdisc --------------------------------------------------------


def test_all_zero_removes_a_netem_root_and_confirms_it(helper, capsys):
    helper._test_replies += [_listing(NESTED), _reply(), _listing(CLEAN), _listing(CLEAN)]
    argv = ["tap-shape-set", TAP, "--delay-ms", "0", "--jitter-ms", "0", "--loss-pct", "0",
            "--bandwidth-kbps", "0"]

    assert helper.main(argv) == 0

    assert [command[1:] for command in helper._test_capture_calls] == [
        ["-j", "qdisc", "show", "dev", TAP, "invisible"],
        ["qdisc", "del", "dev", TAP, "root"],
        ["-j", "qdisc", "show", "dev", TAP, "invisible"],
        ["-j", "qdisc", "show", "dev", TAP, "invisible"],
    ]
    observed = json.loads(capsys.readouterr().out)
    assert observed == dict(UNKNOWN, qdisc="pfifo_fast", delay_ms=0, jitter_ms=0, loss_pct=0, bandwidth_kbps=0)


def test_all_zero_leaves_the_device_default_alone(helper, capsys):
    helper._test_replies.append(_listing(CLEAN))
    argv = ["tap-shape-set", TAP, "--delay-ms", "0", "--jitter-ms", "0", "--loss-pct", "0",
            "--bandwidth-kbps", "0"]

    assert helper.main(argv) == 0

    assert [command[1:5] for command in helper._test_capture_calls] == [
        ["-j", "qdisc", "show", "dev"], ["-j", "qdisc", "show", "dev"],
    ]


def test_removal_fails_while_netem_stays_attached(helper, capsys):
    helper._test_replies += [_listing(NESTED), _reply(), _listing(NESTED)]
    argv = ["tap-shape-set", TAP, "--delay-ms", "0", "--jitter-ms", "0", "--loss-pct", "0",
            "--bandwidth-kbps", "0"]

    assert helper.main(argv) == 1
    assert "still attached" in capsys.readouterr().err


# -- refusals: nothing reaches the host ----------------------------------------


TAP_PAYLOADS = ["", "eth0", "noveabcdd1n1", "nveabcdd12i3h", "nveabcdd12i3p", "nveABCDD12i3",
                "nveabcdd12i100", "nveabcdd1234i3", TAP + "\n", TAP + " ", TAP + "; reboot",
                "$(reboot)", "`reboot`", "&& reboot", "| nc x 1", "../../dev/tap", "a" * 64,
                "nveabcdd12i3\x00nveabcdd12i4"]
NUMBER_PAYLOADS = ["-1", "+5", "5.5", "50ms", "1e2", "0x10", " 5", "5 ", "5\n", "", "١٢",
                   "$(reboot)", "`reboot`", "; reboot", "999999999999", "١00", "10001" * 3]


@pytest.mark.parametrize("payload", TAP_PAYLOADS)
def test_set_refuses_every_malformed_tap_name(helper, capsys, payload):
    argv = ["tap-shape-set", payload, "--delay-ms", "1", "--jitter-ms", "0", "--loss-pct", "0",
            "--bandwidth-kbps", "0"]
    assert helper.main(argv) == 2
    assert "tap_name" in capsys.readouterr().err
    assert helper._test_capture_calls == []


@pytest.mark.parametrize("payload", TAP_PAYLOADS)
def test_show_refuses_every_malformed_tap_name(helper, capsys, payload):
    assert helper.main(["tap-shape-show", payload]) == 2
    assert helper._test_capture_calls == []


@pytest.mark.parametrize("option", ["--delay-ms", "--jitter-ms", "--loss-pct", "--bandwidth-kbps"])
@pytest.mark.parametrize("payload", NUMBER_PAYLOADS)
def test_set_refuses_every_number_that_is_not_a_plain_decimal(helper, capsys, option, payload):
    argv = ["tap-shape-set", TAP, "--delay-ms", "1", "--jitter-ms", "0", "--loss-pct", "0",
            "--bandwidth-kbps", "0"]
    argv[argv.index(option) + 1] = payload
    assert helper.main(argv) == 2
    assert "argument failed validation" in capsys.readouterr().err
    assert helper._test_capture_calls == []


@pytest.mark.parametrize(("option", "bound"), [
    ("--delay-ms", "10001"), ("--jitter-ms", "1001"), ("--loss-pct", "101"),
    ("--bandwidth-kbps", "10000001"),
])
def test_set_refuses_each_number_just_past_its_bound(helper, capsys, option, bound):
    argv = ["tap-shape-set", TAP, "--delay-ms", "1", "--jitter-ms", "0", "--loss-pct", "0",
            "--bandwidth-kbps", "0"]
    argv[argv.index(option) + 1] = bound
    assert helper.main(argv) == 2
    assert helper._test_capture_calls == []


@pytest.mark.parametrize(("delay", "jitter"), [("0", "1"), ("5", "6")])
def test_set_refuses_jitter_above_delay(helper, capsys, delay, jitter):
    argv = ["tap-shape-set", TAP, "--delay-ms", delay, "--jitter-ms", jitter, "--loss-pct", "0",
            "--bandwidth-kbps", "0"]
    assert helper.main(argv) == 2
    assert "jitter_ms>delay_ms" in capsys.readouterr().err
    assert helper._test_capture_calls == []


def test_set_accepts_each_number_at_its_bound(helper):
    helper._test_replies += [_reply(), _listing(NESTED)]
    argv = ["tap-shape-set", TAP, "--delay-ms", "10000", "--jitter-ms", "1000", "--loss-pct", "100",
            "--bandwidth-kbps", "10000000"]
    assert helper.main(argv) == 0
    assert helper._test_capture_calls[0][8:] == [
        "netem", "limit", "1000", "delay", "10000ms", "1000ms", "loss", "100%", "rate", "10000000kbit",
    ]


def test_set_requires_every_number(helper):
    assert helper.main(["tap-shape-set", TAP, "--delay-ms", "1"]) == 2
    assert helper.main(["tap-shape-set", TAP]) == 2
    assert helper._test_capture_calls == []


# -- host failures -------------------------------------------------------------


def test_a_refused_command_is_reported_and_nothing_is_read_back(helper, capsys):
    helper._test_replies.append(_reply(returncode=2, stderr="RTNETLINK answers: No such file or directory"))
    argv = ["tap-shape-set", TAP, "--delay-ms", "5", "--jitter-ms", "0", "--loss-pct", "0",
            "--bandwidth-kbps", "0"]

    assert helper.main(argv) == 1

    assert "No such file or directory" in capsys.readouterr().err
    assert len(helper._test_capture_calls) == 1


def test_a_missing_tc_binary_is_a_failure_not_a_crash(helper, monkeypatch, capsys):
    def missing(argv):
        raise FileNotFoundError(2, "No such file or directory", helper.TC_BIN)

    monkeypatch.setattr(helper, "_run_capture", missing)

    assert helper.main(["tap-shape-show", TAP]) == 1
    assert "required binary not found" in capsys.readouterr().err


@pytest.mark.parametrize("reply", [
    _reply(returncode=1, stderr="Cannot find device"),
    _reply(stdout="qdisc noqueue 0: dev lo root refcnt"),
    _reply(stdout='{"kind": "netem"}'),
    _reply(stdout="[1, 2]"),
    _reply(stdout=""),
])
def test_an_unusable_listing_cannot_be_verified(helper, capsys, reply):
    helper._test_replies.append(reply)
    assert helper.main(["tap-shape-show", TAP]) == 1
    assert capsys.readouterr().out == ""


def test_a_setting_stands_when_only_its_readback_fails(helper, capsys):
    helper._test_replies += [_reply(), _reply(stdout="not json")]
    argv = ["tap-shape-set", TAP, "--delay-ms", "5", "--jitter-ms", "0", "--loss-pct", "0",
            "--bandwidth-kbps", "0"]

    assert helper.main(argv) == 0

    observed = json.loads(capsys.readouterr().out)
    assert observed["qdisc"] is None and observed["error"] == "tc did not return a qdisc listing as JSON"


# -- reading the kernel's reply ------------------------------------------------


@pytest.mark.parametrize(("items", "expected"), [
    ([NESTED], READBACK),
    # An older iproute2 prints flat values: ticks of one nanosecond and a share of 2**32.
    ([{"kind": "netem", "root": True, "options": {
        "limit": 1000, "delay": 50000000, "jitter": 5000000, "loss": 42949673, "rate": 1250000,
    }}], READBACK),
    ([{"kind": "netem", "root": True, "options": {"loss-random": {"loss": 1, "correlation": 0}}}],
     dict(UNKNOWN, qdisc="netem", delay_ms=0, jitter_ms=0, loss_pct=100, bandwidth_kbps=0)),
    ([{"kind": "netem", "root": True, "options": {"rate": {"rate": 8000}}}],
     dict(UNKNOWN, qdisc="netem", delay_ms=0, jitter_ms=0, loss_pct=0, bandwidth_kbps=64)),
    ([CLEAN], dict(UNKNOWN, qdisc="pfifo_fast", delay_ms=0, jitter_ms=0, loss_pct=0, bandwidth_kbps=0)),
    ([{"kind": "noqueue", "handle": "0:", "root": True, "refcnt": 2, "options": {}}],
     dict(UNKNOWN, qdisc="noqueue", delay_ms=0, jitter_ms=0, loss_pct=0, bandwidth_kbps=0)),
    ([{"kind": "tbf", "root": True, "options": {"rate": 1000}}],
     dict(UNKNOWN, qdisc="tbf", delay_ms=0, jitter_ms=0, loss_pct=0, bandwidth_kbps=0)),
    ([], UNKNOWN),
    # A netem listing without options: the qdisc is there, its values are not known.
    ([{"kind": "netem", "root": True, "options": {}}], dict(UNKNOWN, qdisc="netem")),
    ([{"kind": "netem", "root": True, "options": {"delay": {"delay": "0.05"}}}],
     dict(UNKNOWN, qdisc="netem", jitter_ms=0, loss_pct=0, bandwidth_kbps=0)),
    # Set out of band to a fraction of a unit: reported as unknown, never rounded into a claim.
    ([{"kind": "netem", "root": True, "options": {"delay": {"delay": 0.0505, "jitter": 0}}}],
     dict(UNKNOWN, qdisc="netem", jitter_ms=0, loss_pct=0, bandwidth_kbps=0)),
    ([{"kind": "netem", "root": True, "options": {"rate": {"rate": 154321}}}],
     dict(UNKNOWN, qdisc="netem", delay_ms=0, jitter_ms=0, loss_pct=0)),
    # A qdisc under a parent is not the root and is ignored.
    ([{"kind": "netem", "parent": "1:1", "options": {"delay": {"delay": 9}}}, CLEAN],
     dict(UNKNOWN, qdisc="pfifo_fast", delay_ms=0, jitter_ms=0, loss_pct=0, bandwidth_kbps=0)),
    # Values of a type tc never sends: unknown, never a crash and never a claim.
    ([{"kind": "netem", "root": True, "options": {"delay": {"delay": "x"}, "loss-random": {"loss": "y"},
                                                   "rate": {"rate": "z"}}}],
     dict(UNKNOWN, qdisc="netem", jitter_ms=0)),
    ([{"kind": "netem", "root": True, "options": {"delay": "x", "loss": "y", "rate": "z"}}],
     dict(UNKNOWN, qdisc="netem", jitter_ms=0)),
])
def test_readback_is_normalised_to_whole_units(helper, capsys, items, expected):
    helper._test_replies.append(_listing(*items))

    assert helper.main(["tap-shape-show", TAP]) == 0

    assert json.loads(capsys.readouterr().out) == expected
