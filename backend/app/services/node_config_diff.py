# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Configuration source diffing (#767).

A *source* is one snapshot of a node's declared configuration files: either
a verified backup archive (:func:`verified_backup_source`) or a stopped
node's disk, read read-only by :class:`ConfigDiffEngine`.
:func:`diff_sources` compares two sources and reports every recipe path as
``added`` / ``removed`` / ``changed`` / ``unchanged`` with the per-file
provenance (filesystem device, path on the disk, byte count, SHA-256) and,
for changed text files, a bounded unified diff.

The pure half of this module touches nothing: no subprocess, no filesystem,
no network. The disk half extracts into a private temporary directory and
never publishes an archive. Payload bytes never reach logs — only counts,
paths, digests and provenance are produced.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.services.node_config_backup import (
    _OVERLAY_NAME,
    ConfigBackupError,
    ConfigBackupRecipe,
    GuestfishProcessRunner,
    GuestfishRunner,
    VerifiedBackup,
    VerifiedBackupFile,
    _node_boot_disk,
    _resolve_node_image,
)

__all__ = [
    "MAX_DIFF_INPUT_BYTES",
    "MAX_DIFF_LINES",
    "ConfigDiffEngine",
    "ConfigFileVersion",
    "ConfigSource",
    "build_restore_review",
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

    ``kind`` names where the snapshot came from (``archive`` or a stopped
    node's ``disk``); ``identity`` carries the summary fields that make a
    diff self-describing (archive name, manifest digest, template, image,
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


# ---------------------------------------------------------------------------
# Stopped-disk sources (task 4): read-only extraction, no published archive
# ---------------------------------------------------------------------------


class ConfigDiffEngine:
    """Build a comparable source from a stopped node's effective disk (#767).

    The disk resolution mirrors the stopped half of
    :meth:`ConfigBackupEngine.capture` exactly: the #701 boot overlay when it
    exists, else the node's resolved base image, else a ``no_disk`` refusal.
    ``guestfish_runner`` (a :class:`GuestfishRunner`) is injectable for
    tests; unlike capture, nothing is ever tarred or published — the
    extraction lands in a private temporary directory that is removed on
    every outcome.
    """

    def __init__(self, guestfish_runner: GuestfishRunner | None = None) -> None:
        self._guestfish = guestfish_runner or GuestfishProcessRunner()

    def disk_source(
        self,
        node: dict[str, Any],
        work_dir: Path,
        recipe: ConfigBackupRecipe,
    ) -> ConfigSource:
        """Read the node's declared configuration files off its stopped disk.

        Returns a ``kind="disk"`` source whose identity names the disk the
        files were read from, the node's template/image and the
        ``stopped-clean`` consistency label. A required recipe file missing
        from the disk raises the existing ``file_missing`` refusal; a
        missing optional one simply stays absent.
        """
        overlay = _node_boot_disk(node, work_dir) or work_dir / _OVERLAY_NAME
        image = _resolve_node_image(node)
        if overlay.is_file():
            disk, source_disk = overlay, overlay.name
        elif image is not None and image.is_file():
            disk, source_disk = image, image.name
        else:
            raise ConfigBackupError(
                "no_disk", "The node has no disk to read its configuration from."
            )

        files: dict[str, ConfigFileVersion] = {}
        with tempfile.TemporaryDirectory(prefix=".config-diff-") as staging:
            extracted, sources = self._guestfish.extract(
                disk, "qcow2", recipe.files, Path(staging)
            )
            for spec in recipe.files:
                host_path = extracted.get(spec.path)
                if host_path is None:
                    if spec.optional:
                        continue
                    raise ConfigBackupError(
                        "file_missing",
                        f"The required configuration file {spec.path} was not "
                        "found on the node's disk.",
                    )
                # Provenance: which filesystem of the disk held the file,
                # and the path inside it (wildcards resolved). Informational
                # — a runner that cannot know reports ("unknown", "").
                fs, disk_path = sources.get(spec.path, ("unknown", ""))
                files[spec.path] = ConfigFileVersion(
                    path=spec.path,
                    fs=fs,
                    disk_path=disk_path,
                    payload=host_path.read_bytes(),
                )
        return ConfigSource(
            kind="disk",
            identity={
                "source_disk": source_disk,
                "template": node.get("template"),
                "image": node.get("image"),
                "consistency": "stopped-clean",
            },
            files=files,
        )


# ---------------------------------------------------------------------------
# Restore review (task 6): preview exactly what a restore would change
# ---------------------------------------------------------------------------

#: The one warning a crash-consistent archive always carries into a review.
_CRASH_WARNING = (
    "This archive is crash-consistent: it was copied from a running node "
    "without quiescing the guest, so its files may not reflect a clean "
    "shutdown state."
)
#: The effect summary every review carries: restore writes a stopped disk.
_DOWNTIME_EFFECT = (
    "The node must stay stopped while the restore writes its configuration; "
    "plan for node downtime."
)


def _archive_side(entry: VerifiedBackupFile | None) -> dict[str, Any] | None:
    """The archive side of a review entry: provenance plus its member name."""
    if entry is None:
        return None
    return {
        "fs": entry.fs,
        "disk_path": entry.disk_path,
        "bytes": entry.size,
        "sha256": entry.sha256,
        "member": entry.member,
    }


def _restore_review_digest(
    lab_id: str,
    node: dict[str, Any],
    archive: VerifiedBackup,
    recipe: ConfigBackupRecipe,
    acknowledged: bool,
    entries: list[dict[str, Any]],
    current: ConfigSource,
) -> str:
    """The canonical digest of an executable restore review.

    Binds the current lab identity, the current source's kind and identity
    (which disk the baseline was read from), the node identity, the node's
    current template/image, the archive name and raw manifest digest, the
    current recipe, the acknowledgement, and every action with its exact
    current/archive target/path/hash metadata — so any content, provenance,
    identity or acknowledgement change yields a different digest. No payload
    or diff text is ever hashed.
    """
    canonical = {
        "lab": lab_id,
        "current": {"kind": current.kind, "identity": current.identity},
        "node": {"id": node.get("id"), "name": node.get("name")},
        "template": node.get("template"),
        "image": node.get("image"),
        "archive": {
            "name": archive.name,
            "manifest_sha256": archive.manifest_sha256,
        },
        "recipe": recipe.as_declared(),
        "acknowledged": acknowledged,
        "actions": [
            {
                "path": entry["path"],
                "action": entry["action"],
                "current": entry["current"],
                "archive": entry["archive"],
            }
            for entry in entries
        ],
    }
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _effect_summary(counts: dict[str, int]) -> str:
    """A one-line, count-driven summary of what executing the review does."""
    parts = []
    if counts["replace"]:
        parts.append(f'{counts["replace"]} file(s) would be replaced')
    if counts["create"]:
        parts.append(f'{counts["create"]} would be created')
    if counts["unchanged"]:
        parts.append(f'{counts["unchanged"]} already match')
    parts.append(
        f'{counts["disk_only"]} disk-only file(s) would be left untouched'
    )
    return "; ".join(parts) + "."


def build_restore_review(
    current: ConfigSource,
    archive: VerifiedBackup,
    node: dict[str, Any],
    recipe: ConfigBackupRecipe,
    lab_id: str,
    acknowledge_mismatch: bool = False,
) -> dict[str, Any]:
    """Preview exactly what restoring ``archive`` onto the node's disk would do.

    ``current`` is the baseline (the node's stopped disk); ``archive`` is the
    candidate; ``lab_id`` is the current lab's identity, bound into the
    review digest so the same node and archive review differently in
    another lab. Every declared recipe path present on either side appears
    exactly once, in sorted order: ``replace`` (both sides, different
    digests), ``create`` (archive only), ``unchanged`` (both sides, same
    digest) or ``disk_only``
    (current only — informational, never a deletion action). Entries carry
    per-side provenance, size and digest, plus the archive member; payload
    bytes and line diffs never appear.

    The archive manifest's declared recipe must equal ``recipe`` exactly —
    a drifted recipe refuses with ``recipe_mismatch`` (422) whatever else is
    acknowledged. A template/image mismatch between the archive and the node
    is reported with both identities; while it is unacknowledged the review
    stays a non-executable preview (``acknowledgement_required`` true,
    ``executable`` false, ``review_digest`` None). Acknowledging an actual
    mismatch makes the review executable and binds the acknowledgement into
    the digest; on an exact-match review an acknowledgement binds nothing. A
    crash-consistent archive adds an explicit warning, and every review
    summarizes the stopped-node downtime effect and the action counts.
    """
    if archive.manifest.get("recipe") != recipe.as_declared():
        raise ConfigBackupError(
            "recipe_mismatch",
            "The backup's declared recipe no longer matches the node's "
            "current config_backup recipe, so restoring it is refused.",
            status=422,
        )

    mismatches: list[dict[str, Any]] = []
    for field in ("template", "image"):
        archived = archive.manifest.get(field)
        live = node.get(field)
        if archived != live:
            mismatches.append({"field": field, "archive": archived, "current": live})
    # The acknowledgement binds only when an actual mismatch exists: a
    # gratuitous ack on an exact-match review changes nothing.
    acknowledged = bool(acknowledge_mismatch) and bool(mismatches)
    executable = acknowledged or not mismatches

    entries: list[dict[str, Any]] = []
    counts = {"create": 0, "replace": 0, "unchanged": 0, "disk_only": 0}
    for path in sorted(set(current.files) | set(archive.files)):
        disk_version = current.files.get(path)
        archive_entry = archive.files.get(path)
        if disk_version is None:
            action = "create"
        elif archive_entry is None:
            action = "disk_only"
        elif disk_version.sha256 != archive_entry.sha256:
            action = "replace"
        else:
            action = "unchanged"
        counts[action] += 1
        entries.append(
            {
                "path": path,
                "action": action,
                # A restore only ever writes archive content onto the disk;
                # nothing on the disk is ever deleted.
                "deletes": False,
                "current": _side_metadata(disk_version),
                "archive": _archive_side(archive_entry),
            }
        )

    review: dict[str, Any] = {
        "current": {"kind": current.kind, "identity": current.identity},
        "archive": {
            "name": archive.name,
            "manifest_sha256": archive.manifest_sha256,
            "template": archive.manifest.get("template"),
            "image": archive.manifest.get("image"),
            "method": archive.manifest.get("method"),
            "consistency": archive.manifest.get("consistency"),
            "captured_at": archive.manifest.get("captured_at"),
        },
        "mismatches": mismatches,
        "warnings": [_CRASH_WARNING]
        if archive.manifest.get("consistency") == "crash-consistent"
        else [],
        "effects": {
            "requires_stopped": True,
            "downtime": _DOWNTIME_EFFECT,
            "summary": _effect_summary(counts),
        },
        "counts": counts,
        "files": entries,
        "acknowledgement_required": bool(mismatches) and not acknowledged,
        "acknowledged": acknowledged,
        "executable": executable,
        "review_digest": (
            _restore_review_digest(
                lab_id, node, archive, recipe, acknowledged, entries, current
            )
            if executable
            else None
        ),
    }
    return review
