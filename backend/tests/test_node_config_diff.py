# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Configuration source diffing (#767, task 3): pure comparisons.

Everything here is hermetic: sources are built in memory from verified
backup objects or plain file versions; no archive, disk, subprocess or
filesystem is involved.
"""

import hashlib
import json

import pytest

from app.services import node_config_diff as diff_module
from app.services.node_config_backup import (
    VerifiedBackup,
    VerifiedBackupFile,
)
from app.services.node_config_diff import (
    MAX_DIFF_INPUT_BYTES,
    MAX_DIFF_LINES,
    ConfigFileVersion,
    ConfigSource,
    diff_sources,
    verified_backup_source,
)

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
