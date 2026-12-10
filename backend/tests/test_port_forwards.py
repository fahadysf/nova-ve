"""Port forward rules in node extras and their host-side plan."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.schemas.node import NodeCreate, NodeUpdate
from app.services import host_net, node_runtime_service
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService


@pytest.fixture(autouse=True)
def _reset_registry():
    NodeRuntimeService.reset_registry()
    yield
    NodeRuntimeService.reset_registry()


@pytest.fixture()
def runtime_settings(tmp_path):
    labs_dir = tmp_path / "labs"
    labs_dir.mkdir()
    images_dir = tmp_path / "images"
    images_dir.mkdir()
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir()
    return SimpleNamespace(
        LABS_DIR=labs_dir,
        IMAGES_DIR=images_dir,
        TMP_DIR=tmp_dir,
        QEMU_BINARY="qemu-system-x86_64",
        QEMU_IMG_BINARY="qemu-img",
        DOCKER_HOST="unix:///var/run/docker.sock",
        GUACAMOLE_DATABASE_URL="",
        GUACAMOLE_DATA_SOURCE="postgresql",
        SECRET_KEY="unit-test-secret-key",
        GUACAMOLE_INTERNAL_URL="http://127.0.0.1:8081/html5/",
        GUACAMOLE_JSON_SECRET_KEY="4c0b569e4c96df157eee1b65dd0e4d41",
        GUACAMOLE_PUBLIC_PATH="/html5/",
        GUACAMOLE_TARGET_HOST="host.docker.internal",
        GUACAMOLE_JSON_EXPIRE_SECONDS=300,
        GUACAMOLE_TERMINAL_FONT_NAME="Roboto Mono",
        GUACAMOLE_TERMINAL_FONT_SIZE=10,
        CONSOLE_PORT_RANGE_SSH="20001-24999",
        CONSOLE_PORT_RANGE_HTTP="30001-34999",
        PORT_FORWARD_RANGE="40001-45000",
    )


@pytest.fixture()
def patched_settings(monkeypatch, runtime_settings):
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: runtime_settings)
    return runtime_settings


def _create(**fields):
    return NodeCreate(**{"name": "edge", "type": "qemu", "template": "linux", "image": "linux.qcow2", **fields})


def _rule(**fields):
    return {"protocol": "tcp", "host_port": 0, "target_port": 22, **fields}


def _node(**fields):
    return {"id": 7, "type": "qemu", "console": "telnet", "ethernet": 2, "interfaces": [], **fields}


def _plan(service, node, attachments=(), mgmt=None, allocate_ports=False):
    return service._plan_qemu_port_forwards(
        node=node, attachments=list(attachments), mgmt=mgmt, allocate_ports=allocate_ports
    )


def test_create_normalizes_rules_and_spells_the_target_address_compressed():
    request = _create(
        extras={
            "port_forwards": [
                _rule(target_port=443, target_ip=" 192.168.1.5 "),
                _rule(protocol="udp", host_port=5353, target_port=53),
            ]
        },
    )

    assert request.extras["port_forwards"] == [
        {
            "id": "", "protocol": "tcp", "host_port": 0, "target_port": 443,
            "interface_index": None, "target_ip": "192.168.1.5", "console_role": None,
        },
        {
            "id": "", "protocol": "udp", "host_port": 5353, "target_port": 53,
            "interface_index": None, "target_ip": "", "console_role": None,
        },
    ]


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        (_rule(target_port=0), "target_port must be between 1 and 65535"),
        (_rule(target_port=70000), "target_port must be between 1 and 65535"),
        (_rule(host_port=80), "host_port must be 0 or between 1024 and 65535"),
        (_rule(host_port=65536), "host_port must be 0 or between 1024 and 65535"),
        (_rule(interface_index=-1), "interface_index must be a non-negative integer"),
        (_rule(target_ip="2001:db8::1"), "target_ip must be an IPv4 address"),
        (_rule(target_ip="999.1.1.1"), "target_ip must be a valid IPv4 address"),
        (_rule(console_role="second", protocol="udp"), "console_role must use protocol 'tcp'"),
        (_rule(target_port=22.5), "must be integers"),
        (_rule(target_port=True), "must be integers"),
    ],
)
def test_create_rejects_a_malformed_rule(rule, message):
    with pytest.raises(ValueError, match=message):
        _create(extras={"port_forwards": [rule]})


def test_create_rejects_two_rules_bound_to_the_same_console():
    rules = [_rule(console_role="primary"), _rule(console_role="primary", target_port=443)]

    with pytest.raises(ValueError, match="Duplicate port_forwards console_role: 'primary'"):
        _create(extras={"port_forwards": rules})


def test_create_rejects_two_rules_on_the_same_host_port_and_protocol():
    rules = [_rule(host_port=22000), _rule(host_port=22000, target_port=443)]

    with pytest.raises(ValueError, match="Duplicate port_forwards host binding: tcp/22000"):
        _create(extras={"port_forwards": rules})


def test_a_rule_bound_to_the_second_console_needs_one():
    rule = _rule(console_role="second", target_port=443)

    with pytest.raises(ValueError, match="requires a configured second_console"):
        _create(extras={"port_forwards": [rule]})
    request = _create(second_console="vnc", extras={"port_forwards": [rule]})
    assert request.extras["port_forwards"][0]["console_role"] == "second"


def test_a_loopback_target_is_refused_outside_docker():
    rule = _rule(target_ip="127.0.0.1")

    with pytest.raises(ValueError, match="cannot be a loopback address"):
        _create(extras={"port_forwards": [rule]})
    request = _create(type="docker", template="alpine", image="nova-ve/alpine-telnet:latest", extras={"port_forwards": [rule]})
    assert request.extras["port_forwards"][0]["target_ip"] == "127.0.0.1"


def test_create_refuses_more_than_32_rules():
    rules = [_rule(target_port=1000 + index) for index in range(33)]

    with pytest.raises(ValueError, match="at most 32 rules per node"):
        _create(extras={"port_forwards": rules})


def test_port_forwards_must_be_a_list():
    with pytest.raises(ValueError, match="extras.port_forwards must be a list."):
        _create(extras={"port_forwards": {"target_port": 22}})


def test_update_checks_the_rules_of_the_new_extras():
    with pytest.raises(ValueError, match="target_port must be between 1 and 65535"):
        NodeUpdate(extras={"port_forwards": [_rule(target_port=0)]})


def test_ssh_and_https_consoles_become_forward_rules():
    node = _node(console="ssh", second_console="https")

    assert NodeRuntimeService()._resolve_effective_port_forwards(node) == [
        {
            "id": "console-primary", "protocol": "tcp", "host_port": 0, "target_port": 22,
            "interface_index": None, "target_ip": "", "console_role": "primary",
        },
        {
            "id": "console-second", "protocol": "tcp", "host_port": 0, "target_port": 443,
            "interface_index": None, "target_ip": "", "console_role": "second",
        },
    ]


def test_a_stored_rule_bound_to_a_console_replaces_the_synthesized_one():
    node = _node(console="ssh", extras={"port_forwards": [_rule(target_port=2222, console_role="primary")]})

    rules = NodeRuntimeService()._resolve_effective_port_forwards(node)

    assert [(rule["target_port"], rule["console_role"]) for rule in rules] == [(2222, "primary")]


def test_an_uplink_interface_forwards_through_user_mode_networking():
    node = _node(
        interfaces=[{"index": 0, "extras": {"uplink": True}}],
        extras={"port_forwards": [_rule(target_port=8080, interface_index=0)]},
    )
    service = NodeRuntimeService()

    forward = _plan(service, node)[0]

    assert (forward["mode"], forward["target_ip"], forward["bind_bridge"]) == ("slirp", "", None)


def test_a_bridged_interface_needs_a_target_inside_the_bridge_subnet(monkeypatch):
    monkeypatch.setattr(host_net, "list_ipv4_addrs", lambda: [("novec0den2", "10.10.0.1/24")])
    attachment = {"interface_index": 1, "bridge_name": "novec0den2", "network_id": 3}
    service = NodeRuntimeService()

    def plan(target_ip):
        rule = _rule(target_port=443, interface_index=1, target_ip=target_ip)
        return _plan(service, _node(extras={"port_forwards": [rule]}), [attachment])[0]

    accepted = plan("10.10.0.9")
    assert (accepted["mode"], accepted["target_ip"], accepted["bind_bridge"]) == ("proxy", "10.10.0.9", "novec0den2")
    with pytest.raises(NodeRuntimeError, match="requires an explicit target_ip"):
        plan("")
    with pytest.raises(NodeRuntimeError, match="is outside bridge novec0den2"):
        plan("10.10.9.9")
    with pytest.raises(NodeRuntimeError, match="cannot be bridge gateway IP"):
        plan("10.10.0.1")


def test_a_rule_on_an_interface_without_a_path_is_refused():
    node = _node(extras={"port_forwards": [_rule(interface_index=0)]})

    with pytest.raises(NodeRuntimeError, match="Port forwarding on interface 0 requires"):
        _plan(NodeRuntimeService(), node)


_STATIC_MGMT = {"mgmt_access": True, "mgmt_mode": "static", "mgmt_static_cidr": "192.168.150.2/24"}


def test_static_management_forwards_from_the_node_namespace():
    node = _node(ethernet=1, extras={**_STATIC_MGMT, "port_forwards": [_rule(interface_index=1)]})
    mgmt = {"mode": "static", "netns": "nve-c0de-d7-oob", "host_ip": "192.168.150.1"}

    forward = _plan(NodeRuntimeService(), node, mgmt=mgmt)[0]

    assert (forward["mode"], forward["oob_netns"], forward["target_ip"], forward["bind_bridge"]) == (
        "oob_netns", "nve-c0de-d7-oob", "192.168.150.2", None,
    )


def test_a_static_management_target_cannot_be_the_host_end():
    node = _node(ethernet=1, extras={**_STATIC_MGMT, "port_forwards": [_rule(interface_index=1, target_ip="192.168.150.1")]})
    mgmt = {"mode": "static", "netns": "nve-c0de-d7-oob", "host_ip": "192.168.150.1"}

    with pytest.raises(NodeRuntimeError, match="cannot equal the host address"):
        _plan(NodeRuntimeService(), node, mgmt=mgmt)


def test_dhcp_server_management_takes_its_target_from_the_lease():
    node = _node(ethernet=1, extras={"mgmt_access": True, "mgmt_mode": "dhcp_server", "port_forwards": [_rule(interface_index=1)]})

    forward = _plan(NodeRuntimeService(), node, mgmt={"mode": "dhcp_server", "netns": "nve-c0de-d7-oob"})[0]

    assert (forward["mode"], forward["oob_dhcp_lease"], forward["target_ip"]) == ("oob_netns", True, "")


def test_management_bridge_forwards_target_the_node_address():
    node = _node(ethernet=1, extras={"mgmt_access": True, "port_forwards": [_rule(interface_index=1)]})
    mgmt = {"mode": "dhcp_client", "bridge": "novemgmtc0de", "gateway_cidr": "172.16.4.1/24", "ip": "172.16.4.9"}

    forward = _plan(NodeRuntimeService(), node, mgmt=mgmt)[0]

    assert (forward["mode"], forward["target_ip"], forward["bind_bridge"]) == ("proxy", "172.16.4.9", "novemgmtc0de")


def test_requested_host_ports_are_served_before_automatic_ones(monkeypatch, patched_settings):
    monkeypatch.setattr(NodeRuntimeService, "_port_available", staticmethod(lambda port, bind_host, protocol="tcp": True))
    node = _node(
        interfaces=[{"index": 0, "extras": {"uplink": True}}],
        extras={
            "port_forwards": [
                {**_rule(), "id": "a"},
                {**_rule(host_port=41200, target_port=443), "id": "b"},
            ]
        },
    )
    service = NodeRuntimeService()

    with service._reserve_console_ports():
        forwards = _plan(service, node, allocate_ports=True)

    assert [(forward["id"], forward["host_port"]) for forward in forwards] == [("a", 40001), ("b", 41200)]


def test_docker_forwards_target_the_container_loopback_address(monkeypatch, patched_settings):
    monkeypatch.setattr(NodeRuntimeService, "_port_available", staticmethod(lambda port, bind_host, protocol="tcp": True))
    node = {"id": 7, "type": "docker", "console": "ssh"}
    service = NodeRuntimeService()

    with service._reserve_console_ports():
        forwards = service._plan_docker_port_forwards(node, service._resolve_effective_port_forwards(node))

    assert [(forward["mode"], forward["target_ip"], forward["host_port"], forward["target_port"]) for forward in forwards] == [
        ("proxy", "127.0.0.1", 20001, 22)
    ]


def test_a_dead_forward_proxy_is_respawned_when_the_console_is_opened(monkeypatch, patched_settings):
    service = NodeRuntimeService()
    entry = {
        "id": "console-primary", "protocol": "tcp", "host_port": 20001, "target_port": 22,
        "target_ip": "127.0.0.1", "bind_bridge": None, "console_role": "primary",
        "proxy_pid": 4310, "mode": "proxy",
    }
    runtime = {
        "lab_id": "lab-docker", "node_id": 7, "kind": "docker", "pid": 900,
        "console_proxy_pid": 4310, "port_forwards": [entry],
    }
    with service._lock:
        service._registry[service._key("lab-docker", 7)] = runtime
    monkeypatch.setattr(host_net, "console_proxy_alive", lambda pid: False)
    stopped: list[int] = []
    monkeypatch.setattr(host_net, "console_proxy_stop", stopped.append)
    calls: list[dict] = []
    monkeypatch.setattr(host_net, "console_proxy_start", lambda **kwargs: calls.append(kwargs) or 4311)
    monkeypatch.setattr(service, "_persist_runtime", lambda record: None)

    updated = service._ensure_port_forward_proxies("lab-docker", 7, runtime)

    assert stopped == [4310]
    assert calls == [{
        "listen_port": 20001, "target_port": 22, "proto": "tcp",
        "log_id": host_net.console_proxy_log_id("lab-docker", 7, "pf-console-primary"),
        "node_pid": 900, "target_ip": "127.0.0.1",
    }]
    assert (updated["console_proxy_pid"], updated["port_forwards"][0]["proxy_pid"]) == (4311, 4311)


def _recording_proxy_start(monkeypatch) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr(host_net, "console_proxy_start", lambda **kwargs: calls.append(kwargs) or 4322)
    return calls


def test_a_qemu_forward_proxy_is_tied_to_the_qemu_process(monkeypatch):
    calls = _recording_proxy_start(monkeypatch)
    entry = {
        "id": "web", "protocol": "tcp", "host_port": 41000, "target_port": 80,
        "target_ip": "10.10.0.9", "bind_bridge": "novec0den2", "mode": "proxy",
    }

    pid = NodeRuntimeService()._start_forward_proxy("lab", 7, "qemu", 4321, entry)

    assert pid == 4322
    assert calls == [{
        "node_pid": 0, "listen_port": 41000, "target_port": 80, "proto": "tcp",
        "log_id": host_net.console_proxy_log_id("lab", 7, "pf-web"),
        "watch_pid": 4321, "target_ip": "10.10.0.9", "bind_bridge": "novec0den2",
        "netns": None, "lease_mode": False,
    }]


def test_a_forward_from_a_management_namespace_reads_its_target_from_the_lease(monkeypatch):
    calls = _recording_proxy_start(monkeypatch)
    entry = {
        "id": "console-primary", "protocol": "tcp", "host_port": 20001, "target_port": 22,
        "target_ip": "", "bind_bridge": None, "mode": "oob_netns",
        "oob_netns": "nve-c0de-d7-oob", "oob_dhcp_lease": True,
    }

    NodeRuntimeService()._start_forward_proxy("lab", 7, "qemu", 4321, entry)

    assert (calls[0]["netns"], calls[0]["lease_mode"], calls[0]["watch_pid"], calls[0]["target_ip"]) == (
        "nve-c0de-d7-oob", True, 4321, None,
    )


def test_console_info_lists_the_running_forwards_without_their_processes(monkeypatch, patched_settings):
    service = NodeRuntimeService()
    runtime = {
        "lab_id": "lab-docker", "node_id": 7, "kind": "docker", "pid": 900,
        "console": "telnet", "console_port": 15000,
        "port_forwards": [{
            "id": "web", "protocol": "tcp", "host_port": 40001, "target_port": 80,
            "target_ip": "127.0.0.1", "interface_index": None, "console_role": None,
            "mode": "proxy", "proxy_pid": 4310,
        }],
    }
    monkeypatch.setattr(service, "_runtime_record", lambda lab_id, node_id, **options: runtime)
    lab = {"id": "lab-docker", "nodes": {"7": {"id": 7, "type": "docker", "name": "tool"}}}
    monkeypatch.setattr(host_net, "console_proxy_alive", lambda pid: True)

    info = service.console_info(lab, 7)

    assert info["port_forwards"] == [{
        "id": "web", "protocol": "tcp", "host_port": 40001, "target_port": 80,
        "target_ip": "127.0.0.1", "interface_index": None, "console_role": None, "mode": "proxy",
    }]


@pytest.mark.parametrize("node_type", ["qemu", "docker"])
def test_ssh_http_and_https_are_console_modes_of_vms_and_containers(node_type):
    for mode in ("ssh", "http", "https"):
        assert _create(type=node_type, console=mode).console == mode
        assert _create(type=node_type, second_console=mode).second_console == mode


def test_a_process_runtime_keeps_telnet_as_its_only_console():
    with pytest.raises(ValueError, match="not supported for iol nodes"):
        _create(type="iol", console="ssh", template="iol", image="binfile")


def test_an_ssh_console_is_a_guacamole_session_with_the_saved_sign_in():
    from app.services.html5_service import Html5SessionService, guacamole_connection_parameters

    assert Html5SessionService._guacamole_protocol("ssh") == "ssh"
    parameters = guacamole_connection_parameters(
        "192.168.7.9", 20001, "ssh", {"username": "admin", "password": "lab"},
        disable_auth=True, rdp_options={}, color_scheme="#111111/#eeeeee", font_name="Roboto Mono", font_size=12,
    )

    assert parameters == {
        "hostname": "192.168.7.9", "port": "20001", "font-name": "Roboto Mono", "font-size": "12",
        "color-scheme": "#111111/#eeeeee", "username": "admin", "password": "lab",
    }


def test_an_ssh_console_signs_in_with_the_saved_console_sign_in(monkeypatch):
    monkeypatch.setattr(
        node_runtime_service.console_logins, "saved_fields",
        lambda lab_id, uuid: {"username": "admin", "password": "lab"},
    )

    credentials, options = NodeRuntimeService().console_login(
        {"id": "lab", "nodes": {"7": {"id": 7, "type": "qemu"}}}, 7, "ssh"
    )

    assert (credentials, options) == ({"username": "admin", "password": "lab"}, {})


@pytest.mark.parametrize("mode", ["http", "https"])
def test_a_web_console_is_addressed_by_its_forwarded_url(monkeypatch, mode):
    service = NodeRuntimeService()
    monkeypatch.setattr(service, "_runtime_record", lambda lab_id, node_id, **options: {
        "lab_id": "lab-docker", "node_id": 7, "kind": "docker", "pid": 900,
        "console": mode, "console_port": 30001, "started_at": 1.0,
    })
    lab = {"id": "lab-docker", "nodes": {"7": {"id": 7, "type": "docker", "name": "web"}}}

    info = service.console_info(lab, 7, host="192.168.7.9")

    assert (info["console"], info["port"], info["url"]) == (mode, 30001, f"{mode}://192.168.7.9:30001/")


def test_an_uplink_forward_refuses_a_target_address():
    rule = _rule(target_port=8080, interface_index=0, target_ip="10.0.0.9")
    node = _node(interfaces=[{"index": 0, "extras": {"uplink": True}}], extras={"port_forwards": [rule]})

    with pytest.raises(NodeRuntimeError, match="leave its target address empty"):
        _plan(NodeRuntimeService(), node)


def test_a_process_runtime_takes_no_port_forwards():
    with pytest.raises(ValueError, match="Only qemu and docker nodes take port forwards"):
        _create(type="iol", template="iol", image="binfile", extras={"port_forwards": [_rule()]})
