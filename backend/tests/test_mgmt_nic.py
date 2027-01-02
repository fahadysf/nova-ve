# SPDX-License-Identifier: Apache-2.0

"""A QEMU node's management NIC: its options, and the host wiring of its three modes."""

from __future__ import annotations

import ipaddress
import signal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from pydantic import ValidationError

from app.schemas.node import NodeCreate, NodeUpdate
from app.services import host_net, network_service, node_runtime_service
from app.services.lab_service import _cleanup_lab_network_runtime
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService


@pytest.fixture(autouse=True)
def _registry():
    NodeRuntimeService.reset_registry()
    node_runtime_service._mgmt_starting.clear()
    yield
    node_runtime_service._mgmt_starting.clear()
    NodeRuntimeService.reset_registry()


@pytest.fixture()
def settings(monkeypatch, tmp_path):
    """Settings whose labs, images, temporary and template directories are empty temporary directories."""
    for name in ("labs", "images", "tmp", "templates"):
        (tmp_path / name).mkdir()
    settings = SimpleNamespace(
        LABS_DIR=tmp_path / "labs",
        IMAGES_DIR=tmp_path / "images",
        TMP_DIR=tmp_path / "tmp",
        TEMPLATES_DIR=tmp_path / "templates",
        QEMU_BINARY="qemu-system-x86_64",
        QEMU_IMG_BINARY="qemu-img",
        DOCKER_HOST="unix:///var/run/docker.sock",
    )
    for module in ("lab_service", "link_service", "network_service", "node_runtime_service", "template_service"):
        monkeypatch.setattr(f"app.services.{module}.get_settings", lambda: settings)
    return settings


@pytest.fixture()
def host(monkeypatch):
    """A host on which a node start records what it would do instead of doing it."""
    host = SimpleNamespace(
        commands=[],
        taps=set(),
        masters={},
        bridges=set(),
        pids=iter(range(5001, 5200)),
        dnsmasq=Mock(return_value=4242),
        dnsmasq_stop=Mock(),
        bridge_del=Mock(),
        netns_setup=Mock(return_value=0),
        sweep=Mock(return_value=[]),
        qmp=Mock(return_value={"return": {}}),
        killed=set(),
    )
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "inst-mgmt")
    monkeypatch.setattr(host_net, "sandbox_mode", lambda: False)
    monkeypatch.setattr(host_net, "bridge_exists", lambda bridge: bridge in host.bridges)
    monkeypatch.setattr(host_net, "bridge_add", host.bridges.add)
    monkeypatch.setattr(host_net, "link_up", Mock())
    monkeypatch.setattr(host_net, "bridge_addr_add", Mock())
    monkeypatch.setattr(host_net, "list_ipv4_addrs", lambda: [("eth0", "10.0.0.1/24")])
    monkeypatch.setattr(host_net, "tap_exists", lambda tap: tap in host.taps)
    monkeypatch.setattr(host_net, "tap_add", host.taps.add)
    monkeypatch.setattr(
        host_net, "link_master_any", lambda tap, bridge, driver=None: host.masters.__setitem__(tap, bridge)
    )
    monkeypatch.setattr(host_net, "link_set_nomaster", Mock())
    monkeypatch.setattr(host_net, "try_link_del", host.taps.discard)
    monkeypatch.setattr(host_net, "sweep_node_host_ifaces", host.sweep)
    monkeypatch.setattr(host_net, "dnsmasq_start_isolated", host.dnsmasq)
    monkeypatch.setattr(host_net, "dnsmasq_stop", host.dnsmasq_stop)
    monkeypatch.setattr(
        host_net, "bridge_del", lambda bridge: (host.bridge_del(bridge), host.bridges.discard(bridge))[1]
    )
    monkeypatch.setattr(host_net, "oob_netns_setup", host.netns_setup)

    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", staticmethod(lambda name: name))

    def run(cmd, **_kwargs):
        if "qemu-img" in cmd[0]:
            Path(cmd[-1]).write_text("overlay")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def popen(cmd, **_kwargs):
        host.commands.append(list(cmd))
        return SimpleNamespace(pid=next(host.pids), poll=lambda: None)

    def process(pid):
        def wait(timeout=5):
            host.killed.add(pid)
            return None

        return SimpleNamespace(
            create_time=lambda: 100.0 + pid,
            cpu_percent=lambda interval=0.0: 0,
            memory_info=lambda: SimpleNamespace(rss=0),
            wait=wait,
            is_running=lambda: pid not in host.killed,
            status=lambda: "sleeping",
        )

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", run)
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.Popen", popen)
    monkeypatch.setattr("app.services.node_runtime_service.time.sleep", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("app.services.node_runtime_service.psutil.Process", process)
    monkeypatch.setattr("app.services.node_runtime_service.os.killpg", lambda pid, _sig: host.killed.add(pid))
    monkeypatch.setattr(
        NodeRuntimeService,
        "_qmp_command",
        lambda _self, socket, command, args=None: host.qmp(socket, command, args),
    )
    return host


def _template_and_image(settings) -> None:
    templates = settings.TEMPLATES_DIR / "qemu"
    templates.mkdir(parents=True)
    (templates / "q35test.yml").write_text(
        "type: qemu\nname: q35test\ncpu: 1\nram: 512\nethernet: 2\nconsole_type: telnet\n"
        "capabilities:\n  hotplug: true\n  max_nics: 4\n  machine: q35\n"
    )
    image = settings.IMAGES_DIR / "qemu" / "router-img"
    image.mkdir(parents=True)
    (image / "hda.qcow2").write_text("image")


def _lab(*extras: dict) -> dict:
    return {
        "schema": 2,
        "id": "lab-mgmt",
        "nodes": {
            str(number): {
                "id": number,
                "name": f"R{number}",
                "type": "qemu",
                "template": "q35test",
                "image": "router-img",
                "console": "telnet",
                "cpu": 1,
                "ram": 512,
                "ethernet": 2,
                "extras": node_extras,
            }
            for number, node_extras in enumerate(extras, start=1)
        },
        "networks": {},
        "links": [],
    }


def _start(settings, host, *extras: dict) -> tuple[NodeRuntimeService, dict, list[dict]]:
    """Start every node of a lab whose nodes carry ``extras``: ``(service, lab, runtime records)``."""
    _template_and_image(settings)
    service = NodeRuntimeService()
    lab = _lab(*extras)
    return service, lab, [service.start_node(lab, number) for number in range(1, len(extras) + 1)]


def _nic(command: list[str], index: int) -> tuple[str, str]:
    """The ``-netdev`` and ``-device`` values of guest NIC ``index`` in a QEMU command."""
    position = next(i for i, token in enumerate(command) if token.startswith(f"tap,id=net{index},"))
    return command[position], command[position + 2]


def _set_link_names(host) -> list[str]:
    return [entry.args[2]["name"] for entry in host.qmp.call_args_list if entry.args[1] == "set_link"]


def _dhcp_arguments(mgmt: dict) -> tuple:
    """The DHCP server arguments that serve one management NIC on its lab bridge."""
    gateway = ipaddress.IPv4Interface(mgmt["gateway_cidr"])
    network = int(gateway.network.network_address)
    return (
        mgmt["bridge"],
        gateway.ip.compressed,
        str(ipaddress.IPv4Address(network + 2)),
        str(ipaddress.IPv4Address(network + 251)),
    )


class TestManagementOptions:
    @pytest.mark.parametrize(
        ("extras", "ethernet"),
        [
            ({"mgmt_access": "true", "mgmt_mode": "bridged"}, None),
            ({"mgmt_access": "true", "mgmt_mode": "static"}, None),
            ({"mgmt_access": "true", "mgmt_mode": "static", "mgmt_static_cidr": "10.0.0.0/24"}, None),
            ({"mgmt_access": "true", "mgmt_mode": "static", "mgmt_static_cidr": "10.0.0.1/31"}, None),
            ({"mgmt_access": "true", "mgmt_mode": "static", "mgmt_static_cidr": "127.0.0.1/24"}, None),
            ({"mgmt_access": "true", "mgmt_mode": "dhcp_server", "mgmt_dhcp_target": "224.0.0.1"}, None),
            ({"mgmt_access": "true", "mgmt_nic_position": "middle"}, None),
            ({"mgmt_access": "true", "mgmt_nic_position": "first"}, 0),
            ({"mgmt_access": "true", "mgmt_nic_position": "manual"}, 2),
            ({"mgmt_access": "true", "mgmt_nic_position": "manual", "mgmt_nic_index": 3}, 2),
            ({"mgmt_access": "true", "mgmt_nic_position": "manual", "mgmt_nic_index": 1.5}, 2),
        ],
    )
    def test_node_create_refuses_management_options_it_cannot_wire(self, extras, ethernet):
        fields = {"name": "n", "type": "qemu", "template": "t", "image": "i", "extras": extras}
        if ethernet is not None:
            fields["ethernet"] = ethernet

        with pytest.raises(ValidationError):
            NodeCreate(**fields)

    def test_only_qemu_nodes_leave_the_lab_management_bridge(self):
        with pytest.raises(ValidationError, match="Only QEMU nodes"):
            NodeCreate(
                name="n", type="docker", template="t", image="i",
                extras={"mgmt_access": "true", "mgmt_mode": "static", "mgmt_static_cidr": "10.0.0.2/24"},
            )

    def test_node_create_spells_management_options_the_way_the_runtime_reads_them(self):
        node = NodeCreate(
            name="n", type="qemu", template="t", image="i", ethernet=4,
            extras={
                "mgmt_access": "YES", "mgmt_mode": " Static ", "mgmt_static_cidr": " 192.168.1.99/24 ",
                "mgmt_nic_position": " Manual ", "mgmt_nic_index": "2",
            },
        )

        assert node.extras == {
            "mgmt_access": "YES", "mgmt_mode": "static", "mgmt_static_cidr": "192.168.1.99/24",
            "mgmt_nic_position": "manual", "mgmt_nic_index": 2,
        }

    def test_only_qemu_nodes_choose_the_interface_of_the_management_nic(self):
        with pytest.raises(ValidationError, match="Only QEMU nodes support mgmt_nic_position"):
            NodeCreate(
                name="n", type="docker", template="t", image="i",
                extras={"mgmt_access": "true", "mgmt_nic_position": "first"},
            )

    def test_an_update_cannot_smuggle_in_an_unknown_management_mode(self):
        with pytest.raises(ValidationError, match="extras.mgmt_mode must be one of"):
            NodeUpdate(extras={"mgmt_mode": "bridged"})


def test_management_nic_is_appended_after_the_data_nics_on_its_own_tap(settings, host):
    _service, _lab, [runtime] = _start(settings, host, {"mgmt_access": "true", "qemu_nic": "virtio-net-pci"})
    command = host.commands[0]
    netdev, device = _nic(command, 2)

    assert netdev == f"tap,id=net2,ifname={runtime['mgmt']['tap']},script=no,downscript=no"
    assert device == f"virtio-net-pci,netdev=net2,mac={runtime['mgmt']['mac']},bus=rp2"
    assert host.masters[runtime["mgmt"]["tap"]] == runtime["mgmt"]["bridge"]
    assert runtime["mgmt_nic_index"] == 2
    assert runtime["tap_names"][-1] == runtime["mgmt"]["tap"]


def test_start_reserves_the_management_address_for_the_nics_mac(settings, host):
    _service, _lab, [runtime] = _start(settings, host, {"mgmt_access": "true"})

    assert runtime["mgmt"]["ip"] == _dhcp_arguments(runtime["mgmt"])[2]
    host.dnsmasq.assert_called_once_with(
        *_dhcp_arguments(runtime["mgmt"]), dhcp_hosts=[(runtime["mgmt"]["mac"], runtime["mgmt"]["ip"])]
    )


def test_stopping_one_node_leaves_the_reservations_of_the_running_ones(settings, host):
    service, lab, [_first, second] = _start(settings, host, {"mgmt_access": "true"}, {"mgmt_access": "true"})
    assert host.dnsmasq.call_count == 2

    service.stop_node(lab, 1)

    assert host.dnsmasq.call_args == call(
        *_dhcp_arguments(second["mgmt"]), dhcp_hosts=[(second["mgmt"]["mac"], second["mgmt"]["ip"])]
    )
    host.dnsmasq_stop.assert_not_called()


def test_stopping_the_last_node_stops_the_management_dhcp_server(settings, host):
    service, lab, [runtime] = _start(settings, host, {"mgmt_access": "true"})

    service.stop_node(lab, 1)

    host.dnsmasq_stop.assert_called_once_with(runtime["mgmt"]["bridge"])


def test_deleting_the_lab_removes_the_management_bridge(settings, host):
    service, lab, [runtime] = _start(settings, host, {"mgmt_access": "true"})
    service.stop_node(lab, 1)
    bridge = runtime["mgmt"]["bridge"]
    assert bridge in host.bridges

    _cleanup_lab_network_runtime(lab, "lab-mgmt.json")

    assert bridge not in host.bridges
    host.bridge_del.assert_called_once_with(bridge)


def test_deleting_the_lab_without_a_management_bridge_skips_bridge_deletion(settings, host):
    _template_and_image(settings)
    lab = _lab({})

    _cleanup_lab_network_runtime(lab, "lab-mgmt.json")

    host.bridge_del.assert_not_called()
    host.dnsmasq_stop.assert_not_called()


def test_deleting_the_lab_removes_the_management_bridge_when_dnsmasq_stop_fails(settings, host):
    service, lab, [runtime] = _start(settings, host, {"mgmt_access": "true"})
    service.stop_node(lab, 1)
    bridge = runtime["mgmt"]["bridge"]
    host.dnsmasq_stop.side_effect = host_net.HostNetUnknown("dnsmasq already gone")

    _cleanup_lab_network_runtime(lab, "lab-mgmt.json")

    assert bridge not in host.bridges
    host.bridge_del.assert_called_once_with(bridge)


def test_deleting_the_lab_tolerates_an_already_absent_management_bridge(settings, host):
    service, lab, [runtime] = _start(settings, host, {"mgmt_access": "true"})
    service.stop_node(lab, 1)
    bridge = runtime["mgmt"]["bridge"]
    host.bridge_del.side_effect = host_net.HostNetEINVAL("already gone")

    _cleanup_lab_network_runtime(lab, "lab-mgmt.json")

    host.bridge_del.assert_called_once_with(bridge)


def test_deleting_the_lab_logs_and_continues_when_management_bridge_deletion_fails(settings, host):
    service, lab, [runtime] = _start(settings, host, {"mgmt_access": "true"})
    service.stop_node(lab, 1)
    bridge = runtime["mgmt"]["bridge"]
    host.bridge_del.side_effect = host_net.HostNetUnknown("busy")

    _cleanup_lab_network_runtime(lab, "lab-mgmt.json")

    host.bridge_del.assert_called_once_with(bridge)
    assert bridge in host.bridges


@pytest.mark.parametrize(
    ("extras", "index"),
    [
        ({"mgmt_access": "true", "mgmt_nic_position": "first"}, 0),
        ({"mgmt_access": "true", "mgmt_nic_position": "manual", "mgmt_nic_index": 1}, 1),
    ],
)
def test_management_nic_can_take_the_place_of_a_data_nic(settings, host, extras, index):
    _service, _lab, [runtime] = _start(settings, host, extras)

    assert _nic(host.commands[0], index)[0] == f"tap,id=net{index},ifname={runtime['mgmt']['tap']},script=no,downscript=no"
    assert host_net.tap_name("lab-mgmt", 1, index) not in host.taps
    assert f"net{index}" not in _set_link_names(host)


def test_start_is_refused_when_a_link_uses_the_management_interface(settings, host):
    _template_and_image(settings)
    lab = _lab({"mgmt_access": "true", "mgmt_nic_position": "first"})
    lab["links"].append({"id": "l1", "from": {"node_id": 1, "interface_index": 0}, "to": {"node_id": 9, "interface_index": 0}})

    with pytest.raises(NodeRuntimeError, match="Interface 0 of node 1 is reserved for the management NIC"):
        NodeRuntimeService().start_node(lab, 1)
    assert host.commands == []


def _segment_arguments(runtime: dict) -> tuple:
    return (
        host_net.oob_netns_name("lab-mgmt", 1),
        host_net.oob_bridge_name("lab-mgmt", 1),
        host_net.oob_veth_host_name("lab-mgmt", 1),
        host_net.oob_veth_peer_name("lab-mgmt", 1),
        runtime["pid"],
    )


def test_static_management_nic_gets_a_segment_of_its_own_and_the_host_peer_address(settings, host):
    _service, _lab, [runtime] = _start(
        settings, host, {"mgmt_access": "true", "mgmt_mode": "static", "mgmt_static_cidr": "192.168.1.99/24"}
    )

    assert host.netns_setup.call_args == call(
        *_segment_arguments(runtime), host_cidr="192.168.1.1/24", dhcp_client=False, dhcp_target=None
    )
    assert host.masters[runtime["mgmt"]["tap"]] == host_net.oob_bridge_name("lab-mgmt", 1)
    host.dnsmasq.assert_not_called()


@pytest.mark.parametrize(("target", "expected"), [(None, "gateway"), ("10.9.8.7", "10.9.8.7")])
def test_dhcp_server_management_nic_makes_the_host_side_a_dhcp_client(settings, host, target, expected):
    extras = {"mgmt_access": "true", "mgmt_mode": "dhcp_server"}
    if target is not None:
        extras["mgmt_dhcp_target"] = target
    _service, _lab, [runtime] = _start(settings, host, extras)

    assert host.netns_setup.call_args == call(
        *_segment_arguments(runtime), host_cidr=None, dhcp_client=True, dhcp_target=expected
    )
    host.dnsmasq.assert_not_called()


def test_a_management_nic_that_cannot_be_wired_takes_the_node_down_again(settings, host, monkeypatch):
    host.netns_setup.side_effect = host_net.HostNetError("oob-netns-setup failed", returncode=1)
    killpg = Mock()
    monkeypatch.setattr("app.services.node_runtime_service.os.killpg", killpg)
    _template_and_image(settings)
    service = NodeRuntimeService()
    lab = _lab({"mgmt_access": "true", "mgmt_mode": "static", "mgmt_static_cidr": "192.168.1.99/24"})

    with pytest.raises(NodeRuntimeError, match="Management NIC setup failed"):
        service.start_node(lab, 1)

    killpg.assert_called_once_with(5001, signal.SIGTERM)
    host.sweep.assert_called_once_with("lab-mgmt", 1)
    assert service._runtime_record("lab-mgmt", 1, include_stopped=True) is None


def test_a_link_cannot_be_attached_to_the_management_interface_of_a_running_node(settings, host):
    service, _lab_data, _runtime = _start(settings, host, {"mgmt_access": "true", "mgmt_nic_position": "first"})

    with pytest.raises(NodeRuntimeError, match="Interface 0 on node 1 is reserved for the management NIC"):
        service._attach_qemu_interface_inner("lab-mgmt", 1, 7, 0, bridge_name="nove0123n7")
    assert len(host.commands) == 1


def test_reconcile_leaves_the_management_nic_carrier_alone(settings, host, monkeypatch):
    service, lab, _runtime = _start(settings, host, {"mgmt_access": "true", "mgmt_nic_position": "first"})
    host.qmp.reset_mock()
    monkeypatch.setattr(host_net, "link_state", lambda tap: (tap in host.taps, host.masters.get(tap), True))

    summary = service.reconcile_qemu_node_links("lab-mgmt", lab, lab["nodes"]["1"])

    assert "net0" not in _set_link_names(host)
    assert "net1" in _set_link_names(host)
    assert [entry["interface_index"] for entry in summary["pinned_down"]] == [1]


@pytest.mark.parametrize(
    ("extras", "management", "carrier"),
    [
        pytest.param(
            {"mgmt_mode": "static", "mgmt_static_cidr": "192.168.1.1/24", "mgmt_nic_position": "first"},
            "net0",
            {"net0": True, "net1": False},
            id="static-first",
        ),
        pytest.param(
            {"mgmt_mode": "dhcp_server", "mgmt_nic_position": "manual", "mgmt_nic_index": 1},
            "net1",
            {"net0": False, "net1": True},
            id="dhcp-server-manual",
        ),
        pytest.param(
            {"mgmt_mode": "dhcp_client", "mgmt_nic_position": "last"},
            "net2",
            {"net0": False, "net1": False, "net2": True},
            id="dhcp-client-appended",
        ),
    ],
)
def test_lab_open_recovers_management_carrier_and_keeps_unconnected_data_down(
    settings, host, monkeypatch, extras, management, carrier
):
    _service, lab, [_runtime] = _start(settings, host, {"mgmt_access": True, **extras})
    monkeypatch.setattr(host_net, "link_state", lambda tap: (tap in host.taps, host.masters.get(tap), True))

    for _ in range(2):
        host.qmp.reset_mock()
        network_service._reconcile_qemu_nic_link_state(lab["id"], lab)

        updates = [
            (entry.args[2]["name"], entry.args[2]["up"])
            for entry in host.qmp.call_args_list
            if entry.args[1] == "set_link"
        ]
        assert dict(updates) == carrier
        assert (management, False) not in updates


def test_command_preview_shows_the_management_nic(settings, host):
    _template_and_image(settings)

    preview = NodeRuntimeService().qemu_command_preview(_lab({"mgmt_access": "true"}), 1)

    assert f"tap,id=net2,ifname={host_net.mgmt_tap_name('lab-mgmt', 1)},script=no,downscript=no" in [
        entry["token"] for entry in preview["tokens"]
    ]


def test_command_preview_shows_the_forwards_of_an_uplink_interface(settings, host):
    _template_and_image(settings)
    lab = _lab({"port_forwards": [{"protocol": "tcp", "host_port": 0, "target_port": 8080, "interface_index": 0}]})
    lab["nodes"]["1"]["interfaces"] = [{"index": 0, "extras": {"uplink": True}}]

    preview = NodeRuntimeService().qemu_command_preview(lab, 1)

    assert "user,id=net0,hostfwd=tcp:0.0.0.0:8080-:8080" in [entry["token"] for entry in preview["tokens"]]


def test_a_stop_leaves_the_dhcp_server_to_a_start_of_the_same_lab(settings, host):
    service, lab, _runtimes = _start(settings, host, {"mgmt_access": True}, {"mgmt_access": True})
    configured = host.dnsmasq.call_count
    node_runtime_service._mgmt_starting.add(("lab-mgmt", 3))

    service.stop_node(lab, 1)

    assert host.dnsmasq.call_count == configured
    host.dnsmasq_stop.assert_not_called()


def test_a_node_whose_management_address_is_taken_is_refused(settings, host):
    service, lab, _runtimes = _start(settings, host, {"mgmt_access": True})
    lab["nodes"]["251"] = {**lab["nodes"]["1"], "id": 251, "name": "R251"}

    with pytest.raises(NodeRuntimeError, match="A running node may already use this management address"):
        service.start_node(lab, 251)
    assert len(host.commands) == 1


def test_a_segment_is_swept_when_its_node_stops_without_a_process(settings, host):
    service, _lab, _runtimes = _start(settings, host, {"mgmt_access": True})
    host.sweep.reset_mock()
    mgmt = {
        "mode": "static",
        "netns": host_net.oob_netns_name("lab-mgmt", 1),
        "bridge": host_net.oob_bridge_name("lab-mgmt", 1),
        "host_veth": host_net.oob_veth_host_name("lab-mgmt", 1),
    }

    service._stop_qemu_runtime({"lab_id": "lab-mgmt", "node_id": 1, "kind": "qemu", "pid": None, "mgmt": mgmt})

    host.sweep.assert_called_once_with("lab-mgmt", 1)


def test_reconcile_ignores_a_link_on_the_management_interface(settings, host, monkeypatch):
    service, lab, _runtimes = _start(settings, host, {"mgmt_access": True, "mgmt_nic_position": "first"})
    host.qmp.reset_mock()
    lab["networks"]["1"] = {"id": 1, "name": "mgmt link", "type": "linux_bridge"}
    lab["links"].append({"id": "l1", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 1}})
    monkeypatch.setattr(host_net, "link_state", lambda tap: (tap in host.taps, host.masters.get(tap), True))

    summary = service.reconcile_qemu_node_links("lab-mgmt", lab, lab["nodes"]["1"])

    assert summary["applied"] == []
    assert host_net.tap_name("lab-mgmt", 1, 0) not in host.taps
    assert "net0" not in _set_link_names(host)


def test_an_ssh_console_of_a_node_with_a_management_nic_is_forwarded_to_its_management_address(
    settings, host, monkeypatch
):
    _template_and_image(settings)
    started = []
    monkeypatch.setattr(host_net, "console_proxy_start", lambda **kwargs: started.append(kwargs) or 4322)
    service = NodeRuntimeService()
    lab = _lab({"mgmt_access": "true"})
    lab["nodes"]["1"]["console"] = "ssh"

    runtime = service.start_node(lab, 1)

    forward = runtime["port_forwards"][0]
    assert started == [{
        "node_pid": 0, "listen_port": forward["host_port"], "target_port": 22, "proto": "tcp",
        "log_id": host_net.console_proxy_log_id("lab-mgmt", 1, "pf-console-primary"),
        "watch_pid": runtime["pid"], "target_ip": runtime["mgmt"]["ip"],
        "bind_bridge": runtime["mgmt"]["bridge"], "netns": None, "lease_mode": False,
    }]
    assert (forward["mode"], runtime["console_port"]) == ("proxy", forward["host_port"])
    assert not any(token.startswith("telnet:") for token in runtime["command"])
