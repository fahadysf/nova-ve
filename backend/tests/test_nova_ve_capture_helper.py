# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""``deploy/nova-ve-capture.py`` — the privileged capture helper (#436).

No test touches a real interface or runs a real ``tcpdump``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import threading
import time

import pytest

from tests import capture_fakes as fakes

IFACE = "nve00abd3i1"


@pytest.fixture
def helper():
    spec = importlib.util.spec_from_file_location("nova_ve_capture_helper", fakes.HELPER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def rig(helper, monkeypatch, tmp_path):
    def build(**behaviour):
        tools = fakes.install_tools(tmp_path, IFACE, 7, **behaviour)
        monkeypatch.setattr(helper, "TCPDUMP_BIN", tools["TCPDUMP_BIN"])
        monkeypatch.setattr(helper, "IP_BINS", (tools["ip"],))
        return tmp_path

    return build


@pytest.fixture
def control():
    read_fd, write_fd = os.pipe()
    fds = {"read": read_fd, "write": write_fd}
    yield fds
    for fd in fds.values():
        try:
            os.close(fd)
        except OSError:
            pass


def capture(helper, control, *, seconds=1, max_bytes=4096, max_packets=100, cancelled=None):
    return helper.run_capture(
        IFACE, 7, seconds, max_bytes, max_packets, 65535,
        cancel_fd=control["read"], cancelled=[] if cancelled is None else cancelled,
    )


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.parametrize(
    "name",
    [
        "eth0", "any", "lo", "br-eth0", "nove00abn1", "nve00abd3mth", "nve00abd3i1p",
        "nve00abd3i1\n", "nve00abd3i1 -w/tmp/x", "-i", "../nve00abd3i1", "nve00abd1000i1", "",
    ],
)
def test_arbitrary_interfaces_are_rejected(helper, name):
    with pytest.raises(helper.Failure) as error:
        helper.parse_iface(name)
    assert error.value.code == 2


@pytest.mark.parametrize("name", ["nve00abd3i1", "nve00abd3i1h", "nveffffd999i99h"])
def test_node_interfaces_are_accepted(helper, name):
    assert helper.parse_iface(name) == name


@pytest.mark.parametrize(
    "position, value",
    [
        (2, "0"), (3, "0"), (3, "61"), (3, "-1"), (3, "1.5"), (4, "4095"),
        (4, str(16 * 1024 * 1024 + 1)), (5, "0"), (5, "100001"), (6, "63"),
        (6, "65536"), (6, "64;id"), (3, "9" * 5000),
    ],
)
def test_bounds_are_enforced_before_anything_runs(helper, monkeypatch, capsys, position, value):
    argv = ["capture", IFACE, "7", "1", "4096", "10", "128"]
    argv[position] = value
    monkeypatch.setattr(helper, "run_capture", lambda *a, **k: pytest.fail("must not run"))
    assert helper.main(argv) == 2
    assert json.loads(capsys.readouterr().err)["error"] == "invalid_request"


@pytest.mark.parametrize("argv", [[], ["capture", IFACE], ["shell"], ["probe", "extra"]])
def test_unknown_verbs_and_arity_are_rejected(helper, argv):
    assert helper.main(argv) == 2


def test_tcpdump_argv_is_fixed(helper):
    argv = helper.capture_argv(IFACE, 5, 128)
    assert argv == [
        "/usr/bin/tcpdump", "-i", IFACE, "-p", "-n", "-U", "--immediate-mode",
        "-s", "128", "-c", "5", "-w", "-",
    ]


def test_probe_reports_missing_tcpdump(helper, rig, monkeypatch, tmp_path, capsys):
    rig()
    assert helper.main(["probe"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(helper, "TCPDUMP_BIN", str(tmp_path / "absent"))
    assert helper.main(["probe"]) == 4
    assert json.loads(capsys.readouterr().err)["error"] == "tcpdump_unavailable"


@pytest.mark.parametrize(
    "state",
    [
        None,
        fakes.link(IFACE, 8),                       # replaced object, same name
        fakes.link("eth0", 7),
        fakes.link(IFACE, 7, kind="bridge", data=None),
        fakes.link(IFACE, 7, data="tun"),
        fakes.link(IFACE, 7, kind="veth", data=None),
        [],
        {},
    ],
)
def test_stale_or_wrong_interface_never_starts_tcpdump(helper, rig, control, state):
    root = rig()
    if state is None:
        (root / "ip.json").unlink()
    else:
        (root / "ip.json").write_text(json.dumps(state))
    with pytest.raises(helper.Failure) as error:
        capture(helper, control)
    assert error.value.reason == "interface_changed"
    assert not (root / "tcpdump.argv").exists()


def test_veth_name_requires_veth_kind(helper, rig):
    root = rig()
    (root / "ip.json").write_text(json.dumps(fakes.link(IFACE + "h", 7, "veth", None)))
    helper.verify_interface(IFACE + "h", 7)
    (root / "ip.json").write_text(json.dumps(fakes.link(IFACE + "h", 7)))
    with pytest.raises(helper.Failure):
        helper.verify_interface(IFACE + "h", 7)


def test_complete_capture_returns_the_pcap(helper, rig, control):
    expected = fakes.pcap(b"a" * 60, b"b" * 60)
    rig()
    data, summary = capture(helper, control, max_packets=2)
    assert data == expected
    assert summary == {"stop_reason": "packet_limit", "packets": 2, "bytes": len(expected), "dropped": None}


def test_duration_limit_interrupts_tcpdump(helper, rig, control):
    root = rig(hang=True)
    started = time.monotonic()
    data, summary = capture(helper, control, seconds=1)
    assert 0.9 <= time.monotonic() - started < 4
    assert summary["stop_reason"] == "duration"
    assert summary["dropped"] == 2
    assert data == fakes.pcap(b"a" * 60, b"b" * 60)
    assert (root / "tcpdump.stopped").exists()


def test_byte_limit_keeps_only_whole_records(helper, rig, control):
    rig(stdout=fakes.pcap(*[bytes([n]) * 1000 for n in range(20)]).hex(), hang=True)
    data, summary = capture(helper, control, seconds=30, max_bytes=4096)
    assert summary["stop_reason"] == "byte_limit"
    assert data == fakes.pcap(*[bytes([n]) * 1000 for n in range(4)])
    assert len(data) <= 4096


def test_partial_trailing_record_is_dropped(helper):
    buffer = helper.PcapBuffer(4096)
    whole = fakes.pcap(b"x" * 80)
    stream = whole + fakes.pcap(b"y" * 80)[24:-1]
    for offset in range(0, len(stream), 7):
        buffer.feed(stream[offset:offset + 7])
    assert bytes(buffer.data) == whole
    assert buffer.packets == 1


@pytest.mark.parametrize("stream", [b"not a pcap file at all.....", fakes.pcap() + b"\xff" * 16])
def test_malformed_output_fails(helper, stream):
    with pytest.raises(helper.Failure):
        helper.PcapBuffer(4096).feed(stream)


def test_interface_replaced_during_capture_discards_data(helper, rig, control):
    rig(replace_interface=fakes.link(IFACE, 99), hang=True)
    with pytest.raises(helper.Failure) as error:
        capture(helper, control, seconds=1)
    assert error.value.reason == "interface_changed"


def test_tcpdump_failure_is_reported(helper, rig, control):
    rig(fail="socket: Operation not permitted")
    with pytest.raises(helper.Failure) as error:
        capture(helper, control)
    assert error.value.reason == "capture_failed"
    assert "Operation not permitted" in str(error.value)


@pytest.mark.parametrize("how", ["eof", "signal"])
def test_cancellation_stops_tcpdump(helper, rig, control, how):
    root = rig(hang=True)
    cancelled: list[int] = []

    def cancel():
        deadline = time.monotonic() + 5
        while not (root / "tcpdump.pid").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.2)
        if how == "eof":
            os.close(control["write"])
        else:
            cancelled.append(signal.SIGTERM)

    thread = threading.Thread(target=cancel)
    thread.start()
    started = time.monotonic()
    with pytest.raises(helper.Failure) as error:
        capture(helper, control, seconds=30, cancelled=cancelled)
    thread.join()
    assert error.value.reason == "cancelled"
    assert time.monotonic() - started < 8
    assert _gone(int((root / "tcpdump.pid").read_text()))


def test_backstop_alarm_ends_an_unsupervised_tcpdump(helper, tmp_path):
    child = fakes.script(tmp_path / "sleeper", "import time\ntime.sleep(30)\n")
    proc = subprocess.Popen([str(child)], preexec_fn=lambda: helper._arm_backstop(1))
    assert proc.wait(timeout=10) == -signal.SIGALRM
