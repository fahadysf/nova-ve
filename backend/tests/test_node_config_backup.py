# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Node configuration backups (#428): recipes, engine, service and routes.

Everything here is hermetic: guestfish and QMP are fakes injected into the
engine; no appliance, hypervisor or host tool is required.
"""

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

#: What the fake ``qemu-img info`` reports for the live overlay.
_FAKE_DISK_SIZE = 1 << 20


def _fake_image_info(disk: Path) -> dict:
    return {"virtual-size": _FAKE_DISK_SIZE}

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
    """Stands in for the read-only guestfish session: writes the files a
    real extraction would have downloaded."""

    def __init__(self, files: dict[str, bytes] | None = None):
        self.files = dict(files or {})
        self.calls: list[tuple[Path, str, list[str], Path]] = []

    def extract(self, disk, image_format, files, staging_dir):
        self.calls.append((Path(disk), image_format, list(files), Path(staging_dir)))
        extracted: dict[str, Path] = {}
        for index, spec in enumerate(files):
            if spec.path not in self.files:
                continue
            host_path = Path(staging_dir) / str(index) / Path(spec.path).name
            host_path.parent.mkdir(parents=True, exist_ok=True)
            host_path.write_bytes(self.files[spec.path])
            extracted[spec.path] = host_path
        return extracted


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
                {"node-name": "#block123", "drv": "file", "file": str(self.overlay)},
                {"node-name": "drive0", "drv": "qcow2", "file": str(self.overlay)},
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
        lambda: ConfigBackupEngine(
            guestfish_runner=FakeGuestfish(files), image_info=_fake_image_info
        ),
    )


def _capture(
    backup_env, guestfish, recipe=RECIPE, running=False,
    transport_factory=None, image_info=_fake_image_info,
):
    engine = ConfigBackupEngine(
        guestfish_runner=guestfish, qmp_transport=transport_factory, image_info=image_info
    )
    node = backup_env.lab_data["nodes"]["7"]
    return engine.capture(backup_env.lab_dir, backup_env.work_dir, node, recipe, running)


def _command_names(transport) -> list[str]:
    return [command for command, _ in transport.calls]


# ---------------------------------------------------------------------------
# Recipe validation (template service)
# ---------------------------------------------------------------------------


def test_builtin_vyos_template_declares_the_config_boot_recipe(backup_env):
    backup_env.settings.TEMPLATES_DIR = REPO_ROOT / "backend" / "templates"
    invalidate_template_cache()
    try:
        recipe = TemplateService().config_backup_recipe("qemu", "vyos")
    finally:
        backup_env.settings.TEMPLATES_DIR = backup_env.templates_dir
        invalidate_template_cache()
    assert recipe == ConfigBackupRecipe(
        notes="VyOS persistent configuration",
        files=(ConfigBackupFileSpec(path="/config/config.boot", optional=False),),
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
    """The path travels verbatim on the guestfish command stream and becomes
    an archive member name, so only letters, digits and ``/ . _ -`` survive."""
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
        "guest_path": "/config/config.boot",
        "member": "files/0/config.boot",
        "bytes": len(CONFIG_BOOT),
        "sha256": hashlib.sha256(CONFIG_BOOT).hexdigest(),
    }
    assert extra["guest_path"] == "/config/config.json"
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
    assert [entry["guest_path"] for entry in manifest["files"]] == ["/config/config.boot"]
    with tarfile.open(backup_env.work_dir / "config-backups" / "20261213T123456Z-stopped.tar", "r:") as tar:
        assert {member.name for member in tar.getmembers()} == {
            "manifest.json", "files/0/config.boot"
        }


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
                    {"node-name": "drive0", "drv": "qcow2", "file": str(overlay)}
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
                return {"return": [{"node-name": "drive0", "drv": "qcow2", "file": str(overlay)}]}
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
                return {"return": [{"node-name": "drive0", "drv": "qcow2", "file": str(overlay)}]}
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
                return {"return": [{"node-name": "drive0", "drv": "qcow2", "file": str(overlay)}]}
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


def test_running_capture_refuses_when_the_disk_cannot_be_measured(backup_env):
    overlay = backup_env.work_dir / "virtioa.qcow2"
    overlay.write_bytes(b"live overlay")

    for image_info in (
        lambda disk: {},
        lambda disk: {"virtual-size": 0},
        lambda disk: {"virtual-size": "big"},
    ):
        with pytest.raises(ConfigBackupError) as refused:
            _capture(
                backup_env, FakeGuestfish({"/config/config.boot": CONFIG_BOOT}),
                running=True, image_info=image_info,
            )
        assert refused.value.reason == "image_info_failed"
        assert refused.value.status == 500
    assert list((backup_env.work_dir / "config-backups").glob(".qmp-target-*")) == []


def test_qemu_img_info_contract(monkeypatch, tmp_path):
    """The default size probe shells out to ``qemu-img info --output=json``."""
    disk = tmp_path / "virtioa.qcow2"
    disk.write_bytes(b"disk")
    commands: list[list[str]] = []
    monkeypatch.setattr(
        "app.services.node_config_backup.get_settings",
        lambda: SimpleNamespace(QEMU_IMG_BINARY="/usr/bin/qemu-img"),
    )

    def fake_run(command, **kwargs):
        commands.append(list(command))
        return SimpleNamespace(returncode=0, stdout='{"virtual-size": 12345678}', stderr="")

    monkeypatch.setattr(engine_module.subprocess, "run", fake_run)
    info = engine_module._qemu_img_info(disk)
    assert info == {"virtual-size": 12345678}
    assert commands == [["/usr/bin/qemu-img", "info", "--output=json", str(disk)]]

    monkeypatch.setattr(
        engine_module.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="boom"),
    )
    with pytest.raises(ConfigBackupError) as refused:
        engine_module._qemu_img_info(disk)
    assert refused.value.reason == "image_info_failed"
    assert refused.value.status == 500
    assert "qemu-img" in refused.value.message or "info" in refused.value.message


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


def test_default_runner_runs_one_read_only_session_with_downloads_on_stdin(
    monkeypatch, tmp_path
):
    disk = tmp_path / "virtioa.qcow2"
    disk.write_bytes(b"disk")
    staging = tmp_path / "staging"
    commands: list[tuple[list[str], str, int]] = []

    def fake_run(command, input=None, capture_output=True, text=True, timeout=None):
        commands.append((list(command), input, timeout))
        for line in input.splitlines():
            body = line[1:] if line.startswith("-") else line
            head, _, rest = body.partition(" ")
            if head == "download":
                guest, host = rest.split(" ", 1)
                target = Path(host)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(CONFIG_BOOT if guest == "/config/config.boot" else b"")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(engine_module.subprocess, "run", fake_run)
    monkeypatch.setattr(engine_module, "_guestfish_binary", lambda: "/usr/bin/guestfish")

    extracted = GuestfishProcessRunner().extract(
        disk,
        "qcow2",
        (
            ConfigBackupFileSpec(path="/config/config.boot"),
            ConfigBackupFileSpec(path="/config/config.json", optional=True),
        ),
        staging,
    )

    command, script, timeout = commands[0]
    assert command == ["/usr/bin/guestfish", "--ro", "--format", "qcow2", "-a", str(disk), "-i"]
    script_lines = script.splitlines()
    # Required downloads are plain; optional ones carry guestfish's
    # ignore-errors prefix so a missing file cannot abort the session.
    assert script_lines[0] == f"download /config/config.boot {staging / '0' / 'config.boot'}"
    assert script_lines[1] == f"-download /config/config.json {staging / '1' / 'config.json'}"
    assert script_lines[-1] == "exit"
    assert timeout == engine_module._GUESTFISH_TIMEOUT_S
    assert extracted == {
        "/config/config.boot": staging / "0" / "config.boot",
        "/config/config.json": staging / "1" / "config.json",
    }


def test_default_runner_ignores_missing_optionals_without_aborting(
    monkeypatch, tmp_path
):
    """A missing OPTIONAL file must not abort the guestfish script: the
    `-` (ignore-errors) prefix keeps later required downloads running.

    The fake process models the real abort semantics — an unprefixed failed
    download ends the session — so this proves the ordering outcome, not
    just the constructed script.
    """
    disk = tmp_path / "virtioa.qcow2"
    disk.write_bytes(b"disk")
    staging = tmp_path / "staging"
    scripts: list[str] = []
    available = {"/config/config.boot": CONFIG_BOOT}

    def fake_run(command, input=None, capture_output=True, text=True, timeout=None):
        scripts.append(input)
        returncode = 0
        for line in input.splitlines():
            optional = line.startswith("-")
            body = line[1:] if optional else line
            head, _, rest = body.partition(" ")
            if head != "download":
                continue
            guest, host = rest.split(" ", 1)
            if guest in available:
                target = Path(host)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(available[guest])
            elif not optional:
                # An unprefixed failed download aborts the session.
                returncode = 1
                break
        return SimpleNamespace(returncode=returncode, stdout="", stderr="")

    monkeypatch.setattr(engine_module.subprocess, "run", fake_run)
    monkeypatch.setattr(engine_module, "_guestfish_binary", lambda: "/usr/bin/guestfish")

    recipe = ConfigBackupRecipe(
        notes=None,
        files=(
            ConfigBackupFileSpec(path="/config/optional.json", optional=True),
            ConfigBackupFileSpec(path="/config/config.boot"),
        ),
    )
    extracted = GuestfishProcessRunner().extract(disk, "qcow2", recipe.files, staging)

    optional_line, required_line, exit_line = scripts[0].splitlines()
    assert optional_line.startswith(
        f"-download /config/optional.json {staging / '0' / 'optional.json'}"
    )
    assert required_line == f"download /config/config.boot {staging / '1' / 'config.boot'}"
    assert exit_line == "exit"
    assert len(scripts) == 1  # one appliance boot for the whole recipe
    # The required file after the missing optional one still downloaded.
    assert extracted == {"/config/config.boot": staging / "1" / "config.boot"}


def test_default_runner_reports_an_unreadable_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(engine_module, "_guestfish_binary", lambda: "/usr/bin/guestfish")

    def fake_run(command, input=None, capture_output=True, text=True, timeout=None):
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
                        "guest_path": "/config/config.boot",
                        "member": "files/0/config.boot",
                        "bytes": 12,
                        "sha256": "a" * 64,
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
