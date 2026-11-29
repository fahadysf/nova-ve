# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""The MCP endpoint as wired into the real application (#438).

``test_mcp_endpoint.py`` pins the transport against fakes. This one runs the
same path through ``app.main``: the router where it is mounted, the real
``authenticate_pat`` over SQLite, a token in its real format, and the real
operation registry behind it.
"""

import json

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import get_db
from app.main import app
from app.services import api_tokens
from tests.api_token_fakes import AsyncFacade, account, bearer, seed, token_engine, user_row

pytestmark = pytest.mark.asyncio

BASE = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
SUPPORTED = ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"]


def rpc(method, params=None, request_id=1):
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    return message


@pytest.fixture
def engine(tmp_path):
    engine = token_engine(tmp_path / "mcp.db")
    yield engine
    engine.dispose()


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    monkeypatch.setattr(get_settings(), "MCP_ENABLED", True)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: AsyncFacade(engine))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as api:
        yield api


async def mint(engine, *scopes):
    """A token in its real format for an account that now exists, with the
    headers a legacy client sends after ``initialize``."""
    seed(engine, user_row("alice"))
    db = AsyncFacade(engine)
    row, secret = await api_tokens.issue_token(db, account("alice"), name="client", scopes=list(scopes), expires_in_days=30)
    return row, secret, {**BASE, **bearer(secret), "MCP-Protocol-Version": "2025-06-18"}


async def test_a_real_token_reaches_the_real_registry_through_the_mounted_endpoint(client, engine):
    _, secret, headers = await mint(engine, "labs:read")
    params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}}
    initialized = await client.post("/mcp", headers=headers, json=rpc("initialize", params))
    assert initialized.status_code == 200 and "mcp-session-id" not in initialized.headers
    assert initialized.json()["result"]["capabilities"] == {"tools": {}, "resources": {}, "prompts": {}}
    announced = await client.post("/mcp", headers=headers, json=rpc("notifications/initialized", request_id=None))
    assert announced.status_code == 202

    listed = await client.post("/mcp", headers=headers, json=rpc("tools/list"))
    names = {tool["name"] for tool in listed.json()["result"]["tools"]}
    assert {"whoami", "list_labs", "get_lab"} <= names and not {"build_lab", "rename_node"} & names

    who = await client.post("/mcp", headers=headers, json=rpc("tools/call", {"name": "whoami"}))
    assert who.json()["result"]["structuredContent"]["data"]["username"] == "alice"

    denied = await client.post("/mcp", headers=headers, json=rpc("tools/call", {"name": "build_lab"}))
    result = denied.json()["result"]
    assert denied.status_code == 200 and result["isError"] is True
    assert json.loads(result["content"][0]["text"])["code"] == 403

    for response in (initialized, announced, listed, who, denied):
        assert secret not in response.text  # the credential is never echoed


async def test_revoking_a_real_token_takes_effect_on_the_next_request(client, engine):
    row, secret, headers = await mint(engine, "labs:read")
    assert (await client.post("/mcp", headers=headers, json=rpc("tools/list"))).status_code == 200
    await api_tokens.revoke_token(AsyncFacade(engine), "alice", row.id)
    revoked = await client.post("/mcp", headers=headers, json=rpc("tools/list"))
    assert revoked.status_code == 401
    assert 'error="invalid_token"' in revoked.headers["www-authenticate"]
    assert secret not in revoked.text


async def test_the_real_endpoint_speaks_the_modern_revision_too(client, engine):
    _, secret, headers = await mint(engine, "labs:read")
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
    headers.update({"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "server/discover"})
    discovered = await client.post("/mcp", headers=headers, json=rpc("server/discover", {"_meta": meta}))
    assert discovered.status_code == 200
    assert discovered.json()["result"]["supportedVersions"] == SUPPORTED
    assert secret not in discovered.text


async def test_the_mounted_endpoint_refuses_other_methods_and_stays_out_of_the_rest_spec(client, engine):
    await mint(engine, "labs:read")
    refused = await client.get("/mcp", headers=BASE)
    assert refused.status_code == 405 and refused.headers["allow"] == "POST"
    assert "/mcp" not in app.openapi()["paths"]


async def test_a_disabled_endpoint_is_unavailable_on_the_real_app(engine, monkeypatch):
    monkeypatch.setattr(get_settings(), "MCP_ENABLED", False)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: AsyncFacade(engine))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as api:
        response = await api.post("/mcp", headers=BASE, json=rpc("ping"))
    assert response.status_code == 404 and response.json()["error"]["data"] == {"reason": "mcp_disabled"}
