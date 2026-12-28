# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Dynamips NVRAM snapshots and Saved-mode materialization (#695)."""

from __future__ import annotations

import io
import json
import os
import shutil
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import labs
from app.services import audit_service
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.runtime import dynamips
from app.services.runtime.dynamips import DynamipsError, DynamipsLauncher
from app.services.runtime.dynamips_snapshot import (
    SNAPSHOT_NAME,
    SOURCE_NAME,
    DynamipsSnapshotError,
    DynamipsSnapshotStore,
    DynamipsSource,
)
from app.services.runtime.nvram_recovery import NvramRecoveryStore


class _FakeHypervisorClient:
    """Speaks just enough of the hypervisor protocol to emulate NVRAM files."""

    def __init__(self, vm_root: Path) -> None:
        self.vm_root = vm_root
        self.working_dir = vm_root
        self.commands: list[str] = []
        self.vms: dict[str, tuple[str, str]] = {}
        self.fail_on: str | None = None
        self.next_rom_payload = b"default-nvram-state"

    def close(self) -> None:
        pass

    def request(self, command: str):
        self.commands.append(command)
        if self.fail_on and self.fail_on in command:
            raise DynamipsError(f"hypervisor refused command {command!r}: 209 test")
        parts = command.split()
        if command.startswith("hypervisor working_dir "):
            self.working_dir = Path(parts[2])
        elif command.startswith("vm create "):
            _, _, vm_name, vm_id, platform = parts
            self.vms[vm_name] = (platform, str(vm_id))
        elif command.startswith("vm start "):
            vm_name = parts[2]
            platform, vm_id = self.vms[vm_name]
            rom = self.working_dir / f"{platform}_{vm_name}_rom"
            if not rom.exists():
                rom.write_bytes(self.next_rom_payload)
        elif command == "vm list":
            return SimpleNamespace(
                ok=True,
                lines=[f"{name} ({plat})" for name, (plat, _) in self.vms.items()] + ["OK"],
            )
        elif command.startswith("vm get_status "):
            return SimpleNamespace(ok=True, lines=["2"])
        elif command.startswith("vm delete "):
            self.vms.pop(parts[2], None)
        elif command.startswith("vm clean_delete "):
            vm_name = parts[2]
            platform, _ = self.vms.pop(vm_name, ("c3725", "1"))
            for entry in self.working_dir.glob(f"{platform}_{vm_name}_*"):
                entry.unlink()
        return SimpleNamespace(ok=True, lines=["OK"])


@pytest.fixture
def saved_dyn_runtime(monkeypatch, tmp_path):
    labs_dir = tmp_path / "labs"
    images_dir = tmp_path / "images"
    runtime_dir = tmp_path / "runtime"
    vm_root = tmp_path / "dyn-vms"
    for directory in (labs_dir, images_dir, runtime_dir, vm_root):
        directory.mkdir(parents=True)
    dyn_templates = tmp_path / "templates" / "dynamips"
    dyn_templates.mkdir(parents=True)
    (dyn_templates / "c3725.yml").write_text(
        "type: dynamips\nname: C3725\nplatform: c3725\nidlepc: '0x60c09320'\n"
        "config:\n  save: native-nvram\n  snapshot: nvram\n"
    )
    image = images_dir / "c3725-fixture.image"
    image.write_bytes(b"fake-ios")
    settings = SimpleNamespace(
        LABS_DIR=labs_dir,
        IMAGES_DIR=images_dir,
        TMP_DIR=runtime_dir,
        TEMPLATES_DIR=tmp_path / "templates",
        USER_TEMPLATES_DIR=None,
        DOCKER_HOST="unix:///unused",
    )
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.html5_service.get_settings", lambda: settings)
    monkeypatch.setattr(dynamips, "_DYNAMIPS_VM_ROOT", vm_root)

    from app.services.template_service import invalidate_template_cache

    invalidate_template_cache()
    lab_id = "lab-saved-dyn"
    lab_data = {
        "schema": 2,
        "id": lab_id,
        "meta": {"name": "saved-dyn"},
        "nodes": {
            "7": {
                "id": 7,
                "name": "r1",
                "type": "dynamips",
                "template": "c3725",
                "image": str(image),
                "console": "telnet",
                "ram": 256,
                "ethernet": 2,
                "interfaces": [],
                "extras": {"platform": "c3725", "idlepc": "0x60c09320"},
            }
        },
        "networks": {},
        "links": [],
    }
    work_dir = runtime_dir / lab_id / "7"
    work_dir.mkdir(parents=True)
    client = _FakeHypervisorClient(vm_root)
    launcher = DynamipsLauncher()
    launcher._hypervisor_proc = SimpleNamespace(pid=4242, poll=lambda: None)
    launcher._hypervisor_port = 17200
    launcher._client = client
    monkeypatch.setattr(launcher, "_client_locked", lambda: client)
    monkeypatch.setattr(launcher, "_vm_status", lambda runtime: "2" if client.vms else "0")
    monkeypatch.setattr(DynamipsLauncher, "instance", classmethod(lambda cls: launcher))
    monkeypatch.setattr("app.services.node_runtime_service.host_net.console_proxy_start", lambda **kwargs: 9999)
    monkeypatch.setattr("app.services.node_runtime_service.host_net.console_proxy_stop", lambda pid: None)
    monkeypatch.setattr("app.services.node_runtime_service.host_net.tap_name", lambda lab, nid, idx: f"tap{idx}")
    monkeypatch.setattr("app.services.node_runtime_service.host_net.tap_exists", lambda tap: True)
    monkeypatch.setattr("app.services.node_runtime_service.host_net.link_master_any", lambda *a, **k: None)
    monkeypatch.setattr("app.services.node_runtime_service.host_net.link_up", lambda tap: None)
    monkeypatch.setattr("app.services.node_runtime_service.host_net.try_link_del", lambda tap: None)
    monkeypatch.setattr("app.services.node_runtime_service.host_net.sandbox_mode", lambda: False)

    NodeRuntimeService.reset_registry()
    service = NodeRuntimeService()
    yield SimpleNamespace(
        lab_data=lab_data,
        service=service,
        launcher=launcher,
        client=client,
        work_dir=work_dir,
        vm_root=vm_root,
        rom_path=vm_root / "c3725_nv_lab-saved-dyn_n7_rom",
        settings=settings,
        lab_file=labs_dir / "sample.json",
    )
    NodeRuntimeService.reset_registry()


def _download_archive(fx) -> bytes:
    """The runtime-native archive bytes ``open_config_snapshot`` streams."""
    handle, _ = fx.service.open_config_snapshot(fx.lab_data, 7)
    with handle:
        return handle.read()


def _download_manifest(fx) -> dict:
    with tarfile.open(fileobj=io.BytesIO(_download_archive(fx)), mode="r:") as archive:
        return json.load(archive.extractfile("manifest.json"))


def _download_rom(fx) -> bytes:
    with tarfile.open(fileobj=io.BytesIO(_download_archive(fx)), mode="r:") as archive:
        member = next(m for m in archive.getmembers() if m.name.endswith("_rom"))
        return archive.extractfile(member).read()


def test_dynamips_capture_requires_stopped_node_and_is_idempotent(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    with pytest.raises(NodeRuntimeError, match="must be stopped"):
        fx.service.capture_config_snapshot(fx.lab_data, 7)
    assert not (fx.work_dir / "nvram-recovery").exists()

    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    manifest = _download_manifest(fx)
    assert manifest["platform"] == "c3725"
    assert manifest["vm_name"] == "nv_lab-saved-dyn_n7"
    assert manifest["files"][0]["sha256"]
    assert _download_rom(fx) == b"default-nvram-state"

    # A repeat capture resolves the same source without re-probing the hypervisor
    # and keeps a valid, downloadable active point.
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    assert _download_rom(fx) == b"default-nvram-state"
    assert list(fx.work_dir.glob(".dynamips-snapshot-*.tmp")) == []


def test_dynamips_saved_start_materializes_snapshot_and_keeps_base_clean(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.client.next_rom_payload = b"saved-explicit-state"
    fx.client.working_dir = fx.vm_root
    fx.client.commands.clear()
    fx.service.stop_node(fx.lab_data, 7)
    # Mutate the stopped base ROM to a distinct saved state before capture.
    fx.rom_path.write_bytes(b"saved-explicit-state")
    fx.service.capture_config_snapshot(fx.lab_data, 7)

    fx.lab_data["nodes"]["7"]["extras"]["config"] = "Saved"
    fx.service.start_node(fx.lab_data, 7)
    source = DynamipsSnapshotStore.read_source(fx.work_dir)
    assert source is not None and source.workspace.startswith(".dynamips-saved-")
    saved_dir = fx.work_dir / source.workspace
    saved_rom = saved_dir / "c3725_nv_lab-saved-dyn_n7_rom"
    assert saved_rom.read_bytes() == b"saved-explicit-state"
    assert f"hypervisor working_dir {saved_dir}" in fx.client.commands
    assert os.stat(saved_rom).st_mode & 0o077 == 0

    # Simulate guest write memory during the Saved run: only the private copy changes.
    saved_rom.write_bytes(b"saved-run-mutated")
    fx.service.stop_node(fx.lab_data, 7)
    assert fx.rom_path.read_bytes() == b"saved-explicit-state"
    assert _download_rom(fx) == b"saved-explicit-state"

    # Capturing after a Saved run captures the Saved run's own state.
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    assert _download_rom(fx) == b"saved-run-mutated"

    # A subsequent Saved start supersedes and removes the old workspace.
    fx.service.start_node(fx.lab_data, 7)
    next_source = DynamipsSnapshotStore.read_source(fx.work_dir)
    assert next_source.workspace != source.workspace
    assert not saved_dir.exists()
    fx.service.stop_node(fx.lab_data, 7)


def test_dynamips_clean_start_ignores_snapshot_and_saved_requires_one(saved_dyn_runtime):
    fx = saved_dyn_runtime
    with pytest.raises(NodeRuntimeError, match="Saved mode requires a valid explicitly captured"):
        fx.lab_data["nodes"]["7"]["extras"]["config"] = "Saved"
        fx.service.start_node(fx.lab_data, 7)

    fx.lab_data["nodes"]["7"]["extras"]["config"] = "Unconfigured"
    fx.service.start_node(fx.lab_data, 7)
    fx.rom_path.write_bytes(b"base-config")
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)

    fx.client.next_rom_payload = b"fresh-default-config"
    fx.service.start_node(fx.lab_data, 7)
    source = DynamipsSnapshotStore.read_source(fx.work_dir)
    assert source.workspace == "."
    assert list(fx.work_dir.glob(".dynamips-saved-*")) == []
    assert fx.rom_path.read_bytes() == b"base-config"


def test_dynamips_failed_start_discards_materialized_workspace(saved_dyn_runtime, monkeypatch):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    fx.lab_data["nodes"]["7"]["extras"]["config"] = "Saved"
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.console_proxy_start",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("proxy boom")),
    )
    with pytest.raises(RuntimeError, match="proxy boom"):
        fx.service.start_node(fx.lab_data, 7)
    assert list(fx.work_dir.glob(".dynamips-saved-*")) == []
    assert not fx.client.vms


def test_dynamips_snapshot_store_rejects_tampered_or_unsafe_archives(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    good = _download_archive(fx)
    (fx.work_dir / SNAPSHOT_NAME).write_bytes(good)

    # Tampered member payload fails sha256 validation.
    bad = fx.work_dir / "bad.tar"
    with tarfile.open(fx.work_dir / SNAPSHOT_NAME, "r:") as src, tarfile.open(bad, "w:") as dst:
        for member in src.getmembers():
            payload = src.extractfile(member).read()
            if member.name.endswith("_rom"):
                payload = b"evil"
                member.size = len(payload)
            dst.addfile(member, io.BytesIO(payload))
    bad.chmod(0o600)
    (fx.work_dir / SNAPSHOT_NAME).write_bytes(bad.read_bytes())
    with pytest.raises(DynamipsSnapshotError, match="No valid Dynamips snapshot"):
        DynamipsSnapshotStore.open_snapshot(fx.work_dir)

    # Traversal member names are refused even with a valid-looking manifest.
    with tarfile.open(fx.work_dir / SNAPSHOT_NAME, "w:") as archive:
        manifest = json.dumps({
            "version": 1, "kind": "dynamips-nvram-snapshot", "platform": "c3725",
            "vm_name": "nv_lab-saved-dyn_n7", "files": [],
        }).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(manifest)
        archive.addfile(info, io.BytesIO(manifest))
        evil = tarfile.TarInfo("files/../../escape_rom")
        evil.size = 1
        archive.addfile(evil, io.BytesIO(b"x"))
    (fx.work_dir / SNAPSHOT_NAME).chmod(0o600)
    with pytest.raises(DynamipsSnapshotError):
        DynamipsSnapshotStore.open_snapshot(fx.work_dir)

    # Group-readable archives are refused.
    (fx.work_dir / SNAPSHOT_NAME).write_bytes(good)
    (fx.work_dir / SNAPSHOT_NAME).chmod(0o644)
    with pytest.raises(DynamipsSnapshotError):
        DynamipsSnapshotStore.open_snapshot(fx.work_dir)
    (fx.work_dir / SNAPSHOT_NAME).chmod(0o600)
    assert DynamipsSnapshotStore.open_snapshot(fx.work_dir).read() == good

    # Missing _rom fails capture without clobbering the existing snapshot.
    fx.rom_path.unlink()
    with pytest.raises(NodeRuntimeError, match="native Dynamips NVRAM state is missing"):
        fx.service.capture_config_snapshot(fx.lab_data, 7)
    assert (fx.work_dir / SNAPSHOT_NAME).read_bytes() == good


def test_dynamips_wipe_retains_snapshot_and_purge_deletes_only_backups(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    slot0 = fx.vm_root / "c3725_nv_lab-saved-dyn_n7_slot0"
    slot0.write_bytes(b"flash-contents")

    summary = fx.service.wipe_node(fx.lab_data, 7)
    assert [item["kind"] for item in summary["retained"]] == ["nvram-recovery-point"]
    assert (fx.work_dir / "nvram-recovery").is_dir()
    assert not (fx.work_dir / SOURCE_NAME).exists()
    assert not list(fx.work_dir.glob(".dynamips-saved-*"))

    # #762: wipe removed the old base flash alongside the ROM; a new run
    # writes fresh stopped state that purge_config_backups must leave alone.
    assert not slot0.exists()
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    slot0.write_bytes(b"post-wipe-flash")
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    purged = fx.service.purge_config_backups(fx.lab_data, 7)
    assert {item["kind"] for item in purged["purged"]} == {"nvram-recovery-point"}
    assert not (fx.work_dir / "nvram-recovery").exists()
    assert fx.rom_path.exists() and slot0.read_bytes() == b"post-wipe-flash"


def test_dynamips_config_snapshot_routes_capture_download_and_audit(saved_dyn_runtime, monkeypatch):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.lab_file.write_text(json.dumps(fx.lab_data))

    app = FastAPI()
    app.include_router(labs.router)
    app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    app.dependency_overrides[labs.get_db] = lambda: None
    app.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="admin", role="admin", folder=""
    )
    monkeypatch.setattr(labs.cluster_service, "require_state", AsyncMock())

    async def registered_lab(_service, path):
        return SimpleNamespace(owner="admin", id=fx.lab_data["id"]) if path == "sample.json" else None

    monkeypatch.setattr(labs.LabService, "get_lab_by_filename", registered_lab)
    monkeypatch.setattr(labs.audit_service, "record", AsyncMock())
    client = TestClient(app)
    endpoint = "/api/labs/sample.json/nodes/7/config-snapshot"

    resp = client.post(endpoint)
    assert resp.status_code == 200, resp.text
    assert resp.json()["message"] == "Dynamips snapshot captured."
    assert labs.audit_service.record.await_args.args[0] == "node.dynamips_snapshot"

    download = client.get(endpoint)
    assert download.status_code == 200
    assert download.headers["content-disposition"] == 'attachment; filename="node-7-dynamips-snapshot.tar"'
    assert download.content == _download_archive(fx)

    shutil.rmtree(fx.work_dir / "nvram-recovery")
    missing = client.get(endpoint)
    assert missing.status_code == 400
    assert "No valid Dynamips snapshot" in missing.json()["message"]


def test_dynamips_template_schema_exposes_saved_config_mode():
    from app.services.template_service import _dynamips_extras_schema

    for platform in ("c3725", "c7200"):
        field = next(f for f in _dynamips_extras_schema(platform) if f["key"] == "config")
        assert field["default"] == "Unconfigured"
        assert field["stoppedOnly"] is True
        assert [opt["value"] for opt in field["options"]] == ["Unconfigured", "Saved"]


def test_dynamips_saved_start_restores_hypervisor_working_dir(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    fx.lab_data["nodes"]["7"]["extras"]["config"] = "Saved"
    fx.client.commands.clear()
    fx.service.start_node(fx.lab_data, 7)
    wd_commands = [c for c in fx.client.commands if c.startswith("hypervisor working_dir ")]
    assert len(wd_commands) == 2
    assert wd_commands[0] != f"hypervisor working_dir {fx.vm_root}"
    assert wd_commands[1] == f"hypervisor working_dir {fx.vm_root}"
    fx.service.stop_node(fx.lab_data, 7)


def test_dynamips_capture_without_runtime_record_checks_hypervisor_and_sidecar(saved_dyn_runtime, monkeypatch):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    fx.lab_data["nodes"]["7"]["extras"]["config"] = "Saved"
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    # Simulate a swallowed stop failure with no runtime record: the recorded
    # hypervisor in the source marker still reports the VM running.
    saved_workspace = next(fx.work_dir.glob(".dynamips-saved-*"))
    (saved_workspace / "c3725_nv_lab-saved-dyn_n7_rom").write_bytes(b"orphan-saved-state")
    monkeypatch.setattr(fx.launcher, "vm_running_state", lambda vm, port, pid=None: True)
    with pytest.raises(NodeRuntimeError, match="must be stopped"):
        fx.service.capture_config_snapshot(fx.lab_data, 7)

    # Simulate a crash before the marker was published: launcher sidecar exists, marker removed.
    sidecar_dir = fx.vm_root / "nv_lab-saved-dyn_n7"
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    (sidecar_dir / "dynamips.json").write_text(json.dumps({
        "vm_name": "nv_lab-saved-dyn_n7", "platform": "c3725", "vm_id": 2,
        "workspace": saved_workspace.name, "hypervisor_port": 17200, "hypervisor_pid": 4242,
    }))
    (fx.work_dir / SOURCE_NAME).unlink()
    monkeypatch.setattr(fx.launcher, "vm_running_state", lambda vm, port, pid=None: False)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    assert _download_rom(fx) == b"orphan-saved-state"
    assert DynamipsSnapshotStore.read_source(fx.work_dir).workspace == saved_workspace.name


def test_dynamips_legacy_portless_marker_allows_repeat_capture(saved_dyn_runtime, monkeypatch):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    source = DynamipsSnapshotStore.read_source(fx.work_dir)
    # Publish the legacy portless marker shape over the captured stopped state.
    DynamipsSnapshotStore.publish_source(
        fx.work_dir,
        DynamipsSource(workspace=".", platform=source.platform, vm_name=source.vm_name, vm_id=source.vm_id),
    )
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    source = DynamipsSnapshotStore.read_source(fx.work_dir)
    assert source.hypervisor_port is None
    monkeypatch.setattr(
        fx.launcher, "vm_running_state",
        lambda vm, port, pid=None: (_ for _ in ()).throw(AssertionError("no probe without a recorded port")),
    )
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    assert (fx.work_dir / "nvram-recovery" / "points").is_dir()


def test_dynamips_materialize_refuses_platform_mismatch(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    with pytest.raises(DynamipsSnapshotError, match="captured for platform c3725, not c7200"):
        DynamipsSnapshotStore.materialize(fx.work_dir, platform="c7200", vm_name="nv_lab-saved-dyn_n7")


def test_dynamips_publish_failure_stops_console_proxy(saved_dyn_runtime, monkeypatch):
    fx = saved_dyn_runtime
    fx.lab_data["nodes"]["7"]["extras"]["config"] = "Unconfigured"
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    fx.lab_data["nodes"]["7"]["extras"]["config"] = "Saved"
    stopped_proxies = []
    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.console_proxy_stop",
        lambda pid: stopped_proxies.append(pid),
    )
    monkeypatch.setattr(
        DynamipsSnapshotStore, "publish_source",
        classmethod(lambda cls, *a, **k: (_ for _ in ()).throw(DynamipsSnapshotError("disk full"))),
    )
    with pytest.raises(NodeRuntimeError, match="Failed to record the Dynamips launch source"):
        fx.service.start_node(fx.lab_data, 7)
    assert stopped_proxies == [9999]
    assert not fx.client.vms
    assert list(fx.work_dir.glob(".dynamips-saved-*")) == []


def test_remote_dynamips_snapshot_download_uses_generic_cluster_opener(saved_dyn_runtime, monkeypatch):
    fx = saved_dyn_runtime
    from app.services.cluster.agent_core import AgentCore

    calls = []

    class FakeRegistry:
        def open_config_snapshot(self, lab_data, entry):
            calls.append((lab_data["id"], entry["node_id"]))
            return io.BytesIO(b"remote-tar")

        def open_iol_snapshot(self, lab_data, entry):
            raise AssertionError("Dynamips download must not use the IOL-only opener")

    monkeypatch.setattr(fx.service, "_routed", lambda lab_data, node_id: {"node_id": node_id})
    monkeypatch.setattr(fx.service, "_cluster", lambda: FakeRegistry())
    handle, filename = fx.service.open_config_snapshot(fx.lab_data, 7)
    with handle:
        assert handle.read() == b"remote-tar"
    assert filename == "node-7-dynamips-snapshot.tar"
    assert calls == [("lab-saved-dyn", 7)]

    monkeypatch.setattr(
        NodeRuntimeService, "open_config_snapshot",
        lambda self, lab_data, node_id: (io.BytesIO(b"agent-tar"), "node-7-dynamips-snapshot.tar"),
    )
    agent_handle = AgentCore.open_config_snapshot(None, fx.lab_data, 7)
    with agent_handle:
        assert agent_handle.read() == b"agent-tar"


def test_dynamips_ordinary_start_never_opens_recovery_store(saved_dyn_runtime, monkeypatch):
    fx = saved_dyn_runtime
    instantiations = []
    real_store = NvramRecoveryStore

    class SpyStore(real_store):
        def __init__(self, work_dir):
            instantiations.append(Path(work_dir))
            super().__init__(work_dir)

    monkeypatch.setattr(
        "app.services.runtime.dynamips_snapshot.NvramRecoveryStore", SpyStore
    )

    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)

    assert instantiations == []
    assert DynamipsSnapshotStore.read_source(fx.work_dir).workspace == "."
