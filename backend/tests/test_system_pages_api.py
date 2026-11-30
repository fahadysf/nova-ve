# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""System pages API tests (#265): enriched status, log listing/tail with
path safety, and settings read/persist."""

import json
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.dependencies import get_current_admin, get_current_user


@pytest.fixture()
def sys_settings(tmp_path, monkeypatch):
    settings = SimpleNamespace(
        BASE_DATA_DIR=tmp_path / "base",
        TMP_DIR=tmp_path / "tmp",
        LABS_DIR=tmp_path / "labs",
        IMAGES_DIR=tmp_path / "images",
        TEMPLATES_DIR=tmp_path / "templates",
        USER_TEMPLATES_DIR=tmp_path / "user-templates",
        DISCOVERY_CADENCE_SECONDS=30,
        NAT_CLOUD_POOL="10.255.0.0/16",
        SESSION_MAX_AGE=14400,
        EXTERNAL_CONSOLE_HOST="192.168.7.9",
        SESSION_COOKIE_NAME="nova_session",
        COOKIE_SECURE=False,
        ACCESS_TOKEN_EXPIRE_MINUTES=60,
        DOCKER_HOST="unix:///var/run/docker.sock",
        GUACAMOLE_PUBLIC_PATH="/html5/",
        GUACAMOLE_TERMINAL_FONT_NAME="Roboto Mono",
        GUACAMOLE_TERMINAL_FONT_SIZE=10,
        SECRET_KEY="abcdefgh-very-secret-value-for-tests-000",
        MCP_ENABLED=False,
        MCP_ALLOWED_ROLES=["admin", "editor", "user"],
        LAB_ASSISTANT_ENABLED=False,
        LAB_ASSISTANT_BASE_URL="",
        LAB_ASSISTANT_MODEL="",
    )
    settings.TMP_DIR.mkdir(parents=True)
    settings.BASE_DATA_DIR.mkdir(parents=True)
    monkeypatch.setattr("app.routers.system.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.node_runtime_service.get_settings", lambda: settings)
    return settings


@pytest_asyncio.fixture()
async def client(sys_settings):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c
    app.dependency_overrides.clear()


def _as(role: str = "admin") -> None:
    user = SimpleNamespace(username="admin", role=role, html5=True, folder="/")
    app.dependency_overrides[get_current_user] = lambda: user

    def admin_dep():
        # Mirror the real admin guard instead of blindly passing.
        from fastapi import HTTPException

        if user.role != "admin":
            raise HTTPException(status_code=403, detail="Admin role required.")
        return user

    app.dependency_overrides[get_current_admin] = admin_dep


@pytest.mark.asyncio
async def test_status_reports_live_host_facts(client, sys_settings):
    _as("admin")

    response = await client.get("/api/status")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["kernel"]
    assert data["hostname"]
    assert data["uptime_seconds"] >= 0
    assert float(data["mem"]) >= 0.0
    assert "mem_total_gb" in data
    assert "qemu" in data  # node counters preserved


def _seed_runtime_log(settings, lab_id="arc-id", node_id=1, lines=5):
    log_path = settings.TMP_DIR / f"{lab_id}-{node_id}.log"
    log_path.write_text("\n".join(f"line {i}: hello world" for i in range(lines)) + "\n")
    records = settings.TMP_DIR / "node-runtime"
    records.mkdir(exist_ok=True)
    (records / f"{lab_id}-{node_id}.json").write_text(
        json.dumps(
            {
                "lab_id": lab_id,
                "node_id": node_id,
                "name": f"node-{node_id}",
                "kind": "qemu",
                "stdout_log": str(log_path),
            }
        )
    )
    return log_path


@pytest.mark.asyncio
async def test_log_listing_surfaces_runtime_logs(client, sys_settings):
    _seed_runtime_log(sys_settings)
    _as("admin")

    response = await client.get("/api/system/logs")

    assert response.status_code == 200
    logs = response.json()["data"]["logs"]
    assert len(logs) == 1
    assert logs[0]["lab_id"] == "arc-id"
    assert logs[0]["size"] > 0


@pytest.mark.asyncio
async def test_log_tail_filters_by_pattern(client, sys_settings):
    _seed_runtime_log(sys_settings, lines=10)
    _as("admin")

    logs_response = await client.get("/api/system/logs")
    log_path = logs_response.json()["data"]["logs"][0]["path"]

    response = await client.get(
        "/api/system/logs/tail", params={"path": log_path, "lines": 200, "pattern": "line 9"}
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["lines"] == 1
    assert "line 9" in data["content"]


@pytest.mark.asyncio
async def test_log_tail_rejects_unregistered_paths(client, sys_settings):
    _as("admin")

    rogue = sys_settings.BASE_DATA_DIR / "secret.txt"
    rogue.write_text("top secret")
    response = await client.get("/api/system/logs/tail", params={"path": str(rogue)})

    # Unregistered paths are rejected at the HTTP layer.
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_settings_get_reports_effective_values(client, sys_settings):
    _as("admin")

    response = await client.get("/api/system/settings")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["reconciliation"]["discovery_cadence_seconds"] == 30
    assert data["networking"]["nat_cloud_pool"] == "10.255.0.0/16"
    assert data["restart_required"] is False
    automation = data["lab_automation"]
    assert automation["mcp_allowed_roles"] == ["admin", "editor", "user"]
    assert automation["token_policy"]["max_expiry_days"] > 0
    assert set(automation["mcp_status"]) == {"active_requests", "active_subscriptions", "failed_requests"}


@pytest.mark.asyncio
async def test_settings_put_persists_overrides(client, sys_settings):
    _as("admin")

    response = await client.put(
        "/api/system/settings",
        json={"DISCOVERY_CADENCE_SECONDS": 60, "NAT_CLOUD_POOL": "10.250.0.0/16"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["restart_required"] is True

    persisted = json.loads((sys_settings.BASE_DATA_DIR / "system-settings.json").read_text())
    assert persisted["DISCOVERY_CADENCE_SECONDS"] == 60
    assert persisted["NAT_CLOUD_POOL"] == "10.250.0.0/16"

    # GET now reports the override + restart flag.
    get_response = await client.get("/api/system/settings")
    data = get_response.json()["data"]
    assert data["reconciliation"]["discovery_cadence_seconds"] == 60
    assert data["reconciliation"]["discovery_cadence_seconds_effective"] == 30
    assert data["restart_required"] is True


@pytest.mark.asyncio
async def test_settings_put_rejects_invalid_values(client, sys_settings):
    _as("admin")

    response = await client.put(
        "/api/system/settings",
        json={"DISCOVERY_CADENCE_SECONDS": 1},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_settings_put_requires_admin(client, sys_settings):
    _as("user")

    response = await client.put(
        "/api/system/settings",
        json={"SESSION_MAX_AGE": 7200},
    )

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# External console host setting (#269)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_settings_get_reports_external_console_host(client, sys_settings):
    _as("admin")

    response = await client.get("/api/system/settings")

    assert response.status_code == 200
    networking = response.json()["data"]["networking"]
    assert networking["external_console_host"] == "192.168.7.9"
    assert networking["external_console_host_effective"] == "192.168.7.9"


@pytest.mark.asyncio
async def test_settings_put_persists_external_console_host_override(client, sys_settings):
    _as("admin")

    response = await client.put(
        "/api/system/settings",
        json={"EXTERNAL_CONSOLE_HOST": "console.example.net"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["restart_required"] is True

    persisted = json.loads((sys_settings.BASE_DATA_DIR / "system-settings.json").read_text())
    assert persisted["EXTERNAL_CONSOLE_HOST"] == "console.example.net"

    get_response = await client.get("/api/system/settings")
    networking = get_response.json()["data"]["networking"]
    assert networking["external_console_host"] == "console.example.net"
    assert networking["external_console_host_effective"] == "192.168.7.9"


@pytest.mark.asyncio
async def test_settings_put_persists_empty_external_console_host_as_disable(
    client, sys_settings
):
    _as("admin")

    response = await client.put(
        "/api/system/settings",
        json={"EXTERNAL_CONSOLE_HOST": "   "},
    )

    assert response.status_code == 200
    persisted = json.loads((sys_settings.BASE_DATA_DIR / "system-settings.json").read_text())
    assert persisted["EXTERNAL_CONSOLE_HOST"] == ""

    get_response = await client.get("/api/system/settings")
    networking = get_response.json()["data"]["networking"]
    assert networking["external_console_host"] == ""


@pytest.mark.asyncio
async def test_settings_put_rejects_external_console_host_with_scheme_or_port(
    client, sys_settings
):
    _as("admin")

    for bad_value in ("http://192.168.7.9", "192.168.7.9:8080", "user@host", "a/b"):
        response = await client.put(
            "/api/system/settings",
            json={"EXTERNAL_CONSOLE_HOST": bad_value},
        )
        assert response.status_code == 422, bad_value

    # Every rejected value: nothing persisted at all.
    assert not (sys_settings.BASE_DATA_DIR / "system-settings.json").exists()


@pytest.mark.asyncio
async def test_docker_runtime_logs_are_listed_and_tailed(client, sys_settings, monkeypatch):
    records = sys_settings.TMP_DIR / "node-runtime"
    records.mkdir(exist_ok=True)
    (records / "arc-docker-3.json").write_text(
        json.dumps(
            {
                "lab_id": "arc-id",
                "node_id": 3,
                "name": "alpine-n1",
                "kind": "docker",
                "container_name": "nve-arc-alpine",
            }
        )
    )
    _as("admin")

    listing = await client.get("/api/system/logs")
    logs = listing.json()["data"]["logs"]
    assert logs and logs[0]["path"].startswith("docker://arc-id/3")

    class _FakeRuntime:
        def read_logs(self, lab_id, node_id, tail=200):
            return "\n".join(f"docker log {i}: boot ok" for i in range(tail)) + "\n"

    import app.routers.system as system_module

    monkeypatch.setattr(system_module.NodeRuntimeService, "read_logs", _FakeRuntime.read_logs)

    tail = await client.get(
        "/api/system/logs/tail", params={"path": logs[0]["path"], "lines": 10, "pattern": "log 7"}
    )
    assert tail.status_code == 200
    data = tail.json()["data"]
    # 10 tail lines fetched, pattern "log 7" narrows to one.
    assert data["lines"] == 1
    assert "docker log 7" in data["content"]


@pytest.mark.asyncio
async def test_docker_record_with_missing_stdout_file_still_lists(client, sys_settings):
    records = sys_settings.TMP_DIR / "node-runtime"
    records.mkdir(exist_ok=True)
    (records / "arc-docker-4.json").write_text(
        json.dumps(
            {
                "lab_id": "arc-id",
                "node_id": 4,
                "name": "alpine-n2",
                "kind": "docker",
                "stdout_log": str(sys_settings.TMP_DIR / "never-created.log"),
            }
        )
    )
    _as("admin")

    listing = await client.get("/api/system/logs")
    logs = listing.json()["data"]["logs"]
    assert len(logs) == 1
    assert logs[0]["path"] == "docker://arc-id/4"


# ---------------------------------------------------------------------------
# Terminal font setting (#283)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_settings_get_reports_terminal_font_options(client, sys_settings):
    _as("admin")

    response = await client.get("/api/system/settings")

    assert response.status_code == 200
    console = response.json()["data"]["console"]
    # The shipped Nerd Fonts + the legacy default drive the UI dropdown.
    assert console["terminal_font_options"] == [
        "Roboto Mono",
        "JetBrainsMono Nerd Font Mono",
        "FiraCode Nerd Font Mono",
        "MesloLGS Nerd Font Mono",
    ]
    assert "terminal_font_name" in console
    assert "terminal_font_name_effective" in console


@pytest.mark.asyncio
async def test_settings_put_persists_terminal_font(client, sys_settings):
    _as("admin")

    response = await client.put(
        "/api/system/settings",
        json={"GUACAMOLE_TERMINAL_FONT_NAME": "JetBrainsMono Nerd Font Mono"},
    )

    assert response.status_code == 200
    data = (
        await client.get("/api/system/settings")
    ).json()["data"]
    assert data["console"]["terminal_font_name"] == "JetBrainsMono Nerd Font Mono"
    assert "GUACAMOLE_TERMINAL_FONT_NAME" in data["overrides"]


@pytest.mark.asyncio
async def test_settings_put_rejects_absurd_terminal_font(client, sys_settings):
    _as("admin")

    response = await client.put(
        "/api/system/settings",
        json={"GUACAMOLE_TERMINAL_FONT_NAME": "x" * 65},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_automation_switches_are_independent_and_wait_for_restart(client, sys_settings):
    _as("admin")
    saved = await client.put("/api/system/settings", json={"MCP_ENABLED": True})
    assert saved.status_code == 200
    automation = (await client.get("/api/system/settings")).json()["data"]["lab_automation"]
    expected = {
        "mcp_enabled": True, "mcp_effective": False,
        "assistant_enabled": False, "assistant_effective": False, "assistant_configured": False,
    }
    assert {field: automation[field] for field in expected} == expected

    _as("user")
    basic = (await client.get("/api/system/settings")).json()["data"]["lab_automation"]
    assert basic == expected
    denied = await client.put("/api/system/settings", json={"LAB_ASSISTANT_ENABLED": True})
    assert denied.status_code == 403
