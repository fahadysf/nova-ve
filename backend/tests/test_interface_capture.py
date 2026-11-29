# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Lab-scoped bounded interface capture (#436).

The end-to-end tests run the real helper behind a fake ``sudo`` against fake
host tools.
"""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import psutil
import pytest

from app.services import host_net, interface_capture as capture
from app.services import node_runtime_service as nrs
from tests import capture_fakes as fakes

LAB = "lab-a"
IFINDEX = 7


@pytest.fixture
def host(monkeypatch, tmp_path):
    instance = tmp_path / "instance_id"
    instance.write_text("capture-test-host")
    monkeypatch.setenv("NOVA_VE_INSTANCE_ID_FILE", str(instance))
    monkeypatch.delenv("NOVA_VE_SANDBOX_MODE", raising=False)
    monkeypatch.setattr(nrs, "get_settings", lambda: SimpleNamespace(TMP_DIR=tmp_path / "tmp"))
    sysfs = tmp_path / "sys"
    monkeypatch.setattr(capture, "_SYSFS_NET", sysfs)
    monkeypatch.setattr(capture, "_probe_cache", None)
    nrs.NodeRuntimeService.reset_registry()
    runtime_dir = tmp_path / "tmp" / "node-runtime"
    runtime_dir.mkdir(parents=True)

    def add_iface(name, ifindex=IFINDEX):
        (sysfs / name).mkdir(parents=True, exist_ok=True)
        (sysfs / name / "ifindex").write_text(f"{ifindex}\n")

    def add_runtime(lab_id=LAB, node_id=3, kind="qemu", index=1, record=None, alive=True):
        if kind == "docker":
            name = host_net.veth_host_name(lab_id, node_id, index)
            fields = {"interface_attachments": [{"interface_index": index, "host_end": name}]}
        else:
            name = host_net.tap_name(lab_id, node_id, index)
            fields = {"tap_names": [name]}
        runtime = {
            "lab_id": lab_id, "node_id": node_id, "kind": kind, "started_at": 1.0,
            "pid": os.getpid() if alive else None,
            "pid_create_time": psutil.Process().create_time() if alive else None,
            **fields, **(record or {}),
        }
        (runtime_dir / f"{lab_id}-{node_id}.json").write_text(json.dumps(runtime))
        add_iface(name)
        return name

    yield SimpleNamespace(
        root=tmp_path, runtime_dir=runtime_dir, add_runtime=add_runtime, add_iface=add_iface
    )
    nrs.NodeRuntimeService.reset_registry()
    assert capture._active == []


def lab(lab_id=LAB, nodes=(3,)):
    return {"id": lab_id, "nodes": {str(n): {"id": n} for n in nodes}}


def refused(call):
    with pytest.raises(capture.CaptureError) as error:
        call()
    return error.value.reason


def wire(host, monkeypatch, name, **behaviour):
    tools = fakes.install_tools(host.root, name, IFINDEX, **behaviour)
    monkeypatch.setenv("NOVA_VE_SUDO_BIN", str(fakes.install_sudo(host.root, tools)))


# -- ownership ---------------------------------------------------------------


@pytest.mark.parametrize("kind", ["qemu", "iol", "docker", "dynamips"])
def test_resolves_the_owned_interface_for_each_runtime(host, monkeypatch, kind):
    monkeypatch.setattr(nrs.NodeRuntimeService, "_is_runtime_alive", lambda self, r: True)
    name = host.add_runtime(kind=kind)
    target = capture.resolve_capture_target(lab(), 3, 1)
    assert (target.interface, target.ifindex) == (name, IFINDEX)
    assert name.endswith("h") is (kind == "docker")


@pytest.mark.parametrize(
    "node_id, index",
    [(0, 1), (1000, 1), ("3", 1), (True, 1), (3, -1), (3, 100), (3, "1"), (3, None), (3, 1.0)],
)
def test_authorization_inputs_are_strict(host, node_id, index):
    host.add_runtime()
    assert refused(lambda: capture.resolve_capture_target(lab(), node_id, index)) == "invalid_request"


@pytest.mark.parametrize("lab_data", [{}, {"id": "../x"}, {"id": "a/b"}, {"id": 5}, None])
def test_unusable_lab_data_is_refused(host, lab_data):
    assert refused(lambda: capture.resolve_capture_target(lab_data, 3, 1)) == "invalid_request"


def test_node_outside_the_lab_is_refused_even_when_running(host):
    host.add_runtime()
    assert refused(lambda: capture.resolve_capture_target(lab(nodes=(4,)), 3, 1)) == "node_not_found"


def test_another_labs_runtime_is_not_reachable(host):
    host.add_runtime(lab_id="lab-b")
    assert refused(lambda: capture.resolve_capture_target(lab(), 3, 1)) == "node_not_running"


def test_stopped_node_with_leftover_interface_is_refused(host):
    host.add_runtime(alive=False)
    assert refused(lambda: capture.resolve_capture_target(lab(), 3, 1)) == "node_not_running"


def test_reused_pid_is_not_a_running_node(host):
    host.add_runtime(record={"pid_create_time": 5.0})
    assert refused(lambda: capture.resolve_capture_target(lab(), 3, 1)) == "node_not_running"


def test_interface_the_runtime_does_not_hold_is_refused(host):
    host.add_runtime(index=1)
    host.add_iface(host_net.tap_name(LAB, 3, 2))  # present on the host, unrecorded
    assert refused(lambda: capture.resolve_capture_target(lab(), 3, 2)) == "interface_not_found"


@pytest.mark.parametrize(
    "kind, record",
    [
        ("qemu", {"tap_names": ["eth0"]}),
        ("qemu", {"interface_attachments": [{"interface_index": 1, "tap_name": "eth0"}]}),
        ("docker", {"interface_attachments": [{"interface_index": 1, "host_end": "eth0"}]}),
        ("docker", {"interface_attachments": []}),
    ],
)
def test_tampered_or_detached_records_never_select_another_interface(host, monkeypatch, kind, record):
    monkeypatch.setattr(nrs.NodeRuntimeService, "_is_runtime_alive", lambda self, r: True)
    host.add_runtime(kind=kind, record=record)
    host.add_iface("eth0")
    assert refused(lambda: capture.resolve_capture_target(lab(), 3, 1)) == "interface_not_found"


def test_unknown_runtime_kind_is_unsupported(host):
    host.add_runtime(kind="vpcs")
    assert refused(lambda: capture.resolve_capture_target(lab(), 3, 1)) == "capture_unsupported"


def test_missing_host_interface_is_refused(host):
    name = host.add_runtime()
    (capture._SYSFS_NET / name / "ifindex").unlink()
    assert refused(lambda: capture.resolve_capture_target(lab(), 3, 1)) == "interface_not_found"


@pytest.mark.parametrize("other_alive", [True, False])
def test_name_claimed_by_another_node(host, other_alive):
    name = host.add_runtime()
    host.add_runtime(lab_id="lab-b", node_id=9, record={"tap_names": [name]}, alive=other_alive)
    call = lambda: capture.resolve_capture_target(lab(), 3, 1)  # noqa: E731
    if other_alive:
        assert refused(call) == "ownership_conflict"
    else:
        assert call().interface == name


# -- bounds and capability ---------------------------------------------------


def test_default_limits():
    assert capture.normalize_limits() == {
        "duration_s": 10, "max_bytes": 8 * 1024 * 1024, "max_packets": 10_000, "snaplen": 65535,
    }


@pytest.mark.parametrize(
    "setting",
    [
        {"duration_s": 0}, {"duration_s": 61}, {"duration_s": "5"}, {"duration_s": 5.0},
        {"max_bytes": 100}, {"max_bytes": 10**9}, {"max_packets": 0}, {"max_packets": True},
        {"snaplen": 70000}, {"filter": "host 1.1.1.1"},
    ],
)
def test_out_of_range_settings_are_refused(setting):
    assert refused(lambda: capture.normalize_limits(**setting)) == "invalid_request"


def test_helper_limits_match_service_limits():
    import importlib.util

    spec = importlib.util.spec_from_file_location("capture_helper_limits", fakes.HELPER_PATH)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    for service_name, helper_name in (
        ("duration_s", "seconds"), ("max_bytes", "max_bytes"),
        ("max_packets", "max_packets"), ("snaplen", "snaplen"),
    ):
        assert capture.CAPTURE_LIMITS[service_name][1:] == helper.LIMITS[helper_name]


def test_capability_available(host, monkeypatch):
    wire(host, monkeypatch, "unused")
    answer = capture.capture_capability(refresh=True)
    assert answer["available"] is True and answer["reason"] is None
    assert answer["limits"]["duration_s"] == {"default": 10, "min": 1, "max": 60}


def test_capability_without_tcpdump(host, monkeypatch):
    wire(host, monkeypatch, "unused")
    (host.root / "tcpdump").unlink()
    answer = capture.capture_capability(refresh=True)
    assert (answer["available"], answer["reason"]) == (False, "tcpdump_unavailable")


@pytest.mark.parametrize("sudo", ["absent", "denied"])
def test_capability_without_helper_permission(host, monkeypatch, sudo):
    path = host.root / "sudo-denied"
    if sudo == "denied":
        fakes.script(path, "import sys\nsys.exit('sudo: a password is required')\n")
    monkeypatch.setenv("NOVA_VE_SUDO_BIN", str(path))
    assert capture.capture_capability(refresh=True)["reason"] == "helper_unavailable"


def test_sandbox_mode_is_unavailable(host, monkeypatch):
    monkeypatch.setenv("NOVA_VE_SANDBOX_MODE", "1")
    assert capture.capture_capability()["reason"] == "sandbox"
    assert refused(lambda: asyncio.run(capture.capture_interface(lab(), 3, 1))) == "capture_unavailable"


# -- end to end --------------------------------------------------------------


@pytest.mark.asyncio
async def test_capture_returns_downloadable_pcap(host, monkeypatch):
    name = host.add_runtime()
    wire(host, monkeypatch, name)
    result = await capture.capture_interface(lab(), 3, 1, max_packets=2, snaplen=128)
    assert result.pcap == fakes.pcap(b"a" * 60, b"b" * 60)
    assert result.metadata()["packets"] == 2
    assert result.stop_reason == "packet_limit"
    assert result.filename.startswith("node3-if1-") and result.filename.endswith(".pcap")
    assert result.headers()["Cache-Control"] == "private, no-store"
    argv = json.loads((host.root / "tcpdump.argv").read_text())
    assert argv[:2] == ["-i", name] and argv[argv.index("-s") + 1] == "128"


@pytest.mark.asyncio
async def test_unavailable_tcpdump_is_a_503(host, monkeypatch):
    wire(host, monkeypatch, host.add_runtime())
    (host.root / "tcpdump").unlink()
    with pytest.raises(capture.CaptureError) as error:
        await capture.capture_interface(lab(), 3, 1)
    assert (error.value.reason, error.value.status) == ("capture_unavailable", 503)
    assert error.value.envelope()["reason"] == "capture_unavailable"


@pytest.mark.asyncio
async def test_tcpdump_failure_does_not_leak_host_detail(host, monkeypatch):
    wire(host, monkeypatch, host.add_runtime(), fail="private host detail")
    with pytest.raises(capture.CaptureError) as error:
        await capture.capture_interface(lab(), 3, 1)
    assert error.value.reason == "capture_failed"
    assert "private" not in error.value.message


@pytest.mark.asyncio
async def test_stale_ifindex_is_refused_by_the_helper(host, monkeypatch):
    name = host.add_runtime()
    wire(host, monkeypatch, name)
    (host.root / "ip.json").write_text(json.dumps(fakes.link(name, IFINDEX + 1)))
    with pytest.raises(capture.CaptureError) as error:
        await capture.capture_interface(lab(), 3, 1)
    assert error.value.reason == "interface_changed"
    assert not (host.root / "tcpdump.argv").exists()


@pytest.mark.asyncio
async def test_node_restart_during_capture_discards_the_result(host, monkeypatch):
    wire(host, monkeypatch, host.add_runtime(), hang=True)
    task = asyncio.create_task(capture.capture_interface(lab(), 3, 1, duration_s=2))
    await _wait_for(host.root / "tcpdump.pid")
    nrs.NodeRuntimeService.reset_registry()
    host.add_runtime(record={"started_at": 2.0})
    with pytest.raises(capture.CaptureError) as error:
        await task
    assert error.value.reason == "interface_changed"


async def _wait_for(path):
    for _ in range(250):
        if path.exists() and path.read_text():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"{path} never appeared")


@pytest.mark.asyncio
async def test_cancel_stops_tcpdump_and_frees_the_slot(host, monkeypatch):
    wire(host, monkeypatch, host.add_runtime(), hang=True)
    task = asyncio.create_task(capture.capture_interface(lab(), 3, 1, duration_s=60))
    await _wait_for(host.root / "tcpdump.pid")
    pid = int((host.root / "tcpdump.pid").read_text())
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()  # a second cancellation must not abandon cleanup
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert not psutil.pid_exists(pid)
    assert capture._active == []


@pytest.mark.asyncio
async def test_concurrent_requests_are_bounded(host, monkeypatch):
    for index in (1, 2, 3):
        host.add_runtime(node_id=index, index=0)
    release = asyncio.Event()

    async def fake_helper(target, limits):
        await release.wait()
        return fakes.pcap(), {"stop_reason": "duration", "packets": 0}

    monkeypatch.setattr(capture, "_run_helper", fake_helper)
    data = lab(nodes=(1, 2, 3))
    first = asyncio.create_task(capture.capture_interface(data, 1, 0))
    while not any(slot.interface for slot in capture._active):
        await asyncio.sleep(0.01)
    with pytest.raises(capture.CaptureError) as same:
        await capture.capture_interface(data, 1, 0)
    second = asyncio.create_task(capture.capture_interface(data, 2, 0))
    while len(capture._active) < 2:
        await asyncio.sleep(0.01)
    with pytest.raises(capture.CaptureError) as third:
        await capture.capture_interface(data, 3, 0)
    assert same.value.reason == third.value.reason == "capture_busy"
    assert third.value.status == 429
    release.set()
    await asyncio.gather(first, second)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stdout, stderr",
    [
        (b"x" * 5000, b'{"stop_reason": "duration", "packets": 1}'),
        (b"not pcap", b'{"stop_reason": "duration", "packets": 1}'),
        (fakes.pcap(), b"noise"),
    ],
)
async def test_invalid_helper_output_is_refused(host, monkeypatch, stdout, stderr):
    host.add_runtime()
    sudo = fakes.script(
        host.root / "bad-sudo",
        f"import sys\nsys.stdout.buffer.write({stdout!r})\nsys.stderr.buffer.write({stderr!r})\n",
    )
    monkeypatch.setenv("NOVA_VE_SUDO_BIN", str(sudo))
    with pytest.raises(capture.CaptureError) as error:
        await capture.capture_interface(lab(), 3, 1, max_bytes=4096)
    assert error.value.reason == "capture_failed"


@pytest.mark.asyncio
async def test_hung_helper_is_stopped(host, monkeypatch):
    host.add_runtime()
    sudo = fakes.script(host.root / "hung-sudo", "import sys\nsys.stdin.read()\n")
    monkeypatch.setenv("NOVA_VE_SUDO_BIN", str(sudo))
    monkeypatch.setattr(capture, "_HELPER_GRACE_S", 0.2)
    with pytest.raises(capture.CaptureError) as error:
        await capture.capture_interface(lab(), 3, 1, duration_s=1)
    assert error.value.reason == "capture_failed"


@pytest.mark.asyncio
async def test_cancel_during_timeout_cleanup_stays_a_cancellation(host, monkeypatch):
    host.add_runtime()
    sudo = fakes.script(
        host.root / "slow-sudo",
        "import sys, time\nfrom pathlib import Path\nsys.stdin.read()\n"
        "(Path(__file__).parent / 'stopping').write_text('1')\ntime.sleep(1)\n",
    )
    monkeypatch.setenv("NOVA_VE_SUDO_BIN", str(sudo))
    monkeypatch.setattr(capture, "_HELPER_GRACE_S", 0.2)
    task = asyncio.create_task(capture.capture_interface(lab(), 3, 1, duration_s=1))
    await _wait_for(host.root / "stopping")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
