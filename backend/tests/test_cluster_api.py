# SPDX-License-Identifier: Apache-2.0
"""Cluster administration, enrollment and node lifecycle over HTTP (#436)."""

import asyncio
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app import cluster_agent
from app.database import get_db
from app.dependencies import get_current_admin, get_current_user
from app.main import app
from app.schemas.user import UserRead
from app.services.cluster import pki
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service
from app.services.node_runtime_service import NodeRuntimeService
from tests.cluster_fakes import LAB_ID, cluster_env, node, token_of, write_lab  # noqa: F401


def user(role="admin", folder="/"):
    return UserRead.model_construct(
        username=role, role=role, folder=folder, html5=True, email="user@example.com", name=role
    )


@pytest.fixture
def api(cluster_env):
    async def db():
        async with cluster_env.sessions() as session:
            yield session

    app.dependency_overrides.update({
        get_db: db, get_current_user: lambda: user(), get_current_admin: lambda: user(),
    })
    yield TestClient(app)
    app.dependency_overrides.clear()


def enroll_agent(api, cluster_env, monkeypatch, tmp_path, address, *, fingerprint=None):
    """Run the real agent enrollment command against the API."""
    response = api.post("/api/cluster/enrollment", json={"name": f"host-{address}"})
    assert response.status_code == 200, response.text
    command = response.json()["data"]
    token_id, secret = token_of(command)
    directory = tmp_path / address
    monkeypatch.setattr(cluster_agent, "state_dir", lambda: directory)

    def forward(request):
        answer = api.post(urlsplit(str(request.url)).path, content=request.content,
                          headers={"content-type": "application/json"})
        return httpx.Response(answer.status_code, content=answer.content)

    args = SimpleNamespace(
        controller="http://controller", token=f"{token_id}.{secret}",
        ca_fingerprint=fingerprint or command["ca_fingerprint"], advertise_address=address,
        underlay_interface="eth0", name="", listen="", port=7443, tunnel_port=7444,
        insecure_web_tls=False, force=False,
    )
    config = cluster_agent.enroll(args, transport=httpx.MockTransport(forward))
    return command, config, directory


def test_standalone_install_lists_only_the_local_host(api):
    body = api.get("/api/cluster/hosts").json()["data"]
    assert body["limit"] == 3 and body["cluster_enabled"] is False
    [host] = body["hosts"]
    assert host["is_local"] and host["roles"] == ["controller", "compute"]
    assert not cluster_registry.enabled


def test_enrollment_command_joins_hosts_up_to_the_release_limit(api, cluster_env, monkeypatch, tmp_path):
    command, config, directory = enroll_agent(api, cluster_env, monkeypatch, tmp_path, "192.0.2.10")
    assert "install-agent.sh" in command["command"]
    assert (directory / "agent.key").stat().st_mode & 0o077 == 0
    assert pki.fingerprint((directory / "ca.crt").read_bytes()) == command["ca_fingerprint"]
    assert config["host_id"] in cluster_registry.hosts
    enroll_agent(api, cluster_env, monkeypatch, tmp_path, "192.0.2.11")
    refused = api.post("/api/cluster/enrollment", json={})
    assert refused.status_code == 409
    assert refused.json()["reason"] == "host_limit"
    pending = api.post("/api/cluster/enrollment", json={})
    assert pending.status_code == 409
    checked = api.post(f"/api/cluster/hosts/{config['host_id']}/check").json()["data"]
    assert checked["status"] == "ready"
    assert [c["id"] for c in checked["checks"]] == ["identity", "runtime", "overlay", "ready"]
    status = api.get("/api/cluster/status").json()["data"]
    assert status["hosts_total"] == 3 and status["hosts_reporting"] >= 1
    choices = api.get("/api/cluster/placement?type=qemu&image=img").json()["data"]["hosts"]
    assert all("address" not in choice for choice in choices)


def test_agent_rejects_a_controller_with_the_wrong_identity(api, cluster_env, monkeypatch, tmp_path):
    with pytest.raises(SystemExit, match="identity does not match"):
        enroll_agent(api, cluster_env, monkeypatch, tmp_path, "192.0.2.10", fingerprint="0" * 64)
    assert not (tmp_path / "192.0.2.10" / "agent.key").exists()


def test_administration_requires_an_admin(api):
    del app.dependency_overrides[get_current_admin]
    app.dependency_overrides[get_current_user] = lambda: user("user", "/alice")
    for method, path in (
        ("get", "/api/cluster/hosts"), ("post", "/api/cluster/enrollment"),
        ("post", "/api/cluster/hosts/x/drain"), ("delete", "/api/cluster/hosts/x"),
    ):
        assert getattr(api, method)(path).status_code == 403
    assert api.get("/api/cluster/placement").status_code == 200


def test_normal_lab_routes_operate_a_node_on_another_host(api, cluster_env, monkeypatch, tmp_path):
    _command, config, _ = enroll_agent(api, cluster_env, monkeypatch, tmp_path, "192.0.2.10")
    peer = config["host_id"]
    write_lab(cluster_env, [node(1, placement_host_id=peer)])
    base = "/api/labs/demo.json/nodes/1"
    started = api.get(f"{base}/start").json()
    assert started["code"] == 200, started
    assert started["data"]["host_id"] == peer
    host = cluster_env.hosts[peer]
    answer = host.query

    def query_off_the_event_loop(*args):
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        return answer(*args)

    host.query = query_off_the_event_loop
    saved = json.loads((cluster_env.settings.LABS_DIR / "demo.json").read_text())
    assert saved["nodes"]["1"]["assigned_host_id"] == peer
    listed = api.get("/api/labs/demo.json/nodes").json()["data"]["1"]
    assert (listed["status"], listed["runtime_state"]) == (2, "running")
    assert api.get(f"{base}/logs").json()["data"]["logs"] == f"log from {peer}\n"

    console = api.get(f"{base}/console").json()["data"]
    assert console["host"] == "127.0.0.1" and console["port"] > 1024

    # An unreachable host neither stops the node nor lets it be deleted.
    host.reachable = False
    assert api.get(f"{base}/stop").json()["code"] == 400
    assert api.delete(base).json()["reason"] == "host_unreachable"
    assert NodeRuntimeService().is_node_running(LAB_ID, 1)
    host.reachable = True

    assert api.get(f"{base}/stop").json()["code"] == 200
    assert not host.running and host.data
    assert api.get(f"{base}/wipe").json()["code"] == 200
    assert not host.data


def test_lab_scope_applies_before_any_host_is_contacted(api, cluster_env, monkeypatch, tmp_path):
    _command, config, _ = enroll_agent(api, cluster_env, monkeypatch, tmp_path, "192.0.2.10")
    write_lab(cluster_env, [node(1, placement_host_id=config["host_id"])])
    app.dependency_overrides[get_current_user] = lambda: user("user", "/alice")
    base = "/api/labs/demo.json/nodes/1"
    assert api.post(f"{base}/interfaces/0/capture").status_code == 403
    assert api.get("/api/labs/demo.json/network-runtime").status_code == 403
    for suffix in ("logs", "console", "start"):
        assert api.get(f"{base}/{suffix}").status_code == 403
    assert config["host_id"] not in cluster_env.hosts or not cluster_env.hosts[config["host_id"]].requests


def test_placement_is_saved_only_when_requested(api, cluster_env):
    write_lab(cluster_env, [node(1)])
    api.get("/api/cluster/hosts")
    unknown = api.put("/api/labs/demo.json/nodes/1", json={"placement_host_id": "nope"}).json()
    assert unknown["reason"] == "pinned_host_unavailable"
    updated = api.put("/api/labs/demo.json/nodes/1", json={"placement_host_id": None}).json()
    assert updated["data"]["placement_host_id"] is None
    renamed = api.put("/api/labs/demo.json/nodes/1", json={"name": "renamed"}).json()
    assert "placement_host_id" in renamed["data"]


def test_network_runtime_reports_unknown_for_unreachable_hosts(api, cluster_env, monkeypatch, tmp_path):
    _command, config, _ = enroll_agent(api, cluster_env, monkeypatch, tmp_path, "192.0.2.10")
    peer = config["host_id"]
    write_lab(
        cluster_env, [node(1, placement_host_id=peer)],
        networks={"1": {"id": 1, "name": "lan", "type": "linux_bridge", "config": {}, "runtime": {}}},
        links=[{"id": "l1", "from": {"node_id": 1, "interface_index": 0}, "to": {"network_id": 1}}],
    )
    monkeypatch.setattr("app.services.host_net.bridge_name", lambda lab, network: "novabr1")
    assert api.get("/api/labs/demo.json/nodes/1/start").json()["code"] == 200
    [network] = api.get("/api/labs/demo.json/network-runtime").json()["data"]["networks"]
    assert network["mtu"] == 1500 and peer in network["participants"]
    cluster_registry.hosts[peer]["last_seen"] = None
    [network] = api.get("/api/labs/demo.json/network-runtime").json()["data"]["networks"]
    assert network["hosts"][peer]["health"] == "unknown"


def test_capture_reports_unavailable_without_the_capture_feature(api, cluster_env, monkeypatch):
    write_lab(cluster_env, [node(1)])
    monkeypatch.setattr(
        "app.services.cluster.agent_core.interface_capture_module", lambda: None
    )
    response = api.post("/api/labs/demo.json/nodes/1/interfaces/0/capture")
    assert response.status_code == 503
    assert response.json()["reason"] == "capture_unavailable"


def test_a_pending_enrollment_can_be_cancelled_and_network_support_is_published(api):
    created = api.post("/api/cluster/enrollment", json={"name": "b"}).json()["data"]
    [pending] = api.get("/api/cluster/hosts").json()["data"]["pending_enrollments"]
    assert pending["enrollment_id"] == created["enrollment_id"]
    assert created["command"].split()[-3] not in json.dumps(pending)
    assert api.delete(f"/api/cluster/enrollment/{created['enrollment_id']}").status_code == 200
    assert api.get("/api/cluster/hosts").json()["data"]["pending_enrollments"] == []
    assert api.delete(f"/api/cluster/enrollment/{created['enrollment_id']}").status_code == 404
    support = api.get("/api/cluster/placement").json()["data"]["network_support"]
    assert {s["type"]: s["scope"] for s in support}["bridge_cloud"] == "controller_host"


def test_delete_and_teardown_fail_closed_while_cluster_state_cannot_load(
    api, cluster_env, monkeypatch, tmp_path,
):
    _command, config, _ = enroll_agent(api, cluster_env, monkeypatch, tmp_path, "192.0.2.10")
    peer = config["host_id"]
    write_lab(cluster_env, [node(1, placement_host_id=peer)])
    base = "/api/labs/demo.json/nodes/1"
    assert api.get(f"{base}/start").json()["code"] == 200
    cluster_registry.reset()

    async def broken(_db):
        raise OSError("database is away")

    monkeypatch.setattr(cluster_service, "load", broken)
    for response in (
        api.delete(base), api.get(f"{base}/stop"), api.get(f"{base}/wipe"),
        api.delete("/api/labs/_/demo.json"), api.get(f"{base}/start"),
        api.post("/api/manage/labs/demo.json/wipe"),
    ):
        assert response.json()["reason"] == "host_unknown_state", response.text
    saved = json.loads((cluster_env.settings.LABS_DIR / "demo.json").read_text())
    assert "1" in saved["nodes"] and cluster_env.hosts[peer].running


def test_delete_after_restart_cleans_the_remote_host_first(api, cluster_env, monkeypatch, tmp_path):
    _command, config, _ = enroll_agent(api, cluster_env, monkeypatch, tmp_path, "192.0.2.10")
    peer = config["host_id"]
    write_lab(cluster_env, [node(1, placement_host_id=peer)])
    # The reply to the start is lost: the assignment must already be on disk.
    api.post(f"/api/cluster/hosts/{peer}/check")
    host = cluster_env.hosts[peer]
    host.lose_reply = True
    base = "/api/labs/demo.json/nodes/1"
    assert api.get(f"{base}/start").json()["reason"] == "operation_pending"
    saved = json.loads((cluster_env.settings.LABS_DIR / "demo.json").read_text())
    assert saved["nodes"]["1"]["assigned_host_id"] == peer
    cluster_registry.reset()
    host.reachable = False
    assert api.delete(base).json()["code"] == 409
    assert host.running
    host.reachable = True
    deleted = api.delete(base).json()
    assert deleted["code"] == 200, deleted
    assert not host.running and not host.data


def test_paired_template_children_share_a_placement_group(api, cluster_env):
    api.get("/api/cluster/hosts")
    child = {"kind": "qemu", "image": "img", "ethernet": 1}
    (cluster_env.settings.USER_TEMPLATES_DIR / "pair.json").write_text(json.dumps({
        "kind": "paired", "key": "pair", "name": "pair", "same_host": True,
        "nodes": [{"id": "a", **child}, {"id": "b", **child}], "links": [],
    }))
    write_lab(cluster_env, [])
    url = "/api/labs/demo.json/nodes/from-paired-template"
    refused = api.post(url, json={"template_key": "pair", "placement_host_id": "nope"})
    assert refused.json()["reason"] == "pinned_host_unavailable"
    created = api.post(url, json={"template_key": "pair", "placement_host_id": None})
    assert created.status_code == 200, created.text
    saved = json.loads((cluster_env.settings.LABS_DIR / "demo.json").read_text())["nodes"]
    assert len({n["placement_group"] for n in saved.values()}) == 1
    assert [n["placement_host_id"] for n in saved.values()] == [None, None]
