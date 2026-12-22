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

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import node_config_backup as backup_module
from app.services import node_config_restore as restore_module
from app.services.node_config_backup import ConfigBackupError
from app.services.node_config_restore import (
    GuestfishRestoreProcessRunner,
    GuestfishRestoreRunner,
    ResolvedRestoreFile,
    RestoreWrite,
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
