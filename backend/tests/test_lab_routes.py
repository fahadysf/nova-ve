from types import SimpleNamespace

import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.database import get_db
from app.dependencies import get_current_user
from app.routers.labs import _validate_node_update_request, delete_node, update_node
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
from app.schemas.node import NodeUpdate


@pytest.fixture()
def route_settings(tmp_path):
    labs_dir = tmp_path / "labs"
    images_dir = tmp_path / "images"
    tmp_dir = tmp_path / "tmp"
    templates_dir = tmp_path / "templates"
    labs_dir.mkdir()
    images_dir.mkdir()
    tmp_dir.mkdir()
    templates_dir.mkdir()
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
        GUACAMOLE_JSON_SECRET_KEY="4c0b569e4c96df157eee1b65dd0e4d41",
        GUACAMOLE_PUBLIC_PATH="/html5/",
        GUACAMOLE_TARGET_HOST="host.docker.internal",
        GUACAMOLE_JSON_EXPIRE_SECONDS=300,
        GUACAMOLE_TERMINAL_FONT_NAME="Roboto Mono",
        GUACAMOLE_TERMINAL_FONT_SIZE=10,
    )


@pytest.fixture()
def patched_route_settings(monkeypatch, route_settings):
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: route_settings)
    monkeypatch.setattr("app.services.template_service.get_settings", lambda: route_settings)
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: route_settings)
    monkeypatch.setattr("app.services.html5_service.get_settings", lambda: route_settings)
    monkeypatch.setattr("app.services.guacamole_db_service.get_settings", lambda: route_settings)
    return route_settings


@pytest.mark.asyncio
@pytest.mark.parametrize("request_path", ["/api/labs/", "/api/labs/.recordings"])
async def test_get_lab_rejects_invalid_or_absent_path(request_path, patched_route_settings):
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        username="admin", role="admin", html5=True, folder="/"
    )
    app.dependency_overrides[get_db] = _stub_db
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get(request_path)
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403
    assert response.json() == {
        "code": 403,
        "status": "fail",
        "message": "Access denied.",
    }


@pytest.mark.asyncio
async def test_get_lab_valid_path_remains_unchanged(monkeypatch, patched_route_settings):
    async def _no_db_row(self, filename):
        return None

    monkeypatch.setattr(
        "app.services.lab_service.LabService.get_lab_by_filename", _no_db_row
    )
    (patched_route_settings.LABS_DIR / "valid.json").write_text(
        json.dumps(
            {
                "schema": 2,
                "id": "valid",
                "meta": {"name": "Valid Lab"},
                "viewport": {"x": 0, "y": 0, "zoom": 1.0},
                "nodes": {},
                "networks": {},
                "links": [],
                "defaults": {"link_style": "orthogonal"},
            }
        )
    )
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        username="admin", role="admin", html5=True, folder="/"
    )
    app.dependency_overrides[get_db] = _stub_db
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/api/labs/valid.json")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    payload = response.json()
    assert payload["code"] == 200
    assert payload["data"]["filename"] == "valid.json"
    assert payload["data"]["name"] == "Valid Lab"
    assert payload["data"]["viewport"] == {"x": 0, "y": 0, "zoom": 1}
    assert payload["data"]["viewport_authored"] is False


@pytest.mark.asyncio
async def test_delete_node_route_is_not_shadowed_by_delete_lab(monkeypatch, patched_route_settings):
    monkeypatch.setattr(
        "app.services.template_service.TemplateService._docker_image_catalog",
        lambda _self: {
            "nova-ve/alpine-telnet:latest": {
                "image": "nova-ve/alpine-telnet:latest",
                "files": [],
                "path": "nova-ve/alpine-telnet:latest",
                "source": "docker",
            }
        },
    )
    docker_template_dir = patched_route_settings.TEMPLATES_DIR / "docker"
    docker_template_dir.mkdir(parents=True, exist_ok=True)
    (docker_template_dir / "docker.yml").write_text(
        """type: docker
name: Docker Host
cpu: 1
ram: 1024
ethernet: 1
console_type: telnet
icon_type: server
cpulimit: 1
"""
    )
    docker_image_dir = patched_route_settings.IMAGES_DIR / "docker" / "nova-ve/alpine-telnet:latest"
    docker_image_dir.mkdir(parents=True, exist_ok=True)

    lab_path = patched_route_settings.LABS_DIR / "delete-probe.json"
    lab_path.write_text(
        """{
  "schema": 2,
  "id": "delete-probe",
  "meta": {"name": "delete-probe"},
  "viewport": {"x": 0, "y": 0, "zoom": 1.0},
  "nodes": {},
  "networks": {},
  "links": [],
  "defaults": {"link_style": "orthogonal"}
}"""
    )

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        username="admin",
        role="admin",
        html5=True,
        folder="/",
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        create_response = await client.post(
            "/api/labs/delete-probe.json/nodes",
            json={
                "name": "probe-node",
                "type": "docker",
                "template": "docker",
                "image": "nova-ve/alpine-telnet:latest",
                "left": 100,
                "top": 100,
            },
        )
        assert create_response.status_code == 200
        create_payload = create_response.json()
        assert create_payload["code"] == 200
        delete_response = await client.delete("/api/labs/delete-probe.json/nodes/1")
        assert delete_response.status_code == 200
        payload = delete_response.json()
        assert payload["code"] == 200
        assert payload["message"] == "Node deleted successfully."

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_delete_local_qemu_node_preserves_membership_when_stop_is_unconfirmed(
    monkeypatch, patched_route_settings
):
    lab_path = patched_route_settings.LABS_DIR / "unconfirmed-qemu-delete.json"
    lab = {
        "schema": 2,
        "id": "unconfirmed-qemu-delete",
        "meta": {"name": "unconfirmed-qemu-delete"},
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "nodes": {
            "1": {
                "id": 1,
                "name": "router-1",
                "type": "qemu",
                "image": "router-image",
                "console": "telnet",
                "cpu": 1,
                "ram": 512,
                "ethernet": 0,
            }
        },
        "networks": {},
        "links": [],
        "defaults": {"link_style": "orthogonal"},
    }
    lab_path.write_text(json.dumps(lab))

    def refuse_stop(_self, *_args, **_kwargs):
        raise NodeRuntimeError("QEMU process identity could not be verified")

    monkeypatch.setattr(NodeRuntimeService, "wipe_node", refuse_stop)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        username="admin", role="admin", html5=True, folder="/"
    )
    app.dependency_overrides[get_db] = _stub_db
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.delete(
                "/api/labs/unconfirmed-qemu-delete.json/nodes/1"
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["code"] == 409
    assert response.json()["reason"] == "runtime_cleanup_failed"
    assert json.loads(lab_path.read_text())["nodes"]["1"]["type"] == "qemu"


@pytest.mark.asyncio
async def test_delete_qemu_node_discards_stopped_overlay(patched_route_settings):
    lab_path = patched_route_settings.LABS_DIR / "qemu-delete-probe.json"
    lab_path.write_text(
        """{
  "schema": 2,
  "id": "qemu-delete-probe",
  "meta": {"name": "qemu-delete-probe"},
  "viewport": {"x": 0, "y": 0, "zoom": 1.0},
  "nodes": {
    "1": {
      "id": 1,
      "name": "router-1",
      "type": "qemu",
      "template": "csr",
      "image": "csr1000v",
      "left": 100,
      "top": 100
    }
  },
  "networks": {},
  "links": [],
  "defaults": {"link_style": "orthogonal"}
}"""
    )
    overlay_path = patched_route_settings.TMP_DIR / "qemu-delete-probe" / "1" / "virtioa.qcow2"
    overlay_path.parent.mkdir(parents=True)
    overlay_path.write_text("stale writable overlay")

    response = await delete_node(
        "qemu-delete-probe.json",
        1,
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )

    assert response["code"] == 200
    assert not overlay_path.exists()


def test_validate_node_update_running_allows_rename_only_payload():
    """Modal re-submits all edit fields on save; running-state guard must
    block a stopped-only field only when its value actually changed."""
    node = {
        "name": "old-name",
        "type": "qemu",
        "template": "vyos",
        "image": "vyos-rolling",
        "cpu": 2,
        "ram": 1536,
        "ethernet": 4,
        "console": "telnet",
        "delay": 0,
        "extras": {"arch": "x86_64"},
        "icon": "Router.png",
    }
    request = NodeUpdate(
        name="upstream-isp-net",
        image=node["image"],
        icon=node["icon"],
        cpu=node["cpu"],
        ram=node["ram"],
        ethernet=node["ethernet"],
        console=node["console"],
        delay=node["delay"],
        extras=node["extras"],
        interface_naming_scheme=None,
    )
    assert _validate_node_update_request(node, request, node_running=True) is None


def test_validate_node_update_running_blocks_actual_cpu_change():
    node = {
        "name": "old-name",
        "type": "qemu",
        "template": "vyos",
        "image": "vyos-rolling",
        "cpu": 2,
        "ram": 1536,
        "ethernet": 4,
        "console": "telnet",
        "delay": 0,
        "extras": {},
        "icon": "Router.png",
    }
    request = NodeUpdate(
        name=node["name"],
        cpu=4,
        ram=node["ram"],
        ethernet=node["ethernet"],
    )
    error = _validate_node_update_request(node, request, node_running=True)
    assert error == "Stop the node before changing: cpu."


def test_validate_node_update_rejects_qemu_rdp_console_change():
    node = {
        "name": "win",
        "type": "qemu",
        "template": "win",
        "image": "win",
        "cpu": 4,
        "ram": 4096,
        "ethernet": 1,
        "console": "vnc",
        "delay": 0,
        "extras": {},
        "icon": "Server.png",
    }
    request = NodeUpdate(console="rdp")
    error = _validate_node_update_request(node, request, node_running=False)
    assert "Console mode 'rdp' is not supported for qemu nodes" in str(error)


@pytest.mark.asyncio
async def test_update_node_renames_running_node(monkeypatch, patched_route_settings):
    """End-to-end PUT /labs/.../nodes/{id} must succeed when the modal
    re-submits the full edit payload but only `name` changed."""
    lab_path = patched_route_settings.LABS_DIR / "rename-probe.json"
    lab_path.write_text(
        """{
  "schema": 2,
  "id": "renameprobe",
  "meta": {"name": "rename-probe"},
  "viewport": {"x": 0, "y": 0, "zoom": 1.0},
  "nodes": {
    "1": {
      "id": 1,
      "name": "old-name",
      "type": "qemu",
      "template": "vyos",
      "image": "vyos-rolling",
      "cpu": 2,
      "ram": 1536,
      "ethernet": 4,
      "console": "telnet",
      "delay": 0,
      "extras": {},
      "icon": "Router.png",
      "left": 100,
      "top": 100,
      "interfaces": []
    }
  },
  "networks": {},
  "links": [],
  "defaults": {"link_style": "orthogonal"}
}"""
    )
    monkeypatch.setattr("app.routers.labs._node_is_running", lambda lab_data, node_id: True)
    monkeypatch.setattr(
        "app.services.node_runtime_service.NodeRuntimeService.enrich_node",
        lambda self, lab_id, node_id, node: {**node, "status": 2},
    )

    response = await update_node(
        "rename-probe.json",
        1,
        request=NodeUpdate(
            name="upstream-isp-net",
            image="vyos-rolling",
            icon="Router.png",
            cpu=2,
            ram=1536,
            ethernet=4,
            console="telnet",
            delay=0,
            extras={},
            interface_naming_scheme=None,
        ),
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )

    assert response["code"] == 200
    assert response["data"]["name"] == "upstream-isp-net"
    # JSON is persisted with the new name.
    import json
    persisted = json.loads(lab_path.read_text())
    assert persisted["nodes"]["1"]["name"] == "upstream-isp-net"


@pytest.mark.asyncio
async def test_update_node_changes_and_clears_interface_naming_while_running(
    monkeypatch, patched_route_settings
):
    """#639: Changing or clearing interface_naming_scheme on a running node
    succeeds without touching extras/runtime state, re-renders stored interface
    names, and preserves links, planned MACs, and port positions."""
    import json

    lab_path = patched_route_settings.LABS_DIR / "live-naming.json"
    lab_path.write_text(
        json.dumps(
            {
                "schema": 2,
                "id": "livenaming",
                "meta": {"name": "live-naming"},
                "viewport": {"x": 0, "y": 0, "zoom": 1.0},
                "nodes": {
                    "1": {
                        "id": 1,
                        "name": "NX-1",
                        "type": "qemu",
                        "template": "vyos",
                        "image": "vyos-rolling",
                        "cpu": 2,
                        "ram": 1536,
                        "ethernet": 3,
                        "console": "telnet",
                        "delay": 0,
                        # Pre-schema-change extras (e.g. missing disk_bus).
                        "extras": {"architecture": "x86_64", "qemu_nic": "e1000"},
                        "icon": "Router.png",
                        "left": 100,
                        "top": 100,
                        "interface_naming_scheme": None,
                        "interfaces": [
                            {
                                "index": 0,
                                "name": "eth0",
                                "network_id": 7,
                                "planned_mac": "50:00:00:01:00:00",
                                "port_position": "right",
                            },
                            {
                                "index": 1,
                                "name": "eth1",
                                "network_id": 0,
                                "planned_mac": None,
                                "port_position": "bottom",
                            },
                            {
                                "index": 2,
                                "name": "eth2",
                                "network_id": 8,
                                "planned_mac": None,
                                "port_position": None,
                            },
                        ],
                    }
                },
                "networks": {
                    "7": {"id": 7, "name": "Net-7", "type": "bridge", "left": 200, "top": 200},
                    "8": {"id": 8, "name": "Net-8", "type": "bridge", "left": 300, "top": 200},
                },
                "links": [
                    {
                        "id": "n1-0-net7",
                        "from": {"node_id": 1, "interface_index": 0},
                        "to": {"network_id": 7},
                    },
                    {
                        "id": "n1-2-net8",
                        "from": {"node_id": 1, "interface_index": 2},
                        "to": {"network_id": 8},
                    },
                ],
                "defaults": {"link_style": "orthogonal"},
            }
        )
    )
    monkeypatch.setattr("app.routers.labs._node_is_running", lambda lab_data, node_id: True)
    monkeypatch.setattr(
        "app.services.node_runtime_service.NodeRuntimeService.enrich_node",
        lambda self, lab_id, node_id, node: {**node, "status": 2},
    )
    user = SimpleNamespace(username="admin", role="admin", html5=True, folder="/")

    # 1. Apply a custom interface naming scheme while running (only runtime-editable fields sent).
    response = await update_node(
        "live-naming.json",
        1,
        request=NodeUpdate(
            name="NX-1",
            icon="Router.png",
            interface_naming_scheme="Eth1/{port}",
        ),
        current_user=user,
    )
    assert response["code"] == 200
    assert response["data"]["interface_naming_scheme"] == "Eth1/{port}"
    assert [iface["name"] for iface in response["data"]["interfaces"]] == [
        "Eth1/1",
        "Eth1/2",
        "Eth1/3",
    ]
    assert response["data"]["interfaces"][0]["network_id"] == 7
    assert response["data"]["interfaces"][0]["planned_mac"] == "50:00:00:01:00:00"
    assert response["data"]["interfaces"][0]["port_position"] == "right"
    assert response["data"]["interfaces"][1]["port_position"] == "bottom"
    assert response["data"]["interfaces"][2]["network_id"] == 8

    persisted = json.loads(lab_path.read_text())
    assert persisted["nodes"]["1"]["interface_naming_scheme"] == "Eth1/{port}"
    assert persisted["nodes"]["1"]["extras"] == {"architecture": "x86_64", "qemu_nic": "e1000"}

    # 2. Clear the override back to None (empty input) while still running.
    cleared = await update_node(
        "live-naming.json",
        1,
        request=NodeUpdate(
            name="NX-1",
            icon="Router.png",
            interface_naming_scheme=None,
        ),
        current_user=user,
    )
    assert cleared["code"] == 200
    assert cleared["data"]["interface_naming_scheme"] is None
    assert [iface["name"] for iface in cleared["data"]["interfaces"]] == ["eth0", "eth1", "eth2"]
    assert cleared["data"]["interfaces"][0]["network_id"] == 7
    assert cleared["data"]["interfaces"][0]["planned_mac"] == "50:00:00:01:00:00"
    assert cleared["data"]["interfaces"][0]["port_position"] == "right"

    persisted_after_clear = json.loads(lab_path.read_text())
    assert persisted_after_clear["nodes"]["1"]["interface_naming_scheme"] is None
    assert [iface["name"] for iface in persisted_after_clear["nodes"]["1"]["interfaces"]] == [
        "eth0",
        "eth1",
        "eth2",
    ]


@pytest.mark.asyncio
async def test_update_node_running_rejects_actual_cpu_change(monkeypatch, patched_route_settings):
    """If the user really does change a stopped-only field, the guard must
    still refuse the request with the precise blocked-field list."""
    lab_path = patched_route_settings.LABS_DIR / "cpu-block-probe.json"
    lab_path.write_text(
        """{
  "schema": 2,
  "id": "cpublockprobe",
  "meta": {"name": "cpu-block-probe"},
  "viewport": {"x": 0, "y": 0, "zoom": 1.0},
  "nodes": {
    "1": {
      "id": 1,
      "name": "rtr",
      "type": "qemu",
      "template": "vyos",
      "image": "vyos-rolling",
      "cpu": 2,
      "ram": 1536,
      "ethernet": 4,
      "console": "telnet",
      "delay": 0,
      "extras": {},
      "icon": "Router.png",
      "left": 100,
      "top": 100,
      "interfaces": []
    }
  },
  "networks": {},
  "links": [],
  "defaults": {"link_style": "orthogonal"}
}"""
    )
    monkeypatch.setattr("app.routers.labs._node_is_running", lambda lab_data, node_id: True)

    response = await update_node(
        "cpu-block-probe.json",
        1,
        request=NodeUpdate(name="rtr", cpu=4, ram=1536, ethernet=4),
        current_user=SimpleNamespace(username="admin", role="admin", html5=True, folder="/"),
    )

    assert response["code"] == 400
    assert response["message"] == "Stop the node before changing: cpu."


@pytest.mark.asyncio
async def test_update_topology_route_is_not_shadowed_by_update_lab(monkeypatch, patched_route_settings):
    lab_path = patched_route_settings.LABS_DIR / "topology-probe.json"
    lab_path.write_text(
        """{
  "schema": 2,
  "id": "topology-probe",
  "meta": {"name": "topology-probe"},
  "viewport": {"x": 0, "y": 0, "zoom": 1.0},
  "nodes": {
    "1": {
      "id": 1,
      "name": "node-1",
      "type": "docker",
      "template": "docker",
      "image": "nova-ve/alpine-telnet:latest",
      "console": "telnet",
      "status": 0,
      "cpu": 1,
      "ram": 1024,
      "ethernet": 1,
      "left": 100,
      "top": 100,
      "icon": "Server.png",
      "interfaces": [{"index": 0, "name": "eth0", "planned_mac": null, "port_position": null}]
    }
  },
  "networks": {},
  "links": [],
  "defaults": {"link_style": "orthogonal"}
}"""
    )

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        username="admin",
        role="admin",
        html5=True,
        folder="/",
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.put(
            "/api/labs/topology-probe.json/topology",
            json={
                "topology": [{"source": "node1", "destination": "network1", "network_id": 1}],
                "nodes": {"1": {"left": 180, "top": 220}},
            },
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["code"] == 200
        assert payload["message"] == "Topology saved successfully."

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_node_catalog_and_batch_routes_are_available(monkeypatch, patched_route_settings):
    monkeypatch.setattr(
        "app.services.template_service.TemplateService._docker_image_catalog",
        lambda _self, **_kwargs: {
            "nova-ve/alpine-telnet:latest": {
                "image": "nova-ve/alpine-telnet:latest",
                "files": [],
                "path": "nova-ve/alpine-telnet:latest",
                "source": "docker",
            }
        },
    )
    docker_template_dir = patched_route_settings.TEMPLATES_DIR / "docker"
    docker_template_dir.mkdir(parents=True, exist_ok=True)
    (docker_template_dir / "docker.yml").write_text(
        """type: docker
name: Docker Host
description: Demo docker node
cpu: 1
ram: 1024
ethernet: 1
console_type: telnet
icon_type: server
cpulimit: 1
"""
    )
    lab_path = patched_route_settings.LABS_DIR / "catalog-probe.json"
    lab_path.write_text(
        """{
  "schema": 2,
  "id": "catalog-probe",
  "meta": {"name": "catalog-probe"},
  "viewport": {"x": 0, "y": 0, "zoom": 1.0},
  "nodes": {},
  "networks": {},
  "links": [],
  "defaults": {"link_style": "orthogonal"}
}"""
    )

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        username="admin",
        role="admin",
        html5=True,
        folder="/",
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        catalog_response = await client.get("/api/labs/catalog-probe.json/node-catalog")
        assert catalog_response.status_code == 200
        catalog_payload = catalog_response.json()
        assert catalog_payload["code"] == 200
        assert "templates" in catalog_payload["data"]
        assert "runtime_editability" in catalog_payload["data"]

        batch_response = await client.post(
            "/api/labs/catalog-probe.json/nodes/batch",
            json={
                "name_prefix": "docker-node",
                "count": 2,
                "type": "docker",
                "template": "docker",
                "image": "nova-ve/alpine-telnet:latest",
                "left": 100,
                "top": 200,
            },
        )
        assert batch_response.status_code == 200
        batch_payload = batch_response.json()
        assert batch_payload["code"] == 200
        assert len(batch_payload["data"]["nodes"]) == 2
        assert batch_payload["data"]["nodes"][0]["name"] == "docker-node-1"

    app.dependency_overrides.clear()


async def _stub_db():
    yield None


def _orphan_lab_overrides(role: str) -> None:
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        username="user1" if role != "admin" else "admin",
        role=role,
        html5=True,
        folder="/",
    )
    app.dependency_overrides[get_db] = _stub_db


@pytest.mark.asyncio
async def test_delete_lab_orphan_admin_unlinks_file(monkeypatch, patched_route_settings):
    async def _no_db_row(self, filename):
        return None

    monkeypatch.setattr(
        "app.services.lab_service.LabService.get_lab_by_filename", _no_db_row
    )

    orphan = patched_route_settings.LABS_DIR / "orphan.json"
    orphan.write_text('{"schema": 2, "id": "orphan"}')

    _orphan_lab_overrides("admin")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.delete("/api/labs/_/orphan.json")

    app.dependency_overrides.clear()

    assert response.status_code == 200
    payload = response.json()
    assert payload["code"] == 200
    assert payload["status"] == "success"
    assert not orphan.exists()


@pytest.mark.asyncio
async def test_delete_lab_orphan_non_admin_denied(monkeypatch, patched_route_settings):
    async def _no_db_row(self, filename):
        return None

    monkeypatch.setattr(
        "app.services.lab_service.LabService.get_lab_by_filename", _no_db_row
    )

    orphan = patched_route_settings.LABS_DIR / "orphan.json"
    orphan.write_text('{"schema": 2, "id": "orphan"}')

    _orphan_lab_overrides("user")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.delete("/api/labs/_/orphan.json")

    app.dependency_overrides.clear()

    assert response.status_code == 403
    payload = response.json()
    assert payload["code"] == 403
    assert payload["status"] == "fail"
    assert orphan.exists()


@pytest.mark.asyncio
async def test_delete_lab_missing_returns_404(monkeypatch, patched_route_settings):
    async def _no_db_row(self, filename):
        return None

    monkeypatch.setattr(
        "app.services.lab_service.LabService.get_lab_by_filename", _no_db_row
    )

    _orphan_lab_overrides("admin")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.delete("/api/labs/_/does-not-exist.json")

    app.dependency_overrides.clear()

    assert response.status_code == 200
    payload = response.json()
    assert payload["code"] == 404
    assert payload["status"] == "fail"


@pytest.mark.asyncio
async def test_update_topology_refuses_to_forge_network_runtime_or_type(
    monkeypatch, patched_route_settings
):
    """Bridge-Cloud security regression — codex critic CRIT-1.

    PUT /api/labs/{path}/topology used to blindly write every field from
    each network_patch onto the existing network record.  An
    authenticated lab editor could thus forge
    ``runtime.driver = "bridge_cloud"`` +
    ``runtime.bridge_name = "br-eth0"`` to trick ``link_master_any`` into
    routing a TAP onto the host's physical LAN.  The router now
    whitelists layout-only fields; semantic fields (``type``, ``runtime``,
    ``config``, ``id``, ``implicit``) MUST come through
    ``NetworkService``.
    """
    lab_path = patched_route_settings.LABS_DIR / "forge-probe.json"
    lab_path.write_text(
        """{
  "schema": 2,
  "id": "forge-probe",
  "meta": {"name": "forge-probe"},
  "viewport": {"x": 0, "y": 0, "zoom": 1.0},
  "nodes": {},
  "networks": {
    "1": {
      "id": 1,
      "name": "lab-net",
      "type": "linux_bridge",
      "left": 100,
      "top": 100,
      "runtime": {}
    }
  },
  "links": [],
  "defaults": {"link_style": "orthogonal"}
}"""
    )

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        username="admin",
        role="admin",
        html5=True,
        folder="/",
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.put(
            "/api/labs/forge-probe.json/topology",
            json={
                "topology": [],
                "networks": {
                    "1": {
                        # Positions are owned by PUT /layout — left/top
                        # patches here are ignored (stale-echo revert guard).
                        "left": 222,
                        "top": 333,
                        # Display field (allowed) — should be persisted.
                        "color": "#ff0000",
                        # Semantic fields (forbidden) — must NOT be persisted.
                        "type": "bridge_cloud",
                        "runtime": {"driver": "bridge_cloud", "bridge_name": "br-eth0"},
                        "config": {"host_bridge": "br-eth0"},
                        "id": 999,
                        "implicit": True,
                    }
                },
            },
        )
        assert response.status_code == 200, response.text

    app.dependency_overrides.clear()

    # Reload from disk and verify the forgery did NOT land.
    persisted = json.loads(lab_path.read_text())
    record = persisted["networks"]["1"]
    # Positions refused (owned by PUT /layout — values stay as seeded):
    assert record["left"] == 100, "left/top patches must go through PUT /layout"
    assert record["top"] == 100, "left/top patches must go through PUT /layout"
    # Allowed display field persisted:
    assert record["color"] == "#ff0000"
    # Forbidden fields refused:
    assert record["type"] == "linux_bridge", "type forgery must be rejected"
    assert record["runtime"] == {}, "runtime forgery must be rejected"
    assert "config" not in record or record.get("config") in (None, {}), \
        "config forgery must be rejected"
    assert record["id"] == 1, "id forgery must be rejected"
    assert record.get("implicit") in (None, False), \
        "implicit forgery must be rejected"


def _seed_revision_lab(lab_path, revision):
    """Seed a schema-2 lab with one node/network and an explicit meta.revision."""
    meta = {"name": "rev-guard"}
    if revision is not None:
        meta["revision"] = revision
    lab_path.parent.mkdir(parents=True, exist_ok=True)
    lab_path.write_text(
        json.dumps(
            {
                "schema": 2,
                "id": "rev-guard",
                "meta": meta,
                "viewport": {"x": 0, "y": 0, "zoom": 1.0},
                "nodes": {
                    "1": {
                        "id": 1,
                        "name": "node-1",
                        "type": "qemu",
                        "left": 100,
                        "top": 100,
                        "interfaces": [],
                    }
                },
                "networks": {},
                "links": [],
                "defaults": {"link_style": "orthogonal"},
            }
        )
    )


@pytest.mark.asyncio
async def test_put_layout_if_match_revision_guard(monkeypatch, patched_route_settings):
    """"#245: a stale If-Match must 412 instead of silently reverting state."""
    lab_path = patched_route_settings.LABS_DIR / "rev-guard.json"
    _seed_revision_lab(lab_path, revision=7)

    _orphan_lab_overrides("admin")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        stale = await client.put(
            "/api/labs/rev-guard.json/layout",
            json={"nodes": [{"id": 1, "left": 5, "top": 5}]},
            headers={"If-Match": "6"},
        )
        assert stale.status_code == 412, stale.text
        assert stale.json()["revision"] == 7

        ok = await client.put(
            "/api/labs/rev-guard.json/layout",
            json={"nodes": [{"id": 1, "left": 5, "top": 5}]},
            headers={"If-Match": "7"},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["revision"] == 8

        bare = await client.put(
            "/api/labs/rev-guard.json/layout",
            json={"nodes": [{"id": 1, "left": 6, "top": 6}]},
        )
        assert bare.status_code == 200, bare.text
        assert bare.json()["revision"] == 9

    app.dependency_overrides.clear()

    persisted = json.loads(lab_path.read_text())
    assert persisted["meta"]["revision"] == 9
    assert persisted["nodes"]["1"]["left"] == 6


@pytest.mark.asyncio
async def test_update_topology_if_match_revision_guard(monkeypatch, patched_route_settings):
    """#245: /topology carries the same guard; revision established on first write."""
    lab_path = patched_route_settings.LABS_DIR / "rev-guard-topo.json"
    _seed_revision_lab(lab_path, revision=None)

    _orphan_lab_overrides("admin")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        stale = await client.put(
            "/api/labs/rev-guard-topo.json/topology",
            json={"topology": []},
            headers={"If-Match": "5"},
        )
        assert stale.status_code == 412, stale.text
        assert stale.json()["revision"] == 0

        ok = await client.put(
            "/api/labs/rev-guard-topo.json/topology",
            json={"topology": [{"source": "node1", "destination": "network1", "network_id": 1}]},
            headers={"If-Match": "0"},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["revision"] == 1

    app.dependency_overrides.clear()

    persisted = json.loads(lab_path.read_text())
    assert persisted["meta"]["revision"] == 1
    # topology[] is never persisted (legacy derived view popped on write);
    # links[] is the authoritative record.
    assert persisted["links"][0]["from"] == {"node_id": 1, "interface_index": 0}
    assert persisted["links"][0]["to"] == {"network_id": 1}


@pytest.mark.asyncio
async def test_get_lab_db_branch_exposes_file_revision(monkeypatch, patched_route_settings):
    """#247 follow-up: DB-registered labs must expose meta.revision so the
    frontend can send If-Match; without it they silently degrade to
    unguarded writes."""
    lab_path = patched_route_settings.LABS_DIR / "db-lab.json"
    _seed_revision_lab(lab_path, revision=12)
    authored = json.loads(lab_path.read_text())
    authored["meta"].update({"sat": "7", "viewport_authored": True})
    authored["viewport"] = {"x": -80, "y": 20, "zoom": 1.25}
    lab_path.write_text(json.dumps(authored))

    class _FakeLabRow:
        id = "db-1"
        filename = "db-lab.json"
        name = "db"
        path = "/db-lab.json"
        owner = "admin"
        author = "tests"
        description = ""
        body = ""
        version = "0"
        scripttimeout = 300
        countdown = 0
        linkwidth = "1"
        grid = True
        lock = False

    async def _db_row(self, filename):
        return _FakeLabRow()

    monkeypatch.setattr("app.services.lab_service.LabService.get_lab_by_filename", _db_row)
    _orphan_lab_overrides("admin")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/labs/db-lab.json")

    app.dependency_overrides.clear()

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["revision"] == 12
    assert data["sat"] == "7"
    assert data["viewport"] == authored["viewport"]
    assert data["viewport_authored"] is True
