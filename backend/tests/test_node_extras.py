"""Tests for per-type node extras (tracker #48 / sub-issues #52-#56)."""

import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.routers import labs
from app.schemas.node import NodeBatchCreate, NodeCreate, NodeUpdate
from app.services.lab_service import LabService
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.services.template_service import TemplateService
from tests.conftest import _stub_host_net_for_qemu_start, _unregistered_lab_db


@pytest.fixture(autouse=True)
def reset_runtime_registry():
    NodeRuntimeService.reset_registry()
    yield
    NodeRuntimeService.reset_registry()


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


@pytest.fixture()
def extras_settings(tmp_path):
    labs_dir = tmp_path / "labs"
    images_dir = tmp_path / "images"
    tmp_dir = tmp_path / "tmp"
    templates_dir = tmp_path / "templates"
    for directory in (labs_dir, images_dir, tmp_dir, templates_dir):
        directory.mkdir()
    return SimpleNamespace(
        LABS_DIR=labs_dir,
        IMAGES_DIR=images_dir,
        TMP_DIR=tmp_dir,
        TEMPLATES_DIR=templates_dir,
        QEMU_BINARY="qemu-system-x86_64",
        QEMU_IMG_BINARY="qemu-img",
        DOCKER_HOST="unix:///var/run/docker.sock",
        SESSION_MAX_AGE=14400,
    )


@pytest.fixture()
def patched_extras_settings(monkeypatch, extras_settings):
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: extras_settings)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: extras_settings)
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: extras_settings)
    return extras_settings


@pytest.fixture()
def populated_templates(patched_extras_settings):
    settings = patched_extras_settings
    _write_text(
        settings.TEMPLATES_DIR / "qemu" / "csr.yml",
        """type: qemu
name: CSR1000v
cpu: 2
ram: 4096
ethernet: 2
console_type: telnet
icon_type: router
cpulimit: 1
extras:
  architecture: x86_64
  qemu_nic: virtio-net-pci
""",
    )
    _write_text(
        settings.TEMPLATES_DIR / "docker" / "docker.yml",
        """type: docker
name: Docker
cpu: 1
ram: 256
ethernet: 1
console_type: telnet
icon_type: server
cpulimit: 1
""",
    )
    _write_text(
        settings.TEMPLATES_DIR / "iol" / "iol.yml",
        """type: iol
name: IOL
cpu: 1
ram: 1024
ethernet: 4
console_type: telnet
icon_type: router
cpulimit: 1
""",
    )
    _write_text(
        settings.TEMPLATES_DIR / "dynamips" / "c7200.yml",
        """type: dynamips
name: C7200
cpu: 1
ram: 512
ethernet: 2
console_type: telnet
icon_type: router
cpulimit: 1
""",
    )

    image_dir = settings.IMAGES_DIR / "qemu" / "csr1000v"
    image_dir.mkdir(parents=True, exist_ok=True)
    (image_dir / "hda.qcow2").write_text("base")

    iol_image = settings.IMAGES_DIR / "iol" / "iol-i86bi"
    iol_image.mkdir(parents=True, exist_ok=True)
    (iol_image / "i86bi.bin").write_text("iol")

    dynamips_image = settings.IMAGES_DIR / "dynamips" / "c7200-image"
    dynamips_image.mkdir(parents=True, exist_ok=True)
    (dynamips_image / "c7200.image").write_text("dynamips")

    _write_text(
        settings.LABS_DIR / "demo.json",
        json.dumps(
            {
                "schema": 2,
                "id": "lab-extras",
                "meta": {"name": "demo"},
                "viewport": {"x": 0, "y": 0, "zoom": 1.0},
                "nodes": {},
                "networks": {},
                "links": [],
                "defaults": {"link_style": "orthogonal"},
            }
        ),
    )
    return settings


def _admin():
    return SimpleNamespace(username="admin", role="admin", html5=True)


def test_dynamips_launcher_receives_the_selected_image(monkeypatch, populated_templates):
    from app.services.runtime.dynamips import DynamipsError, DynamipsLauncher

    runtime = NodeRuntimeService()
    monkeypatch.setattr(runtime, "_allocate_console_port", lambda _: 15001)

    def receive(**kwargs):
        assert kwargs["template"]["image"] == "c7200-image"
        assert kwargs["template"]["slot1"] == ""
        raise DynamipsError("End of fixture.")

    monkeypatch.setattr(DynamipsLauncher, "instance", lambda: SimpleNamespace(start_node=receive))
    with pytest.raises(NodeRuntimeError, match="End of fixture"):
        runtime._start_dynamips_node(
            {"id": "fixture", "links": [], "networks": {}},
            {"id": 1, "type": "dynamips", "template": "c7200", "image": "c7200-image",
             "extras": {"image": "alternate-fixture-image", "slot1": ""}},
        )


def test_catalog_surfaces_extras_schema_per_type(populated_templates):
    catalog = TemplateService().build_node_catalog()
    by_type = {(template["type"], template["key"]): template for template in catalog["templates"]}

    qemu_template = by_type[("qemu", "csr")]
    assert qemu_template["defaults"]["extras"]["architecture"] == "x86_64"
    assert qemu_template["defaults"]["extras"]["qemu_nic"] == "virtio-net-pci"
    qemu_keys = {field["key"] for field in qemu_template["extras_schema"]}
    assert {"architecture", "qemu_nic", "qemu_options", "qemu_version", "uuid", "firstmac", "cpulimit"} <= qemu_keys

    docker_template = by_type[("docker", "docker")]
    docker_keys = {field["key"] for field in docker_template["extras_schema"]}
    assert {"cpulimit", "restart_policy", "environment", "extra_args", "command"} <= docker_keys

    iol_template = by_type[("iol", "iol")]
    iol_keys = {field["key"] for field in iol_template["extras_schema"]}
    assert {"serial", "nvram", "config", "idle_pc"} <= iol_keys
    config = next(field for field in iol_template["extras_schema"] if field["key"] == "config")
    assert [option["value"] for option in config["options"]] == ["Unconfigured", "Saved"]

    dynamips_template = by_type[("dynamips", "c7200")]
    dynamips_keys = {field["key"] for field in dynamips_template["extras_schema"]}
    assert {"slot0", "slot1", "slot6", "nvram", "npe", "midplane", "idlepc"} <= dynamips_keys


@pytest.mark.parametrize("surface", ["catalog", "defaults"])
@pytest.mark.parametrize(
    ("template_type", "yaml_config", "expected_config"),
    [("iol", "Exported", "Unconfigured"), ("iol", "Saved", "Saved"), ("qemu", "Exported", "Exported")],
)
def test_template_defaults_normalize_legacy_iol_config(
    patched_extras_settings, surface, template_type, yaml_config, expected_config
):
    _write_text(
        patched_extras_settings.TEMPLATES_DIR / template_type / "vendor.yml",
        f"""type: {template_type}
name: Vendor node
extras:
  config: {yaml_config}
  vendor_setting: preserve
""",
    )
    service = TemplateService()
    if surface == "catalog":
        catalog = service.build_node_catalog(discover_docker_images=False)
        entry = next(template for template in catalog["templates"] if template["key"] == "vendor")
        extras = entry["defaults"]["extras"]
    else:
        extras = service.template_extras(template_type, "vendor")

    assert extras["config"] == expected_config
    assert extras["vendor_setting"] == "preserve"


@pytest.mark.asyncio
async def test_create_node_persists_extras_round_trip(populated_templates):
    response = await labs.create_node(
        "demo.json",
        NodeCreate(
            name="csr-1",
            type="qemu",
            template="csr",
            image="csr1000v",
            extras={"qemu_options": "-nographic", "architecture": "aarch64"},
        ),
        current_user=_admin(),
    )
    assert response["code"] == 200
    assert response["data"]["extras"]["qemu_options"] == "-nographic"
    assert response["data"]["extras"]["architecture"] == "aarch64"
    assert response["data"]["extras"]["qemu_nic"] == "virtio-net-pci"

    lab_data = LabService.read_lab_json_static("demo.json")
    persisted = lab_data["nodes"]["1"]
    assert persisted["extras"]["qemu_options"] == "-nographic"


@pytest.mark.asyncio
async def test_node_update_accepts_extras_when_stopped(populated_templates):
    create = await labs.create_node(
        "demo.json",
        NodeCreate(name="csr-1", type="qemu", template="csr", image="csr1000v"),
        current_user=_admin(),
    )
    node_id = create["data"]["id"]

    update = await labs.update_node(
        "demo.json",
        node_id,
        NodeUpdate(extras={"qemu_options": "-enable-kvm", "qemu_nic": "e1000"}),
        current_user=_admin(),
    )
    assert update["code"] == 200
    assert update["data"]["extras"]["qemu_options"] == "-enable-kvm"
    assert update["data"]["extras"]["qemu_nic"] == "e1000"


def _make_qemu_node_lab(populated_templates, extras: dict) -> dict:
    lab_data = {
        "schema": 2,
        "id": "lab-qemu",
        "meta": {"name": "qemu"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "csr-1",
                "type": "qemu",
                "image": "csr1000v",
                "console": "telnet",
                "cpu": 2,
                "ram": 1024,
                "ethernet": 2,
                "firstmac": "50:00:00:01:00:00",
                "extras": extras,
            }
        },
        "networks": {},
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }
    (populated_templates.LABS_DIR / "qemu.json").write_text(json.dumps(lab_data))
    return lab_data


def _stub_qemu_subprocess(monkeypatch, recorded):
    def fake_run(cmd, capture_output=False, text=False, **_kwargs):
        if len(cmd) >= 2 and cmd[1] == "--version":
            return SimpleNamespace(returncode=0, stdout="QEMU emulator version 8.2.0\n", stderr="")
        recorded.append(cmd)
        if os.path.basename(cmd[0]) == "qemu-img":
            Path(cmd[-1]).write_text("overlay")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    def fake_popen(cmd, cwd=None, stdin=None, stdout=None, stderr=None, start_new_session=None):
        recorded.append(cmd)
        if stdout is not None:
            stdout.write(b"boot\n")
        return SimpleNamespace(pid=4321, poll=lambda: None)

    monkeypatch.setattr(
        "app.services.node_runtime_service.NodeRuntimeService._resolve_binary",
        staticmethod(lambda binary: binary),
    )
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", fake_run)
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.Popen", fake_popen)
    monkeypatch.setattr("app.services.node_runtime_service.time.sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda pid: SimpleNamespace(
            create_time=lambda: 111.0,
            cpu_percent=lambda interval=0.0: 0,
            memory_info=lambda: SimpleNamespace(rss=0),
            wait=lambda timeout=5: None,
            is_running=lambda: True,
            status=lambda: "running",
        ),
    )

    # Issue #174: every non-uplink boot iface now provisions a host TAP at
    # start. Stub host_net so this unit test runs without a privileged helper.
    # Issue #175 (S3): canonicalised in tests/conftest.py.
    _stub_host_net_for_qemu_start(monkeypatch)


@pytest.mark.asyncio
async def test_qemu_runtime_honors_qemu_options_and_nic(monkeypatch, populated_templates):
    _make_qemu_node_lab(
        populated_templates,
        {"qemu_options": "-nographic -enable-kvm", "qemu_nic": "virtio-net-pci"},
    )
    recorded = []
    _stub_qemu_subprocess(monkeypatch, recorded)

    response = await labs.start_node("qemu.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 200

    qemu_cmd = next(cmd for cmd in recorded if os.path.basename(cmd[0]).startswith("qemu-system"))
    assert "-nographic" in qemu_cmd
    assert "-enable-kvm" in qemu_cmd
    nic_devices = [arg for arg in qemu_cmd if arg.startswith("virtio-net-pci,")]
    assert nic_devices, f"expected virtio-net-pci nic, got {qemu_cmd}"


@pytest.mark.asyncio
async def test_qemu_runtime_uses_arch_specific_binary(monkeypatch, populated_templates):
    _make_qemu_node_lab(populated_templates, {"architecture": "aarch64"})
    recorded = []
    _stub_qemu_subprocess(monkeypatch, recorded)

    response = await labs.start_node("qemu.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 200
    qemu_cmd = next(cmd for cmd in recorded if "qemu-system" in os.path.basename(cmd[0]))
    assert os.path.basename(qemu_cmd[0]) == "qemu-system-aarch64"


@pytest.mark.asyncio
async def test_qemu_runtime_rejects_invalid_qemu_options(monkeypatch, populated_templates):
    _make_qemu_node_lab(populated_templates, {"qemu_options": '-name "unterminated'})
    recorded = []
    _stub_qemu_subprocess(monkeypatch, recorded)

    response = await labs.start_node("qemu.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 400
    assert "qemu_options" in response["message"].lower()


def _stub_docker_subprocess(monkeypatch, recorded, containers):
    def fake_run(cmd, capture_output=False, text=False, **_kwargs):
        recorded.append(cmd)
        args = cmd[3:] if len(cmd) > 2 and cmd[1] == "--host" else cmd[1:]
        if args[:2] == ["network", "inspect"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="missing")
        if args[:2] == ["network", "create"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == "run":
            container_name = args[args.index("--name") + 1]
            containers[container_name] = {"running": True, "pid": 1234}
            return SimpleNamespace(returncode=0, stdout=f"{container_name}-cid\n", stderr="")
        if args[:2] == ["inspect", "-f"]:
            template = args[2]
            container = containers.get(args[3])
            if not container:
                return SimpleNamespace(returncode=1, stdout="", stderr="missing")
            if template == "{{.State.Pid}}":
                return SimpleNamespace(returncode=0, stdout=f"{container['pid']}\n", stderr="")
            if template == "{{.State.Running}}":
                return SimpleNamespace(returncode=0, stdout="true\n", stderr="")
        if args[0] == "stop":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == "rm":
            containers.pop(args[-1], None)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        "app.services.node_runtime_service.NodeRuntimeService._resolve_binary",
        staticmethod(lambda binary: binary),
    )
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", fake_run)
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda pid: SimpleNamespace(create_time=lambda: 111.0),
    )


@pytest.mark.asyncio
async def test_docker_runtime_honors_env_restart_and_extra_args(monkeypatch, populated_templates):
    lab_data = {
        "schema": 2,
        "id": "lab-docker",
        "meta": {"name": "docker"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "alpine-a",
                "type": "docker",
                "image": "alpine:latest",
                "console": "telnet",
                "cpu": 1,
                "ram": 256,
                "ethernet": 1,
                "interfaces": [],
                "extras": {
                    "environment": [
                        {"key": "FOO", "value": "bar"},
                        {"key": "BAZ", "value": "qux"},
                    ],
                    "restart_policy": "unless-stopped",
                    "extra_args": "--cap-add=NET_ADMIN",
                },
            }
        },
        "networks": {},
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }
    (populated_templates.LABS_DIR / "docker.json").write_text(json.dumps(lab_data))

    recorded: list[list[str]] = []
    containers: dict[str, dict] = {}
    _stub_docker_subprocess(monkeypatch, recorded, containers)

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 200

    run_cmd = next(cmd for cmd in recorded if "run" in cmd and "--name" in cmd)
    assert "--restart" in run_cmd
    assert run_cmd[run_cmd.index("--restart") + 1] == "unless-stopped"

    env_pairs = [run_cmd[idx + 1] for idx, value in enumerate(run_cmd) if value == "-e"]
    assert "FOO=bar" in env_pairs
    assert "BAZ=qux" in env_pairs

    assert "--cap-add=NET_ADMIN" in run_cmd


@pytest.mark.asyncio
async def test_docker_vnc_runtime_uses_configured_container_port(monkeypatch, populated_templates):
    lab_data = {
        "schema": 2,
        "id": "lab-docker",
        "meta": {"name": "docker"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "firefox-vnc",
                "type": "docker",
                "image": "accetto/ubuntu-vnc-xfce-firefox-g3:latest",
                "console": "vnc",
                "cpu": 1,
                "ram": 1024,
                "ethernet": 1,
                "interfaces": [],
                "extras": {"vnc_port": 5901},
            }
        },
        "networks": {},
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }
    (populated_templates.LABS_DIR / "docker.json").write_text(json.dumps(lab_data))

    recorded: list[list[str]] = []
    containers: dict[str, dict] = {}
    _stub_docker_subprocess(monkeypatch, recorded, containers)

    proxy_calls: list[dict[str, int | str]] = []

    def fake_console_proxy_start(*, node_pid: int, listen_port: int, target_port: int, log_id: str) -> int:
        proxy_calls.append(
            {"node_pid": node_pid, "listen_port": listen_port, "target_port": target_port, "log_id": log_id}
        )
        return 4321

    monkeypatch.setattr(
        "app.services.node_runtime_service.host_net.console_proxy_start",
        fake_console_proxy_start,
    )

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 200

    run_cmd = next(cmd for cmd in recorded if "run" in cmd and "--name" in cmd)
    published = run_cmd[run_cmd.index("-p") + 1]
    assert published.endswith(":5901")
    assert proxy_calls
    assert proxy_calls[0]["target_port"] == 5901
    from app.services.host_net import console_proxy_log_id

    assert proxy_calls[0]["log_id"] == console_proxy_log_id(lab_data["id"], 1)


@pytest.mark.asyncio
async def test_docker_runtime_forwards_each_rule_into_the_container_until_it_stops(monkeypatch, populated_templates):
    lab_data = _docker_lab_with_command("tail -f /dev/null")
    lab_data["nodes"]["1"]["extras"]["port_forwards"] = [
        {"protocol": "tcp", "host_port": 0, "target_port": 8080},
        {"protocol": "udp", "host_port": 0, "target_port": 53},
    ]
    (populated_templates.LABS_DIR / "docker.json").write_text(json.dumps(lab_data))
    _stub_docker_subprocess(monkeypatch, [], {})
    started: list[tuple[dict, int]] = []

    def fake_console_proxy_start(**kwargs):
        pid = 4300 + len(started) + 1
        started.append((kwargs, pid))
        return pid

    monkeypatch.setattr("app.services.node_runtime_service.host_net.console_proxy_start", fake_console_proxy_start)
    stopped: list[int] = []
    monkeypatch.setattr("app.services.node_runtime_service.host_net.console_proxy_stop", stopped.append)

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 200

    forwards = {call["target_port"]: (call, pid) for call, pid in started if "target_ip" in call}
    assert [(call["proto"], call["listen_port"], call["target_ip"]) for call, _pid in forwards.values()] == [
        ("tcp", 40001, "127.0.0.1"),
        ("udp", 40001, "127.0.0.1"),
    ]
    runtime = NodeRuntimeService()._runtime_record("lab-docker", 1)
    assert sorted((forward["target_port"], forward["proxy_pid"]) for forward in runtime["port_forwards"]) == [
        (53, forwards[53][1]),
        (8080, forwards[8080][1]),
    ]

    NodeRuntimeService().stop_node(lab_data, 1)

    assert sorted(stopped) == sorted(pid for _call, pid in started)


@pytest.mark.asyncio
async def test_docker_start_rolls_back_when_a_port_forward_proxy_fails(monkeypatch, populated_templates):
    lab_data = _docker_lab_with_command("tail -f /dev/null")
    lab_data["nodes"]["1"]["extras"]["port_forwards"] = [
        {"protocol": "tcp", "host_port": 0, "target_port": 8080},
        {"protocol": "tcp", "host_port": 0, "target_port": 8443},
    ]
    (populated_templates.LABS_DIR / "docker.json").write_text(json.dumps(lab_data))
    recorded: list[list[str]] = []
    _stub_docker_subprocess(monkeypatch, recorded, {})
    attempts = 0

    def fake_console_proxy_start(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise RuntimeError("helper refused the second proxy")
        return 4301

    monkeypatch.setattr("app.services.node_runtime_service.host_net.console_proxy_start", fake_console_proxy_start)
    stopped: list[int] = []
    monkeypatch.setattr("app.services.node_runtime_service.host_net.console_proxy_stop", stopped.append)

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())

    assert response["code"] == 400
    assert "port forward proxy" in response["message"]
    assert stopped == [4301]
    assert any("rm" in cmd for cmd in recorded)
    assert NodeRuntimeService()._runtime_record("lab-docker", 1) is None


def _docker_lab_with_command(command_value):
    return {
        "schema": 2,
        "id": "lab-docker",
        "meta": {"name": "docker"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "alpine-a",
                "type": "docker",
                "image": "alpine:latest",
                "console": "telnet",
                "cpu": 1,
                "ram": 256,
                "ethernet": 1,
                "interfaces": [],
                "extras": {"command": command_value},
            }
        },
        "networks": {},
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }


@pytest.mark.asyncio
async def test_docker_runtime_honors_command_string(monkeypatch, populated_templates):
    (populated_templates.LABS_DIR / "docker.json").write_text(
        json.dumps(_docker_lab_with_command("tail -f /dev/null"))
    )

    recorded: list[list[str]] = []
    containers: dict[str, dict] = {}
    _stub_docker_subprocess(monkeypatch, recorded, containers)

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 200

    run_cmd = next(cmd for cmd in recorded if "run" in cmd and "--name" in cmd)
    assert run_cmd.index("alpine:latest") < run_cmd.index("tail")
    assert run_cmd.index("tail") < run_cmd.index("-f")
    assert run_cmd.index("-f") < run_cmd.index("/dev/null")


@pytest.mark.asyncio
async def test_docker_runtime_honors_command_list(monkeypatch, populated_templates):
    (populated_templates.LABS_DIR / "docker.json").write_text(
        json.dumps(_docker_lab_with_command(["sleep", "infinity"]))
    )

    recorded: list[list[str]] = []
    containers: dict[str, dict] = {}
    _stub_docker_subprocess(monkeypatch, recorded, containers)

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 200

    run_cmd = next(cmd for cmd in recorded if "run" in cmd and "--name" in cmd)
    assert run_cmd.index("alpine:latest") < run_cmd.index("sleep")
    assert run_cmd.index("sleep") < run_cmd.index("infinity")


@pytest.mark.asyncio
async def test_docker_runtime_rejects_malformed_command_string(monkeypatch, populated_templates):
    (populated_templates.LABS_DIR / "docker.json").write_text(
        json.dumps(_docker_lab_with_command("sh -c 'unterminated"))
    )

    recorded: list[list[str]] = []
    containers: dict[str, dict] = {}
    _stub_docker_subprocess(monkeypatch, recorded, containers)

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 400
    assert "command" in response["message"].lower()


@pytest.mark.asyncio
async def test_docker_runtime_rejects_command_list_with_non_string(monkeypatch, populated_templates):
    (populated_templates.LABS_DIR / "docker.json").write_text(
        json.dumps(_docker_lab_with_command(["sleep", 123]))
    )

    recorded: list[list[str]] = []
    containers: dict[str, dict] = {}
    _stub_docker_subprocess(monkeypatch, recorded, containers)

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 400
    assert "command" in response["message"].lower()


@pytest.mark.asyncio
async def test_docker_runtime_command_empty_is_no_op(monkeypatch, populated_templates):
    (populated_templates.LABS_DIR / "docker.json").write_text(
        json.dumps(_docker_lab_with_command(""))
    )

    recorded: list[list[str]] = []
    containers: dict[str, dict] = {}
    _stub_docker_subprocess(monkeypatch, recorded, containers)

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 200

    run_cmd = next(cmd for cmd in recorded if "run" in cmd and "--name" in cmd)
    image_idx = run_cmd.index("alpine:latest")
    assert image_idx == len(run_cmd) - 1


@pytest.mark.asyncio
async def test_docker_runtime_rejects_invalid_restart_policy(monkeypatch, populated_templates):
    lab_data = {
        "schema": 2,
        "id": "lab-docker",
        "meta": {"name": "docker"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "alpine-a",
                "type": "docker",
                "image": "alpine:latest",
                "console": "telnet",
                "cpu": 1,
                "ram": 256,
                "ethernet": 1,
                "interfaces": [],
                "extras": {"restart_policy": "bogus"},
            }
        },
        "networks": {},
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }
    (populated_templates.LABS_DIR / "docker.json").write_text(json.dumps(lab_data))
    recorded: list[list[str]] = []
    containers: dict[str, dict] = {}
    _stub_docker_subprocess(monkeypatch, recorded, containers)

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 400
    assert "restart_policy" in response["message"].lower()


@pytest.mark.asyncio
async def test_iol_node_round_trips_extras(populated_templates):
    response = await labs.create_node(
        "demo.json",
        NodeCreate(
            name="iol-1",
            type="iol",
            template="iol",
            image="iol-i86bi",
            extras={"serial": 2, "nvram": 2048, "config": "Saved"},
        ),
        current_user=_admin(),
    )
    assert response["code"] == 200
    extras = response["data"]["extras"]
    assert extras["serial"] == 2
    assert extras["nvram"] == 2048
    assert extras["config"] == "Saved"


@pytest.mark.asyncio
async def test_dynamips_node_round_trips_slot_extras(populated_templates):
    response = await labs.create_node(
        "demo.json",
        NodeCreate(
            name="r1",
            type="dynamips",
            template="c7200",
            image="c7200-image",
            extras={"slot0": "C7200-IO-2FE", "slot1": "PA-FE-TX", "slot2": "PA-4T+", "npe": "npe-g2"},
        ),
        current_user=_admin(),
    )
    assert response["code"] == 200
    extras = response["data"]["extras"]
    assert extras["slot0"] == "C7200-IO-2FE"
    assert extras["slot1"] == "PA-FE-TX"
    assert extras["npe"] == "npe-g2"
    assert response["data"]["ethernet"] == 3
    assert len(response["data"]["interfaces"]) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize(("extras", "message"), [
    ({"slot1": "NM-1FE-TX"}, "NM-1FE-TX"),
    ({"slot7": "PA-FE-TX"}, "slot7"),
    ({"platform": "c3725"}, "template and image"),
    ({"nvram": 0}, "NVRAM"),
    ({"nvram": "0"}, "NVRAM"),
])
async def test_dynamips_rejects_invalid_hardware_before_save(populated_templates, batch, extras, message):
    path = populated_templates.LABS_DIR / "demo.json"
    before = path.read_bytes()
    fields = {
        "type": "dynamips", "template": "c7200", "image": "c7200-image",
        "extras": extras,
    }
    if batch:
        result = await labs.create_nodes_batch(
            "demo.json", NodeBatchCreate(name_prefix="Router", count=2, **fields), current_user=_admin(),
        )
    else:
        result = await labs.create_node(
            "demo.json", NodeCreate(name="Router", **fields), current_user=_admin(),
        )
    assert result["code"] == 400
    assert message in result["message"]
    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_dynamips_accepts_c7200_without_slot_zero(populated_templates):
    from app.services.template_service import DYNAMIPS_NO_IO_CARD

    result = await labs.create_node(
        "demo.json",
        NodeCreate(
            name="Router", type="dynamips", template="c7200", image="c7200-image",
            extras={"slot0": DYNAMIPS_NO_IO_CARD},
        ),
        current_user=_admin(),
    )
    assert result["code"] == 200
    assert result["data"]["extras"]["slot0"] == DYNAMIPS_NO_IO_CARD
    assert result["data"]["ethernet"] == 0
    assert result["data"]["interfaces"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_id_format", ["integer", "string"])
async def test_dynamips_edit_preserves_linked_port_identity(populated_templates, stored_id_format):
    from app.services.template_service import DYNAMIPS_NO_IO_CARD

    response = await labs.create_node(
        "demo.json",
        NodeCreate(
            name="Router", type="dynamips", template="c7200", image="c7200-image",
            extras={"slot1": "PA-FE-TX"},
        ),
        current_user=_admin(),
    )
    node_id = response["data"]["id"]
    extras = response["data"]["extras"]
    path = populated_templates.LABS_DIR / "demo.json"
    data = json.loads(path.read_text())
    stored_id = f"{node_id:03d}" if stored_id_format == "string" else node_id
    data["links"] = [{"from": {"node_id": stored_id, "interface_index": 0}, "to": {"network_id": 5}}]
    path.write_text(json.dumps(data))
    before = path.read_bytes()

    update = await labs.update_node(
        "demo.json", node_id,
        NodeUpdate(extras={**extras, "slot0": DYNAMIPS_NO_IO_CARD}),
        current_user=_admin(),
    )
    assert update["code"] == 400
    assert "disconnect" in update["message"].lower()
    assert path.read_bytes() == before

    update = await labs.update_node(
        "demo.json", node_id,
        NodeUpdate(extras={**extras, "slot2": "PA-2FE-TX", "nvram": 256, "midplane": "std", "idlepc": "0x123"}),
        current_user=_admin(),
    )
    assert update["code"] == 200
    saved = json.loads(path.read_text())["nodes"][str(node_id)]
    assert saved["ethernet"] == 4
    assert len(saved["interfaces"]) == 4
    assert saved["extras"]["nvram"] == 256
    assert saved["extras"]["midplane"] == "std"
    assert saved["extras"]["idlepc"] == "0x123"


@pytest.mark.asyncio
async def test_node_update_blocks_extras_changes_while_running(monkeypatch, populated_templates):
    create = await labs.create_node(
        "demo.json",
        NodeCreate(name="csr-1", type="qemu", template="csr", image="csr1000v"),
        current_user=_admin(),
    )
    node_id = create["data"]["id"]

    monkeypatch.setattr("app.routers.labs._node_is_running", lambda data, node_id: True)

    update = await labs.update_node(
        "demo.json",
        node_id,
        NodeUpdate(extras={"qemu_options": "-nographic"}),
        current_user=_admin(),
    )
    assert update["code"] == 400
    assert "stop the node" in update["message"].lower()


# ---------------------------------------------------------------------------
# Persistent paths (#551)
# ---------------------------------------------------------------------------


def _docker_lab_with_persist_paths(value):
    lab = _docker_lab_with_command("")
    lab["nodes"]["1"]["extras"] = {"persist_paths": value}
    return lab


@pytest.mark.asyncio
async def test_docker_runtime_mounts_a_labelled_volume_per_persistent_path(monkeypatch, populated_templates):
    lab = _docker_lab_with_persist_paths("/root\n\n  /home/lab/ \n/root\n")
    (populated_templates.LABS_DIR / "docker.json").write_text(json.dumps(lab))

    recorded: list[list[str]] = []
    _stub_docker_subprocess(monkeypatch, recorded, {})

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 200

    run_cmd = next(cmd for cmd in recorded if "run" in cmd and "--name" in cmd)
    mounts = [run_cmd[idx + 1] for idx, value in enumerate(run_cmd) if value == "--mount"]
    assert [mount.rpartition(",target=")[2] for mount in mounts] == ["/root", "/home/lab"]
    assert all(mount.startswith("type=volume,source=nova-ve-lab-docker-1-") for mount in mounts)
    assert run_cmd.index("--mount") < run_cmd.index("alpine:latest")

    creates = [cmd for cmd in recorded if cmd[3:5] == ["volume", "create"]]
    assert [cmd[-1] for cmd in creates] == [mount.split(",")[1].removeprefix("source=") for mount in mounts]
    assert len({cmd[-1] for cmd in creates}) == 2
    for cmd, path in zip(creates, ["/root", "/home/lab"]):
        labels = [cmd[idx + 1] for idx, value in enumerate(cmd) if value == "--label"]
        assert labels == ["nova-ve.lab=lab-docker", "nova-ve.node=1", f"nova-ve.path={path}"]
        assert recorded.index(cmd) < recorded.index(run_cmd)
    # The node now holds data, so its removal has to go through a wipe.
    assert NodeRuntimeService()._work_dir("lab-docker", 1).is_dir()


@pytest.mark.asyncio
async def test_docker_runtime_without_persistent_paths_creates_no_volume(monkeypatch, populated_templates):
    (populated_templates.LABS_DIR / "docker.json").write_text(json.dumps(_docker_lab_with_command("")))

    recorded: list[list[str]] = []
    _stub_docker_subprocess(monkeypatch, recorded, {})

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 200
    assert not [cmd for cmd in recorded if "volume" in cmd or "--mount" in cmd]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    ["root", "/", "//root", "/root/../etc", "/a,readonly", "/a:b", "/with space", ["/root", 5], 7],
)
async def test_docker_runtime_rejects_invalid_persistent_paths(monkeypatch, populated_templates, value):
    lab = _docker_lab_with_persist_paths(value)
    (populated_templates.LABS_DIR / "docker.json").write_text(json.dumps(lab))

    recorded: list[list[str]] = []
    _stub_docker_subprocess(monkeypatch, recorded, {})

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())
    assert response["code"] == 400
    assert "persist_paths" in response["message"]
    assert not [cmd for cmd in recorded if "run" in cmd or "volume" in cmd]


def _stub_docker_volumes(monkeypatch, recorded, *, listed="vol-a\nvol-b\n", list_code=0, remove_code=0):
    def fake_run(cmd, **_kwargs):
        recorded.append(cmd)
        if cmd[3:5] == ["volume", "ls"]:
            return SimpleNamespace(returncode=list_code, stdout=listed, stderr="")
        if cmd[3:5] == ["volume", "rm"]:
            return SimpleNamespace(returncode=remove_code, stdout="", stderr="volume is in use")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", staticmethod(lambda binary: binary))
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", fake_run)
    monkeypatch.setattr(NodeRuntimeService, "stop_node", lambda *args, **kwargs: None)


def test_wipe_removes_every_volume_labelled_for_the_node(monkeypatch, populated_templates):
    lab = _docker_lab_with_persist_paths("/root")
    service = NodeRuntimeService()
    work_dir = service._work_dir("lab-docker", 1)
    work_dir.mkdir(parents=True)
    recorded: list[list[str]] = []
    _stub_docker_volumes(monkeypatch, recorded)

    service.wipe_node(lab, 1)

    listing, removal = recorded
    assert listing[3:] == [
        "volume", "ls", "-q",
        "--filter", "label=nova-ve.lab=lab-docker",
        "--filter", "label=nova-ve.node=1",
    ]
    assert removal[3:] == ["volume", "rm", "vol-a", "vol-b"]
    assert not work_dir.exists()


@pytest.mark.parametrize("failure", [{"remove_code": 1}, {"list_code": 1}])
def test_wipe_keeps_the_work_dir_when_volumes_cannot_be_removed(monkeypatch, populated_templates, failure):
    lab = _docker_lab_with_persist_paths("/root")
    service = NodeRuntimeService()
    work_dir = service._work_dir("lab-docker", 1)
    work_dir.mkdir(parents=True)
    _stub_docker_volumes(monkeypatch, [], **failure)

    with pytest.raises(NodeRuntimeError, match="Docker volumes"):
        service.wipe_node(lab, 1)

    assert work_dir.is_dir()


def test_wipe_of_other_node_types_does_not_ask_docker(monkeypatch, populated_templates):
    lab = _docker_lab_with_persist_paths("/root")
    lab["nodes"]["1"]["type"] = "qemu"
    recorded: list[list[str]] = []
    _stub_docker_volumes(monkeypatch, recorded)

    NodeRuntimeService().wipe_node(lab, 1)

    assert recorded == []


def test_volume_removal_is_skipped_in_sandbox_mode(monkeypatch, populated_templates):
    recorded: list[list[str]] = []
    _stub_docker_volumes(monkeypatch, recorded)
    monkeypatch.setenv("NOVA_VE_SANDBOX_MODE", "1")

    NodeRuntimeService().remove_docker_volumes("lab-docker", 1, required=True)

    assert recorded == []


def _failing_docker(monkeypatch, recorded, failing):
    """The usual docker stub, with one subcommand made to fail."""
    _stub_docker_subprocess(monkeypatch, recorded, {})
    import app.services.node_runtime_service as runtime_module

    stub = runtime_module.subprocess.run

    def fake_run(cmd, **kwargs):
        if cmd[3:3 + len(failing)] == failing:
            recorded.append(cmd)
            return SimpleNamespace(returncode=1, stdout="", stderr="no space left on device")
        return stub(cmd, **kwargs)

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", fake_run)


@pytest.mark.asyncio
async def test_docker_runtime_does_not_run_without_its_volume(monkeypatch, populated_templates):
    lab = _docker_lab_with_persist_paths("/root")
    (populated_templates.LABS_DIR / "docker.json").write_text(json.dumps(lab))
    recorded: list[list[str]] = []
    _failing_docker(monkeypatch, recorded, ["volume", "create"])

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())

    assert response["code"] == 400
    assert "Docker volume for /root" in response["message"]
    assert not [cmd for cmd in recorded if cmd[3] == "run"]


@pytest.mark.asyncio
async def test_docker_node_with_a_volume_holds_data_even_if_the_run_fails(monkeypatch, populated_templates):
    lab = _docker_lab_with_persist_paths("/root")
    (populated_templates.LABS_DIR / "docker.json").write_text(json.dumps(lab))
    recorded: list[list[str]] = []
    _failing_docker(monkeypatch, recorded, ["run"])

    response = await labs.start_node("docker.json", 1, current_user=_admin(), db=_unregistered_lab_db())

    assert response["code"] == 400
    assert [cmd for cmd in recorded if cmd[3:5] == ["volume", "create"]]
    # Without the work directory the node could be removed without a wipe,
    # and its volume would stay behind.
    assert NodeRuntimeService()._work_dir("lab-docker", 1).is_dir()


def test_volume_names_keep_unusual_lab_ids_apart():
    from app.services.node_runtime_service import _docker_volume_name

    names = {_docker_volume_name(lab_id, 1, "/root") for lab_id in ("a b", "a:b", "a_b")}
    assert len(names) == 3
    assert all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]+", name) for name in names)
    assert _docker_volume_name("a_b", 1, "/root") != _docker_volume_name("a_b", 1, "/home/lab")
    assert _docker_volume_name("a_b", 1, "/root") != _docker_volume_name("a_b", 11, "/root")


def test_template_editor_rejects_invalid_persistent_paths():
    from app.services.image_library_service import TemplateUpdateInvalid, _validate_engine_value

    field = {"key": "persist_paths", "type": "textarea"}
    _validate_engine_value(field, "/root\n/home/lab")
    _validate_engine_value(field, "")
    for value in ("root", "/a,b", "/"):
        with pytest.raises(TemplateUpdateInvalid, match="persist_paths"):
            _validate_engine_value(field, value)
