# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import host_net
from app.services.link_service import LinkService, ManagementInterfaceReservedError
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
    )
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.link_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.network_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: settings)
    return settings


def test_mgmt_tap_name_isolated_from_business_ifaces(monkeypatch):
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "inst-1")
    tap = host_net.mgmt_tap_name("lab-abc", 12)
    assert tap.endswith("d12mt")
    assert len(tap) <= 14
    assert tap != host_net.tap_name("lab-abc", 12, 0)


def test_qemu_oob_last_first_manual_and_reconciler_exclusion(monkeypatch, patched_settings):
    svc = NodeRuntimeService()
    node_last = {"id": 1, "type": "qemu", "ethernet": 2, "extras": {"mgmt_access": "true", "mgmt_nic_position": "last"}}
    assert svc._resolve_mgmt_nic_config(node_last) == (True, "last", 2)

    node_first = {"id": 2, "type": "qemu", "ethernet": 2, "extras": {"mgmt_access": "true", "mgmt_nic_position": "first"}}
    assert svc._resolve_mgmt_nic_config(node_first) == (True, "first", 0)

    node_manual = {
        "id": 3, "type": "qemu", "ethernet": 2,
        "extras": {"mgmt_access": "true", "mgmt_nic_position": "manual", "mgmt_nic_index": 1},
    }
    assert svc._resolve_mgmt_nic_config(node_manual) == (True, "manual", 1)

    unconnected = svc._unconnected_boot_nic_indices(
        ethernet_count=2, node_interfaces=[], attachment_by_index={}, mgmt_nic_index=0
    )
    assert 0 not in unconnected
    assert 1 in unconnected


def test_link_creation_rejects_reserved_oob_interface():
    lab = {
        "id": "lab-oob",
        "nodes": {
            "1": {
                "id": 1, "type": "qemu", "name": "R1", "ethernet": 2,
                "interfaces": [{"index": 0, "name": "e0"}, {"index": 1, "name": "e1"}],
                "extras": {"mgmt_access": "true", "mgmt_nic_position": "first"},
            }
        },
        "networks": {"1": {"id": 1, "name": "Net1", "type": "linux_bridge"}},
        "links": [],
    }
    with pytest.raises(ManagementInterfaceReservedError, match="Interface 0 is reserved for out-of-band management"):
        LinkService()._assert_not_mgmt_interface(lab["nodes"]["1"], 0)


def test_sweep_node_host_ifaces_sweeps_mgmt_tap_and_veth(monkeypatch):
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "inst-1")
    h = host_net._lab_hash("lab-sweep", "inst-1")
    mtap = host_net.mgmt_tap_name("lab-sweep", 7)
    mveth = host_net.mgmt_veth_host_name("lab-sweep", 7)
    eth0 = host_net.tap_name("lab-sweep", 7, 0)
    other = host_net.mgmt_tap_name("lab-other", 7)

    monkeypatch.setattr(
        host_net,
        "_run",
        lambda argv: SimpleNamespace(
            returncode=0,
            stdout=f"1: {mtap}: <>\n2: {mveth}@if9: <>\n3: {eth0}: <>\n4: {other}: <>\n",
            stderr="",
        ) if "-o" in argv else SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    deleted: list[str] = []
    monkeypatch.setattr(host_net, "try_link_del", lambda name: deleted.append(name))

    removed = host_net.sweep_node_host_ifaces("lab-sweep", 7)
    assert set(removed) == {mtap, mveth, eth0}
    assert other not in removed
    assert f"nve{h:04x}d7mt" in removed


def test_mgmt_mac_deterministic_and_unique_across_nodes(patched_settings):
    svc = NodeRuntimeService()
    mac1 = svc._mgmt_mac("lab-1", 1, None, 2)
    mac2 = svc._mgmt_mac("lab-1", 2, None, 2)
    assert mac1 != mac2
    assert mac1.startswith("52:54:00:")
    assert mac2.startswith("52:54:00:")
    assert svc._mgmt_mac("lab-1", 1, "50:00:00:01:00:00", 2) == "50:00:00:01:00:02"


def _seed_qemu_node_image(settings, image_name: str = "router-img") -> None:
    d = settings.IMAGES_DIR / "qemu" / image_name
    d.mkdir(parents=True, exist_ok=True)
    (d / "hda.qcow2").write_text("img")


def _write_q35_template(settings, key: str = "q35test", max_nics: int = 2) -> None:
    d = settings.TEMPLATES_DIR / "qemu"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{key}.yml").write_text(
        f"type: qemu\nname: {key}\ncpu: 1\nram: 512\nethernet: 2\nconsole_type: telnet\n"
        f"capabilities:\n  hotplug: true\n  max_nics: {max_nics}\n  machine: q35\n"
    )


def _mock_qemu_start_env(monkeypatch, settings):
    captured_cmds: list[list[str]] = []
    dnsmasq_calls: list[tuple] = []
    dnsmasq_stops: list[str] = []
    guard_calls: list[str] = []
    taps: set[str] = set()
    tap_masters: dict[str, str | None] = {}
    bridges: set[str] = set()
    qmp_calls: list[tuple[str, str, dict | None]] = []

    monkeypatch.setattr(host_net, "get_instance_id", lambda: "inst-oob")
    monkeypatch.setattr(host_net, "sandbox_mode", lambda: False)
    monkeypatch.setattr(host_net, "bridge_exists", lambda b: b in bridges)
    monkeypatch.setattr(host_net, "bridge_add", lambda b: bridges.add(b))
    monkeypatch.setattr(host_net, "link_up", lambda iface: None)
    monkeypatch.setattr(host_net, "bridge_addr_add", lambda b, cidr: None)
    monkeypatch.setattr(host_net, "bridge_guard_apply", lambda b: guard_calls.append(b))
    monkeypatch.setattr(host_net, "list_ipv4_addrs", lambda: [("eth0", "10.0.0.1/24")])
    monkeypatch.setattr(host_net, "tap_exists", lambda t: t in taps)
    monkeypatch.setattr(host_net, "tap_add", lambda t: taps.add(t))
    monkeypatch.setattr(host_net, "link_master_any", lambda t, b, driver=None: tap_masters.__setitem__(t, b))
    monkeypatch.setattr(host_net, "link_set_nomaster", lambda t: tap_masters.__setitem__(t, None))
    monkeypatch.setattr(host_net, "try_link_del", lambda t: taps.discard(t))
    monkeypatch.setattr(host_net, "sweep_node_host_ifaces", lambda lab_id, node_id: [])
    monkeypatch.setattr(
        host_net,
        "dnsmasq_start_isolated",
        lambda bridge, gw, start, end, dhcp_hosts=None: dnsmasq_calls.append((bridge, gw, start, end, list(dhcp_hosts or []))) or 4242,
    )
    monkeypatch.setattr(host_net, "dnsmasq_stop", lambda bridge: dnsmasq_stops.append(bridge))

    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", staticmethod(lambda b: b))

    def fake_run(cmd, **_kwargs):
        if cmd and "qemu-img" in cmd[0]:
            from pathlib import Path
            Path(cmd[-1]).write_text("overlay")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    next_pid = [5000]

    def fake_popen(cmd, **_kwargs):
        captured_cmds.append(list(cmd))
        next_pid[0] += 1
        pid = next_pid[0]
        return SimpleNamespace(pid=pid, poll=lambda: None)

    monkeypatch.setattr("app.services.node_runtime_service.subprocess.run", fake_run)
    monkeypatch.setattr("app.services.node_runtime_service.subprocess.Popen", fake_popen)
    monkeypatch.setattr("app.services.node_runtime_service.time.sleep", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda pid: SimpleNamespace(
            create_time=lambda: 100.0 + pid,
            cpu_percent=lambda interval=0.0: 0,
            memory_info=lambda: SimpleNamespace(rss=0),
            wait=lambda timeout=5: None,
            is_running=lambda: True,
            status=lambda: "sleeping",
        ),
    )
    monkeypatch.setattr("app.services.node_runtime_service.os.killpg", lambda _pid, _sig: None)
    monkeypatch.setattr(
        NodeRuntimeService,
        "_qmp_command",
        lambda self, sock, cmd, args=None: qmp_calls.append((sock, cmd, args)) or {"return": {}},
    )
    return {
        "cmds": captured_cmds,
        "dnsmasq_calls": dnsmasq_calls,
        "dnsmasq_stops": dnsmasq_stops,
        "guard_calls": guard_calls,
        "taps": taps,
        "tap_masters": tap_masters,
        "bridges": bridges,
        "qmp_calls": qmp_calls,
    }


def test_qemu_oob_last_q35_pcie_placement_and_dnsmasq_sync_on_start_stop(monkeypatch, patched_settings):
    _seed_qemu_node_image(patched_settings)
    _write_q35_template(patched_settings, "q35exact", max_nics=2)
    _write_q35_template(patched_settings, "q35room", max_nics=4)
    env = _mock_qemu_start_env(monkeypatch, patched_settings)
    svc = NodeRuntimeService()

    lab = {
        "schema": 2,
        "id": "lab-qemu-oob",
        "nodes": {
            "1": {
                "id": 1, "name": "R1", "type": "qemu", "template": "q35exact",
                "image": "router-img", "console": "telnet", "cpu": 1, "ram": 512, "ethernet": 2,
                "extras": {"mgmt_access": "true", "mgmt_nic_position": "last", "qemu_nic": "virtio-net-pci"},
            },
            "2": {
                "id": 2, "name": "R2", "type": "qemu", "template": "q35room",
                "image": "router-img", "console": "telnet", "cpu": 1, "ram": 512, "ethernet": 2,
                "extras": {"mgmt_access": "true", "mgmt_nic_position": "last", "qemu_nic": "virtio-net-pci"},
            },
        },
        "networks": {},
        "links": [],
    }

    rt1 = svc.start_node(lab, 1)
    # ethernet == max_nics (2 == 2): no bus=rp2 on net2, no extra pcie-root-port, allocated_slots stays []
    cmd1 = env["cmds"][0]
    assert f"tap,id=net2,ifname={rt1['mgmt_tap_name']},script=no,downscript=no" in cmd1
    assert f"virtio-net-pci,netdev=net2,mac={rt1['mgmt']['mac']}" in cmd1
    assert "pcie-root-port,id=rp2" not in " ".join(cmd1)
    assert rt1["allocated_slots"] == []
    assert rt1["mgmt_nic_index"] == 2
    assert rt1["mgmt_tap_name"] in rt1["tap_names"]
    assert len(env["guard_calls"]) == 1
    assert len(env["dnsmasq_calls"]) == 1
    assert env["dnsmasq_calls"][0][4] == [(rt1["mgmt"]["mac"], rt1["mgmt"]["ip"])]

    rt2 = svc.start_node(lab, 2)
    # ethernet < max_nics (2 < 4): attached to rp2 and slot 2 recorded in allocated_slots
    cmd2 = env["cmds"][1]
    assert f"virtio-net-pci,netdev=net2,mac={rt2['mgmt']['mac']},bus=rp2" in cmd2
    assert rt2["allocated_slots"] == [2]
    assert rt2["mgmt"]["ip"] != rt1["mgmt"]["ip"]
    assert rt2["mgmt"]["mac"] != rt1["mgmt"]["mac"]
    assert len(env["dnsmasq_calls"]) == 2
    assert set(env["dnsmasq_calls"][1][4]) == {
        (rt1["mgmt"]["mac"], rt1["mgmt"]["ip"]),
        (rt2["mgmt"]["mac"], rt2["mgmt"]["ip"]),
    }

    # Stopping R1 refreshes dnsmasq with only R2; stopping R2 calls dnsmasq_stop
    svc.stop_node(lab, 1)
    assert len(env["dnsmasq_calls"]) == 3
    assert env["dnsmasq_calls"][2][4] == [(rt2["mgmt"]["mac"], rt2["mgmt"]["ip"])]
    svc.stop_node(lab, 2)
    assert env["dnsmasq_stops"] == [rt2["mgmt"]["bridge"]]


def test_qemu_oob_first_reconciler_and_hotplug_exclusion(monkeypatch, patched_settings):
    _seed_qemu_node_image(patched_settings)
    _write_q35_template(patched_settings, "q35first", max_nics=4)
    env = _mock_qemu_start_env(monkeypatch, patched_settings)
    svc = NodeRuntimeService()
    lab = {
        "schema": 2,
        "id": "lab-oob-first",
        "nodes": {
            "1": {
                "id": 1, "name": "R1", "type": "qemu", "template": "q35first",
                "image": "router-img", "console": "telnet", "cpu": 1, "ram": 512, "ethernet": 2,
                "extras": {"mgmt_access": "true", "mgmt_nic_position": "first"},
            }
        },
        "networks": {},
        "links": [],
    }
    rt = svc.start_node(lab, 1)
    assert rt["mgmt_nic_index"] == 0
    # Only index 1 got business TAP and QMP set_link up=False; index 0 used mgmt_tap and was NOT pinned down
    set_link_names = [args["name"] for _sock, cmd, args in env["qmp_calls"] if cmd == "set_link"]
    assert "net0" not in set_link_names
    assert "net1" in set_link_names
    assert host_net.tap_name("lab-oob-first", 1, 0) not in env["taps"]
    assert rt["mgmt_tap_name"] in env["taps"]

    # Phase-2 reconciler skips index 0
    env["qmp_calls"].clear()
    monkeypatch.setattr(host_net, "link_state", lambda t: (t in env["taps"], env["tap_masters"].get(t), True))
    summary = svc.reconcile_qemu_node_links("lab-oob-first", lab, lab["nodes"]["1"])
    assert [item["interface_index"] for item in summary["pinned_down"]] == [1]

    # Hotplug on mgmt_nic_index=0 is rejected
    with pytest.raises(NodeRuntimeError, match="Interface 0 is reserved for out-of-band management"):
        svc.attach_qemu_interface("lab-oob-first", 1, network_id=1, interface_index=0)


def test_docker_oob_first_interface_naming_and_attach_protection(monkeypatch, patched_settings):
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "inst-doc")
    monkeypatch.setattr(host_net, "sandbox_mode", lambda: False)
    bridges: set[str] = set()
    guard_calls: list[str] = []
    renames: list[tuple[int, str, str]] = []
    addrs: list[tuple[int, str, str]] = []
    ups: list[tuple[int, str]] = []
    monkeypatch.setattr(host_net, "bridge_exists", lambda b: b in bridges)
    monkeypatch.setattr(host_net, "bridge_add", lambda b: bridges.add(b))
    monkeypatch.setattr(host_net, "link_up", lambda _iface: None)
    monkeypatch.setattr(host_net, "bridge_addr_add", lambda _b, _c: None)
    monkeypatch.setattr(host_net, "bridge_guard_apply", lambda b: guard_calls.append(b))
    monkeypatch.setattr(host_net, "list_ipv4_addrs", lambda: [("eth0", "10.0.0.1/24")])
    monkeypatch.setattr(host_net, "veth_pair_add", lambda _h, _p: None)
    monkeypatch.setattr(host_net, "link_master_any", lambda _h, _b, driver=None: None)
    monkeypatch.setattr(host_net, "link_netns", lambda _p, _pid: None)
    monkeypatch.setattr(host_net, "link_set_name_in_netns", lambda pid, old, new: renames.append((pid, old, new)))
    monkeypatch.setattr(host_net, "addr_add_in_netns", lambda pid, iface, cidr: addrs.append((pid, iface, cidr)))
    monkeypatch.setattr(host_net, "addr_up_in_netns", lambda pid, iface: ups.append((pid, iface)))
    monkeypatch.setattr(host_net, "console_proxy_start", lambda **_kw: 9001)
    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", staticmethod(lambda _b: "docker"))
    monkeypatch.setattr(NodeRuntimeService, "_docker_container_running_by_name", lambda self, _b, _n: None)
    monkeypatch.setattr(NodeRuntimeService, "_docker_container_pid", lambda self, _b, _n: 4321)
    monkeypatch.setattr(NodeRuntimeService, "_is_docker_running", lambda self, _rt: True)
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        lambda cmd, **_kw: SimpleNamespace(returncode=0, stdout="cid-1\n" if "run" in cmd else "", stderr=""),
    )
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda pid: SimpleNamespace(create_time=lambda: 50.0, cpu_percent=lambda interval=0.0: 0, memory_info=lambda: SimpleNamespace(rss=0)),
    )
    svc = NodeRuntimeService()
    lab = {
        "schema": 2,
        "id": "lab-doc-oob",
        "nodes": {
            "1": {
                "id": 1, "name": "D1", "type": "docker", "image": "alpine:latest",
                "console": "telnet", "cpu": 1, "ram": 256, "ethernet": 2,
                "extras": {"mgmt_access": "true", "mgmt_nic_position": "first"},
                "interfaces": [{"index": 0, "name": "eth0"}, {"index": 1, "name": "eth1"}],
            }
        },
        "networks": {},
        "links": [],
    }
    rt = svc.start_node(lab, 1)
    assert rt["mgmt"]["iface"] == "eth0"
    assert rt["mgmt_nic_index"] == 0
    assert isinstance(rt.get("started_at"), float)
    assert (4321, host_net.mgmt_veth_peer_name("lab-doc-oob", 1), "eth0") in renames
    assert any(iface == "eth0" for _p, iface, _c in addrs)
    assert (4321, "eth0") in ups
    assert len(guard_calls) == 1
    with pytest.raises(NodeRuntimeError, match="Interface 0 is reserved for out-of-band management"):
        svc.attach_docker_interface("lab-doc-oob", 1, network_id=1, interface_index=0)


@pytest.mark.asyncio
async def test_oob_three_point_link_conflicts_409_and_400(monkeypatch, patched_settings):
    import json
    from httpx import ASGITransport, AsyncClient
    from app.dependencies import get_current_user
    from app.main import app

    lab_data = {
        "schema": 2,
        "id": "lab-conflict",
        "meta": {"name": "conflict"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1, "name": "R1", "type": "qemu", "template": "linux",
                "image": "linux", "console": "telnet", "cpu": 1, "ram": 512, "ethernet": 2,
                "extras": {"mgmt_access": "true", "mgmt_nic_position": "first"},
                "interfaces": [
                    {"index": 0, "name": "eth0", "planned_mac": None, "port_position": None, "network_id": 0},
                    {"index": 1, "name": "eth1", "planned_mac": None, "port_position": None, "network_id": 0},
                ],
            },
            "2": {
                "id": 2, "name": "R2", "type": "qemu", "template": "linux",
                "image": "linux", "console": "telnet", "cpu": 1, "ram": 512, "ethernet": 2,
                "extras": {"mgmt_access": "false"},
                "interfaces": [
                    {"index": 0, "name": "eth0", "planned_mac": None, "port_position": None, "network_id": 0},
                    {"index": 1, "name": "eth1", "planned_mac": None, "port_position": None, "network_id": 0},
                ],
            },
        },
        "networks": {"1": {"id": 1, "name": "Net1", "type": "linux_bridge", "visibility": True, "implicit": False, "config": {}}},
        "links": [
            {"id": "lnk_1", "from": {"node_id": 2, "interface_index": 1}, "to": {"network_id": 1}},
        ],
    }
    lab_path = patched_settings.LABS_DIR / "conflict.json"
    lab_path.write_text(json.dumps(lab_data))
    monkeypatch.setattr("app.routers.labs.get_settings", lambda: patched_settings)
    monkeypatch.setattr("app.routers.links.LabService.read_lab_json_static", staticmethod(lambda p: json.loads((patched_settings.LABS_DIR / p).read_text())))
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(username="admin", role="admin", html5=True, folder="/")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            # 1) POST /links targeting reserved OOB interface -> 409
            resp_link = await client.post(
                "/api/labs/conflict.json/links",
                json={"from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 1}},
            )
            assert resp_link.status_code == 409
            assert "Interface 0 is reserved for out-of-band management (mgmt)" in resp_link.json()["message"]

            # 2) PUT /nodes/2 moving mgmt to already-linked interface 1 -> 409
            resp_update = await client.put(
                "/api/labs/conflict.json/nodes/2",
                json={"extras": {"mgmt_access": "true", "mgmt_nic_position": "manual", "mgmt_nic_index": 1}},
            )
            assert resp_update.status_code == 409
            assert "Interface 1 is reserved for out-of-band management (mgmt)" in resp_update.json()["message"]
    finally:
        app.dependency_overrides.clear()

    # 3) NodeRuntimeService pre-start validation rejects conflicting hand-edited lab.json with NodeRuntimeError (-> 400)
    monkeypatch.setattr(host_net, "sandbox_mode", lambda: False)
    bad_lab = {
        **lab_data,
        "links": [{"id": "lnk_bad", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 1}}],
    }
    with pytest.raises(NodeRuntimeError, match="Interface 0 is reserved for out-of-band management"):
        NodeRuntimeService().start_node(bad_lab, 1)


def test_cross_type_mgmt_ip_collision_avoidance_and_lab_cleanup(monkeypatch, patched_settings):
    _seed_qemu_node_image(patched_settings)
    _write_q35_template(patched_settings, "q35c", max_nics=4)
    env = _mock_qemu_start_env(monkeypatch, patched_settings)
    svc = NodeRuntimeService()
    # Seed an active Docker OOB node on node_id=1 holding .2
    mgmt_bridge = host_net.mgmt_bridge_name("lab-cross")
    env["bridges"].add(mgmt_bridge)
    svc._registry[svc._key("lab-cross", 1)] = {
        "lab_id": "lab-cross",
        "node_id": 1,
        "kind": "docker",
        "container_name": "nova-ve-labcross-1",
        "mgmt": {"iface": "mgmt0", "bridge_name": mgmt_bridge, "ip": "172.16.42.2", "container_ip": "172.16.42.2/24"},
    }
    monkeypatch.setattr(host_net, "list_ipv4_addrs", lambda: [(mgmt_bridge, "172.16.42.1/24")])
    monkeypatch.setattr(svc, "_is_runtime_alive", lambda rec: True)

    # QEMU node_id=251 also folds to octet 2 ((251-1)%250 + 2 == 2), so it must probe next free octet .3
    lab = {
        "schema": 2,
        "id": "lab-cross",
        "nodes": {
            "251": {
                "id": 251, "name": "Q251", "type": "qemu", "template": "q35c",
                "image": "router-img", "console": "telnet", "cpu": 1, "ram": 512, "ethernet": 1,
                "extras": {"mgmt_access": "true", "mgmt_nic_position": "last"},
            }
        },
        "networks": {},
        "links": [],
    }
    rt = svc.start_node(lab, 251)
    assert rt["mgmt"]["ip"] == "172.16.42.3"

    # Lab cleanup stops dnsmasq, deletes mgmt bridge, and removes bridge-guard
    from app.services.lab_service import _cleanup_lab_network_runtime

    deleted_bridges: list[str] = []
    removed_guards: list[str] = []
    monkeypatch.setattr(host_net, "bridge_del", lambda b: deleted_bridges.append(b))
    monkeypatch.setattr(host_net, "bridge_guard_remove", lambda b: removed_guards.append(b))
    _cleanup_lab_network_runtime(lab, "cross.json")
    assert env["dnsmasq_stops"][-1] == mgmt_bridge
    assert deleted_bridges == [mgmt_bridge]
    assert removed_guards == [mgmt_bridge]


def test_sweep_node_host_ifaces_does_not_touch_other_node_prefixes(monkeypatch):
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "inst-1")
    d1_i0 = host_net.tap_name("lab-prefix", 1, 0)
    d1_mt = host_net.mgmt_tap_name("lab-prefix", 1)
    d1_mth = host_net.mgmt_veth_host_name("lab-prefix", 1)
    d10_i0 = host_net.tap_name("lab-prefix", 10, 0)
    d12_mt = host_net.mgmt_tap_name("lab-prefix", 12)
    d100_i0h = host_net.veth_host_name("lab-prefix", 100, 0)

    monkeypatch.setattr(
        host_net,
        "_run",
        lambda argv: SimpleNamespace(
            returncode=0,
            stdout="\n".join(
                f"{idx}: {name}: <>"
                for idx, name in enumerate([d1_i0, d1_mt, d1_mth, d10_i0, d12_mt, d100_i0h], 1)
            ),
            stderr="",
        ) if "-o" in argv else SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    deleted: list[str] = []
    monkeypatch.setattr(host_net, "try_link_del", lambda name: deleted.append(name))

    removed = host_net.sweep_node_host_ifaces("lab-prefix", 1)
    assert set(removed) == {d1_i0, d1_mt, d1_mth}
    assert set(deleted) == {d1_i0, d1_mt, d1_mth}
    assert d10_i0 not in deleted
    assert d12_mt not in deleted
    assert d100_i0h not in deleted


def test_mgmt_address_available_checks_orphans_for_both_types_and_allows_tracked_probe(
    monkeypatch, patched_settings
):
    _seed_qemu_node_image(patched_settings)
    _write_q35_template(patched_settings, "q35m", max_nics=4)
    env = _mock_qemu_start_env(monkeypatch, patched_settings)
    svc = NodeRuntimeService()
    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", staticmethod(lambda _b: "docker"))
    # Untracked orphan container on node_id=1 (folds to .2)
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        lambda cmd, **_kw: (
            SimpleNamespace(returncode=0, stdout=f"{svc._container_name('lab-probe', 1)}\n", stderr="")
            if "ps" in cmd
            else SimpleNamespace(returncode=0, stdout="", stderr="")
        ),
    )
    lab_qemu = {
        "schema": 2,
        "id": "lab-probe",
        "nodes": {
            "251": {
                "id": 251, "name": "Q251", "type": "qemu", "template": "q35m",
                "image": "router-img", "console": "telnet", "cpu": 1, "ram": 512, "ethernet": 1,
                "extras": {"mgmt_access": "true", "mgmt_nic_position": "last"},
            }
        },
        "networks": {},
        "links": [],
    }
    # (a) & (c): QEMU OOB start checks docker ps orphans and rejects untracked orphan on same octet
    with pytest.raises(NodeRuntimeError, match="management address"):
        svc.start_node(lab_qemu, 251)

    # (b): When node 1 IS tracked in self._registry, node 251 probes .3 cleanly without raising
    mgmt_bridge = host_net.mgmt_bridge_name("lab-probe")
    env["bridges"].add(mgmt_bridge)
    monkeypatch.setattr(host_net, "list_ipv4_addrs", lambda: [(mgmt_bridge, "172.16.42.1/24")])
    svc._registry[svc._key("lab-probe", 1)] = {
        "lab_id": "lab-probe",
        "node_id": 1,
        "kind": "docker",
        "container_name": svc._container_name("lab-probe", 1),
        "mgmt": {"iface": "mgmt0", "bridge_name": mgmt_bridge, "ip": "172.16.42.2", "container_ip": "172.16.42.2/24"},
    }
    monkeypatch.setattr(svc, "_is_runtime_alive", lambda _rec: True)
    rt = svc.start_node(lab_qemu, 251)
    assert rt["mgmt"]["ip"] == "172.16.42.3"


def test_qemu_oob_start_rolls_back_on_dnsmasq_sync_failure(monkeypatch, patched_settings):
    _seed_qemu_node_image(patched_settings)
    _write_q35_template(patched_settings, "q35rb", max_nics=4)
    env = _mock_qemu_start_env(monkeypatch, patched_settings)
    monkeypatch.setattr(
        host_net,
        "dnsmasq_start_isolated",
        lambda *_a, **_kw: (_ for _ in ()).throw(host_net.HostNetUnknown("dnsmasq failed")),
    )
    killed: list[int] = []
    monkeypatch.setattr("app.services.node_runtime_service.os.killpg", lambda pid, _sig: killed.append(pid))
    svc = NodeRuntimeService()
    lab = {
        "schema": 2,
        "id": "lab-rb",
        "nodes": {
            "1": {
                "id": 1, "name": "R1", "type": "qemu", "template": "q35rb",
                "image": "router-img", "console": "telnet", "cpu": 1, "ram": 512, "ethernet": 1,
                "extras": {"mgmt_access": "true", "mgmt_nic_position": "last"},
            }
        },
        "networks": {},
        "links": [],
    }
    with pytest.raises(NodeRuntimeError, match="Failed to configure management DHCP"):
        svc.start_node(lab, 1)
    assert killed, "QEMU process group must be terminated on dnsmasq failure"
    assert env["taps"] == set(), "QEMU mgmt/business TAPs must be swept on dnsmasq failure"
    assert svc._runtime_record("lab-rb", 1, include_stopped=True) is None


def test_ensure_lab_mgmt_bridge_applies_guard_before_address_and_cleans_absent_bridge(
    monkeypatch, patched_settings
):
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "inst-guard")
    order: list[tuple] = []
    monkeypatch.setattr(host_net, "bridge_exists", lambda _b: False)
    monkeypatch.setattr(host_net, "list_ipv4_addrs", lambda: [("eth0", "10.0.0.1/24")])
    monkeypatch.setattr(host_net, "bridge_add", lambda b: order.append(("bridge_add", b)))
    monkeypatch.setattr(host_net, "bridge_guard_apply", lambda b: order.append(("bridge_guard_apply", b)))
    monkeypatch.setattr(host_net, "link_up", lambda b: order.append(("link_up", b)))
    monkeypatch.setattr(host_net, "bridge_addr_add", lambda b, c: order.append(("bridge_addr_add", b, c)))

    svc = NodeRuntimeService()
    res = svc._ensure_lab_mgmt_bridge("lab-order", 1, {"id": "lab-order"})
    b = res["bridge_name"]
    assert [op[0] for op in order] == ["bridge_add", "bridge_guard_apply", "link_up", "bridge_addr_add"]

    # lab cleanup stops dnsmasq and drops bridge guard even if bridge_del reports HostNetEINVAL (already absent)
    from app.services.lab_service import _cleanup_lab_network_runtime

    cleanup_ops: list[tuple] = []
    monkeypatch.setattr(host_net, "bridge_exists", lambda br: br == b)
    monkeypatch.setattr(host_net, "dnsmasq_stop", lambda br: cleanup_ops.append(("dnsmasq_stop", br)))
    monkeypatch.setattr(
        host_net,
        "bridge_del",
        lambda br: (cleanup_ops.append(("bridge_del", br)), (_ for _ in ()).throw(host_net.HostNetEINVAL("absent")))[1],
    )
    monkeypatch.setattr(host_net, "bridge_guard_remove", lambda br: cleanup_ops.append(("bridge_guard_remove", br)))
    _cleanup_lab_network_runtime({"id": "lab-order", "networks": {}}, "order.json")
    assert cleanup_ops == [
        ("dnsmasq_stop", b),
        ("bridge_del", b),
        ("bridge_guard_remove", b),
    ]


def test_reconcile_phase3_and_qemu_attachments_skip_mgmt_nic_index(monkeypatch, patched_settings):
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "inst-p3")
    svc = NodeRuntimeService()
    lab = {
        "schema": 2,
        "id": "lab-p3",
        "nodes": {
            "1": {
                "id": 1, "name": "R1", "type": "qemu", "ethernet": 2,
                "extras": {"mgmt_access": "true", "mgmt_nic_position": "first"},
                "interfaces": [
                    {"index": 0, "name": "eth0", "network_id": 1},
                    {"index": 1, "name": "eth1", "network_id": 0},
                ],
            }
        },
        "networks": {"1": {"id": 1, "name": "n1", "type": "linux_bridge", "runtime": {"bridge_name": "nove0000n1"}}},
        "links": [],
    }
    assert svc._qemu_attachments(lab, lab["nodes"]["1"]) == []

    # Seed a stale boot_nic attachment on mgmt_nic_index=0 and verify reconciliation skips it
    svc._registry[svc._key("lab-p3", 1)] = {
        "lab_id": "lab-p3",
        "node_id": 1,
        "kind": "qemu",
        "boot_ethernet": 2,
        "mgmt_nic_index": 0,
        "qmp_socket": "/tmp/nonexistent-p3.sock",
        "interface_attachments": [
            {"interface_index": 0, "network_id": 1, "bridge_name": "nove0000mg", "tap_name": "nve0000d1mt", "boot_nic": True},
        ],
    }
    svc._is_runtime_alive = lambda _r: True  # type: ignore[assignment]
    qmp_calls: list[tuple] = []
    svc._qmp_command = lambda sock, cmd, args=None: qmp_calls.append((cmd, args)) or {"return": {}}  # type: ignore[assignment]
    monkeypatch.setattr(host_net, "link_state", lambda _t: (False, None, False))
    summary = svc.reconcile_qemu_node_links("lab-p3", lab, lab["nodes"]["1"])
    assert summary["removed"] == []
    assert all((args or {}).get("name") != "net0" for _cmd, args in qmp_calls)


def test_docker_reconcile_and_start_preserve_started_at_and_mgmt_ip(monkeypatch, patched_settings):
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "inst-rec")
    svc = NodeRuntimeService()
    mgmt_bridge = host_net.mgmt_bridge_name("lab-rec")
    monkeypatch.setattr(host_net, "list_ipv4_addrs", lambda: [(mgmt_bridge, "172.16.77.1/24")])
    monkeypatch.setattr(host_net, "console_proxy_start", lambda **_kw: 9123)
    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", staticmethod(lambda _b: "docker"))
    monkeypatch.setattr(svc, "_is_docker_running", lambda _rt: True)
    monkeypatch.setattr(svc, "_docker_container_running_by_name", lambda _b, _n: True)
    monkeypatch.setattr(svc, "docker_network_state", lambda _l, _n: {"network_mode": "none", "pid": 4242})
    monkeypatch.setattr(svc, "_docker_container_id", lambda _b, _n: "cid-rec")
    monkeypatch.setattr(svc, "_docker_state_quota_resources", lambda _s, _n: (None, None))
    monkeypatch.setattr(
        "app.services.node_runtime_service.psutil.Process",
        lambda _pid: SimpleNamespace(create_time=lambda: 99.0),
    )
    lab = {
        "schema": 2,
        "id": "lab-rec",
        "nodes": {
            "1": {
                "id": 1, "name": "D1", "type": "docker", "image": "alpine:latest",
                "console": "telnet", "cpu": 1, "ram": 256, "ethernet": 1,
                "extras": {"mgmt_access": "true", "mgmt_nic_position": "last"},
                "interfaces": [{"index": 0, "name": "eth0"}],
            }
        },
        "networks": {},
        "links": [],
    }
    rt = svc._reconcile_docker_node_runtime(lab, lab["nodes"]["1"])
    assert rt is not None
    assert rt["mgmt"]["gateway_cidr"] == "172.16.77.1/24"
    assert rt["mgmt"]["container_ip"] == "172.16.77.2/24"
    assert isinstance(rt.get("started_at"), float)
    import ipaddress
    assert svc._active_mgmt_octets_locked("lab-rec", 251, ipaddress.ip_network("172.16.77.0/24")) == {2}


def test_qemu_attachments_does_not_skip_mgmt_for_iol_or_dynamips_and_check_releases_lock(
    monkeypatch, patched_settings
):
    monkeypatch.setattr(host_net, "get_instance_id", lambda: "inst-iol")
    svc = NodeRuntimeService()
    for node_type in ("iol", "dynamips"):
        lab = {
            "schema": 2,
            "id": f"lab-{node_type}",
            "nodes": {
                "1": {
                    "id": 1, "name": "N1", "type": node_type, "ethernet": 1,
                    "extras": {"mgmt_access": "true", "mgmt_nic_position": "first"},
                    "interfaces": [{"index": 0, "name": "e0/0", "network_id": 1}],
                }
            },
            "networks": {"1": {"id": 1, "name": "n1", "type": "linux_bridge", "runtime": {"bridge_name": "nove0000n1"}}},
            "links": [],
        }
        atts = svc._qemu_attachments(lab, lab["nodes"]["1"])
        assert len(atts) == 1 and atts[0]["interface_index"] == 0

    # Verify _check_mgmt_address_available does not hold self._lock while calling _is_runtime_alive
    svc._registry[svc._key("lab-lock", 1)] = {
        "lab_id": "lab-lock",
        "node_id": 1,
        "kind": "docker",
        "container_name": svc._container_name("lab-lock", 1),
        "mgmt": {"iface": "mgmt0", "bridge_name": "nove0000mg", "container_ip": "172.16.42.2/24"},
    }
    monkeypatch.setattr(NodeRuntimeService, "_resolve_binary", staticmethod(lambda _b: "docker"))
    monkeypatch.setattr(
        "app.services.node_runtime_service.subprocess.run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    lock_was_free: list[bool] = []

    def check_lock(_rec):
        acquired = svc._lock.acquire(blocking=False)
        lock_was_free.append(acquired)
        if acquired:
            svc._lock.release()
        return True

    monkeypatch.setattr(svc, "_is_runtime_alive", check_lock)
    svc._check_mgmt_address_available("lab-lock", 2)
    assert lock_was_free == [True]


@pytest.mark.asyncio
async def test_update_node_rejects_oob_conflict_on_legacy_interface_network_id(
    monkeypatch, patched_settings
):
    from app.routers import labs
    from app.schemas.node import NodeUpdate

    lab_path = patched_settings.LABS_DIR / "oob-legacy.json"
    lab_path.write_text(
        """{
  "schema": 2,
  "id": "oob-legacy",
  "meta": {"name": "oob-legacy"},
  "viewport": {"x": 0, "y": 0, "zoom": 1.0},
  "nodes": {
    "1": {
      "id": 1,
      "name": "R1",
      "type": "qemu",
      "template": "vyos",
      "image": "vyos-img",
      "cpu": 1,
      "ram": 512,
      "ethernet": 2,
      "console": "telnet",
      "delay": 0,
      "extras": {},
      "icon": "Router.png",
      "left": 0,
      "top": 0,
      "interfaces": [
        {"index": 0, "name": "eth0", "network_id": 5},
        {"index": 1, "name": "eth1", "network_id": 0}
      ]
    }
  },
  "networks": {"5": {"id": 5, "name": "Net5", "type": "linux_bridge"}},
  "links": [],
  "defaults": {"link_style": "orthogonal"}
}"""
    )
    monkeypatch.setattr("app.routers.labs._node_is_running", lambda *_a: False)
    monkeypatch.setattr("app.services.lab_service._derive_legacy_interface_network_ids", lambda _d: None)
    resp = await labs.update_node(
        "oob-legacy.json",
        1,
        NodeUpdate(extras={"mgmt_access": "true", "mgmt_nic_position": "first"}),
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )
    assert getattr(resp, "status_code", None) == 409


def test_qemu_oob_static_dual_concurrent_same_ip_isolated_and_rollback_and_stop(
    monkeypatch, patched_settings
):
    _seed_qemu_node_image(patched_settings)
    _write_q35_template(patched_settings, "q35fad", max_nics=4)
    env = _mock_qemu_start_env(monkeypatch, patched_settings)
    setup_calls: list[dict] = []
    cleanup_calls: list[tuple[str, str, str]] = []
    proxy_starts: list[dict] = []
    proxy_stops: list[int] = []
    registered_pids: list[int] = []
    unregistered_pids: list[int] = []

    monkeypatch.setattr(host_net, "oob_netns_setup", lambda ns, bridge, hv, pv, wp, **kw: setup_calls.append({"ns": ns, "bridge": bridge, "hv": hv, "pv": pv, "wp": wp, **kw}) or 0)
    monkeypatch.setattr(host_net, "oob_netns_cleanup", lambda ns, bridge, hv: cleanup_calls.append((ns, bridge, hv)))
    monkeypatch.setattr(host_net, "console_proxy_start", lambda **kw: proxy_starts.append(dict(kw)) or (7100 + len(proxy_starts)))
    monkeypatch.setattr(host_net, "console_proxy_stop", lambda pid: proxy_stops.append(pid))
    monkeypatch.setattr(NodeRuntimeService, "_port_available", staticmethod(lambda *a, **kw: True))
    monkeypatch.setattr("app.services.node_runtime_service.runtime_pids.register", lambda pid, *_a: registered_pids.append(pid))
    monkeypatch.setattr("app.services.node_runtime_service.runtime_pids.unregister", lambda pid: unregistered_pids.append(pid))

    svc = NodeRuntimeService()
    lab = {
        "schema": 2,
        "id": "lab-dual-static",
        "nodes": {
            "1": {
                "id": 1, "name": "FAD1", "type": "qemu", "template": "q35fad",
                "image": "router-img", "console": "telnet", "second_console": "https",
                "cpu": 1, "ram": 512, "ethernet": 2,
                "extras": {
                    "mgmt_access": "true",
                    "mgmt_nic_position": "first",
                    "mgmt_mode": "static",
                    "mgmt_static_cidr": "192.168.1.99/24",
                },
            },
            "2": {
                "id": 2, "name": "FAD2", "type": "qemu", "template": "q35fad",
                "image": "router-img", "console": "telnet", "second_console": "https",
                "cpu": 1, "ram": 512, "ethernet": 2,
                "extras": {
                    "mgmt_access": "true",
                    "mgmt_nic_position": "first",
                    "mgmt_mode": "static",
                    "mgmt_static_cidr": "192.168.1.99/24",
                },
            },
        },
        "networks": {},
        "links": [],
    }

    rt1 = svc.start_node(lab, 1)
    rt2 = svc.start_node(lab, 2)

    assert rt1["mgmt"]["mode"] == "static"
    assert rt2["mgmt"]["mode"] == "static"
    assert rt1["mgmt"]["ip"] == "192.168.1.99"
    assert rt2["mgmt"]["ip"] == "192.168.1.99"
    assert rt1["mgmt"]["host_cidr"] == "192.168.1.1/24"
    assert rt2["mgmt"]["host_cidr"] == "192.168.1.1/24"
    assert rt1["mgmt"]["bridge_name"] != rt2["mgmt"]["bridge_name"]
    assert rt1["mgmt"]["netns"] != rt2["mgmt"]["netns"]
    assert host_net.mgmt_bridge_name("lab-dual-static") not in env["bridges"]
    assert env["dnsmasq_calls"] == []
    assert env["dnsmasq_stops"] == []
    assert len(setup_calls) == 2
    assert setup_calls[0]["host_cidr"] == "192.168.1.1/24"
    assert setup_calls[0]["dhcp_client"] is False
    assert setup_calls[0].get("mac") != rt1["mgmt"]["mac"]
    assert len(proxy_starts) == 2
    assert proxy_starts[0]["oob_netns"] == rt1["mgmt"]["netns"]
    assert proxy_starts[0]["target_ip"] == "192.168.1.99"
    assert proxy_starts[0]["bind_bridge"] is None
    assert proxy_starts[0]["lease_mode"] is False

    # Stop does not sync dnsmasq and cleans up per-node netns
    svc.stop_node(lab, 1)
    assert env["dnsmasq_calls"] == []
    assert env["dnsmasq_stops"] == []
    assert (rt1["mgmt"]["netns"], rt1["mgmt"]["bridge_name"], rt1["mgmt"]["host_veth"]) in cleanup_calls

    # Rollback on oob_netns_setup failure kills QEMU, unregisters PID, cleans up OOB netns and TAPs
    killed: list[int] = []
    monkeypatch.setattr("app.services.node_runtime_service.os.killpg", lambda pid, _sig: killed.append(pid))
    monkeypatch.setattr(
        host_net,
        "oob_netns_setup",
        lambda *_a, **_kw: (_ for _ in ()).throw(host_net.HostNetError("netns setup failed")),
    )
    with pytest.raises(NodeRuntimeError, match="netns"):
        svc.start_node(lab, 1)
    assert killed
    assert unregistered_pids[-1] == killed[-1]
    assert any(c[0] == rt1["mgmt"]["netns"] for c in cleanup_calls)
    assert rt1["mgmt_tap_name"] not in env["taps"]

    # Rollback falls back to _rollback_oob_glue_bridge if oob_netns_cleanup raises
    env["bridges"].discard(rt1["mgmt"]["bridge_name"])
    cleanup_calls.clear()
    killed.clear()
    deleted_bridges: list[str] = []
    removed_guards: list[str] = []
    monkeypatch.setattr(host_net, "try_bridge_del", lambda b: deleted_bridges.append(b))
    monkeypatch.setattr(host_net, "bridge_guard_remove", lambda b: removed_guards.append(b))
    monkeypatch.setattr(
        host_net,
        "oob_netns_cleanup",
        lambda *_a, **_kw: (_ for _ in ()).throw(host_net.HostNetError("cleanup failed")),
    )
    with pytest.raises(NodeRuntimeError, match="netns"):
        svc.start_node(lab, 1)
    assert deleted_bridges == [rt1["mgmt"]["bridge_name"]]
    assert removed_guards == [rt1["mgmt"]["bridge_name"]]
    monkeypatch.setattr(host_net, "oob_netns_cleanup", lambda ns, bridge, hv: cleanup_calls.append((ns, bridge, hv)))
    # Rollback on console_proxy_start failure also calls oob_netns_cleanup
    cleanup_calls.clear()
    killed.clear()
    monkeypatch.setattr(host_net, "oob_netns_setup", lambda *_a, **_kw: 0)
    monkeypatch.setattr(
        host_net,
        "console_proxy_start",
        lambda **_kw: (_ for _ in ()).throw(host_net.HostNetError("proxy failed")),
    )
    with pytest.raises(NodeRuntimeError, match="proxy failed"):
        svc.start_node(lab, 1)
    assert killed
    assert any(c[0] == rt1["mgmt"]["netns"] for c in cleanup_calls)


def test_qemu_oob_dhcp_server_and_mixed_mode_lab(monkeypatch, patched_settings, tmp_path):
    _seed_qemu_node_image(patched_settings)
    _write_q35_template(patched_settings, "q35mix", max_nics=4)
    env = _mock_qemu_start_env(monkeypatch, patched_settings)
    lease_root = tmp_path / "oob-leases"
    lease_root.mkdir()
    monkeypatch.setenv("NOVA_VE_OOB_LEASE_ROOT", str(lease_root))

    setup_calls: list[dict] = []
    cleanup_calls: list[tuple[str, str, str]] = []
    proxy_starts: list[dict] = []
    monkeypatch.setattr(host_net, "oob_netns_setup", lambda ns, bridge, hv, pv, wp, **kw: setup_calls.append({"ns": ns, "bridge": bridge, "hv": hv, "pv": pv, "wp": wp, **kw}) or 9901)
    monkeypatch.setattr(host_net, "oob_netns_cleanup", lambda ns, bridge, hv: cleanup_calls.append((ns, bridge, hv)))
    monkeypatch.setattr(host_net, "console_proxy_start", lambda **kw: proxy_starts.append(dict(kw)) or (7200 + len(proxy_starts)))
    monkeypatch.setattr(host_net, "console_proxy_stop", lambda _pid: None)
    monkeypatch.setattr(NodeRuntimeService, "_port_available", staticmethod(lambda *a, **kw: True))
    monkeypatch.setattr("app.services.node_runtime_service.runtime_pids.register", lambda *_a: None)
    monkeypatch.setattr("app.services.node_runtime_service.runtime_pids.unregister", lambda *_a: None)

    svc = NodeRuntimeService()
    lab = {
        "schema": 2,
        "id": "lab-mixed-oob",
        "nodes": {
            "1": {
                "id": 1, "name": "C1", "type": "qemu", "template": "q35mix",
                "image": "router-img", "console": "telnet", "cpu": 1, "ram": 512, "ethernet": 1,
                "extras": {"mgmt_access": "true", "mgmt_nic_position": "first", "mgmt_mode": "dhcp_client"},
            },
            "2": {
                "id": 2, "name": "S1", "type": "qemu", "template": "q35mix",
                "image": "router-img", "console": "telnet", "second_console": "https",
                "cpu": 1, "ram": 512, "ethernet": 1,
                "extras": {
                    "mgmt_access": "true",
                    "mgmt_nic_position": "first",
                    "mgmt_mode": "static",
                    "mgmt_static_cidr": "192.168.10.99/24",
                },
            },
            "3": {
                "id": 3, "name": "D1", "type": "qemu", "template": "q35mix",
                "image": "router-img", "console": "telnet", "second_console": "https",
                "cpu": 1, "ram": 512, "ethernet": 1,
                "extras": {
                    "mgmt_access": "true",
                    "mgmt_nic_position": "first",
                    "mgmt_mode": "dhcp_server",
                    "mgmt_dhcp_target": "gateway",
                },
            },
        },
        "networks": {},
        "links": [],
    }

    rt_client = svc.start_node(lab, 1)
    rt_static = svc.start_node(lab, 2)
    rt_dhcp = svc.start_node(lab, 3)

    assert len(env["dnsmasq_calls"]) == 1
    assert env["dnsmasq_calls"][0][4] == [(rt_client["mgmt"]["mac"], rt_client["mgmt"]["ip"])]
    assert rt_dhcp["mgmt"]["mode"] == "dhcp_server"
    assert rt_dhcp["mgmt"]["dhcp_client_pid"] == 9901
    assert setup_calls[-1]["dhcp_client"] is True
    assert setup_calls[-1]["dhcp_target"] == "gateway"
    assert proxy_starts[-1]["lease_mode"] is True
    assert proxy_starts[-1]["target_ip"] is None

    lease_file = host_net.oob_lease_path("lab-mixed-oob", 3)
    for status, target_ip, error in (
        ("discovering", None, ""),
        ("missing_target", None, "No Router/Server IP in DHCPACK"),
        ("bound", "10.88.1.1", ""),
        ("expired", None, "Lease expired"),
    ):
        import json as _json
        lease_file.write_text(_json.dumps({
            "status": status,
            "client_ip": "10.88.1.50" if status != "discovering" else None,
            "prefixlen": 24,
            "router_ip": target_ip,
            "server_ip": "10.88.1.1" if status != "discovering" else None,
            "target_ip": target_ip,
            "error": error,
        }))
        enriched = svc.enrich_node("lab-mixed-oob", 3, lab["nodes"]["3"])
        mgmt_view = enriched["runtime"]["mgmt"]
        assert mgmt_view["mode"] == "dhcp_server"
        assert mgmt_view["lease_status"] == status
        if status == "bound":
            assert mgmt_view["ip"] == "10.88.1.1"
            assert enriched["runtime"]["port_forwards"][0]["target_ip"] == "10.88.1.1"
        else:
            assert "ip" not in mgmt_view
            assert enriched["runtime"]["port_forwards"][0]["target_ip"] == ""

    # Stopping static/dhcp_server does not touch dnsmasq; stopping dhcp_client stops dnsmasq cleanly
    svc.stop_node(lab, 2)
    svc.stop_node(lab, 3)
    assert len(env["dnsmasq_calls"]) == 1
    assert env["dnsmasq_stops"] == []
    svc.stop_node(lab, 1)
    assert env["dnsmasq_stops"] == [rt_client["mgmt"]["bridge_name"]]


def test_static_oob_node_does_not_reserve_octet_on_shared_dhcp_client_bridge(
    monkeypatch, patched_settings
):
    import ipaddress

    _seed_qemu_node_image(patched_settings)
    _write_q35_template(patched_settings, "q35oct", max_nics=4)
    env = _mock_qemu_start_env(monkeypatch, patched_settings)
    monkeypatch.setattr(host_net, "oob_netns_setup", lambda *_a, **_kw: 0)
    monkeypatch.setattr(host_net, "oob_netns_cleanup", lambda *_a, **_kw: None)
    monkeypatch.setattr(host_net, "console_proxy_start", lambda **_kw: 7300)
    monkeypatch.setattr(host_net, "console_proxy_stop", lambda _pid: None)
    monkeypatch.setattr(NodeRuntimeService, "_port_available", staticmethod(lambda *a, **kw: True))
    monkeypatch.setattr("app.services.node_runtime_service.runtime_pids.register", lambda *_a: None)
    monkeypatch.setattr("app.services.node_runtime_service.runtime_pids.unregister", lambda *_a: None)

    svc = NodeRuntimeService()
    mgmt_bridge = host_net.mgmt_bridge_name("lab-oct")
    gw_cidr = svc._pick_mgmt_gateway_cidr("lab-oct", {"eth0": "10.0.0.1/24"}, owner=mgmt_bridge)
    gw_net = ipaddress.ip_network(gw_cidr, strict=False)
    # Static node 1 uses the exact IP (.3) that dhcp_client node 2 would prefer on nove<h>mg
    shared_octet_3 = str(gw_net.network_address + 3)
    lab = {
        "schema": 2,
        "id": "lab-oct",
        "nodes": {
            "1": {
                "id": 1, "name": "S1", "type": "qemu", "template": "q35oct",
                "image": "router-img", "console": "telnet", "cpu": 1, "ram": 512, "ethernet": 1,
                "extras": {
                    "mgmt_access": "true",
                    "mgmt_nic_position": "first",
                    "mgmt_mode": "static",
                    "mgmt_static_cidr": f"{shared_octet_3}/24",
                },
            },
            "2": {
                "id": 2, "name": "C2", "type": "qemu", "template": "q35oct",
                "image": "router-img", "console": "telnet", "cpu": 1, "ram": 512, "ethernet": 1,
                "extras": {
                    "mgmt_access": "true",
                    "mgmt_nic_position": "first",
                    "mgmt_mode": "dhcp_client",
                },
            },
        },
        "networks": {},
        "links": [],
    }
    rt_static = svc.start_node(lab, 1)
    assert rt_static["mgmt"]["ip"] == shared_octet_3
    assert svc._active_mgmt_octets_locked("lab-oct", 2, gw_net) == set()
    rt_client = svc.start_node(lab, 2)
    assert rt_client["mgmt"]["ip"] == shared_octet_3
