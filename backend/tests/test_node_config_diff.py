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
from app.services import node_config_diff as diff_module
from app.services.cluster.protocol import ClusterError
from app.services.node_config_backup import (
    ConfigBackupError,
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
    diff_sources,
    verified_backup_source,
)
from tests.test_node_config_backup import (  # noqa: F401
    RECIPE,
    FakeGuestfish,
    _capture,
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
