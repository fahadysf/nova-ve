# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""US-063 + US-064 — per-resource network API endpoints."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from httpx import ASGITransport, AsyncClient

from app.dependencies import get_current_user
from app.main import app


def _seed_lab(lab_dir, name: str = "lab.json", *, nodes: dict | None = None,
              networks: dict | None = None, links: list | None = None) -> str:
    payload = {
        "schema": 2,
        "id": name.replace(".json", ""),
        "meta": {"name": name},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": nodes or {},
        "networks": networks or {},
        "links": links or [],
        "defaults": {"link_style": "orthogonal"},
    }
    (lab_dir / name).write_text(json.dumps(payload))
    return name


def _explicit_network(net_id: int, name: str = "lan") -> dict:
    return {
        "id": net_id,
        "name": name,
        "type": "linux_bridge",
        "left": 200,
        "top": 200,
        "icon": "01-Cloud-Default.svg",
        "width": 0,
        "style": "Solid",
        "linkstyle": "Straight",
        "color": "",
        "label": "",
        "visibility": True,
        "implicit": False,
        "smart": -1,
        "config": {},
    }


def _implicit_network(net_id: int) -> dict:
    n = _explicit_network(net_id, "")
    n["implicit"] = True
    n["visibility"] = False
    n["name"] = ""
    return n


def _node(node_id: int, ethernet: int = 1) -> dict:
    return {
        "id": node_id,
        "name": f"n{node_id}",
        "type": "docker",
        "template": "docker",
        "image": "nova-ve/alpine-telnet:latest",
        "console": "telnet",
        "status": 0,
        "cpu": 1,
        "ram": 256,
        "ethernet": ethernet,
        "left": 100,
        "top": 100,
        "icon": "Server.png",
        "interfaces": [
            {"index": i, "name": f"eth{i}", "planned_mac": None, "port_position": None}
            for i in range(ethernet)
        ],
    }


@pytest.fixture()
def route_settings(tmp_path):
    labs_dir = tmp_path / "labs"
    images_dir = tmp_path / "images"
    tmp_dir = tmp_path / "tmp"
    templates_dir = tmp_path / "templates"
    for d in (labs_dir, images_dir, tmp_dir, templates_dir):
        d.mkdir()
    return SimpleNamespace(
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
        GUACAMOLE_JSON_SECRET_KEY="x" * 32,
        GUACAMOLE_PUBLIC_PATH="/html5/",
        GUACAMOLE_TARGET_HOST="host.docker.internal",
        GUACAMOLE_JSON_EXPIRE_SECONDS=300,
        GUACAMOLE_TERMINAL_FONT_NAME="Roboto Mono",
        GUACAMOLE_TERMINAL_FONT_SIZE=10,
        NAT_CLOUD_POOL="10.255.0.0/16",
    )


@pytest.fixture()
def patched_route_settings(monkeypatch, tmp_path, route_settings):
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: route_settings)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: route_settings)
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: route_settings)
    monkeypatch.setattr("app.services.html5_service.get_settings", lambda: route_settings)
    monkeypatch.setattr("app.services.guacamole_db_service.get_settings", lambda: route_settings)
    monkeypatch.setattr("app.services.link_service.get_settings", lambda: route_settings)
    monkeypatch.setattr("app.services.network_service.get_settings", lambda: route_settings)
    monkeypatch.setattr("app.routers.labs.get_settings", lambda: route_settings)
    # US-202: every network create/delete now derives a bridge name and
    # invokes the privileged helper. Provide a per-test instance_id so
    # bridge_name() works deterministically, and stub the helper so no
    # real `ip link add` runs (CI is un-privileged + would corrupt host
    # network state).
    instance_dir = tmp_path / "nova-ve-instance"
    instance_dir.mkdir()
    (instance_dir / "instance_id").write_text("test-instance-uuid")
    monkeypatch.setenv("NOVA_VE_INSTANCE_DIR", str(instance_dir))
    monkeypatch.setattr("app.services.host_net.bridge_add", lambda name: None)
    monkeypatch.setattr("app.services.host_net.bridge_del", lambda name: None)
    monkeypatch.setattr("app.services.host_net.bridge_exists", lambda name: False)
    monkeypatch.setattr("app.services.host_net.bridge_addr_add", lambda name, cidr: None)
    monkeypatch.setattr("app.services.host_net.link_up", lambda iface: None)
    monkeypatch.setattr("app.services.host_net.default_egress_iface", lambda: "eth0")
    monkeypatch.setattr("app.services.host_net.ipv4_forward_enable", lambda: None)
    monkeypatch.setattr("app.services.host_net.nat_apply", lambda bridge, cidr, egress: None)
    monkeypatch.setattr("app.services.host_net.nat_remove", lambda bridge: None)
    monkeypatch.setattr("app.services.host_net.forward_apply", lambda bridge, cidr, egress: None)
    monkeypatch.setattr("app.services.host_net.forward_remove", lambda bridge, cidr=None, egress_iface=None: None)
    monkeypatch.setattr("app.services.host_net.dnsmasq_start", lambda bridge, gateway, start, end: 4321)
    monkeypatch.setattr("app.services.host_net.dnsmasq_stop", lambda bridge: None)
    monkeypatch.setattr("app.services.host_net.list_ipv4_addrs", lambda: [])
    monkeypatch.setattr("app.services.node_runtime_service.NodeRuntimeService.docker_network_state", lambda *args, **kwargs: None)
    return route_settings


@pytest.fixture()
def auth_override():
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        username="admin", role="admin", html5=True, folder="/",
    )
    yield
    app.dependency_overrides.clear()


@pytest.fixture()
def ws_recorder(monkeypatch):
    recorded: list[tuple[str, str, dict]] = []

    async def fake_publish(lab_id, event_type, payload, rev=""):
        recorded.append((lab_id, event_type, payload))
        return SimpleNamespace(seq=len(recorded), type=event_type, rev=rev, payload=payload)

    monkeypatch.setattr("app.services.ws_hub.ws_hub.publish", fake_publish)
    return recorded


@pytest.mark.asyncio
async def test_reconcile_reports_scoped_legacy_candidates_and_inspection_failures(
    patched_route_settings, auth_override, monkeypatch,
):
    from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
    lab = _seed_lab(patched_route_settings.LABS_DIR, nodes={"1": _node(1), "2": _node(2), "3": _node(3)})
    monkeypatch.setattr("app.routers.networks.network_service.ensure_lab_bridges", lambda _path: {"created": [], "skipped": []})
    def inspect(self, lab_id, node_id, container_name=None):
        assert lab_id == "lab"
        if node_id == 2:
            raise NodeRuntimeError("inspection failed")
        return {"container_name": "nova-ve-lab-1", "network_mode": "bridge" if node_id == 1 else "none"}
    monkeypatch.setattr(NodeRuntimeService, "docker_network_state", inspect)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post(f"/api/labs/{lab}/runtime/reconcile")
    assert response.status_code == 200
    assert response.json()["data"]["legacy_nodes"] == [{"node_id": 1, "name": "n1", "container_name": "nova-ve-lab-1", "network_mode": "bridge", "ownership": "unverified"}]
    assert response.json()["data"]["legacy_inspection_unavailable"] == [{"node_id": 2, "name": "n2"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("drifted", "fail_one"),
    [(False, False), (True, False), (True, True)],
    ids=["steady", "drifted", "one-host-failure"],
)
async def test_large_lab_reconcile_keeps_other_requests_responsive_and_bounds_helper_spawns(
    patched_route_settings, auth_override, monkeypatch, drifted, fail_one,
):
    from app.database import get_db
    from app.services import host_net
    from app.services.node_runtime_service import NodeRuntimeService

    lab_id = "reconcile-budget"
    nodes = {str(node): {**_node(node, 16), "type": "qemu"} for node in range(1, 14)}
    links = [
        {
            "id": f"lnk_{node}_{index}",
            "from": {"node_id": node, "interface_index": index},
            "to": {"network_id": 1},
        }
        for node in range(1, 14)
        for index in range(8)
    ]
    bridge = host_net.bridge_name(lab_id, 1)
    lab = _seed_lab(
        patched_route_settings.LABS_DIR, f"{lab_id}.json",
        nodes=nodes,
        networks={"1": {**_explicit_network(1), "runtime": {"bridge_name": bridge}}},
        links=links,
    )
    tap_set = {
        host_net.tap_name(lab_id, node, index): index < 8
        for node in range(1, 14)
        for index in range(16)
    }
    states = {
        tap: (None, False) if not attached or drifted else (bridge, True)
        for tap, attached in tap_set.items()
    }
    helper_calls = []
    invalid_qmp = []
    failed_tap = host_net.tap_name(lab_id, 1, 0)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def wait_in_worker():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=3), "test did not release the reconcile worker"

    def link_state(name):
        if name == bridge:
            return True, None, True
        return (True, *states[name])

    def mock_helper(verb, *args, input_text=None):
        if verb == "reconcile-taps":
            if not release.is_set():
                wait_in_worker()
            helper_calls.append((verb, None))
            failures = {}
            for tap, change in json.loads(input_text).items():
                if fail_one and tap == failed_tap:
                    failures[tap] = "fixture host attach failed"
                    continue
                assert change == {"master": bridge, "up": True}
                states[tap] = (bridge, True)
            return subprocess.CompletedProcess([verb], 0, json.dumps(failures), "")
        allowed = {"link-master", "link-up"}
        assert verb in allowed, f"unexpected privileged operation {verb!r}"
        tap = args[0]
        helper_calls.append((verb, tap))
        master, up = states[tap]
        states[tap] = (args[1], up) if verb == "link-master" else (master, True)
        return subprocess.CompletedProcess([verb, *args], 0, "", "")

    def qmp(_service, socket, command, args=None):
        if not release.is_set():
            wait_in_worker()
        assert command == "set_link"
        index = int(args["name"].removeprefix("net"))
        node = int(socket)
        if index < 8 and states[host_net.tap_name(lab_id, node, index)] != (bridge, True):
            invalid_qmp.append((node, index))
        return {"return": {}}

    runtime = {node: {"kind": "qemu", "boot_ethernet": 16, "qmp_socket": str(node)} for node in range(1, 14)}
    monkeypatch.setattr(NodeRuntimeService, "_runtime_record", lambda _service, _lab, node, **_: runtime[node])
    monkeypatch.setattr(NodeRuntimeService, "_persist_runtime", lambda *_: None)
    monkeypatch.setattr(NodeRuntimeService, "_qmp_command", qmp)
    monkeypatch.setattr(NodeRuntimeService, "_resolve_qemu_nic_model", lambda *_: "e1000")
    monkeypatch.setattr(NodeRuntimeService, "_resolve_qemu_planned_mac", lambda *_: None)
    monkeypatch.setattr(NodeRuntimeService, "enrich_nodes", lambda _service, data: data["nodes"])
    monkeypatch.setattr(host_net, "bridge_exists", lambda name: name == bridge)
    monkeypatch.setattr(host_net, "bridge_fingerprint_check", lambda *_: "match")
    # #444: the fake bridge models one created by the current helper, so it
    # already carries group_fwd_mask 0xfff8 and the #277 link-up skip
    # applies (an unstubbed reader would report None for this fake bridge
    # and reconcile would spawn link-up on steady/drifted paths).
    monkeypatch.setattr(
        host_net, "bridge_group_fwd_mask", lambda name: host_net.GROUP_FWD_MASK
    )
    monkeypatch.setattr(host_net, "link_state", link_state)
    monkeypatch.setattr(host_net, "_invoke_helper", mock_helper)
    monkeypatch.setattr(host_net, "_run", lambda *_, **__: pytest.fail("real host subprocess is prohibited"))
    # The fixture initially replaces link_up. Use its ordinary wrapper so
    # the budget counts the same invocation boundary as link-master.
    monkeypatch.setattr(host_net, "link_up", lambda tap: mock_helper("link-up", tap))

    async def execute_health_check(_query):
        return None

    async def fake_db():
        yield SimpleNamespace(execute=execute_health_check)

    monkeypatch.setitem(app.dependency_overrides, get_db, fake_db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        reconcile = asyncio.create_task(client.post(f"/api/labs/{lab}/runtime/reconcile"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            health, get_nodes = await asyncio.wait_for(
                asyncio.gather(client.get("/api/health"), client.get(f"/api/labs/{lab}/nodes")),
                timeout=1,
            )
            assert health.status_code == 200
            assert get_nodes.status_code == 200 and len(get_nodes.json()["data"]) == 13
            assert not reconcile.done()
        finally:
            release.set()
        response = await asyncio.wait_for(reconcile, timeout=3)

    assert response.json()["code"] == 200
    nic_state = response.json()["data"]["nic_link_state"]
    assert len(nic_state) == 208
    assert len(helper_calls) == (13 if drifted else 0)
    assert not invalid_qmp
    failed = [entry for entry in nic_state if not entry["ok"]]
    assert failed == ([{
        "node_id": 1, "interface_index": 0, "up": True,
        "ok": False, "reason": "fixture host attach failed",
    }] if fail_one else [])


@pytest.mark.asyncio
async def test_create_network_explicit(
    patched_route_settings, auth_override, ws_recorder,
):
    lab_name = _seed_lab(patched_route_settings.LABS_DIR)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(
            f"/api/labs/{lab_name}/networks",
            json={"name": "lan", "type": "linux_bridge"},
        )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["network"]["implicit"] is False
    assert body["network"]["visibility"] is True

    saved = json.loads((patched_route_settings.LABS_DIR / lab_name).read_text())
    assert len(saved["networks"]) == 1


@pytest.mark.asyncio
async def test_create_nat_cloud_network(
    patched_route_settings, auth_override, ws_recorder,
):
    lab_name = _seed_lab(patched_route_settings.LABS_DIR)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(
            f"/api/labs/{lab_name}/networks",
            json={
                "name": "internet",
                "type": "nat_cloud",
                "config": {"dhcp": True},
            },
        )
    assert resp.status_code == 201, resp.text
    network = resp.json()["network"]
    assert network["type"] == "nat_cloud"
    assert network["config"]["cidr"] == "10.255.0.0/24"
    assert network["config"]["gateway"] == "10.255.0.1"
    assert network["runtime"]["egress_interface"] == "eth0"
    assert network["runtime"]["nat"] == "nftables"

    saved = json.loads((patched_route_settings.LABS_DIR / lab_name).read_text())
    assert saved["networks"]["1"]["runtime"]["dhcp_pid"] == 4321


@pytest.mark.asyncio
async def test_delete_explicit_with_attachments_409(
    patched_route_settings, auth_override, ws_recorder,
):
    lab_name = _seed_lab(
        patched_route_settings.LABS_DIR,
        nodes={"1": _node(1)},
        networks={"5": _explicit_network(5, "lan")},
        links=[
            {
                "id": "lnk_001",
                "from": {"node_id": 1, "interface_index": 0},
                "to": {"network_id": 5},
                "style_override": None, "label": "", "color": "", "width": "1",
                "metrics": {"delay_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0, "jitter_ms": 0},
            }
        ],
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.delete(f"/api/labs/{lab_name}/networks/5")
    assert resp.status_code == 409
    body = resp.json()
    assert body["count"] == 1


@pytest.mark.asyncio
async def test_delete_explicit_no_attachments_204(
    patched_route_settings, auth_override, ws_recorder,
):
    lab_name = _seed_lab(
        patched_route_settings.LABS_DIR,
        networks={"5": _explicit_network(5, "lan")},
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.delete(f"/api/labs/{lab_name}/networks/5")
    assert resp.status_code == 200

    saved = json.loads((patched_route_settings.LABS_DIR / lab_name).read_text())
    assert "5" not in saved["networks"]

    types = [t for _, t, _ in ws_recorder]
    assert "network_deleted" in types


@pytest.mark.asyncio
async def test_delete_node_retires_its_implicit_pair_and_keeps_other_networks(
    patched_route_settings, auth_override, ws_recorder, monkeypatch,
):
    from app.services import host_net
    from app.services.node_runtime_service import NodeRuntimeService

    monkeypatch.setattr(NodeRuntimeService, "wipe_node", Mock())
    bridge = host_net.bridge_name("lab", 9)
    monkeypatch.setattr(host_net, "bridge_exists", lambda name: name == bridge)
    host_net.bridge_fingerprint_write(bridge, "lab", 9)
    bridge_del = Mock()
    monkeypatch.setattr(host_net, "bridge_del", bridge_del)
    lab = _seed_lab(
        patched_route_settings.LABS_DIR,
        nodes={"1": _node(1, 2), "2": _node(2, 2), "3": _node(3)},
        networks={"9": _implicit_network(9), "5": _implicit_network(5), "6": _explicit_network(6)},
        links=[
            {"id": "lnk_009", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 9}},
            {"id": "lnk_010", "from": {"network_id": 9}, "to": {"node_id": 2, "interface_index": 0}},
            {"id": "lnk_001", "from": {"node_id": 2, "interface_index": 1}, "to": {"network_id": 5}},
            {"id": "lnk_002", "from": {"node_id": 3, "interface_index": 0}, "to": {"network_id": 5}},
            {"id": "lnk_003", "from": {"node_id": 1, "interface_index": 1}, "to": {"network_id": 6}},
        ],
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.delete(f"/api/labs/{lab}/nodes/1")

    assert resp.json()["code"] == 200, resp.text
    saved = json.loads((patched_route_settings.LABS_DIR / lab).read_text())
    assert set(saved["nodes"]) == {"2", "3"}
    assert set(saved["networks"]) == {"5", "6"}
    assert [link["id"] for link in saved["links"]] == ["lnk_001", "lnk_002"]
    assert saved["meta"]["last_network_id"] == 9
    assert saved["meta"]["last_link_id"] == 10
    assert saved["meta"]["revision"] == resp.json()["revision"] == 1
    bridge_del.assert_called_once_with(bridge)


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_links", [False, True], ids=["empty", "missing-nodes"])
async def test_delete_orphan_implicit_network(
    patched_route_settings, auth_override, ws_recorder, monkeypatch, stale_links,
):
    from app.services import host_net

    bridge = host_net.bridge_name("lab", 9)
    monkeypatch.setattr(host_net, "bridge_exists", lambda name: name == bridge)
    if stale_links:
        host_net.bridge_fingerprint_write(bridge, "another-lab", 9)
    else:
        host_net.bridge_fingerprint_write(bridge, "lab", 9)
    bridge_del = Mock()
    monkeypatch.setattr(host_net, "bridge_del", bridge_del)
    unrelated_link = {
        "id": "lnk_001", "from": {"node_id": 3, "interface_index": 0}, "to": {"network_id": 5},
    }
    links = [unrelated_link]
    if stale_links:
        links.extend([
            {"id": "lnk_009", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 9}},
            {"id": "lnk_010", "from": {"network_id": 9}, "to": {"node_id": 2, "interface_index": 0}},
        ])
    lab = _seed_lab(
        patched_route_settings.LABS_DIR,
        nodes={"3": _node(3)},
        networks={"9": _implicit_network(9), "5": _explicit_network(5)},
        links=links,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.delete(f"/api/labs/{lab}/networks/9")
        missing = await client.delete(f"/api/labs/{lab}/networks/9")

    assert resp.status_code == 200, resp.text
    assert missing.status_code == 404, missing.text
    saved = json.loads((patched_route_settings.LABS_DIR / lab).read_text())
    assert set(saved["networks"]) == {"5"}
    assert saved["links"] == [unrelated_link]
    assert saved["meta"]["last_network_id"] == 9
    if stale_links:
        assert saved["meta"]["last_link_id"] == 10
        bridge_del.assert_not_called()
    else:
        bridge_del.assert_called_once_with(bridge)
    assert saved["meta"]["revision"] == resp.json()["revision"] == 1
    assert [payload["network"]["id"] for _, event, payload in ws_recorder if event == "network_deleted"] == [9]


@pytest.mark.asyncio
@pytest.mark.parametrize("peer", [
    {"node_id": 1, "interface_index": 0},
    {"network_id": 5},
], ids=["live-node", "other-network"])
async def test_delete_implicit_network_preserves_live_attachments(
    patched_route_settings, auth_override, ws_recorder, monkeypatch, peer,
):
    from app.services import host_net

    bridge_del = Mock()
    monkeypatch.setattr(host_net, "bridge_del", bridge_del)
    lab = _seed_lab(
        patched_route_settings.LABS_DIR,
        nodes={"1": _node(1)},
        networks={"9": _implicit_network(9), "5": _explicit_network(5)},
        links=[
            {"id": "lnk_009", "from": {"node_id": 2, "interface_index": 0}, "to": {"network_id": 9}},
            {"id": "lnk_010", "from": {"network_id": 9}, "to": peer},
        ],
    )
    path = patched_route_settings.LABS_DIR / lab
    before = path.read_bytes()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.delete(f"/api/labs/{lab}/networks/9")

    assert resp.status_code == 409, resp.text
    assert path.read_bytes() == before
    bridge_del.assert_not_called()
    assert not any(event == "network_deleted" for _, event, _ in ws_recorder)


@pytest.mark.asyncio
async def test_patch_network_rename(
    patched_route_settings, auth_override, ws_recorder,
):
    lab_name = _seed_lab(
        patched_route_settings.LABS_DIR,
        networks={"5": _explicit_network(5, "lan")},
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.patch(f"/api/labs/{lab_name}/networks/5", json={"name": "renamed"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["network"]["name"] == "renamed"
    assert body["event"] == "network_updated"


@pytest.mark.asyncio
async def test_list_networks_excludes_implicit_by_default(
    patched_route_settings, auth_override, ws_recorder,
):
    lab_name = _seed_lab(
        patched_route_settings.LABS_DIR,
        networks={"1": _implicit_network(1), "2": _explicit_network(2, "lan")},
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.get(f"/api/labs/{lab_name}/networks")
    assert resp.status_code == 200
    data = resp.json()["data"]
    ids = {int(n["id"]) for n in data.values()}
    assert ids == {2}


@pytest.mark.asyncio
async def test_list_networks_include_hidden_true(
    patched_route_settings, auth_override, ws_recorder,
):
    lab_name = _seed_lab(
        patched_route_settings.LABS_DIR,
        networks={"1": _implicit_network(1), "2": _explicit_network(2, "lan")},
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.get(f"/api/labs/{lab_name}/networks?include_hidden=true")
    assert resp.status_code == 200
    data = resp.json()["data"]
    ids = {int(n["id"]) for n in data.values()}
    assert ids == {1, 2}


@pytest.mark.asyncio
async def test_patch_implicit_network_with_name_promotes(
    patched_route_settings, auth_override, ws_recorder,
):
    lab_name = _seed_lab(
        patched_route_settings.LABS_DIR,
        networks={"1": _implicit_network(1)},
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.patch(
            f"/api/labs/{lab_name}/networks/1",
            json={"name": "my-bridge"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["network"]["implicit"] is False
    assert body["network"]["visibility"] is True
    assert body["network"]["name"] == "my-bridge"
    assert body["event"] == "network_promoted"

    types = [t for _, t, _ in ws_recorder]
    assert "network_promoted" in types


@pytest.mark.asyncio
async def test_patch_network_name_null_on_promoted_returns_422(
    patched_route_settings, auth_override, ws_recorder,
):
    lab_name = _seed_lab(
        patched_route_settings.LABS_DIR,
        networks={"5": _explicit_network(5, "lan")},
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.patch(f"/api/labs/{lab_name}/networks/5", json={"name": None})
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == 422
    assert "cannot un-name" in body["message"].lower()


@pytest.mark.asyncio
async def test_create_network_duplicate_name_returns_409(
    patched_route_settings, auth_override, ws_recorder,
):
    lab_name = _seed_lab(
        patched_route_settings.LABS_DIR,
        networks={"5": _explicit_network(5, "lan")},
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        # Same name, different case + trailing whitespace — still a conflict.
        resp = await c.post(
            f"/api/labs/{lab_name}/networks",
            json={"name": " LAN ", "type": "linux_bridge"},
        )
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["code"] == 409
    assert "already exists" in body["message"].lower()

    # Lab JSON must not have grown — the dup was rejected before write.
    saved = json.loads((patched_route_settings.LABS_DIR / lab_name).read_text())
    assert list(saved["networks"].keys()) == ["5"]


@pytest.mark.asyncio
async def test_patch_network_rename_duplicate_returns_409(
    patched_route_settings, auth_override, ws_recorder,
):
    lab_name = _seed_lab(
        patched_route_settings.LABS_DIR,
        networks={
            "5": _explicit_network(5, "lan"),
            "6": _explicit_network(6, "wan"),
        },
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        # Try to rename net 6 to "lan" (already taken by net 5).
        resp = await c.patch(
            f"/api/labs/{lab_name}/networks/6", json={"name": "lan"},
        )
    assert resp.status_code == 409, resp.text
    assert "already exists" in resp.json()["message"].lower()

    # Renaming a network to its OWN current name must still succeed —
    # exclude_id=self in the uniqueness check.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.patch(
            f"/api/labs/{lab_name}/networks/6", json={"name": "wan"},
        )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_validate_nat_cloud_config_returns_normalized_config_without_mutation(
    patched_route_settings, auth_override, monkeypatch
):
    lab_name = _seed_lab(patched_route_settings.LABS_DIR)
    monkeypatch.setattr(
        "app.services.cloud_inventory_service.get_settings",
        lambda: patched_route_settings,
    )
    monkeypatch.setattr(
        "app.services.host_net.bridge_add",
        lambda _name: pytest.fail("preflight must not create a bridge"),
    )
    monkeypatch.setattr(
        "app.services.host_net.dnsmasq_start",
        lambda *_args: pytest.fail("preflight must not start DHCP"),
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(
            f"/api/labs/{lab_name}/networks/validate-nat-cloud",
            json={"config": {"cidr": "192.168.50.0/24", "dhcp": False}},
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["config"] == {
        "cidr": "192.168.50.0/24",
        "gateway": "192.168.50.1",
        "dhcp": False,
        "dhcp_start": "192.168.50.100",
        "dhcp_end": "192.168.50.254",
    }
    saved = json.loads((patched_route_settings.LABS_DIR / lab_name).read_text())
    assert saved["networks"] == {}


@pytest.mark.asyncio
async def test_validate_nat_cloud_edit_excludes_current_network(
    patched_route_settings, auth_override, monkeypatch
):
    network = _explicit_network(1, "internet")
    network.update(
        {
            "type": "nat_cloud",
            "config": {
                "cidr": "10.82.0.0/24",
                "gateway": "10.82.0.1",
                "dhcp": False,
                "dhcp_start": "10.82.0.100",
                "dhcp_end": "10.82.0.254",
            },
            "runtime": {"bridge_name": "nove0001n1"},
        }
    )
    lab_name = _seed_lab(patched_route_settings.LABS_DIR, networks={"1": network})
    monkeypatch.setattr(
        "app.services.cloud_inventory_service.get_settings",
        lambda: patched_route_settings,
    )
    before = (patched_route_settings.LABS_DIR / lab_name).read_text()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(
            f"/api/labs/{lab_name}/networks/validate-nat-cloud",
            json={"network_id": 1, "config": {"dhcp": True}},
        )

    assert resp.status_code == 200, resp.text
    config = resp.json()["data"]["config"]
    assert config["cidr"] == "10.82.0.0/24"
    assert config["dhcp"] is True
    assert (patched_route_settings.LABS_DIR / lab_name).read_text() == before


@pytest.mark.asyncio
async def test_validate_nat_cloud_requires_access_to_the_lab(
    patched_route_settings, auth_override, monkeypatch
):
    """It reveals host subnets and stored settings, so it is scoped like /info."""
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        username="bob", role="user", html5=True, folder="/",
    )
    monkeypatch.setattr(
        "app.services.host_net.list_ipv4_addrs",
        lambda: pytest.fail("must be refused before reading the host"),
    )
    lab_name = _seed_lab(patched_route_settings.LABS_DIR)

    async def registration(_service, filename):
        return SimpleNamespace(owner="alice") if filename == lab_name else None

    monkeypatch.setattr("app.services.lab_service.LabService.get_lab_by_filename", registration)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(
            f"/api/labs/{lab_name}/networks/validate-nat-cloud",
            json={"config": {"cidr": "10.90.0.0/24"}},
        )

    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_patch_and_put_reject_nat_cloud_cidr_change(
    patched_route_settings, auth_override
):
    network = _explicit_network(1, "internet")
    network.update(
        {
            "type": "nat_cloud",
            "config": {
                "cidr": "10.80.0.0/24",
                "gateway": "10.80.0.1",
                "dhcp": True,
                "dhcp_start": "10.80.0.100",
                "dhcp_end": "10.80.0.254",
            },
            "runtime": {"bridge_name": "nove0001n1", "dhcp": True},
        }
    )
    lab_name = _seed_lab(patched_route_settings.LABS_DIR, networks={"1": network})
    before = (patched_route_settings.LABS_DIR / lab_name).read_text()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        for method in (c.patch, c.put):
            resp = await method(
                f"/api/labs/{lab_name}/networks/1",
                json={"config": {"cidr": "10.81.0.0/24"}},
            )
            assert resp.status_code == 422, f"{method}: {resp.text}"
            assert resp.json()["field"] == "config.cidr"
            assert "delete and recreate" in resp.json()["message"].lower()
            assert (patched_route_settings.LABS_DIR / lab_name).read_text() == before


@pytest.mark.asyncio
async def test_put_rejects_nat_cloud_type_change_without_config(
    patched_route_settings, auth_override
):
    network = _explicit_network(1, "internet")
    network.update({"type": "nat_cloud", "config": {"cidr": "10.83.0.0/24"}})
    lab_name = _seed_lab(patched_route_settings.LABS_DIR, networks={"1": network})
    before = (patched_route_settings.LABS_DIR / lab_name).read_text()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.put(f"/api/labs/{lab_name}/networks/1", json={"type": "linux_bridge"})

    assert resp.status_code == 422, resp.text
    assert (patched_route_settings.LABS_DIR / lab_name).read_text() == before


@pytest.mark.asyncio
async def test_bridge_cloud_rename_via_patch_and_put_but_config_and_type_refused(
    patched_route_settings, auth_override
):
    """#668: PATCH (networks router) and PUT (labs router, duplicate
    guard) both allow a bridge_cloud rename, and both still refuse any
    config/type change with 422, leaving the record untouched."""
    network = _explicit_network(1, "fy-lab-net")
    network.update(
        {
            "type": "bridge_cloud",
            "config": {"host_bridge": "br-eth0"},
            "runtime": {"bridge_name": "br-eth0", "driver": "bridge_cloud"},
        }
    )
    lab_name = _seed_lab(patched_route_settings.LABS_DIR, networks={"1": network})

    def record():
        return json.loads((patched_route_settings.LABS_DIR / lab_name).read_text())["networks"]["1"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.patch(f"/api/labs/{lab_name}/networks/1", json={"name": "uplink"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["network"]["name"] == "uplink"
        assert record()["config"] == {"host_bridge": "br-eth0"}
        assert record()["type"] == "bridge_cloud"

        resp = await c.put(f"/api/labs/{lab_name}/networks/1", json={"name": "fy-lab-net"})
        assert resp.status_code == 200, resp.text
        assert record()["name"] == "fy-lab-net"
        assert record()["config"] == {"host_bridge": "br-eth0"}

        before = (patched_route_settings.LABS_DIR / lab_name).read_text()
        for method in (c.patch, c.put):
            for body in (
                {"config": {"host_bridge": "br-eth1"}},
                {"config": {}},
                {"type": "linux_bridge"},
                {"name": "escape", "type": "linux_bridge"},
            ):
                resp = await method(f"/api/labs/{lab_name}/networks/1", json=body)
                # PATCH answers a real 422; the legacy PUT answers its
                # envelope code 422 in the body (HTTP 200) for guards
                # checked in the router. Either way it is refused.
                refused = resp.status_code == 422 or (
                    resp.status_code == 200 and resp.json().get("code") == 422
                )
                assert refused, f"{method} {body}: {resp.status_code} {resp.text}"
                assert (patched_route_settings.LABS_DIR / lab_name).read_text() == before
