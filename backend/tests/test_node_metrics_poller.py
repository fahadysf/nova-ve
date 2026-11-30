# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""#468/#477: background per-node usage sampling.

The Running Nodes view used to sample psutil per request, which always
reported 0% CPU (a fresh ``Process.cpu_percent(interval=0.0)`` call is a
baseline with nothing to diff against). These tests pin the replacement:
one persistent ``Process`` per pid sampled by ``poll_node_metrics_once``,
the last-polled cache served by ``_runtime_metrics``, a poll loop that
samples in a worker thread instead of on the event loop, and the #477
disk scan: whole-node bytes (work dir + recordings + snippet runs) on
their own slower cadence, plus the per-lab sums the labs listing serves.
"""

import asyncio
import inspect
import json
import threading
import time
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

import app.services.node_runtime_service as nrs
from app.services import node_metrics_poller
from app.services.node_metrics_poller import run_node_metrics_polling
from app.services.node_runtime_service import NodeRuntimeService


@pytest.fixture(autouse=True)
def reset_metrics_state():
    NodeRuntimeService.reset_registry()
    NodeRuntimeService.reset_metrics_cache()
    yield
    NodeRuntimeService.reset_registry()
    NodeRuntimeService.reset_metrics_cache()


@pytest.fixture()
def runtime_settings(tmp_path, monkeypatch):
    labs_dir = tmp_path / "labs"
    tmp_dir = tmp_path / "tmp"
    labs_dir.mkdir()
    tmp_dir.mkdir()
    settings = SimpleNamespace(
        LABS_DIR=labs_dir,
        IMAGES_DIR=tmp_path / "images",
        TMP_DIR=tmp_dir,
        NODE_METRICS_POLL_SECONDS=5.0,
    )
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
    return settings


class FakeProcess:
    """Scripted ``psutil.Process``: the first cpu_percent call baselines at 0."""

    instances: list["FakeProcess"] = []
    cpu_percent_value = 0.0

    def __init__(self, pid):
        self.pid = pid
        self.cpu_calls = 0
        FakeProcess.instances.append(self)

    def cpu_percent(self, interval=None):
        self.cpu_calls += 1
        return 0.0 if self.cpu_calls == 1 else FakeProcess.cpu_percent_value

    def memory_info(self):
        return SimpleNamespace(rss=256 * 1024 * 1024)

    def is_running(self):
        return True

    def status(self):
        return psutil.STATUS_RUNNING

    def create_time(self):
        # Matches the seeded runtime record's pid_create_time.
        return 1.0


@pytest.fixture()
def fake_process(monkeypatch):
    FakeProcess.instances = []
    FakeProcess.cpu_percent_value = 0.0
    monkeypatch.setattr("app.services.node_runtime_service.psutil.Process", FakeProcess)
    return FakeProcess


def _seed_runtime(service, lab_id="lab-metrics", node_id=1, overlay=None):
    runtime = {
        "lab_id": lab_id,
        "node_id": node_id,
        "kind": "qemu",
        "name": "router-1",
        "console": "telnet",
        "console_port": 12345,
        "pid": 4242,
        "pid_create_time": 1.0,
        "work_dir": "/tmp/metrics-node",
        "stdout_log": "/tmp/metrics-node/stdout.log",
        "stderr_log": "/tmp/metrics-node/stderr.log",
        "command": [],
        "started_at": 1.0,
    }
    if overlay is not None:
        runtime["overlay_path"] = str(overlay)
    service._registry[service._key(lab_id, node_id)] = runtime
    return runtime


def test_second_poll_reports_real_delta(runtime_settings, fake_process):
    fake_process.cpu_percent_value = 37.0
    service = NodeRuntimeService()
    _seed_runtime(service)

    assert service.poll_node_metrics_once() == 1
    sample = nrs._METRICS_CACHE[("lab-metrics", 1)]
    assert sample["cpu_usage"] == 0  # first cycle only baselines
    assert sample["ram_usage"] == 256 * 1024 * 1024
    assert sample["polled_at"] > 0

    assert service.poll_node_metrics_once() == 1
    sample = nrs._METRICS_CACHE[("lab-metrics", 1)]
    assert sample["cpu_usage"] == 37
    # The sampler reuses one persistent Process across cycles — that reuse
    # is the whole fix; re-creating it would re-baseline to 0 every time.
    # (Liveness checks build throwaway instances; only the sampler's object
    # persists in _METRICS_PROCESSES.)
    persisted = nrs._METRICS_PROCESSES[4242]
    assert persisted.cpu_calls == 2
    assert len([p for p in FakeProcess.instances if p is persisted]) == 1


def test_runtime_metrics_serves_cached_sample(runtime_settings, fake_process):
    service = NodeRuntimeService()
    work_dir = runtime_settings.TMP_DIR / "lab-metrics" / "1"
    work_dir.mkdir(parents=True)
    (work_dir / "virtioa.qcow2").write_bytes(b"x" * (2 * 1024 * 1024))
    (work_dir / "stdout.log").write_text("boot ok")
    _seed_runtime(service)
    fake_process.cpu_percent_value = 41.0
    service.poll_node_metrics_once()
    service.poll_node_metrics_once()

    metrics = service._runtime_metrics(service._registry[service._key("lab-metrics", 1)])

    assert metrics["cpu_usage"] == 41
    assert metrics["ram_usage"] == 256 * 1024 * 1024
    # #477: disk is the whole-node footprint in bytes.
    assert metrics["disk_usage"] == 2 * 1024 * 1024 + len("boot ok")


def test_runtime_metrics_falls_back_without_cache(runtime_settings, fake_process):
    service = NodeRuntimeService()
    _seed_runtime(service)

    metrics = service._runtime_metrics(service._registry[service._key("lab-metrics", 1)])

    # No poller sample yet: point-in-time fallback, cpu meaningless at 0
    # until the poller's next cycle, rss still real.
    assert metrics["cpu_usage"] == 0
    assert metrics["ram_usage"] == 256 * 1024 * 1024


def test_stale_sample_is_ignored(runtime_settings, fake_process):
    service = NodeRuntimeService()
    _seed_runtime(service)
    nrs._METRICS_CACHE[("lab-metrics", 1)] = {
        "cpu_usage": 99,
        "ram_usage": 1,
        "disk_usage": "0.0000",
        "polled_at": time.time() - (nrs._METRICS_CACHE_TTL_S + 10),
    }

    metrics = service._runtime_metrics(service._registry[service._key("lab-metrics", 1)])

    assert metrics["cpu_usage"] == 0
    assert metrics["ram_usage"] == 256 * 1024 * 1024


def test_poller_prunes_stopped_nodes(runtime_settings, fake_process):
    service = NodeRuntimeService()
    _seed_runtime(service)
    service.poll_node_metrics_once()
    assert ("lab-metrics", 1) in nrs._METRICS_CACHE
    assert 4242 in nrs._METRICS_PROCESSES

    del service._registry[service._key("lab-metrics", 1)]
    service.poll_node_metrics_once()

    assert not nrs._METRICS_CACHE
    assert not nrs._METRICS_PROCESSES


def test_poller_survives_mid_cycle_exit(runtime_settings, fake_process):
    """A node that dies after baselining must not break the next cycle."""
    service = NodeRuntimeService()
    _seed_runtime(service)
    service.poll_node_metrics_once()
    assert 4242 in nrs._METRICS_PROCESSES

    # The sampled process exits before the next cycle: its baseline object
    # now raises, the way psutil does once the pid is gone.
    def die(interval=None):
        raise psutil.NoSuchProcess(4242)

    nrs._METRICS_PROCESSES[4242].cpu_percent = die

    sampled = service.poll_node_metrics_once()

    assert sampled == 1  # cycle completes, node still counted
    sample = nrs._METRICS_CACHE[("lab-metrics", 1)]
    assert sample["cpu_usage"] == 0
    assert sample["ram_usage"] == 0
    assert 4242 not in nrs._METRICS_PROCESSES  # poisoned baseline dropped


async def test_poll_loop_samples_off_event_loop(monkeypatch):
    main_thread = threading.get_ident()
    seen_threads: list[int] = []
    calls = {"n": 0}

    class StubService:
        def poll_node_metrics_once(self, disk_max_age_s=60.0):
            calls["n"] += 1
            seen_threads.append(threading.get_ident())
            return 1

    monkeypatch.setattr(node_metrics_poller, "NodeRuntimeService", StubService)
    settings = SimpleNamespace(NODE_METRICS_POLL_SECONDS=0.5, NODE_DISK_SCAN_SECONDS=60.0)

    task = asyncio.create_task(run_node_metrics_polling(settings))
    await asyncio.sleep(1.2)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task

    assert calls["n"] >= 2  # cycles repeat on the cadence
    assert seen_threads and all(t != main_thread for t in seen_threads)


def _write_lab(runtime_settings, name="alpha.json", lab_id="lab-metrics"):
    lab_file = runtime_settings.LABS_DIR / name
    lab_file.parent.mkdir(parents=True, exist_ok=True)
    lab_file.write_text(json.dumps({"id": lab_id, "nodes": {}}))
    return lab_file


def test_disk_scan_covers_work_dir_recordings_and_snippets(runtime_settings, fake_process):
    """#477: a node's disk total is its whole footprint in bytes."""
    service = NodeRuntimeService()
    _seed_runtime(service)
    lab_file = _write_lab(runtime_settings)

    # Work dir: overlay + qemu logs.
    work_dir = runtime_settings.TMP_DIR / "lab-metrics" / "1"
    work_dir.mkdir(parents=True)
    (work_dir / "virtioa.qcow2").write_bytes(b"d" * (3 * 1024 * 1024))
    (work_dir / "stdout.log").write_text("boot")

    # Recording sidecar for THIS node (.recordings/<lab file>/<lab id>/<node id>).
    recordings = runtime_settings.LABS_DIR / ".recordings" / lab_file.name / "lab-metrics" / "1"
    recordings.mkdir(parents=True)
    (recordings / "session.cast").write_bytes(b"c" * 4096)

    # Snippet runs: one for node 1 (counted), one for node 2 (not counted).
    snippets = runtime_settings.LABS_DIR / ".recordings" / lab_file.name / "lab-metrics" / "snippets"
    run_one = snippets / ("a" * 32)
    run_one.mkdir(parents=True)
    (run_one / "run.meta").write_text(json.dumps({"schema": 1, "node_id": 1}))
    (run_one / "output.log").write_bytes(b"r" * 512)
    run_two = snippets / ("b" * 32)
    run_two.mkdir(parents=True)
    (run_two / "run.meta").write_text(json.dumps({"schema": 1, "node_id": 2}))
    (run_two / "output.log").write_bytes(b"z" * 8192)

    assert service.poll_node_metrics_once() == 1

    sample = nrs._METRICS_CACHE[("lab-metrics", 1)]
    expected = (
        (3 * 1024 * 1024)  # overlay
        + len("boot")  # qemu log
        + 4096  # node recording
        + (run_one / "run.meta").stat().st_size  # snippet run for node 1
        + 512
    )
    assert sample["disk_usage"] == expected
    assert sample["polled_disk_at"] > 0


def test_disk_rescan_respects_the_slow_cadence(runtime_settings, fake_process):
    service = NodeRuntimeService()
    _seed_runtime(service)
    work_dir = runtime_settings.TMP_DIR / "lab-metrics" / "1"
    work_dir.mkdir(parents=True)
    (work_dir / "virtioa.qcow2").write_bytes(b"d" * 1024)

    service.poll_node_metrics_once(disk_max_age_s=3600.0)
    first = nrs._METRICS_CACHE[("lab-metrics", 1)]
    assert first["disk_usage"] == 1024

    # Inside the rescan window the last total stands even though the file
    # grew; past the window the new size appears.
    (work_dir / "virtioa.qcow2").write_bytes(b"d" * 4096)
    service.poll_node_metrics_once(disk_max_age_s=3600.0)
    assert nrs._METRICS_CACHE[("lab-metrics", 1)]["disk_usage"] == 1024

    service.poll_node_metrics_once(disk_max_age_s=0.0)
    assert nrs._METRICS_CACHE[("lab-metrics", 1)]["disk_usage"] == 4096


def test_resources_by_lab_sums_over_running_nodes(runtime_settings, fake_process):
    service = NodeRuntimeService()
    _seed_runtime(service, lab_id="lab-a", node_id=1)
    _seed_runtime(service, lab_id="lab-a", node_id=2)
    _seed_runtime(service, lab_id="lab-b", node_id=1)
    fake_process.cpu_percent_value = 30.0
    service.poll_node_metrics_once()
    service.poll_node_metrics_once()

    totals = service.resources_by_lab()

    assert totals["lab-a"] == {"cpu_usage": 60, "ram_usage": 2 * 256 * 1024 * 1024, "disk_usage": 0}
    assert totals["lab-b"]["cpu_usage"] == 30


def _mark_coroutine_tests(namespace):
    for name, obj in list(namespace.items()):
        if inspect.isclass(obj) and name.startswith("Test"):
            for attr, member in list(vars(obj).items()):
                if inspect.iscoroutinefunction(member):
                    setattr(obj, attr, pytest.mark.asyncio(member))
        elif name.startswith("test_") and inspect.iscoroutinefunction(obj):
            namespace[name] = pytest.mark.asyncio(obj)


_mark_coroutine_tests(globals())
