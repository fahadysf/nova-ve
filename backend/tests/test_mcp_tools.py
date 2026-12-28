"""Verify scope filtering, safe projections, and API reuse for MCP (#438)."""

import json
from base64 import b64decode
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import Response
from starlette.requests import Request

from app.config import get_settings
from app.schemas.user import UserRead
from app.services import mcp_tools


def principal(*scopes, prefix=None):
    def permits_lab(path):
        return prefix is None or path == prefix or path.startswith(prefix + "/")

    return SimpleNamespace(
        user=UserRead(username="alice", name="Alice", email="alice@example.test", folder="alice"),
        id="test-credential", scopes=set(scopes), lab_prefix=prefix, permits_lab=permits_lab,
    )


def request(app=None):
    return Request({"type": "http", "app": app})


def content(result):
    return json.loads(result["content"][0]["text"])


@pytest.fixture
def authored_labs(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "LABS_DIR", tmp_path)
    document = {
        "schema": 2, "id": "test-lab", "meta": {"revision": 6, "body": "sensitive"},
        "nodes": {"1": {"id": 1, "name": "Router", "image": "router", "status": 0,
                        "type": "qemu", "template": "router", "extras": {"secret": "hidden"}}},
        "networks": {"1": {"id": 1, "name": "LAN", "type": "linux_bridge", "runtime": {"secret": "hidden"}}},
        "links": [],
    }
    for node_id in (2, 3):
        document["nodes"][str(node_id)] = {**document["nodes"]["1"], "id": node_id, "name": f"Router {node_id}"}
    document["links"] = [
        {"id": f"lnk_{node_id:03}", "from": {"node_id": node_id, "interface_index": 0},
         "to": {"network_id": 1}, "metrics": {"delay_ms": 5_000, "jitter_ms": 1_500},
         "label": "A detail kept out of the default summary"}
        for node_id in (1, 2, 3)
    ]
    for path in ("alice/class/routing.json", "alice/private.json", "bob/other.json", "outside/owned.json",
                 "alice/foreign.json", "Shared/sample.json"):
        destination = tmp_path / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(document))
    (tmp_path / "alice/class/alias.json").symlink_to(tmp_path / "bob/other.json")
    monkeypatch.setattr(mcp_tools.NodeRuntimeService, "enrich_nodes",
                        lambda _, doc: {key: dict(node, status=2) for key, node in doc["nodes"].items()})
    owners = {
        row: SimpleNamespace(filename=row, owner=owner, id="test-lab")
        for row, owner in {
            "alice/class/routing.json": "alice", "alice/private.json": "alice",
            "bob/other.json": "bob", "outside/owned.json": "alice", "alice/foreign.json": "bob",
        }.items()
    }

    async def find_lab(self, filename):
        return owners.get(filename)

    async def list_labs(self):
        return list(owners.values())

    monkeypatch.setattr(mcp_tools.LabService, "get_lab_by_filename", find_lab)
    monkeypatch.setattr(mcp_tools.LabService, "list_labs", list_labs)
    return tmp_path


@pytest.mark.asyncio
async def test_scope_filters_discovery_and_direct_tool_invocation(authored_labs):
    read = principal("labs:read", prefix="alice/class")
    names = {tool["name"] for tool in mcp_tools.list_tools(read)}
    assert {"list_labs", "get_lab"} <= names
    assert not {"build_lab", "rename_node"} & names
    denied = await mcp_tools.call_tool(request(), read, "opaque", "build_lab", {})
    assert denied["isError"]
    assert content(denied)["code"] == 403
    listed = await mcp_tools.call_tool(request(), read, "opaque", "list_labs", {})
    assert content(listed)["labs"] == [{"path": "/alice/class/routing.json", "name": "routing", "owner": "alice"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("path,code", [
    ("bob/other.json", 403), ("alice/private.json", 403),
    ("alice/class/../../bob/other.json", 403), ("alice/class/alias.json", 403),
])
async def test_scope_applies_to_tools_and_resource_reads(authored_labs, path, code):
    read = principal("labs:read", prefix="alice/class")
    result = await mcp_tools.call_tool(request(), read, "opaque", "get_lab", {"lab": path})
    assert result["isError"] and content(result)["code"] == code
    with pytest.raises(mcp_tools.ToolError) as caught:
        await mcp_tools.read_resource(request(), read, "opaque", "nova-ve://labs/" + path)
    assert caught.value.code == code


@pytest.mark.asyncio
async def test_unrestricted_token_still_requires_ownership_or_shared(authored_labs):
    read = principal("labs:read")
    read.user.folder = "/"
    listed = await mcp_tools.call_tool(request(), read, "opaque", "list_labs", {})
    assert {entry["path"] for entry in content(listed)["labs"]} == {
        "/alice/class/routing.json", "/alice/private.json", "/outside/owned.json", "/Shared/sample.json"
    }
    for lab in ("alice/foreign.json", "bob/other.json"):
        refused = await mcp_tools.call_tool(request(), read, "opaque", "get_lab", {"lab": lab})
        assert refused["isError"] and content(refused)["code"] == 403
    allowed = await mcp_tools.call_tool(request(), read, "opaque", "get_lab", {"lab": "outside/owned.json"})
    assert content(allowed)["lab"] == "outside/owned.json"


@pytest.mark.asyncio
async def test_replaced_lab_file_is_hidden_from_previous_owner(authored_labs):
    path = authored_labs / "alice/class/routing.json"
    replacement = json.loads(path.read_text())
    replacement["id"] = "replacement-lab"
    path.write_text(json.dumps(replacement))

    read = principal("labs:read")
    result = await mcp_tools.call_tool(request(), read, "opaque", "get_lab", {"lab": "alice/class/routing.json"})
    assert result["isError"] and content(result)["code"] == 403
    listed = await mcp_tools.call_tool(request(), read, "opaque", "list_labs", {})
    assert "/alice/class/routing.json" not in {entry["path"] for entry in content(listed)["labs"]}


@pytest.mark.asyncio
async def test_compact_projection_uses_observed_status_and_omits_private_fields(authored_labs):
    read = principal("labs:read")
    result = await mcp_tools.call_tool(request(), read, "opaque", "get_lab", {"lab": "alice/class/routing.json"})
    data = content(result)
    assert data["nodes"][0]["status"] == 2 and data["revision"] == 6
    assert set(data["nodes"][0]) == {"id", "name", "status", "type", "template"}
    assert set(data["networks"][0]) == {"id", "name", "type"}
    assert "hidden" not in str(result) and "sensitive" not in str(result)
    assert len(result["content"][0]["text"]) < 1024


@pytest.mark.asyncio
async def test_topology_projection_pages_the_requested_collections(authored_labs, monkeypatch):
    def unexpected_runtime_lookup(*args):
        raise AssertionError("The network-only read must skip node runtime lookups")

    monkeypatch.setattr(mcp_tools.NodeRuntimeService, "enrich_nodes", unexpected_runtime_lookup)
    read = principal("labs:read")
    result = await mcp_tools.call_tool(request(), read, "opaque", "get_lab", {
        "lab": "alice/class/routing.json", "fields": ["networks"], "limit": 1,
    })
    data = content(result)
    assert data["networks"] == [{"id": 1, "name": "LAN", "type": "linux_bridge"}]
    assert data["next_offset"] is None
    assert {"nodes", "links"}.isdisjoint(data)
    schema = next(tool["outputSchema"] for tool in mcp_tools.list_tools(read) if tool["name"] == "get_lab")
    assert "revision" in schema["$defs"]["LabTopologyResult"]["required"]


@pytest.mark.asyncio
async def test_tool_errors_preserve_api_reason_and_retry_guidance():
    app = FastAPI()

    @app.post("/api/labs/build")
    async def build():
        raise HTTPException(503, {
            "message": "Try the operation again.", "reason": "lab_busy", "revision": 8,
        }, headers={"Retry-After": "2"})

    response = await mcp_tools.call_tool(
        request(app), principal("labs:write"), "opaque", "validate_lab_build",
        {"design": {"lab": {"name": "Lab"}}},
    )
    assert response["isError"]
    assert content(response) == {
        "code": 503, "message": "Try the operation again.", "reason": "lab_busy",
        "revision": 8, "retry_after_seconds": 2,
    }


@pytest.mark.asyncio
async def test_delete_reports_what_remains_after_incomplete_cleanup():
    app = FastAPI()

    @app.post("/api/labs/alice/class/routing.json/delete")
    async def delete():
        return {"code": 409, "reason": "delete_incomplete", "message": "The cleanup did not finish.",
                "data": {"result": "incomplete", "lab_file_present": False, "registration_present": True}}

    response = await mcp_tools.call_tool(
        request(app), principal("labs:write"), "opaque", "delete_lab",
        {"lab": "alice/class/routing.json", "approval_id": "test-approval"},
    )
    assert response["isError"]
    assert content(response)["outcome"] == {
        "result": "incomplete", "lab_file_present": False, "registration_present": True,
    }


@pytest.mark.asyncio
async def test_packet_capture_uses_authorized_interface_and_bounded_pcap():
    app = FastAPI()
    pcap = b"\xd4\xc3\xb2\xa1" + bytes(20)

    @app.post("/api/labs/alice/class/routing.json/nodes/1/interfaces/0/capture")
    async def capture(max_bytes: int, snaplen: int, authorization: str = Header()):
        assert authorization == "Bearer opaque" and max_bytes == 16384 and snaplen == 128
        return Response(pcap, media_type="application/vnd.tcpdump.pcap", headers={
            "X-Capture-Stop-Reason": "duration", "X-Capture-Packets": "0",
        })

    params = {"lab": "alice/class/routing.json", "node_id": 1, "interface_index": 0}
    for read in (principal("labs:read"), principal("console:config", prefix="alice/private.json")):
        denied = await mcp_tools.call_tool(request(app), read, "opaque", "capture_interface", params)
        assert denied["isError"] and content(denied)["code"] == 403
    allowed = await mcp_tools.call_tool(request(app), principal("console:config"), "opaque", "capture_interface", params)
    data = content(allowed)
    assert b64decode(data["pcap"], validate=True) == pcap and data["stop_reason"] == "duration"


@pytest.mark.asyncio
async def test_start_tools_pass_the_selected_lab_identity():
    app = FastAPI()

    @app.post("/api/labs/alice/class/routing.json/nodes/start")
    async def start(expected_id: str = Header(alias="X-Nova-Lab-ID")):
        return {"data": {"expected_id": expected_id}}

    @app.post("/api/labs/alice/class/routing.json/operations")
    async def queue(body: dict):
        return {"data": body}

    path = {"lab": "alice/class/routing.json"}
    run = principal("nodes:run")
    denied = await mcp_tools.call_tool(request(app), run, "opaque", "start_nodes", path)
    assert denied["isError"]
    target = {**path, "expected_lab_id": "chosen-lab"}
    result = await mcp_tools.call_tool(request(app), run, "opaque", "start_nodes", target)
    assert content(result)["expected_id"] == "chosen-lab"
    durable = await mcp_tools.call_tool(request(app), run, "opaque", "submit_lifecycle_operation", {
        **target, "operation": "start", "idempotency_key": "retry-key",
    })
    assert content(durable)["expected_lab_id"] == "chosen-lab"


@pytest.mark.asyncio
async def test_build_adapter_preserves_reviewed_fields_and_retry_key():
    app = FastAPI()

    @app.post("/api/labs/build")
    async def build(design: dict, mode: str, idempotency_key: str | None = Header(None), authorization: str = Header()):
        assert authorization == "Bearer opaque"
        assert design == {"lab": {"name": "Lab", "body": "Read instructions"}}
        assert (mode, idempotency_key) in {("validate", None), ("apply", "test-build-438")}
        return {"data": {"revision": 1, "refs": {"nodes": {}, "networks": {}, "links": {}}}}

    grant = principal("labs:write")
    design = {"lab": {"name": "Lab", "body": "Read instructions"}}
    preview = await mcp_tools.call_tool(request(app), grant, "opaque", "validate_lab_build", {"design": design})
    apply = {"design": design, "idempotency_key": "test-build-438", "plan_id": content(preview)["plan_id"]}
    altered = {**apply, "design": {"lab": {"name": "Changed"}}}
    denied = await mcp_tools.call_tool(request(app), grant, "opaque", "build_lab", altered)
    assert denied["isError"] and content(denied)["code"] == 409
    written = await mcp_tools.call_tool(request(app), grant, "opaque", "build_lab", apply)
    assert written["structuredContent"]["data"]["revision"] == 1


@pytest.mark.asyncio
async def test_event_redaction(authored_labs, monkeypatch):
    from app.services.ws_hub import WsHub

    hub = WsHub()
    monkeypatch.setattr(mcp_tools, "ws_hub", hub)
    await hub.publish("alice/class/routing.json", "node_updated", {"console": "private"}, identity="test-lab")
    result = await mcp_tools.call_tool(request(), principal("labs:read"), "opaque", "get_lab_events", {
        "lab": "alice/class/routing.json",
    })
    assert content(result) == {"events": [{"seq": 1, "type": "node_updated"}], "head": 1,
                               "snapshot_required": False}


@pytest.mark.asyncio
async def test_configured_mcp_origin_is_never_a_rest_cors_grant():
    import httpx
    from app.main import McpCorsMiddleware

    test_app = FastAPI()
    test_app.add_middleware(McpCorsMiddleware, origins=["https://client.example.test", "*", "null"])

    @test_app.post("/mcp")
    @test_app.post("/api/account/api-tokens")
    async def sample():
        return {"ok": True}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://test",
    ) as client:
        origin = "https://client.example.test"
        cors = {"Origin": origin, "Access-Control-Request-Method": "POST"}
        allowed = await client.options("/mcp", headers=cors)
        assert allowed.status_code == 200
        assert allowed.headers["Access-Control-Allow-Origin"] == origin
        assert "Access-Control-Allow-Credentials" not in allowed.headers
        denied = await client.options("/api/account/api-tokens", headers=cors)
        assert "Access-Control-Allow-Origin" not in denied.headers
        opaque = await client.options("/mcp", headers={**cors, "Origin": "null"})
        assert opaque.status_code == 400


@pytest.mark.asyncio
async def test_subscription_reports_topology_updates_and_closes_on_revocation(authored_labs, monkeypatch):
    from app.services.mcp import subscriptions
    from app.services.ws_hub import WsHub

    hub = WsHub()
    monkeypatch.setattr(subscriptions, "ws_hub", hub)
    grant = principal("labs:read")
    allowed = AsyncMock(side_effect=[True, True, False])
    monkeypatch.setattr(subscriptions, "_current_targets", allowed)
    path = "alice/class/routing.json"
    uri = "nova-ve://labs/" + path
    req = SimpleNamespace(id=77, params={"notifications": {"resourceSubscriptions": [uri]}})
    response = await subscriptions.listen(req, grant)
    events = response.body_iterator

    def decode(frame):
        return json.loads(frame.removeprefix(b"data: "))

    ack = decode(await anext(events))
    assert ack["method"] == "notifications/subscriptions/acknowledged"
    await hub.publish(path, "topology_updated", {"draft": "private"}, identity="test-lab")
    update = decode(await anext(events))
    assert update["method"] == "notifications/resources/updated"
    assert update["params"]["uri"] == uri
    assert "draft" not in str(update)
    await hub.publish(path, "topology_updated", {}, identity="test-lab")
    assert decode(await anext(events))["method"] == "notifications/cancelled"
    closed = decode(await anext(events))
    assert closed["id"] == 77 and closed["result"]["resultType"] == "complete"
    with pytest.raises(StopAsyncIteration):
        await anext(events)
    assert not subscriptions._streams


@pytest.mark.asyncio
async def test_subscription_checks_every_uri_before_opening(authored_labs):
    from app.services.mcp import subscriptions
    from app.services.mcp.jsonrpc import McpError

    req = SimpleNamespace(id="listen", params={"notifications": {"resourceSubscriptions": [
        "nova-ve://labs/alice/class/routing.json", "nova-ve://labs/bob/other.json",
    ]}})
    with pytest.raises(McpError):
        await subscriptions.listen(req, principal("labs:read"))
