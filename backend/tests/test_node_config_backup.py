# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Node configuration backups (#428): recipes, engine, service and routes.

Everything here is hermetic: guestfish and QMP are fakes injected into the
engine; no appliance, hypervisor or host tool is required.
"""

import builtins
import hashlib
import io
import json
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from app.routers import labs
from app.services import node_config_backup as engine_module
from app.services.node_config_backup import (
    ConfigBackupEngine,
    ConfigBackupError,
    ConfigBackupFileSpec,
    ConfigBackupRecipe,
    GuestfishProcessRunner,
    list_config_backup_archives,
    open_config_backup_archive,
)
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.template_service import TemplateError, TemplateService, invalidate_template_cache

REPO_ROOT = Path(__file__).resolve().parents[2]

CONFIG_BOOT = b"set interfaces ethernet eth0 address 'dhcp'\n"
CONFIG_JSON = b'{"interfaces": {}}\n'

RECIPE = ConfigBackupRecipe(
    notes="VyOS persistent configuration",
    files=(
        ConfigBackupFileSpec(path="/config/config.boot"),
        ConfigBackupFileSpec(path="/config/config.json", optional=True),
    ),
)

#: The shipped VyOS rolling images are live-boot disks: the saved config
#: lives under /boot/<version>/rw/... on the persistence filesystem (#704).
VYOS_VERSION = "2026.11.20-0016-rolling"
WILDCARD_PATH = "/boot/*/rw/opt/vyatta/etc/config/config.boot"
WILDCARD_RECIPE = ConfigBackupRecipe(
    notes="VyOS persistent configuration (live-boot overlay)",
    files=(ConfigBackupFileSpec(path=WILDCARD_PATH),),
)

#: What the fake QMP query reports for the live overlay's image size.
_FAKE_DISK_SIZE = 1 << 20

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

PLAIN_TEMPLATE = """\
type: qemu
name: Plain
description: test template without a recipe
icon_type: router
cpu: 1
ram: 512
ethernet: 2
console_type: telnet
"""

BASE_TEMPLATE = """\
type: qemu
name: T
description: t
icon_type: router
cpu: 1
ram: 512
ethernet: 1
console_type: telnet
"""


def _write_template(directory: Path, key: str, body: str) -> Path:
    path = directory / f"{key}.yml"
    path.write_text(body)
    return path


# ---------------------------------------------------------------------------
# Fixtures and fakes
# ---------------------------------------------------------------------------


@pytest.fixture
def backup_env(monkeypatch, tmp_path):
    labs_dir = tmp_path / "labs"
    images_dir = tmp_path / "images"
    tmp_dir = tmp_path / "runtime"
    templates_dir = tmp_path / "templates"
    for directory in (labs_dir, images_dir, tmp_dir, templates_dir):
        directory.mkdir()
    settings = SimpleNamespace(
        LABS_DIR=labs_dir,
        IMAGES_DIR=images_dir,
        TMP_DIR=tmp_dir,
        TEMPLATES_DIR=templates_dir,
        DOCKER_HOST="unix:///unused",
    )
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.node_config_backup.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.html5_service.get_settings", lambda: settings)
    _write_template(templates_dir, "vyos", VYOS_TEMPLATE)
    _write_template(templates_dir, "plain", PLAIN_TEMPLATE)
    invalidate_template_cache()

    lab_id = "lab-cfg"
    lab_dir = tmp_dir / lab_id
    work_dir = lab_dir / "7"
    work_dir.mkdir(parents=True)
    lab_data = {
        "schema": 2,
        "id": lab_id,
        "meta": {"name": "cfg"},
        "nodes": {
            "7": {
                "id": 7,
                "name": "vyos-7",
                "type": "qemu",
                "template": "vyos",
                "image": "vyos-sandbox",
                "console": "telnet",
                "ram": 1024,
                "ethernet": 2,
                "interfaces": [],
                "extras": {},
            }
        },
        "networks": {},
        "links": [],
    }
    NodeRuntimeService.reset_registry()
    service = NodeRuntimeService()
    yield SimpleNamespace(
        images_dir=images_dir,
        lab_data=lab_data,
        lab_dir=lab_dir,
        service=service,
        settings=settings,
        templates_dir=templates_dir,
        work_dir=work_dir,
    )
    NodeRuntimeService.reset_registry()
    invalidate_template_cache()


class FakeGuestfish:
    """Stands in for the read-only guestfish sessions: writes the files a
    real extraction would have downloaded. It reports no provenance — the
    engine records ``("unknown", "")`` for it, the fields are
    informational."""

    def __init__(self, files: dict[str, bytes] | None = None):
        self.files = dict(files or {})
        self.calls: list[tuple[Path, str, list[str], Path]] = []

    def extract(self, disk, image_format, files, staging_dir):
        self.calls.append((Path(disk), image_format, list(files), Path(staging_dir)))
        extracted: dict[str, Path] = {}
        sources: dict[str, tuple[str, str]] = {}
        for index, spec in enumerate(files):
            if spec.path not in self.files:
                continue
            host_path = Path(staging_dir) / str(index) / Path(spec.path).name
            host_path.parent.mkdir(parents=True, exist_ok=True)
            host_path.write_bytes(self.files[spec.path])
            extracted[spec.path] = host_path
            sources[spec.path] = ("unknown", "")
        return extracted, sources


class FakeGuestfishDisk:
    """A scripted disk behind ``subprocess.run`` for the default runner.

    Models what the appliance would see: ``filesystems`` maps partition
    devices to their ``list-filesystems`` types; ``files`` and ``listings``
    map a path inside a filesystem (keyed ``device + path``) to its bytes
    and to the raw ``ls`` output (decoys the charset filter must skip
    included); ``mount_failures`` names devices whose ``mount-ro`` fails
    mid-session. Records every session's command and script for
    assertions.
    """

    def __init__(
        self,
        *,
        filesystems: dict[str, str],
        files: dict[str, bytes] | None = None,
        listings: dict[str, str] | None = None,
        mount_failures: set[str] | None = None,
    ):
        self.filesystems = dict(filesystems)
        self.files = dict(files or {})
        self.listings = dict(listings or {})
        self.mount_failures = set(mount_failures or ())
        self.commands: list[list[str]] = []
        self.scripts: list[list[str]] = []
        self._mounts: dict[str, str] = {}  # mountpoint -> device (this session)

    def run(self, command, input=None, stdout=None, stderr=None, text=True, timeout=None):
        assert stderr == engine_module.subprocess.STDOUT  # merged, marker-safe
        script = input.splitlines()
        self.commands.append(list(command))
        self.scripts.append(script)
        self._mounts = {}
        out: list[str] = []
        for line in script:
            body = line[1:] if line.startswith("-") else line
            head, _, rest = body.partition(" ")
            if head == "list-partitions":
                out += list(self.filesystems)
            elif head == "list-filesystems":
                out += [f"{device}: {fs_type}" for device, fs_type in self.filesystems.items()]
            elif head == "mkmountpoint":
                pass
            elif head == "mount-ro":
                device, _, mountpoint = rest.partition(" ")
                if device in self.mount_failures:
                    out.append(
                        f"libguestfs: error: mount_ro: {device} on {mountpoint}: "
                        "input/output error"
                    )
                else:
                    self._mounts[mountpoint] = device
            elif head == "ls":
                out.append(self._listing(rest))
            elif head == "echo":
                out.append(rest)
            elif head == "download":
                guest, _, host = rest.partition(" ")
                payload = self._payload(guest)
                if payload is None:
                    out.append(
                        f"libguestfs: error: download: {guest}: No such file or directory"
                    )
                else:
                    target = Path(host)
                    # Real guestfish opens the host file with open(2): it
                    # never creates missing parent directories (a latent
                    # runner bug shipped in #702 and surfaced live in #704 —
                    # the fake must not hide it).
                    if not target.parent.is_dir():
                        out.append(
                            f"libguestfs: error: {host}: No such file or directory"
                        )
                    else:
                        target.write_bytes(payload)
            # run/exit produce no output
        return SimpleNamespace(
            returncode=0,
            stdout="\n".join(out) + ("\n" if out else ""),
            stderr=None,
        )

    def _resolve(self, path: str) -> tuple[str, str] | None:
        """The (device, filesystem-relative path) behind an appliance path."""
        for mountpoint in sorted(self._mounts, key=len, reverse=True):
            if path.startswith(mountpoint + "/"):
                return self._mounts[mountpoint], path[len(mountpoint):]
        return None

    def _listing(self, path: str) -> str:
        resolved = self._resolve(path)
        if resolved is None:
            return f"libguestfs: error: ls: {path}: No such file or directory"
        device, relative = resolved
        listing = self.listings.get(device + relative)
        if listing is None:
            return f"libguestfs: error: ls: {path}: No such file or directory"
        return listing

    def _payload(self, path: str) -> bytes | None:
        resolved = self._resolve(path)
        if resolved is None:
            return None
        device, relative = resolved
        return self.files.get(device + relative)


def _vyos_like_disk() -> FakeGuestfishDisk:
    """The shipped VyOS rolling image's shape: a 1MB non-filesystem sda1,
    a vfat EFI sda2 (no /boot), and the ext4 persistence sda3 whose /boot
    holds one version directory (plus entries the charset filter must
    skip)."""
    return FakeGuestfishDisk(
        filesystems={"/dev/sda1": "unknown", "/dev/sda2": "vfat", "/dev/sda3": "ext4"},
        files={
            f"/dev/sda3/boot/{VYOS_VERSION}/rw/opt/vyatta/etc/config/config.boot": CONFIG_BOOT
        },
        listings={f"/dev/sda3/boot": f".\n..\nlost+found\n{VYOS_VERSION}"},
    )


class FakeQmpSession:
    """A scripted QMP transport: knows the live overlay (plus the protocol
    node beneath it and the CD-ROM, as a real hypervisor reports), simulates
    a backup job that walks the scripted statuses, and creates the target."""

    def __init__(self, overlay: Path, *, statuses=("running", "concluded"), job_error=None):
        self.overlay = overlay
        self.statuses = list(statuses)
        self.job_error = job_error
        self.job_ids: list[str] = []
        self.calls: list[tuple[str, dict | None]] = []

    def __call__(self, command, arguments=None):
        self.calls.append((command, arguments))
        if command == "query-named-block-nodes":
            return {"return": [
                {"node-name": "cd0", "drv": "raw", "file": "/images/cdrom.iso"},
                # The protocol node beneath the overlay reports the same file.
                {"node-name": "#block217", "drv": "file", "file": str(self.overlay),
                 "image": {"virtual-size": 197120}},
                {"node-name": "drive0", "drv": "qcow2", "file": str(self.overlay),
                 "image": {"virtual-size": _FAKE_DISK_SIZE}},
                # The BACKING image node: qcow2, same basename, different
                # directory — exact-path matching must skip it.
                {"node-name": "#block373", "drv": "qcow2",
                 "file": "/images/qemu/vyos-clean/virtioa.qcow2",
                 "image": {"virtual-size": 8589934592}},
            ]}
        if command == "blockdev-add":
            # The engine pre-creates the raw target; QEMU only opens it.
            return {"return": {}}
        if command == "blockdev-backup":
            self.job_ids.append(arguments["job-id"])
            return {"return": {}}
        if command == "query-jobs":
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            jobs = [{"id": job_id, "status": status} for job_id in self.job_ids]
            if self.job_error is not None:
                jobs[0]["error"] = self.job_error
            return {"return": jobs}
        if command in ("job-dismiss", "blockdev-del"):
            return {"return": {}}
        raise AssertionError(f"unexpected QMP command: {command}")


def _pin_time(monkeypatch, moment: datetime) -> None:
    monkeypatch.setattr(engine_module, "_utc_now", lambda: moment)


def _fake_extraction(monkeypatch, files: dict[str, bytes]) -> None:
    """Give the real service a real engine with a fake guestfish session."""
    monkeypatch.setattr(
        "app.services.node_runtime_service.ConfigBackupEngine",
        lambda: ConfigBackupEngine(guestfish_runner=FakeGuestfish(files)),
    )


def _capture(
    backup_env, guestfish, recipe=RECIPE, running=False, transport_factory=None,
):
    engine = ConfigBackupEngine(
        guestfish_runner=guestfish, qmp_transport=transport_factory
    )
    node = backup_env.lab_data["nodes"]["7"]
    return engine.capture(backup_env.lab_dir, backup_env.work_dir, node, recipe, running)


def _command_names(transport) -> list[str]:
    return [command for command, _ in transport.calls]


# ---------------------------------------------------------------------------
# Recipe validation (template service)
# ---------------------------------------------------------------------------


def test_builtin_vyos_template_declares_the_live_boot_recipe(backup_env):
    backup_env.settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    invalidate_template_cache()
    try:
        recipe = TemplateService().config_backup_recipe("qemu", "vyos")
    finally:
        backup_env.settings.TEMPLATES_DIR = backup_env.templates_dir
        invalidate_template_cache()
    assert recipe == ConfigBackupRecipe(
        notes="VyOS persistent configuration (live-boot overlay)",
        files=(ConfigBackupFileSpec(path=WILDCARD_PATH, optional=False),),
    )


def test_valid_recipe_parses_with_optional_flag(backup_env):
    _write_template(
        backup_env.templates_dir,
        "good",
        BASE_TEMPLATE
        + "config_backup:\n"
        + '  notes: "n"\n'
        + "  files:\n"
        + "    - path: /config/config.boot\n"
        + "    - path: /config/config.json\n"
        + "      optional: true\n",
    )
    recipe = TemplateService().config_backup_recipe("qemu", "good")
    assert recipe.as_declared() == {
        "notes": "n",
        "files": [
            {"path": "/config/config.boot", "optional": False},
            {"path": "/config/config.json", "optional": True},
        ],
    }


def test_valid_recipe_accepts_one_wildcard_segment(backup_env):
    """Filesystem-relative paths may declare one whole ``*`` segment (#704):
    the shipped VyOS live-boot recipe resolves the boot version with it."""
    _write_template(
        backup_env.templates_dir,
        "wild",
        BASE_TEMPLATE
        + "config_backup:\n"
        + '  notes: "n"\n'
        + "  files:\n"
        + f"    - path: {WILDCARD_PATH}\n",
    )
    recipe = TemplateService().config_backup_recipe("qemu", "wild")
    assert recipe.files == (ConfigBackupFileSpec(path=WILDCARD_PATH),)


@pytest.mark.parametrize(
    "path",
    [
        # two wildcard segments
        "/boot/*/rw/*/config.boot",
        "/*/*/config.boot",
        # '*' inside a segment, not a whole segment
        "/config/x*y",
        "/config*",
        # the whole path is the wildcard: nothing literal to anchor it
        "/*",
    ],
)
def test_recipe_wildcards_outside_the_rules_are_refused(backup_env, path):
    _write_template(
        backup_env.templates_dir,
        "wildbad",
        BASE_TEMPLATE
        + "config_backup:\n  files:\n    - path: "
        + json.dumps(path)
        + "\n",
    )
    with pytest.raises(TemplateError):
        TemplateService().list_templates("qemu")


def test_templates_without_a_recipe_have_none(backup_env):
    assert TemplateService().config_backup_recipe("qemu", "plain") is None


@pytest.mark.parametrize(
    "block",
    [
        # not an object
        "config_backup: yes\n",
        # empty files list
        "config_backup:\n  files: []\n",
        # missing files entirely
        "config_backup:\n  notes: n\n",
        # relative path
        "config_backup:\n  files:\n    - path: config.boot\n",
        # traversal segment
        "config_backup:\n  files:\n    - path: /config/../etc/shadow\n",
        # whitespace in the path (would break the guestfish stream and members)
        "config_backup:\n  files:\n    - path: '/config/my config.boot'\n",
        # control characters (YAML double-quoted escapes)
        "config_backup:\n  files:\n    - path: \"/config/a\\tb\"\n",
        "config_backup:\n  files:\n    - path: \"/config/a\\nb\"\n",
        # characters outside the allowed set
        "config_backup:\n  files:\n    - path: \"/config/config:$(reboot)\"\n",
        # duplicate paths
        "config_backup:\n  files:\n    - path: /a\n    - path: /a\n",
        # unknown block key
        "config_backup:\n  unknown: 1\n  files:\n    - path: /a\n",
        # unknown file key
        "config_backup:\n  files:\n    - path: /a\n      mode: 0600\n",
        # optional not a boolean
        "config_backup:\n  files:\n    - path: /a\n      optional: 'no'\n",
        # more than the maximum entries
        "config_backup:\n  files:\n"
        + "".join(f"    - path: /f{i}\n" for i in range(engine_module.MAX_RECIPE_FILES + 1)),
    ],
)
def test_invalid_recipe_blocks_are_refused_at_load_time(backup_env, block):
    _write_template(backup_env.templates_dir, "bad", BASE_TEMPLATE + block)
    with pytest.raises(TemplateError):
        TemplateService().list_templates("qemu")


@pytest.mark.parametrize(
    "path",
    [
        "/config/my config.boot",
        "/config/a\tb",
        "/config/a\nb",
        "/c:d",
        "/λ",
        "/config/#frag",
    ],
)
def test_recipe_paths_outside_the_allowed_charset_are_refused(backup_env, path):
    """The path travels verbatim on the guestfish command stream and its
    resolved entries become archive member names, so only letters, digits
    and ``/ . _ -`` (plus one whole ``*`` segment) survive."""
    _write_template(
        backup_env.templates_dir,
        "charset",
        BASE_TEMPLATE
        + "config_backup:\n  files:\n    - path: "
        + json.dumps(path)
        + "\n",
    )
    with pytest.raises(TemplateError) as refused:
        TemplateService().list_templates("qemu")
    assert "letters, digits, '/', '.', '_', '-'" in str(refused.value)


# ---------------------------------------------------------------------------
# Engine: stopped flow
# ---------------------------------------------------------------------------


def test_stopped_capture_writes_archive_with_manifest(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"overlay")
    guestfish = FakeGuestfish({"/config/config.boot": CONFIG_BOOT, "/config/config.json": CONFIG_JSON})

    manifest = _capture(backup_env, guestfish)

    archive = backup_env.work_dir / "config-backups" / "20261213T123456Z-stopped.tar"
    assert archive.is_file()
    assert manifest["name"] == archive.name
    assert manifest["method"] == "guestfish-ro"
    assert manifest["consistency"] == "stopped-clean"
    assert manifest["source_disk"] == "virtioa.qcow2"
    assert manifest["captured_at"] == "2026-12-13T12:34:56Z"
    assert manifest["lab"] == "lab-cfg"
    assert manifest["node_id"] == 7
    assert manifest["node_name"] == "vyos-7"
    assert manifest["template"] == "vyos"
    assert manifest["image"] == "vyos-sandbox"
    assert manifest["recipe"] == RECIPE.as_declared()
    assert manifest["notes"] == []

    boot, extra = manifest["files"]
    assert boot == {
        "path": "/config/config.boot",
        "member": "files/0/config.boot",
        "bytes": len(CONFIG_BOOT),
        "sha256": hashlib.sha256(CONFIG_BOOT).hexdigest(),
        # FakeGuestfish reports no provenance; the fields are informational.
        "fs": "unknown",
        "disk_path": "",
    }
    assert extra["path"] == "/config/config.json"
    assert extra["member"] == "files/1/config.json"

    with tarfile.open(archive, "r:") as tar:
        members = {member.name: member for member in tar.getmembers()}
        assert set(members) == {"manifest.json", "files/0/config.boot", "files/1/config.json"}
        stored_manifest = json.loads(tar.extractfile("manifest.json").read())
        assert stored_manifest == {
            key: value for key, value in manifest.items() if key not in ("name", "digest")
        }
        assert tar.extractfile("files/0/config.boot").read() == CONFIG_BOOT
        assert tar.extractfile("files/1/config.json").read() == CONFIG_JSON
        assert all(member.mode == 0o600 for member in members.values())
    manifest_bytes = json.dumps(stored_manifest, indent=2, sort_keys=True).encode("utf-8")
    assert manifest["digest"] == hashlib.sha256(manifest_bytes).hexdigest()

    # One read-only session on the overlay, with the recipe's file specs.
    assert guestfish.calls == [
        (overlay, "qcow2", list(RECIPE.files), guestfish.calls[0][3])
    ]
    staging = guestfish.calls[0][3]
    assert not staging.exists()  # staging is cleaned up
    assert (backup_env.work_dir / "config-backups").stat().st_mode & 0o777 == 0o700


def test_stopped_capture_without_overlay_reads_the_resolved_image(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    image = backup_env.images_dir / "qemu" / "vyos-sandbox" / "hda.qcow2"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"base image")
    guestfish = FakeGuestfish({"/config/config.boot": CONFIG_BOOT})

    manifest = _capture(backup_env, guestfish)

    assert guestfish.calls[0][0] == image
    assert guestfish.calls[0][1] == "qcow2"
    assert manifest["source_disk"] == "hda.qcow2"


def test_stopped_capture_without_any_disk_refuses(backup_env):
    engine = ConfigBackupEngine(guestfish_runner=FakeGuestfish({}))
    with pytest.raises(ConfigBackupError) as refused:
        engine.capture(
            backup_env.lab_dir, backup_env.work_dir,
            backup_env.lab_data["nodes"]["7"], RECIPE, running=False,
        )
    assert refused.value.reason == "no_disk"
    assert "no disk to back up" in refused.value.message


def test_required_file_missing_fails_naming_the_path(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")

    with pytest.raises(ConfigBackupError) as refused:
        _capture(backup_env, FakeGuestfish({}))

    assert refused.value.reason == "file_missing"
    assert "/config/config.boot" in refused.value.message
    assert list((backup_env.work_dir / "config-backups").glob("*.tar")) == []


def test_optional_file_missing_is_skipped_with_a_note(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")

    manifest = _capture(backup_env, FakeGuestfish({"/config/config.boot": CONFIG_BOOT}))

    assert manifest["notes"] == [
        "skipped optional file /config/config.json: not present on the disk"
    ]
    assert [entry["path"] for entry in manifest["files"]] == ["/config/config.boot"]
    with tarfile.open(backup_env.work_dir / "config-backups" / "20261213T123456Z-stopped.tar", "r:") as tar:
        assert {member.name for member in tar.getmembers()} == {
            "manifest.json", "files/0/config.boot"
        }


def test_missing_wildcard_target_fails_naming_the_pattern(backup_env, monkeypatch):
    """A wildcard recipe that resolves to nothing reports the pattern
    itself, so the operator sees which declaration came up empty."""
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")

    with pytest.raises(ConfigBackupError) as refused:
        _capture(backup_env, FakeGuestfish({}), recipe=WILDCARD_RECIPE)

    assert refused.value.reason == "file_missing"
    assert WILDCARD_PATH in refused.value.message
    assert list((backup_env.work_dir / "config-backups").glob("*.tar")) == []


def test_optional_wildcard_target_missing_is_noted(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    recipe = ConfigBackupRecipe(
        notes=None,
        files=(ConfigBackupFileSpec(path=WILDCARD_PATH, optional=True),),
    )

    manifest = _capture(backup_env, FakeGuestfish({}), recipe=recipe)

    assert manifest["files"] == []
    assert manifest["notes"] == [
        f"skipped optional file {WILDCARD_PATH}: not present on the disk"
    ]
    with tarfile.open(backup_env.work_dir / "config-backups" / "20261213T123456Z-stopped.tar", "r:") as tar:
        assert {member.name for member in tar.getmembers()} == {"manifest.json"}


def test_engine_manifest_records_provenance_from_the_default_runner(
    backup_env, monkeypatch
):
    """With the real runner (a scripted disk behind subprocess.run), the
    manifest names the filesystem the file came from and the path inside
    it — the wildcard resolved, no mountpoint prefix."""
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    staged = _vyos_like_disk()
    monkeypatch.setattr(engine_module.subprocess, "run", staged.run)
    monkeypatch.setattr(engine_module, "_guestfish_binary", lambda: "/usr/bin/guestfish")

    manifest = _capture(backup_env, None, recipe=WILDCARD_RECIPE)

    assert manifest["files"] == [
        {
            "path": WILDCARD_PATH,
            "member": "files/0/config.boot",
            "bytes": len(CONFIG_BOOT),
            "sha256": hashlib.sha256(CONFIG_BOOT).hexdigest(),
            "fs": "/dev/sda3",
            "disk_path": f"/boot/{VYOS_VERSION}/rw/opt/vyatta/etc/config/config.boot",
        }
    ]
    with tarfile.open(backup_env.work_dir / "config-backups" / "20261213T123456Z-stopped.tar", "r:") as tar:
        assert tar.extractfile("files/0/config.boot").read() == CONFIG_BOOT


def test_second_capture_in_the_same_second_never_overwrites(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    guestfish = FakeGuestfish({"/config/config.boot": CONFIG_BOOT})

    first = _capture(backup_env, guestfish)
    second = _capture(backup_env, guestfish)

    assert first["name"] == "20261213T123456Z-stopped.tar"
    assert second["name"] == "20261213T123456Z-stopped-2.tar"
    # Both remain readable: the suffixed name is a valid archive name.
    with open_config_backup_archive(backup_env.work_dir, second["name"]) as handle:
        assert handle.read(512)  # the tar header block
    with open_config_backup_archive(backup_env.work_dir, first["name"]) as handle:
        assert handle.read(512)


# ---------------------------------------------------------------------------
# The default QMP socket transport
# ---------------------------------------------------------------------------


def test_socket_transport_speaks_the_session_protocol():
    import socket as socket_module
    import tempfile
    import threading
    import time as time_module

    # A short-lived directory: the platform's AF_UNIX path limit is tighter
    # than pytest's tmp_path depth.
    with tempfile.TemporaryDirectory(prefix="nova-ve-qmp-") as directory:
        socket_path = Path(directory) / "qmp.sock"
        received: list[dict] = []

        def serve():
            with socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM) as server:
                server.bind(str(socket_path))
                server.listen(1)
                connection, _ = server.accept()
                with connection:
                    connection.sendall(b'{"QMP": {"version": {"qemu": {"micro": 0}}}}\n')
                    buffer = b""

                    def read_line():
                        nonlocal buffer
                        while b"\n" not in buffer:
                            chunk = connection.recv(4096)
                            if not chunk:
                                raise OSError("closed")
                            buffer += chunk
                        line, _, buffer = buffer.partition(b"\n")
                        return json.loads(line)

                    def send(payload):
                        connection.sendall(json.dumps(payload).encode("utf-8") + b"\n")

                    while True:
                        try:
                            request = read_line()
                        except (OSError, ValueError):
                            break
                        received.append(request)
                        command = request.get("execute")
                        if command == "qmp_capabilities":
                            send({"return": {}})
                        elif command == "query-jobs":
                            # An event arrives before the answer, as events do.
                            send({"event": "JOB_STATUS_CHANGE", "data": {"id": "j", "status": "running"}})
                            send({"return": [{"id": "j", "status": "concluded"}]})
                        else:
                            send({"return": {}})

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        for _ in range(200):
            if socket_path.exists():
                break
            time_module.sleep(0.01)

        transport = engine_module.QmpSocketTransport(socket_path)
        response = transport("query-jobs")

        assert response == {"return": [{"id": "j", "status": "concluded"}]}
        assert transport.events == [
            {"event": "JOB_STATUS_CHANGE", "data": {"id": "j", "status": "running"}}
        ]
        # The session persisted: greeting, one handshake, then the command.
        assert received == [
            {"execute": "qmp_capabilities"},
            {"execute": "query-jobs"},
        ]
        transport.close()


def test_socket_transport_refuses_a_missing_socket(tmp_path):
    transport = engine_module.QmpSocketTransport(tmp_path / "absent.sock")
    with pytest.raises(FileNotFoundError):
        transport("query-jobs")


# ---------------------------------------------------------------------------
# Engine: running flow (QMP point-in-time copy)
# ---------------------------------------------------------------------------


def test_running_capture_uses_the_qmp_point_in_time_copy(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    monkeypatch.setattr(engine_module, "_sleep", lambda seconds: None)
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"live overlay")
    guestfish = FakeGuestfish({"/config/config.boot": CONFIG_BOOT, "/config/config.json": CONFIG_JSON})
    transport = FakeQmpSession(overlay, statuses=("running", "concluded"))

    manifest = _capture(
        backup_env, guestfish, running=True,
        transport_factory=lambda socket_path: transport,
    )

    assert manifest["method"] == "qmp-blockdev-backup"
    assert manifest["consistency"] == "crash-consistent"
    assert manifest["source_disk"] == "virtioa.qcow2"
    archive = backup_env.work_dir / "config-backups" / "20261213T123456Z-running.tar"
    assert archive.is_file()

    # The point-in-time target (raw) is what got read, and it is deleted after.
    assert guestfish.calls[0][1] == "raw"
    target = guestfish.calls[0][0]
    assert target.name.startswith(".qmp-target-")
    assert target.parent == backup_env.work_dir / "config-backups"
    assert not target.exists()
    assert list((backup_env.work_dir / "config-backups").glob(".qmp-target-*")) == []

    commands = _command_names(transport)
    assert commands == [
        "query-named-block-nodes",
        "blockdev-add",
        "blockdev-backup",
        "query-jobs",
        "query-jobs",
        "job-dismiss",
        "blockdev-del",
    ]
    add = dict(transport.calls[1][1])
    backup = dict(transport.calls[2][1])
    assert add["node-name"] == backup["target"]
    assert add["driver"] == "raw"
    assert add["file"] == {"driver": "file", "filename": str(target)}
    # The size rides on the raw node (its "assumed size" option): the file
    # driver has no such member and QEMU refuses unknown options.
    assert add["size"] == _FAKE_DISK_SIZE
    # QEMU rejects block node names over 31 characters.
    assert len(add["node-name"]) <= 31 and len(backup["job-id"]) <= 31
    assert backup["device"] == "drive0"
    assert backup["sync"] == "full"
    assert backup["job-id"] == add["node-name"]


def test_running_capture_pre_creates_the_raw_target_at_the_source_size(
    backup_env, monkeypatch
):
    """file-posix never creates missing files, so the engine must pre-create
    the point-in-time target at the source disk's virtual size."""
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    monkeypatch.setattr(engine_module, "_sleep", lambda seconds: None)
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"live overlay")
    seen: list[tuple[Path, int, int]] = []

    class SizeChecking:
        def __call__(self, command, arguments=None):
            if command == "query-named-block-nodes":
                return {"return": [
                    {"node-name": "drive0", "drv": "qcow2", "file": str(overlay),
                     "image": {"virtual-size": _FAKE_DISK_SIZE}}
                ]}
            if command == "blockdev-add":
                target = Path(arguments["file"]["filename"])
                seen.append((target, target.stat().st_size, arguments["size"]))
                return {"return": {}}
            return {"return": {}}

    _capture(
        backup_env, FakeGuestfish({"/config/config.boot": CONFIG_BOOT}), running=True,
        transport_factory=lambda socket_path: SizeChecking(),
    )

    target, size_on_disk, size_declared = seen[0]
    assert target.name.startswith(".qmp-target-") and target.name.endswith(".raw.tmp")
    assert size_on_disk == _FAKE_DISK_SIZE
    assert size_declared == _FAKE_DISK_SIZE


def test_running_capture_surfaces_the_job_error_and_cleans_up(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    monkeypatch.setattr(engine_module, "_sleep", lambda seconds: None)
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"live overlay")
    guestfish = FakeGuestfish({"/config/config.boot": CONFIG_BOOT})
    transport = FakeQmpSession(
        overlay, statuses=("running", "concluded"), job_error="No space left on device"
    )

    with pytest.raises(ConfigBackupError) as refused:
        _capture(
            backup_env, guestfish, running=True,
            transport_factory=lambda socket_path: transport,
        )

    assert refused.value.reason == "qmp_backup_failed"
    assert refused.value.status == 502
    assert "No space left on device" in refused.value.message
    # Cleanup still dismissed the job, released the node and removed the target.
    assert "job-dismiss" in _command_names(transport)
    assert "blockdev-del" in _command_names(transport)
    assert list((backup_env.work_dir / "config-backups").glob(".qmp-target-*")) == []


def test_running_capture_times_out_when_the_job_never_concludes(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    monkeypatch.setattr(engine_module, "_sleep", lambda seconds: None)
    monkeypatch.setattr(engine_module, "_QMP_JOB_TIMEOUT_S", 0.0)
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"live overlay")
    transport = FakeQmpSession(overlay, statuses=("running",))

    with pytest.raises(ConfigBackupError) as refused:
        _capture(
            backup_env, FakeGuestfish({"/config/config.boot": CONFIG_BOOT}), running=True,
            transport_factory=lambda socket_path: transport,
        )

    assert refused.value.reason == "qmp_backup_timeout"
    assert refused.value.status == 504
    assert "job-dismiss" in _command_names(transport)
    assert list((backup_env.work_dir / "config-backups").glob(".qmp-target-*")) == []


def test_a_job_that_auto_dismissed_without_an_error_succeeds(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"live overlay")

    class VanishedJob:
        def __init__(self):
            self.events: list[dict] = []

        def __call__(self, command, arguments=None):
            if command == "query-named-block-nodes":
                return {"return": [{"node-name": "drive0", "drv": "qcow2", "file": str(overlay),
                                    "image": {"virtual-size": _FAKE_DISK_SIZE}}]}
            if command == "blockdev-add":
                return {"return": {}}
            if command == "query-jobs":
                return {"return": []}  # concluded and auto-dismissed
            return {"return": {}}

    manifest = _capture(
        backup_env, FakeGuestfish({"/config/config.boot": CONFIG_BOOT}), running=True,
        transport_factory=lambda socket_path: VanishedJob(),
    )
    assert manifest["consistency"] == "crash-consistent"
    assert list((backup_env.work_dir / "config-backups").glob(".qmp-target-*")) == []


def test_an_auto_dismissed_failed_job_is_reported_through_its_event(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"live overlay")

    class VanishedFailure:
        def __init__(self):
            self.events: list[dict] = []

        def __call__(self, command, arguments=None):
            if command == "query-named-block-nodes":
                return {"return": [{"node-name": "drive0", "drv": "qcow2", "file": str(overlay),
                                    "image": {"virtual-size": _FAKE_DISK_SIZE}}]}
            if command == "blockdev-add":
                return {"return": {}}
            if command == "blockdev-backup":
                self.events.append({
                    "event": "BLOCK_JOB_ERROR",
                    "data": {"id": arguments["job-id"], "error": "Input/output error"},
                })
                return {"return": {}}
            if command == "query-jobs":
                return {"return": []}  # failed, concluded and auto-dismissed
            return {"return": {}}

    with pytest.raises(ConfigBackupError) as refused:
        _capture(
            backup_env, FakeGuestfish({"/config/config.boot": CONFIG_BOOT}), running=True,
            transport_factory=lambda socket_path: VanishedFailure(),
        )
    assert refused.value.reason == "qmp_backup_failed"
    assert refused.value.status == 502
    assert "Input/output error" in refused.value.message
    assert list((backup_env.work_dir / "config-backups").glob(".qmp-target-*")) == []


def test_a_dead_qmp_socket_is_reported_not_crashed(backup_env):
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"live overlay")

    class DeadSocket:
        def __call__(self, command, arguments=None):
            raise OSError("qmp socket closed during read")

    with pytest.raises(ConfigBackupError) as refused:
        _capture(
            backup_env, FakeGuestfish({"/config/config.boot": CONFIG_BOOT}), running=True,
            transport_factory=lambda socket_path: DeadSocket(),
        )
    assert refused.value.reason == "qmp_unreachable"
    assert refused.value.status == 502
    assert list((backup_env.work_dir / "config-backups").glob(".qmp-target-*")) == []


def test_running_capture_refuses_an_unidentifiable_live_disk(backup_env, monkeypatch):
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"live overlay")

    class NoDisks:
        def __call__(self, command, arguments=None):
            return {"return": []}

    class AmbiguousDisks:
        def __call__(self, command, arguments=None):
            if command != "query-named-block-nodes":
                return {"return": {}}
            return {"return": [
                {"node-name": "drive0", "drv": "qcow2", "file": str(overlay)},
                {"node-name": "drive1", "drv": "qcow2", "file": str(overlay)},
            ]}

    for fake in (NoDisks(), AmbiguousDisks()):
        with pytest.raises(ConfigBackupError) as refused:
            _capture(
                backup_env, FakeGuestfish({"/config/config.boot": CONFIG_BOOT}), running=True,
                transport_factory=lambda socket_path: fake,
            )
        assert refused.value.reason == "qmp_disk_not_found"
        assert refused.value.status == 502


def test_a_qmp_command_error_is_a_bad_gateway(backup_env):
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"live overlay")

    class Erroring:
        def __call__(self, command, arguments=None):
            if command == "blockdev-backup":
                return {"error": {"class": "GenericError", "desc": "Node not found"}}
            if command == "query-named-block-nodes":
                return {"return": [{"node-name": "drive0", "drv": "qcow2", "file": str(overlay),
                                    "image": {"virtual-size": _FAKE_DISK_SIZE}}]}
            return {"return": {}}

    with pytest.raises(ConfigBackupError) as refused:
        _capture(
            backup_env, FakeGuestfish({"/config/config.boot": CONFIG_BOOT}), running=True,
            transport_factory=lambda socket_path: Erroring(),
        )
    assert refused.value.reason == "qmp_error"
    assert refused.value.status == 502
    assert "Node not found" in refused.value.message
    # The pre-created target is still removed.
    assert list((backup_env.work_dir / "config-backups").glob(".qmp-target-*")) == []


def test_running_capture_refuses_when_the_size_is_unknown(backup_env):
    """The target is sized from the hypervisor's own query; without it the
    capture refuses instead of guessing (and never runs a conflicting
    ``qemu-img info`` against a locked live disk)."""
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"live overlay")

    class NoSize:
        def __call__(self, command, arguments=None):
            if command == "query-named-block-nodes":
                return {"return": [{"node-name": "drive0", "drv": "qcow2", "file": str(overlay)}]}
            return {"return": {}}

    with pytest.raises(ConfigBackupError) as refused:
        _capture(
            backup_env, FakeGuestfish({"/config/config.boot": CONFIG_BOOT}), running=True,
            transport_factory=lambda socket_path: NoSize(),
        )
    assert refused.value.reason == "qmp_size_unknown"
    assert refused.value.status == 502
    assert list((backup_env.work_dir / "config-backups").glob(".qmp-target-*")) == []


# ---------------------------------------------------------------------------
# The default guestfish runner
# ---------------------------------------------------------------------------


def test_missing_guestfish_binary_names_the_package(monkeypatch, tmp_path):
    monkeypatch.setattr(engine_module, "_guestfish_binary", lambda: None)
    with pytest.raises(ConfigBackupError) as refused:
        GuestfishProcessRunner().extract(
            Path("/disk.qcow2"), "qcow2",
            [ConfigBackupFileSpec(path="/config/config.boot")], tmp_path / "staging",
        )
    assert refused.value.status == 503
    assert "libguestfs-tools" in refused.value.message


def test_default_runner_walks_the_disk_without_inspection(monkeypatch, tmp_path):
    """The VyOS live-boot shape end to end: no ``-i`` (live-boot disks have
    nothing to inspect), the unmountable partition skipped, the wildcard
    expanded to the one version directory (non-matching entries dropped),
    and the file downloaded from the filesystem that holds it."""
    disk = tmp_path / "virtioa.qcow2"
    disk.write_bytes(b"disk")
    staged = _vyos_like_disk()
    monkeypatch.setattr(engine_module.subprocess, "run", staged.run)
    monkeypatch.setattr(engine_module, "_guestfish_binary", lambda: "/usr/bin/guestfish")

    extracted, sources = GuestfishProcessRunner().extract(
        disk, "qcow2", WILDCARD_RECIPE.files, tmp_path / "staging"
    )

    # Every session: the same one-shot argv, no -i inspection.
    argv = ["/usr/bin/guestfish", "--ro", "--format=qcow2", "-a", str(disk)]
    assert staged.commands == [argv, argv, argv]
    # Session 1: enumerate partitions and their filesystem types.
    assert staged.scripts[0] == ["run", "list-partitions", "list-filesystems", "exit"]
    # Session 2 (wildcards only): mount every mountable filesystem read-only,
    # then list each wildcard's parent directory, marker-closed. sda1 (no
    # filesystem) never gets a mountpoint; sda2 (vfat) is mounted at /1,
    # sda3 (ext4 persistence) at /2.
    assert staged.scripts[1][:5] == [
        "run",
        "-mkmountpoint /1",
        "-mkmountpoint /2",
        "-mount-ro /dev/sda2 /1",
        "-mount-ro /dev/sda3 /2",
    ]
    assert staged.scripts[1][5] == "-ls /1/boot"
    assert staged.scripts[1][6].startswith("echo @CFGPAUSE-") and staged.scripts[1][6].endswith("-0@")
    assert staged.scripts[1][7] == "-ls /2/boot"
    assert staged.scripts[1][8].startswith("echo @CFGPAUSE-") and staged.scripts[1][8].endswith("-1@")
    assert staged.scripts[1][-1] == "exit"
    # Session 3: mount again and download the resolved candidate. Only the
    # version directory survived the ls listing's decoys (".", "..",
    # "lost+found"), so there is exactly one candidate.
    staging = tmp_path / "staging"
    assert staged.scripts[2] == [
        "run",
        "-mkmountpoint /1",
        "-mkmountpoint /2",
        "-mount-ro /dev/sda2 /1",
        "-mount-ro /dev/sda3 /2",
        f"-download /2/boot/{VYOS_VERSION}/rw/opt/vyatta/etc/config/config.boot"
        f" {staging / '0' / '0' / 'config.boot'}",
        "exit",
    ]
    assert extracted == {WILDCARD_PATH: staging / "0" / "0" / "config.boot"}
    assert (staging / "0" / "0" / "config.boot").read_bytes() == CONFIG_BOOT
    # Provenance: the filesystem and the path inside it, mountpoint-stripped.
    assert sources == {
        WILDCARD_PATH: (
            "/dev/sda3",
            f"/boot/{VYOS_VERSION}/rw/opt/vyatta/etc/config/config.boot",
        )
    }


def test_default_runner_skips_the_resolve_session_without_wildcards(
    monkeypatch, tmp_path
):
    disk = tmp_path / "virtioa.qcow2"
    disk.write_bytes(b"disk")
    staged = FakeGuestfishDisk(
        filesystems={"/dev/sda1": "ext4"},
        files={"/dev/sda1/config/config.boot": CONFIG_BOOT},
    )
    monkeypatch.setattr(engine_module.subprocess, "run", staged.run)
    monkeypatch.setattr(engine_module, "_guestfish_binary", lambda: "/usr/bin/guestfish")

    extracted, sources = GuestfishProcessRunner().extract(
        disk, "qcow2",
        [ConfigBackupFileSpec(path="/config/config.boot")], tmp_path / "staging",
    )

    # Plain paths need no wildcard resolution: enumeration + download.
    assert len(staged.scripts) == 2
    assert extracted == {"/config/config.boot": tmp_path / "staging" / "0" / "0" / "config.boot"}
    assert sources == {"/config/config.boot": ("/dev/sda1", "/config/config.boot")}


def test_default_runner_tries_plain_paths_at_every_filesystem(monkeypatch, tmp_path):
    """A plain path is downloaded from every filesystem root in order; the
    first staging file that lands wins (here: the second filesystem), and
    a failed download never aborts the session."""
    disk = tmp_path / "virtioa.qcow2"
    disk.write_bytes(b"disk")
    staged = FakeGuestfishDisk(
        filesystems={"/dev/sda1": "ext4", "/dev/sda2": "ext4"},
        # Only the second filesystem holds the file: the first candidate's
        # download fails (ignore-errors prefix) and is skipped.
        files={"/dev/sda2/config/config.boot": CONFIG_BOOT},
    )
    monkeypatch.setattr(engine_module.subprocess, "run", staged.run)
    monkeypatch.setattr(engine_module, "_guestfish_binary", lambda: "/usr/bin/guestfish")

    extracted, sources = GuestfishProcessRunner().extract(
        disk, "qcow2",
        [ConfigBackupFileSpec(path="/config/config.boot")], tmp_path / "staging",
    )

    staging = tmp_path / "staging"
    assert staged.scripts[1] == [
        "run",
        "-mkmountpoint /1",
        "-mkmountpoint /2",
        "-mount-ro /dev/sda1 /1",
        "-mount-ro /dev/sda2 /2",
        f"-download /1/config/config.boot {staging / '0' / '0' / 'config.boot'}",
        f"-download /2/config/config.boot {staging / '0' / '1' / 'config.boot'}",
        "exit",
    ]
    # First match in candidate order: the second filesystem's attempt slot.
    assert extracted == {"/config/config.boot": staging / "0" / "1" / "config.boot"}
    assert not (staging / "0" / "0" / "config.boot").exists()
    assert sources == {"/config/config.boot": ("/dev/sda2", "/config/config.boot")}


def test_default_runner_tolerates_a_mount_failure_mid_session(monkeypatch, tmp_path):
    """A partition whose mount-ro fails after the type probe is simply not
    there: its ls and download fail too (ignore-errors prefix) and the
    candidate list for it stays empty."""
    disk = tmp_path / "virtioa.qcow2"
    disk.write_bytes(b"disk")
    staged = FakeGuestfishDisk(
        filesystems={"/dev/sda1": "ext4", "/dev/sda2": "ext4", "/dev/sda3": "ext4"},
        files={
            f"/dev/sda3/boot/{VYOS_VERSION}/rw/opt/vyatta/etc/config/config.boot": CONFIG_BOOT
        },
        listings={f"/dev/sda3/boot": VYOS_VERSION},
        mount_failures={"/dev/sda2"},
    )
    monkeypatch.setattr(engine_module.subprocess, "run", staged.run)
    monkeypatch.setattr(engine_module, "_guestfish_binary", lambda: "/usr/bin/guestfish")

    extracted, sources = GuestfishProcessRunner().extract(
        disk, "qcow2", WILDCARD_RECIPE.files, tmp_path / "staging"
    )

    # The failed mount still consumed its numbered mountpoint (/2) but
    # produced no candidates; sda3 is reachable at /3.
    assert "-mount-ro /dev/sda2 /2" in staged.scripts[1]
    assert "-ls /3/boot" in staged.scripts[1]
    assert extracted == {WILDCARD_PATH: tmp_path / "staging" / "0" / "0" / "config.boot"}
    assert sources[WILDCARD_PATH][0] == "/dev/sda3"


def test_default_runner_expands_multiple_versions_in_sorted_order(
    monkeypatch, tmp_path
):
    """Several matching entries expand to several candidates, sorted; the
    first that lands wins, so the order is deterministic."""
    disk = tmp_path / "virtioa.qcow2"
    disk.write_bytes(b"disk")
    older = "2026.10.01-0001-rolling"
    staged = FakeGuestfishDisk(
        filesystems={"/dev/sda1": "ext4"},
        # Both versions exist; only the newer one holds a config.boot, so
        # the second candidate is the one that lands.
        files={
            f"/dev/sda1/boot/{VYOS_VERSION}/rw/opt/vyatta/etc/config/config.boot": CONFIG_BOOT
        },
        listings={f"/dev/sda1/boot": f"{VYOS_VERSION}\n{older}"},
    )
    monkeypatch.setattr(engine_module.subprocess, "run", staged.run)
    monkeypatch.setattr(engine_module, "_guestfish_binary", lambda: "/usr/bin/guestfish")

    extracted, sources = GuestfishProcessRunner().extract(
        disk, "qcow2", WILDCARD_RECIPE.files, tmp_path / "staging"
    )

    staging = tmp_path / "staging"
    downloads = [
        line for line in staged.scripts[2] if line.startswith("-download ")
    ]
    assert downloads == [
        f"-download /1/boot/{older}/rw/opt/vyatta/etc/config/config.boot"
        f" {staging / '0' / '0' / 'config.boot'}",
        f"-download /1/boot/{VYOS_VERSION}/rw/opt/vyatta/etc/config/config.boot"
        f" {staging / '0' / '1' / 'config.boot'}",
    ]
    assert extracted == {WILDCARD_PATH: staging / "0" / "1" / "config.boot"}
    assert sources[WILDCARD_PATH] == (
        "/dev/sda1", f"/boot/{VYOS_VERSION}/rw/opt/vyatta/etc/config/config.boot"
    )


def test_default_runner_reports_an_unreadable_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(engine_module, "_guestfish_binary", lambda: "/usr/bin/guestfish")

    def fake_run(command, input=None, stdout=None, stderr=None, text=True, timeout=None):
        return SimpleNamespace(returncode=1, stdout="", stderr="libguestfs: cannot inspect disk")

    monkeypatch.setattr(engine_module.subprocess, "run", fake_run)
    with pytest.raises(ConfigBackupError) as refused:
        GuestfishProcessRunner().extract(
            Path("/disk.qcow2"), "qcow2",
            [ConfigBackupFileSpec(path="/config/config.boot")], tmp_path / "staging",
        )
    assert refused.value.reason == "guestfish_failed"
    assert "inspect disk" in refused.value.message


# ---------------------------------------------------------------------------
# Listing and opening
# ---------------------------------------------------------------------------


def test_list_reports_archives_newest_first_with_summaries(backup_env, monkeypatch):
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    guestfish = FakeGuestfish({"/config/config.boot": CONFIG_BOOT})
    for hour in (11, 12):
        _pin_time(monkeypatch, datetime(2026, 12, 13, hour, 0, 0, tzinfo=timezone.utc))
        _capture(backup_env, guestfish)

    listing = list_config_backup_archives(backup_env.work_dir)
    assert [entry["name"] for entry in listing] == [
        "20261213T120000Z-stopped.tar",
        "20261213T110000Z-stopped.tar",
    ]
    newest = listing[0]
    assert newest["method"] == "guestfish-ro"
    assert newest["consistency"] == "stopped-clean"
    assert newest["captured_at"] == "2026-12-13T12:00:00Z"
    assert newest["files"] == 1
    assert newest["bytes"] == (backup_env.work_dir / "config-backups" / newest["name"]).stat().st_size

    # Unrelated files (staging leftovers, hidden targets) are not listed.
    (backup_env.work_dir / "config-backups" / ".qmp-target-x.qcow2.tmp").write_bytes(b"")
    (backup_env.work_dir / "config-backups" / "notes.txt").write_text("x")
    assert [entry["name"] for entry in list_config_backup_archives(backup_env.work_dir)] == [
        "20261213T120000Z-stopped.tar",
        "20261213T110000Z-stopped.tar",
    ]


def test_open_streams_the_whole_archive(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    _capture(backup_env, FakeGuestfish({"/config/config.boot": CONFIG_BOOT}))

    archive = backup_env.work_dir / "config-backups" / "20261213T123456Z-stopped.tar"
    with open_config_backup_archive(backup_env.work_dir, archive.name) as handle:
        assert handle.read() == archive.read_bytes()


@pytest.mark.parametrize(
    "name",
    [
        "../20260101T000000Z-stopped.tar",
        "20260101T000000Z-stopped.tar/../../escape",
        "not-a-backup.tar",
        "20260101T000000Z-crashed.tar",
        "20260101T000000Z-stopped.tar.exe",
        "",
    ],
)
def test_open_refuses_names_outside_the_published_pattern(backup_env, name):
    with pytest.raises(ConfigBackupError) as refused:
        open_config_backup_archive(backup_env.work_dir, name)
    assert refused.value.reason == "invalid_backup_name"


def test_open_refuses_a_missing_archive(backup_env):
    with pytest.raises(ConfigBackupError) as refused:
        open_config_backup_archive(backup_env.work_dir, "20260101T000000Z-stopped.tar")
    assert refused.value.reason == "backup_not_found"
    assert refused.value.status == 404


def _crafted_archive(path: Path, members: list[tuple[str, bytes]], *, mode=0o600) -> None:
    with tarfile.open(path, "w") as archive:
        for name, payload in members:
            member = tarfile.TarInfo(name)
            member.size = len(payload)
            member.mode = mode
            archive.addfile(member, io.BytesIO(payload))
    path.chmod(mode)


@pytest.mark.parametrize(
    "members",
    [
        # a member outside the allowlist
        [("manifest.json", b"{}"), ("escape", b"x")],
        # no manifest at all
        [("files/0/config.boot", CONFIG_BOOT)],
        # two manifests
        [("manifest.json", b"{}"), ("manifest.json", b"{}")],
        # manifest does not match the members
        [
            (
                "manifest.json",
                json.dumps({"version": 1, "files": [{"member": "files/0/other.boot"}]}).encode(),
            ),
            ("files/0/config.boot", CONFIG_BOOT),
        ],
        # unsupported manifest version
        [
            (
                "manifest.json",
                json.dumps({"version": 2, "files": [{"member": "files/0/config.boot"}]}).encode(),
            ),
            ("files/0/config.boot", CONFIG_BOOT),
        ],
    ],
)
def test_open_refuses_archives_with_unexpected_members(backup_env, members):
    directory = backup_env.work_dir / "config-backups"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "20260101T000000Z-stopped.tar"
    _crafted_archive(path, members)

    with pytest.raises(ConfigBackupError) as refused:
        open_config_backup_archive(backup_env.work_dir, path.name)
    assert refused.value.reason == "invalid_backup"


def test_open_refuses_group_readable_archives(backup_env):
    directory = backup_env.work_dir / "config-backups"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "20260101T000000Z-stopped.tar"
    manifest = json.dumps({"version": 1, "files": []}).encode()
    _crafted_archive(path, [("manifest.json", manifest)], mode=0o644)

    with pytest.raises(ConfigBackupError) as refused:
        open_config_backup_archive(backup_env.work_dir, path.name)
    assert refused.value.reason == "invalid_backup"


# ---------------------------------------------------------------------------
# Verified reading (the strict loader shared by diff and restore)
# ---------------------------------------------------------------------------


def _captured_archive(backup_env, monkeypatch) -> dict:
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    guestfish = FakeGuestfish({"/config/config.boot": CONFIG_BOOT, "/config/config.json": CONFIG_JSON})
    return _capture(backup_env, guestfish)


def _rebuild_archive(
    path: Path,
    *,
    manifest: dict | None = None,
    payloads: dict[str, bytes] | None = None,
    drop: tuple[str, ...] = (),
) -> None:
    """Rewrite a crafted tar: replace the manifest and/or per-member payloads,
    or drop members entirely."""
    with tarfile.open(path, "r:") as archive:
        members = [(m.name, archive.extractfile(m).read()) for m in archive.getmembers()]
    rebuilt = []
    for name, data in members:
        if name in drop:
            continue
        if name == "manifest.json" and manifest is not None:
            data = json.dumps(manifest, indent=2, sort_keys=True).encode()
        if name in (payloads or {}):
            data = payloads[name]
        rebuilt.append((name, data))
    _crafted_archive(path, rebuilt)


def test_read_enforces_the_documented_size_limits():
    assert engine_module.MAX_BACKUP_FILE_BYTES == 16 * 1024 * 1024
    assert engine_module.MAX_BACKUP_PAYLOAD_BYTES == 64 * 1024 * 1024
    assert engine_module.MAX_MANIFEST_BYTES == 1024 * 1024


def test_read_returns_verified_payloads_provenance_and_digest(backup_env, monkeypatch):
    """The default runner's scripted disk proves provenance survives the
    round trip: filesystem device, wildcard-resolved disk path, payload
    bytes, and the manifest digest over the raw manifest."""
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    staged = _vyos_like_disk()
    monkeypatch.setattr(engine_module.subprocess, "run", staged.run)
    monkeypatch.setattr(engine_module, "_guestfish_binary", lambda: "/usr/bin/guestfish")
    captured = _capture(backup_env, None, recipe=WILDCARD_RECIPE)

    backup = engine_module.read_config_backup_archive(backup_env.work_dir, captured["name"])

    assert isinstance(backup, engine_module.VerifiedBackup)
    assert backup.name == captured["name"]
    assert backup.manifest_sha256 == captured["digest"]
    assert backup.manifest["files"] == captured["files"]
    assert set(backup.files) == {WILDCARD_PATH}
    entry = backup.files[WILDCARD_PATH]
    assert isinstance(entry, engine_module.VerifiedBackupFile)
    assert entry.path == WILDCARD_PATH
    assert entry.member == "files/0/config.boot"
    assert entry.fs == "/dev/sda3"
    assert entry.disk_path == f"/boot/{VYOS_VERSION}/rw/opt/vyatta/etc/config/config.boot"
    assert entry.payload == CONFIG_BOOT
    assert entry.size == len(CONFIG_BOOT)
    assert entry.sha256 == hashlib.sha256(CONFIG_BOOT).hexdigest()


def test_read_refuses_a_tampered_payload_and_redacts_it(backup_env, monkeypatch):
    """A payload whose digest no longer matches the manifest is refused,
    and the error names the archive without leaking either payload."""
    captured = _captured_archive(backup_env, monkeypatch)
    archive = backup_env.work_dir / "config-backups" / captured["name"]
    tampered = b"set interfaces ethernet eth0 address 'dhcq'\n"
    assert len(tampered) == len(CONFIG_BOOT)
    _rebuild_archive(archive, payloads={"files/0/config.boot": tampered})

    with pytest.raises(ConfigBackupError) as refused:
        engine_module.read_config_backup_archive(backup_env.work_dir, captured["name"])

    assert refused.value.reason == "invalid_backup"
    assert captured["name"] in refused.value.message
    assert CONFIG_BOOT.decode() not in refused.value.message
    assert tampered.decode() not in refused.value.message


def test_read_refuses_a_byte_count_mismatch(backup_env, monkeypatch):
    """Extra bytes appended to a member disagree with the manifest's count."""
    captured = _captured_archive(backup_env, monkeypatch)
    archive = backup_env.work_dir / "config-backups" / captured["name"]
    _rebuild_archive(archive, payloads={"files/0/config.boot": CONFIG_BOOT + b"#extra\n"})

    with pytest.raises(ConfigBackupError) as refused:
        engine_module.read_config_backup_archive(backup_env.work_dir, captured["name"])

    assert refused.value.reason == "invalid_backup"
    assert captured["name"] in refused.value.message


def test_open_refuses_a_tampered_payload_and_redacts_it(backup_env, monkeypatch):
    """The download path verifies the archive before streaming: a payload
    tampered after publication is refused, and the error names the archive
    without leaking either the original or the tampered payload."""
    captured = _captured_archive(backup_env, monkeypatch)
    archive = backup_env.work_dir / "config-backups" / captured["name"]
    tampered = b"set interfaces ethernet eth0 address 'dhcq'\n"
    assert len(tampered) == len(CONFIG_BOOT)
    _rebuild_archive(archive, payloads={"files/0/config.boot": tampered})

    with pytest.raises(ConfigBackupError) as refused:
        open_config_backup_archive(backup_env.work_dir, captured["name"])

    assert refused.value.reason == "invalid_backup"
    assert captured["name"] in refused.value.message
    assert CONFIG_BOOT.decode() not in refused.value.message
    assert tampered.decode() not in refused.value.message


def test_open_closes_the_handle_when_verification_fails(backup_env, monkeypatch):
    """The handle opened for verification is closed on the exception path,
    never leaked to the caller."""
    captured = _captured_archive(backup_env, monkeypatch)
    archive = backup_env.work_dir / "config-backups" / captured["name"]
    tampered = b"set interfaces ethernet eth0 address 'dhcq'\n"
    _rebuild_archive(archive, payloads={"files/0/config.boot": tampered})

    opened: list[io.IOBase] = []
    real_open = open

    def spy_open(path, *args, **kwargs):
        handle = real_open(path, *args, **kwargs)
        opened.append(handle)
        return handle

    monkeypatch.setattr(builtins, "open", spy_open)
    with pytest.raises(ConfigBackupError):
        open_config_backup_archive(backup_env.work_dir, captured["name"])

    assert len(opened) == 1
    assert opened[0].closed


def test_open_streams_the_verified_archive_exactly(backup_env, monkeypatch):
    """After full verification the returned handle rewinds to offset 0 and
    streams the exact published bytes."""
    captured = _captured_archive(backup_env, monkeypatch)
    archive = backup_env.work_dir / "config-backups" / captured["name"]

    with open_config_backup_archive(backup_env.work_dir, captured["name"]) as handle:
        assert handle.read() == archive.read_bytes()


def test_read_requires_recipe_files_that_are_not_optional(backup_env, monkeypatch):
    """Dropping a required recipe file from the manifest (and its member)
    is refused even though the archive stays internally consistent."""
    captured = _captured_archive(backup_env, monkeypatch)
    archive = backup_env.work_dir / "config-backups" / captured["name"]
    manifest = json.loads(tarfile.open(archive, "r:").extractfile("manifest.json").read())
    manifest["files"] = [entry for entry in manifest["files"] if entry["path"] != "/config/config.boot"]
    _rebuild_archive(archive, manifest=manifest, drop=("files/0/config.boot",))

    with pytest.raises(ConfigBackupError) as refused:
        engine_module.read_config_backup_archive(backup_env.work_dir, captured["name"])

    assert refused.value.reason == "invalid_backup"


@pytest.mark.parametrize(
    "transform",
    [
        # unknown recipe key
        lambda m: {**m, "recipe": {**m["recipe"], "unknown": 1}},
        # recipe path outside the validated charset/rules
        lambda m: {**m, "recipe": {**m["recipe"], "files": [{"path": "relative"}]}},
        # unsupported manifest version
        lambda m: {**m, "version": 2},
        # unknown capture method
        lambda m: {**m, "method": "bogus"},
        # identity fields must be present and non-empty
        lambda m: {**m, "template": ""},
        # a digest that is not 64 lowercase hex chars
        lambda m: {
            **m,
            "files": [{**m["files"][0], "sha256": "not-a-digest"}, *m["files"][1:]],
        },
        # duplicate declared recipe path
        lambda m: {**m, "files": [m["files"][0], m["files"][0]]},
        # duplicate declared member
        lambda m: {
            **m,
            "files": [
                m["files"][0],
                {**m["files"][1], "member": m["files"][0]["member"]},
            ],
        },
    ],
)
def test_read_refuses_an_invalid_manifest(backup_env, monkeypatch, transform):
    captured = _captured_archive(backup_env, monkeypatch)
    archive = backup_env.work_dir / "config-backups" / captured["name"]
    manifest = json.loads(tarfile.open(archive, "r:").extractfile("manifest.json").read())
    _rebuild_archive(archive, manifest=transform(manifest))

    with pytest.raises(ConfigBackupError) as refused:
        engine_module.read_config_backup_archive(backup_env.work_dir, captured["name"])

    assert refused.value.reason == "invalid_backup"
    assert captured["name"] in refused.value.message


def test_read_refuses_duplicate_member_names(backup_env, monkeypatch):
    captured = _captured_archive(backup_env, monkeypatch)
    archive = backup_env.work_dir / "config-backups" / captured["name"]
    with tarfile.open(archive, "r:") as tar:
        members = [(m.name, tar.extractfile(m).read()) for m in tar.getmembers()]
    members.append(("files/0/config.boot", CONFIG_BOOT))
    _crafted_archive(archive, members)

    with pytest.raises(ConfigBackupError) as refused:
        engine_module.read_config_backup_archive(backup_env.work_dir, captured["name"])

    assert refused.value.reason == "invalid_backup"


def test_read_refuses_an_oversized_declared_file(backup_env, monkeypatch):
    """A manifest that declares more than the per-file cap is refused
    without the payload ever being read."""
    captured = _captured_archive(backup_env, monkeypatch)
    archive = backup_env.work_dir / "config-backups" / captured["name"]
    manifest = json.loads(tarfile.open(archive, "r:").extractfile("manifest.json").read())
    manifest["files"][0]["bytes"] = engine_module.MAX_BACKUP_FILE_BYTES + 1
    _rebuild_archive(archive, manifest=manifest)

    with pytest.raises(ConfigBackupError) as refused:
        engine_module.read_config_backup_archive(backup_env.work_dir, captured["name"])

    assert refused.value.reason == "invalid_backup"


def _deeply_nested_manifest_bytes(depth: int = 50000) -> bytes:
    """A manifest well under the 1 MiB cap (9 bytes per level plus the
    leaf) whose nesting depth trips the JSON parser's recursion limit
    (pathological input, not a capture). Built by concatenation: the
    test must not trip the same limit while crafting the payload."""
    return b'{"child":' * depth + b'"bottom"' + b'}' * depth


def test_read_refuses_a_deeply_nested_manifest(backup_env):
    """RecursionError from the JSON parser must surface as the typed
    invalid_backup refusal, never as a crash or a payload leak."""
    directory = backup_env.work_dir / "config-backups"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "20261213T123456Z-stopped.tar"
    _crafted_archive(path, [("manifest.json", _deeply_nested_manifest_bytes())])

    with pytest.raises(ConfigBackupError) as refused:
        engine_module.read_config_backup_archive(backup_env.work_dir, path.name)

    assert refused.value.reason == "invalid_backup"
    assert path.name in refused.value.message
    assert "bottom" not in refused.value.message


def test_listing_skips_a_deeply_nested_manifest(backup_env):
    """The listing stays best-effort: an unparseable manifest yields a
    summary with the identity fields left unset, not an exception."""
    directory = backup_env.work_dir / "config-backups"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "20261213T123456Z-stopped.tar"
    _crafted_archive(path, [("manifest.json", _deeply_nested_manifest_bytes())])

    listing = list_config_backup_archives(backup_env.work_dir)

    assert [entry["name"] for entry in listing] == [path.name]
    assert listing[0]["captured_at"] is None
    assert listing[0]["method"] is None
    assert listing[0]["files"] is None


def test_read_refuses_an_oversized_aggregate_payload(backup_env, monkeypatch):
    """Five files each under the per-file cap but summing past the 64 MiB
    payload cap are refused — the declared sizes, not the tar member
    sizes, drive the aggregate check."""
    directory = backup_env.work_dir / "config-backups"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "20261213T123456Z-stopped.tar"
    per_file = 14 * 1024 * 1024  # 5 x 14 MiB = 70 MiB > 64 MiB
    manifest = {
        "version": 1,
        "lab": "lab-cfg",
        "node_id": 7,
        "node_name": "vyos-7",
        "template": "vyos",
        "image": "vyos-sandbox",
        "method": "guestfish-ro",
        "consistency": "stopped-clean",
        "source_disk": "virtioa.qcow2",
        "captured_at": "2026-12-13T12:34:56Z",
        "recipe": {"notes": None, "files": [{"path": f"/f{i}"} for i in range(5)]},
        "files": [
            {
                "path": f"/f{i}",
                "member": f"files/{i}/f{i}",
                "bytes": per_file,
                "sha256": "0" * 64,
                "fs": "/dev/sda1",
                "disk_path": f"/f{i}",
            }
            for i in range(5)
        ],
        "notes": [],
    }
    members = [("manifest.json", json.dumps(manifest).encode())]
    members += [(f"files/{i}/f{i}", b"x") for i in range(5)]
    _crafted_archive(path, members)

    with pytest.raises(ConfigBackupError) as refused:
        engine_module.read_config_backup_archive(backup_env.work_dir, path.name)

    assert refused.value.reason == "invalid_backup"


# ---------------------------------------------------------------------------
# NodeRuntimeService integration
# ---------------------------------------------------------------------------


def test_service_refuses_non_qemu_nodes(backup_env):
    backup_env.lab_data["nodes"]["7"]["type"] = "iol"
    with pytest.raises(ConfigBackupError) as refused:
        backup_env.service.capture_config_backup(backup_env.lab_data, 7)
    assert refused.value.status == 422
    assert refused.value.reason == "config_backup_unsupported"
    assert "not supported for this node type" in refused.value.message


def test_service_refuses_qemu_templates_without_a_recipe(backup_env):
    backup_env.lab_data["nodes"]["7"]["template"] = "plain"
    with pytest.raises(ConfigBackupError) as refused:
        backup_env.service.capture_config_backup(backup_env.lab_data, 7)
    assert refused.value.status == 422
    assert refused.value.reason == "config_backup_unsupported"
    assert "plain" in refused.value.message


def _fake_engine(monkeypatch):
    seen = {}

    class FakeEngine:
        def capture(self, lab_dir, work_dir, node, recipe, running):
            seen.update(
                lab_dir=lab_dir, work_dir=work_dir, node=node, recipe=recipe, running=running
            )
            return {
                "name": "20260101T000000Z-stopped.tar",
                "method": "guestfish-ro",
                "consistency": "stopped-clean",
                "files": [],
                "notes": [],
                "digest": "0" * 64,
            }

    monkeypatch.setattr("app.services.node_runtime_service.ConfigBackupEngine", FakeEngine)
    return seen


def test_service_resolves_the_recipe_and_passes_the_stopped_state(backup_env, monkeypatch):
    seen = _fake_engine(monkeypatch)
    manifest = backup_env.service.capture_config_backup(backup_env.lab_data, 7)
    assert seen["lab_dir"] == backup_env.lab_dir
    assert seen["work_dir"] == backup_env.work_dir
    assert seen["node"] is backup_env.lab_data["nodes"]["7"]
    assert seen["recipe"] == TemplateService().config_backup_recipe("qemu", "vyos")
    assert seen["running"] is False
    assert manifest["name"] == "20260101T000000Z-stopped.tar"


def test_service_passes_the_running_state_for_a_live_runtime(backup_env, monkeypatch):
    seen = _fake_engine(monkeypatch)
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
    backup_env.service.capture_config_backup(backup_env.lab_data, 7)
    assert seen["running"] is True


def test_service_refuses_a_pending_lab_cleanup(backup_env, monkeypatch):
    _fake_engine(monkeypatch)
    backup_env.service._registry[backup_env.service._key("lab-cfg", 7)] = {
        "lab_id": "lab-cfg",
        "node_id": 7,
        "kind": "qemu",
        "lab_cleanup_pending": True,
        "work_dir": str(backup_env.work_dir),
    }
    with pytest.raises(NodeRuntimeError):
        backup_env.service.capture_config_backup(backup_env.lab_data, 7)


def test_service_lists_and_opens_local_backups(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    _fake_extraction(monkeypatch, {"/config/config.boot": CONFIG_BOOT})
    backup_env.service.capture_config_backup(backup_env.lab_data, 7)

    listing = backup_env.service.list_config_backups(backup_env.lab_data, 7)
    assert [entry["name"] for entry in listing] == ["20261213T123456Z-stopped.tar"]
    handle = backup_env.service.open_config_backup(
        backup_env.lab_data, 7, "20261213T123456Z-stopped.tar"
    )
    with handle:
        assert handle.read(512)  # a streamable tar


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_capture_route_contract_auth_and_audit(backup_env, monkeypatch, audit_events):
    lab_path = backup_env.settings.LABS_DIR / "sample.json"
    lab_path.write_text(json.dumps(backup_env.lab_data))
    calls = []

    class FakeRuntime:
        def capture_config_backup(self, lab_data, node_id):
            calls.append((lab_data["id"], node_id))
            return {
                "name": "20260101T000000Z-stopped.tar",
                "method": "guestfish-ro",
                "consistency": "stopped-clean",
                "captured_at": "2026-01-01T00:00:00Z",
                "template": "vyos",
                "image": "vyos-sandbox",
                "digest": "d" * 64,
                "files": [
                    {
                        "path": "/config/config.boot",
                        "member": "files/0/config.boot",
                        "bytes": 12,
                        "sha256": "a" * 64,
                        "fs": "/dev/sda1",
                        "disk_path": "/config/config.boot",
                    }
                ],
            }

    monkeypatch.setattr("app.routers.labs.NodeRuntimeService", FakeRuntime)
    application = FastAPI()
    application.include_router(labs.router)
    application.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    application.dependency_overrides[labs.get_db] = lambda: None
    account = SimpleNamespace(username="trainee", role="user", folder="/")
    application.dependency_overrides[labs.get_current_user] = lambda: account

    async def find_lab(_service, path):
        return (
            SimpleNamespace(owner="owner", id=backup_env.lab_data["id"])
            if path == "sample.json"
            else None
        )

    monkeypatch.setattr(labs.LabService, "get_lab_by_filename", find_lab)
    transport = ASGITransport(app=application)
    endpoint = "/api/labs/sample.json/nodes/7/config-backup"
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        denied = await client.post(endpoint)
        assert denied.status_code == 403
        assert calls == []

        application.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
            username="admin", role="admin", folder=""
        )
        response = (await client.post(endpoint)).json()

    assert response == {
        "code": 200,
        "status": "success",
        "message": "Node configuration backup captured.",
        "data": {
            "name": "20260101T000000Z-stopped.tar",
            "method": "guestfish-ro",
            "consistency": "stopped-clean",
            "captured_at": "2026-01-01T00:00:00Z",
            "template": "vyos",
            "image": "vyos-sandbox",
            "files": 1,
            "bytes": 12,
            "digest": "d" * 64,
        },
    }
    assert calls == [("lab-cfg", 7)]

    event = audit_events[-1]
    assert event.event == "node.config_backup"
    assert event.actor == "admin"
    assert event.target_id == 7
    assert event.detail["backup"] == "20260101T000000Z-stopped.tar"
    assert event.detail["method"] == "guestfish-ro"
    assert event.detail["consistency"] == "stopped-clean"
    assert event.detail["files"] == 1
    assert event.detail["bytes"] == 12
    assert event.detail["digest"] == "d" * 64
    # The trail carries ids, counts and digests — never the file contents.
    assert CONFIG_BOOT.decode() not in json.dumps(event.detail, default=str)
    assert set(event.detail) <= {
        "node_type", "template", "backup", "method", "consistency",
        "files", "bytes", "digest",
    }


@pytest.mark.asyncio
async def test_capture_route_maps_unsupported_nodes_to_their_status(
    backup_env, monkeypatch
):
    lab_path = backup_env.settings.LABS_DIR / "sample.json"
    lab_path.write_text(json.dumps(backup_env.lab_data))
    backup_env.lab_data["nodes"]["7"]["template"] = "plain"
    lab_path.write_text(json.dumps(backup_env.lab_data))

    application = FastAPI()
    application.include_router(labs.router)
    application.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    application.dependency_overrides[labs.get_db] = lambda: None
    application.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="admin", role="admin", folder=""
    )

    async def find_lab(_service, path):
        return (
            SimpleNamespace(owner="owner", id=backup_env.lab_data["id"])
            if path == "sample.json"
            else None
        )

    monkeypatch.setattr(labs.LabService, "get_lab_by_filename", find_lab)
    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = (await client.post("/api/labs/sample.json/nodes/7/config-backup")).json()
    assert response["code"] == 422
    assert response["status"] == "fail"
    assert "plain" in response["message"]


@pytest.fixture
def route_client(backup_env, monkeypatch):
    lab_path = backup_env.settings.LABS_DIR / "trainee" / "nested" / "sample.json"
    lab_path.parent.mkdir(parents=True)
    lab_path.write_text(json.dumps(backup_env.lab_data))
    application = FastAPI()
    application.include_router(labs.router)
    application.add_exception_handler(labs.LabAccessDenied, labs.lab_access_denied_handler)
    application.dependency_overrides[labs.get_current_user] = lambda: SimpleNamespace(
        username="trainee", role="user", folder="/trainee"
    )
    application.dependency_overrides[labs.get_db] = lambda: None

    async def registered_lab(_service, path):
        if path == "trainee/nested/sample.json":
            return SimpleNamespace(owner="trainee", id=backup_env.lab_data["id"])
        return None

    monkeypatch.setattr(labs.LabService, "get_lab_by_filename", registered_lab)
    with TestClient(application) as client:
        yield client


def test_list_route_reports_captured_backups(route_client, backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    _fake_extraction(monkeypatch, {"/config/config.boot": CONFIG_BOOT})
    backup_env.service.capture_config_backup(backup_env.lab_data, 7)

    response = route_client.get("/api/labs/trainee/nested/sample.json/nodes/7/config-backups")

    assert response.status_code == 200
    body = response.json()
    assert (body["code"], body["status"]) == (200, "success")
    assert [entry["name"] for entry in body["data"]["backups"]] == [
        "20261213T123456Z-stopped.tar"
    ]
    assert body["data"]["backups"][0]["method"] == "guestfish-ro"


def test_download_route_streams_the_exact_archive(route_client, backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"overlay")
    _fake_extraction(monkeypatch, {"/config/config.boot": CONFIG_BOOT})
    backup_env.service.capture_config_backup(backup_env.lab_data, 7)
    archive = backup_env.work_dir / "config-backups" / "20261213T123456Z-stopped.tar"

    response = route_client.get(
        "/api/labs/trainee/nested/sample.json/nodes/7/config-backups"
        "/20261213T123456Z-stopped.tar"
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/x-tar"
    assert response.headers["content-disposition"] == (
        'attachment; filename="node-7-config-backup-20261213T123456Z-stopped.tar"'
    )
    assert response.headers["cache-control"] == "private, no-store"
    assert response.content == archive.read_bytes()


@pytest.mark.parametrize(
    "name, expected",
    [
        # Reaches the handler; the published-name pattern refuses it.
        ("not-a-backup.tar", 400),
        ("20260101T000000Z-stopped.tar.exe", 400),
        # decodes to ".." as the single segment: refused by the name pattern.
        ("%2e%2e", 400),
        # decodes into a path traversal: never routed to the backup at all.
        ("%2e%2e%2f20260101T000000Z-stopped.tar", 403),
        ("20260101T000000Z-stopped.tar%2f%2e%2e%2f%2e%2e%2fescape", 403),
    ],
)
def test_download_route_refuses_names_outside_the_pattern(route_client, name, expected):
    response = route_client.get(
        f"/api/labs/trainee/nested/sample.json/nodes/7/config-backups/{name}"
    )
    assert response.status_code == expected


def test_download_route_reports_a_missing_archive(route_client):
    response = route_client.get(
        "/api/labs/trainee/nested/sample.json/nodes/7/config-backups"
        "/20260101T000000Z-stopped.tar"
    )
    assert response.status_code == 404
    assert response.json()["code"] == 404


# --- boot disk selection (#701) --------------------------------------------------


def _managed_node_extras() -> dict:
    return {
        "disks": {
            "version": 1,
            "mode": "single",
            "attached": [
                {"id": "a" * 32, "bus": "virtio", "slot": 0, "boot": True,
                 "backing": "qemu/vyos-sandbox/hda.qcow2", "name": "virtioa.qcow2"},
            ],
            "detached": [],
        }
    }


def test_a_managed_node_backs_up_its_layout_boot_disk(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    node = backup_env.lab_data["nodes"]["7"]
    node["extras"] = _managed_node_extras()
    data_file = backup_env.work_dir / f"{'a' * 32}.qcow2"
    data_file.write_bytes(b"managed overlay")
    (backup_env.work_dir / "virtioa.qcow2").symlink_to(data_file.name)
    guestfish = FakeGuestfish({"/config/config.boot": CONFIG_BOOT})

    manifest = _capture(backup_env, guestfish)

    # The extraction reads the boot disk through its presentation name.
    assert guestfish.calls[0][0] == backup_env.work_dir / "virtioa.qcow2"
    assert manifest["source_disk"] == "virtioa.qcow2"


def test_a_managed_running_node_backs_up_its_layout_boot_disk(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    node = backup_env.lab_data["nodes"]["7"]
    node["extras"] = _managed_node_extras()
    data_file = backup_env.work_dir / f"{'a' * 32}.qcow2"
    data_file.write_bytes(b"managed live overlay")
    (backup_env.work_dir / "virtioa.qcow2").symlink_to(data_file.name)
    # The hypervisor reports the file it holds through the link; exact-path
    # matching resolves both sides to the same disk.
    transport = FakeQmpSession(data_file)

    manifest = _capture(
        backup_env, FakeGuestfish({"/config/config.boot": CONFIG_BOOT}),
        running=True, transport_factory=lambda _path: transport,
    )

    assert manifest["method"] == "qmp-blockdev-backup"
    assert manifest["source_disk"] == "virtioa.qcow2"
    assert "query-named-block-nodes" in _command_names(transport)


def test_a_legacy_multi_disk_node_backs_up_the_bootindex_overlay_when_stopped(backup_env, monkeypatch):
    # Intended change (#701): a multi-disk stopped backup reads the disk that
    # actually holds the bootindex (hda.qcow2) instead of falling back to the
    # base image for lack of a virtioa.qcow2.
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    image_dir = backup_env.images_dir / "qemu" / "vyos-sandbox"
    image_dir.mkdir(parents=True)
    (image_dir / "hda.qcow2").write_bytes(b"base a")
    (image_dir / "hdb.qcow2").write_bytes(b"base b")
    overlay = backup_env.work_dir / "hda.qcow2"
    overlay.write_bytes(b"multi-disk overlay")
    guestfish = FakeGuestfish({"/config/config.boot": CONFIG_BOOT})

    manifest = _capture(backup_env, guestfish)

    assert guestfish.calls[0][0] == overlay
    assert manifest["source_disk"] == "hda.qcow2"


def test_a_legacy_multi_disk_node_without_overlays_still_reads_the_base_image(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    image_dir = backup_env.images_dir / "qemu" / "vyos-sandbox"
    image_dir.mkdir(parents=True)
    (image_dir / "hda.qcow2").write_bytes(b"base a")
    (image_dir / "hdb.qcow2").write_bytes(b"base b")

    manifest = _capture(backup_env, FakeGuestfish({"/config/config.boot": CONFIG_BOOT}))

    assert manifest["source_disk"] == "hda.qcow2"


def test_a_legacy_single_disk_node_keeps_virtioa_exactly(backup_env, monkeypatch):
    _pin_time(monkeypatch, datetime(2026, 12, 13, 12, 34, 56, tzinfo=timezone.utc))
    (backup_env.work_dir / "virtioa.qcow2").write_bytes(b"single overlay")
    guestfish = FakeGuestfish({"/config/config.boot": CONFIG_BOOT})

    manifest = _capture(backup_env, guestfish)

    assert guestfish.calls[0][0] == backup_env.work_dir / "virtioa.qcow2"
    assert manifest["source_disk"] == "virtioa.qcow2"


def test_a_managed_node_without_attached_disks_has_no_disk_to_back_up(backup_env):
    node = backup_env.lab_data["nodes"]["7"]
    node["extras"] = {"disks": {"version": 1, "mode": "single", "attached": []}}

    with pytest.raises(ConfigBackupError) as refused:
        _capture(backup_env, FakeGuestfish({}))

    assert refused.value.reason == "no_disk"
