# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""The staged-disk configuration writer (#767, task 8).

Everything here is hermetic: the appliance is a scripted fake behind
``subprocess.run`` and the staged disk is a scratch file. The tests assert
the exact argv and scripts the default runner produces — read-only
resolution sessions on the stage only, a single writable session that opens
only the stage with ``--rw``, sibling-temp uploads with preserved (or
explicit) metadata, atomic renames — and the typed refusals that must fire
before any writable session ever runs.
"""

import hashlib
import json
import stat
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import node_config_backup as backup_module
from app.services import node_config_restore as restore_module
from app.services.node_config_backup import (
    ConfigBackupError,
    GuestfishProcessRunner,
    VerifiedBackup,
    VerifiedBackupFile,
)
from app.services.node_config_restore import (
    ConfigRestoreEngine,
    GuestfishRestoreProcessRunner,
    GuestfishRestoreRunner,
    ResolvedRestoreFile,
    RestoreWrite,
    StagedRestore,
)

STAGE_NAME = "stage.qcow2"
ORIGINAL = b"hostname original\n"
RESTORED = b"hostname restored\n"

#: The shipped VyOS live-boot shape: the saved config lives under
#: /boot/<version>/rw/... on the persistence filesystem (#704).
VYOS_VERSION = "2026.11.20-0016-rolling"
WILDCARD_PATH = "/boot/*/rw/opt/vyatta/etc/config/config.boot"
WILDCARD_TARGET = f"/boot/{VYOS_VERSION}/rw/opt/vyatta/etc/config/config.boot"


def _guestfish_int(raw: str) -> int:
    """guestfish parses integer args with C strtol base 0: ``0x`` hex, a
    leading ``0`` octal (the legacy form Python's ``int(raw, 0)`` rejects),
    otherwise decimal. ``chmod 600`` therefore means decimal 600."""
    if raw.startswith(("0x", "0X")):
        return int(raw, 16)
    if raw.startswith("0"):
        return int(raw, 8)
    return int(raw, 10)


class FakeRestoreDisk:
    """A scripted appliance behind ``subprocess.run`` for the writer.

    Models the guest state the runner relies on: ``filesystems`` answers
    the enumeration, ``listings`` the wildcard expansion, and ``stats``
    (keyed ``device + path`` as ``[mode, uid, gid]``) the existence and
    metadata probes. ``upload``/``chown``/``chmod``/``mv``/``rm`` mutate
    that state so final content and metadata can be asserted. ``fail``
    names command heads whose non-ignored occurrence aborts the session
    with a nonzero return code (and two output lines, so redaction of
    everything past the first can be checked). Records every session's
    command and script.
    """

    def __init__(
        self,
        *,
        filesystems: dict[str, str],
        stats: dict[str, list[int]] | None = None,
        listings: dict[str, str] | None = None,
        fail: set[str] | None = None,
    ):
        self.filesystems = dict(filesystems)
        self.stats = {key: list(value) for key, value in (stats or {}).items()}
        self.listings = dict(listings or {})
        self.fail = set(fail or ())
        self.commands: list[list[str]] = []
        self.scripts: list[list[str]] = []
        self.uploaded: dict[str, bytes] = {}
        self._mounts: dict[str, str] = {}  # mountpoint -> device (this session)

    def run(self, command, input=None, stdout=None, stderr=None, text=True, timeout=None):
        assert stderr == backup_module.subprocess.STDOUT  # merged, marker-safe
        script = input.splitlines()
        self.commands.append(list(command))
        self.scripts.append(script)
        self._mounts = {}
        out: list[str] = []
        returncode = 0
        for line in script:
            body = line[1:] if line.startswith("-") else line
            head, _, rest = body.partition(" ")
            if head in self.fail and not line.startswith("-"):
                out.append(f"libguestfs: error: {head}: injected failure")
                out.append("second line that must never leak into the error")
                returncode = 1
                break  # a non-ignored failure aborts the remaining script
            if head == "list-partitions":
                out += list(self.filesystems)
            elif head == "list-filesystems":
                out += [f"{device}: {fs_type}" for device, fs_type in self.filesystems.items()]
            elif head == "mkmountpoint":
                pass
            elif head in ("mount-ro", "mount"):
                device, _, mountpoint = rest.partition(" ")
                self._mounts[mountpoint] = device
            elif head == "ls":
                out.append(self._listing(rest))
            elif head == "echo":
                out.append(rest)
            elif head == "statns":
                resolved = self._resolve(rest)
                entry = self.stats.get(resolved[0] + resolved[1]) if resolved else None
                if entry is None:
                    out.append(
                        f"libguestfs: error: statns: {rest}: No such file or directory"
                    )
                else:
                    mode, uid, gid = entry
                    out += [
                        "st_dev: 2049",
                        "st_ino: 42",
                        f"st_mode: {mode}",
                        f"st_uid: {uid}",
                        f"st_gid: {gid}",
                        "st_size: 12",
                    ]
            elif head == "upload":
                host, _, guest = rest.partition(" ")
                resolved = self._resolve(guest)
                if resolved is None:
                    out.append(
                        f"libguestfs: error: upload: {guest}: No such file or directory"
                    )
                else:
                    device, relative = resolved
                    payload = Path(host).read_bytes()
                    self.uploaded[guest] = payload
                    self._set(device, relative, payload, [0o100644, 0, 0])
            elif head == "chown":
                uid, _, remainder = rest.partition(" ")
                gid, _, guest = remainder.partition(" ")
                resolved = self._resolve(guest)
                if resolved is None:
                    out.append(
                        f"libguestfs: error: chown: {guest}: No such file or directory"
                    )
                else:
                    entry = self._require(resolved)
                    if entry is not None:
                        entry[1], entry[2] = int(uid), int(gid)
            elif head == "chmod":
                mode, _, guest = rest.partition(" ")
                resolved = self._resolve(guest)
                if resolved is None:
                    out.append(
                        f"libguestfs: error: chmod: {guest}: No such file or directory"
                    )
                else:
                    entry = self._require(resolved)
                    if entry is not None:
                        # guestfish's chmod takes the mode as one integer
                        # argument parsed strtol base 0: the runner must
                        # emit the legacy octal form (``0640``), or a bare
                        # ``640`` would land as decimal 640 (0o1200).
                        entry[0] = (entry[0] & ~0o7777) | _guestfish_int(mode)
            elif head == "mv":
                source, _, target = rest.partition(" ")
                source_resolved = self._resolve(source)
                target_resolved = self._resolve(target)
                if source_resolved is None or target_resolved is None:
                    out.append(
                        f"libguestfs: error: mv: {source}: No such file or directory"
                    )
                else:
                    source_key = source_resolved[0] + source_resolved[1]
                    target_key = target_resolved[0] + target_resolved[1]
                    if source_key in self.uploaded:
                        self.uploaded[target_key] = self.uploaded.pop(source_key)
                    if source_key in self.stats:
                        self.stats[target_key] = self.stats.pop(source_key)
            elif head == "rm":
                resolved = self._resolve(rest)
                if resolved is not None:
                    key = resolved[0] + resolved[1]
                    self.uploaded.pop(key, None)
                    self.stats.pop(key, None)
            # run/exit produce no output
        return SimpleNamespace(
            returncode=returncode,
            stdout="\n".join(out) + ("\n" if out else ""),
            stderr=None,
        )

    def _resolve(self, path: str) -> tuple[str, str] | None:
        """The (device, filesystem-relative path) behind an appliance path."""
        for mountpoint in sorted(self._mounts, key=len, reverse=True):
            if path.startswith(mountpoint + "/") or path == mountpoint:
                return self._mounts[mountpoint], path[len(mountpoint):]
        return None

    def _require(self, resolved: tuple[str, str]) -> list[int] | None:
        return self.stats.get(resolved[0] + resolved[1])

    def _set(self, device: str, relative: str, payload: bytes, stat_entry: list[int]) -> None:
        key = device + relative
        self.uploaded[key] = payload
        if key not in self.stats:
            self.stats[key] = list(stat_entry)

    def _listing(self, path: str) -> str:
        resolved = self._resolve(path)
        if resolved is None:
            return f"libguestfs: error: ls: {path}: No such file or directory"
        device, relative = resolved
        listing = self.listings.get(device + relative)
        if listing is None:
            return f"libguestfs: error: ls: {path}: No such file or directory"
        return listing


def _vyos_like_disk(**overrides) -> FakeRestoreDisk:
    """The shipped VyOS rolling image's shape (see the backup tests)."""
    options = {
        "filesystems": {"/dev/sda1": "unknown", "/dev/sda2": "vfat", "/dev/sda3": "ext4"},
        "stats": {f"/dev/sda3{WILDCARD_TARGET}": [0o100600, 0, 0]},
        "listings": {"/dev/sda3/boot": f".\n..\nlost+found\n{VYOS_VERSION}"},
    }
    options.update(overrides)
    return FakeRestoreDisk(**options)


def _stage(tmp_path, appliance, monkeypatch) -> Path:
    """A scratch stage plus decoy base/current disks the writer must ignore."""
    stage = tmp_path / STAGE_NAME
    stage.write_bytes(b"staged disk")
    (tmp_path / "base.qcow2").write_bytes(b"base image")
    (tmp_path / "virtioa.qcow2").write_bytes(b"current overlay")
    monkeypatch.setattr(backup_module.subprocess, "run", appliance.run)
    monkeypatch.setattr(backup_module, "_guestfish_binary", lambda: "/usr/bin/guestfish")
    return stage


def _write(appliance, stage, files, image_format="qcow2"):
    return restore_module.GuestfishRestoreProcessRunner().write(
        stage, image_format, files
    )


def _payload(tmp_path, content: bytes = RESTORED) -> Path:
    payload = tmp_path / "payload"
    payload.write_bytes(content)
    return payload


# ---------------------------------------------------------------------------
# The runner protocol surface
# ---------------------------------------------------------------------------


def test_runner_protocol_and_resolved_file_are_frozen():
    """The protocol names the write entry point; resolved files are frozen
    value records keyed by the declared recipe path."""
    assert callable(GuestfishRestoreRunner.write)
    resolved = ResolvedRestoreFile(path="/a", fs="/dev/sda1", disk_path="/a")
    with pytest.raises(AttributeError):
        resolved.path = "/b"  # type: ignore[misc]
    entry = RestoreWrite(path="/a", payload=Path("/tmp/p"), exists=True)
    assert entry.path == "/a" and entry.exists is True


# ---------------------------------------------------------------------------
# The default writer's script contract
# ---------------------------------------------------------------------------


def test_default_writer_uses_rw_only_on_stage_and_preserves_metadata(
    tmp_path, monkeypatch
):
    appliance = FakeRestoreDisk(
        filesystems={"/dev/sda1": "ext4"},
        stats={"/dev/sda1/config/config.boot": [0o100640, 1000, 1000]},
    )
    stage = _stage(tmp_path, appliance, monkeypatch)

    resolved = _write(
        appliance,
        stage,
        [RestoreWrite(path="/config/config.boot", payload=_payload(tmp_path), exists=True)],
    )

    assert resolved == (
        ResolvedRestoreFile(
            path="/config/config.boot", fs="/dev/sda1", disk_path="/config/config.boot"
        ),
    )
    # Three sessions: partition enumeration, read-only existence probe, and
    # the writable write. Every one opens only the stage — no base or
    # current disk argument, no -i inspection.
    ro = ["/usr/bin/guestfish", "--ro", "--format=qcow2", "-a", str(stage)]
    rw = ["/usr/bin/guestfish", "--rw", "--format=qcow2", "-a", str(stage)]
    assert appliance.commands == [ro, ro, rw]
    for command in appliance.commands:
        assert len(command) == 5
        assert "-i" not in command
        joined = " ".join(command)
        assert "base.qcow2" not in joined and "virtioa.qcow2" not in joined
    # The write session mounts the target filesystem writable — never
    # mount-ro — and nothing else.
    script = appliance.scripts[-1]
    assert script[0] == "run"
    assert "-mkmountpoint /1" in script
    assert "-mount /dev/sda1 /1" in script
    assert not any(
        line == "mount-ro" or line.startswith("-mount-ro") for line in script
    )
    # statns of the target precedes the upload; the payload lands on a
    # unique sibling temp that receives the staged file's uid/gid/mode
    # before the atomic rename over the target.
    statns = script.index("statns /1/config/config.boot")
    upload = next(i for i, line in enumerate(script) if line.startswith("upload "))
    assert statns < upload
    # The upload line is ``upload <host payload> <guest temp>``; the guest
    # temp is the unique sibling of the target in its directory.
    temp = script[upload].rsplit(" ", 1)[1]
    assert temp.startswith("/1/config/.config-restore-") and temp.endswith(".tmp")
    assert f"chown 1000 1000 {temp}" in script
    assert f"chmod 0640 {temp}" in script
    move = script.index(f"mv {temp} /1/config/config.boot")
    assert upload < move
    assert script[-1] == "exit"
    # The staged file carries the payload under its original ownership.
    assert appliance.uploaded["/dev/sda1/config/config.boot"] == RESTORED
    assert appliance.stats["/dev/sda1/config/config.boot"] == [0o100640, 1000, 1000]


def test_default_writer_creates_with_root_ownership_and_0600(tmp_path, monkeypatch):
    appliance = FakeRestoreDisk(
        filesystems={"/dev/sda1": "ext4"},
        stats={"/dev/sda1/config": [0o40755, 0, 0]},
    )
    stage = _stage(tmp_path, appliance, monkeypatch)

    resolved = _write(
        appliance,
        stage,
        [RestoreWrite(path="/config/config.json", payload=_payload(tmp_path), exists=False)],
    )

    assert resolved == (
        ResolvedRestoreFile(
            path="/config/config.json", fs="/dev/sda1", disk_path="/config/config.json"
        ),
    )
    script = appliance.scripts[-1]
    # No statns of the target: a create has nothing to preserve.
    assert not any(line.startswith("statns ") for line in script)
    upload = next(i for i, line in enumerate(script) if line.startswith("upload "))
    temp = script[upload].rsplit(" ", 1)[1]
    assert temp.startswith("/1/config/.config-restore-") and temp.endswith(".tmp")
    assert f"chown 0 0 {temp}" in script
    assert f"chmod 0600 {temp}" in script
    assert script.index(f"mv {temp} /1/config/config.json") > upload
    assert appliance.uploaded["/dev/sda1/config/config.json"] == RESTORED
    assert appliance.stats["/dev/sda1/config/config.json"] == [0o100600, 0, 0]


def test_default_writer_resolves_a_wildcard_replace(tmp_path, monkeypatch):
    """The wildcard expands read-only against the stage; only the resolved
    candidate is written, and only the persistence filesystem is mounted
    writable (the vfat sibling never is)."""
    appliance = _vyos_like_disk()
    stage = _stage(tmp_path, appliance, monkeypatch)

    resolved = _write(
        appliance,
        stage,
        [RestoreWrite(path=WILDCARD_PATH, payload=_payload(tmp_path), exists=True)],
    )

    assert resolved == (
        ResolvedRestoreFile(path=WILDCARD_PATH, fs="/dev/sda3", disk_path=WILDCARD_TARGET),
    )
    # Four sessions: enumeration, wildcard resolve, probe, write.
    assert len(appliance.commands) == 4
    assert appliance.commands[-1][1] == "--rw"
    assert all(command[1] == "--ro" for command in appliance.commands[:-1])
    # The probe session mounted everything read-only ...
    probe = appliance.scripts[2]
    assert "-mount-ro /dev/sda2 /1" in probe
    assert "-mount-ro /dev/sda3 /2" in probe
    # ... the write session mounts only the target filesystem, writable.
    script = appliance.scripts[-1]
    assert "-mount /dev/sda3 /2" in script
    assert not any("sda2" in line for line in script)
    assert not any(
        line == "mount-ro" or line.startswith("-mount-ro") for line in script
    )
    upload = next(i for i, line in enumerate(script) if line.startswith("upload "))
    temp = script[upload].rsplit(" ", 1)[1]
    assert temp.startswith("/2/boot/") and temp.endswith(".tmp")
    assert f"mv {temp} /2{WILDCARD_TARGET}" in script
    assert appliance.uploaded[f"/dev/sda3{WILDCARD_TARGET}"] == RESTORED


def test_default_writer_never_issues_guest_commands_or_creates_directories(
    tmp_path, monkeypatch
):
    appliance = FakeRestoreDisk(
        filesystems={"/dev/sda1": "ext4"},
        stats={"/dev/sda1/config/config.boot": [0o100640, 0, 0]},
    )
    stage = _stage(tmp_path, appliance, monkeypatch)

    _write(
        appliance,
        stage,
        [RestoreWrite(path="/config/config.boot", payload=_payload(tmp_path), exists=True)],
    )

    for script in appliance.scripts:
        for line in script:
            assert not line.lstrip("-").startswith("!")  # no local shell-out
            assert not line.startswith("mkdir")
    for command in appliance.commands:
        assert "-i" not in command
        assert "--listen" not in command


def test_default_writer_closes_every_session_with_exit(tmp_path, monkeypatch):
    appliance = _vyos_like_disk()
    stage = _stage(tmp_path, appliance, monkeypatch)

    _write(
        appliance,
        stage,
        [RestoreWrite(path=WILDCARD_PATH, payload=_payload(tmp_path), exists=True)],
    )

    assert all(script[-1] == "exit" for script in appliance.scripts)


def test_default_writer_passes_a_supplied_safe_format(tmp_path, monkeypatch):
    appliance = FakeRestoreDisk(
        filesystems={"/dev/sda1": "ext4"},
        stats={"/dev/sda1/config/config.boot": [0o100644, 0, 0]},
    )
    stage = _stage(tmp_path, appliance, monkeypatch)

    _write(
        appliance,
        stage,
        [RestoreWrite(path="/config/config.boot", payload=_payload(tmp_path), exists=True)],
        image_format="raw",
    )

    assert all("--format=raw" in command for command in appliance.commands)
    with pytest.raises(ValueError):
        _write(appliance, stage, [], image_format="qcow2;!sh")
    with pytest.raises(ValueError):
        _write(appliance, stage, [], image_format="qc ow2")


def test_default_writer_without_files_runs_no_sessions(tmp_path, monkeypatch):
    appliance = FakeRestoreDisk(filesystems={"/dev/sda1": "ext4"})
    stage = _stage(tmp_path, appliance, monkeypatch)

    assert _write(appliance, stage, []) == ()
    assert appliance.commands == []


def test_default_writer_emits_octal_modes_that_land_as_intended(
    tmp_path, monkeypatch
):
    """guestfish parses chmod's mode strtol base 0: the runner must emit
    the legacy octal form, or ``0640`` would be read as decimal 640 and the
    written file's bits would be 0o1200, not 0o640."""
    appliance = FakeRestoreDisk(
        filesystems={"/dev/sda1": "ext4"},
        stats={"/dev/sda1/config/config.boot": [0o100640, 1000, 1000]},
    )
    stage = _stage(tmp_path, appliance, monkeypatch)

    _write(
        appliance,
        stage,
        [RestoreWrite(path="/config/config.boot", payload=_payload(tmp_path), exists=True)],
    )

    script = appliance.scripts[-1]
    upload = next(i for i, line in enumerate(script) if line.startswith("upload "))
    temp = script[upload].rsplit(" ", 1)[1]
    assert f"chmod 0640 {temp}" in script
    # The fake applies the mode with guestfish's radix rules: these bits
    # only equal the staged 0o640 if the runner emitted the octal form.
    assert appliance.stats["/dev/sda1/config/config.boot"] == [0o100640, 1000, 1000]


# ---------------------------------------------------------------------------
# Resolution refusals (all before any writable session)
# ---------------------------------------------------------------------------


def _assert_refused_before_any_write(appliance, caught, expected_status=400):
    assert caught.value.reason == "path_resolution_failed"
    assert caught.value.status == expected_status
    assert "hostname restored" not in caught.value.message
    # No writable session ever ran; nothing was uploaded.
    assert all(command[1] == "--ro" for command in appliance.commands)
    assert appliance.uploaded == {}


def test_default_writer_refuses_a_create_across_ambiguous_filesystems(
    tmp_path, monkeypatch
):
    """A plain create whose parent exists on two filesystems has no unique
    destination: refuse instead of guessing (or mounting both writable)."""
    appliance = FakeRestoreDisk(
        filesystems={"/dev/sda1": "ext4", "/dev/sda2": "ext4"},
        stats={
            "/dev/sda1/config": [0o40755, 0, 0],
            "/dev/sda2/config": [0o40755, 0, 0],
        },
    )
    stage = _stage(tmp_path, appliance, monkeypatch)

    with pytest.raises(ConfigBackupError) as caught:
        _write(
            appliance,
            stage,
            [RestoreWrite(path="/config/new.boot", payload=_payload(tmp_path), exists=False)],
        )

    _assert_refused_before_any_write(appliance, caught)
    assert "ambiguous" in caught.value.message


def test_default_writer_refuses_a_create_without_any_destination_parent(
    tmp_path, monkeypatch
):
    appliance = FakeRestoreDisk(filesystems={"/dev/sda1": "ext4"})
    stage = _stage(tmp_path, appliance, monkeypatch)

    with pytest.raises(ConfigBackupError) as caught:
        _write(
            appliance,
            stage,
            [
                RestoreWrite(
                    path="/missing/dir/new.boot", payload=_payload(tmp_path), exists=False
                )
            ],
        )

    _assert_refused_before_any_write(appliance, caught)
    # Missing parents are never invented: no mkdir anywhere, ever.
    assert not any(
        line.startswith("mkdir") for script in appliance.scripts for line in script
    )


def test_default_writer_refuses_a_wildcard_create_with_ambiguous_entries(
    tmp_path, monkeypatch
):
    appliance = FakeRestoreDisk(
        filesystems={"/dev/sda1": "ext4"},
        stats={
            "/dev/sda1/boot/v1/rw/opt/vyatta/etc/config": [0o40755, 0, 0],
            "/dev/sda1/boot/v2/rw/opt/vyatta/etc/config": [0o40755, 0, 0],
        },
        listings={"/dev/sda1/boot": "v1\nv2"},
    )
    stage = _stage(tmp_path, appliance, monkeypatch)

    with pytest.raises(ConfigBackupError) as caught:
        _write(
            appliance,
            stage,
            [RestoreWrite(path=WILDCARD_PATH, payload=_payload(tmp_path), exists=False)],
        )

    _assert_refused_before_any_write(appliance, caught)
    assert "ambiguous" in caught.value.message


def test_default_writer_refuses_to_replace_a_missing_file(tmp_path, monkeypatch):
    appliance = FakeRestoreDisk(filesystems={"/dev/sda1": "ext4"})
    stage = _stage(tmp_path, appliance, monkeypatch)

    with pytest.raises(ConfigBackupError) as caught:
        _write(
            appliance,
            stage,
            [RestoreWrite(path="/config/config.boot", payload=_payload(tmp_path), exists=True)],
        )

    _assert_refused_before_any_write(appliance, caught)
    assert "does not exist" in caught.value.message


def test_default_writer_refuses_a_plain_replace_across_filesystems(
    tmp_path, monkeypatch
):
    """A plain replace whose file exists on two filesystems is ambiguous:
    refuse instead of silently picking one (the capture's first-wins
    download rule does not apply to a write)."""
    appliance = FakeRestoreDisk(
        filesystems={"/dev/sda1": "ext4", "/dev/sda2": "ext4"},
        stats={
            "/dev/sda1/config/config.boot": [0o100640, 0, 0],
            "/dev/sda2/config/config.boot": [0o100644, 0, 0],
        },
    )
    stage = _stage(tmp_path, appliance, monkeypatch)

    with pytest.raises(ConfigBackupError) as caught:
        _write(
            appliance,
            stage,
            [RestoreWrite(path="/config/config.boot", payload=_payload(tmp_path), exists=True)],
        )

    _assert_refused_before_any_write(appliance, caught)
    assert "ambiguous" in caught.value.message


def test_default_writer_refuses_a_wildcard_replace_with_multiple_existing_files(
    tmp_path, monkeypatch
):
    """A wildcard replace that expands to several existing files has no
    unique target: refuse before any writable session."""
    appliance = FakeRestoreDisk(
        filesystems={"/dev/sda1": "ext4"},
        stats={
            "/dev/sda1/boot/v1/rw/opt/vyatta/etc/config/config.boot": [0o100600, 0, 0],
            "/dev/sda1/boot/v2/rw/opt/vyatta/etc/config/config.boot": [0o100600, 0, 0],
        },
        listings={"/dev/sda1/boot": "v1\nv2"},
    )
    stage = _stage(tmp_path, appliance, monkeypatch)

    with pytest.raises(ConfigBackupError) as caught:
        _write(
            appliance,
            stage,
            [RestoreWrite(path=WILDCARD_PATH, payload=_payload(tmp_path), exists=True)],
        )

    _assert_refused_before_any_write(appliance, caught)
    assert "ambiguous" in caught.value.message


def test_restore_write_rejects_paths_outside_the_recipe_charset():
    with pytest.raises(ValueError):
        RestoreWrite(path="/config/../etc/shadow", payload=Path("/tmp/p"), exists=True)
    with pytest.raises(ValueError):
        RestoreWrite(path="/config/x;!sh", payload=Path("/tmp/p"), exists=False)
    with pytest.raises(ValueError):
        RestoreWrite(path="config/config.boot", payload=Path("/tmp/p"), exists=True)


def test_restore_write_rejects_more_than_one_wildcard_segment():
    with pytest.raises(ValueError):
        RestoreWrite(path="/boot/*/rw/*/config.boot", payload=Path("/tmp/p"), exists=True)


# ---------------------------------------------------------------------------
# Host tool failures
# ---------------------------------------------------------------------------


def test_default_writer_missing_guestfish_is_a_503(tmp_path, monkeypatch):
    appliance = FakeRestoreDisk(filesystems={"/dev/sda1": "ext4"})
    stage = _stage(tmp_path, appliance, monkeypatch)
    monkeypatch.setattr(backup_module, "_guestfish_binary", lambda: None)

    with pytest.raises(ConfigBackupError) as caught:
        _write(
            appliance,
            stage,
            [RestoreWrite(path="/config/config.boot", payload=_payload(tmp_path), exists=True)],
        )

    assert caught.value.reason == "guestfish_missing"
    assert caught.value.status == 503
    assert "libguestfs-tools" in caught.value.message
    assert appliance.commands == []


def test_default_writer_write_failure_is_typed_redacted_and_cleans_up(
    tmp_path, monkeypatch
):
    # Failing the write session's first command (the non-ignored statns of
    # the replace target) makes the injected error line the session's very
    # first output line.
    appliance = FakeRestoreDisk(
        filesystems={"/dev/sda1": "ext4"},
        stats={"/dev/sda1/config/config.boot": [0o100640, 1000, 1000]},
        fail={"statns"},
    )
    stage = _stage(tmp_path, appliance, monkeypatch)

    with pytest.raises(ConfigBackupError) as caught:
        _write(
            appliance,
            stage,
            [RestoreWrite(path="/config/config.boot", payload=_payload(tmp_path), exists=True)],
        )

    assert caught.value.reason == "restore_write_failed"
    assert caught.value.status == 500
    # First output line only: the second appliance line and the payload
    # text never reach the error, and the message stays a single line.
    assert "injected failure" in caught.value.message
    assert "\n" not in caught.value.message
    assert "second line" not in caught.value.message
    assert "hostname restored" not in caught.value.message
    # Best-effort cleanup ran on the stage and removed the temp.
    assert appliance.commands[-1] == [
        "/usr/bin/guestfish", "--rw", "--format=qcow2", "-a", str(stage)
    ]
    cleanup = appliance.scripts[-1]
    assert cleanup[0] == "run"
    assert any(line.startswith("-rm /1/config/.config-restore-") for line in cleanup)
    assert cleanup[-1] == "exit"
    # The target still holds its original bytes and metadata.
    assert "/dev/sda1/config/config.boot" not in appliance.uploaded
    assert appliance.stats["/dev/sda1/config/config.boot"] == [0o100640, 1000, 1000]


# ---------------------------------------------------------------------------
# Task 9: the staging engine — clone or create, write, verify, hand over
# ---------------------------------------------------------------------------
#
# Everything here is hermetic: the writer, reader and overlay copier are
# fakes, the disks are scratch bytes. The engine under test must stage into a
# private work-directory temp, write only there, verify a fresh read-back
# against the verified archive, and leave the original target and base
# byte-identical on every outcome.

OVERLAY_BYTES = b"QCOW2 overlay bytes\n"
BASE_BYTES = b"QCOW2 base image bytes\n"
BOOT_PAYLOAD = b"hostname restored\n"
NEW_PAYLOAD = b"new file body\n"
JSON_PAYLOAD = b'{"key": true}\n'
DISK_ONLY_PAYLOAD = b"only on the disk\n"

REPLACE_PATH = "/config/config.boot"
CREATE_PATH = "/config/new.cfg"
UNCHANGED_PATH = "/config/config.json"
DISK_ONLY_PATH = "/config/disk-only.cfg"


def _verified_backup() -> VerifiedBackup:
    """A fully valid verified backup: manifest entries match the payloads."""
    payloads = {
        REPLACE_PATH: BOOT_PAYLOAD,
        CREATE_PATH: NEW_PAYLOAD,
        UNCHANGED_PATH: JSON_PAYLOAD,
    }
    entries = []
    files = {}
    for index, (path, payload) in enumerate(sorted(payloads.items())):
        member = f"files/{index}/{path.rsplit('/', 1)[1]}"
        entries.append(
            {
                "path": path,
                "member": member,
                "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "fs": "/dev/sda3",
                "disk_path": path,
            }
        )
        files[path] = VerifiedBackupFile(
            path=path,
            member=member,
            fs="/dev/sda3",
            disk_path=path,
            payload=payload,
        )
    manifest = {
        "version": 1,
        "lab": "lab1",
        "node_id": 1,
        "node_name": "node1",
        "template": "vyos",
        "image": "vyos-rolling",
        "method": "guestfish-ro",
        "consistency": "stopped-clean",
        "source_disk": "virtioa.qcow2",
        "captured_at": "2026-01-01T00:00:00Z",
        "recipe": {
            "notes": "test recipe",
            "files": [{"path": path} for path in sorted(payloads)],
        },
        "files": entries,
        "notes": [],
    }
    raw = json.dumps(manifest, sort_keys=True).encode("utf-8")
    return VerifiedBackup(
        name="20260101T000000Z-stopped.tar",
        manifest=manifest,
        manifest_sha256=hashlib.sha256(raw).hexdigest(),
        files=files,
    )


def _entry(path: str, action: str, backup: VerifiedBackup) -> dict:
    """One review entry in the shape build_restore_review emits."""
    entry = {
        "path": path,
        "action": action,
        "deletes": False,
        "current": {
            "fs": "/dev/sda3",
            "disk_path": path,
            "bytes": len(DISK_ONLY_PAYLOAD),
            "sha256": hashlib.sha256(DISK_ONLY_PAYLOAD).hexdigest(),
        },
        "archive": None,
    }
    verified = backup.files.get(path)
    if verified is not None:
        entry["archive"] = {
            "fs": verified.fs,
            "disk_path": verified.disk_path,
            "bytes": verified.size,
            "sha256": verified.sha256,
            "member": verified.member,
        }
    return entry


def _full_review(backup: VerifiedBackup) -> dict:
    """A review exercising all four actions."""
    return {
        "files": [
            _entry(REPLACE_PATH, "replace", backup),
            _entry(CREATE_PATH, "create", backup),
            _entry(UNCHANGED_PATH, "unchanged", backup),
            _entry(DISK_ONLY_PATH, "disk_only", backup),
        ]
    }


class FakeEngineWriter:
    """Records the writer contract; optionally fails or rewrites resolution."""

    def __init__(self, *, events=None, resolved=None, fail=None):
        self.events = events
        self.resolved = dict(resolved or {})
        self.fail = fail
        self.calls = []  # (disk, image_format)
        self.files = []  # list[list[RestoreWrite]] per call
        self.payload_paths = []  # host payload temps seen at call time
        self.payload_modes = {}  # payload temp -> mode at call time

    def write(self, disk, image_format, files):
        disk = Path(disk)
        self.calls.append((disk, image_format))
        entries = list(files)
        self.files.append(entries)
        for entry in entries:
            self.payload_paths.append(entry.payload)
            self.payload_modes[entry.payload] = stat.S_IMODE(
                entry.payload.stat().st_mode
            )
        if self.events is not None:
            self.events.append(("write", disk))
        if self.fail is not None:
            raise self.fail
        out = []
        for entry in entries:
            resolved = self.resolved.get(entry.path)
            if resolved is None:
                resolved = ResolvedRestoreFile(
                    path=entry.path, fs="/dev/sda3", disk_path=entry.path
                )
            out.append(resolved)
        return tuple(out)


class FakeEngineReader:
    """Returns scripted payloads from a private staging dir; records calls."""

    def __init__(self, *, events=None, payloads=None, omit=(), fail=None):
        self.events = events
        self.payloads = dict(payloads or {})
        self.omit = set(omit)
        self.fail = fail
        self.calls = []  # (disk, image_format, [paths], staging_dir)

    def extract(self, disk, image_format, files, staging_dir):
        disk = Path(disk)
        staging_dir = Path(staging_dir)
        self.calls.append((disk, image_format, [spec.path for spec in files], staging_dir))
        if self.events is not None:
            self.events.append(("read", disk))
        if self.fail is not None:
            raise self.fail
        staging_dir.mkdir(parents=True, exist_ok=True)
        extracted = {}
        sources = {}
        for index, spec in enumerate(files):
            if spec.path in self.omit:
                continue
            host = staging_dir / f"{index}.bin"
            host.write_bytes(self.payloads.get(spec.path, b""))
            extracted[spec.path] = host
            sources[spec.path] = ("/dev/sda3", spec.path)
        return extracted, sources


def _engine(tmp_path, *, writer=None, reader=None, copier=None, events=None):
    backup = _verified_backup()
    if writer is None:
        writer = FakeEngineWriter(events=events)
    if reader is None:
        reader = FakeEngineReader(
            events=events,
            payloads={
                REPLACE_PATH: BOOT_PAYLOAD,
                CREATE_PATH: NEW_PAYLOAD,
            },
        )
    if copier is None:
        def copier(stage, base):
            stage.write_bytes(b"fresh overlay of " + Path(base).read_bytes()[:12])
    work = tmp_path / "work"
    work.mkdir()
    base = tmp_path / "base.qcow2"
    base.write_bytes(BASE_BYTES)
    engine = ConfigRestoreEngine(writer=writer, reader=reader, overlay_copier=copier)
    return engine, writer, reader, copier, backup, work, base


def _existing_target(work: Path) -> Path:
    target = work / "virtioa.qcow2"
    target.write_bytes(OVERLAY_BYTES)
    return target


def _restore_scratch(work: Path) -> list[str]:
    return sorted(
        path.name for path in work.iterdir() if path.name.startswith(".config-restore-")
    )


def test_staged_restore_is_frozen_and_cleanup_touches_only_the_stage(tmp_path):
    stage = tmp_path / ".config-restore-stage-xyz"
    stage.write_bytes(b"staged")
    target = tmp_path / "virtioa.qcow2"
    target.write_bytes(OVERLAY_BYTES)
    base = tmp_path / "base.qcow2"
    base.write_bytes(BASE_BYTES)
    staged = StagedRestore(
        work_dir=tmp_path,
        target=target,
        stage=stage,
        files=(ResolvedRestoreFile(path="/a", fs="/dev/sda3", disk_path="/a"),),
    )
    assert staged.work_dir == tmp_path
    assert staged.target == target
    assert staged.stage == stage
    assert staged.files[0].fs == "/dev/sda3"
    with pytest.raises(FrozenInstanceError):
        staged.stage = target  # type: ignore[misc]

    staged.cleanup()

    assert not stage.exists()
    assert target.read_bytes() == OVERLAY_BYTES
    assert base.read_bytes() == BASE_BYTES
    # Cleanup is best-effort and repeatable.
    staged.cleanup()


def test_engine_defaults_to_the_real_runners_and_a_safe_overlay_copier():
    engine = ConfigRestoreEngine()
    assert isinstance(engine._writer, GuestfishRestoreProcessRunner)
    assert isinstance(engine._reader, GuestfishProcessRunner)
    assert engine._overlay_copier is restore_module._default_overlay_copier


def test_stage_clones_an_existing_target_writes_and_verifies_readback(tmp_path):
    events = []
    engine, writer, reader, _copier, backup, work, base = _engine(tmp_path, events=events)
    target = _existing_target(work)

    staged = engine.stage(work, target, base, backup, _full_review(backup))

    # The stage is a private clone in the same directory: same bytes, 0600,
    # and the original target is untouched.
    assert staged.work_dir == work.resolve()
    assert staged.target == target
    assert staged.stage.parent == work.resolve()
    assert staged.stage.name.startswith(".config-restore-stage-")
    assert staged.stage.read_bytes() == OVERLAY_BYTES
    assert stat.S_IMODE(staged.stage.stat().st_mode) == 0o600
    assert target.read_bytes() == OVERLAY_BYTES
    assert base.read_bytes() == BASE_BYTES
    # The writer ran on the stage only, after which the reader verified the
    # same stage — never the target or the base.
    assert [call[0] for call in writer.calls] == [staged.stage]
    assert [call[0] for call in reader.calls] == [staged.stage]
    for call in writer.calls + reader.calls:
        assert call[0].name.startswith(".config-restore-stage-")
        assert call[0].parent == work.resolve()
    assert all(call[1] == "qcow2" for call in writer.calls + reader.calls)
    assert events == [("write", staged.stage), ("read", staged.stage)]
    # Only create/replace reached the writer, with the right replace/create
    # flags; unchanged and disk_only were never sent.
    assert len(writer.files) == 1
    sent = {entry.path: entry.exists for entry in writer.files[0]}
    assert sent == {REPLACE_PATH: True, CREATE_PATH: False}
    # The reader re-extracted exactly the actionable paths into a private
    # staging directory inside the work directory.
    assert reader.calls[0][2] == [REPLACE_PATH, CREATE_PATH]
    assert reader.calls[0][3].parent == work.resolve()
    assert reader.calls[0][3].name.startswith(".config-restore-extract-")
    assert not reader.calls[0][3].exists()
    # Payload host temps were private, 0600 at write time and gone afterwards.
    assert len(writer.payload_paths) == 2
    for payload in writer.payload_paths:
        assert payload.parent == work.resolve()
        assert payload.name.startswith(".config-restore-payload-")
        assert writer.payload_modes[payload] == 0o600
        assert not payload.exists()
    # The returned record carries the resolved provenance of each write.
    assert staged.files == (
        ResolvedRestoreFile(path=REPLACE_PATH, fs="/dev/sda3", disk_path=REPLACE_PATH),
        ResolvedRestoreFile(path=CREATE_PATH, fs="/dev/sda3", disk_path=CREATE_PATH),
    )
    # Exactly one caller-owned stage remains; cleanup drops it, nothing else.
    assert _restore_scratch(work) == [staged.stage.name]
    assert sorted(path.name for path in work.iterdir()) == [
        staged.stage.name,
        "virtioa.qcow2",
    ]
    staged.cleanup()
    assert sorted(path.name for path in work.iterdir()) == ["virtioa.qcow2"]
    assert target.read_bytes() == OVERLAY_BYTES


def test_stage_creates_a_new_overlay_against_the_base_when_the_target_is_absent(
    tmp_path,
):
    seen = []
    engine, writer, reader, _copier, backup, work, base = _engine(tmp_path)
    engine._overlay_copier = lambda stage, base_path: seen.append(
        (Path(stage), Path(base_path))
    ) or Path(stage).write_bytes(b"fresh overlay")

    staged = engine.stage(
        work, work / "virtioa.qcow2", base, backup, _full_review(backup)
    )

    # The copier was asked for a private stage backed by the base; the base
    # itself was never opened writable.
    assert seen == [(staged.stage, base)]
    assert staged.stage.read_bytes() == b"fresh overlay"
    assert base.read_bytes() == BASE_BYTES
    assert [call[0] for call in writer.calls] == [staged.stage]
    assert [call[0] for call in reader.calls] == [staged.stage]
    assert _restore_scratch(work) == [staged.stage.name]


def test_stage_with_an_all_unchanged_review_writes_nothing_but_still_stages(
    tmp_path,
):
    engine, writer, reader, _copier, backup, work, base = _engine(tmp_path)
    target = _existing_target(work)
    review = {
        "files": [
            _entry(UNCHANGED_PATH, "unchanged", backup),
            _entry(DISK_ONLY_PATH, "disk_only", backup),
        ]
    }

    staged = engine.stage(work, target, base, backup, review)

    assert writer.files == [[]]
    assert reader.calls[0][2] == []
    assert staged.files == ()
    assert staged.stage.read_bytes() == OVERLAY_BYTES
    assert _restore_scratch(work) == [staged.stage.name]


@pytest.mark.parametrize(
    "readback",
    [
        b"corrupted body\n",
        BOOT_PAYLOAD[: len(BOOT_PAYLOAD) - 2],
        BOOT_PAYLOAD + b"extra",
    ],
    ids=["wrong-bytes", "wrong-size", "wrong-hash"],
)
def test_stage_readback_mismatch_is_verification_failed_and_leaves_no_scratch(
    tmp_path, readback
):
    reader = FakeEngineReader(
        payloads={REPLACE_PATH: readback, CREATE_PATH: NEW_PAYLOAD}
    )
    engine, writer, _reader, _copier, backup, work, base = _engine(
        tmp_path, reader=reader
    )
    target = _existing_target(work)

    with pytest.raises(ConfigBackupError) as caught:
        engine.stage(work, target, base, backup, _full_review(backup))

    assert caught.value.reason == "verification_failed"
    assert caught.value.status == 500
    assert "hostname restored" not in caught.value.message
    assert target.read_bytes() == OVERLAY_BYTES
    assert base.read_bytes() == BASE_BYTES
    assert _restore_scratch(work) == []


def test_stage_readback_missing_a_file_is_verification_failed(tmp_path):
    reader = FakeEngineReader(
        payloads={CREATE_PATH: NEW_PAYLOAD}, omit={REPLACE_PATH}
    )
    engine, _writer, _reader, _copier, backup, work, base = _engine(
        tmp_path, reader=reader
    )
    target = _existing_target(work)

    with pytest.raises(ConfigBackupError) as caught:
        engine.stage(work, target, base, backup, _full_review(backup))

    assert caught.value.reason == "verification_failed"
    assert target.read_bytes() == OVERLAY_BYTES
    assert _restore_scratch(work) == []


def test_stage_unresolved_provenance_is_verification_failed(tmp_path):
    writer = FakeEngineWriter(
        resolved={
            REPLACE_PATH: ResolvedRestoreFile(path=REPLACE_PATH, fs="", disk_path="")
        }
    )
    engine, _writer, _reader, _copier, backup, work, base = _engine(
        tmp_path, writer=writer
    )
    target = _existing_target(work)

    with pytest.raises(ConfigBackupError) as caught:
        engine.stage(work, target, base, backup, _full_review(backup))

    assert caught.value.reason == "verification_failed"
    assert target.read_bytes() == OVERLAY_BYTES
    assert _restore_scratch(work) == []


def test_stage_cleans_up_when_the_writer_fails(tmp_path):
    failure = ConfigBackupError("restore_write_failed", "injected writer failure")
    writer = FakeEngineWriter(fail=failure)
    engine, _writer, reader, _copier, backup, work, base = _engine(
        tmp_path, writer=writer
    )
    target = _existing_target(work)

    with pytest.raises(ConfigBackupError) as caught:
        engine.stage(work, target, base, backup, _full_review(backup))

    assert caught.value is failure
    # The reader never ran, every scratch byte is gone, the original stands.
    assert reader.calls == []
    assert target.read_bytes() == OVERLAY_BYTES
    assert base.read_bytes() == BASE_BYTES
    assert _restore_scratch(work) == []
    assert sorted(path.name for path in work.iterdir()) == ["virtioa.qcow2"]


def test_stage_cleans_up_when_the_overlay_copier_fails(tmp_path):
    def failing_copier(stage, base_path):
        Path(stage).write_bytes(b"partial overlay")
        raise OSError("injected copier failure")

    engine, writer, reader, _copier, backup, work, base = _engine(
        tmp_path, copier=failing_copier
    )

    with pytest.raises(OSError, match="injected copier failure"):
        engine.stage(work, work / "virtioa.qcow2", base, backup, _full_review(backup))

    assert writer.calls == []
    assert reader.calls == []
    assert base.read_bytes() == BASE_BYTES
    assert _restore_scratch(work) == []
    assert list(work.iterdir()) == []


def test_stage_cleans_up_a_partial_payload_temp_when_its_fsync_fails(
    tmp_path, monkeypatch
):
    """A failed payload write/fsync must not leak the partial host temp. The
    engine registers the temp in its scratch list only after the helper
    returns, so the helper must undo its own partial file — the same
    self-cleanup contract as the overlay clone."""
    engine, writer, reader, _copier, backup, work, base = _engine(tmp_path)

    def failing_fsync(fd):
        raise OSError("injected fsync failure")

    monkeypatch.setattr(restore_module.os, "fsync", failing_fsync)

    with pytest.raises(OSError, match="injected fsync failure"):
        engine.stage(work, work / "virtioa.qcow2", base, backup, _full_review(backup))

    # The original error survived, and every scratch byte — stage, partial
    # payload temp — is gone; the base is byte-identical.
    assert writer.calls == []
    assert reader.calls == []
    assert base.read_bytes() == BASE_BYTES
    assert _restore_scratch(work) == []
    assert list(work.iterdir()) == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda review, backup: review["files"][0].update(action="squash"),
        lambda review, backup: review["files"][0].pop("action"),
        lambda review, backup: review["files"][1].update(path="/config/absent.cfg"),
        lambda review, backup: review["files"][0]["archive"].update(
            sha256="0" * 64
        ),
        lambda review, backup: review["files"][0].update(archive=None),
        lambda review, backup: review["files"][0].update(path="/config/absent.cfg"),
        lambda review, backup: review["files"].append(
            dict(review["files"][0], action="create")
        ),
        lambda review, backup: review.pop("files"),
        lambda review, backup: review.update(files="not-a-list"),
    ],
    ids=[
        "unknown-action",
        "missing-action",
        "actionable-path-missing-from-backup",
        "archive-hash-mismatch",
        "archive-side-missing",
        "actionable-path-absent",
        "duplicate-actionable-path",
        "files-key-missing",
        "files-not-a-list",
    ],
)
def test_stage_refuses_a_malformed_review_before_anything_is_touched(
    tmp_path, mutate
):
    engine, writer, reader, _copier, backup, work, base = _engine(tmp_path)
    target = _existing_target(work)
    review = _full_review(backup)
    mutate(review, backup)

    with pytest.raises(ConfigBackupError) as caught:
        engine.stage(work, target, base, backup, review)

    assert caught.value.reason == "invalid_review"
    assert caught.value.status == 400
    assert "hostname restored" not in caught.value.message
    assert writer.calls == []
    assert reader.calls == []
    assert target.read_bytes() == OVERLAY_BYTES
    assert _restore_scratch(work) == []


def test_stage_refuses_a_non_dict_review(tmp_path):
    engine, _writer, _reader, _copier, backup, work, base = _engine(tmp_path)
    target = _existing_target(work)

    with pytest.raises(ConfigBackupError) as caught:
        engine.stage(work, target, base, backup, ["not", "a", "review"])

    assert caught.value.reason == "invalid_review"
    assert _restore_scratch(work) == []


@pytest.mark.parametrize(
    "scenario",
    ["symlink-target", "directory-target", "symlink-base", "missing-base", "symlink-work-dir"],
)
def test_stage_refuses_symlink_and_nonregular_inputs(tmp_path, scenario):
    engine, writer, reader, _copier, backup, work, base = _engine(tmp_path)
    review = _full_review(backup)
    if scenario == "symlink-work-dir":
        real = tmp_path / "real-work"
        real.mkdir()
        (real / "virtioa.qcow2").write_bytes(OVERLAY_BYTES)
        linked = tmp_path / "linked-work"
        linked.symlink_to(real, target_is_directory=True)
        with pytest.raises(ConfigBackupError) as caught:
            engine.stage(linked, linked / "virtioa.qcow2", base, backup, review)
        assert caught.value.reason == "invalid_work_dir"
        assert (real / "virtioa.qcow2").read_bytes() == OVERLAY_BYTES
        return

    target = _existing_target(work)
    if scenario == "symlink-target":
        real = tmp_path / "real-overlay.qcow2"
        real.write_bytes(b"real overlay")
        target.unlink()
        target.symlink_to(real)
        reason = "invalid_restore_target"
    elif scenario == "directory-target":
        target.unlink()
        target.mkdir()
        reason = "invalid_restore_target"
    elif scenario == "symlink-base":
        target.unlink()
        real_base = tmp_path / "real-base.qcow2"
        real_base.write_bytes(BASE_BYTES)
        base.unlink()
        base.symlink_to(real_base)
        reason = "invalid_restore_base"
    else:  # missing-base
        target.unlink()
        base.unlink()
        reason = "invalid_restore_base"

    with pytest.raises(ConfigBackupError) as caught:
        engine.stage(work, target, base, backup, review)

    assert caught.value.reason == reason
    assert caught.value.status == 400
    assert writer.calls == []
    assert reader.calls == []
    assert _restore_scratch(work) == []


# ---------------------------------------------------------------------------
# Restore execution (#767, task 10): reviewed archives into stopped disks
# ---------------------------------------------------------------------------

"""The execution half of the restore lane (#767, task 10).

Everything here is hermetic: the staging engine and the crash-safe publisher
are injected fakes, the disk reader is the diff suite's provenance fake, and
the archive is a real capture into a scratch work directory. The tests pin
the review-digest discipline (a restore only ever publishes what a current
review digested), the exact #701 target the stage is built for (never a base
image, never a presentation link), the idempotent no-op, and the failure
outcomes: pre-publication errors clean the stage and never publish, publish
failures propagate typed, and ``restored_cleanup_pending`` is an explicit
successful published outcome.
"""

import hashlib

from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import labs
from app.services.cluster.protocol import ClusterError
from app.services.node_config_diff import ConfigDiffEngine
from app.services.node_disk_ops import DiskOpError, NodeDiskOperations
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from tests.test_node_config_backup import backup_env  # noqa: F401
from tests.test_node_config_diff import (
    DISK_NEW,
    DISK_OLD,
    ProvenanceGuestfish,
    _managed_extras,
    _prepare_restore_node,
    _review_capture,
)

ARCHIVE_SHA = hashlib.sha256(DISK_OLD).hexdigest()
STAGE_NAME = ".config-restore-stage-fake"


class RecordingEngine:
    """Injects ConfigRestoreEngine.stage; returns a canned StagedRestore."""

    def __init__(self, *, staged=None, error=None):
        self.calls = []
        self._staged = staged
        self._error = error

    def stage(self, work_dir, target, base_image, backup, review):
        self.calls.append(
            {
                "work_dir": work_dir,
                "target": target,
                "base_image": base_image,
                "backup": backup,
                "review": review,
            }
        )
        if self._error is not None:
            raise self._error
        return self._staged


class RecordingPublisher:
    """Injects NodeDiskOperations.publish_config_restore.

    Resolves the publication target the way the real publisher does (here:
    an explicitly supplied path, defaulting to the stage's own recorded
    target) and runs the confirmation callback before publishing.
    """

    def __init__(self, *, outcome=None, error=None, target=None, resolve_target=None, confirm=True):
        self.calls = []
        self._outcome = outcome or {"outcome": "restored", "target": "virtioa.qcow2"}
        self._error = error
        self._target = target
        self._resolve = resolve_target
        self._confirm = confirm

    def _resolve_restore_target(self, node, work_dir):
        if self._resolve is not None:
            return self._resolve
        if self._target is not None:
            return self._target
        raise AssertionError("RecordingPublisher needs a target or resolve_target")

    def publish_config_restore(self, lab_data, node_id, staged, *, confirm=None):
        self.calls.append({"node_id": node_id, "staged": staged, "confirm": confirm})
        target = self._target if self._target is not None else staged
        if self._confirm and confirm is not None:
            confirm(target)
        if self._error is not None:
            raise self._error
        return self._outcome


def _staged_restore(work_dir, target, files=()):
    stage = work_dir / STAGE_NAME
    stage.write_bytes(b"staged bytes")
    return StagedRestore(
        work_dir=work_dir,
        target=target,
        stage=stage,
        files=tuple(files),
    )


def _disk_reader(monkeypatch, payload, recorded=None):
    """The service's disk source reads ``payload`` from the stopped disk."""
    reader = ProvenanceGuestfish({"/config/config.boot": payload})
    factory = (lambda: ConfigDiffEngine(guestfish_runner=reader))
    monkeypatch.setattr("app.services.node_runtime_service.ConfigDiffEngine", factory)
    if recorded is not None:
        recorded.append(reader)
    return reader


def _captured_archive(env, recipe):
    """A real published archive holding ``DISK_OLD``."""
    (env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    return _review_capture(env, recipe)


def _image_file(env):
    image = env.images_dir / "qemu" / "vyos-sandbox" / "hda.qcow2"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"base image")
    return image


def test_restore_publishes_the_verified_stage_into_the_overlay(backup_env, monkeypatch):
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    image = _image_file(env)
    overlay = env.work_dir / "virtioa.qcow2"
    _disk_reader(monkeypatch, DISK_NEW)
    review = env.service.review_config_backup_restore(env.lab_data, 7, archive_name)
    staged = _staged_restore(
        env.work_dir,
        overlay,
        files=(ResolvedRestoreFile("/config/config.boot", "/dev/sda3", "/config/config.boot"),),
    )
    engine = RecordingEngine(staged=staged)
    publisher = RecordingPublisher(target=overlay)

    result = env.service.restore_config_backup(
        env.lab_data, 7, archive_name, review["review_digest"],
        engine=engine, publisher=publisher,
    )

    assert result["outcome"] == "restored"
    assert result["archive"] == {"name": archive_name, "manifest_sha256": review["archive"]["manifest_sha256"]}
    assert result["review_digest"] == review["review_digest"]
    assert result["counts"] == {"create": 0, "replace": 1, "unchanged": 0, "disk_only": 0}
    entry = result["files"][0]
    assert entry["path"] == "/config/config.boot"
    assert entry["action"] == "replace"
    assert entry["fs"] == "/dev/sda3"
    assert entry["disk_path"] == "/config/config.boot"
    assert entry["sha256"] == ARCHIVE_SHA
    assert entry["bytes"] == len(DISK_OLD)
    assert result["target"] == "virtioa.qcow2"
    # The stage was built for the actual overlay data path, with the base
    # image named only as the no-overlay creation base — never as the target.
    assert engine.calls[0]["target"] == overlay
    assert engine.calls[0]["base_image"] == image
    assert engine.calls[0]["review"]["review_digest"] == review["review_digest"]
    assert publisher.calls[0]["staged"] == staged.stage
    # Metadata only: no payload or diff text anywhere in the result.
    serialized = json.dumps(result)
    assert DISK_OLD.decode() not in serialized
    assert DISK_NEW.decode() not in serialized


def test_restore_targets_the_managed_data_file_never_the_presentation_link(
    backup_env, monkeypatch,
):
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    image = _image_file(env)
    disk_id = f"{1:032d}"
    data_file = env.work_dir / f"{disk_id}.qcow2"
    data_file.write_bytes(b"managed data")
    (env.work_dir / "virtioa.qcow2").unlink()
    (env.work_dir / "virtioa.qcow2").symlink_to(data_file.name)
    env.lab_data["nodes"]["7"]["extras"] = _managed_extras(0)
    _disk_reader(monkeypatch, DISK_NEW)
    review = env.service.review_config_backup_restore(env.lab_data, 7, archive_name)
    engine = RecordingEngine(staged=_staged_restore(env.work_dir, data_file))

    env.service.restore_config_backup(
        env.lab_data, 7, archive_name, review["review_digest"],
        engine=engine, publisher=RecordingPublisher(target=data_file),
    )

    assert engine.calls[0]["target"] == data_file
    assert engine.calls[0]["base_image"] == image


def test_restore_creates_the_overlay_against_the_base_image_when_none_exists(
    backup_env, monkeypatch,
):
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    image = _image_file(env)
    (env.work_dir / "virtioa.qcow2").unlink()
    _disk_reader(monkeypatch, DISK_NEW)
    review = env.service.review_config_backup_restore(env.lab_data, 7, archive_name)
    new_overlay = env.work_dir / "virtioa.qcow2"
    engine = RecordingEngine(staged=_staged_restore(env.work_dir, new_overlay))

    env.service.restore_config_backup(
        env.lab_data, 7, archive_name, review["review_digest"],
        engine=engine, publisher=RecordingPublisher(target=new_overlay),
    )

    # The target is the overlay path the node would start with — the base
    # image itself is only the creation backing and is never the target.
    assert engine.calls[0]["target"] == new_overlay
    assert engine.calls[0]["base_image"] == image
    assert engine.calls[0]["target"] != image


def test_restore_with_nothing_to_write_is_unchanged_and_never_stages(
    backup_env, monkeypatch,
):
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    _disk_reader(monkeypatch, DISK_OLD)  # disk already matches the archive
    review = env.service.review_config_backup_restore(env.lab_data, 7, archive_name)
    engine = RecordingEngine(staged=_staged_restore(env.work_dir, env.work_dir / "virtioa.qcow2"))
    publisher = RecordingPublisher()

    result = env.service.restore_config_backup(
        env.lab_data, 7, archive_name, review["review_digest"],
        engine=engine, publisher=publisher,
    )

    assert result["outcome"] == "unchanged"
    assert result["counts"] == {"create": 0, "replace": 0, "unchanged": 1, "disk_only": 0}
    assert result["files"] == []
    assert result["review_digest"] == review["review_digest"]
    assert engine.calls == []
    assert publisher.calls == []


@pytest.mark.parametrize("digest", ["", "not-a-digest", "a" * 63, "g" * 64, 12])
def test_restore_refuses_a_missing_or_invalid_review_digest(backup_env, digest):
    env = backup_env
    engine = RecordingEngine()
    publisher = RecordingPublisher()

    with pytest.raises(ConfigBackupError) as refused:
        env.service.restore_config_backup(
            env.lab_data, 7, "20260101T000000Z-stopped.tar", digest,
            engine=engine, publisher=publisher,
        )

    assert refused.value.reason == "review_required"
    assert refused.value.status == 422
    assert engine.calls == []
    assert publisher.calls == []


def test_restore_refuses_a_stale_review_digest(backup_env, monkeypatch):
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    _disk_reader(monkeypatch, DISK_NEW)
    engine = RecordingEngine(staged=_staged_restore(env.work_dir, env.work_dir / "virtioa.qcow2"))
    publisher = RecordingPublisher()

    with pytest.raises(ConfigBackupError) as refused:
        env.service.restore_config_backup(
            env.lab_data, 7, archive_name, "a" * 64,
            engine=engine, publisher=publisher,
        )

    assert refused.value.reason == "stale_review"
    assert refused.value.status == 409
    assert engine.calls == []
    assert publisher.calls == []


def test_restore_refuses_an_unacknowledged_mismatch_even_with_the_digest(
    backup_env, monkeypatch,
):
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    _disk_reader(monkeypatch, DISK_OLD)
    env.lab_data["nodes"]["7"]["image"] = "vyos-replaced"
    review = env.service.review_config_backup_restore(
        env.lab_data, 7, archive_name, acknowledge_mismatch=True
    )
    engine = RecordingEngine(staged=_staged_restore(env.work_dir, env.work_dir / "virtioa.qcow2"))
    publisher = RecordingPublisher()

    with pytest.raises(ConfigBackupError) as refused:
        env.service.restore_config_backup(
            env.lab_data, 7, archive_name, review["review_digest"],
            acknowledge_mismatch=False,
            engine=engine, publisher=publisher,
        )

    assert refused.value.reason == "mismatch_ack_required"
    assert refused.value.status == 409
    assert engine.calls == []
    assert publisher.calls == []


def test_restore_with_the_acknowledged_digest_round_trips(backup_env, monkeypatch):
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    _disk_reader(monkeypatch, DISK_NEW)
    env.lab_data["nodes"]["7"]["image"] = "vyos-replaced"
    review = env.service.review_config_backup_restore(
        env.lab_data, 7, archive_name, acknowledge_mismatch=True
    )
    engine = RecordingEngine(staged=_staged_restore(env.work_dir, env.work_dir / "virtioa.qcow2"))
    publisher = RecordingPublisher(target=env.work_dir / "virtioa.qcow2")

    result = env.service.restore_config_backup(
        env.lab_data, 7, archive_name, review["review_digest"],
        acknowledge_mismatch=True,
        engine=engine, publisher=publisher,
    )

    assert result["outcome"] == "restored"


def test_restore_refuses_a_running_node_before_anything_is_staged(
    backup_env, monkeypatch,
):
    import psutil

    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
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
    engine = RecordingEngine()
    publisher = RecordingPublisher()

    with pytest.raises(ConfigBackupError) as refused:
        env.service.restore_config_backup(
            env.lab_data, 7, archive_name, "a" * 64,
            engine=engine, publisher=publisher,
        )

    assert refused.value.reason == "node_running"
    assert refused.value.status == 409
    assert engine.calls == []
    assert publisher.calls == []


def test_restore_preserves_the_multi_disk_refusal(backup_env, monkeypatch):
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    env.lab_data["nodes"]["7"]["extras"] = _managed_extras(0, 1)
    (env.work_dir / "virtiob.qcow2").write_bytes(b"second")
    _disk_reader(monkeypatch, DISK_NEW)
    engine = RecordingEngine()
    publisher = RecordingPublisher()

    with pytest.raises(ConfigBackupError) as refused:
        env.service.restore_config_backup(
            env.lab_data, 7, archive_name, "a" * 64,
            engine=engine, publisher=publisher,
        )

    assert refused.value.reason == "multi_disk_unsupported"
    assert refused.value.status == 422
    assert engine.calls == []
    assert publisher.calls == []


def test_restore_never_publishes_when_staging_fails(backup_env, monkeypatch):
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    _disk_reader(monkeypatch, DISK_NEW)
    review = env.service.review_config_backup_restore(env.lab_data, 7, archive_name)
    failure = ConfigBackupError(
        "verification_failed", "The restored file does not match on read-back.", status=500
    )
    engine = RecordingEngine(error=failure)
    publisher = RecordingPublisher(target=env.work_dir / "virtioa.qcow2")

    with pytest.raises(ConfigBackupError) as refused:
        env.service.restore_config_backup(
            env.lab_data, 7, archive_name, review["review_digest"],
            engine=engine, publisher=publisher,
        )

    assert refused.value.reason == "verification_failed"
    assert publisher.calls == []


def test_restore_propagates_a_publish_failure_and_cleans_the_stage(
    backup_env, monkeypatch,
):
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    _disk_reader(monkeypatch, DISK_NEW)
    review = env.service.review_config_backup_restore(env.lab_data, 7, archive_name)
    staged = _staged_restore(env.work_dir, env.work_dir / "virtioa.qcow2")
    engine = RecordingEngine(staged=staged)
    publisher = RecordingPublisher(
        target=env.work_dir / "virtioa.qcow2",
        error=DiskOpError(500, "Publishing the restored disk failed: injected", reason="restore_publish_failed"),
    )

    with pytest.raises(DiskOpError) as refused:
        env.service.restore_config_backup(
            env.lab_data, 7, archive_name, review["review_digest"],
            engine=engine, publisher=publisher,
        )

    assert refused.value.reason == "restore_publish_failed"
    # The failed publication left the stage to the caller's cleanup.
    assert not (env.work_dir / STAGE_NAME).exists()


def test_restore_reports_cleanup_pending_as_an_explicit_published_outcome(
    backup_env, monkeypatch,
):
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    _disk_reader(monkeypatch, DISK_NEW)
    review = env.service.review_config_backup_restore(env.lab_data, 7, archive_name)
    engine = RecordingEngine(staged=_staged_restore(env.work_dir, env.work_dir / "virtioa.qcow2"))
    publisher = RecordingPublisher(
        target=env.work_dir / "virtioa.qcow2",
        outcome={"outcome": "restored_cleanup_pending", "target": "virtioa.qcow2"},
    )

    result = env.service.restore_config_backup(
        env.lab_data, 7, archive_name, review["review_digest"],
        engine=engine, publisher=publisher,
    )

    assert result["outcome"] == "restored_cleanup_pending"
    assert result["target"] == "virtioa.qcow2"


def test_restore_revalidates_the_review_under_the_publication_lock(backup_env, monkeypatch):
    """A disk change between staging and publication aborts before any rename.

    The real Task 7 publisher runs the confirmation callback under the node
    lifecycle lock after its journal/running/target checks; a changed disk
    means a changed review digest, and the stage is cleaned up unpublished.
    """
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    # A stateful factory: the review and the service's own recompute read
    # the new disk; the confirmation under the publication lock sees a
    # disk that changed after staging.
    readings = iter([DISK_NEW, DISK_NEW, DISK_OLD])
    def factory():
        return ConfigDiffEngine(
            guestfish_runner=ProvenanceGuestfish({"/config/config.boot": next(readings)})
        )

    monkeypatch.setattr("app.services.node_runtime_service.ConfigDiffEngine", factory)
    review = env.service.review_config_backup_restore(env.lab_data, 7, archive_name)
    staged = _staged_restore(env.work_dir, env.work_dir / "virtioa.qcow2")
    engine = RecordingEngine(staged=staged)
    published = []
    monkeypatch.setattr(
        "app.services.node_disk_ops.publish_config_restore",
        lambda work_dir, target, stage: published.append(stage) or {"outcome": "restored", "target": target.name},
    )

    with pytest.raises(DiskOpError) as refused:
        env.service.restore_config_backup(
            env.lab_data, 7, archive_name, review["review_digest"],
            engine=engine, publisher=NodeDiskOperations(env.service),
        )

    assert refused.value.reason == "stale_review"
    assert published == []
    assert not (env.work_dir / STAGE_NAME).exists()
    assert (env.work_dir / "virtioa.qcow2").read_bytes() == b"overlay"


def test_restore_with_the_real_publisher_never_deadlocks_on_the_lifecycle_lock(
    backup_env, monkeypatch,
):
    """The service releases the lifecycle lock before the Task 7 publisher
    re-acquires it; holding it would raise a contention error, not complete."""
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    _disk_reader(monkeypatch, DISK_NEW)
    review = env.service.review_config_backup_restore(env.lab_data, 7, archive_name)
    staged = _staged_restore(env.work_dir, env.work_dir / "virtioa.qcow2")
    engine = RecordingEngine(staged=staged)
    renamed = []
    monkeypatch.setattr(
        "app.services.node_disk_ops.publish_config_restore",
        lambda work_dir, target, stage: renamed.append((target, stage))
        or {"outcome": "restored", "target": target.name},
    )

    result = env.service.restore_config_backup(
        env.lab_data, 7, archive_name, review["review_digest"],
        engine=engine, publisher=NodeDiskOperations(env.service),
    )

    assert result["outcome"] == "restored"
    assert renamed == [(env.work_dir / "virtioa.qcow2", staged.stage)]


# ---------------------------------------------------------------------------
# Cluster placement: the restore runs on the compute agent (#767, task 11)
# ---------------------------------------------------------------------------

ROUTED_RESTORE_RESULT = {
    "archive": {"name": "20260101T000000Z-stopped.tar", "manifest_sha256": "b" * 64},
    "review_digest": "c" * 64,
    "counts": {"create": 0, "replace": 1, "unchanged": 0, "disk_only": 0},
    "files": [
        {
            "path": "/config/config.boot",
            "action": "replace",
            "fs": "/dev/sda3",
            "disk_path": "/config/config.boot",
            "sha256": "d" * 64,
            "bytes": 42,
        }
    ],
    "target": "virtioa.qcow2",
    "outcome": "restored",
}


def _route_restore_to(cluster, monkeypatch):
    entry = {"lab_id": "lab-cfg", "node_id": 7, "revision": 4}
    monkeypatch.setattr(NodeRuntimeService, "_routed", lambda self, lab_data, node_id: entry)
    monkeypatch.setattr(NodeRuntimeService, "_cluster", staticmethod(lambda: cluster))
    return entry


def test_remote_restore_routes_the_operation_before_any_local_engine_or_publisher(
    backup_env, monkeypatch
):
    operations = []

    class FakeCluster:
        loaded = True

        def run_operation(self, action, lab_data, entry, **extra):
            operations.append((action, lab_data["id"], dict(entry), extra))
            return {
                **ROUTED_RESTORE_RESULT,
                "diff": "payload text must never ride an operation record",
            }

    entry = _route_restore_to(FakeCluster(), monkeypatch)

    for acknowledge_mismatch in (False, True):
        operations.clear()
        engine = RecordingEngine()
        publisher = RecordingPublisher()

        result = backup_env.service.restore_config_backup(
            backup_env.lab_data, 7, "20260101T000000Z-stopped.tar", "c" * 64,
            acknowledge_mismatch=acknowledge_mismatch,
            engine=engine, publisher=publisher,
        )

        assert result == ROUTED_RESTORE_RESULT
        assert operations == [(
            "config_restore", "lab-cfg", entry,
            {
                "archive_name": "20260101T000000Z-stopped.tar",
                "review_digest": "c" * 64,
                "acknowledge_mismatch": acknowledge_mismatch,
            },
        )]
        # The local engine and publisher never ran, and nothing but the
        # metadata/digest/count/outcome fields came back.
        assert engine.calls == [] and publisher.calls == []
        assert "payload text" not in json.dumps(result)


@pytest.mark.parametrize(
    "reason,status",
    [
        ("review_required", 422),
        ("stale_review", 409),
        ("mismatch_ack_required", 409),
        ("node_running", 409),
    ],
)
def test_remote_restore_translates_the_agents_refusal_with_reason_and_status(
    backup_env, monkeypatch, reason, status
):
    """A remote refusal answers exactly like a local one: typed reason and
    HTTP status preserved, message (with any host context) untouched."""

    class FailingCluster:
        loaded = True

        def run_operation(self, action, lab_data, entry, **extra):
            raise ClusterError(reason, f"Host b: refusing with {reason}.", status=status)

    _route_restore_to(FailingCluster(), monkeypatch)

    with pytest.raises(ConfigBackupError) as caught:
        backup_env.service.restore_config_backup(
            backup_env.lab_data, 7, "20260101T000000Z-stopped.tar", "c" * 64,
            engine=RecordingEngine(), publisher=RecordingPublisher(),
        )

    assert caught.value.reason == reason
    assert caught.value.status == status
    assert caught.value.message == f"Host b: refusing with {reason}."


def test_restore_confirms_against_the_same_target_it_staged_for(backup_env, monkeypatch):
    """A publication target that moved since staging refuses before any rename."""
    env = backup_env
    recipe = _prepare_restore_node(env)
    archive_name = _captured_archive(env, recipe)["name"]
    _disk_reader(monkeypatch, DISK_NEW)
    review = env.service.review_config_backup_restore(env.lab_data, 7, archive_name)
    staged = _staged_restore(env.work_dir, env.work_dir / "virtioa.qcow2")
    engine = RecordingEngine(staged=staged)
    publisher = RecordingPublisher(target=env.work_dir / "moved-somewhere-else.qcow2")

    with pytest.raises(DiskOpError) as refused:
        env.service.restore_config_backup(
            env.lab_data, 7, archive_name, review["review_digest"],
            engine=engine, publisher=publisher,
        )

    assert refused.value.reason == "stale_review"
    assert not (env.work_dir / STAGE_NAME).exists()


# ---------------------------------------------------------------------------
# The restore route (#767, task 10)
# ---------------------------------------------------------------------------


@pytest.fixture
def restore_route_api(backup_env, monkeypatch):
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


RESTORE_RESULT = {
    "archive": {"name": "20260101T000000Z-stopped.tar", "manifest_sha256": "b" * 64},
    "review_digest": "c" * 64,
    "counts": {"create": 0, "replace": 1, "unchanged": 0, "disk_only": 0},
    "files": [
        {
            "path": "/config/config.boot",
            "action": "replace",
            "fs": "/dev/sda3",
            "disk_path": "/config/config.boot",
            "sha256": "d" * 64,
            "bytes": 42,
        }
    ],
    "target": "virtioa.qcow2",
    "outcome": "restored",
}


def _fake_restore(monkeypatch, *, result=None, error=None, calls=None):
    def fake(self, lab_data, node_id, archive_name, review_digest, acknowledge_mismatch=False, **_):
        if calls is not None:
            calls.append(
                {
                    "node_id": node_id,
                    "archive_name": archive_name,
                    "review_digest": review_digest,
                    "acknowledge_mismatch": acknowledge_mismatch,
                }
            )
        if error is not None:
            raise error
        return result or RESTORE_RESULT

    monkeypatch.setattr(NodeRuntimeService, "restore_config_backup", fake)


def test_route_restore_publishes_and_audits_a_redacted_summary(restore_route_api, monkeypatch):
    calls = []
    _fake_restore(monkeypatch, calls=calls)

    response = restore_route_api.client.post(
        f"{restore_route_api.url}/20260101T000000Z-stopped.tar/restore",
        json={"review_digest": "C" * 64, "acknowledge_mismatch": True},
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["code"], body["status"]) == (200, "success")
    assert body["data"] == RESTORE_RESULT
    # The uppercase digest is normalized before it reaches the service.
    assert calls == [
        {
            "node_id": 7,
            "archive_name": "20260101T000000Z-stopped.tar",
            "review_digest": "c" * 64,
            "acknowledge_mismatch": True,
        }
    ]
    assert labs.audit_service.record.call_count == 1
    event = labs.audit_service.record.call_args
    assert event.args[0] == "node.config_backup_restore"
    assert event.kwargs["actor"] == "alice"
    detail = event.kwargs["detail"]
    assert detail == {
        "node_type": "qemu",
        "template": "vyos",
        "backup": "20260101T000000Z-stopped.tar",
        "backup_digest": "b" * 64,
        "review_digest": "c" * 64,
        "counts": {"create": 0, "replace": 1, "unchanged": 0, "disk_only": 0},
        "restore_outcome": "restored",
    }


@pytest.mark.parametrize(
    "error,status,reason",
    [
        (ConfigBackupError("review_required", "Review the restore first.", status=422), 422, "review_required"),
        (ConfigBackupError("stale_review", "The review is stale.", status=409), 409, "stale_review"),
        (ConfigBackupError("mismatch_ack_required", "Acknowledge the mismatch.", status=409), 409, "mismatch_ack_required"),
        (ConfigBackupError("node_running", "Stop the node.", status=409), 409, "node_running"),
        (DiskOpError(500, "Publishing failed.", reason="restore_publish_failed"), 500, "restore_publish_failed"),
        (NodeRuntimeError("Local only."), 400, None),
        (PermissionError("Access denied."), 403, None),
    ],
)
def test_route_restore_maps_errors_and_audits_the_failure(
    restore_route_api, monkeypatch, error, status, reason
):
    _fake_restore(monkeypatch, error=error)

    response = restore_route_api.client.post(
        f"{restore_route_api.url}/20260101T000000Z-stopped.tar/restore",
        json={"review_digest": "c" * 64},
    )

    assert response.status_code == status
    body = response.json()
    assert body["code"] == status
    assert body["status"] == "fail"
    assert ("reason" in body) is (reason is not None)
    if reason is not None:
        assert body["reason"] == reason
    assert labs.audit_service.record.call_count == 1
    event = labs.audit_service.record.call_args
    assert event.args[0] == "node.config_backup_restore"
    detail = event.kwargs["detail"]
    assert detail["outcome"] == "failed"
    if reason is not None:
        assert detail["reason"] == reason
    # IDs, names, digests and reasons only — never configuration text.
    assert detail["backup"] == "20260101T000000Z-stopped.tar"
    assert detail["review_digest"] == "c" * 64
    serialized = json.dumps(detail)
    assert DISK_OLD.decode() not in serialized
    assert DISK_NEW.decode() not in serialized


@pytest.mark.parametrize(
    "reason,status",
    [
        ("stale_review", 409),
        ("review_required", 422),
    ],
)
def test_route_restore_reports_a_remote_refusal_identically_to_a_local_one(
    restore_route_api, monkeypatch, reason, status
):
    """The cluster hop must not flatten a typed refusal: the body, reason and
    audit detail match what the same refusal produces locally."""
    class FailingCluster:
        loaded = True

        def run_operation(self, action, lab_data, entry, **extra):
            raise ClusterError(reason, f"refusing with {reason}", status=status)

    _route_restore_to(FailingCluster(), monkeypatch)

    response = restore_route_api.client.post(
        f"{restore_route_api.url}/20260101T000000Z-stopped.tar/restore",
        json={"review_digest": "c" * 64},
    )

    assert response.status_code == status
    body = response.json()
    assert body["code"] == status
    assert body["status"] == "fail"
    assert body["reason"] == reason
    assert body["message"] == f"refusing with {reason}"
    assert labs.audit_service.record.call_count == 1
    detail = labs.audit_service.record.call_args.kwargs["detail"]
    assert detail["outcome"] == "failed"
    assert detail["reason"] == reason


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"acknowledge_mismatch": True},
        {"review_digest": "c" * 63},
        {"review_digest": "c" * 65},
        {"review_digest": "not-hex"},
        {"review_digest": None},
        {"review_digest": "c" * 64, "acknowledge_mismatch": "maybe"},
        {"review_digest": "c" * 64, "unexpected": True},
    ],
)
def test_route_restore_refuses_a_malformed_body(restore_route_api, body):
    response = restore_route_api.client.post(
        f"{restore_route_api.url}/20260101T000000Z-stopped.tar/restore", json=body
    )

    assert response.status_code == 422
    assert labs.audit_service.record.call_count == 0


def test_route_restore_reports_a_missing_lab(restore_route_api):
    response = restore_route_api.client.post(
        "/api/labs/nope.json/nodes/7/config-backups/20260101T000000Z-stopped.tar/restore",
        json={"review_digest": "c" * 64},
    )

    assert response.status_code == 404
    body = response.json()
    assert body["code"] == 404
    assert labs.audit_service.record.call_count == 0


# ---------------------------------------------------------------------------
# Token approvals for configuration restore (#767, task 12a)
# ---------------------------------------------------------------------------
# A personal access token cannot restore on its own. Its POST to the restore
# route computes the executable review and stores a pending approval bound to
# the actor, the credential, the lab identity, the node, the archive and the
# review digest. The account's signed-in session lists the queue and decides;
# nothing is written at request or decision time.

import time

from app.routers import lab_config_restore_approvals as restore_approvals

ARCHIVE_NAME = "20260101T000000Z-stopped.tar"
RESTORE_URL = f"/api/labs/cfg.json/nodes/7/config-backups/{ARCHIVE_NAME}"
RESTORE_APPROVALS = f"{RESTORE_URL}/restore/approvals"
MINE_RESTORE = "/api/labs/_/config-restore-approvals"
CI_TOKEN, LAPTOP_TOKEN = "nova_ci9f3a", "nova_laptop7b21"
_PRINCIPALS: dict = {}


class _RestoreTokenHeader:
    """Test stand-in for the auth dependency's ``request.state.api_token``."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            prefix = dict(scope.get("headers") or {}).get(b"x-test-credential")
            principal = _PRINCIPALS.get(prefix.decode()) if prefix else None
            if principal is not None:
                scope.setdefault("state", {})["api_token"] = principal
        await self.app(scope, receive, send)


def _restore_principal(credential: str, username: str = "alice") -> SimpleNamespace:
    return SimpleNamespace(
        user=SimpleNamespace(username=username, role="admin", folder=""),
        id=f"{credential}-id",
        credential_id=credential,
        name=credential,
        scopes=frozenset({"console:config"}),
        lab_prefix=None,
    )


def _review(*, executable: bool = True, acknowledged: bool = False,
            digest: str = "c" * 64, marker: str | None = None) -> dict:
    """An executable restore review as the runtime service returns it."""
    files = [
        {
            "path": "/config/config.boot",
            "action": "replace",
            "deletes": False,
            "current": {"fs": "/dev/sda3", "disk_path": "/config/config.boot",
                        "bytes": len(DISK_OLD), "sha256": hashlib.sha256(DISK_OLD).hexdigest()},
            "archive": {"fs": "/dev/sda3", "disk_path": "/config/config.boot",
                        "bytes": len(DISK_OLD), "sha256": hashlib.sha256(DISK_OLD).hexdigest(),
                        "member": "files/0"},
        }
    ]
    if marker is not None:
        files[0][marker] = "payload text must never leave the runtime service"
    return {
        "current": {"kind": "disk", "identity": "virtioa.qcow2"},
        "archive": {
            "name": ARCHIVE_NAME,
            "manifest_sha256": "b" * 64,
            "template": "vyos",
            "image": "vyos-sandbox",
            "method": "stopped-clean",
            "consistency": "stopped-clean",
            "captured_at": "2026-01-01T00:00:00Z",
        },
        "mismatches": [],
        "warnings": [],
        "effects": {
            "requires_stopped": True,
            "downtime": "The node stays stopped until it is started again.",
            "summary": "1 file(s) would be replaced; 0 disk-only file(s) would be left untouched.",
        },
        "counts": {"create": 0, "replace": 1, "unchanged": 0, "disk_only": 0},
        "files": files,
        "acknowledgement_required": False,
        "acknowledged": acknowledged,
        "executable": executable,
        "review_digest": digest if executable else None,
    }


@pytest.fixture
def approval_api(backup_env, monkeypatch):  # noqa: F811
    """The labs router on a test app with token principals and a scripted review."""
    (backup_env.settings.LABS_DIR / "cfg.json").write_text(json.dumps(backup_env.lab_data))
    sandbox = SimpleNamespace(reviews=[], restores=[], review=None, snapshot="stopped",
                              restore_error=None, restore_result=RESTORE_RESULT, gate=None,
                              real_restore=NodeRuntimeService.restore_config_backup, delegate=None)
    sandbox.review = _review()

    def fake_review(self, lab_data, node_id, archive_name, acknowledge_mismatch=False):
        sandbox.reviews.append(
            {"node_id": node_id, "archive_name": archive_name,
             "acknowledge_mismatch": acknowledge_mismatch, "lab_id": lab_data.get("id")}
        )
        return sandbox.review

    monkeypatch.setattr(NodeRuntimeService, "review_config_backup_restore", fake_review)

    def fake_restore(self, lab_data, node_id, archive_name, review_digest,
                     acknowledge_mismatch=False, **kwargs):
        sandbox.restores.append(
            {"node_id": node_id, "archive_name": archive_name, "review_digest": review_digest,
             "acknowledge_mismatch": acknowledge_mismatch}
        )
        if sandbox.delegate is not None:
            return sandbox.delegate(self, lab_data, node_id, archive_name, review_digest,
                                    acknowledge_mismatch=acknowledge_mismatch, **kwargs)
        if sandbox.gate is not None:
            assert sandbox.gate.wait(10)
        if sandbox.restore_error is not None:
            raise sandbox.restore_error
        return sandbox.restore_result

    monkeypatch.setattr(NodeRuntimeService, "restore_config_backup", fake_restore)

    async def fake_snapshot(runtime, lab_id, node_ids):
        return {node_id: {"state": sandbox.snapshot} for node_id in node_ids}

    monkeypatch.setattr("app.routers.lab_operations._snapshot", fake_snapshot)

    _PRINCIPALS.clear()
    _PRINCIPALS[CI_TOKEN] = _restore_principal(CI_TOKEN)
    _PRINCIPALS[LAPTOP_TOKEN] = _restore_principal(LAPTOP_TOKEN)
    restore_approvals.store.clear()

    app = FastAPI()
    app.add_middleware(_RestoreTokenHeader)
    app.include_router(labs.router)
    app.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    app.dependency_overrides[labs.get_db] = lambda: None
    app.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="alice", role="admin", folder=""
    )
    client = TestClient(app)
    yield SimpleNamespace(client=client, env=backup_env, sandbox=sandbox, app=app)
    app.dependency_overrides.clear()
    _PRINCIPALS.clear()
    restore_approvals.store.clear()


def _request(client, body=None, credential: str = CI_TOKEN):
    headers = {"X-Test-Credential": credential} if credential else {}
    return client.post(f"{RESTORE_URL}/restore", json=body if body is not None else {},
                       headers=headers)


def _approval_of(response) -> dict:
    assert response.status_code == 201, response.text
    return response.json()["data"]


# -- request --------------------------------------------------------------------


def test_the_approval_routes_sit_ahead_of_the_labs_catch_all():
    from fastapi.routing import APIRoute

    paths = [route.path for route in labs.router.routes if isinstance(route, APIRoute)]
    catch_all = paths.index("/api/labs/{lab_path:path}")
    get_approval = (
        "/api/labs/{lab_path:path}/nodes/{node_id}/config-backups/"
        "{backup_name}/restore/approvals/{approval_id}"
    )
    assert paths.index(get_approval) < catch_all
    assert paths.index(MINE_RESTORE) < catch_all
    assert paths.index(f"{MINE_RESTORE}/{{approval_id}}/decision") < catch_all
    assert paths.index(
        "/api/labs/{lab_path:path}/nodes/{node_id}/config-backups/{backup_name}/apply-restore"
    ) < catch_all


def test_a_token_request_creates_a_pending_approval_and_writes_nothing(approval_api, audit_events):
    response = _request(approval_api.client, {"acknowledge_mismatch": True})

    approval = _approval_of(response)
    assert response.json()["code"] == 201
    assert approval["state"] == "pending"
    assert (approval["operation"], approval["actor"]) == ("config_restore", "alice")
    assert (approval["credential_id"], approval["credential_name"]) == (CI_TOKEN, CI_TOKEN)
    assert (approval["lab"], approval["lab_id"], approval["lab_name"]) == ("/cfg.json", "lab-cfg", "cfg")
    assert (approval["node_id"], approval["node_name"]) == (7, "vyos-7")
    assert (approval["node_type"], approval["node_template"], approval["node_image"]) == (
        "qemu", "vyos", "vyos-sandbox")
    assert approval["stopped"] is True
    assert approval["archive"] == {
        "name": ARCHIVE_NAME, "manifest_sha256": "b" * 64,
        "template": "vyos", "image": "vyos-sandbox", "consistency": "stopped-clean",
    }
    assert approval["counts"] == {"create": 0, "replace": 1, "unchanged": 0, "disk_only": 0}
    assert approval["review_digest"] == "c" * 64
    assert approval["acknowledged"] is False
    assert approval["effects"]["requires_stopped"] is True
    assert approval["decision"] is None and approval["stale_reason"] is None
    assert approval["expires_at"] > approval["created_at"]
    # The request computed the review but never ran the restore.
    assert approval_api.sandbox.reviews == [
        {"node_id": 7, "archive_name": ARCHIVE_NAME,
         "acknowledge_mismatch": True, "lab_id": "lab-cfg"}
    ]
    assert approval_api.sandbox.restores == []
    # The store holds the binding the later steps re-check.
    record = restore_approvals.store.get(approval["id"])
    assert record is not None
    assert record.token_id == f"{CI_TOKEN}-id"
    assert record.path == "cfg.json"
    assert record.approval.revision == 0
    (event,) = audit_events
    assert (event.event, event.actor, event.target_id) == ("approval.requested", "alice", "/cfg.json")
    assert event.detail["approval_id"] == approval["id"]
    assert event.detail["credential_id"] == CI_TOKEN
    assert event.detail["node"] == {"id": 7, "name": "vyos-7"}
    assert event.detail["backup"] == ARCHIVE_NAME and event.detail["backup_digest"] == "b" * 64
    assert event.detail["review_digest"] == "c" * 64
    assert event.detail["counts"]["replace"] == 1


def test_the_summary_carries_file_metadata_and_no_payload(approval_api, audit_events):
    approval_api.sandbox.review = _review(marker="diff")

    approval = _approval_of(_request(approval_api.client))

    (file,) = approval["files"]
    assert file["path"] == "/config/config.boot" and file["action"] == "replace"
    assert file["deletes"] is False
    assert file["current"]["sha256"] == hashlib.sha256(DISK_OLD).hexdigest()
    assert file["archive"]["sha256"] == hashlib.sha256(DISK_OLD).hexdigest()
    assert file["archive"]["member"] == "files/0"
    serialized = json.dumps(approval) + json.dumps(audit_events[0].detail)
    assert DISK_OLD.decode() not in serialized
    assert "payload text must never leave" not in serialized
    assert "diff" not in json.dumps(approval)


def test_a_session_cannot_request_an_approval_and_keeps_the_direct_route(approval_api):
    response = _request(approval_api.client, credential=None)

    # No token: the direct route answers the missing digest as a validation error.
    assert response.status_code == 422
    assert approval_api.sandbox.reviews == []
    assert approval_api.sandbox.restores == []
    assert restore_approvals.store.for_actor("alice") == []


@pytest.mark.parametrize("body", [
    {"unexpected": True},
    {"acknowledge_mismatch": "maybe"},
])
def test_a_token_request_with_a_malformed_body_is_refused(approval_api, body):
    response = _request(approval_api.client, body)

    assert response.status_code == 422
    assert approval_api.sandbox.reviews == []
    assert restore_approvals.store.for_actor("alice") == []


def test_the_token_request_body_may_carry_no_review_digest(approval_api):
    """The token never names a digest: the approval binds the review it computed."""
    approval = _approval_of(_request(approval_api.client, {"acknowledge_mismatch": True}))

    assert approval["review_digest"] == "c" * 64
    # A gratuitous digest is ignored, not executed against.
    again = _approval_of(_request(approval_api.client, {"review_digest": "d" * 64}))
    assert again["id"] != approval["id"]
    assert approval_api.sandbox.restores == []


def test_a_non_executable_review_creates_no_approval(approval_api, audit_events):
    approval_api.sandbox.review = _review(executable=False, acknowledged=False)

    response = _request(approval_api.client, {"acknowledge_mismatch": False})

    assert (response.status_code, response.json()["reason"]) == (409, "mismatch_ack_required")
    assert approval_api.sandbox.restores == []
    assert restore_approvals.store.for_actor("alice") == []
    assert audit_events == []


@pytest.mark.parametrize("error,status,reason", [
    (ConfigBackupError("node_running", "Stop the node first.", status=409), 409, "node_running"),
    (ConfigBackupError("config_backup_unsupported", "No recipe.", status=422), 422, "config_backup_unsupported"),
    (NodeRuntimeError("Local only."), 400, None),
    (PermissionError("Access denied."), 403, None),
])
def test_a_review_refusal_creates_no_approval(approval_api, monkeypatch, error, status, reason):
    monkeypatch.setattr(
        NodeRuntimeService, "review_config_backup_restore",
        lambda self, *args, **kwargs: (_ for _ in ()).throw(error),
    )

    response = _request(approval_api.client)

    assert response.status_code == status
    assert response.json().get("reason") == reason
    assert restore_approvals.store.for_actor("alice") == []
    assert approval_api.sandbox.restores == []


def test_a_request_for_an_unknown_node_or_lab_creates_no_approval(approval_api):
    missing = approval_api.client.post(
        f"{RESTORE_URL.replace('/nodes/7/', '/nodes/99/')}/restore",
        headers={"X-Test-Credential": CI_TOKEN}, json={})
    gone = approval_api.client.post(
        f"/api/labs/nope.json/nodes/7/config-backups/{ARCHIVE_NAME}/restore",
        headers={"X-Test-Credential": CI_TOKEN}, json={})

    assert (missing.status_code, missing.json()["reason"]) == (422, "unknown_node")
    assert gone.status_code == 404
    assert restore_approvals.store.for_actor("alice") == []


def test_a_lab_without_an_id_cannot_be_bound(approval_api):
    lab_file = approval_api.env.settings.LABS_DIR / "cfg.json"
    document = json.loads(lab_file.read_text())
    document.pop("id")
    lab_file.write_text(json.dumps(document))

    response = _request(approval_api.client)

    assert (response.status_code, response.json()["reason"]) == (422, "lab_unidentified")
    assert restore_approvals.store.for_actor("alice") == []


def test_a_scoped_account_cannot_request_in_a_foreign_lab(approval_api):
    from tests.conftest import _unregistered_lab_db

    approval_api.app.dependency_overrides[labs.get_db] = _unregistered_lab_db
    _PRINCIPALS[CI_TOKEN] = _restore_principal(CI_TOKEN)
    _PRINCIPALS[CI_TOKEN].user = SimpleNamespace(username="alice", role="user", folder="/team")

    response = _request(approval_api.client)

    assert (response.status_code, response.json()) == (403, {"code": 403, "status": "fail", "message": "Access denied."})
    assert restore_approvals.store.for_actor("alice") == []


# -- read ------------------------------------------------------------------------


def test_the_requesting_token_and_the_account_session_can_read_the_approval(approval_api):
    approval = _approval_of(_request(approval_api.client))

    by_token = approval_api.client.get(f"{RESTORE_APPROVALS}/{approval['id']}",
                                       headers={"X-Test-Credential": CI_TOKEN})
    by_session = approval_api.client.get(f"{RESTORE_APPROVALS}/{approval['id']}")
    by_other_token = approval_api.client.get(f"{RESTORE_APPROVALS}/{approval['id']}",
                                             headers={"X-Test-Credential": LAPTOP_TOKEN})
    approval_api.app.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="bob", role="admin", folder="")
    by_other_account = approval_api.client.get(f"{RESTORE_APPROVALS}/{approval['id']}")

    assert by_token.status_code == 200 and by_token.json()["data"]["id"] == approval["id"]
    assert by_session.status_code == 200 and by_session.json()["data"]["state"] == "pending"
    assert (by_other_token.status_code, by_other_token.json()["reason"]) == (404, "approval_unknown")
    assert (by_other_account.status_code, by_other_account.json()["reason"]) == (404, "approval_unknown")


def test_an_unknown_approval_is_a_404_for_every_caller(approval_api):
    by_token = approval_api.client.get(f"{RESTORE_APPROVALS}/nope",
                                       headers={"X-Test-Credential": CI_TOKEN})
    by_session = approval_api.client.get(f"{RESTORE_APPROVALS}/nope")

    assert (by_token.status_code, by_token.json()["reason"]) == (404, "approval_unknown")
    assert (by_session.status_code, by_session.json()["reason"]) == (404, "approval_unknown")


# -- the person's queue ------------------------------------------------------------


def test_only_a_signed_in_session_can_list_or_decide(approval_api):
    approval = _approval_of(_request(approval_api.client))

    listed = approval_api.client.get(MINE_RESTORE, headers={"X-Test-Credential": CI_TOKEN})
    decided = approval_api.client.post(f"{MINE_RESTORE}/{approval['id']}/decision",
                                       json={"approve": True},
                                       headers={"X-Test-Credential": CI_TOKEN})

    assert (listed.status_code, listed.json()["reason"]) == (403, "session_required")
    assert (decided.status_code, decided.json()["reason"]) == (403, "session_required")
    assert restore_approvals.store.get(approval["id"]).approval.state == "pending"


def test_the_queue_lists_only_the_signed_in_accounts_approvals(approval_api):
    mine = _approval_of(_request(approval_api.client))
    _PRINCIPALS["nova_bob"] = _restore_principal("nova_bob", username="bob")
    theirs = _approval_of(_request(approval_api.client, credential="nova_bob"))

    listed = approval_api.client.get(MINE_RESTORE)

    ids = [approval["id"] for approval in listed.json()["data"]["approvals"]]
    assert ids == [mine["id"]]
    assert theirs["id"] not in ids


def test_approve_and_deny_are_recorded_once(approval_api, audit_events):
    first = _approval_of(_request(approval_api.client))
    second = _approval_of(_request(approval_api.client))

    approved = approval_api.client.post(f"{MINE_RESTORE}/{first['id']}/decision", json={"approve": True})
    denied = approval_api.client.post(
        f"{MINE_RESTORE}/{second['id']}/decision",
        json={"approve": False, "note": "not during the exercise"})
    again = approval_api.client.post(f"{MINE_RESTORE}/{first['id']}/decision", json={"approve": False})

    assert approved.json()["data"]["state"] == "approved"
    decision = approved.json()["data"]["decision"]
    assert (decision["approve"], decision["by"], decision["note"]) == (True, "alice", "")
    assert denied.json()["data"]["state"] == "denied"
    assert denied.json()["data"]["decision"]["note"] == "not during the exercise"
    assert (again.status_code, again.json()["reason"]) == (409, "approval_not_pending")
    assert [(event.event, event.actor) for event in audit_events[2:]] == [
        ("approval.approved", "alice"), ("approval.denied", "alice"),
    ]
    assert audit_events[2].detail["approval_id"] == first["id"]
    assert audit_events[2].detail["backup"] == ARCHIVE_NAME
    assert approval_api.sandbox.restores == []


def test_another_account_cannot_decide_someone_elses_request(approval_api):
    approval = _approval_of(_request(approval_api.client))
    approval_api.app.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="bob", role="admin", folder="")

    response = approval_api.client.post(f"{MINE_RESTORE}/{approval['id']}/decision", json={"approve": True})

    assert (response.status_code, response.json()["reason"]) == (404, "approval_unknown")
    assert restore_approvals.store.get(approval["id"]).approval.state == "pending"


def test_approving_a_request_the_lab_has_moved_past_marks_it_stale(approval_api, audit_events):
    approval = _approval_of(_request(approval_api.client))
    lab_file = approval_api.env.settings.LABS_DIR / "cfg.json"
    document = json.loads(lab_file.read_text())
    document["meta"]["revision"] = 4
    lab_file.write_text(json.dumps(document))

    response = approval_api.client.post(f"{MINE_RESTORE}/{approval['id']}/decision", json={"approve": True})

    assert response.status_code == 409
    body = response.json()
    assert (body["reason"], body["data"]) == ("approval_stale", {"reason": "revision", "current_revision": 4})
    assert restore_approvals.store.get(approval["id"]).approval.state == "stale"
    (requested, stale) = audit_events
    assert stale.event == "approval.stale" and stale.detail["reason"] == "revision"
    assert stale.detail["approval_id"] == approval["id"]


@pytest.mark.parametrize(("mutate", "reason"), [
    (lambda saved: saved["nodes"].pop("7"), "node_missing"),
    (lambda saved: saved["nodes"]["7"].update(name="vyos-7-renamed"), "node_changed"),
    (lambda saved: saved["nodes"]["7"].update(uuid="11111111-1111-1111-1111-111111111111"), "node_changed"),
    (lambda saved: saved.update(id="another-lab"), "lab_identity"),
])
def test_a_replaced_or_missing_node_is_not_approved_even_without_a_revision_bump(
        approval_api, mutate, reason):
    approval = _approval_of(_request(approval_api.client))
    lab_file = approval_api.env.settings.LABS_DIR / "cfg.json"
    document = json.loads(lab_file.read_text())
    mutate(document)
    lab_file.write_text(json.dumps(document))

    response = approval_api.client.post(f"{MINE_RESTORE}/{approval['id']}/decision", json={"approve": True})

    assert (response.status_code, response.json()["reason"]) == (409, "approval_stale")
    data = response.json()["data"]
    assert data["reason"] == reason
    if reason == "lab_identity":
        assert "current_revision" not in data
    else:
        assert data["current_revision"] == 0
    assert restore_approvals.store.get(approval["id"]).approval.state == "stale"


def test_denying_does_not_recheck_the_lab_and_needs_no_access(approval_api):
    approval = _approval_of(_request(approval_api.client))
    lab_file = approval_api.env.settings.LABS_DIR / "cfg.json"
    document = json.loads(lab_file.read_text())
    document["meta"]["revision"] = 4
    lab_file.write_text(json.dumps(document))

    response = approval_api.client.post(
        f"{MINE_RESTORE}/{approval['id']}/decision", json={"approve": False, "note": "no"})

    assert response.json()["data"]["state"] == "denied"


def test_an_expired_approval_cannot_be_decided(approval_api):
    approval = _approval_of(_request(approval_api.client))
    restore_approvals.store.get(approval["id"]).expires_at = time.time() - 1

    decision = approval_api.client.post(f"{MINE_RESTORE}/{approval['id']}/decision", json={"approve": True})
    fetched = approval_api.client.get(f"{RESTORE_APPROVALS}/{approval['id']}",
                                      headers={"X-Test-Credential": CI_TOKEN})

    assert (decision.status_code, decision.json()["reason"]) == (409, "approval_not_pending")
    assert fetched.json()["data"]["state"] == "expired"


def test_the_store_is_bounded_and_expires_like_the_wipe_approval_store():
    store = restore_approvals.ApprovalStore()
    now = time.time()

    def record(name: str, state: str = "pending") -> restore_approvals._Record:
        approval = _restore_approvals_store_approval(name, state, now)
        entry = restore_approvals._Record(
            approval=approval, path="cfg.json", expires_at=now + 600,
            token_id=None, finished_at=None,
        )
        return entry

    store.add(record("a"))
    store._records["a"].expires_at = now - 1
    assert store.get("a").approval.state == "expired"
    for index in range(restore_approvals.MAX_APPROVALS):
        store.add(record(f"full-{index}"))
    overflow = record("overflow")
    with pytest.raises(restore_approvals.ApprovalsFull):
        store.add(overflow)
    # A terminal record is evicted to make room; the new one lands.
    store._records["full-0"].approval.state = "denied"
    store._records["full-0"].finished_at = now
    store.add(overflow)
    assert store.get("overflow") is not None
    listed = store.for_actor("alice")
    assert len(listed) <= restore_approvals.LIST_LIMIT


def test_a_busy_or_malformed_decision_body_is_refused(approval_api):
    approval = _approval_of(_request(approval_api.client))

    extra = approval_api.client.post(
        f"{MINE_RESTORE}/{approval['id']}/decision", json={"approve": True, "surprise": 1})
    missing = approval_api.client.post(f"{MINE_RESTORE}/{approval['id']}/decision", json={})

    assert extra.status_code == 422 and missing.status_code == 422
    assert restore_approvals.store.get(approval["id"]).approval.state == "pending"


def _restore_approvals_store_approval(name: str, state: str, now: float):
    from app.schemas.lab_operations import ConfigRestoreApproval

    return ConfigRestoreApproval(
        id=name, state=state, actor="alice", credential_id="nova_x", credential_name="x",
        lab="/cfg.json", lab_id="lab-cfg", lab_name="cfg", revision=0,
        node_id=7, node_name="vyos-7", node_type="qemu", node_template="vyos",
        node_image="vyos-sandbox", stopped=True,
        archive={"name": ARCHIVE_NAME, "manifest_sha256": "b" * 64},
        counts={"create": 0, "replace": 1, "unchanged": 0, "disk_only": 0},
        files=[], review_digest="c" * 64, acknowledged=False,
        effects={"requires_stopped": True, "downtime": "d", "summary": "s"},
        created_at=restore_approvals._iso(now), expires_at=restore_approvals._iso(now + 600),
    )


def test_a_running_node_is_bound_as_observed(approval_api):
    approval_api.sandbox.snapshot = "running"

    approval = _approval_of(_request(approval_api.client))

    assert approval["stopped"] is False


# ---------------------------------------------------------------------------
# Applying an approved config restore (#767, task 12b)
# ---------------------------------------------------------------------------
# The approval is single-use. The token that requested it POSTs the opaque
# approval_id to the apply route; the lab binding is re-checked under the lab
# file lock, the runtime recomputes the review under the lifecycle and
# publication locks, and the recorded outcome replays on every later call.

import threading

APPLY_URL = f"{RESTORE_URL}/apply-restore"


def _approve(client, approval):
    response = client.post(f"{MINE_RESTORE}/{approval['id']}/decision", json={"approve": True})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _approved(approval_api):
    return _approve(approval_api.client, _approval_of(_request(approval_api.client)))


def _apply(client, approval_id, credential=CI_TOKEN, url=APPLY_URL):
    headers = {"X-Test-Credential": credential} if credential else {}
    return client.post(url, json={"approval_id": approval_id}, headers=headers)


def test_apply_runs_the_approved_restore_once_and_replays_the_recorded_result(approval_api, audit_events):
    approval = _approval_of(_request(approval_api.client))
    assert _approve(approval_api.client, approval)["state"] == "approved"

    applied = _apply(approval_api.client, approval["id"])

    assert applied.status_code == 200
    body = applied.json()
    assert (body["code"], body["status"], body["replayed"]) == (200, "success", False)
    assert body["approval_id"] == approval["id"]
    assert body["data"] == RESTORE_RESULT
    # Exactly one execution, with the approval's stored binding, no payload.
    assert approval_api.sandbox.restores == [
        {"node_id": 7, "archive_name": ARCHIVE_NAME, "review_digest": "c" * 64,
         "acknowledge_mismatch": False}
    ]
    record = restore_approvals.store.get(approval["id"])
    assert record.approval.state == "applied"
    # Every step is audited with IDs, digests and counts only.
    assert [(event.event, event.actor) for event in audit_events] == [
        ("approval.requested", "alice"),
        ("approval.approved", "alice"),
        ("approval.applied", "alice"),
        ("node.config_backup_restore", "alice"),
    ]
    applied_event, restore_event = audit_events[2], audit_events[3]
    assert applied_event.detail["approval_id"] == approval["id"]
    assert applied_event.detail["credential_id"] == CI_TOKEN
    assert applied_event.detail["backup"] == ARCHIVE_NAME
    assert applied_event.detail["restore_outcome"] == "restored"
    assert restore_event.detail["backup"] == ARCHIVE_NAME
    assert restore_event.detail["backup_digest"] == "b" * 64
    assert restore_event.detail["review_digest"] == "c" * 64
    assert restore_event.detail["counts"]["replace"] == 1
    assert restore_event.detail["restore_outcome"] == "restored"
    assert restore_event.detail["node_type"] == "qemu" and restore_event.detail["template"] == "vyos"

    replayed = _apply(approval_api.client, approval["id"])

    assert replayed.status_code == 200
    replay_body = replayed.json()
    assert replay_body == {**body, "replayed": True}
    assert len(approval_api.sandbox.restores) == 1
    # No configuration text anywhere in the responses or the audit trail.
    serialized = json.dumps([body, replay_body] + [event.detail for event in audit_events])
    assert DISK_OLD.decode() not in serialized and DISK_NEW.decode() not in serialized


@pytest.mark.parametrize("body", [
    {},
    {"approval_id": 1},
    {"approval_id": ""},
    {"approval_id": "x" * 129},
    {"approval_id": "a" * 24, "extra": True},
])
def test_the_apply_body_carries_only_the_opaque_approval_id(approval_api, body):
    response = approval_api.client.post(
        APPLY_URL, json=body, headers={"X-Test-Credential": CI_TOKEN})

    assert response.status_code == 422
    assert approval_api.sandbox.restores == []
    assert restore_approvals.store.for_actor("alice") == []


def test_a_signed_in_session_cannot_apply_a_restore_approval(approval_api):
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)

    response = _apply(approval_api.client, approval["id"], credential=None)

    assert (response.status_code, response.json()["reason"]) == (403, "credential_required")
    assert approval_api.sandbox.restores == []
    assert restore_approvals.store.get(approval["id"]).approval.state == "approved"


def test_another_token_or_account_cannot_apply_the_approval(approval_api):
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)

    by_other_token = _apply(approval_api.client, approval["id"], credential=LAPTOP_TOKEN)

    assert (by_other_token.status_code, by_other_token.json()["reason"]) == (404, "approval_unknown")
    # The same credential id riding on another account's principal.
    _PRINCIPALS[CI_TOKEN] = _restore_principal(CI_TOKEN, username="mallory")
    by_other_account = _apply(approval_api.client, approval["id"])

    assert (by_other_account.status_code, by_other_account.json()["reason"]) == (
        403, "approval_forbidden")
    assert approval_api.sandbox.restores == []
    assert restore_approvals.store.get(approval["id"]).approval.state == "approved"


def test_the_apply_url_must_match_the_approved_lab_node_and_archive(approval_api):
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    elsewhere = approval_api.env.settings.LABS_DIR / "elsewhere.json"
    elsewhere.write_text(json.dumps(approval_api.env.lab_data))

    foreign_lab = _apply(approval_api.client, approval["id"],
                         url=f"/api/labs/elsewhere.json/nodes/7/config-backups/"
                             f"{ARCHIVE_NAME}/apply-restore")
    other_node = _apply(approval_api.client, approval["id"],
                        url=f"/api/labs/cfg.json/nodes/99/config-backups/"
                            f"{ARCHIVE_NAME}/apply-restore")
    other_archive = _apply(
        approval_api.client, approval["id"],
        url=f"/api/labs/cfg.json/nodes/7/config-backups/20990101T000000Z-stopped.tar/apply-restore")
    missing_lab = _apply(approval_api.client, approval["id"],
                         url=f"/api/labs/nope.json/nodes/7/config-backups/"
                             f"{ARCHIVE_NAME}/apply-restore")

    assert (foreign_lab.status_code, foreign_lab.json()["reason"]) == (409, "approval_lab_mismatch")
    assert (other_node.status_code, other_node.json()["reason"]) == (409, "approval_target_mismatch")
    assert (other_archive.status_code, other_archive.json()["reason"]) == (
        409, "approval_target_mismatch")
    assert missing_lab.status_code == 404
    assert approval_api.sandbox.restores == []
    assert restore_approvals.store.get(approval["id"]).approval.state == "approved"

    # A lab the caller may not touch refuses before any binding check.
    from tests.conftest import _unregistered_lab_db
    approval_api.app.dependency_overrides[labs.get_db] = _unregistered_lab_db
    _PRINCIPALS[CI_TOKEN] = _restore_principal(CI_TOKEN)
    _PRINCIPALS[CI_TOKEN].user = SimpleNamespace(username="alice", role="user", folder="/team")
    denied = _apply(approval_api.client, approval["id"])
    assert (denied.status_code, denied.json()) == (
        403, {"code": 403, "status": "fail", "message": "Access denied."})


@pytest.mark.parametrize("state,reason", [
    ("pending", "approval_pending"),
    ("denied", "approval_denied"),
    ("stale", "approval_stale"),
])
def test_an_approval_that_was_not_approved_cannot_be_applied(approval_api, state, reason):
    approval = _approval_of(_request(approval_api.client))
    if state == "denied":
        approval_api.client.post(f"{MINE_RESTORE}/{approval['id']}/decision", json={"approve": False})
    else:
        record = restore_approvals.store.get(approval["id"])
        record.approval.stale_reason = "revision"
        restore_approvals._finish(record, state)

    response = _apply(approval_api.client, approval["id"])

    assert (response.status_code, response.json()["reason"]) == (409, reason)
    if state == "stale":
        assert response.json()["data"] == {"reason": "revision"}
    assert approval_api.sandbox.restores == []


def test_an_expired_approval_cannot_be_applied(approval_api):
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    restore_approvals.store.get(approval["id"]).expires_at = time.time() - 1

    response = _apply(approval_api.client, approval["id"])

    assert (response.status_code, response.json()["reason"]) == (409, "approval_expired")
    assert approval_api.sandbox.restores == []


def test_a_concurrent_apply_is_told_it_is_busy_and_replays_afterwards(approval_api):
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    approval_api.sandbox.gate = threading.Event()
    outcomes = {}

    def run():
        outcomes["first"] = _apply(approval_api.client, approval["id"])

    worker = threading.Thread(target=run)
    worker.start()
    deadline = time.time() + 10
    while not approval_api.sandbox.restores and time.time() < deadline:
        time.sleep(0.01)
    assert approval_api.sandbox.restores, "the approved restore never started"
    busy = _apply(TestClient(approval_api.app), approval["id"])

    assert (busy.status_code, busy.json()["reason"], busy.headers["retry-after"]) == (
        409, "approval_busy", "2")
    approval_api.sandbox.gate.set()
    worker.join(10)
    assert not worker.is_alive()
    first = outcomes["first"]
    assert (first.status_code, first.json()["replayed"]) == (200, False)
    assert len(approval_api.sandbox.restores) == 1
    replayed = _apply(approval_api.client, approval["id"])
    assert (replayed.status_code, replayed.json()["replayed"]) == (200, True)
    assert len(approval_api.sandbox.restores) == 1


def test_a_busy_lab_keeps_the_approval_valid_for_a_retry(approval_api, monkeypatch):
    import functools

    from app.services import lab_service
    from app.services.lab_lock import lab_lock, lab_lock_async

    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    monkeypatch.setattr(lab_service, "lab_lock_async", functools.partial(lab_lock_async, timeout_s=0.2))

    with lab_lock("cfg.json", approval_api.env.settings.LABS_DIR):
        busy = _apply(approval_api.client, approval["id"])

    assert (busy.status_code, busy.json()["reason"], busy.headers["retry-after"]) == (
        503, "lab_busy", "2")
    record = restore_approvals.store.get(approval["id"])
    assert record.approval.state == "approved"
    assert approval_api.sandbox.restores == []

    retried = _apply(approval_api.client, approval["id"])
    assert (retried.status_code, retried.json()["replayed"]) == (200, False)
    assert len(approval_api.sandbox.restores) == 1


def test_a_lab_moved_past_the_approval_is_stale_at_apply_without_restoring(approval_api, audit_events):
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    lab_file = approval_api.env.settings.LABS_DIR / "cfg.json"
    document = json.loads(lab_file.read_text())
    document["meta"]["revision"] = 4
    document["nodes"]["7"]["name"] = "vyos-7-renamed"
    lab_file.write_text(json.dumps(document))

    response = _apply(approval_api.client, approval["id"])

    assert (response.status_code, response.json()["reason"]) == (409, "approval_stale")
    assert response.json()["data"]["reason"] == "revision"
    assert response.json()["data"]["current_revision"] == 4
    # The revision is checked first: the node was never reached, nothing ran.
    assert approval_api.sandbox.restores == []
    assert restore_approvals.store.get(approval["id"]).approval.state == "stale"
    assert [(event.event, event.detail.get("reason")) for event in audit_events] == [
        ("approval.requested", None),
        ("approval.approved", None),
        ("approval.stale", "revision"),
    ]


@pytest.mark.parametrize("mutate,reason", [
    (lambda saved: saved["nodes"].pop("7"), "node_missing"),
    (lambda saved: saved["nodes"]["7"].update(name="vyos-7-renamed"), "node_changed"),
    (lambda saved: saved["nodes"]["7"].update(uuid="11111111-1111-1111-1111-111111111111"), "node_changed"),
    (lambda saved: saved.update(id="another-lab"), "lab_identity"),
])
def test_a_changed_lab_at_apply_consumes_the_approval_stale(approval_api, mutate, reason):
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    lab_file = approval_api.env.settings.LABS_DIR / "cfg.json"
    document = json.loads(lab_file.read_text())
    mutate(document)
    lab_file.write_text(json.dumps(document))

    response = _apply(approval_api.client, approval["id"])

    assert (response.status_code, response.json()["reason"]) == (409, "approval_stale")
    data = response.json()["data"]
    assert data["reason"] == reason
    if reason == "lab_identity":
        assert "current_revision" not in data
    else:
        assert data["current_revision"] == 0
    assert approval_api.sandbox.restores == []
    assert restore_approvals.store.get(approval["id"]).approval.state == "stale"


@pytest.mark.parametrize("error,reason", [
    (ConfigBackupError("stale_review", "The node's configuration changed since the review.", status=409),
     "stale_review"),
    (ConfigBackupError("node_running", "Stop the node first.", status=409), "node_running"),
    (ConfigBackupError("mismatch_ack_required", "Acknowledge the mismatch.", status=409),
     "mismatch_ack_required"),
    (ConfigBackupError("backup_not_found", "No configuration backup named x is available.", status=404),
     "backup_not_found"),
    (ConfigBackupError("invalid_backup", "The archive failed verification.", status=422), "invalid_backup"),
])
def test_a_runtime_stale_at_apply_consumes_the_approval_before_any_write(
        approval_api, audit_events, error, reason):
    """The runtime recomputed the review under its locks and refused: the
    approval is consumed as stale, nothing was staged or published, and the
    typed reason rides the stale answer."""
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    approval_api.sandbox.restore_error = error

    response = _apply(approval_api.client, approval["id"])

    assert (response.status_code, response.json()["reason"]) == (409, "approval_stale")
    assert response.json()["data"]["reason"] == reason
    assert response.json()["data"]["detail"] == error.message
    assert restore_approvals.store.get(approval["id"]).approval.state == "stale"
    assert [(event.event, event.detail.get("reason")) for event in audit_events] == [
        ("approval.requested", None),
        ("approval.approved", None),
        ("approval.stale", reason),
    ]


@pytest.mark.parametrize("error,status,reason", [
    (DiskOpError(500, "Publishing failed.", reason="restore_publish_failed"), 500,
     "restore_publish_failed"),
    (ConfigBackupError("config_backup_unsupported", "No recipe.", status=422), 422,
     "config_backup_unsupported"),
    (NodeRuntimeError("Local only."), 400, None),
    (PermissionError("Access denied."), 403, None),
])
def test_a_deterministic_restore_failure_is_recorded_and_replayed(
        approval_api, audit_events, error, status, reason):
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    approval_api.sandbox.restore_error = error

    failed = _apply(approval_api.client, approval["id"])

    assert failed.status_code == status
    body = failed.json()
    assert (body["code"], body["status"], body["replayed"]) == (status, "fail", False)
    if reason is not None:
        assert body["reason"] == reason
    record = restore_approvals.store.get(approval["id"])
    assert record.approval.state == "applied"
    # The failure is audited as an outcome, IDs/digests/reason only.
    restore_event = audit_events[-1]
    assert restore_event.event == "node.config_backup_restore"
    assert restore_event.detail["outcome"] == "failed"
    assert restore_event.detail["reason"] == (reason or "error")
    assert restore_event.detail["backup"] == ARCHIVE_NAME
    assert restore_event.detail["review_digest"] == "c" * 64
    serialized = json.dumps([event.detail for event in audit_events])
    assert DISK_OLD.decode() not in serialized and DISK_NEW.decode() not in serialized

    replayed = _apply(approval_api.client, approval["id"])

    assert replayed.status_code == status
    assert replayed.json() == {**body, "replayed": True}
    assert len(approval_api.sandbox.restores) == 1


def test_an_unexpected_restore_error_is_recorded_as_a_500_and_replayed(approval_api, audit_events):
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    approval_api.sandbox.restore_error = RuntimeError("boom")

    failed = _apply(approval_api.client, approval["id"])

    assert failed.status_code == 500
    body = failed.json()
    assert (body["code"], body["status"], body["reason"], body["replayed"]) == (
        500, "fail", "internal_error", False)
    assert "data" not in body, "an unexpected error carries no config content"
    assert restore_approvals.store.get(approval["id"]).approval.state == "applied"
    # Nothing is audited as a restore outcome: the failure is not deterministic.
    assert [event.event for event in audit_events] == [
        "approval.requested", "approval.approved", "approval.applied",
    ]
    assert audit_events[-1].detail["outcome"] == "failed"
    assert audit_events[-1].detail["reason"] == "internal_error"

    replayed = _apply(approval_api.client, approval["id"])

    assert replayed.status_code == 500
    assert replayed.json() == {**body, "replayed": True}
    assert len(approval_api.sandbox.restores) == 1


def test_apply_on_a_cluster_node_returns_the_operation_metadata(approval_api, monkeypatch):
    """A node owned by another compute host routes the whole restore; only the
    metadata/digest/count/outcome fields come back."""
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    operations = []

    class FakeCluster:
        loaded = True

        def run_operation(self, action, lab_data, entry, **extra):
            operations.append((action, lab_data["id"], dict(entry), extra))
            return {**ROUTED_RESTORE_RESULT, "payload": "text must never ride an operation record"}

    approval_api.sandbox.delegate = approval_api.sandbox.real_restore
    _route_restore_to(FakeCluster(), monkeypatch)

    applied = _apply(approval_api.client, approval["id"])

    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert body["data"] == ROUTED_RESTORE_RESULT
    entry = {"lab_id": "lab-cfg", "node_id": 7, "revision": 4}
    assert operations == [(
        "config_restore", "lab-cfg", entry,
        {"archive_name": ARCHIVE_NAME, "review_digest": "c" * 64, "acknowledge_mismatch": False},
    )]
    assert "payload" not in json.dumps(body)


def test_the_apply_route_never_stores_credentials_or_payload(approval_api):
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    _apply(approval_api.client, approval["id"])

    record = restore_approvals.store.get(approval["id"])
    assert record.apply_status == 200
    assert record.apply_body["approval_id"] == approval["id"]
    assert record.apply_body["replayed"] is False
    serialized = json.dumps(record.apply_body)
    assert DISK_OLD.decode() not in serialized and DISK_NEW.decode() not in serialized
    assert "payload" not in serialized


# -- the recorded outcome reads back through the approval's GET -------------------


def _get_approval(client, approval_id, credential=CI_TOKEN):
    headers = {"X-Test-Credential": credential} if credential else {}
    return client.get(f"{RESTORE_APPROVALS}/{approval_id}", headers=headers)


def test_a_successful_apply_outcome_reads_back_through_the_approval_get(approval_api):
    """A client that lost the apply response reads the recorded outcome by GET."""
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    applied = _apply(approval_api.client, approval["id"])
    assert applied.status_code == 200

    fetched = _get_approval(approval_api.client, approval["id"])

    assert fetched.status_code == 200
    outcome = fetched.json()["data"]["apply"]
    assert outcome == {"status": 200, "outcome": "restored",
                       "reason": None, "counts": {"create": 0, "replace": 1,
                                                  "unchanged": 0, "disk_only": 0}}
    assert fetched.json()["data"]["state"] == "applied"
    # Metadata only: no configuration text in the recorded outcome.
    serialized = json.dumps(fetched.json()["data"])
    assert DISK_OLD.decode() not in serialized and DISK_NEW.decode() not in serialized
    # The repeated apply still replays the recorded result, unchanged.
    replayed = _apply(approval_api.client, approval["id"])
    assert (replayed.status_code, replayed.json()["replayed"]) == (200, True)
    assert replayed.json()["data"] == RESTORE_RESULT


@pytest.mark.parametrize("error,status,reason", [
    (DiskOpError(500, "Publishing failed.", reason="restore_publish_failed"), 500,
     "restore_publish_failed"),
    (RuntimeError("boom"), 500, "internal_error"),
])
def test_a_failed_apply_outcome_reads_back_through_the_approval_get(
        approval_api, error, status, reason):
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    approval_api.sandbox.restore_error = error
    failed = _apply(approval_api.client, approval["id"])
    assert failed.status_code == status

    fetched = _get_approval(approval_api.client, approval["id"])

    assert fetched.status_code == 200
    outcome = fetched.json()["data"]["apply"]
    assert outcome["status"] == status
    assert outcome["outcome"] == "failed"
    assert outcome["reason"] == reason
    assert outcome["counts"] is None
    assert fetched.json()["data"]["state"] == "applied"
    # No payload or diff text even on the failure outcome.
    serialized = json.dumps(fetched.json()["data"])
    assert DISK_OLD.decode() not in serialized and DISK_NEW.decode() not in serialized
    # And the failure still replays as the exact recorded outcome.
    replayed = _apply(approval_api.client, approval["id"])
    assert replayed.status_code == status
    assert replayed.json()["replayed"] is True


def test_a_node_started_mid_publish_consumes_the_approval_stale(approval_api, audit_events):
    """A publisher-side node_running is the lab no longer being what was
    approved: the approval is consumed as stale, not recorded as a permanent
    deterministic failure, and nothing was written."""
    approval = _approval_of(_request(approval_api.client))
    _approve(approval_api.client, approval)
    approval_api.sandbox.restore_error = DiskOpError(
        409, "The node started while the restore was publishing.", reason="node_running")

    response = _apply(approval_api.client, approval["id"])

    assert (response.status_code, response.json()["reason"]) == (409, "approval_stale")
    assert response.json()["data"]["reason"] == "node_running"
    record = restore_approvals.store.get(approval["id"])
    assert record.approval.state == "stale"
    assert record.apply_body is None, "a stale refusal is not a recorded apply outcome"
    # A retry answers the stale state; it never replays as a deterministic failure.
    retry = _apply(approval_api.client, approval["id"])
    assert (retry.status_code, retry.json()["reason"]) == (409, "approval_stale")
    assert retry.json()["data"] == {"reason": "node_running"}
    # The outcome never appears on the approval read either.
    fetched = _get_approval(approval_api.client, approval["id"])
    assert fetched.json()["data"]["apply"] is None
    assert [(event.event, event.detail.get("reason")) for event in audit_events] == [
        ("approval.requested", None),
        ("approval.approved", None),
        ("approval.stale", "node_running"),
    ]


# -- the approval read binds to its lab, node and archive (#767, task 12b) -------


def test_the_approval_read_is_bound_to_its_lab_node_and_archive(approval_api):
    """#767 task 12a review: the GET must not answer an approval id fetched
    from another lab path, node or archive in the URL."""
    approval = _approval_of(_request(approval_api.client))
    elsewhere = approval_api.env.settings.LABS_DIR / "elsewhere.json"
    elsewhere.write_text(json.dumps(approval_api.env.lab_data))

    wrong_lab = approval_api.client.get(
        f"/api/labs/elsewhere.json/nodes/7/config-backups/{ARCHIVE_NAME}/restore/approvals/"
        f"{approval['id']}", headers={"X-Test-Credential": CI_TOKEN})
    wrong_node = approval_api.client.get(
        f"{RESTORE_APPROVALS.replace('/nodes/7/', '/nodes/99/')}/{approval['id']}",
        headers={"X-Test-Credential": CI_TOKEN})
    wrong_archive = approval_api.client.get(
        f"/api/labs/cfg.json/nodes/7/config-backups/20990101T000000Z-stopped.tar/restore/approvals/"
        f"{approval['id']}", headers={"X-Test-Credential": CI_TOKEN})
    right = approval_api.client.get(f"{RESTORE_APPROVALS}/{approval['id']}",
                                    headers={"X-Test-Credential": CI_TOKEN})

    assert (wrong_lab.status_code, wrong_lab.json()["reason"]) == (404, "approval_unknown")
    assert (wrong_node.status_code, wrong_node.json()["reason"]) == (404, "approval_unknown")
    assert (wrong_archive.status_code, wrong_archive.json()["reason"]) == (404, "approval_unknown")
    assert right.status_code == 200 and right.json()["data"]["id"] == approval["id"]
