# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Wipe retention and explicit config-backup purge (#694)."""

import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import labs
from app.services import audit_service
from app.services.node_config_backup import (
    ConfigBackupEngine,
    ConfigBackupFileSpec,
    ConfigBackupRecipe,
    open_config_backup_archive,
)
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.runtime.iol import IolLauncher

VYOS_TEMPLATE = """\
type: qemu
name: VyOS
description: test template
icon_type: router
cpu: 1
ram: 512
ethernet: 2
console_type: telnet
config_backup:
  notes: "VyOS persistent configuration"
  files:
    - path: /config/config.boot
"""


@pytest.fixture
def retention_env(monkeypatch, tmp_path):
    labs_dir = tmp_path / "labs"
    images_dir = tmp_path / "images"
    tmp_dir = tmp_path / "runtime"
    templates_dir = tmp_path / "templates" / "qemu"
    for directory in (labs_dir, images_dir, tmp_dir, templates_dir):
        directory.mkdir(parents=True)
    (templates_dir / "vyos.yml").write_text(VYOS_TEMPLATE)
    settings = SimpleNamespace(
        LABS_DIR=labs_dir,
        IMAGES_DIR=images_dir,
        TMP_DIR=tmp_dir,
        TEMPLATES_DIR=tmp_path / "templates",
        USER_TEMPLATES_DIR=None,
        DOCKER_HOST="unix:///unused",
    )
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.node_config_backup.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.html5_service.get_settings", lambda: settings)
    from app.services.template_service import invalidate_template_cache

    invalidate_template_cache()
    lab_id = "lab-retain"
    lab_data = {
        "schema": 2,
        "id": lab_id,
        "meta": {"name": "retain"},
        "nodes": {
            "1": {
                "id": 1, "name": "iol-1", "type": "iol", "template": "iol",
                "image": "iol-image", "console": "telnet", "ram": 1024,
                "ethernet": 2, "interfaces": [], "extras": {"config": "Saved"},
            },
            "2": {
                "id": 2, "name": "fw-2", "type": "qemu", "template": "vyos",
                "image": "vyos-image", "console": "telnet", "ram": 512,
                "ethernet": 2, "interfaces": [], "extras": {},
            },
        },
        "networks": {},
        "links": [],
    }
    iol_work = tmp_dir / lab_id / "1"
    qemu_work = tmp_dir / lab_id / "2"
    iol_work.mkdir(parents=True)
    qemu_work.mkdir(parents=True)

    snapshot_path = iol_work / "iol-snapshot.tar"
    with tarfile.open(snapshot_path, "w") as archive:
        payload = b"saved-nvram-bytes"
        member = tarfile.TarInfo("nvram_00042")
        member.size = len(payload)
        member.mode = 0o600
        archive.addfile(member, io.BytesIO(payload))
    snapshot_path.chmod(0o600)
    (iol_work / "nvram_00043").write_bytes(b"live-native-state")
    (iol_work / "qmp.sock").touch()

    (qemu_work / "virtioa.qcow2").write_bytes(b"guest-overlay")
    (qemu_work / "qmp.sock").touch()
    archive_path = ConfigBackupEngine(
        guestfish_runner=_FakeGuestfish({"/config/config.boot": b"set hostname fw-2\n"})
    ).capture(
        tmp_dir / lab_id,
        qemu_work,
        lab_data["nodes"]["2"],
        ConfigBackupRecipe(notes="vyos", files=(ConfigBackupFileSpec(path="/config/config.boot"),)),
        running=False,
    )

    lab_file = labs_dir / "trainee" / "sample.json"
    lab_file.parent.mkdir(parents=True)
    lab_file.write_text(json.dumps(lab_data))
    NodeRuntimeService.reset_registry()
    yield SimpleNamespace(
        lab_data=lab_data,
        iol_work=iol_work,
        qemu_work=qemu_work,
        snapshot_path=snapshot_path,
        backup_name=archive_path["name"],
        settings=settings,
        service=NodeRuntimeService(),
    )
    NodeRuntimeService.reset_registry()
    invalidate_template_cache()


class _FakeGuestfish:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files

    def extract(self, disk, disk_format, specs, staging):
        extracted: dict[str, Path] = {}
        sources: dict[str, tuple[str, str]] = {}
        for index, spec in enumerate(specs):
            if spec.path in self.files:
                target = staging / str(index) / Path(spec.path).name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(self.files[spec.path])
                extracted[spec.path] = target
                sources[spec.path] = ("unknown", "")
        return extracted, sources


@pytest.fixture
def route_client(retention_env, monkeypatch):
    application = FastAPI()
    application.include_router(labs.router)
    application.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    application.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="trainee", role="user", folder="/trainee"
    )
    application.dependency_overrides[labs.get_db] = lambda: None
    monkeypatch.setattr(labs.cluster_service, "require_state", AsyncMock())

    async def registered_lab(_service, path):
        if path == "trainee/sample.json":
            return SimpleNamespace(owner="trainee", id=retention_env.lab_data["id"])
        return None

    monkeypatch.setattr(labs.LabService, "get_lab_by_filename", registered_lab)
    with TestClient(application) as client:
        yield client


def test_iol_wipe_keeps_snapshot_downloadable_and_materializable(retention_env):
    summary = retention_env.service.wipe_node(retention_env.lab_data, 1)

    assert [item["kind"] for item in summary["retained"]] == ["iol-snapshot"]
    assert retention_env.snapshot_path.is_file()
    assert not (retention_env.iol_work / "nvram_00043").exists()
    assert not (retention_env.iol_work / "qmp.sock").exists()

    handle = retention_env.service.open_iol_snapshot(retention_env.lab_data, 1)
    handle.close()
    saved = IolLauncher._read_saved_snapshot(retention_env.iol_work, set())
    assert saved.application_id == 42
    materialized = IolLauncher._materialize_saved_work(retention_env.iol_work, saved)
    try:
        assert (materialized / "nvram_00042").read_bytes() == b"saved-nvram-bytes"
    finally:
        IolLauncher._remove_saved_work(materialized)


def test_qemu_wipe_keeps_config_archives_and_drops_guest_overlay(retention_env):
    summary = retention_env.service.wipe_node(retention_env.lab_data, 2)

    assert [item["name"] for item in summary["retained"]] == [retention_env.backup_name]
    assert not (retention_env.qemu_work / "virtioa.qcow2").exists()
    assert not (retention_env.qemu_work / "qmp.sock").exists()
    handle = open_config_backup_archive(retention_env.qemu_work, retention_env.backup_name)
    with handle, tarfile.open(fileobj=handle, mode="r:") as archive:
        assert archive.extractfile("files/0/config.boot").read() == b"set hostname fw-2\n"


def test_wipe_without_config_artifacts_removes_work_dir(retention_env):
    retention_env.service.wipe_node(retention_env.lab_data, 2)
    retention_env.service.purge_config_backups(retention_env.lab_data, 2)
    summary = retention_env.service.wipe_node(retention_env.lab_data, 2)
    assert summary == {"retained": [], "purged": []}
    assert not retention_env.qemu_work.exists()


def test_purge_deletes_only_backups_and_leaves_stopped_guest_disk(retention_env):
    summary = retention_env.service.purge_config_backups(retention_env.lab_data, 2)
    assert [item["name"] for item in summary["purged"]] == [retention_env.backup_name]
    assert (retention_env.qemu_work / "virtioa.qcow2").read_bytes() == b"guest-overlay"
    assert not (retention_env.qemu_work / "config-backups").exists()

    iol_summary = retention_env.service.purge_config_backups(retention_env.lab_data, 1)
    assert [item["kind"] for item in iol_summary["purged"]] == ["iol-snapshot"]
    assert not retention_env.snapshot_path.exists()
    assert (retention_env.iol_work / "nvram_00043").read_bytes() == b"live-native-state"


def test_purge_refused_while_node_running(retention_env, monkeypatch):
    monkeypatch.setattr(
        NodeRuntimeService, "_runtime_record", lambda self, lab_id, node_id, **kwargs: {"pid": 123}
    )
    with pytest.raises(NodeRuntimeError, match="Stop the node before purging"):
        retention_env.service.purge_config_backups(retention_env.lab_data, 1)
    assert retention_env.snapshot_path.is_file()


def test_wipe_with_purge_removes_everything_for_node_delete(retention_env):
    summary = retention_env.service.wipe_node(retention_env.lab_data, 1, purge=True)
    assert summary["retained"] == []
    assert [item["kind"] for item in summary["purged"]] == ["iol-snapshot"]
    assert not retention_env.iol_work.exists()


def test_wipe_and_purge_routes_report_artifacts_and_audit_counts(
    retention_env, route_client, monkeypatch
):
    recorded = []

    async def capture_audit(event, **kwargs):
        recorded.append((event, kwargs))

    monkeypatch.setattr(audit_service, "record", capture_audit)

    wiped = route_client.get("/api/labs/trainee/sample.json/nodes/2/wipe")
    assert wiped.status_code == 200
    assert wiped.json()["data"]["retained"][0]["name"] == retention_env.backup_name
    assert "kept" in wiped.json()["message"]
    wipe_events = [row for row in recorded if row[0] == "node.wipe"]
    assert wipe_events[-1][1]["detail"]["retained_count"] == 1
    assert "set hostname" not in json.dumps(recorded)

    (retention_env.qemu_work / "virtioa.qcow2").write_bytes(b"stopped-guest-disk")
    purged = route_client.post("/api/labs/trainee/sample.json/nodes/2/config-backups/purge")
    assert purged.status_code == 200
    assert purged.json()["data"]["purged"][0]["name"] == retention_env.backup_name
    purge_events = [row for row in recorded if row[0] == "node.config_backups_purge"]
    assert purge_events[-1][1]["detail"]["purged_count"] == 1
    assert (retention_env.qemu_work / "virtioa.qcow2").read_bytes() == b"stopped-guest-disk"


def test_purge_removes_empty_work_dir(retention_env):
    retention_env.service.wipe_node(retention_env.lab_data, 2)
    assert retention_env.qemu_work.is_dir()
    retention_env.service.purge_config_backups(retention_env.lab_data, 2)
    assert not retention_env.qemu_work.exists()


def test_remote_lab_delete_teardown_dispatches_purge(retention_env):
    calls = []

    class FakeCluster:
        def run_operation(self, action, lab_data, entry, **extra):
            calls.append((action, extra))
            return {"state": "succeeded", "running": False, "has_data": False}

    entry = {"host_id": "host-b", "state": "running"}
    service = retention_env.service
    service._routed = lambda lab_data, node_id: entry
    service._cluster = lambda: FakeCluster()
    service.stop_node(retention_env.lab_data, 1, confirm_stopped=True)
    service.stop_node(retention_env.lab_data, 1, confirm_stopped=False)
    assert calls == [("wipe", {"purge": True}), ("stop", {})]


def test_symlinked_work_dir_is_unlinked_never_traversed(retention_env, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "iol-snapshot.tar").write_bytes(b"unrelated")
    target = retention_env.iol_work
    for child in target.iterdir():
        child.unlink()
    target.rmdir()
    target.symlink_to(outside, target_is_directory=True)

    summary = retention_env.service._wipe_local_work_dir(target, purge=False)
    assert summary == {"retained": [], "purged": []}
    assert (outside / "iol-snapshot.tar").read_bytes() == b"unrelated"
    assert not target.exists()
