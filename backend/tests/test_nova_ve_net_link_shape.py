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
ADVANCED_READBACK = {
    "version": 1, "jitter_distribution": None, "jitter_correlation_pct": 0, "loss_correlation_pct": 0,
    "burst_loss": None, "duplicate_pct": 0, "corrupt_pct": 0, "reorder_pct": 0, "queue_limit_packets": 0,
}
NESTED_READBACK = dict(READBACK, owned=True, advanced=ADVANCED_READBACK)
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
    assert capsys.readouterr().out.strip() == "netem-v2"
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
    helper._test_replies += (
        [_listing(CLEAN), _listing(CLEAN)] if tail is None else [_listing(CLEAN), _reply(), _listing(NESTED)]
    )

    assert helper.main(argv) == 0
    commands = helper._test_capture_calls
    clean = dict(UNKNOWN, qdisc="pfifo_fast", delay_ms=0, jitter_ms=0, loss_pct=0, bandwidth_kbps=0)
    show = [helper.TC_BIN, "-j", "qdisc", "show", "dev", TAP, "invisible"]
    if tail is None:
        assert commands == [show] * 2
        assert json.loads(capsys.readouterr().out) == clean
    else:
        # The root is read first, to know whose it is.
        assert len(commands) == 3 and commands[0] == show and commands[2] == show
        # The binary, fixed words, the TAP and the four numbers: nothing else.
        assert commands[1] == [helper.TC_BIN, "qdisc", "replace", "dev", TAP, "root", "handle", "1:", *tail]
        assert json.loads(capsys.readouterr().out) == NESTED_READBACK


def test_set_reads_back_what_the_kernel_kept(helper, capsys):
    helper._test_replies += [
        _listing(CLEAN), _reply(), _listing(dict(NESTED, options=dict(NESTED["options"], limit=7))),
    ]
    argv = ["tap-shape-set", TAP, "--delay-ms", "50", "--jitter-ms", "5", "--loss-pct", "1",
            "--bandwidth-kbps", "10000"]

    assert helper.main(argv) == 0

    assert json.loads(capsys.readouterr().out) == dict(
        NESTED_READBACK, advanced=dict(ADVANCED_READBACK, queue_limit_packets=7)
    )


def test_show_only_reads(helper, capsys):
    helper._test_replies.append(_listing(NESTED))

    assert helper.main(["tap-shape-show", TAP]) == 0

    assert helper._test_capture_calls == [[helper.TC_BIN, "-j", "qdisc", "show", "dev", TAP, "invisible"]]
    assert json.loads(capsys.readouterr().out) == NESTED_READBACK


# -- removing the qdisc --------------------------------------------------------


def test_all_zero_removes_a_netem_root_and_confirms_it(helper, capsys):
    helper._test_replies += [_listing(NESTED), _reply(), _listing(CLEAN), _listing(CLEAN)]
    argv = ["tap-shape-set", TAP, "--delay-ms", "0", "--jitter-ms", "0", "--loss-pct", "0",
            "--bandwidth-kbps", "0"]

    assert helper.main(argv) == 0

    assert [command[1:] for command in helper._test_capture_calls] == [
        ["-j", "qdisc", "show", "dev", TAP, "invisible"],
        ["qdisc", "del", "dev", TAP, "root", "handle", "1:"],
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


# -- whose root qdisc it is ----------------------------------------------------


SHAPE_ARGV = ["tap-shape-set", TAP, "--delay-ms", "50", "--jitter-ms", "5", "--loss-pct", "1",
              "--bandwidth-kbps", "10000"]
BASIC_NO_JITTER_ARGV = [*SHAPE_ARGV[:5], "0", *SHAPE_ARGV[6:]]
NO_JITTER_OPTIONS = dict(NESTED["options"], delay={"delay": 0.05, "jitter": 0, "correlation": 0})
RESET_ARGV = ["tap-shape-set", TAP, "--delay-ms", "0", "--jitter-ms", "0", "--loss-pct", "0",
              "--bandwidth-kbps", "0"]
# Roots attached by something else: another handle, or netem under a handle not 1:.
FOREIGN = [
    {"kind": "tbf", "handle": "8001:", "root": True, "options": {"rate": 1000}},
    {"kind": "netem", "handle": "8002:", "root": True, "options": {"limit": 1000}},
    {"kind": "htb", "handle": "1:", "root": True, "options": {}},
    {"kind": "htb", "handle": "b485:", "root": True, "options": {}},
    {"kind": "fq_codel", "root": True, "options": {}},  # no handle listed: not the default
]
# Kernel defaults: whatever the kind, the handle is 0:.
DEFAULTS = [
    CLEAN,
    {"kind": "noqueue", "handle": "0:", "root": True, "refcnt": 2, "options": {}},
    {"kind": "fq_codel", "handle": "0:", "root": True, "options": {}},
    {"kind": "mq", "handle": "0:", "root": True, "options": {}},
]


def _verbs(helper) -> list[str]:
    return [command[1] if command[1] != "-j" else "show" for command in helper._test_capture_calls]


@pytest.mark.parametrize("root", FOREIGN, ids=lambda root: f"{root['kind']}-{root.get('handle')}")
def test_shaping_refuses_a_root_qdisc_it_did_not_install(helper, capsys, root):
    helper._test_replies.append(_listing(root))

    assert helper.main(SHAPE_ARGV) == 1

    err = capsys.readouterr().err
    assert "a root qdisc not installed by nova-ve" in err and "it is left in place" in err
    assert f"({root['kind']} {root.get('handle', '?')})" in err
    # Read only: nothing was replaced.
    assert _verbs(helper) == ["show"]


@pytest.mark.parametrize("root", FOREIGN, ids=lambda root: f"{root['kind']}-{root.get('handle')}")
def test_a_reset_preserves_a_root_qdisc_it_did_not_install(helper, capsys, root):
    helper._test_replies += [_listing(root), _listing(root)]

    assert helper.main(RESET_ARGV) == 0

    assert _verbs(helper) == ["show", "show"]  # the check, then the readback: no delete
    observed = json.loads(capsys.readouterr().out)
    assert observed["qdisc"] == root["kind"]
    if root["kind"] == "netem":
        assert observed["owned"] is False


@pytest.mark.parametrize("root", [*DEFAULTS, None], ids=lambda root: root["kind"] if root else "none")
def test_shaping_replaces_the_kernel_default(helper, root):
    helper._test_replies += [_listing(root) if root else _listing(), _reply(), _listing(NESTED)]

    assert helper.main(SHAPE_ARGV) == 0

    assert _verbs(helper) == ["show", "qdisc", "show"]
    assert helper._test_capture_calls[1][2:9] == ["replace", "dev", TAP, "root", "handle", "1:", "netem"]


@pytest.mark.parametrize(("current", "next_handle"), [("1:", "b485:"), ("b485:", "1:")])
def test_shaping_installs_a_fresh_owned_qdisc(helper, capsys, current, next_handle):
    helper._test_replies += [
        _listing(dict(NESTED, handle=current)), _reply(), _listing(dict(NESTED, handle=next_handle)),
    ]

    assert helper.main(SHAPE_ARGV) == 0

    assert _verbs(helper) == ["show", "qdisc", "show"]
    assert helper._test_capture_calls[1][2:9] == ["replace", "dev", TAP, "root", "handle", next_handle, "netem"]
    assert json.loads(capsys.readouterr().out) == NESTED_READBACK


@pytest.mark.parametrize("queue_limit", [0, 1000])
def test_unchanged_supported_profile_keeps_the_queued_packets(helper, queue_limit):
    current = dict(NESTED, options=NO_JITTER_OPTIONS)
    helper._test_replies += [_listing(current), _listing(current)]
    advanced = json.dumps({"queue_limit_packets": queue_limit})

    assert helper.main([*BASIC_NO_JITTER_ARGV, "--advanced-json", advanced]) == 0

    assert _verbs(helper) == ["show", "show"]


def test_same_burst_profile_keeps_the_queue_when_saved_random_loss_differs(helper):
    burst = {"enter_pct": 0.1, "exit_pct": 25.25, "bad_loss_pct": 94, "good_loss_pct": 2.3}
    advanced = json.dumps({"burst_loss": burst, "reorder_pct": 5})
    options = dict(NO_JITTER_OPTIONS, gap=1)
    del options["loss-random"]
    options.update({
        "loss-gemodel": {"p": 0.001, "r": 0.2525, "1-h": 0.94, "1-k": 0.023},
        "reorder": {"reorder": 0.05, "correlation": 0},
    })
    current = dict(NESTED, options=options)
    helper._test_replies += [_listing(current), _listing(current)]

    assert helper.main([*BASIC_NO_JITTER_ARGV, "--advanced-json", advanced]) == 0

    assert _verbs(helper) == ["show", "show"]


@pytest.mark.parametrize("extra", [
    {"slot": {"min-delay": 0.01}},
    {"ecn": True},
    {"gap": 7},
    {"delay": {"delay": 0.05, "jitter": 0, "correlation": 0, "unexpected": 0}},
    {"duplicate": {"duplicate": 0, "correlation": 0.4}},
    {"rate": dict(NO_JITTER_OPTIONS["rate"], packetoverhead=8)},
    {"rate": dict(NO_JITTER_OPTIONS["rate"], rate=1250010)},
    {"rate": {"rate": 1250000}},
    {"delay": {"delay": 0.06, "jitter": 0, "correlation": 0}},
    {"loss-gemodel": {"p": 0.01}},
])
def test_unverifiable_or_different_owned_profiles_are_replaced(helper, extra):
    current = dict(NESTED, options=NO_JITTER_OPTIONS | extra)
    helper._test_replies += [_listing(current), _reply(), _listing(dict(NESTED, handle="b485:"))]

    assert helper.main(BASIC_NO_JITTER_ARGV) == 0

    assert _verbs(helper) == ["show", "qdisc", "show"]
    assert helper._test_capture_calls[1][7] == "b485:"


def test_an_attached_child_queue_disables_the_short_circuit(helper):
    current = dict(NESTED, options=NO_JITTER_OPTIONS)
    child = {"kind": "pfifo", "handle": "10:", "parent": "1:1"}
    helper._test_replies += [_listing(current, child), _reply(), _listing(dict(NESTED, handle="b485:"))]

    assert helper.main(BASIC_NO_JITTER_ARGV) == 0

    assert _verbs(helper) == ["show", "qdisc", "show"]


def test_reset_deletes_the_current_reserved_handle(helper, capsys):
    helper._test_replies += [_listing(dict(NESTED, handle="b485:")), _reply(), _listing(CLEAN), _listing(CLEAN)]

    assert helper.main(RESET_ARGV) == 0

    assert helper._test_capture_calls[1][1:] == ["qdisc", "del", "dev", TAP, "root", "handle", "b485:"]


def test_advanced_options_round_trip_from_fixed_argv_and_nested_tc_readback(helper, capsys):
    burst = {"enter_pct": 0.1, "exit_pct": 25.25, "bad_loss_pct": 94, "good_loss_pct": 2.3}
    advanced = {
        "version": 1, "jitter_distribution": "normal", "jitter_correlation_pct": 17.25,
        "burst_loss": burst, "duplicate_pct": 0.25, "corrupt_pct": 2, "reorder_pct": 5,
        "queue_limit_packets": 1200,
    }
    kernel_options = {
        "limit": 1200, "delay": {"delay": 0.05, "jitter": 0.005, "correlation": 0.1725},
        "loss-gemodel": {"p": 0.001, "r": 0.2525, "1-h": 0.94, "1-k": 0.023},
        "duplicate": {"duplicate": 0.0025}, "corrupt": {"corrupt": 0.02},
        "reorder": {"reorder": 0.05}, "rate": {"rate": 1250000}, "ecn": False, "gap": 1,
    }
    helper._test_replies += [_listing(CLEAN), _reply(), _listing(dict(NESTED, options=kernel_options))]

    assert helper.main([*SHAPE_ARGV, "--advanced-json", json.dumps(advanced)]) == 0

    assert helper._test_capture_calls[1][8:] == [
        "netem", "limit", "1200", "delay", "50ms", "5ms", "17.25%", "distribution", "normal",
        "loss", "gemodel", "0.1%", "25.25%", "94%", "2.3%", "duplicate", "0.25%", "corrupt", "2%",
        "reorder", "5%", "rate", "10000kbit",
    ]
    assert json.loads(capsys.readouterr().out) == dict(
        NESTED_READBACK, loss_pct=0, advanced=ADVANCED_READBACK | advanced | {"jitter_distribution": None}
    )


def test_replacing_advanced_profile_grafts_fresh_queue_with_builtin_uniform_jitter(helper, capsys):
    prior = dict(NESTED, options={"corrupt": {"corrupt": 0.02}, "rate": {"rate": 1250000}})
    next_options = {"version": 1, "jitter_distribution": "uniform", "loss_correlation_pct": 22.5}
    helper._test_replies += [_listing(prior), _reply(), _listing(dict(NESTED, handle="b485:"))]

    assert helper.main([*SHAPE_ARGV, "--advanced-json", json.dumps(next_options)]) == 0

    assert helper._test_capture_calls[1][6:] == [
        "handle", "b485:", "netem", "limit", "1000", "delay", "50ms", "5ms",
        "loss", "1%", "22.5%", "rate", "10000kbit",
    ]


def test_a_queue_only_profile_is_active_and_can_be_read(helper, capsys):
    queue = dict(NESTED, options={"limit": 400, "ecn": False})
    helper._test_replies += [_listing(CLEAN), _reply(), _listing(queue)]

    assert helper.main([*RESET_ARGV, "--advanced-json", '{"version": 1, "queue_limit_packets": 400}']) == 0

    assert helper._test_capture_calls[1][8:] == ["netem", "limit", "400"]
    assert json.loads(capsys.readouterr().out) == {
        "qdisc": "netem", "owned": True, "delay_ms": 0, "jitter_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0,
        "advanced": dict(ADVANCED_READBACK, jitter_distribution="default", queue_limit_packets=400),
    }


@pytest.mark.parametrize("raw", [
    "[]", "not-json", "{}" * 5110, '{"version":true}', '{"version":2}', '{"extra":0}',
    '{"duplicate_pct":NaN}', '{"duplicate_pct":0.001}', '{"corrupt_pct":"3%"}',
    '{"queue_limit_packets":100001}', '{"queue_limit_packets":true}',
    '{"jitter_distribution":"../normal"}', '{"jitter_distribution":"normal"}',
    '{"jitter_correlation_pct":1}', '{"loss_correlation_pct":1}', '{"reorder_pct":1}',
    '{"burst_loss":{"enter_pct":1,"exit_pct":0,"bad_loss_pct":90,"good_loss_pct":1}}',
])
def test_invalid_advanced_options_never_call_tc(helper, raw):
    assert helper.main([*RESET_ARGV, "--advanced-json", raw]) == 2
    assert helper._test_capture_calls == []


def test_a_reset_is_idempotent(helper, capsys):
    # First: the helper's own qdisc is removed. Second: nothing is left to remove.
    helper._test_replies += [_listing(NESTED), _reply(), _listing(CLEAN), _listing(CLEAN)]
    helper._test_replies += [_listing(CLEAN), _listing(CLEAN)]

    assert helper.main(RESET_ARGV) == 0
    assert helper.main(RESET_ARGV) == 0

    assert _verbs(helper) == ["show", "qdisc", "show", "show", "show", "show"]
    assert [command[2] for command in helper._test_capture_calls if command[1] == "qdisc"] == ["del"]
    first, second = (json.loads(line) for line in capsys.readouterr().out.splitlines())
    assert first == second == dict(UNKNOWN, qdisc="pfifo_fast", delay_ms=0, jitter_ms=0, loss_pct=0,
                                   bandwidth_kbps=0)


def test_a_reset_of_a_device_with_no_root_listed_is_a_no_op(helper):
    helper._test_replies += [_listing(), _listing()]

    assert helper.main(RESET_ARGV) == 0

    assert _verbs(helper) == ["show", "show"]


def test_the_refusal_names_the_foreign_qdisc_in_printable_text_only(helper, capsys):
    helper._test_replies.append(_listing({"kind": "tbf\n\x1b[31m" + "x" * 80, "handle": 7, "root": True}))

    assert helper.main(SHAPE_ARGV) == 1

    err = capsys.readouterr().err
    assert "\x1b" not in err and err.count("\n") == 1
    # 32 printable characters at most: "tbf[31m" and 25 of the x.
    assert "(tbf[31m" + "x" * 25 + " ?)" in err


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
    helper._test_replies += [_listing(CLEAN), _reply(), _listing(NESTED)]
    argv = ["tap-shape-set", TAP, "--delay-ms", "10000", "--jitter-ms", "1000", "--loss-pct", "100",
            "--bandwidth-kbps", "10000000"]
    assert helper.main(argv) == 0
    assert helper._test_capture_calls[1][8:] == [
        "netem", "limit", "1000", "delay", "10000ms", "1000ms", "loss", "100%", "rate", "10000000kbit",
    ]


def test_set_requires_every_number(helper):
    assert helper.main(["tap-shape-set", TAP, "--delay-ms", "1"]) == 2
    assert helper.main(["tap-shape-set", TAP]) == 2
    assert helper._test_capture_calls == []


# -- host failures -------------------------------------------------------------


def test_a_refused_command_is_reported_and_nothing_is_read_back(helper, capsys):
    helper._test_replies += [
        _listing(CLEAN), _reply(returncode=2, stderr="RTNETLINK answers: No such file or directory"),
    ]
    argv = ["tap-shape-set", TAP, "--delay-ms", "5", "--jitter-ms", "0", "--loss-pct", "0",
            "--bandwidth-kbps", "0"]

    assert helper.main(argv) == 1

    assert "No such file or directory" in capsys.readouterr().err
    assert [command[1] for command in helper._test_capture_calls] == ["-j", "qdisc"]


def test_a_device_that_cannot_be_listed_is_not_shaped(helper, capsys):
    helper._test_replies.append(_reply(returncode=1, stderr="Cannot find device"))
    argv = ["tap-shape-set", TAP, "--delay-ms", "5", "--jitter-ms", "0", "--loss-pct", "0",
            "--bandwidth-kbps", "0"]

    assert helper.main(argv) == 1

    assert "Cannot find device" in capsys.readouterr().err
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
    helper._test_replies += [_listing(CLEAN), _reply(), _reply(stdout="not json")]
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

    observed = json.loads(capsys.readouterr().out)
    assert {key: value for key, value in observed.items() if key not in ("advanced", "owned")} == expected


def test_legacy_flat_output_provides_no_advanced_readback(helper, capsys):
    helper._test_replies.append(_listing(dict(NESTED, options={"limit": 1000, "delay": 50000000})))

    assert helper.main(["tap-shape-show", TAP]) == 0

    assert "advanced" not in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("options", [
    {"ecn": False, "loss-gemodel": {"p": 0.05}},
    {"loss-gemodel": []},
    {"loss-state": {"p13": 0.1, "p31": 0.2, "p32": 0.3, "p23": 0.4, "p14": 0.5}},
])
def test_unreadable_nonrandom_loss_is_not_mistaken_for_zero_loss(helper, capsys, options):
    helper._test_replies.append(_listing(dict(NESTED, options=options)))

    assert helper.main(["tap-shape-show", TAP]) == 0

    observed = json.loads(capsys.readouterr().out)
    assert observed["loss_pct"] is None
    assert "advanced" not in observed
