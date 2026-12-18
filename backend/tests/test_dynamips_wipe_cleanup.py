# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Dynamips wipe and delete clean up base NVRAM/flash artifacts (#762)."""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import labs
from app.services.lab_service import LabService
from app.services.node_runtime_service import NodeRuntimeError
from app.services.runtime.dynamips import DynamipsError, DynamipsLauncher
from app.services.runtime.dynamips_snapshot import SNAPSHOT_NAME
from tests.test_dynamips_saved_snapshot import (  # noqa: F401
    _FakeHypervisorClient,
    saved_dyn_runtime,
)


VM_NAME = "nv_lab-saved-dyn_n7"
SUFFIXES = ("rom", "rommon_vars", "slot0", "slot1", "ssa", "log.txt", "lock")


class _FakeDb:
    def __init__(self) -> None:
        self.deleted: list = []

    async def delete(self, row):
        self.deleted.append(row)

    async def commit(self):
        pass

    async def refresh(self, row):
        pass


def _seed_base_artifacts(fx, node_id: int = 7) -> Path:
    vm_name = DynamipsLauncher._vm_name(fx.lab_data["id"], node_id)
    fx.service.start_node(fx.lab_data, node_id)
    fx.service.stop_node(fx.lab_data, node_id)
    for suffix in SUFFIXES:
        (fx.vm_root / f"c3725_{vm_name}_{suffix}").write_bytes(f"{suffix}-bytes".encode())
    (fx.vm_root / "c3725_i1_rommon_vars").write_bytes(b"i1-vars")
    vm_dir = fx.vm_root / vm_name
    vm_dir.mkdir(parents=True, exist_ok=True)
    (vm_dir / "dynamips.json").write_text(json.dumps({
        "vm_name": vm_name,
        "platform": "c3725",
        "vm_id": 1,
        "work_dir": str(vm_dir),
    }))
    return vm_dir


def _remaining_node_artifacts(vm_root: Path, vm_name: str = VM_NAME) -> list[str]:
    return sorted(
        entry.name
        for entry in vm_root.iterdir()
        if entry.name == vm_name or f"_{vm_name}_" in entry.name
    )


def test_dynamips_wipe_removes_base_artifacts_and_keeps_snapshot(saved_dyn_runtime):
    fx = saved_dyn_runtime
    vm_dir = _seed_base_artifacts(fx)
    fx.service.capture_config_snapshot(fx.lab_data, 7)

    outside = fx.settings.TMP_DIR / "outside-secret"
    outside.write_bytes(b"do-not-touch")
    ssa = fx.vm_root / f"c3725_{VM_NAME}_ssa"
    ssa.unlink()
    ssa.symlink_to(outside)
    other_rom = fx.vm_root / "c3725_nv_other_n1_rom"
    other_rom.write_bytes(b"other-node")
    other_dir = fx.vm_root / "nv_other_n1"
    other_dir.mkdir()
    (other_dir / "dynamips.json").write_text("{}")

    summary = fx.service.wipe_node(fx.lab_data, 7)

    assert [item["kind"] for item in summary["retained"]] == ["dynamips-snapshot"]
    assert (fx.work_dir / SNAPSHOT_NAME).is_file()
    assert _remaining_node_artifacts(fx.vm_root) == []
    assert not (fx.vm_root / "c3725_i1_rommon_vars").exists()
    assert not vm_dir.exists()
    assert outside.read_bytes() == b"do-not-touch"
    assert not ssa.is_symlink()
    assert other_rom.read_bytes() == b"other-node"
    assert (other_dir / "dynamips.json").is_file()

    fx.client.next_rom_payload = b"fresh-default-after-wipe"
    fx.client.commands.clear()
    fx.service.start_node(fx.lab_data, 7)
    assert fx.rom_path.read_bytes() == b"fresh-default-after-wipe"
    assert f"vm clean_delete {VM_NAME}" not in fx.client.commands


def test_dynamips_ordinary_stop_preserves_base_artifacts_until_wipe(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    slot0 = fx.vm_root / f"c3725_{VM_NAME}_slot0"
    slot0.write_bytes(b"flash-contents")
    fx.client.commands.clear()

    fx.service.stop_node(fx.lab_data, 7)

    assert fx.rom_path.is_file()
    assert slot0.read_bytes() == b"flash-contents"
    assert f"vm clean_delete {VM_NAME}" not in fx.client.commands
    assert list(fx.vm_root.glob(f"c3725_{VM_NAME}_*"))

    fx.service.wipe_node(fx.lab_data, 7, purge=True)
    assert _remaining_node_artifacts(fx.vm_root) == []


def test_dynamips_saved_run_wipe_cleans_saved_workspace_and_base_artifacts(saved_dyn_runtime):
    fx = saved_dyn_runtime
    _seed_base_artifacts(fx)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    fx.lab_data["nodes"]["7"]["extras"]["config"] = "Saved"
    fx.service.start_node(fx.lab_data, 7)
    assert list(fx.work_dir.glob(".dynamips-saved-*"))

    fx.service.wipe_node(fx.lab_data, 7)

    assert list(fx.work_dir.glob(".dynamips-saved-*")) == []
    assert _remaining_node_artifacts(fx.vm_root) == []
    assert (fx.work_dir / SNAPSHOT_NAME).is_file()


@pytest.mark.asyncio
async def test_dynamips_node_delete_removes_base_artifacts_and_snapshot(saved_dyn_runtime, monkeypatch):
    fx = saved_dyn_runtime
    vm_dir = _seed_base_artifacts(fx)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    fx.lab_file.write_text(json.dumps(fx.lab_data))

    app = FastAPI()
    app.include_router(labs.router)
    app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    app.dependency_overrides[labs.get_db] = lambda: None
    app.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="admin", role="admin", folder=""
    )
    monkeypatch.setattr(labs.cluster_service, "require_state", AsyncMock())

    @asynccontextmanager
    async def exclusive(*_args, **_kwargs):
        yield

    monkeypatch.setattr(labs.cluster_service, "exclusive", exclusive)
    monkeypatch.setattr(labs, "ws_hub", SimpleNamespace(publish=AsyncMock()))

    async def registered_lab(_service, path):
        return SimpleNamespace(owner="admin", id=fx.lab_data["id"]) if path == "sample.json" else None

    monkeypatch.setattr(labs.LabService, "get_lab_by_filename", registered_lab)
    monkeypatch.setattr(labs.audit_service, "record", AsyncMock())
    client = TestClient(app)

    response = client.delete("/api/labs/sample.json/nodes/7")
    assert response.status_code == 200, response.text
    assert response.json()["code"] == 200, response.text
    assert _remaining_node_artifacts(fx.vm_root) == []
    assert not vm_dir.exists()
    assert not fx.work_dir.exists()


@pytest.mark.asyncio
async def test_dynamips_lab_delete_cleans_running_and_stopped_nodes(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.lab_data["nodes"]["8"] = {
        **fx.lab_data["nodes"]["7"],
        "id": 8,
        "name": "r2",
    }
    fx.service.start_node(fx.lab_data, 7)
    fx.client.next_rom_payload = b"node-8-nvram"
    _seed_base_artifacts(fx, node_id=8)
    fx.service.capture_config_snapshot(fx.lab_data, 8)
    fx.lab_file.write_text(json.dumps(fx.lab_data))
    db = _FakeDb()

    await LabService(db).delete_lab(SimpleNamespace(filename="sample.json"))

    assert _remaining_node_artifacts(fx.vm_root, VM_NAME) == []
    assert _remaining_node_artifacts(fx.vm_root, "nv_lab-saved-dyn_n8") == []
    assert not (fx.settings.TMP_DIR / fx.lab_data["id"]).exists()
    assert not fx.lab_file.exists()
    assert len(db.deleted) == 1
    assert f"vm delete {VM_NAME}" in fx.client.commands


def test_dynamips_cleanup_uses_vm_clean_delete_when_hypervisor_still_owns_vm(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    runtime = fx.service._runtime_record(fx.lab_data["id"], 7, include_stopped=True)
    fx.client.commands.clear()

    fx.launcher.delete_vm_artifacts(runtime, lab_id=fx.lab_data["id"], node_id=7)

    assert f"vm clean_delete {VM_NAME}" in fx.client.commands
    assert f"vm delete {VM_NAME}" not in fx.client.commands
    assert fx.client.commands[-1] == f"hypervisor working_dir {fx.vm_root}"
    assert VM_NAME not in fx.client.vms
    assert _remaining_node_artifacts(fx.vm_root) == []


def test_dynamips_wipe_after_hypervisor_restart_uses_contained_fallback(saved_dyn_runtime):
    fx = saved_dyn_runtime
    vm_dir = _seed_base_artifacts(fx)
    fx.service.capture_config_snapshot(fx.lab_data, 7)

    # Simulate a hypervisor restart: the new process owns no VMs, and the
    # controller has no live runtime record for the already-stopped node.
    fx.client.vms.clear()
    fx.client.commands.clear()
    fx.launcher._hypervisor_proc = None
    fx.launcher._client = None

    fx.service.wipe_node(fx.lab_data, 7)

    assert fx.client.commands == []
    assert _remaining_node_artifacts(fx.vm_root) == []
    assert not vm_dir.exists()
    assert (fx.work_dir / SNAPSHOT_NAME).is_file()


def test_dynamips_cleanup_ignores_mismatched_or_unsafe_records(saved_dyn_runtime, tmp_path):
    fx = saved_dyn_runtime
    vm_dir = _seed_base_artifacts(fx)
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"keep")

    with pytest.raises(DynamipsError, match="does not match"):
        fx.launcher.delete_vm_artifacts(
            {"vm_name": "nv_other_n1", "platform": "c3725"}, lab_id=fx.lab_data["id"], node_id=7
        )
    assert fx.rom_path.is_file()

    # A symlinked per-VM metadata dir is unlinked, never traversed.
    import shutil

    shutil.rmtree(vm_dir)
    vm_dir.symlink_to(outside, target_is_directory=True)
    fx.launcher.delete_vm_artifacts({"vm_name": VM_NAME}, lab_id=fx.lab_data["id"], node_id=7)
    assert not vm_dir.is_symlink()
    assert (outside / "keep.txt").read_bytes() == b"keep"


def test_dynamips_wipe_of_stopped_node_cleans_vm_id_artifacts_from_source_marker(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    # Ordinary stop clears both runtime records; only .dynamips-source.json remains.
    assert fx.service._runtime_record(fx.lab_data["id"], 7, include_stopped=True) is None
    assert fx.service._dynamips_sidecar(fx.lab_data["id"], 7) is None
    (fx.vm_root / "c3725_i1_rommon_vars").write_bytes(b"stopped-vars")

    fx.service.wipe_node(fx.lab_data, 7)

    assert not (fx.vm_root / "c3725_i1_rommon_vars").exists()


def test_dynamips_cleanup_skips_vm_id_pattern_claimed_by_another_node(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.lab_data["nodes"]["8"] = {**fx.lab_data["nodes"]["7"], "id": 8, "name": "r2"}
    _seed_base_artifacts(fx, node_id=8)
    # Node 8 still holds a source marker claiming the same (platform, vm_id=1).
    (fx.vm_root / "c3725_i1_rommon_vars").write_bytes(b"claimed-by-8")
    # Remove node 8's launcher sidecar so only its source marker claims vm_id=1.
    import shutil

    shutil.rmtree(fx.vm_root / "nv_lab-saved-dyn_n8")
    (fx.vm_root / f"c3725_{VM_NAME}_rom").write_bytes(b"node-7-rom")
    (fx.vm_root / "nv_lab-saved-dyn_n7").mkdir()
    (fx.vm_root / f"nv_lab-saved-dyn_n7/dynamips.json").write_text(json.dumps({
        "vm_name": VM_NAME, "platform": "c3725", "vm_id": 1,
    }))

    fx.service.wipe_node(fx.lab_data, 7)

    assert not (fx.vm_root / f"c3725_{VM_NAME}_rom").exists()
    assert (fx.vm_root / "c3725_i1_rommon_vars").read_bytes() == b"claimed-by-8"


def test_dynamips_cleanup_saved_workspace_uses_private_working_dir(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)
    fx.lab_data["nodes"]["7"]["extras"]["config"] = "Saved"
    fx.service.start_node(fx.lab_data, 7)
    runtime = fx.service._runtime_record(fx.lab_data["id"], 7, include_stopped=True)
    saved_dir = fx.work_dir / runtime["workspace"]
    fx.client.commands.clear()

    fx.launcher.delete_vm_artifacts(
        runtime, lab_id=fx.lab_data["id"], node_id=7, node_work_dir=fx.work_dir
    )

    wd_commands = [c for c in fx.client.commands if c.startswith("hypervisor working_dir ")]
    assert wd_commands == [
        f"hypervisor working_dir {saved_dir}",
        f"hypervisor working_dir {fx.vm_root}",
    ]
    assert f"vm clean_delete {VM_NAME}" in fx.client.commands
    assert (saved_dir / f"c3725_{VM_NAME}_rom").exists() is False or not saved_dir.exists()


def test_dynamips_cleanup_closes_client_and_sweeps_files_when_clean_delete_fails(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    runtime = fx.service._runtime_record(fx.lab_data["id"], 7, include_stopped=True)
    closed = []
    original_close = fx.client.close
    fx.client.close = lambda: (closed.append(True), original_close())[1]
    fx.client.fail_on = "vm clean_delete"

    fx.launcher.delete_vm_artifacts(runtime, lab_id=fx.lab_data["id"], node_id=7)

    assert closed
    assert _remaining_node_artifacts(fx.vm_root) == []


def test_dynamips_cleanup_refuses_mismatched_sidecar_platform(saved_dyn_runtime):
    fx = saved_dyn_runtime
    vm_dir = _seed_base_artifacts(fx)
    (vm_dir / "dynamips.json").write_text(json.dumps({
        "vm_name": "nv_other_n1", "platform": "c3725", "vm_id": 1,
    }))
    fx.launcher.delete_vm_artifacts({}, lab_id=fx.lab_data["id"], node_id=7)
    assert not vm_dir.exists()
    assert (fx.vm_root / "c3725_i1_rommon_vars").is_file()
