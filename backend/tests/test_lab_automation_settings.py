# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for MCP & AI Lab Assistant settings API, presets, and Anthropic streaming (#507)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from app.config import get_settings
from app.dependencies import get_current_admin, get_current_user
from app.main import app
from app.schemas.user import UserRead
from app.services import lab_assistant_model, lab_assistant_providers, secret_vault
from app.services.lab_assistant import LabAssistantService


def _make_user(username: str, role: str) -> UserRead:
    return UserRead(username=username, email=f"{username}@example.com", name=username.title(), role=role)


@pytest_asyncio.fixture
async def admin_client():
    admin = _make_user("admin", "admin")
    app.dependency_overrides[get_current_user] = lambda: admin
    app.dependency_overrides[get_current_admin] = lambda: admin
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(get_current_admin, None)


@pytest_asyncio.fixture
async def user_client():
    user = _make_user("alice", "user")
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides.pop(get_current_admin, None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture(autouse=True)
def _isolated_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("BASE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LAB_ASSISTANT_API_KEY", "")
    monkeypatch.setenv("LAB_ASSISTANT_BASE_URL", "")
    monkeypatch.setenv("LAB_ASSISTANT_MODEL", "")
    monkeypatch.setenv("LAB_ASSISTANT_ENABLED", "false")
    monkeypatch.setenv("MCP_ENABLED", "false")
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_put_and_get_lab_automation_settings_encrypts_key_and_applies_live(
    admin_client, monkeypatch, _isolated_data_dir
):
    audit_calls: list[dict] = []

    async def _fake_audit(action, **kwargs):
        audit_calls.append({"action": action, **kwargs})

    monkeypatch.setattr("app.routers.system.audit_service.record", _fake_audit)

    secret_api_key = "sk-or-v1-live-secret-99887766"
    resp = await admin_client.put(
        "/api/system/settings/lab-automation",
        json={
            "mcp_enabled": True,
            "mcp_allowed_roles": ["admin", "editor"],
            "mcp_allowed_origins": ["https://client.example.org/"],
            "assistant_enabled": True,
            "assistant_provider": "openrouter",
            "assistant_protocol": "openai_compat",
            "assistant_base_url": "https://openrouter.ai/api/v1",
            "assistant_model": "anthropic/claude-sonnet-4",
            "assistant_temperature": 0.3,
            "assistant_max_tokens": 4096,
            "assistant_daily_limit": 250000,
            "assistant_tools_enabled": False,
            "assistant_console_enabled": True,
            "assistant_max_tool_calls": 40,
            "assistant_api_key": secret_api_key,
        },
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()["data"]
    assert payload["applied_live"] is True
    assert payload["assistant_configured"] is True
    assert payload["assistant_api_key_configured"] is True
    assert payload["assistant_api_key_source"] == "vault"
    assert payload["assistant_api_key_hint"] == "sk-o…7766"
    settings_data = (await admin_client.get("/api/system/settings")).json()["data"]["lab_automation"]
    assert settings_data["assistant_model"] == "anthropic/claude-sonnet-4"
    presets = {item["id"]: item for item in settings_data["assistant_providers"]}
    assert {key: preset["default_model"] for key, preset in presets.items()} == {
        "openrouter": "anthropic/claude-sonnet-5.5",
        "anthropic": "claude-sonnet-5-5",
        "openai": "gpt-6.2-sol",
        "gemini": "gemini-4-hydrogen",
        "meta": "muse-spark-1.3",
        "ollama": "qwen3.5:9b",
        "custom": "",
    }
    assert all(preset["suggested_models"][0] == preset["default_model"]
               for key, preset in presets.items() if key != "custom")

    assert secret_api_key not in resp.text

    # system-settings.json must never contain the API key.
    settings_json = (_isolated_data_dir / "system-settings.json").read_text(encoding="utf-8")
    assert secret_api_key not in settings_json
    assert "LAB_ASSISTANT_API_KEY" not in settings_json

    # Audit log must redact the API key.
    assert len(audit_calls) == 1
    assert audit_calls[0]["action"] == "system.lab_automation"
    assert audit_calls[0]["detail"]["changes"]["LAB_ASSISTANT_API_KEY"] == "updated"
    assert secret_api_key not in json.dumps(audit_calls)

    # Effective settings applied immediately without restart.
    live = get_settings()
    assert live.MCP_ENABLED is True
    assert live.MCP_ALLOWED_ROLES == ["admin", "editor"]
    assert live.MCP_ALLOWED_ORIGINS == ["https://client.example.org"]
    assert live.LAB_ASSISTANT_ENABLED is True
    assert live.LAB_ASSISTANT_PROVIDER == "openrouter"
    assert live.LAB_ASSISTANT_MODEL == "anthropic/claude-sonnet-4"
    assert live.LAB_ASSISTANT_TEMPERATURE == 0.3
    assert live.LAB_ASSISTANT_MAX_TOKENS == 4096
    assert live.LAB_ASSISTANT_DAILY_LIMIT == 250000
    assert live.LAB_ASSISTANT_TOOLS_ENABLED is False
    assert live.LAB_ASSISTANT_CONSOLE_ENABLED is True
    assert live.LAB_ASSISTANT_MAX_TOOL_CALLS == 40

    # LabAssistantService resolves the API key from the encrypted vault.
    service = LabAssistantService()
    provider = service._provider(live)
    assert provider is not None
    assert provider.api_key == secret_api_key
    assert provider.url == "https://openrouter.ai/api/v1/chat/completions"
    assert ("X-Title", "nova-ve") in provider.extra_headers

    # GET /api/system/settings returns presets, vault status, masked hint, and restart_required=False.
    get_resp = await admin_client.get("/api/system/settings")
    assert get_resp.status_code == 200
    data = get_resp.json()["data"]
    assert data["restart_required"] is False
    la = data["lab_automation"]
    assert la["mcp_effective"] is True
    assert la["assistant_effective"] is True
    assert la["assistant_provider"] == "openrouter"
    assert la["assistant_api_key_configured"] is True
    assert la["assistant_api_key_source"] == "vault"
    assert la["assistant_api_key_hint"] == "sk-o…7766"
    assert la["assistant_tools_enabled"] is False
    assert la["assistant_console_enabled"] is True
    assert la["assistant_max_tool_calls"] == 40
    assert secret_api_key not in get_resp.text
    assert la["vault"]["encrypted"] is True
    preset_ids = {p["id"] for p in la["assistant_providers"]}
    assert {"openrouter", "anthropic", "openai", "gemini", "meta", "ollama", "custom"}.issubset(preset_ids)

    # Updating another field without sending assistant_api_key preserves the stored key.
    keep_resp = await admin_client.put(
        "/api/system/settings/lab-automation",
        json={"assistant_model": "openai/gpt-4.1-mini"},
    )
    assert keep_resp.status_code == 200
    assert secret_vault.get_secret("lab_assistant_api_key", _isolated_data_dir) == secret_api_key

    # Clearing the key removes it from the vault.
    clear_resp = await admin_client.put(
        "/api/system/settings/lab-automation",
        json={"clear_api_key": True},
    )
    assert clear_resp.status_code == 200
    assert clear_resp.json()["data"]["assistant_api_key_configured"] is False
    assert secret_vault.get_secret("lab_assistant_api_key", _isolated_data_dir) is None


@pytest.mark.asyncio
async def test_lab_automation_settings_rejects_non_admin(user_client):
    non_admin = await user_client.put(
        "/api/system/settings/lab-automation",
        json={"mcp_enabled": True},
    )
    assert non_admin.status_code == 403

    # Non-admin GET hides provider config, presets, and vault metadata.
    user_get = await user_client.get("/api/system/settings")
    assert user_get.status_code == 200
    user_la = user_get.json()["data"]["lab_automation"]
    assert "assistant_providers" not in user_la
    assert "vault" not in user_la
    assert "assistant_api_key_hint" not in user_la


@pytest.mark.asyncio
async def test_lab_automation_settings_rejects_invalid_inputs(admin_client):

    # Invalid URL with embedded credentials.
    bad_url = await admin_client.put(
        "/api/system/settings/lab-automation",
        json={"assistant_base_url": "https://user:pass@api.openai.com/v1"},
    )
    assert bad_url.status_code == 422

    # Invalid origin with path.
    bad_origin = await admin_client.put(
        "/api/system/settings/lab-automation",
        json={"mcp_allowed_origins": ["https://example.com/some/path"]},
    )
    assert bad_origin.status_code == 422

    # Invalid role.
    bad_role = await admin_client.put(
        "/api/system/settings/lab-automation",
        json={"mcp_allowed_roles": ["superuser"]},
    )
    assert bad_role.status_code == 422

    # The tool-call budget stays between 1 and 100.
    for bad_calls in (0, 101):
        refused = await admin_client.put(
            "/api/system/settings/lab-automation", json={"assistant_max_tool_calls": bad_calls},
        )
        assert refused.status_code == 422


@pytest.mark.asyncio
async def test_switching_provider_requires_a_key_for_the_new_origin(
    admin_client, monkeypatch, _isolated_data_dir,
):
    monkeypatch.setenv("LAB_ASSISTANT_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setattr("app.routers.system.audit_service.record", AsyncMock())
    secret_vault.set_secret("lab_assistant_api_key", "example-original", _isolated_data_dir)
    update = {"assistant_base_url": "https://api.meta.ai/v1", "assistant_model": "muse-spark-1.3"}
    path = "/api/system/settings/lab-automation"

    rejected = await admin_client.put(path, json=update)
    assert rejected.status_code == 422
    assert "API key for the new endpoint" in rejected.json()["message"]
    assert get_settings().LAB_ASSISTANT_BASE_URL == "https://openrouter.ai/api/v1"
    assert secret_vault.get_secret("lab_assistant_api_key", _isolated_data_dir) == "example-original"

    accepted = await admin_client.put(path, json={**update, "assistant_api_key": "example-replacement"})
    assert accepted.status_code == 200
    assert get_settings().LAB_ASSISTANT_BASE_URL == update["assistant_base_url"]
    assert secret_vault.get_secret("lab_assistant_api_key", _isolated_data_dir) == "example-replacement"


@pytest.mark.asyncio
async def test_a_cleared_vault_key_does_not_forward_an_environment_key_to_a_new_origin(
    admin_client, monkeypatch,
):
    monkeypatch.setenv("LAB_ASSISTANT_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("LAB_ASSISTANT_API_KEY", "example-environment-key")
    monkeypatch.setattr("app.routers.system.audit_service.record", AsyncMock())
    probe = AsyncMock(return_value={"message": "probe"})
    monkeypatch.setattr("app.routers.system.lab_assistant_model.test_provider_connection", probe)
    path = "/api/system/settings/lab-automation"
    changed = await admin_client.put(path, json={
        "assistant_base_url": "https://api.meta.ai/v1",
        "assistant_model": "muse-spark-1.3",
        "assistant_api_key": "example-vault-key",
    })
    assert changed.status_code == 200

    cleared = await admin_client.put(path, json={"clear_api_key": True})
    assert cleared.json()["data"]["assistant_api_key_source"] == "none"
    assert get_settings().LAB_ASSISTANT_API_KEY == ""
    assert (await admin_client.post(f"{path}/test")).status_code == 200
    assert probe.await_args.kwargs["api_key"] == ""


@pytest.mark.asyncio
async def test_provider_settings_write_failure_restores_the_original_key(
    admin_client, monkeypatch, _isolated_data_dir,
):
    monkeypatch.setenv("LAB_ASSISTANT_BASE_URL", "https://openrouter.ai/api/v1")
    secret_vault.set_secret("lab_assistant_api_key", "example-original", _isolated_data_dir)
    replace = Path.replace

    def fail_write(staged, target):
        if target == _isolated_data_dir / "system-settings.json":
            raise OSError("simulated write failure")
        return replace(staged, target)

    monkeypatch.setattr(Path, "replace", fail_write)
    response = await admin_client.put("/api/system/settings/lab-automation", json={
        "assistant_base_url": "https://api.meta.ai/v1",
        "assistant_api_key": "example-replacement",
    })
    assert response.status_code == 500
    assert get_settings().LAB_ASSISTANT_BASE_URL == "https://openrouter.ai/api/v1"
    assert secret_vault.get_secret("lab_assistant_api_key", _isolated_data_dir) == "example-original"


@pytest.mark.asyncio
async def test_anthropic_native_streaming_and_connection_probe():
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        if request.headers.get("accept") == "text/event-stream":
            sse = "\n".join([
                'data: {"type":"message_start","message":{"usage":{"input_tokens":42}}}',
                'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"{\\"reply\\":\\"Hello\\"}"}}',
                'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":9}}',
                'data: {"type":"message_stop"}',
                "",
            ])
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"id": "msg_1", "content": [{"type": "text", "text": "OK"}]})

    transport = httpx.MockTransport(handler)
    completion = await lab_assistant_model.stream_completion(
        base_url="https://api.anthropic.com/v1",
        model="claude-sonnet-4-20250514",
        api_key="sk-ant-test-key",
        protocol="anthropic",
        temperature=0.2,
        messages=[
            {"role": "system", "content": "You are a lab assistant."},
            {"role": "user", "content": "Say hello."},
        ],
        transport=transport,
    )
    assert completion.text == '{"reply":"Hello"}'
    assert completion.prompt_tokens == 42
    assert completion.completion_tokens == 9
    assert captured_requests[0].url == httpx.URL("https://api.anthropic.com/v1/messages")
    assert captured_requests[0].headers["x-api-key"] == "sk-ant-test-key"
    assert captured_requests[0].headers["anthropic-version"] == "2026-10-21"
    sent_body = json.loads(captured_requests[0].content)
    assert sent_body["system"] == "You are a lab assistant."
    assert sent_body["messages"] == [{"role": "user", "content": "Say hello."}]

    probe = await lab_assistant_model.test_provider_connection(
        base_url="https://api.anthropic.com/v1",
        model="claude-sonnet-4-20250514",
        api_key="sk-ant-test-key",
        protocol="anthropic",
        transport=transport,
    )
    assert probe["ok"] is True
    assert probe["status"] == 200
    assert "sk-ant-test-key" not in json.dumps(probe)


@pytest.mark.asyncio
async def test_connection_test_endpoint_uses_vault_key_only_for_same_origin(
    admin_client, monkeypatch, _isolated_data_dir
):
    secret_vault.set_secret("lab_assistant_api_key", "sk-vault-probe-key", _isolated_data_dir)
    monkeypatch.setenv("LAB_ASSISTANT_BASE_URL", "https://api.openai.com/v1")
    get_settings.cache_clear()

    mock_probe = AsyncMock(
        return_value={
            "ok": True,
            "status": 200,
            "latency_ms": 120,
            "message": "Connected to gpt-4.1-mini (120 ms).",
            "provider_url": "https://api.openai.com/v1/chat/completions",
            "model": "gpt-4.1-mini",
        }
    )
    monkeypatch.setattr("app.routers.system.lab_assistant_model.test_provider_connection", mock_probe)

    # Same origin as saved LAB_ASSISTANT_BASE_URL -> attaches stored vault key.
    resp = await admin_client.post(
        "/api/system/settings/lab-automation/test",
        json={
            "assistant_provider": "openai",
            "assistant_protocol": "openai_compat",
            "assistant_base_url": "https://api.openai.com/v1",
            "assistant_model": "gpt-4.1-mini",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["ok"] is True
    assert mock_probe.await_args.kwargs["api_key"] == "sk-vault-probe-key"

    # Different origin -> must NOT leak the stored vault key.
    other = await admin_client.post(
        "/api/system/settings/lab-automation/test",
        json={
            "assistant_provider": "custom",
            "assistant_protocol": "openai_compat",
            "assistant_base_url": "https://attacker.example/v1",
            "assistant_model": "gpt-4.1-mini",
        },
    )
    assert other.status_code == 200
    assert mock_probe.await_args.kwargs["api_key"] == ""


def test_provider_preset_inference():
    assert lab_assistant_providers.infer_provider_id("https://openrouter.ai/api/v1") == "openrouter"
    assert lab_assistant_providers.infer_provider_id("https://api.anthropic.com/v1") == "anthropic"
    assert lab_assistant_providers.infer_provider_id("https://api.openai.com/v1") == "openai"
    assert lab_assistant_providers.infer_provider_id("https://generativelanguage.googleapis.com/v1beta/openai") == "gemini"
    assert lab_assistant_providers.infer_provider_id("https://api.meta.ai/v1") == "meta"
    assert lab_assistant_providers.infer_provider_id("https://api.llama.com/compat/v1") == "meta"
    assert lab_assistant_providers.infer_provider_id("http://127.0.0.1:11434/v1") == "ollama"
    assert lab_assistant_providers.infer_provider_id("https://llm.internal.example/v1") == "custom"


@pytest.mark.asyncio
async def test_review_roles_are_validated_and_round_trip(admin_client, monkeypatch):
    """#562: the roles that may use review mode are a runtime-editable Lab Automation setting."""
    monkeypatch.setattr("app.routers.system.audit_service.record", AsyncMock())
    settings = (await admin_client.get("/api/system/settings")).json()["data"]["lab_automation"]
    assert settings["assistant_review_roles"] == ["admin", "editor", "user"]

    resp = await admin_client.put(
        "/api/system/settings/lab-automation", json={"assistant_review_roles": ["Admin", "editor", "admin"]},
    )
    assert resp.status_code == 200, resp.text
    settings = (await admin_client.get("/api/system/settings")).json()["data"]["lab_automation"]
    assert settings["assistant_review_roles"] == ["admin", "editor"]
    assert get_settings().LAB_ASSISTANT_REVIEW_ROLES == ["admin", "editor"]

    resp = await admin_client.put("/api/system/settings/lab-automation", json={"assistant_review_roles": ["root"]})
    assert resp.status_code == 422 and "review mode role" in resp.json()["message"]
    resp = await admin_client.put("/api/system/settings/lab-automation", json={"assistant_review_roles": "admin"})
    assert resp.status_code == 422
    resp = await admin_client.put("/api/system/settings/lab-automation", json={"assistant_review_roles": []})
    assert resp.status_code == 200
    assert get_settings().LAB_ASSISTANT_REVIEW_ROLES == []
    assert (await admin_client.get("/api/system/settings")).json()["data"]["lab_automation"]["assistant_review_roles"] == []


@pytest.mark.asyncio
async def test_autonomous_settings_are_validated_and_round_trip(admin_client, monkeypatch):
    """#563: Autonomous mode is off by default, for administrators only, with caps held to their ranges."""
    monkeypatch.setattr("app.routers.system.audit_service.record", AsyncMock())
    settings = (await admin_client.get("/api/system/settings")).json()["data"]["lab_automation"]
    assert settings["assistant_autonomous_enabled"] is False
    assert settings["assistant_autonomous_roles"] == ["admin"]
    assert settings["assistant_autonomous_max_minutes"] == 30
    assert settings["assistant_autonomous_max_plans"] == 20
    assert settings["assistant_autonomous_max_config_lines"] == 200

    resp = await admin_client.put("/api/system/settings/lab-automation", json={
        "assistant_autonomous_enabled": True, "assistant_autonomous_roles": ["Editor", "admin", "editor"],
        "assistant_autonomous_max_minutes": 60, "assistant_autonomous_max_plans": 50,
        "assistant_autonomous_max_config_lines": 0,
    })
    assert resp.status_code == 200, resp.text
    current = get_settings()
    assert current.LAB_ASSISTANT_AUTONOMOUS_ENABLED is True
    assert current.LAB_ASSISTANT_AUTONOMOUS_ROLES == ["editor", "admin"]
    assert (current.LAB_ASSISTANT_AUTONOMOUS_MAX_MINUTES, current.LAB_ASSISTANT_AUTONOMOUS_MAX_PLANS,
            current.LAB_ASSISTANT_AUTONOMOUS_MAX_CONFIG_LINES) == (60, 50, 0)
    settings = (await admin_client.get("/api/system/settings")).json()["data"]["lab_automation"]
    assert settings["assistant_autonomous_roles"] == ["editor", "admin"]

    for field, value in (
        ("assistant_autonomous_max_minutes", 61), ("assistant_autonomous_max_minutes", 4),
        ("assistant_autonomous_max_plans", 0), ("assistant_autonomous_max_plans", 51),
        ("assistant_autonomous_max_config_lines", -1), ("assistant_autonomous_max_config_lines", 1001),
        ("assistant_autonomous_roles", ["root"]), ("assistant_autonomous_roles", "admin"),
    ):
        resp = await admin_client.put("/api/system/settings/lab-automation", json={field: value})
        assert resp.status_code == 422, (field, value, resp.text)
    resp = await admin_client.put("/api/system/settings/lab-automation", json={"assistant_autonomous_roles": ["x"]})
    assert "autonomous mode role" in resp.json()["message"]
    assert get_settings().LAB_ASSISTANT_AUTONOMOUS_MAX_MINUTES == 60


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["assistant_autonomous_enabled", "assistant_enabled", "assistant_tools_enabled"])
async def test_turning_autonomous_mode_off_ends_live_sessions_at_once(admin_client, monkeypatch, field):
    """#563: a switch turned off ends every live Autonomous session now, like Stop, not at its next change."""
    from app.services import lab_assistant as service_module
    from app.services import lab_assistant_autonomy as autonomy

    record = AsyncMock()
    monkeypatch.setattr("app.routers.system.audit_service.record", record)
    service = LabAssistantService()
    monkeypatch.setattr(service_module, "lab_assistant", service)
    on = {"assistant_enabled": True, "assistant_tools_enabled": True, "assistant_autonomous_enabled": True}
    assert (await admin_client.put("/api/system/settings/lab-automation", json=on)).status_code == 200

    def live(name):
        grant = autonomy.AutonomyGrant(
            id=name * 32, user="alice", conversation_id="c" * 32, lab_path="team/x.json", lab_id="l",
            created_at=service_module._now(), expires_at=service_module._now() + 600, duration_s=600, max_plans=5,
            max_config_lines=0,
        )
        service._grants[grant.id] = grant
        return grant

    kept = live("a")
    resp = await admin_client.put("/api/system/settings/lab-automation", json={"assistant_max_tool_calls": 10})
    assert resp.status_code == 200 and kept.live

    resp = await admin_client.put("/api/system/settings/lab-automation", json={field: False})
    assert resp.status_code == 200
    assert (kept.state, kept.end_reason) == ("revoked", "autonomy_disabled")
    await service.settle()
    ended = [entry for entry in record.await_args_list if entry.args[0] == "assistant.autonomy.end"]
    assert len(ended) == 1 and ended[0].kwargs["detail"]["end_reason"] == "autonomy_disabled"
