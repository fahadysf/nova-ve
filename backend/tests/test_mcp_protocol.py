# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Unit behaviour of the MCP protocol layers (#438).

Covers the JSON-RPC codec, revision negotiation, the HTTP policies and the
method registry's invariants, each on its own. How they behave together over
Streamable HTTP is in ``test_mcp_endpoint.py``.
"""

import base64
import json
from collections import OrderedDict
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.services.cluster.protocol import RELEASE_VERSION
from app.services.mcp import http, jsonrpc, negotiation, server
from app.services.mcp.jsonrpc import McpError

META = negotiation.META_VERSION
CAPS = negotiation.META_CLIENT_CAPABILITIES
VERSION = negotiation.VERSION_HEADER
MODERN = negotiation.MODERN_VERSION


def message(method="tools/list", params=None, request_id=1):
    return jsonrpc.Message(method=method, params=params or {}, id=request_id, is_notification=request_id is None)


def modern_meta(**extra):
    return {META: MODERN, CAPS: {}, **extra}


# --- JSON-RPC codec ---------------------------------------------------------


@pytest.mark.parametrize("body,code", [
    (b"{", -32700),
    (b"", -32700),
    (b"\xff\xfe{", -32700),  # a UTF-16 BOM is not UTF-8
    (b"\xff", -32700),
    (b"[1,2]", -32600),  # JSON-RPC batches are not MCP messages
    (b"[]", -32600),
    (b"42", -32600), (b'"text"', -32600), (b"null", -32600), (b"true", -32600),
    (b'{"jsonrpc":"1.0","method":"ping","id":1}', -32600),
    (b'{"jsonrpc":2.0,"method":"ping","id":1}', -32600),
    (b'{"method":"ping","id":1}', -32600),
    (b'{"jsonrpc":"2.0","id":1}', -32600),
    (b'{"jsonrpc":"2.0","method":1,"id":1}', -32600),
    (b'{"jsonrpc":"2.0","method":"","id":1}', -32600),
    (b'{"jsonrpc":"2.0","method":"' + b"m" * 129 + b'","id":1}', -32600),
    (b'{"jsonrpc":"2.0","method":"notifications/initialized","id":1}', -32600),
    (b'{"jsonrpc":"2.0","id":1,"result":{}}', -32600),  # a client never sends responses
    (b'{"jsonrpc":"2.0","method":"ping","id":1,"error":{"code":1}}', -32600),
    (b'{"jsonrpc":"2.0","method":"ping","id":null}', -32600),
    (b'{"jsonrpc":"2.0","method":"ping","id":1.5}', -32600),
    (b'{"jsonrpc":"2.0","method":"ping","id":true}', -32600),
    (b'{"jsonrpc":"2.0","method":"ping","id":[1]}', -32600),
    (b'{"jsonrpc":"2.0","method":"ping","id":{"a":1}}', -32600),
    (b'{"jsonrpc":"2.0","method":"ping","id":"' + b"x" * 257 + b'"}', -32600),
    (b'{"jsonrpc":"2.0","method":"ping","id":9007199254740992}', -32600),  # 2**53 is not a safe integer
    (b'{"jsonrpc":"2.0","method":"tools/call","id":1,"params":[]}', -32602),
    (b'{"jsonrpc":"2.0","method":"tools/call","id":1,"params":"name"}', -32602),
    (b'{"jsonrpc":"2.0","method":"tools/call","id":1,"params":null}', -32602),
    (b'{"jsonrpc":"2.0","jsonrpc":"2.0","method":"ping","id":1}', -32600),  # two parsers could disagree
    (b'{"jsonrpc":"2.0","method":"ping","id":1,"id":2}', -32600),
    (b'{"jsonrpc":"2.0","method":"ping","id":NaN}', -32700),
    (b'{"jsonrpc":"2.0","method":"ping","id":Infinity}', -32700),
    (b'{"jsonrpc":"2.0","method":"ping","id":"\\ud800"}', -32600),  # unpaired surrogate escape
    (b'{"jsonrpc":"2.0","method":"ping","id":1,"params":{"\\udfff":1}}', -32600),
    (b'{"jsonrpc":"2.0","method":"ping","id":1,"params":{"a":' + b"[" * 100 + b"]" * 100 + b"}}", -32600),
])
def test_malformed_messages_are_refused_with_the_json_rpc_code(body, code):
    with pytest.raises(McpError) as refused:
        jsonrpc.parse_message(body)
    assert refused.value.code == code
    assert "secret" not in refused.value.message


def test_a_request_keeps_its_id_and_an_absent_params_becomes_empty():
    parsed = jsonrpc.parse_message(b'{"jsonrpc":"2.0","id":0,"method":"ping"}')
    assert (parsed.id, parsed.is_notification, parsed.method, parsed.params) == (0, False, "ping", {})
    assert jsonrpc.parse_message(b'{"jsonrpc":"2.0","id":-7,"method":"ping"}').id == -7
    assert jsonrpc.parse_message(b'{"jsonrpc":"2.0","id":9007199254740991,"method":"ping"}').id == 2**53 - 1


def test_a_notification_has_no_id_and_is_never_answered():
    parsed = jsonrpc.parse_message(b'{"jsonrpc":"2.0","method":"notifications/initialized","params":{}}')
    assert parsed.is_notification and parsed.id is None


def test_valid_unicode_pairs_and_deep_but_bounded_nesting_are_accepted():
    parsed = jsonrpc.parse_message('{"jsonrpc":"2.0","id":"\U0001f680","method":"ping"}'.encode())
    assert parsed.id == "\U0001f680"
    depth_60 = b"[" * 60 + b"]" * 60
    parsed = jsonrpc.parse_message(b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"a":' + depth_60 + b"}}")
    assert parsed.params == {"a": json.loads(depth_60)}


def test_error_bodies_omit_the_id_unless_it_was_read():
    assert "id" not in jsonrpc.error_body(-32600, "Invalid Request")
    assert jsonrpc.error_body(-32602, "Invalid params", request_id="abc")["id"] == "abc"
    body = jsonrpc.error_body(401, "Unauthorized", {"reason": "unauthorized"})
    assert body == {"jsonrpc": "2.0", "error": {"code": 401, "message": "Unauthorized", "data": {"reason": "unauthorized"}}}


def test_encoding_is_strict_and_survives_filesystem_surrogates():
    with pytest.raises(ValueError):
        jsonrpc.compact({"value": float("nan")})
    encoded = jsonrpc.dump({"jsonrpc": "2.0", "id": 1, "result": {"path": "lab-\udcff.json"}})
    assert json.loads(encoded.decode("ascii"))["result"]["path"] == "lab-\udcff.json"
    assert jsonrpc.dump({"text": "café"}) == b'{"text":"caf\xc3\xa9"}'


# --- HTTP policies --------------------------------------------------------------


@pytest.mark.parametrize("values,expected", [
    (["Bearer abc"], "abc"), (["bearer abc"], "abc"), (["BEARER   abc"], "abc"),
    (["Bearer"], None), (["Bearer "], None), ([], None),
    (["Basic abc"], None), (["Token abc"], None), (["abc"], None), (["Bearer a b"], None),
    (["Bearer a", "Bearer a"], None),  # two headers are ambiguous
    (["Bearer abc, def"], None),
])
def test_only_one_well_formed_bearer_credential_counts(values, expected):
    assert http.parse_bearer(values) == expected


@pytest.mark.parametrize("value,expected", [
    ("https://Console.Example.com:443/", ("https", "console.example.com", "")),
    ("http://example.com:80", ("http", "example.com", "")),
    ("http://example.com:8080", ("http", "example.com", "8080")),
    ("http://[::1]:5173", ("http", "::1", "5173")),
    ("chrome-extension://abc", ("chrome-extension", "abc", "")),
    ("null", None), ("", None), ("*", None), ("https://user@example.com", None),
    ("https://example.com?x=1", None), ("https://example.com#f", None), ("http://[::1", None),
])
def test_origin_normalisation(value, expected):
    assert http.normalize_origin(value) == expected


def test_an_absent_origin_is_allowed_and_a_present_one_must_match_exactly():
    assert http.origin_allowed([], ["https://a.example"])
    assert http.origin_allowed(["https://a.example"], ["HTTPS://A.Example:443/"])
    assert not http.origin_allowed(["https://a.example"], [])
    assert not http.origin_allowed(["https://a.example"], ["*"])
    assert not http.origin_allowed(["https://a.example"], ["https://a.example.evil"])
    assert not http.origin_allowed(["https://a.example"], ["https://a.example:8443"])
    assert not http.origin_allowed(["null"], ["null", "*"])
    assert not http.origin_allowed(["https://a.example", "https://b.example"], ["https://a.example"])


class StreamedBody:
    def __init__(self, chunks, content_length=None):
        self.headers = {"content-length": str(content_length)} if content_length is not None else {}
        self._chunks = chunks
        self.consumed = 0

    async def stream(self):
        for chunk in self._chunks:
            self.consumed += len(chunk)
            yield chunk


@pytest.mark.asyncio
async def test_a_declared_oversized_body_is_refused_before_any_byte_is_read():
    body = StreamedBody([b"x" * 11], content_length=11)
    with pytest.raises(http.BodyTooLarge):
        await http.read_bounded_body(body, 10)
    assert body.consumed == 0


@pytest.mark.asyncio
async def test_a_streamed_body_is_cut_off_at_the_limit():
    body = StreamedBody([b"x" * 6, b"x" * 6, b"x" * 6])
    with pytest.raises(http.BodyTooLarge):
        await http.read_bounded_body(body, 10)
    assert body.consumed == 12  # the third chunk was never read


@pytest.mark.asyncio
async def test_a_body_at_the_limit_is_read_in_full():
    body = StreamedBody([b"ab", b"cd"], content_length=4)
    assert await http.read_bounded_body(body, 4) == b"abcd"


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", ["abc", "-1", "1.5"])
async def test_an_invalid_content_length_is_refused(declared):
    with pytest.raises(http.InvalidContentLength):
        await http.read_bounded_body(StreamedBody([], content_length=declared), 10)


@pytest.mark.parametrize("value,expected", [
    ("application/json, text/event-stream", True),
    ("application/json;q=0.9, text/event-stream;charset=utf-8", True),
    ("TEXT/EVENT-STREAM, APPLICATION/JSON", True),
    ("application/json", False), ("text/event-stream", False), (None, False), ("*/*", False),
])
def test_accept_must_list_both_content_types(value, expected):
    assert http.accepts_json_and_sse(value) is expected
    assert http.media_type("application/json; charset=utf-8") == "application/json"


def test_redact_removes_every_secret_occurrence():
    assert http.redact("token abc failed for abc", "abc") == "token [redacted] failed for [redacted]"
    assert http.redact("nothing", "") == "nothing"


# --- limits (app.routers.mcp_endpoint) ----------------------------------------


def test_limits_fall_back_to_the_built_in_defaults_and_take_settings_when_given():
    from app.routers import mcp_endpoint

    assert mcp_endpoint._limits(SimpleNamespace()) == {
        "body": mcp_endpoint.DEFAULT_MAX_BODY_BYTES, "response": mcp_endpoint.DEFAULT_MAX_RESPONSE_BYTES,
        "per_token": 8, "global": 64, "timeout": 120.0,
    }
    # The REST build route accepts a design of up to 1 MiB. The same design,
    # wrapped in a JSON-RPC message, has to fit an MCP call too.
    assert mcp_endpoint.DEFAULT_MAX_BODY_BYTES > 1024 * 1024
    overrides = mcp_endpoint._limits(SimpleNamespace(MCP_MAX_BODY_BYTES=10, MCP_REQUEST_TIMEOUT_SECONDS=0.5,
                                                     MCP_MAX_INFLIGHT_GLOBAL="7"))
    assert (overrides["body"], overrides["global"], overrides["timeout"]) == (10, 7, 0.5)
    assert overrides["response"] == mcp_endpoint.DEFAULT_MAX_RESPONSE_BYTES and overrides["per_token"] == 8


def test_limits_are_never_zero_or_negative_so_a_request_can_always_complete():
    from app.routers import mcp_endpoint

    broken = mcp_endpoint._limits(SimpleNamespace(MCP_MAX_BODY_BYTES=0, MCP_MAX_RESPONSE_BYTES=-5,
                                                  MCP_MAX_INFLIGHT_PER_TOKEN=-1, MCP_MAX_INFLIGHT_GLOBAL=0,
                                                  MCP_REQUEST_TIMEOUT_SECONDS=0))
    assert broken == {"body": 1, "response": 1, "per_token": 1, "global": 1, "timeout": 0.001}


def test_the_credential_throttle_closes_after_the_limit_and_lapses_with_its_window(monkeypatch):
    from app.routers import mcp_endpoint

    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(mcp_endpoint, "time", SimpleNamespace(monotonic=lambda: clock.now))
    failures = OrderedDict()
    monkeypatch.setattr(mcp_endpoint, "_auth_failures", failures)

    for _ in range(mcp_endpoint._AUTH_FAILURE_LIMIT):
        # The router ignores this return value when it records: the request
        # that reaches the limit is still refused on its own merits.
        mcp_endpoint._auth_retry_after("peer", record=True)
    clock.now += 10
    # The next request from that address is told how long to wait.
    assert mcp_endpoint._auth_retry_after("peer") == mcp_endpoint._AUTH_WINDOW_SECONDS - 10 + 1
    assert "other" not in failures and mcp_endpoint._auth_retry_after("other") == 0  # by address
    clock.now += mcp_endpoint._AUTH_WINDOW_SECONDS
    assert mcp_endpoint._auth_retry_after("peer") == 0 and "peer" not in failures


def test_the_credential_throttle_forgets_the_oldest_address_at_its_cap(monkeypatch):
    from app.routers import mcp_endpoint

    failures = OrderedDict()
    monkeypatch.setattr(mcp_endpoint, "_auth_failures", failures)
    for index in range(4096):
        mcp_endpoint._auth_retry_after(f"peer-{index}", record=True)
    assert len(failures) == 4096 and "peer-0" in failures
    mcp_endpoint._auth_retry_after("one-more", record=True)
    assert len(failures) == 4096 and "peer-0" not in failures and "one-more" in failures


def test_in_flight_slots_are_counted_per_credential_and_released_exactly():
    from app.routers import mcp_endpoint

    inflight = mcp_endpoint.Inflight()
    assert inflight.acquire("a", per_credential=2, total=3) is None
    assert inflight.acquire("a", per_credential=2, total=3) is None
    assert inflight.acquire("a", per_credential=2, total=3) == 429  # a's own bound
    assert inflight.acquire("b", per_credential=2, total=3) is None
    assert inflight.acquire("c", per_credential=2, total=3) == 503  # everyone's bound
    assert inflight.acquire("c", per_credential=1, total=9) is None  # limits are read per call
    inflight.release("c")
    inflight.release("a")
    assert inflight.acquire("c", per_credential=2, total=3) is None  # a freed slot is reusable at once
    for credential in ("a", "b", "c"):
        inflight.release(credential)
    assert (inflight._total, inflight._per_credential) == (0, {})


# --- negotiation ---------------------------------------------------------------


def test_the_version_header_selects_a_legacy_revision():
    legacy = negotiation.negotiate(message(), {VERSION: "2025-06-18"})
    assert (legacy.version, legacy.modern, legacy.structured_content) == ("2025-06-18", False, True)
    oldest = negotiation.negotiate(message(), {})
    assert (oldest.version, oldest.structured_content) == ("2025-03-26", False)
    assert negotiation.negotiate(message(), {"mcp-session-id": "ignored", "last-event-id": "3"}).version == "2025-03-26"


def test_a_modern_request_carries_its_version_and_mirrored_headers():
    headers = {VERSION: MODERN, "mcp-method": "tools/call", "mcp-name": "whoami"}
    modern = negotiation.negotiate(message("tools/call", {"name": "whoami", "_meta": modern_meta()}), headers)
    assert modern.modern and modern.structured_content
    notification = negotiation.negotiate(
        message("notifications/initialized", {"_meta": modern_meta()}, request_id=None),
        {VERSION: MODERN},
    )
    assert notification.modern


@pytest.mark.parametrize("headers,params,code", [
    ({}, {"_meta": modern_meta()}, -32020),  # recognisably modern, but the header is required
    ({VERSION: MODERN}, {"_meta": modern_meta()}, -32020),  # Mcp-Method missing
    ({VERSION: MODERN, "mcp-method": "tools/list"}, {"_meta": modern_meta()}, -32020),  # Mcp-Method disagrees
    ({VERSION: MODERN, "mcp-method": "tools/call"}, {"_meta": modern_meta()}, -32020),  # Mcp-Name missing
    ({VERSION: MODERN, "mcp-method": "tools/call", "mcp-name": "other"},
     {"name": "x", "_meta": modern_meta()}, -32020),
    ({VERSION: "2025-06-18", "mcp-method": "tools/list"}, {"_meta": {META: "2026-07-28"}}, -32020),
    ({VERSION: MODERN}, {"_meta": {META: "2025-06-18", CAPS: {}}}, -32020),
    ({VERSION: MODERN, "mcp-method": "tools/call\n", "mcp-name": "x"},
     {"name": "x", "_meta": modern_meta()}, -32020),  # control character
    ({VERSION: MODERN, "mcp-method": "tools/call", "mcp-name": "caf\xe9"},
     {"name": "café", "_meta": modern_meta()}, -32020),  # non-ASCII must use the sentinel
    ({VERSION: MODERN, "mcp-method": "tools/call", "mcp-name": "=?base64?!!!?="},
     {"name": "x", "_meta": modern_meta()}, -32020),
    ({VERSION: MODERN, "mcp-method": "tools/call", "mcp-name": " x"},
     {"name": "x", "_meta": modern_meta()}, -32020),  # nothing is trimmed into agreement
])
def test_modern_requests_with_missing_or_disagreeing_headers_are_refused(headers, params, code):
    with pytest.raises(McpError) as refused:
        negotiation.negotiate(message("tools/call", params), headers)
    assert refused.value.code == code


@pytest.mark.parametrize("meta,code", [
    (None, -32602),
    ({CAPS: {}}, -32602),  # version missing
    ({META: MODERN}, -32602),  # clientCapabilities missing
    ({META: MODERN, CAPS: []}, -32602),
    ({META: MODERN, CAPS: {"elicitation": True}}, -32602),
    (modern_meta(**{negotiation.META_CLIENT_INFO: {"name": "c"}}), -32602),
    (modern_meta(**{negotiation.META_LOG_LEVEL: "verbose"}), -32602),
    (modern_meta(progressToken=True), -32602),
    (modern_meta(progressToken="p"), None),
    (modern_meta(**{negotiation.META_CLIENT_INFO: {"name": "c", "version": "1"}}), None),
    (modern_meta(**{negotiation.META_LOG_LEVEL: "warning"}), None),
])
def test_modern_requests_need_well_formed_per_request_metadata(meta, code):
    headers = {VERSION: MODERN, "mcp-method": "tools/call", "mcp-name": "x"}
    params = {"name": "x"}
    if meta is not None:
        params["_meta"] = meta
    if code is None:
        assert negotiation.negotiate(message("tools/call", params), headers).modern
    else:
        with pytest.raises(McpError) as refused:
            negotiation.negotiate(message("tools/call", params), headers)
        assert refused.value.code == code


def test_a_modern_header_value_may_arrive_base64_encoded():
    name = "lab/é"
    headers = {VERSION: MODERN, "mcp-method": "tools/call",
               "mcp-name": "=?base64?" + base64.b64encode(name.encode()).decode() + "?="}
    assert negotiation.negotiate(message("tools/call", {"name": name, "_meta": modern_meta()}), headers).modern
    assert negotiation.decode_header_value("a\tb c", "Mcp-Name") == "a\tb c"
    assert negotiation.decode_header_value(None, "Mcp-Name") is None
    with pytest.raises(McpError):
        negotiation.decode_header_value("x\x7f", "Mcp-Name")


@pytest.mark.parametrize("version", ["2024-11-05", "1999-01-01", "draft", "2026-01-01", "x" * 200])
def test_an_unsupported_version_is_refused_with_the_supported_list(version):
    with pytest.raises(McpError) as refused:
        negotiation.negotiate(message(), {VERSION: version})
    assert refused.value.code == -32022
    assert refused.value.data == {
        "supported": ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"],
        "requested": version.strip()[:64],
    }
    assert negotiation.error_status(refused.value, None) == 400


def test_the_version_header_tolerates_surrounding_whitespace_only():
    headers = {VERSION: " 2026-07-28 ", "mcp-method": "tools/call", "mcp-name": "x"}
    assert negotiation.negotiate(message("tools/call", {"name": "x", "_meta": modern_meta()}), headers).modern
    with pytest.raises(McpError) as refused:
        negotiation.negotiate(message(), {VERSION: "2025-06\t-18"})
    assert refused.value.code == -32022


def test_initialize_is_the_legacy_handshake_and_refuses_a_modern_declaration():
    initialize = message("initialize", {"protocolVersion": "2025-06-18"})
    assert negotiation.negotiate(initialize, {VERSION: "2025-11-25"}).version == "2025-11-25"
    assert negotiation.negotiate(initialize, {}).version == "2025-03-26"
    with pytest.raises(McpError) as refused:
        negotiation.negotiate(initialize, {VERSION: MODERN})
    assert refused.value.code == -32601
    assert refused.value.data["hint"].startswith("initialize was removed")
    with pytest.raises(McpError) as unsupported:
        negotiation.negotiate(initialize, {VERSION: "2024-11-05"})
    assert unsupported.value.code == -32022
    with pytest.raises(McpError) as mismatch:
        negotiation.negotiate(message("initialize", {"_meta": {META: MODERN}}), {VERSION: "2025-06-18"})
    assert mismatch.value.code == -32020


def test_requests_carrying_client_input_answers_are_refused():
    headers = {VERSION: MODERN, "mcp-method": "tools/call", "mcp-name": "x"}
    params = {"name": "x", "_meta": modern_meta(), "inputResponses": {"a": {"action": "accept"}}}
    with pytest.raises(McpError) as refused:
        negotiation.negotiate(message("tools/call", params), headers)
    assert refused.value.code == -32602


@pytest.mark.parametrize("code,negotiated,status", [
    (-32700, negotiation.Negotiated(MODERN), 400),
    (-32600, negotiation.Negotiated(MODERN), 400),
    (-32602, negotiation.Negotiated(MODERN), 400),
    (-32601, negotiation.Negotiated(MODERN), 404),
    (-32603, negotiation.Negotiated(MODERN), 200),
    (-32022, negotiation.Negotiated(MODERN), 400),
    (-32020, None, 400),
    (-32601, negotiation.Negotiated("2025-06-18"), 200),
    (-32602, negotiation.Negotiated("2025-06-18"), 200),
    (-32700, None, 200),
    (429, negotiation.Negotiated("2025-06-18"), 429),
])
def test_each_revision_answers_errors_with_its_own_status(code, negotiated, status):
    assert negotiation.error_status(McpError(code, "x"), negotiated) == status


def test_an_undecodable_body_takes_its_status_from_the_declared_version():
    assert negotiation.unparseable_status({VERSION: MODERN}) == 400
    assert negotiation.unparseable_status({VERSION: "2025-06-18"}) == 200
    assert negotiation.unparseable_status({}) == 200


# --- method registry -----------------------------------------------------------


def test_every_method_is_complete_and_only_advertised_capabilities_are_served():
    assert set(server.METHODS) == {
        "initialize", "ping", "server/discover", "tools/list", "tools/call", "resources/list",
        "resources/templates/list", "resources/read", "prompts/list", "prompts/get",
    }
    for name, spec in server.METHODS.items():
        assert spec.eras <= negotiation.BOTH, name
        assert callable(spec.validate) and callable(spec.run), name
    # Each advertised capability is backed by methods in both revisions, and
    # nothing else is advertised.
    advertised = set(server.capabilities())
    assert all(value == {} for value in server.capabilities().values())
    for capability in advertised:
        eras = {era for name, spec in server.METHODS.items() if name.startswith(capability + "/") for era in spec.eras}
        assert eras == negotiation.BOTH, capability
    other = {name.split("/")[0] for name, spec in server.METHODS.items() if negotiation.BOTH <= spec.eras}
    assert other == advertised
    assert set(negotiation.MIRRORED) <= set(server.METHODS)
    assert all(negotiation.MODERN in server.METHODS[name].eras for name in negotiation.MIRRORED)


def test_the_server_identifies_itself():
    assert server.server_info() == {"name": "nova-ve", "version": RELEASE_VERSION}
    assert server.INSTRUCTIONS.endswith(".") and "idempotency" in server.INSTRUCTIONS


def test_only_the_modern_revision_advertises_subscriptions_and_the_promise_is_kept():
    assert server.capabilities()["resources"] == {}
    assert server.capabilities(subscribe=True) == {"tools": {}, "resources": {"subscribe": True}, "prompts": {}}
    assert "subscriptions/listen" not in server.METHODS  # served by its own stream module, not by dispatch
    from app.services.mcp import subscriptions

    assert callable(subscriptions.listen)


@pytest.mark.asyncio
async def test_results_are_shaped_to_the_negotiated_revision():
    call = server.Call(None, SimpleNamespace(id=1), "secret", None, negotiation.Negotiated("2025-06-18"))
    result = {"content": [], "structuredContent": {"a": 1}}
    assert "resultType" not in server._shape(result, call.negotiated)
    oldest = server._shape(result, negotiation.Negotiated("2025-03-26"))
    assert "structuredContent" not in oldest and "resultType" not in oldest
    modern = server._shape({**result, "_meta": {"vendor/key": 1}}, negotiation.Negotiated(MODERN), cache="private")
    assert modern["resultType"] == "complete" and modern["ttlMs"] == 0 and modern["cacheScope"] == "private"
    assert modern["_meta"] == {"vendor/key": 1, negotiation.SERVER_INFO_META: server.server_info()}


@pytest.mark.asyncio
async def test_pages_are_cut_at_the_item_count_for_small_entries():
    def call(principal_id=1):
        return server.Call(None, SimpleNamespace(id=principal_id), "secret", None, negotiation.Negotiated("2025-06-18"))

    items = [{"name": f"t{i}"} for i in range(250)]
    first = server._page(call(), "tools", items, None)
    second = server._page(call(), "tools", items, first["nextCursor"])
    third = server._page(call(), "tools", items, second["nextCursor"])
    assert (len(first["tools"]), len(second["tools"]), len(third["tools"])) == (100, 100, 50)
    assert "nextCursor" not in third
    gathered = [item["name"] for page in (first, second, third) for item in page["tools"]]
    assert gathered == [f"t{i}" for i in range(250)]


@pytest.mark.asyncio
async def test_pages_are_cut_at_the_byte_budget_and_a_huge_entry_never_stalls():
    def call(principal_id=1):
        return server.Call(None, SimpleNamespace(id=principal_id), "secret", None, negotiation.Negotiated("2025-06-18"))

    items = [{"name": f"t{i}", "description": "x" * 400} for i in range(60)]
    pages, cursor = [], None
    while True:
        page = server._page(call(), "tools", items, cursor)
        pages.append(page)
        assert len(jsonrpc.compact({"tools": page["tools"]})) <= server.PAGE_MAX_BYTES
        if "nextCursor" not in page:
            break
        cursor = page["nextCursor"]
    assert len(pages) > 1 and all(len(page["tools"]) > 1 for page in pages)
    assert [item["name"] for page in pages for item in page["tools"]] == [f"t{i}" for i in range(60)]

    huge = [{"name": "a", "description": "x" * (server.PAGE_MAX_BYTES * 2)}, {"name": "b"}]
    page = server._page(call(), "tools", huge, None)
    assert [item["name"] for item in page["tools"]] == ["a"] and "nextCursor" in page
    assert server._page(call(), "tools", huge, page["nextCursor"])["tools"] == [{"name": "b"}]


@pytest.mark.asyncio
async def test_a_cursor_is_bound_to_the_credential_the_method_and_the_list():
    def call(principal_id=1):
        return server.Call(None, SimpleNamespace(id=principal_id), "secret", None, negotiation.Negotiated("2025-06-18"))

    items = [{"name": f"t{i}"} for i in range(150)]
    cursor = server._page(call(), "tools", items, None)["nextCursor"]
    assert len(server._page(call(), "tools", items, cursor)["tools"]) == 50
    for other_call, key, other_items, bad_cursor in [
        (call(2), "tools", items, cursor),  # another credential
        (call(), "prompts", items, cursor),  # another list
        (call(), "tools", items[:-1], cursor),  # the list changed
        (call(), "tools", items, "not-a-cursor"),
        (call(), "tools", items, ""),
        (call(), "tools", items, base64.urlsafe_b64encode(b'{"o":5,"d":"forged"}').decode().rstrip("=")),
    ]:
        with pytest.raises(McpError) as refused:
            server._page(other_call, key, other_items, bad_cursor)
        assert refused.value.code == -32602


@pytest.mark.asyncio
async def test_the_registry_survives_the_lead_contract_shapes():
    """The transport's assumptions about ``app.services.mcp_tools`` hold."""
    from app.services import mcp_tools

    principal = SimpleNamespace(
        user=SimpleNamespace(username="alice", role="user", folder="alice", cpu=-1, ram=-1),
        id=1, scopes={"labs:read"}, lab_prefix=None, permits_lab=lambda path: True,
    )
    tools = server._definitions(mcp_tools.list_tools(principal), "tools", {"name": str, "inputSchema": dict})
    assert tools and all(isinstance(tool["outputSchema"], dict) and isinstance(tool["annotations"], dict) for tool in tools)
    server._definitions(mcp_tools.list_resources(principal), "resources", {"uri": str, "name": str})
    server._definitions(mcp_tools.list_resource_templates(principal), "resourceTemplates", {"uriTemplate": str, "name": str})
    server._definitions(mcp_tools.list_prompts(principal), "prompts", {"name": str})
    denied = await mcp_tools.call_tool(Request({"type": "http"}), principal, "opaque", "build_lab", {})
    assert denied["isError"] and set(json.loads(denied["content"][0]["text"])) == {"code", "message"}
    assert set(server._failure(403, "Tool unavailable to this credential.")) == set(denied)
