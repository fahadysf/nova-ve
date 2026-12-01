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


def _allocated(path: Path) -> int:
    info = path.lstat()
    return info.st_blocks * 512


def test_runtime_metrics_serves_cached_sample(runtime_settings, fake_process):
    service = NodeRuntimeService()
    work_dir = runtime_settings.TMP_DIR / "lab-metrics" / "1"
    work_dir.mkdir(parents=True)
    overlay = work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"x" * (2 * 1024 * 1024))
    log = work_dir / "stdout.log"
    log.write_text("boot ok")
    _seed_runtime(service)
    fake_process.cpu_percent_value = 41.0
    service.poll_node_metrics_once()
    service.poll_node_metrics_once()

    metrics = service._runtime_metrics(service._registry[service._key("lab-metrics", 1)])

    assert metrics["cpu_usage"] == 41
    assert metrics["ram_usage"] == 256 * 1024 * 1024
    # #477, #521: disk is the whole-node footprint in allocated bytes.
    assert metrics["disk_usage"] == _allocated(overlay) + _allocated(log)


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
    """#477, #521: a node's disk total is its whole footprint in allocated bytes."""
    service = NodeRuntimeService()
    _seed_runtime(service)
    lab_file = _write_lab(runtime_settings)

    # Work dir: overlay + qemu logs.
    work_dir = runtime_settings.TMP_DIR / "lab-metrics" / "1"
    work_dir.mkdir(parents=True)
    overlay = work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"d" * (3 * 1024 * 1024))
    log = work_dir / "stdout.log"
    log.write_text("boot")

    # Recording sidecar for THIS node (.recordings/<lab file>/<lab id>/<node id>).
    recordings = runtime_settings.LABS_DIR / ".recordings" / lab_file.name / "lab-metrics" / "1"
    recordings.mkdir(parents=True)
    cast = recordings / "session.cast"
    cast.write_bytes(b"c" * 4096)

    # Snippet runs: one for node 1 (counted), one for node 2 (not counted).
    snippets = runtime_settings.LABS_DIR / ".recordings" / lab_file.name / "lab-metrics" / "snippets"
    run_one = snippets / ("a" * 32)
    run_one.mkdir(parents=True)
    run_meta = run_one / "run.meta"
    run_meta.write_text(json.dumps({"schema": 1, "node_id": 1}))
    run_out = run_one / "output.log"
    run_out.write_bytes(b"r" * 512)
    run_two = snippets / ("b" * 32)
    run_two.mkdir(parents=True)
    (run_two / "run.meta").write_text(json.dumps({"schema": 1, "node_id": 2}))
    (run_two / "output.log").write_bytes(b"z" * 8192)

    assert service.poll_node_metrics_once() == 1

    sample = nrs._METRICS_CACHE[("lab-metrics", 1)]
    expected = (
        _allocated(overlay)
        + _allocated(log)
        + _allocated(cast)
        + _allocated(run_meta)
        + _allocated(run_out)
    )
    assert sample["disk_usage"] == expected
    assert sample["polled_disk_at"] > 0


def test_disk_rescan_respects_the_slow_cadence(runtime_settings, fake_process):
    service = NodeRuntimeService()
    _seed_runtime(service)
    work_dir = runtime_settings.TMP_DIR / "lab-metrics" / "1"
    work_dir.mkdir(parents=True)
    overlay = work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"d" * 1024)
    first_expected = _allocated(overlay)

    service.poll_node_metrics_once(disk_max_age_s=3600.0)
    first = nrs._METRICS_CACHE[("lab-metrics", 1)]
    assert first["disk_usage"] == first_expected

    # Inside the rescan window the last total stands even though the file
    # grew; past the window the new size appears.
    overlay.write_bytes(b"d" * (64 * 1024))
    grown_expected = _allocated(overlay)
    assert grown_expected > first_expected
    service.poll_node_metrics_once(disk_max_age_s=3600.0)
    assert nrs._METRICS_CACHE[("lab-metrics", 1)]["disk_usage"] == first_expected

    service.poll_node_metrics_once(disk_max_age_s=0.0)
    assert nrs._METRICS_CACHE[("lab-metrics", 1)]["disk_usage"] == grown_expected


def test_disk_scan_measures_sparse_files_by_allocated_blocks(runtime_settings, fake_process):
    """#521: sparse disks report actual allocated bytes, not virtual size."""
    service = NodeRuntimeService()
    _seed_runtime(service)
    work_dir = runtime_settings.TMP_DIR / "lab-metrics" / "1"
    work_dir.mkdir(parents=True)
    sparse = work_dir / "virtioa.qcow2"
    with sparse.open("wb") as fh:
        fh.write(b"header")
        fh.truncate(64 * 1024 * 1024)
    (work_dir / "hardlink.qcow2").hardlink_to(sparse)

    service.poll_node_metrics_once()
    sample = nrs._METRICS_CACHE[("lab-metrics", 1)]
    assert sample["disk_usage"] == _allocated(sparse)
    assert sample["disk_usage"] < sparse.stat().st_size


def test_disk_scan_tracks_docker_writable_layer_and_children(runtime_settings, monkeypatch):
    """#521: Docker nodes count container SizeRw and include child CPU/RAM."""
    service = NodeRuntimeService()
    runtime = {
        "lab_id": "lab-docker",
        "node_id": 3,
        "kind": "docker",
        "name": "frr-1",
        "console": "telnet",
        "console_port": 12346,
        "container_name": "nova-ve-lab-docker-3",
        "pid": 5001,
        "pid_create_time": 1.0,
        "work_dir": str(runtime_settings.TMP_DIR / "lab-docker" / "3"),
        "started_at": 1.0,
    }
    service._registry[service._key("lab-docker", 3)] = runtime
    monkeypatch.setattr(service, "_runtime_record", lambda lab_id, node_id: runtime)
    monkeypatch.setattr(service, "_docker_container_disk_bytes", lambda name: 12_582_912 if name == "nova-ve-lab-docker-3" else 0)

    class _Proc:
        def __init__(self, pid):
            self.pid = pid
            self.calls = 0

        def cpu_percent(self, interval=None):
            self.calls += 1
            if self.calls == 1:
                return 0.0
            return 10.0 if self.pid == 5001 else 25.0

        def memory_info(self):
            return SimpleNamespace(rss=50 * 1024 * 1024 if self.pid == 5001 else 150 * 1024 * 1024)

        def children(self, recursive=True):
            return [_Proc(5002)] if self.pid == 5001 else []

    monkeypatch.setattr("app.services.node_runtime_service.psutil.Process", _Proc)

    service.poll_node_metrics_once()
    service.poll_node_metrics_once()

    sample = nrs._METRICS_CACHE[("lab-docker", 3)]
    assert sample["cpu_usage"] == 35
    assert sample["ram_usage"] == 200 * 1024 * 1024
    assert sample["disk_usage"] == 12_582_912
    assert service.docker_disk_bytes_by_lab("lab-docker") == 12_582_912


def test_disk_scan_tracks_dynamips_vm_artifacts(runtime_settings, tmp_path, monkeypatch):
    """#521: Dynamips nodes count VM files under _DYNAMIPS_VM_ROOT (running & stopped)."""
    dyn_root = tmp_path / "dynamips"
    dyn_root.mkdir()
    monkeypatch.setattr("app.services.runtime.dynamips._DYNAMIPS_VM_ROOT", dyn_root)

    vm_dir = dyn_root / "nv_lab-dyn_n1"
    vm_dir.mkdir()
    meta = vm_dir / "dynamips.json"
    meta.write_text('{"vm_name": "nv_lab-dyn_n1"}')
    nvram = dyn_root / "c3725_nv_lab-dyn_n1_nvram"
    nvram.write_bytes(b"n" * (64 * 1024))
    disk0 = dyn_root / "c3725_nv_lab-dyn_n1_disk0"
    with disk0.open("wb") as fh:
        fh.write(b"flash")
        fh.truncate(16 * 1024 * 1024)
    # Unrelated node's artifact must not be counted.
    (dyn_root / "c3725_nv_lab-dyn_n2_nvram").write_bytes(b"x" * (64 * 1024))

    service = NodeRuntimeService()
    runtime = {
        "lab_id": "lab-dyn",
        "node_id": 1,
        "kind": "dynamips",
        "work_dir": str(vm_dir),
        "vm_name": "nv_lab-dyn_n1",
        "started_at": 1.0,
    }
    service._registry[service._key("lab-dyn", 1)] = runtime
    monkeypatch.setattr(service, "_runtime_record", lambda lab_id, node_id: runtime)

    service.poll_node_metrics_once()
    expected = _allocated(meta) + _allocated(nvram) + _allocated(disk0)
    assert nrs._METRICS_CACHE[("lab-dyn", 1)]["disk_usage"] == expected

    # Stopped node enrichment also reports the Dynamips footprint.
    monkeypatch.setattr(service, "_runtime_record", lambda lab_id, node_id: None)
    enriched = service.enrich_node("lab-dyn", 1, {"id": 1, "name": "R1", "type": "dynamips"})
    assert enriched["disk_usage"] == expected


def test_disk_scan_tracks_iol_snapshot_and_work_subdir(runtime_settings, fake_process):
    """#521: IOL fallback metrics count the whole node work_dir, not only .iol-work-*."""
    service = NodeRuntimeService()
    work_dir = runtime_settings.TMP_DIR / "lab-iol" / "1"
    sub_dir = work_dir / ".iol-work-abc"
    sub_dir.mkdir(parents=True)
    snap = work_dir / ".iol-snapshot.bin"
    snap.write_bytes(b"s" * (128 * 1024))
    nvram = sub_dir / "nvram_00001"
    nvram.write_bytes(b"n" * (64 * 1024))
    runtime = {
        "lab_id": "lab-iol",
        "node_id": 1,
        "kind": "iol",
        "pid": 4242,
        "pid_create_time": 1.0,
        "work_dir": str(sub_dir),
        "started_at": 1.0,
    }

    metrics = service._runtime_metrics(runtime)
    assert metrics["disk_usage"] == _allocated(snap) + _allocated(nvram)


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
