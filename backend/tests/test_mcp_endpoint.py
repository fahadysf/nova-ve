# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""The MCP endpoint over Streamable HTTP (#438).

The router is mounted on a private app with scripted fakes for the two things
other work streams own — ``authenticate_pat`` and the operation registry — so
these tests pin the transport's contract without a database or the
application's routers: what is refused at the door, which protocol revision
answers, and exactly what reaches the registry.
"""

import asyncio
import base64
import json
import logging
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.config import get_settings
from app.database import get_db
from app.routers import mcp_endpoint
from app.services.cluster.protocol import RELEASE_VERSION
from app.services.mcp import negotiation

pytestmark = pytest.mark.asyncio

TOKEN = "test-pat-438-plain"
OTHER_TOKEN = "test-pat-438-other"
BASE = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
AUTH = {"Authorization": f"Bearer {TOKEN}"}
LEGACY = {**BASE, **AUTH}  # a legacy request that states no version
MODERN_VERSION = negotiation.MODERN_VERSION
VERSION = negotiation.VERSION_HEADER
METHOD = negotiation.METHOD_HEADER
NAME = negotiation.NAME_HEADER
META = negotiation.META_VERSION
CAPS = negotiation.META_CLIENT_CAPABILITIES
SERVER_INFO = negotiation.SERVER_INFO_META
SUPPORTED = ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"]


def rpc(method, params=None, request_id=1):
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    return message


def modern(method, params=None, request_id=1, *, meta=None, version=MODERN_VERSION, name=None):
    """A conforming modern request: its headers and its body."""
    body = rpc(method, params, request_id)
    body.setdefault("params", {})["_meta"] = {META: version, CAPS: {}, **(meta or {})}
    headers = {**BASE, **AUTH, VERSION: version, METHOD: method}
    if name is not None:
        headers[NAME] = name
    return headers, body


def legacy(version):
    return {**BASE, **AUTH, VERSION: version}


def carried(result):
    """The JSON a text content block carries."""
    return json.loads(result["content"][0]["text"])


def principal(identifier, username="alice", scopes=("labs:read",)):
    return SimpleNamespace(id=identifier, credential_id=f"test-prefix-{identifier}",
                           user=SimpleNamespace(username=username, role="user"), scopes=set(scopes),
                           lab_prefix=None, permits_lab=lambda path: True)


def tool(name, description="A tool."):
    return {"name": name, "description": description, "inputSchema": {"type": "object", "properties": {}},
            "outputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}


class Db:
    """The session ``get_db`` yields."""


async def fake_db():
    yield Db()


class Authenticator:
    """Stands in for ``authenticate_pat``: a token is whatever ``tokens`` says."""

    def __init__(self):
        self.tokens = {TOKEN: principal(7), OTHER_TOKEN: principal(8, "bob")}
        self.calls = []
        self.sessions = []
        self.error = None

    async def __call__(self, db, raw_token):
        self.calls.append(raw_token)
        self.sessions.append(db)
        if self.error is not None:
            raise self.error
        return self.tokens.get(raw_token)


class RegistryToolError(ValueError):
    """The registry's domain failure, as ``app.services.mcp_tools.ToolError`` defines it."""

    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code = code
        self.details = details


class Registry:
    """Scripted stand-in for ``app.services.mcp_tools`` with the same surface."""

    ToolError = RegistryToolError

    def __init__(self):
        self.tools = [tool("whoami"), tool("get_lab")]
        self.resources = [{"uri": "nova-ve://catalog/templates", "name": "Template catalog", "mimeType": "application/json"}]
        self.templates = [{"uriTemplate": "nova-ve://labs/{path}", "name": "Lab topology", "mimeType": "application/json"}]
        self.prompts = [{"name": "lab_walkthrough", "description": "Summarise a lab.",
                         "arguments": [{"name": "lab", "required": True}]}]
        self.calls = []  # (method, *arguments) in call order
        self.result = {"structuredContent": {"data": {"ok": True}}, "content": [{"type": "text", "text": '{"ok": true}'}]}
        self.error = None  # raised by call_tool
        self.read_result = {"contents": [{"uri": "nova-ve://catalog/templates", "mimeType": "application/json", "text": "{}"}]}
        self.read_error = None
        self.prompt_result = {"description": "Summarise a lab.", "messages": [{"role": "user", "content": {"type": "text", "text": "lab"}}]}
        self.prompt_error = None
        self.behaviour = None  # replaces call_tool's body

    def list_tools(self, principal_):
        self.calls.append(("list_tools", principal_))
        return self.tools

    async def call_tool(self, request, principal_, raw_token, name, args):
        self.calls.append(("call_tool", request, principal_, raw_token, name, args))
        if self.behaviour is not None:
            return await self.behaviour()
        if self.error is not None:
            raise self.error
        return self.result

    def list_resources(self, principal_):
        self.calls.append(("list_resources", principal_))
        return self.resources

    def list_resource_templates(self, principal_):
        self.calls.append(("list_resource_templates", principal_))
        return self.templates

    async def read_resource(self, request, principal_, raw_token, uri):
        self.calls.append(("read_resource", request, principal_, raw_token, uri))
        if self.read_error is not None:
            raise self.read_error
        return self.read_result

    def list_prompts(self, principal_):
        self.calls.append(("list_prompts", principal_))
        return self.prompts

    def get_prompt(self, principal_, name, args):
        self.calls.append(("get_prompt", principal_, name, args))
        if self.prompt_error is not None:
            raise self.prompt_error
        return self.prompt_result


@pytest.fixture
def settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "MCP_ENABLED", True)
    monkeypatch.setattr(settings, "MCP_ALLOWED_ORIGINS", [])
    return settings


@pytest_asyncio.fixture
async def client(settings, monkeypatch):
    auth, registry = Authenticator(), Registry()
    monkeypatch.setattr(mcp_endpoint, "get_mcp_authenticator", lambda: auth)
    monkeypatch.setattr(mcp_endpoint, "get_mcp_registry", lambda: registry)
    monkeypatch.setattr(mcp_endpoint, "_inflight", mcp_endpoint.Inflight())
    monkeypatch.setattr(mcp_endpoint, "_auth_failures", OrderedDict())  # the refusal throttle starts empty
    app = FastAPI()
    app.dependency_overrides[get_db] = fake_db
    app.include_router(mcp_endpoint.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as api:
        api.mcp_auth, api.mcp_registry = auth, registry
        yield api


async def until(predicate, timeout=3.0):
    """Wait for concurrently running requests to reach a state."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, "requests did not reach the expected state in time"
        await asyncio.sleep(0.01)


# --- the door -----------------------------------------------------------------


async def test_a_disabled_endpoint_is_unavailable_not_unauthorised(client, settings):
    settings.MCP_ENABLED = False
    for method, body in (("POST", rpc("ping")), ("GET", None)):
        response = await client.request(method, "/mcp", headers=LEGACY, json=body)
        assert response.status_code == 404
        assert response.json()["error"]["data"] == {"reason": "mcp_disabled"}
    assert client.mcp_auth.calls == []


async def test_only_post_is_served(client):
    for method in ("GET", "PUT", "PATCH", "DELETE", "OPTIONS"):
        response = await client.request(method, "/mcp", headers=LEGACY)
        assert response.status_code == 405 and response.headers["allow"] == "POST"
        assert response.json()["error"] == {"code": 405, "message": "Method Not Allowed: the MCP endpoint accepts POST only.",
                                            "data": {"reason": "method_not_allowed"}}
    head = await client.request("HEAD", "/mcp", headers=LEGACY)
    assert head.status_code == 405 and head.content == b""
    assert client.mcp_auth.calls == []  # refused before any credential is consulted


async def test_content_types_are_enforced(client):
    plain = await client.post("/mcp", headers={**LEGACY, "Content-Type": "text/plain"}, content=json.dumps(rpc("ping")))
    assert plain.status_code == 415 and plain.json()["error"]["data"]["reason"] == "unsupported_media_type"
    for accept in ("application/json", "text/event-stream", "*/*"):
        response = await client.post("/mcp", headers={**LEGACY, "Accept": accept}, json=rpc("ping"))
        assert response.status_code == 406 and response.json()["error"]["data"]["reason"] == "not_acceptable"
    tolerant = {**LEGACY, "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json;q=0.9, text/event-stream;charset=utf-8"}
    assert (await client.post("/mcp", headers=tolerant, json=rpc("ping"))).json()["result"] == {}


async def test_every_refusal_is_a_json_rpc_error_object(client):
    """An MCP client parses the body of whatever comes back. It is never HTML."""
    refusals = [
        await client.get("/mcp", headers=LEGACY),
        await client.post("/mcp", headers={**LEGACY, "Content-Type": "text/html"}, content=b"<html>"),
        await client.post("/mcp", headers=BASE, json=rpc("ping")),
        await client.post("/mcp", headers=LEGACY, content=b"{"),
        await client.post("/mcp", headers=LEGACY, json=rpc("no/such_method")),
    ]
    for response in refusals:
        assert response.headers["content-type"].startswith("application/json")
        # A refusal to a request also echoes its id; nothing else is added.
        assert {"jsonrpc", "error"} <= set(response.json()) <= {"jsonrpc", "error", "id"}
        assert isinstance(response.json()["error"]["code"], int)


# --- Origin -------------------------------------------------------------------


async def test_a_request_without_an_origin_is_a_non_browser_client(client):
    assert (await client.post("/mcp", headers=LEGACY, json=rpc("ping"))).status_code == 200


async def test_a_present_origin_must_be_allow_listed_exactly(settings, client):
    settings.MCP_ALLOWED_ORIGINS = ["https://Console.Example.com:443", "http://localhost:5173"]
    for origin in ("https://console.example.com", "HTTPS://CONSOLE.EXAMPLE.COM:443", "http://localhost:5173"):
        assert (await client.post("/mcp", headers={**LEGACY, "Origin": origin}, json=rpc("ping"))).status_code == 200
    for origin in ("https://console.example.com.evil.test", "http://console.example.com", "https://console.example.com:8443",
                   "https://localhost:5173", "null"):
        response = await client.post("/mcp", headers={**LEGACY, "Origin": origin}, json=rpc("ping"))
        assert response.status_code == 403
        assert response.json()["error"]["data"] == {"reason": "origin_not_allowed"}
        assert origin not in response.text  # never echoed back


async def test_an_empty_allow_list_refuses_every_browser_origin_and_no_wildcard_exists(settings, client):
    evil = {**LEGACY, "Origin": "https://evil.test"}
    assert (await client.post("/mcp", headers=evil, json=rpc("ping"))).status_code == 403
    settings.MCP_ALLOWED_ORIGINS = ["*"]
    assert (await client.post("/mcp", headers=evil, json=rpc("ping"))).status_code == 403


async def test_the_origin_is_settled_before_the_credential(client):
    response = await client.post("/mcp", headers={**BASE, "Origin": "https://evil.test"}, json=rpc("ping"))
    assert response.status_code == 403 and client.mcp_auth.calls == []


async def test_more_than_one_origin_header_is_refused(client):
    response = await client.post("/mcp", headers=[*LEGACY.items(), ("Origin", "https://a.test"), ("Origin", "https://b.test")],
                                 json=rpc("ping"))
    assert response.status_code == 403


async def test_an_allow_listed_browser_origin_still_needs_a_bearer_token(settings, client):
    settings.MCP_ALLOWED_ORIGINS = ["https://console.example.com"]
    cookies = {"nova_session": "session", "nova_user": "alice"}
    response = await client.post("/mcp", headers={**BASE, "Origin": "https://console.example.com"}, cookies=cookies, json=rpc("ping"))
    assert response.status_code == 401 and client.mcp_auth.calls == []


# --- credentials ----------------------------------------------------------------


@pytest.mark.parametrize("authorization", [None, "", "Basic abc", "Token abc", "Bearer", "Bearer ", "Bearer a b", "abc"])
async def test_only_a_bearer_pat_authenticates(client, authorization):
    headers = dict(BASE)
    if authorization is not None:
        headers["Authorization"] = authorization
    response = await client.post("/mcp", headers=headers, json=rpc("ping"))
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer realm="nova-ve"'
    assert response.json()["error"]["data"] == {"reason": "unauthorized"}
    assert client.mcp_auth.calls == []  # nothing malformed reaches the database lookup


async def test_a_browser_session_is_not_an_identity_on_this_endpoint(client):
    cookies = {"nova_session": "session", "nova_user": "alice"}
    response = await client.post("/mcp", headers=BASE, cookies=cookies, json=rpc("ping"))
    assert response.status_code == 401 and client.mcp_auth.calls == []


async def test_a_browser_session_never_widens_a_token_grant(client):
    cookies = {"nova_session": "session", "nova_user": "admin"}
    refused = await client.post("/mcp", headers={**BASE, "Authorization": "Bearer wrong"}, cookies=cookies, json=rpc("ping"))
    assert refused.status_code == 401
    accepted = await client.post("/mcp", headers=LEGACY, cookies=cookies, json=rpc("ping"))
    assert accepted.status_code == 200


async def test_the_bearer_scheme_is_case_insensitive_and_must_appear_once(client):
    lowered = await client.post("/mcp", headers={**BASE, "Authorization": f"bEaReR {TOKEN}"}, json=rpc("ping"))
    assert lowered.status_code == 200
    doubled = await client.post("/mcp", headers=[*BASE.items(), ("Authorization", f"Bearer {TOKEN}"),
                                                 ("Authorization", f"Bearer {TOKEN}")], json=rpc("ping"))
    assert doubled.status_code == 401


async def test_a_refused_token_is_distinguished_from_a_missing_one(client):
    response = await client.post("/mcp", headers={**BASE, "Authorization": "Bearer revoked-or-expired"}, json=rpc("ping"))
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer realm="nova-ve", error="invalid_token"'
    assert "revoked-or-expired" not in response.text


async def test_the_token_is_revalidated_on_every_request(client):
    """Nothing is remembered between requests, so revocation lands on the very next call."""
    for _ in range(2):
        assert (await client.post("/mcp", headers=LEGACY, json=rpc("tools/list"))).status_code == 200
    del client.mcp_auth.tokens[TOKEN]  # revoked, or it expired
    refused = await client.post("/mcp", headers=LEGACY, json=rpc("tools/list", request_id=3))
    assert refused.status_code == 401
    assert refused.json()["error"]["data"] == {"reason": "unauthorized"}
    assert [call[0] for call in client.mcp_registry.calls] == ["list_tools", "list_tools"]
    assert client.mcp_auth.calls == [TOKEN, TOKEN, TOKEN]


async def test_the_authenticator_receives_the_injected_database_session(client):
    await client.post("/mcp", headers=LEGACY, json=rpc("ping"))
    assert len(client.mcp_auth.sessions) == 1 and isinstance(client.mcp_auth.sessions[0], Db)


async def test_a_failing_lookup_is_a_server_fault_not_a_rejected_token(client, caplog):
    client.mcp_auth.error = RuntimeError(f"database unavailable for {TOKEN}")
    with caplog.at_level(logging.ERROR):
        response = await client.post("/mcp", headers=LEGACY, json=rpc("ping"))
    assert response.status_code == 500
    assert response.json()["error"]["data"] == {"reason": "internal_error"}
    assert "www-authenticate" not in response.headers
    assert TOKEN not in response.text and "database unavailable" not in response.text
    assert "database unavailable" in caplog.text and "[redacted]" in caplog.text and TOKEN not in caplog.text


# --- size and JSON-RPC shape -------------------------------------------------------


async def test_the_request_body_is_bounded(monkeypatch, client):
    monkeypatch.setattr(mcp_endpoint, "DEFAULT_MAX_BODY_BYTES", 96)
    padded = json.dumps(rpc("ping", {"padding": "x" * 200})).encode()
    declared = await client.post("/mcp", headers=LEGACY, content=padded)
    assert declared.status_code == 413
    assert declared.json()["error"]["data"] == {"reason": "payload_too_large", "limit_bytes": 96}

    async def chunked():  # no Content-Length: cut off while streaming
        yield b'{"jsonrpc":"2.0","method":"ping","id":1,"params":{"p":"' + b"x" * 200
    streamed = await client.post("/mcp", headers=LEGACY, content=chunked())
    assert streamed.status_code == 413

    exact = json.dumps(rpc("ping")).encode()
    assert (await client.post("/mcp", headers=LEGACY, content=exact)).status_code == 200
    assert client.mcp_registry.calls == []


@pytest.mark.parametrize("body,code,has_id", [
    (b"{", -32700, False),
    (b"[{}]", -32600, False),
    (b'{"jsonrpc":"1.0","method":"ping","id":1}', -32600, True),
    (b'{"jsonrpc":"2.0","method":"ping","id":null}', -32600, False),
    (b'{"jsonrpc":"2.0","id":4,"result":{}}', -32600, True),
    (b'{"jsonrpc":"2.0","method":"tools/call","id":4,"params":[]}', -32602, True),
    (b'{"jsonrpc":"2.0","method":"tools/list","id":4,"params":{"_meta":7}}', -32602, True),
])
async def test_malformed_messages_are_refused_without_reaching_the_registry(client, body, code, has_id):
    response = await client.post("/mcp", headers=LEGACY, content=body)
    assert response.status_code == 200
    error = response.json()
    assert error["jsonrpc"] == "2.0" and error["error"]["code"] == code
    assert ("id" in error) is has_id  # echoed only when it could be read
    assert client.mcp_registry.calls == []


async def test_an_undecodable_body_takes_its_status_from_the_declared_version(client):
    assert (await client.post("/mcp", headers=LEGACY, content=b"{")).status_code == 200
    assert (await client.post("/mcp", headers=legacy("2025-06-18"), content=b"{")).status_code == 200
    assert (await client.post("/mcp", headers=legacy(MODERN_VERSION), content=b"{")).status_code == 400


async def test_notifications_are_accepted_and_have_no_effect(client):
    for method in ("notifications/initialized", "notifications/cancelled", "notifications/unknown"):
        response = await client.post("/mcp", headers=LEGACY, json=rpc(method, request_id=None))
        assert response.status_code == 202 and response.content == b""
        modern_headers, modern_body = modern(method, request_id=None)
        assert (await client.post("/mcp", headers=modern_headers, json=modern_body)).status_code == 202
    assert client.mcp_registry.calls == []


async def test_refused_credentials_are_throttled_per_client_address(monkeypatch, client):
    """A burst of refused tokens from one address closes the door for that address,
    before the database or the audit trail are touched again."""
    monkeypatch.setattr(mcp_endpoint, "client_ip", lambda: "203.0.113.9")
    wrong = {**BASE, "Authorization": "Bearer wrong"}
    burst = [await client.post("/mcp", headers=wrong, json=rpc("ping")) for _ in range(mcp_endpoint._AUTH_FAILURE_LIMIT)]
    assert {response.status_code for response in burst} == {401}
    throttled = await client.post("/mcp", headers=wrong, json=rpc("ping"))
    assert throttled.status_code == 429
    assert throttled.json()["error"]["data"] == {"reason": "authentication_throttled"}
    assert int(throttled.headers["retry-after"]) >= 1
    assert len(client.mcp_auth.calls) == mcp_endpoint._AUTH_FAILURE_LIMIT  # it never reached the lookup
    # The throttle is by address, not by credential: while it holds, that
    # address is refused even with a valid token, and another is untouched.
    assert (await client.post("/mcp", headers=LEGACY, json=rpc("ping"))).status_code == 429
    monkeypatch.setattr(mcp_endpoint, "client_ip", lambda: "203.0.113.10")
    assert (await client.post("/mcp", headers=LEGACY, json=rpc("ping"))).status_code == 200


async def test_only_a_presented_and_refused_credential_counts_toward_the_throttle(monkeypatch, client):
    monkeypatch.setattr(mcp_endpoint, "client_ip", lambda: "203.0.113.9")
    for _ in range(mcp_endpoint._AUTH_FAILURE_LIMIT):
        assert (await client.post("/mcp", headers=BASE, json=rpc("ping"))).status_code == 401
        assert (await client.post("/mcp", headers={**BASE, "Authorization": "Basic x"}, json=rpc("ping"))).status_code == 401
    assert (await client.post("/mcp", headers=LEGACY, json=rpc("ping"))).status_code == 200
    assert client.mcp_auth.calls == [TOKEN]


# --- protocol revisions ------------------------------------------------------------


@pytest.mark.parametrize("requested,answered", [
    ("2025-11-25", "2025-11-25"), ("2025-06-18", "2025-06-18"), ("2025-03-26", "2025-03-26"),
    ("2024-11-05", "2025-11-25"), (MODERN_VERSION, "2025-11-25"), ("1.0.0", "2025-11-25"),
])
async def test_initialize_negotiates_a_legacy_revision_and_mints_no_session(client, requested, answered):
    params = {"protocolVersion": requested, "capabilities": {}, "clientInfo": {"name": "client", "version": "1"}}
    response = await client.post("/mcp", headers=LEGACY, json=rpc("initialize", params))
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["protocolVersion"] == answered
    assert result["capabilities"] == {"tools": {}, "resources": {}, "prompts": {}}
    assert result["serverInfo"] == {"name": "nova-ve", "version": RELEASE_VERSION}
    assert "idempotency" in result["instructions"]
    assert {"resultType", "ttlMs", "cacheScope"}.isdisjoint(result)  # a legacy result stays legacy-shaped
    assert "mcp-session-id" not in response.headers


@pytest.mark.parametrize("missing", ["protocolVersion", "capabilities", "clientInfo"])
async def test_initialize_needs_the_client_declaration(client, missing):
    params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}}
    del params[missing]
    response = await client.post("/mcp", headers=LEGACY, json=rpc("initialize", params))
    assert response.status_code == 200 and response.json()["error"]["code"] == -32602


async def test_a_sent_session_header_is_ignored_not_honoured(client):
    headers = {**LEGACY, "Mcp-Session-Id": "anything", "Last-Event-ID": "9"}
    response = await client.post("/mcp", headers=headers, json=rpc("ping"))
    assert response.status_code == 200 and "mcp-session-id" not in response.headers


async def test_a_request_without_a_version_header_speaks_the_first_revision(client):
    listed = (await client.post("/mcp", headers=LEGACY, json=rpc("tools/list"))).json()["result"]
    assert [tool_["name"] for tool_ in listed["tools"]] == ["whoami", "get_lab"]
    assert all("outputSchema" not in tool_ for tool_ in listed["tools"])
    called = (await client.post("/mcp", headers=LEGACY, json=rpc("tools/call", {"name": "whoami"}))).json()["result"]
    assert "structuredContent" not in called and called["content"][0]["text"] == '{"ok": true}'
    assert (await client.post("/mcp", headers=LEGACY, json=rpc("ping"))).json()["result"] == {}


@pytest.mark.parametrize("version", ["2025-06-18", "2025-11-25"])
async def test_the_version_header_selects_a_later_legacy_revision(client, version):
    listed = (await client.post("/mcp", headers=legacy(version), json=rpc("tools/list"))).json()["result"]
    assert all(tool_["outputSchema"] == {"type": "object"} for tool_ in listed["tools"])
    called = (await client.post("/mcp", headers=legacy(version), json=rpc("tools/call", {"name": "whoami"}))).json()["result"]
    assert called["structuredContent"] == {"data": {"ok": True}} and "resultType" not in called


@pytest.mark.parametrize("where", ["header", "header-and-body", "initialize"])
async def test_an_unsupported_version_is_refused_with_the_supported_list(client, where):
    if where == "initialize":
        params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}}
        response = await client.post("/mcp", headers=legacy("2024-11-05"), json=rpc("initialize", params, request_id="i"))
        requested = "2024-11-05"
    elif where == "header":
        response = await client.post("/mcp", headers=legacy("draft"), json=rpc("ping", request_id="i"))
        requested = "draft"
    else:
        headers, body = modern("tools/list", request_id="i", version="1999-01-01")
        response = await client.post("/mcp", headers=headers, json=body)
        requested = "1999-01-01"
    assert response.status_code == 400
    assert response.json() == {"jsonrpc": "2.0", "id": "i", "error": {
        "code": -32022, "message": "Unsupported protocol version", "data": {"supported": SUPPORTED, "requested": requested}}}
    assert client.mcp_registry.calls == []


async def test_a_modern_request_needs_its_version_header(client):
    headers, body = modern("tools/list")
    del headers[VERSION]
    response = await client.post("/mcp", headers=headers, json=body)
    assert response.status_code == 400 and response.json()["error"]["code"] == -32020


@pytest.mark.parametrize("header_version,meta_version", [(MODERN_VERSION, "2025-06-18"), ("2025-06-18", MODERN_VERSION)])
async def test_the_version_header_and_the_body_must_agree(client, header_version, meta_version):
    headers, body = modern("tools/list", meta={META: meta_version})
    headers[VERSION] = header_version
    response = await client.post("/mcp", headers=headers, json=body)
    assert response.status_code == 400 and response.json()["error"]["code"] == -32020
    assert client.mcp_registry.calls == []


def drop_meta(headers, body):
    body["params"].pop("_meta")


def drop_capabilities(headers, body):
    body["params"]["_meta"].pop(CAPS)


def drop_method_header(headers, body):
    headers.pop(METHOD)


def disagree_on_method(headers, body):
    headers[METHOD] = "tools/list"


def drop_name_header(headers, body):
    headers.pop(NAME)


def disagree_on_name(headers, body):
    headers[NAME] = "other"


def offer_client_input(headers, body):
    body["params"]["inputResponses"] = {"approval": {"action": "accept"}}


@pytest.mark.parametrize("mutate,code", [
    (drop_meta, -32602), (drop_capabilities, -32602), (drop_method_header, -32020),
    (disagree_on_method, -32020), (drop_name_header, -32020), (disagree_on_name, -32020),
    (offer_client_input, -32602),
])
async def test_a_modern_request_needs_its_metadata_and_mirrored_headers(client, mutate, code):
    headers, body = modern("tools/call", {"name": "whoami"}, request_id="c", name="whoami")
    mutate(headers, body)
    response = await client.post("/mcp", headers=headers, json=body)
    assert response.status_code == 400
    assert response.json()["id"] == "c" and response.json()["error"]["code"] == code
    assert client.mcp_registry.calls == []


async def test_a_modern_name_header_may_be_base64_encoded(client):
    headers, body = modern("tools/call", {"name": "lab/é"}, name="lab/é")
    headers[NAME] = "=?base64?" + base64.b64encode("lab/é".encode()).decode() + "?="
    response = await client.post("/mcp", headers=headers, json=body)
    assert response.status_code == 200 and client.mcp_registry.calls[0][4] == "lab/é"


async def test_a_legacy_request_with_a_mirrored_header_must_agree_with_the_body(client):
    response = await client.post("/mcp", headers={**LEGACY, METHOD: "ping"}, json=rpc("tools/list"))
    assert response.status_code == 400 and response.json()["error"]["code"] == -32020


async def test_server_discover_advertises_exactly_what_is_served(client):
    headers, body = modern("server/discover")
    response = await client.post("/mcp", headers=headers, json=body)
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["supportedVersions"] == SUPPORTED
    assert result["capabilities"] == {"tools": {}, "resources": {"subscribe": True}, "prompts": {}}
    assert (result["resultType"], result["cacheScope"]) == ("complete", "public") and result["ttlMs"] >= 0
    assert result["_meta"] == {SERVER_INFO: {"name": "nova-ve", "version": RELEASE_VERSION}}
    assert client.mcp_registry.calls == []  # discovering the server needs no lab access


async def test_modern_results_carry_the_revision_fields(client):
    headers, body = modern("tools/list")
    listed = (await client.post("/mcp", headers=headers, json=body)).json()["result"]
    assert (listed["resultType"], listed["cacheScope"], listed["ttlMs"]) == ("complete", "private", 0)
    assert listed["_meta"] == {SERVER_INFO: {"name": "nova-ve", "version": RELEASE_VERSION}}
    assert listed["tools"][0]["outputSchema"] == {"type": "object"}
    headers, body = modern("tools/call", {"name": "whoami"}, name="whoami")
    called = (await client.post("/mcp", headers=headers, json=body)).json()["result"]
    assert called["resultType"] == "complete" and called["structuredContent"] == {"data": {"ok": True}}
    headers, body = modern("resources/read", {"uri": "nova-ve://catalog/templates"}, name="nova-ve://catalog/templates")
    read = (await client.post("/mcp", headers=headers, json=body)).json()["result"]
    assert (read["resultType"], read["cacheScope"], read["ttlMs"]) == ("complete", "private", 0)
    for method, key in (("resources/templates/list", "resourceTemplates"), ("prompts/list", "prompts")):
        headers, body = modern(method)
        result = (await client.post("/mcp", headers=headers, json=body)).json()["result"]
        assert [item["name"] for item in result[key]] and result["cacheScope"] == "private"


@pytest.mark.parametrize("method", ["initialize", "ping"])
async def test_methods_the_modern_revision_removed_are_not_found_there(client, method):
    params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}} \
        if method == "initialize" else None
    headers, body = modern(method, params)
    response = await client.post("/mcp", headers=headers, json=body)
    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == -32601 and error["data"]["hint"].startswith(f"{method} was removed")
    assert error["data"]["supported"] == SUPPORTED


@pytest.mark.parametrize("method", ["resources/subscribe", "resources/unsubscribe", "logging/setLevel",
                                    "completion/complete", "sampling/createMessage", "no/such_method"])
async def test_methods_that_are_not_served_are_not_found(client, method):
    old = await client.post("/mcp", headers=LEGACY, json=rpc(method))
    assert old.status_code == 200 and old.json()["error"] == {"code": -32601, "message": f"Method not found: {method}"}
    headers, body = modern(method)
    new = await client.post("/mcp", headers=headers, json=body)
    assert new.status_code == 404 and new.json()["error"]["code"] == -32601
    # A 404 that carries a JSON-RPC body is an unknown method, not a disabled endpoint.
    assert new.json()["jsonrpc"] == "2.0" and "mcp-session-id" not in new.headers
    assert client.mcp_registry.calls == []


# --- dispatch -----------------------------------------------------------------------


async def test_discovery_hands_the_registry_the_principal_and_pages_through_the_list(client):
    client.mcp_registry.tools = [tool(f"tool_{i:03d}") for i in range(250)]
    names, cursor, pages = [], None, 0
    while True:
        result = (await client.post("/mcp", headers=LEGACY, json=rpc("tools/list", {"cursor": cursor} if cursor else None))).json()["result"]
        names += [item["name"] for item in result["tools"]]
        assert client.mcp_registry.calls[-1][1] is client.mcp_auth.tokens[TOKEN]  # the authenticated principal, every page
        pages += 1
        cursor = result.get("nextCursor")
        if not cursor:
            break
    assert names == [f"tool_{i:03d}" for i in range(250)] and pages == 3


async def test_a_cursor_belongs_to_one_credential_and_one_list(client):
    client.mcp_registry.tools = [tool(f"tool_{i:03d}") for i in range(150)]
    first = (await client.post("/mcp", headers=LEGACY, json=rpc("tools/list"))).json()["result"]
    cursor = first["nextCursor"]
    assert len(first["tools"]) == 100
    invalid = {"code": -32602, "message": "Invalid cursor"}

    def continue_with(headers, cursor_value):
        return client.post("/mcp", headers=headers, json=rpc("tools/list", {"cursor": cursor_value}))

    # Another credential may not continue this page, even with an identical list.
    other = await continue_with({**BASE, "Authorization": f"Bearer {OTHER_TOKEN}"}, cursor)
    assert other.status_code == 200 and other.json()["error"] == invalid
    # The list changed since the cursor was issued: start over rather than skip or repeat.
    client.mcp_registry.tools.append(tool("new"))
    assert (await continue_with(LEGACY, cursor)).json()["error"] == invalid
    for forged in ("", "not-a-cursor", "aGVsbG8"):
        assert (await continue_with(LEGACY, forged)).json()["error"] == invalid
    headers, body = modern("prompts/list")
    body["params"]["cursor"] = cursor
    reused = await client.post("/mcp", headers=headers, json=body)
    assert reused.status_code == 400 and reused.json()["error"]["code"] == -32602


async def test_an_empty_discovery_is_an_empty_page(client):
    client.mcp_registry.tools, client.mcp_registry.resources, client.mcp_registry.templates, client.mcp_registry.prompts = [], [], [], []
    for method, key in (("tools/list", "tools"), ("resources/list", "resources"),
                        ("resources/templates/list", "resourceTemplates"), ("prompts/list", "prompts")):
        result = (await client.post("/mcp", headers=LEGACY, json=rpc(method))).json()["result"]
        assert result == {key: []}


async def test_a_tool_call_hands_the_registry_exactly_what_was_authenticated(client):
    params = {"name": "get_lab", "arguments": {"lab": "team/exercise.json", "detail": "full"}}
    response = await client.post("/mcp", headers=legacy("2025-06-18"), json=rpc("tools/call", params, request_id="call-1"))
    assert response.status_code == 200 and response.json()["id"] == "call-1"
    [(method, request, principal_, raw_token, name, args)] = client.mcp_registry.calls
    assert (method, name, args) == ("call_tool", "get_lab", params["arguments"])
    assert raw_token == TOKEN and principal_ is client.mcp_auth.tokens[TOKEN]
    assert request.scope["type"] == "http" and request.app is not None  # the real request, for the registry's REST loopback
    # The credential is named for the audit writer exactly as a REST request names it.
    assert request.state.api_token is principal_ and request.scope["nova_ve_credential"] == principal_.credential_id
    assert TOKEN not in response.text


async def test_absent_arguments_are_an_empty_object(client):
    for params in ({"name": "whoami"}, {"name": "whoami", "arguments": None}):
        await client.post("/mcp", headers=LEGACY, json=rpc("tools/call", params))
    assert [call[5] for call in client.mcp_registry.calls] == [{}, {}]


@pytest.mark.parametrize("params", [
    {}, {"name": ""}, {"name": 5}, {"name": "whoami", "arguments": []},
    {"name": "whoami", "arguments": "x"}, {"name": "bad\x00name"}, {"name": "x" * 129},
])
async def test_invalid_tool_parameters_never_reach_the_registry(client, params):
    response = await client.post("/mcp", headers=LEGACY, json=rpc("tools/call", params, request_id=9))
    assert response.status_code == 200
    assert response.json()["id"] == 9 and response.json()["error"]["code"] == -32602
    headers, body = modern("tools/call", params, name="whoami")
    refused = await client.post("/mcp", headers=headers, json=body)
    assert refused.status_code == 400 and refused.json()["error"]["code"] in (-32602, -32020)
    assert client.mcp_registry.calls == []


@pytest.mark.parametrize("method,params", [
    ("resources/read", {}), ("resources/read", {"uri": ""}), ("resources/read", {"uri": 7}),
    ("prompts/get", {}), ("prompts/get", {"name": "lab_walkthrough", "arguments": ["lab"]}),
    ("prompts/get", {"name": "lab_walkthrough", "arguments": {"lab": 7}}),
    ("tools/list", {"cursor": 5}), ("tools/list", {"cursor": "x" * 2000}),
])
async def test_invalid_parameters_of_other_methods_never_reach_the_registry(client, method, params):
    response = await client.post("/mcp", headers=LEGACY, json=rpc(method, params))
    assert response.status_code == 200 and response.json()["error"]["code"] == -32602
    assert client.mcp_registry.calls == []


async def test_reads_and_prompts_reach_the_registry_with_the_credential(client):
    uri = "nova-ve://catalog/templates"
    read = (await client.post("/mcp", headers=LEGACY, json=rpc("resources/read", {"uri": uri}))).json()["result"]
    assert read == client.mcp_registry.read_result
    assert client.mcp_registry.calls[-1][2:] == (client.mcp_auth.tokens[TOKEN], TOKEN, uri)
    got = (await client.post("/mcp", headers=LEGACY, json=rpc("prompts/get", {"name": "lab_walkthrough", "arguments": {"lab": "a.json"}}))).json()["result"]
    assert got == client.mcp_registry.prompt_result
    assert client.mcp_registry.calls[-1][1:] == (client.mcp_auth.tokens[TOKEN], "lab_walkthrough", {"lab": "a.json"})


async def test_a_tool_failure_is_a_result_the_model_can_act_on_not_a_protocol_error(client):
    client.mcp_registry.result = {"isError": True, "content": [{"type": "text", "text": '{"code":403,"message":"Tool unavailable to this credential."}'}]}
    for headers in (LEGACY, None):
        if headers is None:
            headers, body = modern("tools/call", {"name": "build_lab"}, name="build_lab")
            request = client.post("/mcp", headers=headers, json=body)
        else:
            request = client.post("/mcp", headers=headers, json=rpc("tools/call", {"name": "build_lab"}))
        response = await request
        assert response.status_code == 200
        body_json = response.json()
        assert "error" not in body_json and body_json["result"]["isError"] is True
        assert carried(body_json["result"]) == {"code": 403, "message": "Tool unavailable to this credential."}


async def test_an_error_the_registry_raises_becomes_a_tool_error_in_the_registry_s_own_shape(client):
    from app.services.lab_lock import LabLockTimeout

    ToolError = client.mcp_registry.ToolError

    for error, expected in [
        (ToolError(403, "Lab access denied.", [{"loc": ["lab"], "msg": "denied", "type": "value_error"}]),
         {"code": 403, "message": "Lab access denied.", "fields": [{"loc": ["lab"], "msg": "denied", "type": "value_error"}]}),
        (LabLockTimeout("Lab is busy; retry in 2s"), {"code": 503, "message": "Lab is busy; retry in 2s"}),
    ]:
        client.mcp_registry.error = error
        response = await client.post("/mcp", headers=LEGACY, json=rpc("tools/call", {"name": "get_lab"}))
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["isError"] is True and carried(result) == expected and "structuredContent" not in result


async def test_an_unexpected_failure_is_internal_and_its_detail_stays_in_the_log(client, caplog):
    ToolError = client.mcp_registry.ToolError

    client.mcp_registry.error = RuntimeError(f"secret internal detail for {TOKEN}")
    with caplog.at_level(logging.ERROR):
        response = await client.post("/mcp", headers=LEGACY, json=rpc("tools/call", {"name": "get_lab"}, request_id=5))
    assert response.status_code == 200
    assert response.json() == {"jsonrpc": "2.0", "id": 5, "error": {"code": -32603, "message": "Internal error"}}
    assert "secret internal detail" not in response.text and TOKEN not in response.text
    assert "secret internal detail" in caplog.text and TOKEN not in caplog.text

    client.mcp_registry.read_error = ToolError(404, "Resource not found.")
    client.mcp_registry.prompt_error = ToolError(500, "boom")
    with caplog.at_level(logging.ERROR):
        broken = await client.post("/mcp", headers=LEGACY, json=rpc("prompts/get", {"name": "lab_walkthrough", "arguments": {"lab": "a"}}))
    assert broken.status_code == 200 and broken.json()["error"]["code"] == -32602


@pytest.mark.parametrize("code,details", [
    (404, {"uri": "nova-ve://labs/missing.json", "reason": "not_found"}),
    (403, {"uri": "nova-ve://labs/other.json", "reason": "forbidden", "domain_code": 403}),
    (422, {"uri": "nova-ve://labs/%zz", "reason": "invalid", "domain_code": 422}),
])
async def test_a_refused_read_is_a_protocol_error_in_the_client_s_revision(client, code, details):
    ToolError = client.mcp_registry.ToolError

    client.mcp_registry.read_error = ToolError(code, "Resource refused.")
    uri = details["uri"]
    old = await client.post("/mcp", headers=LEGACY, json=rpc("resources/read", {"uri": uri}, request_id="r"))
    assert old.status_code == 200 and old.json()["error"] == {"code": -32002 if code == 404 else -32602, "message": "Resource refused.", "data": details}
    headers, body = modern("resources/read", {"uri": uri}, request_id="r", name=uri)
    new = await client.post("/mcp", headers=headers, json=body)
    assert new.json()["error"]["code"] == -32602 and new.json()["error"]["data"] == details


async def test_an_unknown_prompt_is_invalid_params(client):
    ToolError = client.mcp_registry.ToolError

    client.mcp_registry.prompt_error = ToolError(404, "Prompt not available.")
    response = await client.post("/mcp", headers=LEGACY, json=rpc("prompts/get", {"name": "nope"}, request_id="p"))
    assert response.json()["error"] == {"code": -32602, "message": "Prompt not available.",
                                        "data": {"name": "nope", "reason": "not_found"}}


async def test_an_oversized_tool_result_is_replaced_by_an_error_result(client, caplog):
    huge = "x" * (2 * 1024 * 1024)
    client.mcp_registry.result = {"content": [{"type": "text", "text": huge}], "structuredContent": {"data": huge}}
    with caplog.at_level(logging.WARNING):
        response = await client.post("/mcp", headers=LEGACY, json=rpc("tools/call", {"name": "whoami"}))
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True and "structuredContent" not in result
    error = carried(result)
    assert error["code"] == 413 and "too large" in error["message"]
    assert huge[:1000] not in caplog.text  # only the size is logged, never the content


async def test_an_oversized_list_or_read_is_a_server_fault(monkeypatch, client):
    monkeypatch.setattr(mcp_endpoint, "DEFAULT_MAX_RESPONSE_BYTES", 120)
    response = await client.post("/mcp", headers=LEGACY, json=rpc("tools/list"))
    assert response.status_code == 200
    assert response.json()["error"] == {"code": -32603, "message": "Internal error: the result exceeds the size limit",
                                        "data": {"reason": "result_too_large", "limit_bytes": 120}}


async def test_a_registry_fault_is_reported_as_one_rather_than_sent_on(client):
    client.mcp_registry.tools = [{"name": "broken"}]  # no inputSchema
    response = await client.post("/mcp", headers=LEGACY, json=rpc("tools/list"))
    assert response.status_code == 200 and response.json()["error"]["code"] == -32603
    client.mcp_registry.tools = [tool("whoami"), tool("whoami")]
    assert (await client.post("/mcp", headers=LEGACY, json=rpc("tools/list"))).json()["error"]["code"] == -32603
    client.mcp_registry.tools = [tool("whoami")]
    client.mcp_registry.result = "not a result"
    assert (await client.post("/mcp", headers=LEGACY, json=rpc("tools/call", {"name": "whoami"}))).json()["error"]["code"] == -32603
    client.mcp_registry.read_result = {"contents": []}  # "no such resource" must not look like "empty resource"
    assert (await client.post("/mcp", headers=LEGACY, json=rpc("resources/read", {"uri": "nova-ve://x"}))).json()["error"]["code"] == -32603
    client.mcp_registry.prompt_result = {"description": "no messages"}
    assert (await client.post("/mcp", headers=LEGACY, json=rpc("prompts/get", {"name": "lab_walkthrough"}))).json()["error"]["code"] == -32603


# --- limits --------------------------------------------------------------------------


def blocking(registry, release):
    async def block():
        await release.wait()
        return registry.result
    registry.behaviour = block


async def test_in_flight_requests_are_limited_per_credential(monkeypatch, client):
    monkeypatch.setattr(mcp_endpoint, "DEFAULT_MAX_INFLIGHT_PER_TOKEN", 2)
    release = asyncio.Event()
    blocking(client.mcp_registry, release)
    held = [asyncio.create_task(client.post("/mcp", headers=LEGACY, json=rpc("tools/call", {"name": "whoami"})))
            for _ in range(2)]
    await until(lambda: len(client.mcp_registry.calls) == 2)
    extra = await client.post("/mcp", headers=LEGACY, json=rpc("tools/call", {"name": "whoami"}))
    assert extra.status_code == 429 and extra.headers["retry-after"] == "1"
    assert extra.json()["error"]["data"] == {"reason": "too_many_requests"} and TOKEN not in extra.text
    assert len(client.mcp_registry.calls) == 2  # the third never reached the registry
    release.set()
    assert [(await task).status_code for task in held] == [200, 200]
    assert mcp_endpoint._inflight._total == 0 and mcp_endpoint._inflight._per_credential == {}


async def test_in_flight_requests_are_limited_overall(monkeypatch, client):
    monkeypatch.setattr(mcp_endpoint, "DEFAULT_MAX_INFLIGHT_GLOBAL", 1)
    release = asyncio.Event()
    blocking(client.mcp_registry, release)
    held = asyncio.create_task(client.post("/mcp", headers=LEGACY, json=rpc("tools/call", {"name": "whoami"})))
    await until(lambda: len(client.mcp_registry.calls) == 1)
    other = await client.post("/mcp", headers={**BASE, "Authorization": f"Bearer {OTHER_TOKEN}"},
                              json=rpc("tools/call", {"name": "whoami"}))
    assert other.status_code == 503 and other.headers["retry-after"] == "1"
    assert other.json()["error"]["data"] == {"reason": "overloaded"}
    release.set()
    assert (await held).status_code == 200
    assert mcp_endpoint._inflight._total == 0


async def test_a_hung_call_times_out_and_its_slot_is_released(monkeypatch, client):
    monkeypatch.setattr(mcp_endpoint, "DEFAULT_REQUEST_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(mcp_endpoint, "DEFAULT_MAX_INFLIGHT_PER_TOKEN", 1)

    async def hang():
        await asyncio.sleep(5)
    client.mcp_registry.behaviour = hang
    timed_out = await client.post("/mcp", headers=LEGACY, json=rpc("tools/call", {"name": "whoami"}, request_id="t"))
    assert timed_out.status_code == 200
    assert timed_out.json() == {"jsonrpc": "2.0", "id": "t", "error": {
        "code": -32603, "message": "Internal error: the request timed out", "data": {"reason": "timeout", "timeout_seconds": 0.05}}}
    client.mcp_registry.behaviour = None
    # Had the slot leaked, this credential would now be refused with 429 for good.
    assert (await client.post("/mcp", headers=LEGACY, json=rpc("tools/call", {"name": "whoami"}))).status_code == 200


async def test_responses_are_never_cacheable(client):
    responses = [
        await client.post("/mcp", headers=LEGACY, json=rpc("ping")),
        await client.post("/mcp", headers=LEGACY, json=rpc("notifications/initialized", request_id=None)),
        await client.post("/mcp", headers=BASE, json=rpc("ping")),
        await client.post("/mcp", headers=LEGACY, json=rpc("no/such_method")),
    ]
    assert {response.headers["cache-control"] for response in responses} == {"no-store"}


# --- subscriptions/listen (app.services.mcp.subscriptions) -----------------------------

LISTEN_URI = "nova-ve://labs/alice/class/routing.json"


@pytest.fixture
def subscriptions(client, monkeypatch):
    """The real stream module, over a fresh hub and a lab that exists on paper.

    The access re-check that keeps a stream honest ends this one at its first
    tick, so the stream under test is short; what it checks is the transport's
    business, not the stream's own logic (``test_mcp_tools.py`` covers that).
    """
    from app.schemas.user import UserRead
    from app.services.mcp import subscriptions as module
    from app.services.ws_hub import WsHub

    monkeypatch.setattr(module, "ws_hub", WsHub())
    monkeypatch.setattr(module, "_snapshot", lambda filename: {"id": "test-lab"})
    monkeypatch.setattr(module, "_RECHECK_SECONDS", 0.01)
    monkeypatch.setattr(module, "_current_targets", AsyncMock(side_effect=[True, False]))
    client.mcp_auth.tokens[TOKEN] = SimpleNamespace(
        id=7, credential_id="test-prefix-7",
        user=UserRead(username="alice", email="alice@example.test", name="Alice", role="user", folder="alice"),
        scopes={"labs:read"}, lab_prefix=None, permits_lab=lambda path: True,
    )
    return module


def frames(response):
    return [json.loads(line[len("data: "):]) for line in response.text.splitlines() if line.startswith("data: ")]


async def test_subscriptions_listen_opens_a_request_scoped_event_stream(subscriptions, client):
    params = {"notifications": {"resourceSubscriptions": [LISTEN_URI]}}
    headers, body = modern("subscriptions/listen", params, request_id="listen-1")
    response = await client.post("/mcp", headers=headers, json=body)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    # No session is ever issued, and a proxy is told not to hold events back.
    assert "mcp-session-id" not in response.headers
    assert (response.headers["cache-control"], response.headers["x-accel-buffering"]) == ("no-store", "no")
    acknowledged, cancelled, closed = frames(response)
    assert cancelled["method"] == "notifications/cancelled"
    assert acknowledged["method"] == "notifications/subscriptions/acknowledged"
    assert acknowledged["params"]["notifications"] == {"resourceSubscriptions": [LISTEN_URI]}
    assert acknowledged["params"]["_meta"]["io.modelcontextprotocol/subscriptionId"] == "listen-1"
    assert closed["id"] == "listen-1" and closed["result"]["resultType"] == "complete"
    assert subscriptions._streams == {}  # the stream released what it held
    assert client.mcp_registry.calls == []  # no tool ran: a stream reads labs itself


async def test_subscriptions_listen_needs_valid_targets_before_any_stream_opens(subscriptions, client):
    too_long = "nova-ve://labs/" + "x" * 2000
    for params in ({}, {"notifications": {}}, {"notifications": {"resourceSubscriptions": []}},
                   {"notifications": {"resourceSubscriptions": [too_long]}},
                   {"notifications": {"resourceSubscriptions": ["file:///etc/passwd"]}}):
        headers, body = modern("subscriptions/listen", params, request_id="listen-2")
        response = await client.post("/mcp", headers=headers, json=body)
        assert response.status_code == 400
        assert response.json()["id"] == "listen-2" and response.json()["error"]["code"] == -32602
    assert subscriptions._streams == {}


async def test_subscriptions_listen_honours_the_credential_s_scopes(subscriptions, client):
    client.mcp_auth.tokens[TOKEN].scopes = set()
    headers, body = modern("subscriptions/listen", {"notifications": {"resourceSubscriptions": [LISTEN_URI]}})
    response = await client.post("/mcp", headers=headers, json=body)
    assert response.status_code == 400 and response.json()["error"]["code"] == -32602
    assert "alice" not in response.text


@pytest.mark.parametrize("version", [None, "2025-03-26", "2025-06-18", "2025-11-25"])
async def test_subscriptions_listen_does_not_exist_in_legacy_revisions(client, subscriptions, version):
    params = {"notifications": {"resourceSubscriptions": [LISTEN_URI]}}
    response = await client.post("/mcp", headers=legacy(version) if version else LEGACY, json=rpc("subscriptions/listen", params))
    assert response.status_code == 200 and response.json()["error"]["code"] == -32601
    assert "text/event-stream" not in response.headers.get("content-type", "")


# --- the real registry ---------------------------------------------------------------


async def test_the_real_registry_is_served_through_the_endpoint(client, monkeypatch):
    """The transport's assumptions hold against ``app.services.mcp_tools`` itself."""
    from app.schemas.user import UserRead
    from app.services import mcp_tools

    monkeypatch.setattr(mcp_endpoint, "get_mcp_registry", lambda: mcp_tools)
    read = SimpleNamespace(
        user=UserRead(username="alice", name="Alice", email="alice@example.test", folder="alice", role="user"),
        id=7, scopes={"labs:read"}, lab_prefix=None, permits_lab=lambda path: True,
    )
    client.mcp_auth.tokens[TOKEN] = read

    listed = (await client.post("/mcp", headers=LEGACY, json=rpc("tools/list"))).json()["result"]["tools"]
    names = {item["name"] for item in listed}
    assert {"whoami", "list_labs", "get_lab"} <= names and not {"build_lab", "rename_node"} & names
    assert all(item["inputSchema"]["type"] == "object" for item in listed)

    headers, body = modern("tools/call", {"name": "whoami"}, name="whoami")
    who = (await client.post("/mcp", headers=headers, json=body)).json()["result"]
    assert who["structuredContent"] == {"data": {
        "username": "alice", "role": "user", "scopes": ["labs:read"], "lab_prefix": None, "quota": {"cpu": -1, "ram_mb": -1}}}

    # A read-only token is denied a write: as a tool result the model can read, not a protocol error.
    denied = (await client.post("/mcp", headers=LEGACY, json=rpc("tools/call", {"name": "build_lab"}))).json()["result"]
    assert denied["isError"] is True and carried(denied)["code"] == 403
    for method, key in (("resources/list", "resources"), ("resources/templates/list", "resourceTemplates"), ("prompts/list", "prompts")):
        result = (await client.post("/mcp", headers=LEGACY, json=rpc(method))).json()["result"]
        assert [item["name"] for item in result[key]]


async def test_legacy_cancel_is_bound_to_the_callers_credential(client):
    entered = asyncio.Event()
    cleaned = asyncio.Event()

    async def wait_for_cancel():
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cleaned.set()

    client.mcp_registry.behaviour = wait_for_cancel
    call = asyncio.create_task(client.post(
        "/mcp", headers=LEGACY, json=rpc("tools/call", {"name": "whoami"}, request_id="running"),
    ))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        cancellation = rpc("notifications/cancelled", {"requestId": "running"}, request_id=None)
        other = await client.post(
            "/mcp", headers={**LEGACY, "Authorization": f"Bearer {OTHER_TOKEN}"}, json=cancellation,
        )
        assert other.status_code == 202 and not cleaned.is_set()
        accepted = await client.post("/mcp", headers=LEGACY, json=cancellation)
        assert accepted.status_code == 202
        assert (await asyncio.wait_for(call, 2)).status_code == 202
        assert cleaned.is_set()
    finally:
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)


async def test_a_client_that_goes_away_cancels_its_own_call(client):
    """Closing the connection is the modern revision's cancellation signal: the
    work stops, the slot is freed, and nothing is answered to a client that left.
    httpx's test transport never disconnects early, so the app is driven directly."""
    entered, cleaned = asyncio.Event(), asyncio.Event()

    async def wait_for_the_client():
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cleaned.set()

    client.mcp_registry.behaviour = wait_for_the_client
    body = json.dumps(rpc("tools/call", {"name": "whoami"}, request_id="gone")).encode()
    delivered = []

    async def receive():
        if not delivered:
            delivered.append(True)
            return {"type": "http.request", "body": body, "more_body": False}
        await entered.wait()  # the call is running before the client goes away
        return {"type": "http.disconnect"}

    sent = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": "/mcp", "raw_path": b"/mcp", "query_string": b"",
        "root_path": "", "headers": [(name.lower().encode(), value.encode()) for name, value in LEGACY.items()],
        "client": ("203.0.113.7", 40000), "server": ("testserver", 80),
    }
    await asyncio.wait_for(client._transport.app(scope, receive, send), 3)
    assert [message["type"] for message in sent] == ["http.response.start", "http.response.body"]
    assert sent[0]["status"] == 202 and sent[1].get("body", b"") == b""
    assert cleaned.is_set()  # the registry saw the cancellation and cleaned up
    assert mcp_endpoint._inflight._total == 0 and mcp_endpoint._inflight._per_credential == {}
