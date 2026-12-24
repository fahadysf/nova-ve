# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Configuration source diffing (#767): pure comparisons and disk sources.

The pure half is hermetic: sources are built in memory from verified backup
objects or plain file versions. The disk-source half reuses the capture
suite's fixtures and fakes: guestfish is injected, no appliance or
hypervisor is required.
"""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import psutil
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import labs
from app.services import node_config_backup as engine_module
from app.services import node_config_diff as diff_module
from app.services.cluster.protocol import ClusterError
from app.services.node_config_backup import (
    ConfigBackupError,
    ConfigBackupFileSpec,
    ConfigBackupRecipe,
    VerifiedBackup,
    VerifiedBackupFile,
)
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.node_config_diff import (
    MAX_DIFF_INPUT_BYTES,
    MAX_DIFF_LINES,
    ConfigDiffEngine,
    ConfigFileVersion,
    ConfigSource,
    build_restore_review,
    diff_sources,
    verified_backup_source,
)
from app.services.template_service import TemplateService, invalidate_template_cache
from tests.test_node_config_backup import (  # noqa: F401
    RECIPE,
    FakeGuestfish,
    FakeQmpSession,
    _capture,
    _write_template,
    backup_env,
)

DISK_OLD = b"set interfaces ethernet eth0 address 'dhcp'\n"
DISK_NEW = b"set interfaces ethernet eth0 address '10.0.0.1/24'\n"


class ProvenanceGuestfish(FakeGuestfish):
    """A FakeGuestfish that also reports (fs, disk_path) provenance."""

    def extract(self, disk, image_format, files, staging_dir):
        extracted, _ = super().extract(disk, image_format, files, staging_dir)
        sources = {path: ("/dev/sda3", path) for path in extracted}
        return extracted, sources

LEFT_BOOT = b"set interfaces ethernet eth0 address 'dhcp'\n"
RIGHT_BOOT = b"set interfaces ethernet eth0 address '10.0.0.1/24'\n"
LEFT_JSON = b'{"system": {"host-name": "left"}}\n'
RIGHT_JSON = b'{"system": {"host-name": "right"}}\n'


def _version(path: str, payload: bytes, *, fs: str = "/dev/sda3", disk_path: str | None = None) -> ConfigFileVersion:
    return ConfigFileVersion(path=path, fs=fs, disk_path=disk_path or path, payload=payload)


def _source(files: dict[str, ConfigFileVersion], *, kind: str = "archive", identity=None) -> ConfigSource:
    return ConfigSource(
        kind=kind,
        identity=identity if identity is not None else {"archive": "20260101T000000Z-stopped.tar"},
        files=files,
    )


def _left_source() -> ConfigSource:
    return _source(
        {
            "/config/config.boot": _version("/config/config.boot", LEFT_BOOT),
            "/config/config.json": _version("/config/config.json", LEFT_JSON),
            "/config/legacy.cfg": _version("/config/legacy.cfg", b"legacy\n"),
        },
        identity={"archive": "20260101T000000Z-stopped.tar"},
    )


def _right_source() -> ConfigSource:
    return _source(
        {
            "/config/config.boot": _version("/config/config.boot", RIGHT_BOOT),
            "/config/config.json": _version("/config/config.json", LEFT_JSON),
            "/config/new.cfg": _version("/config/new.cfg", b"new\n"),
        },
        identity={"archive": "20260102T000000Z-running.tar"},
    )


def _verified_backup(
    name: str = "20260101T000000Z-stopped.tar",
    *,
    template: str = "vyos",
    image: str = "vyos-2026.11.20-0016-rolling-clean",
    method: str = "guestfish-ro",
    consistency: str = "stopped-clean",
    captured_at: str = "2026-01-01T00:00:00Z",
    files: dict[str, VerifiedBackupFile] | None = None,
) -> VerifiedBackup:
    manifest = {
        "version": 1,
        "lab": "lab-uuid",
        "node_id": 3,
        "node_name": "r1",
        "template": template,
        "image": image,
        "method": method,
        "consistency": consistency,
        "source_disk": "virtioa.qcow2",
        "captured_at": captured_at,
        "recipe": {"notes": "test", "files": [{"path": path} for path in (files or {})]},
        "files": [],
        "notes": [],
    }
    raw = json.dumps(manifest, sort_keys=True).encode("utf-8")
    return VerifiedBackup(
        name=name,
        manifest=manifest,
        manifest_sha256=hashlib.sha256(raw).hexdigest(),
        files=files or {},
    )


def _verified_file(path: str, payload: bytes, *, fs: str = "/dev/sda3", disk_path: str | None = None) -> VerifiedBackupFile:
    return VerifiedBackupFile(
        path=path,
        member=f"files/0/{path.rsplit('/', 1)[-1]}",
        fs=fs,
        disk_path=disk_path or path,
        payload=payload,
    )


def test_file_version_properties():
    version = _version("/config/config.boot", LEFT_BOOT)
    assert version.sha256 == hashlib.sha256(LEFT_BOOT).hexdigest()
    assert version.sha256 == version.sha256.lower()
    assert len(version.sha256) == 64
    assert version.size == len(LEFT_BOOT)


def test_statuses_cover_all_four_and_direction():
    result = diff_sources(_left_source(), _right_source())
    by_path = {entry["path"]: entry for entry in result["files"]}
    assert list(by_path) == sorted(by_path)
    assert by_path["/config/config.boot"]["status"] == "changed"
    assert by_path["/config/config.json"]["status"] == "unchanged"
    assert by_path["/config/legacy.cfg"]["status"] == "removed"
    assert by_path["/config/new.cfg"]["status"] == "added"
    # Direction: the left source is the baseline, its identity is reported.
    assert result["left"]["identity"] == {"archive": "20260101T000000Z-stopped.tar"}
    assert result["right"]["identity"] == {"archive": "20260102T000000Z-running.tar"}
    assert result["left"]["kind"] == "archive"
    assert result["right"]["kind"] == "archive"


def test_counts_have_all_four_keys():
    result = diff_sources(_left_source(), _right_source())
    assert result["counts"] == {"added": 1, "removed": 1, "changed": 1, "unchanged": 1}


def test_side_metadata_and_absent_sides():
    result = diff_sources(_left_source(), _right_source())
    by_path = {entry["path"]: entry for entry in result["files"]}
    changed = by_path["/config/config.boot"]
    assert changed["left"] == {
        "fs": "/dev/sda3",
        "disk_path": "/config/config.boot",
        "bytes": len(LEFT_BOOT),
        "sha256": hashlib.sha256(LEFT_BOOT).hexdigest(),
    }
    assert changed["right"]["sha256"] == hashlib.sha256(RIGHT_BOOT).hexdigest()
    assert changed["right"]["bytes"] == len(RIGHT_BOOT)
    added = by_path["/config/new.cfg"]
    assert added["left"] is None
    assert added["right"]["disk_path"] == "/config/new.cfg"
    removed = by_path["/config/legacy.cfg"]
    assert removed["left"]["bytes"] == len(b"legacy\n")
    assert removed["right"] is None
    unchanged = by_path["/config/config.json"]
    assert unchanged["left"]["sha256"] == unchanged["right"]["sha256"]


def test_digest_stable_for_equivalent_input_and_sensitive_to_metadata():
    first = diff_sources(_left_source(), _right_source())
    second = diff_sources(_left_source(), _right_source())
    assert first["diff_digest"] == second["diff_digest"]
    assert len(first["diff_digest"]) == 64

    right = _right_source()
    right.files["/config/config.json"] = _version("/config/config.json", b"other\n")
    assert diff_sources(_left_source(), right)["diff_digest"] != first["diff_digest"]

    provenance_changed = _right_source()
    provenance_changed.files["/config/config.json"] = _version(
        "/config/config.json", LEFT_JSON, disk_path="/boot/9/rw/config.json"
    )
    assert diff_sources(_left_source(), provenance_changed)["diff_digest"] != first["diff_digest"]

    identity_changed = _right_source()
    identity_changed.identity["archive"] = "20260103T000000Z-stopped.tar"
    assert diff_sources(_left_source(), identity_changed)["diff_digest"] != first["diff_digest"]


def test_digest_ignores_text_and_truncation_flags(monkeypatch):
    big = ("line-%d\n" % 7).encode() * (MAX_DIFF_INPUT_BYTES // 7 + 100)
    bigger = big + b"tail\n"
    left = _source({"/config/config.boot": _version("/config/config.boot", big)})
    right = _source({"/config/config.boot": _version("/config/config.boot", bigger)})
    bounded = diff_sources(left, right)
    entry = bounded["files"][0]
    assert entry["truncated"] is True

    monkeypatch.setattr(diff_module, "MAX_DIFF_INPUT_BYTES", len(bigger) + 16)
    monkeypatch.setattr(diff_module, "MAX_DIFF_LINES", 1_000_000)
    unbounded = diff_sources(left, right)
    assert unbounded["files"][0]["truncated"] is False
    assert unbounded["diff_digest"] == bounded["diff_digest"]


def test_text_change_carries_unified_diff():
    left = _source(
        {"/config/config.boot": _version("/config/config.boot", LEFT_BOOT, disk_path="/boot/1/rw/config.boot")}
    )
    right = _source(
        {"/config/config.boot": _version("/config/config.boot", RIGHT_BOOT, disk_path="/boot/2/rw/config.boot")}
    )
    entry = diff_sources(left, right)["files"][0]
    assert entry["text"] is True
    assert entry["truncated"] is False
    lines = entry["diff"].splitlines()
    assert lines[0] == "--- /boot/1/rw/config.boot"
    assert lines[1] == "+++ /boot/2/rw/config.boot"
    assert any(line.startswith("@@") for line in lines)
    assert "-set interfaces ethernet eth0 address 'dhcp'" in lines
    assert "+set interfaces ethernet eth0 address '10.0.0.1/24'" in lines


def test_invalid_utf8_is_binary_without_diff():
    left = _source({"/config/config.boot": _version("/config/config.boot", b"\xff\xfe\x00\x01")})
    right = _source({"/config/config.boot": _version("/config/config.boot", b"\xff\xfe\x00\x02")})
    entry = diff_sources(left, right)["files"][0]
    assert entry["status"] == "changed"
    assert entry["text"] is False
    assert entry["diff"] is None
    assert entry["truncated"] is False


def test_under_cap_invalid_utf8_is_binary_not_rewound():
    # b'\xf0\x9f' opens a 4-byte sequence that never completes: under the
    # byte cap this is genuinely malformed text, not a cap-cut tail, so it
    # must be labelled binary — never silently rewound to "abc".
    left = _source({"/config/config.boot": _version("/config/config.boot", b"abc\xf0\x9f")})
    right = _source({"/config/config.boot": _version("/config/config.boot", b"abc\xf0\x9f\x80\x80")})
    entry = diff_sources(left, right)["files"][0]
    assert entry["status"] == "changed"
    assert entry["text"] is False
    assert entry["diff"] is None
    assert entry["truncated"] is False


def test_diff_limited_to_two_hundred_lines_with_truncation_flag():
    left_payload = "".join(f"left-{index}\n" for index in range(300)).encode()
    right_payload = "".join(f"right-{index}\n" for index in range(300)).encode()
    left = _source({"/config/config.boot": _version("/config/config.boot", left_payload)})
    right = _source({"/config/config.boot": _version("/config/config.boot", right_payload)})
    entry = diff_sources(left, right)["files"][0]
    assert entry["text"] is True
    assert len(entry["diff"].splitlines()) == MAX_DIFF_LINES == 200
    assert entry["truncated"] is True


def test_input_bytes_bounded_and_multibyte_boundary_is_safe():
    left_payload = ("€left-%d\n" % 3).encode() * (MAX_DIFF_INPUT_BYTES // 10 + 200)
    right_payload = ("€right-%d\n" % 3).encode() * (MAX_DIFF_INPUT_BYTES // 10 + 200) + "€tail\n".encode()
    assert len(left_payload) > MAX_DIFF_INPUT_BYTES
    left = _source({"/config/config.boot": _version("/config/config.boot", left_payload)})
    right = _source({"/config/config.boot": _version("/config/config.boot", right_payload)})
    entry = diff_sources(left, right)["files"][0]
    assert entry["text"] is True
    assert entry["truncated"] is True
    assert len(entry["diff"].splitlines()) <= MAX_DIFF_LINES
    assert "\ufffd" not in entry["diff"]


def test_binary_change_still_reports_truncated_input():
    payload = b"\xff" * (MAX_DIFF_INPUT_BYTES + 8)
    left = _source({"/config/config.boot": _version("/config/config.boot", payload)})
    right = _source({"/config/config.boot": _version("/config/config.boot", payload + b"\xfe")})
    entry = diff_sources(left, right)["files"][0]
    assert entry["text"] is False
    assert entry["diff"] is None
    assert entry["truncated"] is True
    # Metadata reports the true size, not the bounded input.
    assert entry["right"]["bytes"] == len(payload) + 1


def test_added_removed_unchanged_carry_no_diff_fields():
    result = diff_sources(_left_source(), _right_source())
    by_path = {entry["path"]: entry for entry in result["files"]}
    for path in ("/config/legacy.cfg", "/config/new.cfg", "/config/config.json"):
        entry = by_path[path]
        assert "text" not in entry
        assert "diff" not in entry
        assert "truncated" not in entry


def test_verified_backup_source_converts_without_rereading():
    first = _verified_file("/config/config.boot", LEFT_BOOT)
    second = _verified_file(
        "/boot/9/rw/opt/vyatta/etc/config/config.boot",
        RIGHT_BOOT,
        disk_path="/boot/9/rw/opt/vyatta/etc/config/config.boot",
    )
    backup = _verified_backup(
        files={
            "/config/config.boot": first,
            "/boot/9/rw/opt/vyatta/etc/config/config.boot": second,
        }
    )
    source = verified_backup_source(backup)
    assert source.kind == "archive"
    assert source.identity == {
        "archive": "20260101T000000Z-stopped.tar",
        "manifest_sha256": backup.manifest_sha256,
        "template": "vyos",
        "image": "vyos-2026.11.20-0016-rolling-clean",
        "method": "guestfish-ro",
        "consistency": "stopped-clean",
        "captured_at": "2026-01-01T00:00:00Z",
    }
    version = source.files["/config/config.boot"]
    assert version.payload is first.payload
    assert version.fs == "/dev/sda3"
    assert version.sha256 == hashlib.sha256(LEFT_BOOT).hexdigest()
    assert set(source.files) == set(backup.files)


def test_frozen_dataclasses():
    version = _version("/config/config.boot", LEFT_BOOT)
    with pytest.raises(AttributeError):
        version.payload = b"other"
    source = _left_source()
    with pytest.raises(AttributeError):
        source.kind = "disk"


# ---------------------------------------------------------------------------
# Stopped-disk sources and runtime orchestration (#767, task 4)
# ---------------------------------------------------------------------------


def test_archive_against_archive_through_service(backup_env):
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    old = _capture(backup_env, FakeGuestfish({"/config/config.boot": DISK_OLD}))
    new = _capture(backup_env, FakeGuestfish({"/config/config.boot": DISK_NEW}))

    result = backup_env.service.diff_config_backups(
        backup_env.lab_data, 7, old["name"], new["name"]
    )

    assert result["left"]["kind"] == "archive"
    assert result["right"]["kind"] == "archive"
    assert result["left"]["identity"]["archive"] == old["name"]
    assert result["right"]["identity"]["archive"] == new["name"]
    assert result["counts"] == {"added": 0, "removed": 0, "changed": 1, "unchanged": 0}
    entry = result["files"][0]
    assert entry["path"] == "/config/config.boot"
    assert entry["status"] == "changed"
    assert "-set interfaces ethernet eth0 address 'dhcp'" in entry["diff"]
    assert "+set interfaces ethernet eth0 address '10.0.0.1/24'" in entry["diff"]


def test_archive_against_stopped_disk_uses_private_extraction(backup_env, monkeypatch):
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _capture(backup_env, FakeGuestfish({"/config/config.boot": DISK_OLD}))
    reader = ProvenanceGuestfish({"/config/config.boot": DISK_NEW})
    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine",
        lambda: ConfigDiffEngine(guestfish_runner=reader),
    )

    result = backup_env.service.diff_config_backups(
        backup_env.lab_data, 7, archive["name"], None
    )

    assert result["left"]["kind"] == "archive"
    assert result["right"]["kind"] == "disk"
    assert result["right"]["identity"] == {
        "source_disk": "virtioa.qcow2",
        "template": "vyos",
        "image": "vyos-sandbox",
        "consistency": "stopped-clean",
    }
    entry = result["files"][0]
    assert entry["path"] == "/config/config.boot"
    assert entry["status"] == "changed"
    assert entry["left"]["sha256"] == hashlib.sha256(DISK_OLD).hexdigest()
    assert entry["right"]["sha256"] == hashlib.sha256(DISK_NEW).hexdigest()
    assert entry["right"]["fs"] == "/dev/sda3"
    assert entry["right"]["disk_path"] == "/config/config.boot"
    # The stopped disk was read through the overlay, read-only, qcow2.
    assert reader.calls[0][0] == backup_env.work_dir / "virtioa.qcow2"
    assert reader.calls[0][1] == "qcow2"
    # The private staging directory is gone; no new archive was published.
    assert not reader.calls[0][3].exists()
    backups_dir = backup_env.work_dir / "config-backups"
    assert [path.name for path in backups_dir.iterdir()] == [archive["name"]]
    assert sorted(path.name for path in backup_env.work_dir.iterdir()) == [
        "config-backups",
        "virtioa.qcow2",
    ]


def test_disk_source_reports_fs_and_disk_path_provenance(backup_env):
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    reader = ProvenanceGuestfish({"/config/config.boot": DISK_OLD})

    source = ConfigDiffEngine(guestfish_runner=reader).disk_source(
        backup_env.lab_data["nodes"]["7"], backup_env.work_dir, RECIPE
    )

    assert source.kind == "disk"
    assert source.identity == {
        "source_disk": "virtioa.qcow2",
        "template": "vyos",
        "image": "vyos-sandbox",
        "consistency": "stopped-clean",
    }
    version = source.files["/config/config.boot"]
    assert version.payload == DISK_OLD
    assert version.fs == "/dev/sda3"
    assert version.disk_path == "/config/config.boot"
    # The optional recipe file absent from the disk stays absent.
    assert "/config/config.json" not in source.files
    assert not reader.calls[0][3].exists()


def test_disk_source_missing_required_file_raises_file_missing(backup_env):
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    engine = ConfigDiffEngine(guestfish_runner=FakeGuestfish({}))

    with pytest.raises(ConfigBackupError) as refused:
        engine.disk_source(
            backup_env.lab_data["nodes"]["7"], backup_env.work_dir, RECIPE
        )

    assert refused.value.reason == "file_missing"
    assert "/config/config.boot" in refused.value.message


def test_disk_source_falls_back_to_the_resolved_base_image(backup_env):
    image = backup_env.images_dir / "qemu" / "vyos-sandbox" / "hda.qcow2"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"base image")
    reader = ProvenanceGuestfish({"/config/config.boot": DISK_OLD})

    source = ConfigDiffEngine(guestfish_runner=reader).disk_source(
        backup_env.lab_data["nodes"]["7"], backup_env.work_dir, RECIPE
    )

    assert reader.calls[0][0] == image
    assert reader.calls[0][1] == "qcow2"
    assert source.identity["source_disk"] == "hda.qcow2"
    assert source.files["/config/config.boot"].payload == DISK_OLD


def test_disk_source_without_any_disk_refuses(backup_env):
    engine = ConfigDiffEngine(guestfish_runner=FakeGuestfish({}))

    with pytest.raises(ConfigBackupError) as refused:
        engine.disk_source(
            backup_env.lab_data["nodes"]["7"], backup_env.work_dir, RECIPE
        )

    assert refused.value.reason == "no_disk"


def test_running_node_is_refused_before_any_disk_read(backup_env, monkeypatch):
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _capture(backup_env, FakeGuestfish({"/config/config.boot": DISK_OLD}))
    process = psutil.Process()
    backup_env.service._registry[backup_env.service._key("lab-cfg", 7)] = {
        "lab_id": "lab-cfg",
        "node_id": 7,
        "kind": "qemu",
        "name": "vyos-7",
        "console": "telnet",
        "console_port": 12345,
        "pid": process.pid,
        "pid_create_time": process.create_time(),
        "work_dir": str(backup_env.work_dir),
        "qmp_socket": str(backup_env.work_dir / "qmp.sock"),
        "command": [],
        "started_at": 1.0,
    }
    built = []

    def forbidden():
        built.append(True)
        raise AssertionError("ConfigDiffEngine must not be built for a running node")

    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine", forbidden
    )

    with pytest.raises(ConfigBackupError) as refused:
        backup_env.service.diff_config_backups(
            backup_env.lab_data, 7, archive["name"], None
        )

    assert refused.value.reason == "node_running"
    assert refused.value.status == 409
    assert built == []


# ---------------------------------------------------------------------------
# The diff route (#767, task 5)
# ---------------------------------------------------------------------------


@pytest.fixture
def diff_api(backup_env, monkeypatch):
    """The labs router on a test app, with the backup lab written to disk."""
    (backup_env.settings.LABS_DIR / "cfg.json").write_text(json.dumps(backup_env.lab_data))
    app = FastAPI()
    app.include_router(labs.router)
    app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    app.dependency_overrides[labs.get_db] = lambda: None
    app.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="alice", role="admin", folder=""
    )
    monkeypatch.setattr(labs.audit_service, "record", AsyncMock())
    client = TestClient(app)
    yield SimpleNamespace(
        client=client,
        env=backup_env,
        url="/api/labs/cfg.json/nodes/7/config-backups/diff",
    )
    app.dependency_overrides.clear()


def test_route_diffs_two_published_archives(diff_api):
    (diff_api.env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    old = _capture(diff_api.env, FakeGuestfish({"/config/config.boot": DISK_OLD}))
    new = _capture(diff_api.env, FakeGuestfish({"/config/config.boot": DISK_NEW}))

    response = diff_api.client.post(
        diff_api.url, json={"left_archive": old["name"], "right_archive": new["name"]}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 200
    assert body["status"] == "success"
    data = body["data"]
    assert data["left"]["kind"] == "archive"
    assert data["right"]["kind"] == "archive"
    assert data["left"]["identity"]["archive"] == old["name"]
    assert data["right"]["identity"]["archive"] == new["name"]
    assert data["counts"] == {"added": 0, "removed": 0, "changed": 1, "unchanged": 0}
    entry = data["files"][0]
    assert entry["path"] == "/config/config.boot"
    assert "-set interfaces ethernet eth0 address 'dhcp'" in entry["diff"]
    assert "+set interfaces ethernet eth0 address '10.0.0.1/24'" in entry["diff"]
    # A read of config content records no audit event.
    assert labs.audit_service.record.call_count == 0


def test_route_diffs_against_the_stopped_disk_when_right_is_omitted(diff_api, monkeypatch):
    (diff_api.env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _capture(diff_api.env, FakeGuestfish({"/config/config.boot": DISK_OLD}))
    reader = ProvenanceGuestfish({"/config/config.boot": DISK_NEW})
    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine",
        lambda: ConfigDiffEngine(guestfish_runner=reader),
    )

    response = diff_api.client.post(diff_api.url, json={"left_archive": archive["name"]})

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["left"]["kind"] == "archive"
    assert data["right"]["kind"] == "disk"
    assert data["right"]["identity"]["source_disk"] == "virtioa.qcow2"
    entry = data["files"][0]
    assert entry["status"] == "changed"
    assert entry["left"]["sha256"] == hashlib.sha256(DISK_OLD).hexdigest()
    assert entry["right"]["sha256"] == hashlib.sha256(DISK_NEW).hexdigest()


def test_route_treats_an_explicit_null_right_archive_as_omitted(diff_api, monkeypatch):
    (diff_api.env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _capture(diff_api.env, FakeGuestfish({"/config/config.boot": DISK_OLD}))
    reader = ProvenanceGuestfish({"/config/config.boot": DISK_NEW})
    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine",
        lambda: ConfigDiffEngine(guestfish_runner=reader),
    )

    response = diff_api.client.post(
        diff_api.url, json={"left_archive": archive["name"], "right_archive": None}
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["right"]["kind"] == "disk"
    assert data["counts"]["changed"] == 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"left_archive": "20261213T123456Z-stopped.tar", "unexpected": True},
        {"left_archive": 7},
        {"left_archive": "../20261213T123456Z-stopped.tar"},
        {"left_archive": "config-backups/../../etc/passwd"},
        {"left_archive": "not-a-backup.tar"},
        {"left_archive": "20261213T123456Z-stopped.tar", "right_archive": "..\\evil.tar"},
        {"left_archive": "20261213T123456Z-stopped.tar", "right_archive": "not-a-backup.tar"},
    ],
)
def test_route_refuses_a_malformed_diff_request(diff_api, body):
    response = diff_api.client.post(diff_api.url, json=body)

    assert response.status_code == 422


def test_route_reports_a_missing_archive_with_its_typed_status(diff_api):
    (diff_api.env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _capture(diff_api.env, FakeGuestfish({"/config/config.boot": DISK_OLD}))

    response = diff_api.client.post(
        diff_api.url,
        json={"left_archive": archive["name"], "right_archive": "20260101T000000Z-stopped.tar"},
    )

    assert response.status_code == 404
    body = response.json()
    assert body["code"] == 404
    assert body["status"] == "fail"
    assert "20260101T000000Z-stopped.tar" in body["message"]


def test_route_refuses_a_running_node_before_reading_its_disk(diff_api):
    (diff_api.env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _capture(diff_api.env, FakeGuestfish({"/config/config.boot": DISK_OLD}))
    process = psutil.Process()
    diff_api.env.service._registry[diff_api.env.service._key("lab-cfg", 7)] = {
        "lab_id": "lab-cfg",
        "node_id": 7,
        "kind": "qemu",
        "name": "vyos-7",
        "console": "telnet",
        "console_port": 12345,
        "pid": process.pid,
        "pid_create_time": process.create_time(),
        "work_dir": str(diff_api.env.work_dir),
        "qmp_socket": str(diff_api.env.work_dir / "qmp.sock"),
        "command": [],
        "started_at": 1.0,
    }

    response = diff_api.client.post(diff_api.url, json={"left_archive": archive["name"]})

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == 409
    assert body["status"] == "fail"
    assert "Stop the node" in body["message"]


# ---------------------------------------------------------------------------
# Cluster placement: the whole diff runs on the compute agent (#767, task 5)
# ---------------------------------------------------------------------------


def _route_everywhere(monkeypatch, cluster):
    entry = {"lab_id": "lab-cfg", "node_id": 7, "revision": 4}
    monkeypatch.setattr(NodeRuntimeService, "_routed", lambda self, lab_data, node_id: entry)
    monkeypatch.setattr(NodeRuntimeService, "_cluster", staticmethod(lambda: cluster))
    return entry


def test_remote_diff_routes_to_the_agent_before_any_local_read(backup_env, monkeypatch):
    # No archives are published and the node has no disk: any local read
    # would refuse, so a result proves the query went to the compute agent.
    queries = []

    class FakeCluster:
        loaded = True

        def query(self, name, entry, **args):
            queries.append((name, dict(entry), args))
            return {
                "left": {"kind": "archive"},
                "right": {"kind": "disk"},
                "counts": {"added": 0, "removed": 0, "changed": 1, "unchanged": 0},
                "files": [],
                "diff_digest": "d" * 64,
            }

    entry = _route_everywhere(monkeypatch, FakeCluster())
    left = "20260101T000000Z-stopped.tar"

    for right in ("20260102T000000Z-stopped.tar", None):
        queries.clear()
        result = backup_env.service.diff_config_backups(backup_env.lab_data, 7, left, right)

        assert result["diff_digest"] == "d" * 64
        assert queries == [(
            "config_backup_diff", entry, {"left_archive": left, "right_archive": right}
        )]


def test_remote_diff_reports_the_agents_refusal_as_a_runtime_error(backup_env, monkeypatch):
    class FailingCluster:
        loaded = True

        def query(self, name, entry, **args):
            raise ClusterError("node_running", "Stop the node first.", status=409)

    _route_everywhere(monkeypatch, FailingCluster())

    with pytest.raises(NodeRuntimeError, match="Stop the node first"):
        backup_env.service.diff_config_backups(
            backup_env.lab_data, 7, "20260101T000000Z-stopped.tar"
        )


# ---------------------------------------------------------------------------
# Restore review (#767, task 6): preview exactly what a restore would change
# ---------------------------------------------------------------------------

DISK_SHARED = b'{"interfaces": {"eth0": {}}}\n'
DISK_EXTRA = b"extra archive config\n"
DISK_ONLY = b"never captured\n"

RESTORE_RECIPE = ConfigBackupRecipe(
    notes="Restore review",
    files=(
        ConfigBackupFileSpec(path="/config/config.boot"),
        ConfigBackupFileSpec(path="/config/config.json", optional=True),
        ConfigBackupFileSpec(path="/config/extra.cfg", optional=True),
        ConfigBackupFileSpec(path="/config/disk-only.cfg", optional=True),
    ),
)

RESTORE_NODE = {
    "id": 7,
    "name": "vyos-7",
    "type": "qemu",
    "template": "vyos",
    "image": "vyos-sandbox",
}

RESTORE_TEMPLATE = """\
type: qemu
name: Restore
description: test template for restore review
icon_type: router
cpu: 1
ram: 512
ethernet: 2
console_type: telnet
config_backup:
  notes: "Restore review"
  files:
    - path: /config/config.boot
    - path: /config/config.json
      optional: true
"""

DRIFTED_TEMPLATE = """\
type: qemu
name: Restore
description: test template whose recipe drifted
icon_type: router
cpu: 1
ram: 512
ethernet: 2
console_type: telnet
config_backup:
  notes: "Restore review (drifted)"
  files:
    - path: /config/config.boot
    - path: /config/config.json
      optional: true
    - path: /config/drifted.cfg
      optional: true
"""


def _restore_backup(
    files: dict[str, VerifiedBackupFile],
    *,
    recipe: ConfigBackupRecipe = RESTORE_RECIPE,
    node: dict | None = None,
    name: str = "20260101T000000Z-stopped.tar",
    consistency: str = "stopped-clean",
    method: str = "guestfish-ro",
) -> VerifiedBackup:
    node = dict(node or RESTORE_NODE)
    manifest = {
        "version": 1,
        "lab": "lab-uuid",
        "node_id": node["id"],
        "node_name": node["name"],
        "template": node["template"],
        "image": node["image"],
        "method": method,
        "consistency": consistency,
        "source_disk": "virtioa.qcow2",
        "captured_at": "2026-01-01T00:00:00Z",
        "recipe": recipe.as_declared(),
        "files": [
            {
                "path": entry.path,
                "member": entry.member,
                "bytes": entry.size,
                "sha256": entry.sha256,
                "fs": entry.fs,
                "disk_path": entry.disk_path,
            }
            for entry in files.values()
        ],
        "notes": [],
    }
    raw = json.dumps(manifest, sort_keys=True).encode("utf-8")
    return VerifiedBackup(
        name=name,
        manifest=manifest,
        manifest_sha256=hashlib.sha256(raw).hexdigest(),
        files=files,
    )


def _restore_files() -> dict[str, VerifiedBackupFile]:
    return {
        "/config/config.boot": _verified_file("/config/config.boot", DISK_NEW),
        "/config/config.json": _verified_file("/config/config.json", DISK_SHARED),
        "/config/extra.cfg": _verified_file("/config/extra.cfg", DISK_EXTRA),
    }


def _current_files() -> dict[str, bytes]:
    return {
        "/config/config.boot": DISK_OLD,
        "/config/config.json": DISK_SHARED,
        "/config/disk-only.cfg": DISK_ONLY,
    }


def _current_source(files: dict[str, bytes] | None = None) -> ConfigSource:
    return ConfigSource(
        kind="disk",
        identity={
            "source_disk": "virtioa.qcow2",
            "template": "vyos",
            "image": "vyos-sandbox",
            "consistency": "stopped-clean",
        },
        files={
            path: ConfigFileVersion(path=path, fs="/dev/sda3", disk_path=path, payload=payload)
            for path, payload in (files if files is not None else _current_files()).items()
        },
    )


def _assert_no_payloads_or_diffs(review: dict):
    """The review never carries payload bytes, line diffs or text flags."""
    def walk(value):
        if isinstance(value, dict):
            for key, child in value.items():
                assert key not in {"payload", "diff", "text", "truncated"}
                assert not isinstance(child, (bytes, bytearray))
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(review)
    blob = json.dumps(review)
    for payload in (DISK_OLD, DISK_NEW, DISK_SHARED, DISK_EXTRA, DISK_ONLY):
        assert payload.decode("utf-8") not in blob


def test_restore_review_covers_all_actions_and_never_deletes():
    review = build_restore_review(
        _current_source(), _restore_backup(_restore_files()), RESTORE_NODE, RESTORE_RECIPE,
        "lab-cfg",
    )

    by_path = {entry["path"]: entry for entry in review["files"]}
    assert list(by_path) == sorted(by_path)
    assert by_path["/config/config.boot"]["action"] == "replace"
    assert by_path["/config/config.json"]["action"] == "unchanged"
    assert by_path["/config/extra.cfg"]["action"] == "create"
    assert by_path["/config/disk-only.cfg"]["action"] == "disk_only"
    assert review["counts"] == {"create": 1, "replace": 1, "unchanged": 1, "disk_only": 1}
    for entry in review["files"]:
        assert entry["deletes"] is False
    assert {entry["action"] for entry in review["files"]}.isdisjoint({"delete", "remove"})


def test_restore_review_entries_carry_provenance_without_payloads():
    review = build_restore_review(
        _current_source(), _restore_backup(_restore_files()), RESTORE_NODE, RESTORE_RECIPE,
        "lab-cfg",
    )
    by_path = {entry["path"]: entry for entry in review["files"]}

    replaced = by_path["/config/config.boot"]
    assert replaced["current"] == {
        "fs": "/dev/sda3",
        "disk_path": "/config/config.boot",
        "bytes": len(DISK_OLD),
        "sha256": hashlib.sha256(DISK_OLD).hexdigest(),
    }
    assert replaced["archive"]["sha256"] == hashlib.sha256(DISK_NEW).hexdigest()
    assert replaced["archive"]["member"].startswith("files/")
    assert "member" not in replaced["current"]
    created = by_path["/config/extra.cfg"]
    assert created["current"] is None
    assert created["archive"]["bytes"] == len(DISK_EXTRA)
    disk_only = by_path["/config/disk-only.cfg"]
    assert disk_only["archive"] is None
    assert disk_only["current"]["sha256"] == hashlib.sha256(DISK_ONLY).hexdigest()

    _assert_no_payloads_or_diffs(review)


def test_restore_review_refuses_a_recipe_drift_even_when_acknowledged():
    backup = _restore_backup(_restore_files())
    drifted = ConfigBackupRecipe(notes="drifted", files=RESTORE_RECIPE.files)

    for acknowledge in (False, True):
        with pytest.raises(ConfigBackupError) as refused:
            build_restore_review(
                _current_source(), backup, RESTORE_NODE, drifted,
                "lab-cfg", acknowledge_mismatch=acknowledge,
            )
        assert refused.value.reason == "recipe_mismatch"
        assert refused.value.status == 422


def _mismatched_backup() -> VerifiedBackup:
    archived = dict(RESTORE_NODE)
    archived["template"] = "old-vyos"
    archived["image"] = "vyos-old"
    return _restore_backup(_restore_files(), node=archived)


def test_restore_review_reports_identity_mismatch_and_requires_acknowledgement():
    review = build_restore_review(
        _current_source(), _mismatched_backup(), RESTORE_NODE, RESTORE_RECIPE,
        "lab-cfg",
    )

    assert review["mismatches"] == [
        {"field": "template", "archive": "old-vyos", "current": "vyos"},
        {"field": "image", "archive": "vyos-old", "current": "vyos-sandbox"},
    ]
    assert review["acknowledgement_required"] is True
    assert review["executable"] is False
    assert review["review_digest"] is None


def test_restore_review_binds_acknowledgement_into_the_digest():
    acknowledged = build_restore_review(
        _current_source(), _mismatched_backup(), RESTORE_NODE, RESTORE_RECIPE,
        "lab-cfg", acknowledge_mismatch=True,
    )
    assert acknowledged["acknowledgement_required"] is False
    assert acknowledged["executable"] is True
    assert isinstance(acknowledged["review_digest"], str)
    assert len(acknowledged["review_digest"]) == 64

    clean = build_restore_review(
        _current_source(), _restore_backup(_restore_files()), RESTORE_NODE, RESTORE_RECIPE,
        "lab-cfg",
    )
    assert clean["mismatches"] == []
    assert clean["acknowledgement_required"] is False
    assert clean["executable"] is True
    assert acknowledged["review_digest"] != clean["review_digest"]


def test_restore_review_warns_about_crash_consistent_archives():
    crashy = _restore_backup(
        _restore_files(), consistency="crash-consistent", method="qmp-blockdev-backup"
    )
    review = build_restore_review(_current_source(), crashy, RESTORE_NODE, RESTORE_RECIPE, "lab-cfg")
    assert any("crash-consistent" in warning for warning in review["warnings"])

    clean = build_restore_review(
        _current_source(), _restore_backup(_restore_files()), RESTORE_NODE, RESTORE_RECIPE,
        "lab-cfg",
    )
    assert clean["warnings"] == []


def test_restore_review_summarizes_effects_and_counts():
    review = build_restore_review(
        _current_source(), _restore_backup(_restore_files()), RESTORE_NODE, RESTORE_RECIPE,
        "lab-cfg",
    )

    assert review["effects"]["requires_stopped"] is True
    assert "stopped" in review["effects"]["downtime"]
    summary = review["effects"]["summary"]
    assert "replace" in summary and "create" in summary and "disk-only" in summary
    assert review["counts"] == {"create": 1, "replace": 1, "unchanged": 1, "disk_only": 1}


def test_restore_review_digest_is_stable_and_sensitive():
    current = _current_source()
    backup = _restore_backup(_restore_files())
    first = build_restore_review(current, backup, RESTORE_NODE, RESTORE_RECIPE, "lab-cfg")
    second = build_restore_review(current, backup, RESTORE_NODE, RESTORE_RECIPE, "lab-cfg")
    assert first["review_digest"] == second["review_digest"]

    # An archive content change moves the digest.
    changed = dict(backup.files)
    changed["/config/config.json"] = _verified_file("/config/config.json", b"other\n")
    content = build_restore_review(current, _restore_backup(changed), RESTORE_NODE, RESTORE_RECIPE, "lab-cfg")
    assert content["review_digest"] != first["review_digest"]

    # So does an archive provenance change with the content held still.
    moved = dict(backup.files)
    moved["/config/config.json"] = _verified_file(
        "/config/config.json", DISK_SHARED, fs="/dev/sda4"
    )
    provenance = build_restore_review(current, _restore_backup(moved), RESTORE_NODE, RESTORE_RECIPE, "lab-cfg")
    assert provenance["review_digest"] != first["review_digest"]

    # So does a current-disk content or provenance change.
    disk_changed = _current_source({"/config/config.boot": DISK_NEW})
    assert build_restore_review(disk_changed, backup, RESTORE_NODE, RESTORE_RECIPE, "lab-cfg")["review_digest"] != first["review_digest"]
    disk_moved = _current_source()
    disk_moved.files["/config/config.boot"] = ConfigFileVersion(
        path="/config/config.boot", fs="/dev/sda3",
        disk_path="/boot/9/rw/config/config.boot", payload=DISK_OLD,
    )
    assert build_restore_review(disk_moved, backup, RESTORE_NODE, RESTORE_RECIPE, "lab-cfg")["review_digest"] != first["review_digest"]

    # So do the node identity, the archive identity and the recipe.
    renamed = dict(RESTORE_NODE, name="vyos-renamed")
    assert build_restore_review(current, backup, renamed, RESTORE_RECIPE, "lab-cfg")["review_digest"] != first["review_digest"]
    renamed_archive = _restore_backup(_restore_files(), name="20260102T000000Z-stopped.tar")
    assert build_restore_review(current, renamed_archive, RESTORE_NODE, RESTORE_RECIPE, "lab-cfg")["review_digest"] != first["review_digest"]
    other_recipe = ConfigBackupRecipe(notes="redeclared", files=RESTORE_RECIPE.files)
    redeclared = _restore_backup(_restore_files(), recipe=other_recipe)
    assert build_restore_review(current, redeclared, RESTORE_NODE, other_recipe, "lab-cfg")["review_digest"] != first["review_digest"]

    _assert_no_payloads_or_diffs(first)


def test_restore_review_digest_binds_the_current_lab():
    """The same node and archive in another lab must review differently."""
    current = _current_source()
    backup = _restore_backup(_restore_files())
    here = build_restore_review(current, backup, RESTORE_NODE, RESTORE_RECIPE, "lab-cfg")
    there = build_restore_review(current, backup, RESTORE_NODE, RESTORE_RECIPE, "lab-other")

    assert here["review_digest"] != there["review_digest"]
    assert there["executable"] is True and len(there["review_digest"]) == 64


def test_restore_review_digest_binds_the_source_disk_identity():
    """A base-image read vs an overlay read must review differently even
    when every per-file hash and provenance field is identical."""
    backup = _restore_backup(_restore_files())
    overlay = build_restore_review(
        _current_source(), backup, RESTORE_NODE, RESTORE_RECIPE, "lab-cfg"
    )
    base_files = _current_source()
    base_identity = dict(base_files.identity)
    base_identity["source_disk"] = "hda.qcow2"
    reread = ConfigSource(kind=base_files.kind, identity=base_identity, files=base_files.files)

    again = build_restore_review(reread, backup, RESTORE_NODE, RESTORE_RECIPE, "lab-cfg")

    assert again["review_digest"] != overlay["review_digest"]


def test_restore_review_ignores_a_gratuitous_acknowledgement():
    """Acknowledging a mismatch that does not exist binds nothing."""
    current = _current_source()
    backup = _restore_backup(_restore_files())
    plain = build_restore_review(current, backup, RESTORE_NODE, RESTORE_RECIPE, "lab-cfg")
    gratuitous = build_restore_review(
        current, backup, RESTORE_NODE, RESTORE_RECIPE, "lab-cfg",
        acknowledge_mismatch=True,
    )

    assert plain["mismatches"] == []
    assert gratuitous["mismatches"] == []
    assert gratuitous["acknowledged"] is False
    assert gratuitous["acknowledgement_required"] is False
    assert gratuitous["executable"] is True
    assert gratuitous["review_digest"] == plain["review_digest"]


# ---------------------------------------------------------------------------
# Runtime orchestration (#767, task 6): strict read, single disk, stopped node
# ---------------------------------------------------------------------------


def _prepare_restore_node(env) -> ConfigBackupRecipe:
    """A node whose template recipe matches what the tests capture."""
    _write_template(env.settings.TEMPLATES_DIR, "restore", RESTORE_TEMPLATE)
    invalidate_template_cache()
    node = env.lab_data["nodes"]["7"]
    node["template"] = "restore"
    return TemplateService().config_backup_recipe("qemu", "restore")


def _managed_extras(*slots: int) -> dict:
    return {
        "disks": {
            "version": 1,
            "mode": "multi" if len(slots) > 1 else "single",
            "attached": [
                {
                    "id": f"{index + 1:032d}",
                    "bus": "virtio",
                    "slot": slot,
                    "boot": index == 0,
                }
                for index, slot in enumerate(slots)
            ],
        }
    }


def _review_capture(env, recipe, payload=DISK_OLD, running=False, transport_factory=None):
    return _capture(
        env, FakeGuestfish({"/config/config.boot": payload}), recipe=recipe,
        running=running, transport_factory=transport_factory,
    )


def test_review_config_backup_restore_previews_without_writing(backup_env, monkeypatch):
    recipe = _prepare_restore_node(backup_env)
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _review_capture(backup_env, recipe)
    reader = ProvenanceGuestfish({"/config/config.boot": DISK_NEW})
    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine",
        lambda: ConfigDiffEngine(guestfish_runner=reader),
    )

    review = backup_env.service.review_config_backup_restore(
        backup_env.lab_data, 7, archive["name"]
    )

    assert review["executable"] is True
    assert review["acknowledgement_required"] is False
    assert len(review["review_digest"]) == 64
    entry = review["files"][0]
    assert entry["path"] == "/config/config.boot"
    assert entry["action"] == "replace"
    # The preview read the stopped disk read-only and published nothing.
    assert reader.calls[0][0] == backup_env.work_dir / "virtioa.qcow2"
    assert reader.calls[0][1] == "qcow2"
    assert not reader.calls[0][3].exists()
    backups_dir = backup_env.work_dir / "config-backups"
    assert [path.name for path in backups_dir.iterdir()] == [archive["name"]]
    _assert_no_payloads_or_diffs(review)


def test_review_config_backup_restore_accepts_a_managed_single_disk(backup_env, monkeypatch):
    recipe = _prepare_restore_node(backup_env)
    backup_env.lab_data["nodes"]["7"]["extras"] = _managed_extras(0)
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"overlay")
    archive = _review_capture(backup_env, recipe)
    reader = ProvenanceGuestfish({"/config/config.boot": DISK_NEW})
    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine",
        lambda: ConfigDiffEngine(guestfish_runner=reader),
    )

    review = backup_env.service.review_config_backup_restore(
        backup_env.lab_data, 7, archive["name"]
    )

    assert review["executable"] is True
    assert reader.calls[0][0] == overlay


def test_review_config_backup_restore_reads_the_base_image_without_an_overlay(backup_env, monkeypatch):
    recipe = _prepare_restore_node(backup_env)
    image = backup_env.images_dir / "qemu" / "vyos-sandbox" / "hda.qcow2"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"base image")
    archive = _review_capture(backup_env, recipe)
    reader = ProvenanceGuestfish({"/config/config.boot": DISK_NEW})
    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine",
        lambda: ConfigDiffEngine(guestfish_runner=reader),
    )

    review = backup_env.service.review_config_backup_restore(
        backup_env.lab_data, 7, archive["name"]
    )

    assert review["executable"] is True
    assert reader.calls[0][0] == image


def test_review_config_backup_restore_reports_a_managed_node_with_no_attached_disk(backup_env):
    recipe = _prepare_restore_node(backup_env)
    backup_env.lab_data["nodes"]["7"]["extras"] = _managed_extras()
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _review_capture(backup_env, recipe)

    with pytest.raises(ConfigBackupError) as refused:
        backup_env.service.review_config_backup_restore(
            backup_env.lab_data, 7, archive["name"]
        )

    assert refused.value.reason == "no_disk"


def test_review_config_backup_restore_refuses_a_managed_multi_disk_node(backup_env):
    recipe = _prepare_restore_node(backup_env)
    backup_env.lab_data["nodes"]["7"]["extras"] = _managed_extras(0, 1)
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"overlay")
    (backup_env.work_dir / "virtiob.qcow2").write_bytes(b"second")
    archive = _review_capture(backup_env, recipe)

    with pytest.raises(ConfigBackupError) as refused:
        backup_env.service.review_config_backup_restore(
            backup_env.lab_data, 7, archive["name"]
        )

    assert refused.value.reason == "multi_disk_unsupported"
    assert refused.value.status == 422


def test_review_config_backup_restore_refuses_a_legacy_multi_disk_image(backup_env):
    recipe = _prepare_restore_node(backup_env)
    image_dir = backup_env.images_dir / "qemu" / "vyos-sandbox"
    image_dir.mkdir(parents=True)
    (image_dir / "virtioa.qcow2").write_bytes(b"first")
    (image_dir / "virtiob.qcow2").write_bytes(b"second")
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _review_capture(backup_env, recipe)

    with pytest.raises(ConfigBackupError) as refused:
        backup_env.service.review_config_backup_restore(
            backup_env.lab_data, 7, archive["name"]
        )

    assert refused.value.reason == "multi_disk_unsupported"
    assert refused.value.status == 422


def test_review_config_backup_restore_refuses_a_recipe_drift(backup_env, monkeypatch):
    recipe = _prepare_restore_node(backup_env)
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _review_capture(backup_env, recipe)
    _write_template(backup_env.settings.TEMPLATES_DIR, "restore", DRIFTED_TEMPLATE)
    invalidate_template_cache()
    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine",
        lambda: ConfigDiffEngine(guestfish_runner=FakeGuestfish({"/config/config.boot": DISK_OLD})),
    )

    with pytest.raises(ConfigBackupError) as refused:
        backup_env.service.review_config_backup_restore(
            backup_env.lab_data, 7, archive["name"]
        )

    assert refused.value.reason == "recipe_mismatch"
    assert refused.value.status == 422


def test_review_config_backup_restore_requires_acknowledgement_for_an_identity_mismatch(
    backup_env, monkeypatch,
):
    recipe = _prepare_restore_node(backup_env)
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _review_capture(backup_env, recipe)
    backup_env.lab_data["nodes"]["7"]["image"] = "vyos-replaced"
    reader = ProvenanceGuestfish({"/config/config.boot": DISK_OLD})
    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine",
        lambda: ConfigDiffEngine(guestfish_runner=reader),
    )

    preview = backup_env.service.review_config_backup_restore(
        backup_env.lab_data, 7, archive["name"]
    )
    assert preview["acknowledgement_required"] is True
    assert preview["executable"] is False
    assert preview["review_digest"] is None

    acknowledged = backup_env.service.review_config_backup_restore(
        backup_env.lab_data, 7, archive["name"], acknowledge_mismatch=True
    )
    assert acknowledged["executable"] is True
    assert len(acknowledged["review_digest"]) == 64


def test_review_config_backup_restore_refuses_a_running_node_before_reading_the_disk(
    backup_env, monkeypatch,
):
    recipe = _prepare_restore_node(backup_env)
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _review_capture(backup_env, recipe)
    process = psutil.Process()
    backup_env.service._registry[backup_env.service._key("lab-cfg", 7)] = {
        "lab_id": "lab-cfg",
        "node_id": 7,
        "kind": "qemu",
        "name": "vyos-7",
        "console": "telnet",
        "console_port": 12345,
        "pid": process.pid,
        "pid_create_time": process.create_time(),
        "work_dir": str(backup_env.work_dir),
        "qmp_socket": str(backup_env.work_dir / "qmp.sock"),
        "command": [],
        "started_at": 1.0,
    }
    built = []

    def forbidden():
        built.append(True)
        raise AssertionError("ConfigDiffEngine must not be built for a running node")

    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine", forbidden
    )

    with pytest.raises(ConfigBackupError) as refused:
        backup_env.service.review_config_backup_restore(
            backup_env.lab_data, 7, archive["name"]
        )

    assert refused.value.reason == "node_running"
    assert refused.value.status == 409
    assert built == []


def test_review_config_backup_restore_reports_a_missing_archive(backup_env):
    recipe = _prepare_restore_node(backup_env)
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")

    with pytest.raises(ConfigBackupError) as refused:
        backup_env.service.review_config_backup_restore(
            backup_env.lab_data, 7, "20260101T000000Z-stopped.tar"
        )

    assert refused.value.reason == "backup_not_found"
    assert refused.value.status == 404


def test_review_config_backup_restore_reports_a_legacy_node_with_no_media(backup_env):
    """A legacy node whose overlay and image are both gone is a ``no_disk``."""
    recipe = _prepare_restore_node(backup_env)
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"overlay")
    archive = _review_capture(backup_env, recipe)
    overlay.unlink()

    with pytest.raises(ConfigBackupError) as refused:
        backup_env.service.review_config_backup_restore(
            backup_env.lab_data, 7, archive["name"]
        )

    assert refused.value.reason == "no_disk"


def test_remote_restore_review_routes_to_the_agent_before_any_local_read(backup_env, monkeypatch):
    # No archives are published and the node has no disk: any local read
    # would refuse, so a result proves the query went to the compute agent.
    queries = []
    review = {
        "archive": {"name": "20260101T000000Z-stopped.tar", "manifest_sha256": "b" * 64},
        "executable": True,
        "counts": {"create": 0, "replace": 1, "unchanged": 0, "disk_only": 0},
        "files": [
            {
                "path": "/config/config.boot",
                "action": "replace",
                "current_sha256": "e" * 64,
                "archive_sha256": "d" * 64,
            }
        ],
        "review_digest": "c" * 64,
    }

    class FakeCluster:
        loaded = True

        def query(self, name, entry, **args):
            queries.append((name, dict(entry), args))
            return dict(review)

    entry = _route_everywhere(monkeypatch, FakeCluster())

    result = backup_env.service.review_config_backup_restore(
        backup_env.lab_data, 7, "20260101T000000Z-stopped.tar", acknowledge_mismatch=True
    )

    assert result == review
    assert queries == [(
        "config_backup_restore_review", entry,
        {"archive_name": "20260101T000000Z-stopped.tar", "acknowledge_mismatch": True},
    )]


def test_remote_restore_review_translates_the_agents_refusal_with_reason_and_status(
    backup_env, monkeypatch
):
    class FailingCluster:
        loaded = True

        def query(self, name, entry, **args):
            raise ClusterError("node_running", "Stop the node first.", status=409)

    _route_everywhere(monkeypatch, FailingCluster())

    with pytest.raises(ConfigBackupError) as caught:
        backup_env.service.review_config_backup_restore(
            backup_env.lab_data, 7, "20260101T000000Z-stopped.tar"
        )

    assert caught.value.reason == "node_running"
    assert caught.value.status == 409
    assert caught.value.message == "Stop the node first."


# ---------------------------------------------------------------------------
# The restore-review route (#767, task 6)
# ---------------------------------------------------------------------------


@pytest.fixture
def restore_api(backup_env, monkeypatch):
    """The labs router on a test app, with the backup lab written to disk."""
    (backup_env.settings.LABS_DIR / "cfg.json").write_text(json.dumps(backup_env.lab_data))
    app = FastAPI()
    app.include_router(labs.router)
    app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    app.dependency_overrides[labs.get_db] = lambda: None
    app.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="alice", role="admin", folder=""
    )
    monkeypatch.setattr(labs.audit_service, "record", AsyncMock())
    client = TestClient(app)
    yield SimpleNamespace(
        client=client,
        env=backup_env,
        url="/api/labs/cfg.json/nodes/7/config-backups",
    )
    app.dependency_overrides.clear()


def _rewrite_lab(env):
    (env.settings.LABS_DIR / "cfg.json").write_text(json.dumps(env.lab_data))


def test_route_restore_review_previews_without_audit(restore_api, monkeypatch):
    env = restore_api.env
    recipe = _prepare_restore_node(env)
    _rewrite_lab(env)
    (env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _review_capture(env, recipe)
    reader = ProvenanceGuestfish({"/config/config.boot": DISK_NEW})
    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine",
        lambda: ConfigDiffEngine(guestfish_runner=reader),
    )

    response = restore_api.client.post(
        f"{restore_api.url}/{archive['name']}/restore-review", json={}
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["code"], body["status"]) == (200, "success")
    data = body["data"]
    assert data["executable"] is True
    assert data["acknowledgement_required"] is False
    assert len(data["review_digest"]) == 64
    entry = data["files"][0]
    assert entry["path"] == "/config/config.boot"
    assert entry["action"] == "replace"
    # A preview of secret-bearing config content records no audit event.
    assert labs.audit_service.record.call_count == 0
    _assert_no_payloads_or_diffs(data)


def test_route_restore_review_reports_mismatch_and_honours_acknowledgement(
    restore_api, monkeypatch,
):
    env = restore_api.env
    recipe = _prepare_restore_node(env)
    (env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _review_capture(env, recipe)
    env.lab_data["nodes"]["7"]["image"] = "vyos-replaced"
    _rewrite_lab(env)
    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine",
        lambda: ConfigDiffEngine(
            guestfish_runner=ProvenanceGuestfish({"/config/config.boot": DISK_OLD})
        ),
    )

    response = restore_api.client.post(
        f"{restore_api.url}/{archive['name']}/restore-review", json={}
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["mismatches"] == [
        {"field": "image", "archive": "vyos-sandbox", "current": "vyos-replaced"}
    ]
    assert data["acknowledgement_required"] is True
    assert data["executable"] is False
    assert data["review_digest"] is None
    # The preview still succeeded: the mismatch gates execution, not review.
    assert len(data["files"]) == 1

    response = restore_api.client.post(
        f"{restore_api.url}/{archive['name']}/restore-review",
        json={"acknowledge_mismatch": True},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["executable"] is True
    assert len(data["review_digest"]) == 64


def test_route_restore_review_reports_a_remote_refusal_identically_to_a_local_one(
    restore_api, monkeypatch
):
    """The cluster hop must not flatten a typed refusal: same status and
    machine-readable reason as the local preview produces."""
    class FailingCluster:
        loaded = True

        def query(self, name, entry, **args):
            raise ClusterError("node_running", "Stop the node first.", status=409)

    _route_everywhere(monkeypatch, FailingCluster())

    response = restore_api.client.post(
        f"{restore_api.url}/20260101T000000Z-stopped.tar/restore-review", json={}
    )

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == 409
    assert body["status"] == "fail"
    assert body["reason"] == "node_running"
    assert body["message"] == "Stop the node first."


def test_route_restore_review_warns_for_a_crash_consistent_archive(restore_api, monkeypatch):
    env = restore_api.env
    recipe = _prepare_restore_node(env)
    _rewrite_lab(env)
    (env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    monkeypatch.setattr(engine_module, "_sleep", lambda seconds: None)
    overlay = env.work_dir / "virtioa.qcow2"
    transport = FakeQmpSession(overlay, statuses=("running", "concluded"))
    archive = _review_capture(env, recipe, running=True, transport_factory=lambda _p: transport)
    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigDiffEngine",
        lambda: ConfigDiffEngine(
            guestfish_runner=ProvenanceGuestfish({"/config/config.boot": DISK_OLD})
        ),
    )

    response = restore_api.client.post(
        f"{restore_api.url}/{archive['name']}/restore-review", json={}
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["archive"]["consistency"] == "crash-consistent"
    assert any("crash-consistent" in warning for warning in data["warnings"])


@pytest.mark.parametrize(
    "body",
    [
        {"acknowledge_mismatch": "maybe"},
        {"acknowledge_mismatch": None},
        {"unexpected": True},
    ],
)
def test_route_restore_review_refuses_a_malformed_body(restore_api, body):
    response = restore_api.client.post(
        f"{restore_api.url}/20260101T000000Z-stopped.tar/restore-review", json=body
    )

    assert response.status_code == 422


def test_route_restore_review_validates_the_archive_name(restore_api):
    response = restore_api.client.post(
        f"{restore_api.url}/not-a-backup.tar/restore-review", json={}
    )

    assert response.status_code == 400
    body = response.json()
    assert body["code"] == 400
    assert body["status"] == "fail"


def test_route_restore_review_reports_a_missing_archive(restore_api):
    env = restore_api.env
    recipe = _prepare_restore_node(env)
    (env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")

    response = restore_api.client.post(
        f"{restore_api.url}/20260101T000000Z-stopped.tar/restore-review", json={}
    )

    assert response.status_code == 404
    body = response.json()
    assert body["code"] == 404
    assert body["status"] == "fail"
    assert "20260101T000000Z-stopped.tar" in body["message"]


def test_route_restore_review_refuses_a_running_node(restore_api):
    env = restore_api.env
    recipe = _prepare_restore_node(env)
    _rewrite_lab(env)
    (env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    archive = _review_capture(env, recipe)
    process = psutil.Process()
    env.service._registry[env.service._key("lab-cfg", 7)] = {
        "lab_id": "lab-cfg",
        "node_id": 7,
        "kind": "qemu",
        "name": "vyos-7",
        "console": "telnet",
        "console_port": 12345,
        "pid": process.pid,
        "pid_create_time": process.create_time(),
        "work_dir": str(env.work_dir),
        "qmp_socket": str(env.work_dir / "qmp.sock"),
        "command": [],
        "started_at": 1.0,
    }

    response = restore_api.client.post(
        f"{restore_api.url}/{archive['name']}/restore-review", json={}
    )

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == 409
    assert body["status"] == "fail"
    assert "Stop the node" in body["message"]
