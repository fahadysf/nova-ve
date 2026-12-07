# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import host_net
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService


@pytest.fixture(autouse=True)
def _reset_registry():
    NodeRuntimeService.reset_registry()
    yield
    NodeRuntimeService.reset_registry()


@pytest.fixture()
def patched_settings(monkeypatch, tmp_path):
    labs_dir = tmp_path / "labs"
    images_dir = tmp_path / "images"
    tmp_dir = tmp_path / "tmp"
    templates_dir = tmp_path / "templates"
    labs_dir.mkdir()
    images_dir.mkdir()
    tmp_dir.mkdir()
    templates_dir.mkdir()
    settings = SimpleNamespace(
        LABS_DIR=labs_dir,
        IMAGES_DIR=images_dir,
        TMP_DIR=tmp_dir,
        TEMPLATES_DIR=templates_dir,
        QEMU_BINARY="qemu-system-x86_64",
        QEMU_IMG_BINARY="qemu-img",
        DOCKER_HOST="unix:///var/run/docker.sock",
        GUACAMOLE_DATABASE_URL="",
        GUACAMOLE_DATA_SOURCE="postgresql",
        GUACAMOLE_INTERNAL_URL="http://127.0.0.1:8081/html5/",
        GUACAMOLE_JSON_SECRET_KEY="4c0b569e4c96df157eee1b65dd0e4d41",
        GUACAMOLE_PUBLIC_PATH="/html5/",
        GUACAMOLE_TARGET_HOST="host.docker.internal",
        GUACAMOLE_JSON_EXPIRE_SECONDS=300,
        GUACAMOLE_TERMINAL_FONT_NAME="Roboto Mono",
        GUACAMOLE_TERMINAL_FONT_SIZE=10,
        CONSOLE_PORT_RANGE_TELNET="15000-20000",
        CONSOLE_PORT_RANGE_VNC="25000-30000",
        CONSOLE_PORT_RANGE_RDP="35000-40000",
        CONSOLE_PORT_RANGE_SSH="20001-24999",
        CONSOLE_PORT_RANGE_HTTP="30001-34999",
        PORT_FORWARD_RANGE="40001-45000",
    )
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    return settings


def test_qemu_rdp_defaults_to_3389_via_oob_mgmt(patched_settings):
    svc = NodeRuntimeService()
    node = {
        "id": 1,
        "type": "qemu",
        "name": "Win11",
        "console": "rdp",
        "ethernet": 1,
        "extras": {"mgmt_access": "true", "mgmt_nic_position": "last"},
    }
    rules = svc._resolve_effective_port_forwards(node)
    primary = [r for r in rules if r.get("console_role") == "primary"]
    assert len(primary) == 1
    assert primary[0]["protocol"] == "tcp"
    assert primary[0]["target_port"] == 3389


def test_qemu_slirp_hostfwd_only_on_explicit_uplink(patched_settings):
    svc = NodeRuntimeService()
    node = {
        "id": 1,
        "type": "qemu",
        "ethernet": 1,
        "interfaces": [{"index": 0, "name": "eth0", "extras": {"uplink": False}}],
        "extras": {
            "port_forwards": [
                {
                    "id": "r1",
                    "protocol": "udp",
                    "host_port": 40100,
                    "target_port": 500,
                    "interface_index": 0,
                }
            ]
        },
    }
    with pytest.raises(NodeRuntimeError, match="target_ip|uplink|management"):
        svc._plan_qemu_port_forwards(lab_id="lab-1", node=node, attachments=[], mgmt_info=None)


def test_qemu_uplink_slirp_hostfwd_and_multi_rule(monkeypatch, patched_settings):
    svc = NodeRuntimeService()
    monkeypatch.setattr(svc, "_port_available", lambda *a, **kw: True)
    node = {
        "id": 1,
        "type": "qemu",
        "console": "rdp",
        "ethernet": 1,
        "interfaces": [{"index": 0, "name": "eth0", "extras": {"uplink": True}}],
        "extras": {
            "port_forwards": [
                {
                    "id": "udp-500",
                    "protocol": "udp",
                    "host_port": 40123,
                    "target_port": 500,
                    "interface_index": 0,
                }
            ]
        },
    }
    rules = svc._resolve_effective_port_forwards(node)
    planned = svc._plan_qemu_port_forwards(
        lab_id="lab-1",
        node=node,
        attachments=[],
        mgmt_info=None,
        effective_rules=rules,
    )
    assert len(planned) == 2
    assert all(item["mode"] == "slirp" for item in planned)
    by_target = {item["target_port"]: item for item in planned}
    assert by_target[3389]["console_role"] == "primary"
    assert 35000 <= by_target[3389]["host_port"] <= 40000
    assert by_target[500]["protocol"] == "udp"
    assert by_target[500]["host_port"] == 40123


def test_qemu_pure_l2_bridge_without_subnet_rejected(monkeypatch, patched_settings):
    svc = NodeRuntimeService()
    monkeypatch.setattr(svc, "_port_available", lambda *a, **kw: True)
    monkeypatch.setattr(host_net, "list_ipv4_addrs", lambda: [])
    node = {
        "id": 1,
        "type": "qemu",
        "console": "ssh",
        "ethernet": 1,
        "interfaces": [{"index": 0, "name": "eth0", "extras": {"uplink": False}}],
        "extras": {
            "port_forwards": [
                {
                    "id": "ssh",
                    "protocol": "tcp",
                    "host_port": 0,
                    "target_port": 22,
                    "interface_index": 0,
                    "target_ip": "10.99.0.10",
                    "console_role": "primary",
                }
            ]
        },
    }
    attachments = [{"interface_index": 0, "network_id": 1, "bridge_name": "nove1234n1"}]
    with pytest.raises(NodeRuntimeError, match="subnet|uplink|management"):
        svc._plan_qemu_port_forwards(
            lab_id="lab-1",
            node=node,
            attachments=attachments,
            mgmt_info=None,
            effective_rules=svc._resolve_effective_port_forwards(node),
        )


def test_qemu_vnc_qmp_set_password_failure_rolls_back_process(monkeypatch, tmp_path, patched_settings):
    killed = []
    monkeypatch.setattr("app.services.node_runtime_service.os.killpg", lambda pid, sig: killed.append((pid, sig)))
    svc = NodeRuntimeService()
    monkeypatch.setattr(svc, "_qmp_command", lambda *a, **kw: (_ for _ in ()).throw(OSError("qmp down")))
    with pytest.raises(NodeRuntimeError, match="VNC password"):
        svc._apply_qemu_vnc_password(
            qmp_path=str(tmp_path / "qmp.sock"), password="secret", retries=2, delay_s=0.0
        )


def test_qemu_start_vnc_password_version_and_rollback(monkeypatch, patched_settings):
    image_dir = patched_settings.IMAGES_DIR / "qemu" / "router-img"
    image_dir.mkdir(parents=True, exist_ok=True)
    (image_dir / "hda.qcow2").write_text("base")

    monkeypatch.setattr(host_net, "sandbox_mode", lambda: False)
    monkeypatch.setattr(host_net, "bridge_exists", lambda _b: True)
    monkeypatch.setattr(host_net, "tap_name", lambda _l, n, i: f"nve1234d{n}i{i}")
    monkeypatch.setattr(host_net, "tap_exists", lambda _t: False)
    taps = []
    deleted_taps = []
    monkeypatch.setattr(host_net, "tap_add", lambda t: taps.append(t))
    monkeypatch.setattr(host_net, "link_set_nomaster", lambda _t: None)
    monkeypatch.setattr(host_net, "try_link_del", lambda t: deleted_taps.append(t))
    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", staticmethod(lambda b: b))
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr("app.services.node_runtime_service.time.sleep", lambda *_a, **_kw: None)

    cmds = []

    def fake_popen(cmd, **_kw):
        cmds.append(list(cmd))
        return SimpleNamespace(pid=7777, poll=lambda: None)

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.Popen", fake_popen)
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda pid: SimpleNamespace(create_time=lambda: 123.0, wait=lambda timeout=5: None),
    )
    killed = []
    monkeypatch.setattr("app.services.node_runtime_service.os.killpg", lambda pid, sig: killed.append((pid, sig)))
    unregistered = []
    monkeypatch.setattr("app.services.node_runtime_service.runtime_pids.register", lambda *a: None)
    monkeypatch.setattr("app.services.node_runtime_service.runtime_pids.unregister", lambda pid: unregistered.append(pid))

    svc = NodeRuntimeService()
    monkeypatch.setattr("app.services.node_runtime_service.qemu_versions._cached_binary_version", lambda _b: "4.1.0")
    monkeypatch.setattr(svc, "_qmp_command", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("no qmp")))

    lab = {
        "id": "lab-vnc-pw",
        "nodes": {
            "1": {
                "id": 1,
                "name": "R1",
                "type": "qemu",
                "image": "router-img",
                "console": "vnc",
                "ethernet": 1,
                "extras": {"vnc_password": "top-secret-vnc-password"},
            }
        },
        "networks": {},
        "links": [],
    }

    with pytest.raises(NodeRuntimeError, match="VNC password"):
        svc.start_node(lab, 1)

    assert cmds
    vnc_arg = cmds[0][cmds[0].index("-vnc") + 1]
    assert vnc_arg.endswith(",password")
    assert "top-secret-vnc-password" not in " ".join(cmds[0])
    assert killed and killed[0][0] == 7777
    assert unregistered == [7777]
    assert deleted_taps == taps


def test_port_available_checks_udp_dgram_separately():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", 0))
    port = sock.getsockname()[1]
    try:
        assert NodeRuntimeService._port_available(port, protocol="udp", host="0.0.0.0") is False
    finally:
        sock.close()


def test_allocate_forward_port_tracks_tcp_and_udp_independently(monkeypatch, patched_settings):
    svc = NodeRuntimeService()
    monkeypatch.setattr(svc, "_port_available", lambda *a, **kw: True)
    with svc._reserve_console_ports():
        tcp_port = svc._allocate_forward_port("tcp")
        udp_port = svc._allocate_forward_port("udp")
        assert tcp_port == 40001
        assert udp_port == 40001
        tcp_port_2 = svc._allocate_forward_port("tcp")
        assert tcp_port_2 == 40002

    ssh_port = svc._allocate_forward_port("tcp", console_mode="ssh")
    http_port = svc._allocate_forward_port("tcp", console_mode="http")
    https_port = svc._allocate_forward_port("tcp", console_mode="https")
    assert 20001 <= ssh_port <= 24999
    assert 30001 <= http_port <= 34999
    assert 30001 <= https_port <= 34999


def test_allocate_forward_port_rejects_conflicting_explicit_host_port(monkeypatch, patched_settings):
    svc = NodeRuntimeService()
    monkeypatch.setattr(svc, "_port_available", lambda *a, **kw: True)
    with svc._lock:
        svc._registry[svc._key("lab-other", 1)] = {
            "lab_id": "lab-other",
            "node_id": 1,
            "kind": "docker",
            "console_port": 15000,
            "port_forwards": [{"protocol": "tcp", "host_port": 40150, "target_port": 80}],
        }
    with pytest.raises(NodeRuntimeError, match="40150"):
        svc._allocate_forward_port("tcp", requested_port=40150)


def test_docker_port_forwards_omit_dash_p_and_use_setns_proxies(monkeypatch, patched_settings, tmp_path):
    instance_dir = tmp_path / "inst"
    instance_dir.mkdir()
    (instance_dir / "instance_id").write_text("inst-pf")
    monkeypatch.setenv("NOVA_VE_INSTANCE_DIR", str(instance_dir))
    monkeypatch.setenv("NOVA_VE_PIDS_JSON", str(tmp_path / "pids.json"))

    monkeypatch.setattr(host_net, "sandbox_mode", lambda: False)
    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", staticmethod(lambda _b: "docker"))
    monkeypatch.setattr(NodeRuntimeService, "_docker_container_running_by_name", lambda self, _b, _n: None)
    monkeypatch.setattr(NodeRuntimeService, "_docker_container_pid", lambda self, _b, _n: 9010)
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda _pid: SimpleNamespace(create_time=lambda: 500.0, is_running=lambda: True, status=lambda: "sleeping"),
    )
    recorded_cmds = []
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        lambda cmd, **_kw: recorded_cmds.append(list(cmd)) or SimpleNamespace(returncode=0, stdout="cid-pf\n", stderr=""),
    )
    proxy_calls = []

    def fake_proxy_start(**kwargs):
        proxy_calls.append(dict(kwargs))
        return 6100 + len(proxy_calls)

    monkeypatch.setattr(host_net, "console_proxy_start", fake_proxy_start)
    monkeypatch.setattr(NodeRuntimeService, "_port_available", staticmethod(lambda *a, **kw: True))

    lab = {
        "id": "lab-doc-pf",
        "nodes": {
            "1": {
                "id": 1,
                "name": "ssh-box",
                "type": "docker",
                "image": "alpine:latest",
                "console": "ssh",
                "ethernet": 0,
                "extras": {
                    "port_forwards": [
                        {"id": "web", "protocol": "udp", "host_port": 40200, "target_port": 514},
                    ]
                },
            }
        },
        "networks": {},
        "links": [],
    }
    svc = NodeRuntimeService()
    rt = svc.start_node(lab, 1)

    run_cmd = next(c for c in recorded_cmds if "run" in c)
    assert "--network" in run_cmd and run_cmd[run_cmd.index("--network") + 1] == "none"
    assert "-p" not in run_cmd
    assert len(proxy_calls) == 2
    assert rt["console"] == "ssh"
    assert 20001 <= rt["console_port"] <= 24999
    assert sorted(rt["forward_proxy_pids"]) == [6101, 6102]
    assert any(call["protocol"] == "udp" and call["listen_port"] == 40200 and call["target_port"] == 514 for call in proxy_calls)


def test_discard_inactive_runtime_stops_forward_proxy_pids_and_clears_db(monkeypatch, patched_settings):
    stopped = []
    cleared = []
    monkeypatch.setattr(host_net, "console_proxy_stop", lambda pid: stopped.append(pid))
    monkeypatch.setattr(
        NodeRuntimeService,
        "_clear_guacamole_connection_passwords",
        lambda self, lab_id, node_id: cleared.append((lab_id, node_id)),
    )
    monkeypatch.setattr(patched_settings, "GUACAMOLE_DATABASE_URL", "postgresql://guac:pw@127.0.0.1:5432/guacdb", raising=False)

    runtime = {
        "lab_id": "lab-dead",
        "node_id": 3,
        "kind": "qemu",
        "pid": 4444,
        "forward_proxy_pids": [7001, 7002],
        "console_proxy_pid": 7000,
    }
    key = NodeRuntimeService._key("lab-dead", 3)
    with NodeRuntimeService._lock:
        NodeRuntimeService._registry[key] = runtime

    NodeRuntimeService._discard_inactive_runtime(runtime, patched_settings)
    assert sorted(stopped) == [7000, 7001, 7002]
    assert cleared == [("lab-dead", 3)]


def test_console_credentials_explicit_and_fallbacks_in_task7(monkeypatch, patched_settings):
    svc = NodeRuntimeService()
    monkeypatch.setattr(svc, "platform_rdp_password", lambda _data, _nid: "desktop-secret")

    lab_data = {
        "id": "lab-creds",
        "nodes": {
            "1": {
                "id": 1,
                "type": "docker",
                "template": "desktop",
                "image": "nova-ve/desktop:latest",
                "extras": {"rdp_username": "alice", "rdp_password": "pw1", "rdp_domain": "CORP"},
            },
            "2": {
                "id": 2,
                "type": "docker",
                "template": "desktop",
                "image": "nova-ve/desktop:latest",
                "extras": {},
            },
            "3": {
                "id": 3,
                "type": "docker",
                "template": "mgmt-server",
                "image": "nova-ve/mgmt-server:latest",
                "extras": {"environment": [{"key": "NOVA_VE_MGMT_PASSWORD", "value": "env-secret"}]},
            },
            "4": {
                "id": 4,
                "type": "docker",
                "template": "mgmt-server",
                "image": "nova-ve/mgmt-server:latest",
                "extras": {},
            },
        },
    }

    assert svc.console_credentials(lab_data, 1, "rdp") == {"username": "alice", "password": "pw1", "domain": "CORP"}
    assert svc.console_credentials(lab_data, 2, "rdp") == {"username": "lab", "password": "desktop-secret"}
    assert svc.console_credentials(lab_data, 3, "ssh") == {"username": "root", "password": "env-secret"}
    monkeypatch.delenv("NOVA_VE_MGMT_PASSWORD", raising=False)
    assert svc.console_credentials(lab_data, 4, "ssh") == {"username": "root", "password": "nova"}


def test_qemu_oob_rdp_starts_path_b_proxy_and_heals(monkeypatch, patched_settings, tmp_path):
    image_dir = patched_settings.IMAGES_DIR / "qemu" / "win-img"
    image_dir.mkdir(parents=True, exist_ok=True)
    (image_dir / "hda.qcow2").write_text("base")
    instance_dir = tmp_path / "inst"
    instance_dir.mkdir()
    (instance_dir / "instance_id").write_text("inst-qpf")
    monkeypatch.setenv("NOVA_VE_INSTANCE_DIR", str(instance_dir))
    monkeypatch.setenv("NOVA_VE_PIDS_JSON", str(tmp_path / "pids.json"))

    monkeypatch.setattr(host_net, "sandbox_mode", lambda: False)
    monkeypatch.setattr(host_net, "bridge_exists", lambda _b: False)
    monkeypatch.setattr(host_net, "bridge_add", lambda _b: None)
    monkeypatch.setattr(host_net, "bridge_guard_apply", lambda _b: None)
    monkeypatch.setattr(host_net, "link_up", lambda _i: None)
    monkeypatch.setattr(host_net, "bridge_addr_add", lambda _b, _c: None)
    monkeypatch.setattr(host_net, "list_ipv4_addrs", lambda: [])
    monkeypatch.setattr(host_net, "tap_exists", lambda _t: False)
    monkeypatch.setattr(host_net, "tap_add", lambda _t: None)
    monkeypatch.setattr(host_net, "link_master_any", lambda _t, _b, driver=None: None)
    monkeypatch.setattr(host_net, "try_link_del", lambda _t: None)
    monkeypatch.setattr(host_net, "sweep_node_host_ifaces", lambda *_a: [])
    monkeypatch.setattr(host_net, "dnsmasq_start_isolated", lambda *_a, **_kw: 111)
    monkeypatch.setattr(host_net, "dnsmasq_stop", lambda *_a: None)
    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", staticmethod(lambda b: b))
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr("app.services.node_runtime_service.time.sleep", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.Popen",
        lambda cmd, **_kw: SimpleNamespace(pid=8888, poll=lambda: None),
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda pid: SimpleNamespace(
            create_time=lambda: 99.0,
            is_running=lambda: True,
            status=lambda: "sleeping",
            wait=lambda timeout=5: None,
        ),
    )
    monkeypatch.setattr("app.services.node_runtime_service.os.killpg", lambda *_a: None)
    monkeypatch.setattr(NodeRuntimeService, "_port_available", staticmethod(lambda *a, **kw: True))

    proxy_starts = []
    proxy_stops = []
    monkeypatch.setattr(
        host_net,
        "console_proxy_start",
        lambda **kw: proxy_starts.append(dict(kw)) or (5000 + len(proxy_starts)),
    )
    monkeypatch.setattr(host_net, "console_proxy_stop", lambda pid: proxy_stops.append(pid))

    lab = {
        "id": "lab-q-rdp",
        "nodes": {
            "1": {
                "id": 1,
                "name": "Win11",
                "type": "qemu",
                "image": "win-img",
                "console": "rdp",
                "ethernet": 1,
                "extras": {"mgmt_access": "true", "mgmt_nic_position": "last"},
            }
        },
        "networks": {},
        "links": [],
    }
    svc = NodeRuntimeService()
    rt = svc.start_node(lab, 1)

    assert rt["console"] == "rdp"
    assert 35000 <= rt["console_port"] <= 40000
    assert rt["forward_proxy_pids"] == [5001]
    assert len(proxy_starts) == 1
    assert proxy_starts[0]["node_pid"] == 0
    assert proxy_starts[0]["watch_pid"] == 8888
    assert proxy_starts[0]["bind_bridge"] == rt["mgmt"]["bridge_name"]
    assert proxy_starts[0]["target_ip"] == rt["mgmt"]["ip"]
    assert proxy_starts[0]["target_port"] == 3389

    # Simulate proxy death and verify _ensure_console_proxy via console_info respawns QEMU Path B proxy
    real_Path = Path
    monkeypatch.setattr(
        "app.services.node_runtime_service.Path",
        lambda arg: SimpleNamespace(is_dir=lambda: True) if str(arg) == "/proc/8888" else real_Path(arg),
    )
    monkeypatch.setattr(host_net, "console_proxy_alive", lambda _pid: False)
    info = svc.console_info(lab, 1)
    assert info["port"] == rt["console_port"]
    assert len(proxy_starts) == 2
    assert proxy_starts[1]["watch_pid"] == 8888
    assert proxy_stops == [5001]

    svc.stop_node(lab, 1)
    assert 5002 in proxy_stops


def test_qemu_telnet_and_vnc_port_forward_override_omits_native_listeners(monkeypatch, patched_settings):
    svc = NodeRuntimeService()
    monkeypatch.setattr(svc, "_port_available", lambda *a, **kw: True)
    node = {
        "id": 1,
        "type": "qemu",
        "name": "R1",
        "console": "telnet",
        "second_console": "vnc",
        "ethernet": 1,
        "interfaces": [{"index": 0, "name": "eth0", "extras": {"uplink": True}}],
        "extras": {
            "port_forwards": [
                {"id": "p", "protocol": "tcp", "host_port": 0, "target_port": 2323, "console_role": "primary"},
                {"id": "s", "protocol": "tcp", "host_port": 0, "target_port": 5901, "console_role": "second"},
            ]
        },
    }
    rules = svc._resolve_effective_port_forwards(node)
    planned = svc._plan_qemu_port_forwards(
        lab_id="lab-1", node=node, attachments=[], mgmt_info=None, effective_rules=rules
    )
    cmd = svc._build_qemu_base_cmd(
        node=node,
        extras=node["extras"],
        lab_id="lab-1",
        qemu_binary="qemu-system-x86_64",
        console_port=planned[0]["host_port"],
        overlay_path="/tmp/overlay.qcow2",
        qmp_path="/tmp/qmp.sock",
        tap_names={},
        attachment_by_index={},
        second_console_mode="vnc",
        second_console_port=planned[1]["host_port"],
        port_forwards=planned,
    )
    assert "-serial" not in cmd
    assert "-vnc" not in cmd
    netdev_arg = cmd[cmd.index("-netdev") + 1]
    assert f"hostfwd=tcp:0.0.0.0:{planned[0]['host_port']}-:2323" in netdev_arg
    assert f"hostfwd=tcp:0.0.0.0:{planned[1]['host_port']}-:5901" in netdev_arg


def test_console_credentials_telnet_regex_and_explicit_rdp_username_skips_desktop_fallback(monkeypatch, patched_settings):
    svc = NodeRuntimeService()
    monkeypatch.setattr(svc, "platform_rdp_password", lambda *_a: (_ for _ in ()).throw(AssertionError("unexpected")))
    lab_data = {
        "id": "lab-1",
        "nodes": {
            "1": {
                "id": 1,
                "type": "docker",
                "template": "desktop",
                "image": "nova-ve/desktop:latest",
                "extras": {"rdp_username": "custom-only"},
            },
            "2": {
                "id": 2,
                "type": "qemu",
                "extras": {
                    "telnet_username": "admin",
                    "telnet_password": "secret",
                    "telnet_username_regex": "Username:",
                    "telnet_password_regex": "Password:",
                },
            },
        },
    }
    assert svc.console_credentials(lab_data, 1, "rdp") == {"username": "custom-only"}
    assert svc.console_credentials(lab_data, 2, "telnet") == {
        "username": "admin",
        "password": "secret",
        "username-regex": "Username:",
        "password-regex": "Password:",
    }


def test_qemu_vnc_qmp_set_password_retries_on_timeout_then_succeeds(monkeypatch, tmp_path, patched_settings):
    from app.services.node_runtime_service import NodeRuntimeQMPTimeout

    svc = NodeRuntimeService()
    attempts = [0]

    def flaky_qmp(sock, cmd, args=None):
        attempts[0] += 1
        if attempts[0] <= 3:
            raise NodeRuntimeQMPTimeout("qmp socket not ready")
        return {"return": {}}

    monkeypatch.setattr(svc, "_qmp_command", flaky_qmp)
    svc._apply_qemu_vnc_password(
        qmp_path=str(tmp_path / "qmp.sock"),
        password="secret",
        retries=5,
        delay_s=0.0,
    )
    assert attempts[0] == 4

    attempts[0] = 0
    monkeypatch.setattr(
        svc,
        "_qmp_command",
        lambda *_a, **_kw: attempts.__setitem__(0, attempts[0] + 1) or (_ for _ in ()).throw(NodeRuntimeQMPTimeout("still down")),
    )
    with pytest.raises(NodeRuntimeError, match="VNC password"):
        svc._apply_qemu_vnc_password(
            qmp_path=str(tmp_path / "qmp.sock"),
            password="secret",
            retries=3,
            delay_s=0.0,
        )
    assert attempts[0] == 3


def test_qemu_vnc_password_on_for_modern_and_unknown_versions(monkeypatch, patched_settings):
    svc = NodeRuntimeService()
    for fake_ver in ("8.2.0", "unknown"):
        monkeypatch.setattr("app.services.node_runtime_service.qemu_versions._cached_binary_version", lambda _b, v=fake_ver: v)
        cmd = svc._build_qemu_base_cmd(
            node={"id": 1, "type": "qemu", "name": "R1", "console": "vnc", "ethernet": 0},
            extras={"vnc_password": "secret"},
            lab_id="lab-vnc",
            qemu_binary="qemu-system-x86_64",
            console_port=25000,
            overlay_path="/tmp/o.qcow2",
            qmp_path="/tmp/qmp.sock",
            tap_names={},
            attachment_by_index={},
            vnc_password_enabled=True,
            qemu_version="",
        )
        vnc_arg = cmd[cmd.index("-vnc") + 1]
        assert vnc_arg == "0.0.0.0:19100,password=on"
        assert "secret" not in " ".join(cmd)


def test_stop_docker_runtime_stops_proxies_even_when_container_absent(monkeypatch, patched_settings):
    stopped = []
    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", staticmethod(lambda _b: "docker"))
    monkeypatch.setattr(host_net, "console_proxy_stop", lambda pid: stopped.append(pid))
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        lambda *_a, **_kw: SimpleNamespace(returncode=1, stdout="", stderr="Error: No such container: nova-ve-lab-1"),
    )
    svc = NodeRuntimeService()
    svc._stop_docker_runtime(
        {
            "lab_id": "lab-1",
            "node_id": 1,
            "kind": "docker",
            "container_name": "nova-ve-lab-1",
            "console_proxy_pid": 9101,
            "forward_proxy_pids": [9102, 9103],
        },
        confirm_stopped=True,
    )
    assert sorted(stopped) == [9101, 9102, 9103]


def test_two_pass_port_allocation_reserves_explicit_before_auto(monkeypatch, patched_settings):
    svc = NodeRuntimeService()
    monkeypatch.setattr(svc, "_port_available", lambda *a, **kw: True)
    node = {
        "id": 1,
        "type": "qemu",
        "ethernet": 1,
        "interfaces": [{"index": 0, "name": "eth0", "extras": {"uplink": True}}],
        "extras": {
            "port_forwards": [
                {"id": "auto", "protocol": "tcp", "host_port": 0, "target_port": 8080},
                {"id": "fixed", "protocol": "tcp", "host_port": 40001, "target_port": 8443},
            ]
        },
    }
    with svc._reserve_console_ports():
        planned = svc._plan_qemu_port_forwards(
            lab_id="lab-1", node=node, attachments=[], mgmt_info=None, allocate_ports=True
        )
    by_id = {item["id"]: item["host_port"] for item in planned}
    assert by_id == {"auto": 40002, "fixed": 40001}

    docker_rules = svc._resolve_effective_port_forwards(
        {
            "id": 2,
            "type": "docker",
            "console": "telnet",
            "extras": {
                "port_forwards": [
                    {"id": "auto", "protocol": "tcp", "host_port": 0, "target_port": 8080},
                    {"id": "fixed", "protocol": "tcp", "host_port": 40001, "target_port": 8443},
                ]
            },
        }
    )
    with svc._reserve_console_ports():
        d_planned = svc._plan_docker_port_forwards({"id": 2, "type": "docker"}, docker_rules)
    d_by_id = {item["id"]: item["host_port"] for item in d_planned}
    assert d_by_id == {"auto": 40002, "fixed": 40001}


def test_qemu_command_preview_uses_non_privileged_placeholder_for_auto_slirp(monkeypatch, patched_settings):
    svc = NodeRuntimeService()
    lab_data = {
        "id": "lab-preview",
        "nodes": {
            "1": {
                "id": 1,
                "name": "Win11",
                "type": "qemu",
                "console": "ssh",
                "ethernet": 1,
                "interfaces": [{"index": 0, "name": "eth0", "extras": {"uplink": True}}],
                "extras": {
                    "port_forwards": [
                        {"id": "generic", "protocol": "tcp", "host_port": 0, "target_port": 80},
                    ]
                },
            }
        },
        "networks": {},
        "links": [],
    }
    preview = svc.qemu_command_preview(lab_data, 1)
    tokens = [t["token"] for t in preview["tokens"]]
    netdev = next(tok for tok in tokens if tok.startswith("user,id=net0"))
    assert "hostfwd=tcp:0.0.0.0:20001-:22" in netdev
    assert "hostfwd=tcp:0.0.0.0:40001-:80" in netdev


def test_qemu_rollback_escalates_to_sigkill_when_sigterm_times_out(monkeypatch, patched_settings):
    import psutil as real_psutil

    signals = []
    waits = []
    monkeypatch.setattr("app.services.node_runtime_service.os.killpg", lambda pid, sig: signals.append((pid, sig)))

    def fake_wait(timeout=5):
        waits.append(timeout)
        if len(waits) == 1:
            raise real_psutil.TimeoutExpired(timeout)
        return 0

    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda pid: SimpleNamespace(wait=fake_wait),
    )
    NodeRuntimeService._terminate_qemu_process_on_rollback(SimpleNamespace(pid=9999))
    import signal as real_signal

    assert signals == [(9999, real_signal.SIGTERM), (9999, real_signal.SIGKILL)]
    assert waits == [3, 2]


def test_validate_target_ip_checks_all_bridge_ips_before_subnets():
    import ipaddress

    subnets = [
        (ipaddress.IPv4Network("10.10.0.0/24"), ipaddress.IPv4Address("10.10.0.1")),
        (ipaddress.IPv4Network("10.10.0.0/16"), ipaddress.IPv4Address("10.10.1.1")),
    ]
    with pytest.raises(NodeRuntimeError, match="bridge gateway IP"):
        NodeRuntimeService._validate_target_ip_in_bridge_subnets(
            "10.10.1.1", subnets, bridge_name="nove1234n1"
        )


def test_rejects_orphaned_second_console_role_port_forward(patched_settings):
    from pydantic import ValidationError

    from app.schemas.node import NodeCreate

    svc = NodeRuntimeService()
    with pytest.raises(NodeRuntimeError, match="second_console"):
        svc._resolve_effective_port_forwards(
            {
                "id": 1,
                "type": "qemu",
                "console": "telnet",
                "second_console": None,
                "ethernet": 1,
                "extras": {
                    "port_forwards": [
                        {"id": "s", "protocol": "tcp", "host_port": 0, "target_port": 5901, "console_role": "second"},
                    ]
                },
            }
        )

    with pytest.raises(ValidationError, match="second_console"):
        NodeCreate(
            name="R1",
            type="qemu",
            template="vyos",
            image="vyos-img",
            console="telnet",
            second_console=None,
            extras={
                "port_forwards": [
                    {"id": "s", "protocol": "tcp", "host_port": 0, "target_port": 5901, "console_role": "second"},
                ]
            },
        )


def test_enrich_node_exposes_sanitized_runtime_summary_without_secrets(monkeypatch, patched_settings):
    svc = NodeRuntimeService()
    monkeypatch.setattr(
        svc,
        "_runtime_record",
        lambda _lab_id, _nid: {
            "lab_id": "lab-1",
            "node_id": 1,
            "kind": "qemu",
            "pid": 4242,
            "ip_addresses": ["172.16.10.5"],
            "qmp_socket": "/var/lib/nova-ve/tmp/lab-1/1/qmp.sock",
            "vnc_password": "secret-vnc-password",
            "mgmt": {
                "iface": "net1",
                "bridge_name": "nove1234mg",
                "ip": "172.16.10.5",
                "container_ip": "172.16.10.5/24",
                "tap_name": "nve1234d1mt",
                "mac": "52:54:00:aa:bb:cc",
            },
            "port_forwards": [
                {
                    "id": "console-primary",
                    "protocol": "tcp",
                    "host_port": 35001,
                    "target_port": 3389,
                    "target_ip": "172.16.10.5",
                    "interface_index": 1,
                    "console_role": "primary",
                    "mode": "proxy",
                    "proxy_pid": 9001,
                    "bind_bridge": "nove1234mg",
                }
            ],
        },
    )
    enriched = svc.enrich_node("lab-1", 1, {"id": 1, "name": "Win11", "type": "qemu"})
    assert enriched["runtime"] == {
        "pid": 4242,
        "ip_addresses": ["172.16.10.5"],
        "mgmt": {
            "iface": "net1",
            "bridge_name": "nove1234mg",
            "ip": "172.16.10.5",
            "container_ip": "172.16.10.5/24",
        },
        "port_forwards": [
            {
                "id": "console-primary",
                "protocol": "tcp",
                "host_port": 35001,
                "target_port": 3389,
                "target_ip": "172.16.10.5",
                "interface_index": 1,
                "console_role": "primary",
                "mode": "proxy",
            }
        ],
    }
    serialized = json.dumps(enriched)
    assert "secret-vnc-password" not in serialized
    assert "qmp.sock" not in serialized
    assert "proxy_pid" not in serialized
    assert "bind_bridge" not in serialized


def test_qemu_oob_netns_port_forwards_planning_and_proxy_respawn_and_cleanup(
    monkeypatch, patched_settings, tmp_path
):
    svc = NodeRuntimeService()
    monkeypatch.setattr(svc, "_port_available", lambda *a, **kw: True)
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "inst-oobpf")

    static_node = {
        "id": 1,
        "type": "qemu",
        "console": "https",
        "ethernet": 2,
        "extras": {
            "mgmt_access": "true",
            "mgmt_nic_position": "first",
            "mgmt_mode": "static",
            "mgmt_static_cidr": "192.168.1.99/24",
        },
    }
    static_mgmt = {
        "mode": "static",
        "netns": "nve-abcd-d1-oob",
        "bridge_name": "noveabcdm1",
        "host_cidr": "192.168.1.1/24",
        "ip": "192.168.1.99",
        "cidr": "192.168.1.99/24",
    }
    planned_static = svc._plan_qemu_port_forwards(
        lab_id="lab-pf",
        node=static_node,
        attachments=[],
        mgmt_info=static_mgmt,
        effective_rules=svc._resolve_effective_port_forwards(static_node),
    )
    assert len(planned_static) == 1
    assert planned_static[0]["mode"] == "oob_netns"
    assert planned_static[0]["oob_netns"] == "nve-abcd-d1-oob"
    assert planned_static[0]["target_ip"] == "192.168.1.99"
    assert planned_static[0]["bind_bridge"] is None

    bad_host_override = {
        **static_node,
        "extras": {
            **static_node["extras"],
            "port_forwards": [
                {"id": "https", "protocol": "tcp", "host_port": 0, "target_port": 443, "target_ip": "192.168.1.1"}
            ],
        },
    }
    with pytest.raises(NodeRuntimeError, match="mgmt_host_ip|host"):
        svc._plan_qemu_port_forwards(
            lab_id="lab-pf",
            node=bad_host_override,
            attachments=[],
            mgmt_info=static_mgmt,
        )

    bad_subnet_override = {
        **static_node,
        "extras": {
            **static_node["extras"],
            "port_forwards": [
                {"id": "https", "protocol": "tcp", "host_port": 0, "target_port": 443, "target_ip": "10.0.0.5"}
            ],
        },
    }
    with pytest.raises(NodeRuntimeError, match="subnet"):
        svc._plan_qemu_port_forwards(
            lab_id="lab-pf",
            node=bad_subnet_override,
            attachments=[],
            mgmt_info=static_mgmt,
        )

    dhcp_node = {
        "id": 2,
        "type": "qemu",
        "console": "https",
        "ethernet": 2,
        "extras": {
            "mgmt_access": "true",
            "mgmt_nic_position": "first",
            "mgmt_mode": "dhcp_server",
            "mgmt_dhcp_target": "gateway",
        },
    }
    dhcp_mgmt = {
        "mode": "dhcp_server",
        "netns": "nve-abcd-d2-oob",
        "bridge_name": "noveabcdm2",
        "target_override": None,
    }
    planned_dhcp = svc._plan_qemu_port_forwards(
        lab_id="lab-pf",
        node=dhcp_node,
        attachments=[],
        mgmt_info=dhcp_mgmt,
        effective_rules=svc._resolve_effective_port_forwards(dhcp_node),
    )
    assert planned_dhcp[0]["mode"] == "oob_netns"
    assert planned_dhcp[0]["oob_netns"] == "nve-abcd-d2-oob"
    assert planned_dhcp[0]["oob_dhcp_lease"] is True
    assert planned_dhcp[0]["target_ip"] == ""

    # _ensure_console_proxy respawns dead mode="oob_netns" proxy even when target_ip == ""
    real_Path = Path
    monkeypatch.setattr(
        "app.services.node_runtime_service.Path",
        lambda arg: SimpleNamespace(is_dir=lambda: True) if str(arg) == "/proc/4242" else real_Path(arg),
    )
    monkeypatch.setattr(host_net, "console_proxy_alive", lambda _pid: False)
    stopped = []
    respawned = []
    monkeypatch.setattr(host_net, "console_proxy_stop", lambda pid: stopped.append(pid))
    monkeypatch.setattr(
        host_net,
        "console_proxy_start",
        lambda **kw: respawned.append(dict(kw)) or 8881,
    )
    runtime = {
        "lab_id": "lab-pf",
        "node_id": 2,
        "kind": "qemu",
        "pid": 4242,
        "console": "https",
        "console_port": 30001,
        "console_proxy_pid": 7771,
        "mgmt": {
            "mode": "dhcp_server",
            "iface": "net0",
            "bridge_name": "noveabcdm2",
            "netns": "nve-abcd-d2-oob",
            "host_veth": "nveabcdd2mh",
        },
        "port_forwards": [
            {
                **planned_dhcp[0],
                "proxy_pid": 7771,
            }
        ],
    }
    healed = svc._ensure_console_proxy("lab-pf", 2, runtime, mode="primary")
    assert healed["console_proxy_pid"] == 8881
    assert stopped == [7771]
    assert respawned == [
        {
            "node_pid": 0,
            "listen_port": planned_dhcp[0]["host_port"],
            "target_port": 443,
            "log_id": host_net.console_proxy_log_id("lab-pf", 2, f"pf-{planned_dhcp[0]['id']}"),
            "protocol": "tcp",
            "target_ip": None,
            "bind_bridge": None,
            "watch_pid": 4242,
            "oob_netns": "nve-abcd-d2-oob",
            "lease_mode": True,
        }
    ]

    # _sanitized_runtime_summary overlays live lease file dynamically for dhcp_server
    lease_root = tmp_path / "leases"
    lease_root.mkdir()
    monkeypatch.setenv("NOVA_VE_OOB_LEASE_ROOT", str(lease_root))
    host_net.oob_lease_path("lab-pf", 2).write_text(
        json.dumps(
            {
                "status": "bound",
                "client_ip": "192.168.80.10",
                "prefixlen": 24,
                "router_ip": "192.168.80.1",
                "server_ip": "192.168.80.1",
                "target_ip": "192.168.80.1",
                "error": "",
            }
        )
    )
    summary = svc._sanitized_runtime_summary(healed)
    assert summary["mgmt"]["mode"] == "dhcp_server"
    assert summary["mgmt"]["lease_status"] == "bound"
    assert summary["mgmt"]["host_ip"] == "192.168.80.10"
    assert summary["mgmt"]["ip"] == "192.168.80.1"
    assert summary["port_forwards"][0]["target_ip"] == "192.168.80.1"

    # _discard_inactive_runtime triggers oob_netns_cleanup for oob_netns runtimes
    oob_cleaned = []
    monkeypatch.setattr(host_net, "oob_netns_cleanup", lambda ns, br, hv: oob_cleaned.append((ns, br, hv)))
    key = NodeRuntimeService._key("lab-pf", 2)
    with NodeRuntimeService._lock:
        NodeRuntimeService._registry[key] = healed
    NodeRuntimeService._discard_inactive_runtime(healed, patched_settings)
    assert oob_cleaned == [("nve-abcd-d2-oob", "noveabcdm2", "nveabcdd2mh")]


def test_dhcp_server_explicit_target_gated_until_bound_and_command_preview(
    monkeypatch, patched_settings, tmp_path
):
    lease_root = tmp_path / "leases-override"
    lease_root.mkdir()
    monkeypatch.setenv("NOVA_VE_OOB_LEASE_ROOT", str(lease_root))
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "inst-oobovr")
    svc = NodeRuntimeService()

    runtime_base = {
        "lab_id": "lab-ovr",
        "node_id": 5,
        "kind": "qemu",
        "pid": 5252,
        "console": "https",
        "mgmt": {
            "mode": "dhcp_server",
            "iface": "net0",
            "bridge_name": "nove0005m5",
            "netns": "nve-0005-d5-oob",
            "host_veth": "nve0005d5mh",
            "target_override": "192.168.50.99",
        },
        "port_forwards": [
            {
                "id": "console-primary",
                "protocol": "tcp",
                "host_port": 31443,
                "target_port": 443,
                "target_ip": "192.168.50.99",
                "interface_index": 0,
                "console_role": "primary",
                "mode": "oob_netns",
                "oob_netns": "nve-0005-d5-oob",
                "oob_dhcp_lease": True,
            }
        ],
    }

    # Before lease exists (discovering): explicit target_ip must be hidden/gated
    summary_pending = svc._sanitized_runtime_summary(runtime_base)
    assert summary_pending["mgmt"]["lease_status"] == "discovering"
    assert "ip" not in summary_pending["mgmt"]
    assert summary_pending["port_forwards"][0]["target_ip"] == ""

    # Non-bound lease (expired): target_ip stays hidden
    host_net.oob_lease_path("lab-ovr", 5).write_text(
        json.dumps({"status": "expired", "target_ip": None, "error": "Lease expired"})
    )
    summary_expired = svc._sanitized_runtime_summary(runtime_base)
    assert summary_expired["mgmt"]["lease_status"] == "expired"
    assert summary_expired["port_forwards"][0]["target_ip"] == ""

    # Bound lease: explicit target_override takes effect
    host_net.oob_lease_path("lab-ovr", 5).write_text(
        json.dumps({
            "status": "bound",
            "client_ip": "192.168.50.10",
            "prefixlen": 24,
            "router_ip": "192.168.50.1",
            "server_ip": "192.168.50.1",
            "target_ip": "192.168.50.1",
            "error": "",
        })
    )
    summary_bound = svc._sanitized_runtime_summary(runtime_base)
    assert summary_bound["mgmt"]["ip"] == "192.168.50.99"
    assert summary_bound["port_forwards"][0]["target_ip"] == "192.168.50.99"

    # qemu_command_preview with static and dhcp_server modes uses mgmt TAP and omits -serial/slirp for proxied primary
    for mode_extras in (
        {"mgmt_access": "true", "mgmt_nic_position": "first", "mgmt_mode": "static", "mgmt_static_cidr": "192.168.1.99/24"},
        {"mgmt_access": "true", "mgmt_nic_position": "first", "mgmt_mode": "dhcp_server", "mgmt_dhcp_target": "gateway"},
    ):
        lab_data = {
            "id": "lab-oob-preview",
            "nodes": {
                "1": {
                    "id": 1,
                    "name": "FAD1",
                    "type": "qemu",
                    "console": "https",
                    "ethernet": 2,
                    "interfaces": [{"index": 0, "name": "port1"}, {"index": 1, "name": "port2"}],
                    "extras": mode_extras,
                }
            },
            "networks": {},
            "links": [],
        }
        preview = svc.qemu_command_preview(lab_data, 1)
        tokens = [t["token"] for t in preview["tokens"]]
        assert any(tok.startswith("tap,id=net0,ifname=") and "d1mt" in tok for tok in tokens)
        assert not any(tok.startswith("user,") for tok in tokens)


def test_dhcp_server_bound_lease_preserves_explicit_rule_target_without_lease_target(
    monkeypatch, patched_settings, tmp_path
):
    lease_root = tmp_path / "leases-explicit-rule"
    lease_root.mkdir()
    monkeypatch.setenv("NOVA_VE_OOB_LEASE_ROOT", str(lease_root))
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "inst-oobrule")
    svc = NodeRuntimeService()
    runtime = {
        "lab_id": "lab-rule",
        "node_id": 7,
        "kind": "qemu",
        "pid": 7272,
        "console": "https",
        "mgmt": {
            "mode": "dhcp_server",
            "iface": "net0",
            "bridge_name": "nove0007m7",
            "netns": "nve-0007-d7-oob",
            "host_veth": "nve0007d7mh",
            "target_override": None,
        },
        "port_forwards": [
            {
                "id": "explicit-rule",
                "protocol": "tcp",
                "host_port": 40200,
                "target_port": 8443,
                "target_ip": "192.168.50.99",
                "interface_index": 0,
                "mode": "oob_netns",
                "oob_netns": "nve-0007-d7-oob",
                "oob_dhcp_lease": True,
            },
            {
                "id": "dynamic-rule",
                "protocol": "tcp",
                "host_port": 40201,
                "target_port": 443,
                "target_ip": "",
                "interface_index": 0,
                "console_role": "primary",
                "mode": "oob_netns",
                "oob_netns": "nve-0007-d7-oob",
                "oob_dhcp_lease": True,
            },
        ],
    }

    summary_pending = svc._sanitized_runtime_summary(runtime)
    assert summary_pending["port_forwards"][0]["target_ip"] == ""
    assert summary_pending["port_forwards"][1]["target_ip"] == ""

    host_net.oob_lease_path("lab-rule", 7).write_text(
        json.dumps({
            "status": "bound",
            "client_ip": "192.168.50.10",
            "prefixlen": 24,
            "error": "",
        })
    )
    summary_bound = svc._sanitized_runtime_summary(runtime)
    assert summary_bound["mgmt"]["lease_status"] == "bound"
    assert summary_bound["port_forwards"][0]["target_ip"] == "192.168.50.99"
    assert summary_bound["port_forwards"][1]["target_ip"] == ""
