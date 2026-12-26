# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Lab bundle export/import carrying platform-held config artifacts (#696)."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app.models.lab import LabBuildReceipt, LabMeta
from app.models.user import User
from app.routers import labs
from app.services import audit_service
from app.services.console_snippets import RUN_RECORD_NAME, runs_root
from app.services.lab_bundle import (
    BUNDLE_LAB,
    BUNDLE_MANIFEST,
    LabBundleError,
    export_lab_bundle,
    import_lab_bundle,
)
from app.services.lab_startup_config import READ_SNIPPET_ID
from app.services.node_config_backup import (
    ConfigBackupEngine,
    ConfigBackupFileSpec,
    ConfigBackupRecipe,
    open_config_backup_archive,
)
from app.services.node_runtime_service import NodeRuntimeService
from app.services.runtime.dynamips_snapshot import DynamipsSnapshotStore, DynamipsSource
from app.services.runtime.iol import IolLauncher
from app.services.runtime.nvram_recovery import NvramRecoveryStore
from tests.test_dynamips_saved_snapshot import saved_dyn_runtime
from tests.test_iol_saved_snapshot import saved_runtime


class _FakeGuestfish:
    def extract(self, disk, disk_format, specs, staging):
        extracted = {}
        for index, spec in enumerate(specs):
            target = staging / str(index) / Path(spec.path).name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"hostname fw-1\n")
            extracted[spec.path] = target
        return extracted, {}


@pytest.fixture
def bundle_env(monkeypatch, tmp_path):
    labs_dir = tmp_path / "labs"
    images_dir = tmp_path / "images"
    tmp_dir = tmp_path / "runtime"
    dyn_root = tmp_path / "dyn-vms"
    templates_dir = tmp_path / "templates"
    for directory in (labs_dir, images_dir, tmp_dir, dyn_root, templates_dir / "qemu", templates_dir / "dynamips", templates_dir / "iol"):
        directory.mkdir(parents=True)
    (templates_dir / "qemu" / "vyos.yml").write_text(
        "type: qemu\nname: VyOS\nconfig:\n  save: console\n  snapshot: disk\n"
        "console_profile: vyos\nconfig_backup:\n  files:\n    - path: /config/config.boot\n"
    )
    (templates_dir / "iol" / "iol.yml").write_text(
        "type: iol\nname: IOL\nconfig:\n  save: native-nvram\n  snapshot: nvram\n"
    )
    (templates_dir / "dynamips" / "c7200.yml").write_text(
        "type: dynamips\nname: C7200\nconfig:\n  save: native-nvram\n  snapshot: nvram\n"
    )
    settings = SimpleNamespace(
        LABS_DIR=labs_dir,
        IMAGES_DIR=images_dir,
        TMP_DIR=tmp_dir,
        TEMPLATES_DIR=templates_dir,
        USER_TEMPLATES_DIR=None,
        BASE_DATA_DIR=tmp_path,
        DOCKER_HOST="unix:///unused",
    )
    for module in ("node_runtime_service", "template_service", "node_config_backup", "lab_service", "html5_service"):
        monkeypatch.setattr(f"app.services.{module}.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.runtime.dynamips._DYNAMIPS_VM_ROOT", dyn_root)
    from app.services.template_service import invalidate_template_cache

    invalidate_template_cache()

    engine = create_engine(f"sqlite:///{tmp_path / 'bundle.db'}")

    @event.listens_for(engine, "connect")
    def foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    for model in (User, LabMeta, LabBuildReceipt):
        model.__table__.create(engine)
    with Session(engine) as session:
        session.add(User(username="alice", name="Alice", email="alice@example.test"))
        session.commit()

    @contextmanager
    def open_session():
        with Session(engine, expire_on_commit=False, autoflush=False) as session:
            methods = {
                name: AsyncMock(wraps=getattr(session, name))
                for name in ("execute", "flush", "get", "delete", "rollback", "commit")
            }
            yield SimpleNamespace(add=session.add, **methods)

    lab_id = "11111111-2222-3333-4444-555555555555"
    lab_data = {
        "schema": 2,
        "id": lab_id,
        "meta": {"name": "portable-lab", "revision": 3},
        "nodes": {
            "1": {"id": 1, "name": "iol-1", "type": "iol", "template": "iol", "image": "iol-img", "extras": {"config": "Saved"}},
            "2": {"id": 2, "name": "dyn-2", "type": "dynamips", "template": "c7200", "image": "c7200-img", "extras": {"platform": "c3725", "config": "Saved"}},
            "3": {"id": 3, "name": "fw-3", "type": "qemu", "template": "vyos", "image": "vyos-img", "extras": {}},
        },
        "networks": {},
        "links": [],
    }
    lab_file = labs_dir / "alice" / "portable.json"
    lab_file.parent.mkdir(parents=True)
    lab_file.write_text(json.dumps(lab_data))
    service = NodeRuntimeService()

    # IOL snapshot
    iol_dir = service._work_dir(lab_id, 1)
    iol_dir.mkdir(parents=True)
    nvram = iol_dir / "nvram_00007"
    nvram.write_bytes(b"iol-saved-nvram")
    IolLauncher.capture_snapshot(iol_dir, IolLauncher._validated_source({
        "workspace": ".", "application_id": 7, "pid": 1234, "pid_create_time": None,
    }))

    # Dynamips snapshot (via the source marker + vm_root)
    dyn_dir = service._work_dir(lab_id, 2)
    dyn_dir.mkdir(parents=True)
    vm_name = "nv_11111111-2222-3333-4444-555555555555_n2"
    (dyn_root / f"c3725_{vm_name}_rom").write_bytes(b"dynamips-saved-nvram")
    DynamipsSnapshotStore.publish_source(dyn_dir, DynamipsSource(
        workspace=".", platform="c3725", vm_name=vm_name, vm_id=1,
    ))
    DynamipsSnapshotStore.capture(dyn_dir, vm_root=dyn_root, platform="c3725", vm_name=vm_name, vm_id=1)

    # #428 config backup
    fw_dir = service._work_dir(lab_id, 3)
    fw_dir.mkdir(parents=True, exist_ok=True)
    (fw_dir / "virtioa.qcow2").write_bytes(b"fake-qcow2")
    backup = ConfigBackupEngine(guestfish_runner=_FakeGuestfish()).capture(
        tmp_dir / lab_id,
        fw_dir,
        lab_data["nodes"]["3"],
        ConfigBackupRecipe(notes="vyos", files=(ConfigBackupFileSpec(path="/config/config.boot"),)),
        running=False,
    )

    # #438 startup-config read run record
    run_id = "a" * 32
    run_dir = runs_root(lab_file, lab_id) / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "running-config.txt").write_text("hostname iol-1\n")
    (run_dir / "startup-config.txt").write_text("hostname iol-1\n")
    (run_dir / RUN_RECORD_NAME).write_text(json.dumps({
        "schema": 1, "id": run_id, "lab_id": lab_id, "lab_file": lab_file.name,
        "node_id": 1, "snippet_id": READ_SNIPPET_ID, "status": "succeeded",
        "artifacts": [
            {"name": "running-config", "filename": "running-config.txt"},
            {"name": "startup-config", "filename": "startup-config.txt"},
        ],
    }))

    NodeRuntimeService.reset_registry()
    yield SimpleNamespace(
        lab_data=lab_data,
        lab_file=lab_file,
        lab_path="alice/portable.json",
        service=service,
        open_session=open_session,
        settings=settings,
        backup_name=backup["name"],
        run_id=run_id,
    )
    NodeRuntimeService.reset_registry()
    engine.dispose()


@pytest.mark.asyncio
async def test_bundle_round_trip_restores_all_artifact_kinds_with_fresh_lab_id(bundle_env):
    fx = bundle_env
    archive_path, manifest = export_lab_bundle(
        fx.lab_path, fx.lab_data, service=fx.service, lab_file=fx.lab_file
    )
    try:
        kinds = sorted(item["kind"] for item in manifest["artifacts"])
        assert kinds == ["config-backup", "console-run", "dynamips-snapshot", "iol-snapshot"]
        with fx.open_session() as db:
            result = await import_lab_bundle(
                archive_path, db=db, user=SimpleNamespace(username="alice"),
                destination_path="alice/imported.json", name="Imported lab",
            )
        imported_id = result["lab"]["id"]
        assert imported_id != fx.lab_data["id"]
        assert result["artifact_count"] == 4
        assert all(node["status"] == "restored" and not node["warnings"] for node in result["node_mapping"])

        service = NodeRuntimeService()
        iol_handle = IolLauncher.open_snapshot(service._work_dir(imported_id, 1))[0]
        with iol_handle, tarfile.open(fileobj=iol_handle, mode="r:") as tf:
            assert tf.extractfile("nvram_00007").read() == b"iol-saved-nvram"

        dyn_handle = DynamipsSnapshotStore.open_snapshot(service._work_dir(imported_id, 2))
        with dyn_handle, tarfile.open(fileobj=dyn_handle, mode="r:") as tf:
            assert tf.extractfile("manifest.json") is not None

        backup_handle = open_config_backup_archive(service._work_dir(imported_id, 3), fx.backup_name)
        with backup_handle:
            assert len(backup_handle.read()) > 0

        restored_run = runs_root(fx.settings.LABS_DIR / "alice" / "imported.json", imported_id) / fx.run_id
        meta = json.loads((restored_run / RUN_RECORD_NAME).read_text())
        assert meta["lab_id"] == imported_id
        assert (restored_run / "running-config.txt").read_text() == "hostname iol-1\n"
    finally:
        archive_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_bundle_import_refuses_corrupt_or_unsafe_members_without_creating_lab(bundle_env):
    fx = bundle_env
    archive_path, _ = export_lab_bundle(
        fx.lab_path, fx.lab_data, service=fx.service, lab_file=fx.lab_file
    )
    try:
        with tarfile.open(archive_path, "r:gz") as src:
            parts = {m.name: src.extractfile(m).read() for m in src.getmembers()}

        def repack(members: dict[str, bytes]) -> Path:
            out = fx.settings.BASE_DATA_DIR / "bad.tar.gz"
            with tarfile.open(out, "w:gz") as tf:
                for name, data in members.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
            return out

        # 1. Tampered lab.json fails the manifest hash.
        tampered = dict(parts)
        tampered[BUNDLE_LAB] = tampered[BUNDLE_LAB] + b" "
        with fx.open_session() as db, pytest.raises(LabBundleError, match="manifest hash"):
            await import_lab_bundle(repack(tampered), db=db, user=SimpleNamespace(username="alice"), destination_path="alice/bad1.json")

        # 2. Valid outer hash over a corrupt inner IOL archive is refused by the inner validator.
        manifest = json.loads(parts[BUNDLE_MANIFEST])
        iol_entry = next(e for e in manifest["artifacts"] if e["kind"] == "iol-snapshot")
        bad_inner = dict(parts)
        bad_inner[iol_entry["member"]] = b"not-a-tar"
        iol_entry["bytes"] = len(b"not-a-tar")
        import hashlib
        iol_entry["sha256"] = hashlib.sha256(b"not-a-tar").hexdigest()
        bad_inner[BUNDLE_MANIFEST] = json.dumps(manifest).encode()
        with fx.open_session() as db, pytest.raises(LabBundleError, match="corrupt or invalid"):
            await import_lab_bundle(repack(bad_inner), db=db, user=SimpleNamespace(username="alice"), destination_path="alice/bad2.json")

        # 3. Path traversal member is refused.
        with fx.open_session() as db, pytest.raises(LabBundleError, match="Unsafe bundle member"):
            await import_lab_bundle(repack({**parts, "../escape": b"x"}), db=db, user=SimpleNamespace(username="alice"), destination_path="alice/bad3.json")

        assert not (fx.settings.LABS_DIR / "alice" / "bad1.json").exists()
        assert not (fx.settings.LABS_DIR / "alice" / "bad2.json").exists()
        assert not (fx.settings.LABS_DIR / "alice" / "bad3.json").exists()
    finally:
        archive_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_bundle_import_annotates_template_and_image_drift(bundle_env):
    fx = bundle_env
    fx.lab_data["nodes"]["1"]["template"] = "linux"  # no nvram snapshot capability
    fx.lab_file.write_text(json.dumps(fx.lab_data))
    archive_path, _ = export_lab_bundle(fx.lab_path, fx.lab_data, service=fx.service, lab_file=fx.lab_file)
    try:
        with fx.open_session() as db:
            result = await import_lab_bundle(
                archive_path, db=db, user=SimpleNamespace(username="alice"),
                destination_path="alice/drift.json",
            )
        iol_mapping = next(n for n in result["node_mapping"] if n["node_id"] == 1)
        assert "template_does_not_declare_nvram_snapshot" in iol_mapping["warnings"]
    finally:
        archive_path.unlink(missing_ok=True)


def test_bundle_http_routes_export_and_import(bundle_env, monkeypatch):
    fx = bundle_env
    app = FastAPI()
    app.include_router(labs.router)
    app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    app.dependency_overrides[labs.get_db] = lambda: None
    app.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="alice", role="admin", folder=""
    )

    async def registered_lab(_service, path):
        if path == fx.lab_path:
            return SimpleNamespace(owner="alice", id=fx.lab_data["id"])
        return None

    monkeypatch.setattr(labs.LabService, "get_lab_by_filename", registered_lab)
    monkeypatch.setattr(labs.cluster_service, "require_state", AsyncMock())
    monkeypatch.setattr(labs, "require_permitted_destination", lambda *a: None)
    monkeypatch.setattr(labs.audit_service, "record", AsyncMock())
    monkeypatch.setattr("app.services.lab_build_store.persist_lab_build", AsyncMock(return_value=({
        "id": "99999999-8888-7777-6666-555555555555", "path": "/alice/copy.json", "revision": 1,
    }, False)))
    monkeypatch.setattr("app.services.lab_bundle._publish_staged", lambda *a, **k: None)
    client = TestClient(app)

    download = client.get(f"/api/labs/{fx.lab_path}/bundle")
    assert download.status_code == 200
    assert download.headers["content-disposition"].endswith('filename="portable-bundle.tar.gz"')
    assert labs.audit_service.record.await_args.args[0] == "lab.bundle_export"

    response = client.post(
        "/api/labs/import-bundle",
        files={"file": ("portable-bundle.tar.gz", download.content, "application/gzip")},
        data={"path": "alice"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 201 and body["data"]["artifact_count"] == 4
    assert labs.audit_service.record.await_args.args[0] == "lab.bundle_import"


@pytest.mark.asyncio
async def test_scoped_token_cannot_import_external_networks(bundle_env):
    fx = bundle_env
    fx.lab_data["networks"]["1"] = {"id": 1, "name": "wan", "type": "bridge_cloud", "config": {"host_bridge": "br0"}}
    fx.lab_file.write_text(json.dumps(fx.lab_data))
    archive_path, _ = export_lab_bundle(fx.lab_path, fx.lab_data, service=fx.service, lab_file=fx.lab_file)
    try:
        with fx.open_session() as db, pytest.raises(LabBundleError) as excinfo:
            await import_lab_bundle(
                archive_path, db=db, user=SimpleNamespace(username="alice"),
                destination_path="alice/scoped.json", allow_external=False,
            )
        assert excinfo.value.status == 403
        assert not (fx.settings.LABS_DIR / "alice" / "scoped.json").exists()
    finally:
        archive_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_truncated_gzip_unknown_node_swapped_names_and_size_cap(bundle_env, monkeypatch):
    fx = bundle_env
    archive_path, _ = export_lab_bundle(fx.lab_path, fx.lab_data, service=fx.service, lab_file=fx.lab_file)
    try:
        raw = archive_path.read_bytes()
        truncated = fx.settings.BASE_DATA_DIR / "truncated.tar.gz"
        truncated.write_bytes(raw[: len(raw) // 2])
        with fx.open_session() as db, pytest.raises(LabBundleError, match="truncated or corrupt"):
            await import_lab_bundle(truncated, db=db, user=SimpleNamespace(username="alice"), destination_path="alice/t.json")

        with tarfile.open(archive_path, "r:gz") as src:
            parts = {m.name: src.extractfile(m).read() for m in src.getmembers()}

        def repack(members: dict[str, bytes]) -> Path:
            out = fx.settings.BASE_DATA_DIR / "variant.tar.gz"
            with tarfile.open(out, "w:gz") as tf:
                for name, data in members.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
            return out

        manifest = json.loads(parts[BUNDLE_MANIFEST])
        manifest["artifacts"][0]["node_id"] = 99
        swapped_unknown = repack({**parts, BUNDLE_MANIFEST: json.dumps(manifest).encode()})
        with fx.open_session() as db, pytest.raises(LabBundleError, match="unknown node 99"):
            await import_lab_bundle(swapped_unknown, db=db, user=SimpleNamespace(username="alice"), destination_path="alice/u.json")

        manifest = json.loads(parts[BUNDLE_MANIFEST])
        manifest["artifacts"][0]["name"] = "dynamips-snapshot.tar"
        swapped = repack({**parts, BUNDLE_MANIFEST: json.dumps(manifest).encode()})
        with fx.open_session() as db, pytest.raises(LabBundleError, match="mismatched bundle artifact"):
            await import_lab_bundle(swapped, db=db, user=SimpleNamespace(username="alice"), destination_path="alice/s.json")

        monkeypatch.setattr("app.services.lab_bundle.MAX_TOTAL_UNCOMPRESSED_BYTES", 1024)
        with fx.open_session() as db, pytest.raises(LabBundleError) as cap_exc:
            await import_lab_bundle(archive_path, db=db, user=SimpleNamespace(username="alice"), destination_path="alice/cap.json")
        assert cap_exc.value.status == 413
    finally:
        archive_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_publish_failure_rolls_back_db_rows_and_allows_retry(bundle_env, monkeypatch):
    fx = bundle_env
    archive_path, _ = export_lab_bundle(fx.lab_path, fx.lab_data, service=fx.service, lab_file=fx.lab_file)
    try:
        from app.services import lab_bundle

        original_publish = lab_bundle._publish_staged
        monkeypatch.setattr(
            "app.services.lab_bundle._publish_staged",
            lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
        )
        with fx.open_session() as db, pytest.raises(LabBundleError, match="Could not publish"):
            await import_lab_bundle(
                archive_path, db=db, user=SimpleNamespace(username="alice"), destination_path="alice/retry.json",
            )
        with fx.open_session() as db:
            rows = (await db.execute(select(LabMeta))).scalars().all()
            receipts = (await db.execute(select(LabBuildReceipt))).scalars().all()
            assert rows == [] and receipts == []
        assert not (fx.settings.LABS_DIR / "alice" / "retry.json").exists()

        monkeypatch.setattr("app.services.lab_bundle._publish_staged", original_publish)
        with fx.open_session() as db:
            result = await import_lab_bundle(
                archive_path, db=db, user=SimpleNamespace(username="alice"), destination_path="alice/retry.json",
            )
            assert result["artifact_count"] == 4
    finally:
        archive_path.unlink(missing_ok=True)


def test_remote_iol_without_snapshot_exports_and_agent_errors_propagate(bundle_env, monkeypatch):
    fx = bundle_env
    from app.services.cluster.protocol import ClusterError

    class FakeRegistry:
        def nvram_recovery_operation(self, lab_data, entry, action, **kwargs):
            return {"points": []}  # healthy node without a recovery store

        def open_iol_snapshot(self, lab_data, entry):
            raise ClusterError("runtime_error", "No valid IOL snapshot", status=400)

        def open_config_snapshot(self, lab_data, entry):
            return io.BytesIO(b"dynamips-tar")

    monkeypatch.setattr(fx.service, "_routed", lambda lab_data, node_id: {"node_id": node_id})
    monkeypatch.setattr(fx.service, "_cluster", lambda: FakeRegistry())
    monkeypatch.setattr(fx.service, "list_config_backups", lambda *a: [])
    archive_path, manifest = export_lab_bundle(fx.lab_path, fx.lab_data, service=fx.service, lab_file=fx.lab_file)
    try:
        kinds = sorted(item["kind"] for item in manifest["artifacts"])
        assert kinds == ["console-run", "dynamips-snapshot"]
    finally:
        archive_path.unlink(missing_ok=True)

    class DownRegistry(FakeRegistry):
        def open_iol_snapshot(self, lab_data, entry):
            raise ClusterError("host_unreachable", "Compute host did not answer.", status=503)

    monkeypatch.setattr(fx.service, "_cluster", lambda: DownRegistry())
    with pytest.raises(ClusterError) as excinfo:
        export_lab_bundle(fx.lab_path, fx.lab_data, service=fx.service, lab_file=fx.lab_file)
    assert excinfo.value.status == 503


def _bundle_member(archive_path: Path, member: str) -> bytes:
    with tarfile.open(archive_path, "r:gz") as bundle:
        return bundle.extractfile(member).read()


def test_bundle_exports_versioned_iol_nvram_when_legacy_tar_absent(saved_runtime):
    fx = saved_runtime
    fx.service.capture_iol_snapshot(fx.lab_data, 7)  # versioned point; no legacy tar
    assert not (fx.work_dir / "iol-snapshot.tar").exists()
    lab_file = fx.settings.LABS_DIR / "sample.json"

    archive_path, manifest = export_lab_bundle(
        "sample.json", fx.lab_data, service=fx.service, lab_file=lab_file
    )
    try:
        entry = next(item for item in manifest["artifacts"] if item["kind"] == "nvram-recovery-point")
        assert entry["node_id"] == 7
        assert entry["member"] == f"artifacts/7/nvram-recovery/points/{entry['name']}"
        assert entry.get("active") is True
        data = _bundle_member(archive_path, entry["member"])
        with NvramRecoveryStore(fx.work_dir).read(entry["name"]) as point:
            assert data == point.handle.read()
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            members = archive.getmembers()
            assert len(members) == 2
            payload = next(member for member in members if member.name != "manifest.json")
            assert archive.extractfile(payload).read() == b"legacy-native-state"
        assert not any(item["kind"] == "iol-snapshot" for item in manifest["artifacts"])
    finally:
        archive_path.unlink(missing_ok=True)


def test_bundle_exports_versioned_dynamips_nvram_when_legacy_tar_absent(saved_dyn_runtime):
    fx = saved_dyn_runtime
    fx.service.start_node(fx.lab_data, 7)
    fx.service.stop_node(fx.lab_data, 7)
    fx.service.capture_config_snapshot(fx.lab_data, 7)  # versioned point; no legacy tar
    assert not (fx.work_dir / "dynamips-snapshot.tar").exists()
    lab_file = fx.settings.LABS_DIR / "sample.json"

    archive_path, manifest = export_lab_bundle(
        "sample.json", fx.lab_data, service=fx.service, lab_file=lab_file
    )
    try:
        entry = next(item for item in manifest["artifacts"] if item["kind"] == "nvram-recovery-point")
        assert entry["node_id"] == 7
        assert entry["member"] == f"artifacts/7/nvram-recovery/points/{entry['name']}"
        assert entry.get("active") is True
        assert entry.get("platform") == "c3725"
        data = _bundle_member(archive_path, entry["member"])
        with NvramRecoveryStore(fx.work_dir).read(entry["name"]) as point:
            assert data == point.handle.read()
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            member = next(m for m in archive.getmembers() if m.name.endswith("_rom"))
            assert archive.extractfile(member).read() == b"default-nvram-state"
        assert not any(item["kind"] == "dynamips-snapshot" for item in manifest["artifacts"])
    finally:
        archive_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Versioned NVRAM recovery history in bundles (#796, task 14)
# ---------------------------------------------------------------------------


def _capture_iol_history(fx):
    """Three points on node 1: lazy legacy import, then two native captures."""
    fx.service.capture_nvram_recovery_point(fx.lab_data, 1, "imported")
    native = fx.service._work_dir(fx.lab_data["id"], 1) / "nvram_00007"
    native.write_bytes(b"updated-config")
    fx.service.capture_nvram_recovery_point(fx.lab_data, 1, "current")
    store = NvramRecoveryStore(fx.service._work_dir(fx.lab_data["id"], 1))
    return store, {item["name"]: item for item in store.list()}


@pytest.mark.asyncio
async def test_bundle_round_trip_preserves_history_provenance_and_active_selection(bundle_env):
    fx = bundle_env
    source_store, source_points = _capture_iol_history(fx)
    assert len(source_points) == 3
    active_name = next(name for name, item in source_points.items() if item["active"])
    original_bytes = {
        name: (source_store.points / name).read_bytes() for name in source_points
    }

    archive_path, manifest = export_lab_bundle(
        fx.lab_path, fx.lab_data, service=fx.service, lab_file=fx.lab_file
    )
    try:
        history = [e for e in manifest["artifacts"] if e["kind"] == "nvram-recovery-point"]
        assert sorted(e["name"] for e in history) == sorted(source_points)
        assert [e["name"] for e in history if e.get("active") is True] == [active_name]
        assert not any(e["kind"] == "iol-snapshot" for e in manifest["artifacts"])

        with fx.open_session() as db:
            result = await import_lab_bundle(
                archive_path, db=db, user=SimpleNamespace(username="alice"),
                destination_path="alice/imported-nvram.json", name="Imported nvram",
            )
        imported_id = result["lab"]["id"]
        assert imported_id != fx.lab_data["id"]
        assert result["artifact_count"] == 6

        imported_dir = NodeRuntimeService()._work_dir(imported_id, 1)
        imported_store = NvramRecoveryStore(imported_dir)
        imported_points = {item["name"]: item for item in imported_store.list()}
        assert sorted(imported_points) == sorted(source_points)
        for name, item in imported_points.items():
            assert item["sha256"] == source_points[name]["sha256"]
            assert item["legacy_source"] == source_points[name]["legacy_source"]
            assert (imported_store.points / name).read_bytes() == original_bytes[name]
        selection = imported_store.selection()
        assert selection["name"] == active_name
        assert selection["sha256"] == source_points[active_name]["sha256"]

        with imported_store.read(active_name) as point:
            assert point.manifest["lab_id"] == fx.lab_data["id"]
            assert point.manifest["node"]["id"] == 1
            assert point.manifest["node"]["template"] == "iol"
        # Saved boot materializes the selected point from the imported archive.
        snapshot = IolLauncher._read_saved_snapshot(imported_dir, set())
        assert snapshot.application_id == 7
        assert snapshot.nvram == b"updated-config"

        mapping = next(node for node in result["node_mapping"] if node["node_id"] == 1)
        assert mapping["status"] == "restored" and not mapping["warnings"]
    finally:
        archive_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_bundle_import_recreates_pointerless_history_with_legacy_fallback(bundle_env):
    fx = bundle_env
    fx.service.capture_nvram_recovery_point(fx.lab_data, 1, "one")
    source_dir = fx.service._work_dir(fx.lab_data["id"], 1)
    (source_dir / "nvram-recovery" / "active.json").unlink()
    source_store = NvramRecoveryStore(source_dir)
    source_points = {item["name"]: item for item in source_store.list()}
    assert len(source_points) == 2
    assert source_store.selection() is None

    archive_path, manifest = export_lab_bundle(
        fx.lab_path, fx.lab_data, service=fx.service, lab_file=fx.lab_file
    )
    try:
        points = [e for e in manifest["artifacts"] if e["kind"] == "nvram-recovery-point"]
        assert sorted(e["name"] for e in points) == sorted(source_points)
        assert all("active" not in e for e in points)
        assert any(e["kind"] == "iol-snapshot" for e in manifest["artifacts"])

        with fx.open_session() as db:
            result = await import_lab_bundle(
                archive_path, db=db, user=SimpleNamespace(username="alice"),
                destination_path="alice/imported-pointerless.json",
            )
        imported_dir = NodeRuntimeService()._work_dir(result["lab"]["id"], 1)
        imported_store = NvramRecoveryStore(imported_dir)
        imported_points = {item["name"]: item for item in imported_store.list()}
        assert sorted(imported_points) == sorted(source_points)
        assert imported_store.selection() is None
        assert not (imported_dir / "nvram-recovery" / "active.json").exists()
        assert (imported_dir / "iol-snapshot.tar").read_bytes() == \
            (source_dir / "iol-snapshot.tar").read_bytes()
    finally:
        archive_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_bundle_import_refuses_invalid_nvram_history_before_publication(bundle_env):
    fx = bundle_env
    fx.service.capture_nvram_recovery_point(fx.lab_data, 1, "one")
    archive_path, _ = export_lab_bundle(
        fx.lab_path, fx.lab_data, service=fx.service, lab_file=fx.lab_file
    )
    try:
        with tarfile.open(archive_path, "r:gz") as src:
            parts = {m.name: src.extractfile(m).read() for m in src.getmembers()}
        base_manifest = json.loads(parts[BUNDLE_MANIFEST])

        def repack(members: dict[str, bytes]) -> Path:
            out = fx.settings.BASE_DATA_DIR / "nvram-variant.tar.gz"
            with tarfile.open(out, "w:gz") as tf:
                for name, data in members.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
            return out

        def retargeted_manifest(mutate) -> Path:
            manifest = json.loads(json.dumps(base_manifest))
            mutate(manifest)
            return repack({**parts, BUNDLE_MANIFEST: json.dumps(manifest).encode()})

        def history_of(manifest):
            return [e for e in manifest["artifacts"] if e["kind"] == "nvram-recovery-point"]

        assert len(history_of(base_manifest)) == 2
        assert sum(1 for e in history_of(base_manifest) if e.get("active") is True) == 1

        def active_of(manifest):
            return next(e for e in history_of(manifest) if e.get("active") is True)

        def inactive_of(manifest):
            return next(e for e in history_of(manifest) if "active" not in e)

        async def refuse(path: Path, destination: str, match: str):
            with fx.open_session() as db, pytest.raises(LabBundleError, match=match):
                await import_lab_bundle(
                    path, db=db, user=SimpleNamespace(username="alice"),
                    destination_path=destination,
                )
            assert not (fx.settings.LABS_DIR / destination).exists()

        # 1. Duplicate active markers on one node.
        def duplicate_active(manifest):
            for entry in history_of(manifest):
                entry["active"] = True
        await refuse(retargeted_manifest(duplicate_active), "alice/nvbad1.json", "more than one active")

        # 2. An active marker on an artifact that is not a recovery point.
        def active_on_unknown(manifest):
            del active_of(manifest)["active"]
            for entry in manifest["artifacts"]:
                if entry["kind"] == "console-run":
                    entry["active"] = True
        await refuse(retargeted_manifest(active_on_unknown), "alice/nvbad2.json", "unknown point")

        # 3. A non-boolean active marker.
        def non_bool_active(manifest):
            active_of(manifest)["active"] = "yes"
        await refuse(retargeted_manifest(non_bool_active), "alice/nvbad3.json", "boolean")

        # 4. An unsafe recovery point name.
        def unsafe_name(manifest):
            inactive_of(manifest)["name"] = "../evil.tar"
        await refuse(retargeted_manifest(unsafe_name), "alice/nvbad4.json", "Invalid NVRAM recovery point name")

        # 5. A member path that does not match the point name.
        def mismatched_member(manifest):
            inactive_of(manifest)["member"] = "artifacts/1/nvram-recovery/points/elsewhere.tar"
        await refuse(retargeted_manifest(mismatched_member), "alice/nvbad5.json", "member")

        # 6. A corrupt inner archive under a valid outer hash.
        corrupt = json.loads(json.dumps(base_manifest))
        target = inactive_of(corrupt)
        corrupt_parts = dict(parts)
        corrupt_parts[target["member"]] = b"not-a-tar"
        target["bytes"] = len(b"not-a-tar")
        target["sha256"] = hashlib.sha256(b"not-a-tar").hexdigest()
        await refuse(repack({**corrupt_parts, BUNDLE_MANIFEST: json.dumps(corrupt).encode()}),
                     "alice/nvbad6.json", "corrupt or invalid")

        # 7. An inner archive whose manifest name differs from the filename it
        # is staged under (validly signed and hash-consistent, wrong binding).
        def inner_name_mismatch(manifest):
            target = inactive_of(manifest)
            inner = {}
            with tarfile.open(fileobj=io.BytesIO(parts[target["member"]]), mode="r:") as tf:
                for item in tf.getmembers():
                    inner[item.name] = tf.extractfile(item).read()
            inner_manifest = json.loads(inner["manifest.json"])
            inner_manifest["name"] = "20261224T120200Z-renamed.tar"
            inner["manifest.json"] = json.dumps(
                inner_manifest, sort_keys=True, separators=(",", ":")
            ).encode()
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w:") as tf:
                for member_name, data in inner.items():
                    info = tarfile.TarInfo(member_name)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
            data = buffer.getvalue()
            target["bytes"] = len(data)
            target["sha256"] = hashlib.sha256(data).hexdigest()
            return {**parts, target["member"]: data, BUNDLE_MANIFEST: json.dumps(manifest).encode()}

        await refuse(repack(inner_name_mismatch(json.loads(json.dumps(base_manifest)))),
                     "alice/nvbad7.json", "corrupt or invalid")

        # 7. An outer hash mismatch on a recovery point member (same size, so
        # the manifest hash check, not the size check, is what refuses it).
        mismatch = json.loads(json.dumps(base_manifest))
        mismatch_parts = dict(parts)
        mismatched = inactive_of(mismatch)
        original = mismatch_parts[mismatched["member"]]
        mismatch_parts[mismatched["member"]] = bytes([original[0] ^ 0x01]) + original[1:]
        await refuse(repack({**mismatch_parts, BUNDLE_MANIFEST: json.dumps(mismatch).encode()}),
                     "alice/nvbad7.json", "SHA-256")

        # 8. More than 64 recovery points for one node.
        def too_many(manifest):
            existing = sum(
                1 for e in history_of(manifest) if e["node_id"] == 1
            )
            template = inactive_of(manifest)
            for index in range(existing, 65):
                name = f"20260101T000000Z-extra{index:02d}.tar"
                manifest["artifacts"].append({
                    **{k: v for k, v in template.items() if k != "active"},
                    "name": name,
                    "member": f"artifacts/1/nvram-recovery/points/{name}",
                })
        await refuse(retargeted_manifest(too_many), "alice/nvbad8.json", "64")
    finally:
        archive_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_bundle_import_activation_failure_cleans_all_published_workdirs(bundle_env, monkeypatch):
    fx = bundle_env
    fx.service.capture_nvram_recovery_point(fx.lab_data, 1, "one")
    before = sorted(p.name for p in fx.settings.TMP_DIR.iterdir())
    archive_path, _ = export_lab_bundle(
        fx.lab_path, fx.lab_data, service=fx.service, lab_file=fx.lab_file
    )
    try:
        def failing_activate(self, name):
            raise OSError("pointer write failed")
        monkeypatch.setattr(NvramRecoveryStore, "activate", failing_activate)

        with fx.open_session() as db, pytest.raises(LabBundleError, match="Could not publish"):
            await import_lab_bundle(
                archive_path, db=db, user=SimpleNamespace(username="alice"),
                destination_path="alice/nvram-activation-fails.json",
            )
        assert not (fx.settings.LABS_DIR / "alice" / "nvram-activation-fails.json").exists()
        # The import leaves no new runtime tree behind; only fixture residue.
        assert sorted(p.name for p in fx.settings.TMP_DIR.iterdir()) == before
        with fx.open_session() as db:
            rows = (await db.execute(select(LabMeta))).scalars().all()
            assert rows == []
    finally:
        archive_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_bundle_mapping_report_flags_drift_without_provenance_incompatibility(bundle_env):
    fx = bundle_env
    fx.service.capture_nvram_recovery_point(fx.lab_data, 1, "one")
    archive_path, _ = export_lab_bundle(
        fx.lab_path, fx.lab_data, service=fx.service, lab_file=fx.lab_file
    )
    try:
        with tarfile.open(archive_path, "r:gz") as src:
            parts = {m.name: src.extractfile(m).read() for m in src.getmembers()}
        lab_doc = json.loads(parts[BUNDLE_LAB])
        lab_doc["nodes"]["1"]["template"] = "linux"
        lab_bytes = json.dumps(lab_doc).encode()
        manifest = json.loads(parts[BUNDLE_MANIFEST])
        manifest["lab"]["sha256"] = hashlib.sha256(lab_bytes).hexdigest()
        variant = fx.settings.BASE_DATA_DIR / "nvram-drift.tar.gz"
        with tarfile.open(variant, "w:gz") as tf:
            members = {**parts, BUNDLE_LAB: lab_bytes,
                       BUNDLE_MANIFEST: json.dumps(manifest).encode()}
            for name, data in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))

        with fx.open_session() as db:
            result = await import_lab_bundle(
                variant, db=db, user=SimpleNamespace(username="alice"),
                destination_path="alice/nvram-drift.json",
            )
        mapping = next(node for node in result["node_mapping"] if node["node_id"] == 1)
        assert "nvram-recovery-point" in [item["kind"] for item in mapping["artifacts"]]
        assert mapping["warnings"] == [
            "template_changed:iol->linux", "template_does_not_declare_nvram_snapshot",
        ]
    finally:
        archive_path.unlink(missing_ok=True)
