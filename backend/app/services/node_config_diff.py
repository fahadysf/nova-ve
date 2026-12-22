# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Configuration source diffing (#767, task 3).

A *source* is one snapshot of a node's declared configuration files: either
a verified backup archive (:func:`verified_backup_source`) or, in a later
task, a stopped node's disk. :func:`diff_sources` compares two sources and
reports every recipe path as ``added`` / ``removed`` / ``changed`` /
``unchanged`` with the per-file provenance (filesystem device, path on the
disk, byte count, SHA-256) and, for changed text files, a bounded unified
diff.

Everything here is pure: no subprocess, no filesystem, no network. Payload
bytes never reach logs — only counts, paths, digests and provenance are
produced.
"""

from __future__ import annotations

import difflib
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from app.services.node_config_backup import VerifiedBackup

__all__ = [
    "MAX_DIFF_INPUT_BYTES",
    "MAX_DIFF_LINES",
    "ConfigFileVersion",
    "ConfigSource",
    "diff_sources",
    "verified_backup_source",
]

#: One side of a text diff is decoded from at most this many payload bytes;
#: larger inputs are cut at a UTF-8 sequence boundary and flagged truncated.
MAX_DIFF_INPUT_BYTES = 64 * 1024
#: A changed file's unified diff carries at most this many lines.
MAX_DIFF_LINES = 200


@dataclass(frozen=True)
class ConfigFileVersion:
    """One configuration file as captured by a source.

    ``path`` is the declared recipe path, ``fs`` the disk filesystem device
    that held the file and ``disk_path`` the path inside that filesystem.
    ``payload`` is the verified content.
    """

    path: str
    fs: str
    disk_path: str
    payload: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.payload).hexdigest()

    @property
    def size(self) -> int:
        return len(self.payload)


@dataclass(frozen=True)
class ConfigSource:
    """One comparable snapshot of a node's declared configuration files.

    ``kind`` names where the snapshot came from (``archive`` today, a
    stopped disk later); ``identity`` carries the summary fields that make
    a diff self-describing (archive name, manifest digest, template, image,
    method, consistency, capture stamp). ``files`` is keyed by the declared
    recipe path.
    """

    kind: str
    identity: dict[str, Any]
    files: dict[str, ConfigFileVersion]


def verified_backup_source(backup: VerifiedBackup) -> ConfigSource:
    """Adapt a fully verified backup archive into a comparable source.

    The conversion is in-memory: payloads move from the verified file
    records as-is — the archive is never re-opened or re-hashed.
    """
    manifest = backup.manifest
    return ConfigSource(
        kind="archive",
        identity={
            "archive": backup.name,
            "manifest_sha256": backup.manifest_sha256,
            "template": manifest.get("template"),
            "image": manifest.get("image"),
            "method": manifest.get("method"),
            "consistency": manifest.get("consistency"),
            "captured_at": manifest.get("captured_at"),
        },
        files={
            path: ConfigFileVersion(
                path=entry.path,
                fs=entry.fs,
                disk_path=entry.disk_path,
                payload=entry.payload,
            )
            for path, entry in backup.files.items()
        },
    )


def _side_metadata(version: ConfigFileVersion | None) -> dict[str, Any] | None:
    if version is None:
        return None
    return {
        "fs": version.fs,
        "disk_path": version.disk_path,
        "bytes": version.size,
        "sha256": version.sha256,
    }


def _decode_bounded(payload: bytes, limit: int) -> tuple[str | None, bool]:
    """Strictly decode at most ``limit`` bytes of ``payload``.

    Returns ``(text, truncated)``; ``text`` is ``None`` when the bytes are
    not valid UTF-8 (a binary file, never diffable as text). A cut landing
    mid-sequence is rewound to the last complete UTF-8 sequence — the
    result never contains replacement characters.
    """
    truncated = len(payload) > limit
    data = payload[:limit]
    while True:
        try:
            return data.decode("utf-8"), truncated
        except UnicodeDecodeError as exc:
            if exc.reason == "unexpected end of data" and truncated:
                # The byte cap split a multibyte sequence: drop the partial
                # tail and decode again. Under the cap an unfinished
                # sequence is genuinely malformed text, not a cut tail.
                data = data[: exc.start]
                continue
            return None, truncated


def _unified_diff(left: ConfigFileVersion, right: ConfigFileVersion) -> dict[str, Any]:
    """The bounded text diff for one changed file, plus its flags."""
    left_text, left_cut = _decode_bounded(left.payload, MAX_DIFF_INPUT_BYTES)
    right_text, right_cut = _decode_bounded(right.payload, MAX_DIFF_INPUT_BYTES)
    truncated = left_cut or right_cut
    if left_text is None or right_text is None:
        return {"text": False, "diff": None, "truncated": truncated}
    lines = list(
        difflib.unified_diff(
            left_text.splitlines(),
            right_text.splitlines(),
            fromfile=left.disk_path,
            tofile=right.disk_path,
            lineterm="",
        )
    )
    if len(lines) > MAX_DIFF_LINES:
        lines = lines[:MAX_DIFF_LINES]
        truncated = True
    return {"text": True, "diff": "\n".join(lines), "truncated": truncated}


def _diff_digest(
    left: ConfigSource,
    right: ConfigSource,
    entries: list[dict[str, Any]],
) -> str:
    """The canonical digest of a diff result.

    Covers both source identities and, per file, the path, status and the
    side metadata (provenance, size, content hash). Text diff lines and the
    bounded/truncated flags are excluded: two diffs over the same metadata
    digest the same no matter how the text happened to be bounded.
    """
    canonical = {
        "left": {"kind": left.kind, "identity": left.identity},
        "right": {"kind": right.kind, "identity": right.identity},
        "files": [
            {
                "path": entry["path"],
                "status": entry["status"],
                "left": entry["left"],
                "right": entry["right"],
            }
            for entry in entries
        ],
    }
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def diff_sources(left: ConfigSource, right: ConfigSource) -> dict[str, Any]:
    """Compare ``right`` (candidate) against ``left`` (baseline).

    Every recipe path present in either source appears exactly once, in
    sorted order: ``added`` (right only), ``removed`` (left only),
    ``changed`` (both, different content digest) or ``unchanged`` (both,
    same digest). Changed entries additionally carry ``text`` (whether both
    payloads decoded as strict UTF-8), ``diff`` (a bounded unified diff,
    headered with each side's disk path) and ``truncated`` (whether an
    input byte cap or the line cap bounded what was shown). Side metadata
    reports the true size and digest regardless of diff bounds.

    The result's ``diff_digest`` canonicalizes the source identities and
    per-file status/path/provenance/size/content-hash metadata, so it is
    stable across equivalent runs and moves with any content or provenance
    change.
    """
    entries: list[dict[str, Any]] = []
    counts = {"added": 0, "removed": 0, "changed": 0, "unchanged": 0}
    for path in sorted(set(left.files) | set(right.files)):
        left_version = left.files.get(path)
        right_version = right.files.get(path)
        if left_version is None:
            status = "added"
        elif right_version is None:
            status = "removed"
        elif left_version.sha256 != right_version.sha256:
            status = "changed"
        else:
            status = "unchanged"
        counts[status] += 1
        entry: dict[str, Any] = {
            "path": path,
            "status": status,
            "left": _side_metadata(left_version),
            "right": _side_metadata(right_version),
        }
        if status == "changed":
            assert left_version is not None and right_version is not None
            entry.update(_unified_diff(left_version, right_version))
        entries.append(entry)
    return {
        "left": {"kind": left.kind, "identity": left.identity},
        "right": {"kind": right.kind, "identity": right.identity},
        "counts": counts,
        "files": entries,
        "diff_digest": _diff_digest(left, right, entries),
    }
