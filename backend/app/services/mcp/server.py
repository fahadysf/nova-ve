# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Method registry and dispatch for the MCP endpoint (#438).

One table lists every method this server answers and the protocol revisions
that answer it; anything else is "Method not found". Each method validates its
own parameters before any lab code runs, and the result is shaped to the
negotiated revision on the way out.

The lab operations themselves live in ``app.services.mcp_tools`` and are
reached only from here, always with the authenticated principal, the raw
credential (for the registry's own REST calls) and the real request. What the
registry returns is trusted to be a spec dictionary; what it raises is mapped
to the protocol's two ways of reporting failure — a tool *execution error*,
which is a result the model can act on, and a protocol error, which it cannot.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from app.services.cluster.protocol import RELEASE_VERSION
from app.services.lab_lock import LabLockTimeout
from app.services.mcp.jsonrpc import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    LEGACY_RESOURCE_NOT_FOUND,
    METHOD_NOT_FOUND,
    McpError,
    Message,
    compact,
    dump,
    result_body,
)
from app.services.mcp.negotiation import (
    BOTH,
    LATEST_LEGACY_VERSION,
    LEGACY,
    LEGACY_VERSIONS,
    MODERN,
    MODERN_VERSION,
    SUPPORTED_VERSIONS,
    SERVER_INFO_META,
    Negotiated,
)

logger = logging.getLogger(__name__)

SERVER_NAME = "nova-ve"
# Guidance for a model using this server. It describes lab authoring only:
# every change is an explicit, user-directed action on a named lab. It names
# no tools, so it cannot drift from the registry.
INSTRUCTIONS = (
    "nova-ve manages network lab topologies. Start by checking this credential's identity "
    "and effective permissions. Every lab operation names its target lab explicitly. To "
    "create a lab, validate the design first, show the proposed nodes, networks and links to "
    "the user for review, then apply it once with the same design and a fresh idempotency "
    "key. Building never starts nodes; starting nodes is a separate action the user must ask "
    "for. Results are summaries unless more detail is requested."
)

DISCOVER_TTL_MS = 300_000
# A page is cut at whichever bound comes first. A single entry larger than the
# byte budget is still returned on its own so that it cannot stall a client.
PAGE_MAX_ITEMS = 100
PAGE_MAX_BYTES = 24 * 1024

_MAX_NAME = 128
_MAX_URI = 2048
_MAX_CURSOR = 1024


def server_info() -> dict[str, str]:
    return {"name": SERVER_NAME, "version": RELEASE_VERSION}


def capabilities(*, subscribe: bool = False) -> dict[str, dict[str, Any]]:
    """What this server offers.

    Only what is served is advertised. Resource subscriptions exist in the
    modern revision alone (``subscriptions/listen``), so only it asks for
    ``subscribe``; nothing advertises change notifications or logging.
    """
    return {"tools": {}, "resources": {"subscribe": True} if subscribe else {}, "prompts": {}}


@dataclass(frozen=True)
class Call:
    """What a method handler may use for one request."""

    request: Any  # the real request; the registry's REST loopback needs it
    principal: Any  # the authenticated credential's principal
    raw_token: str  # for the registry's own REST calls; never logged
    registry: Any  # app.services.mcp_tools, or anything with its surface
    negotiated: Negotiated


@dataclass(frozen=True)
class Method:
    eras: frozenset[str]
    validate: Callable[[dict[str, Any]], dict[str, Any]]
    run: Callable[[Call, dict[str, Any]], Awaitable[dict[str, Any]]]


# --- parameter validation ------------------------------------------------
# These run before any lab code. The protocol shape of the message (JSON-RPC
# object, id, params, _meta, headers) has already been checked; what remains
# is each method's own parameters. Argument *values* are the registry's job.


def _no_params(params: dict[str, Any]) -> dict[str, Any]:
    return {}


def _text(params: dict[str, Any], key: str, limit: int = _MAX_NAME) -> str:
    value = params.get(key)
    if value is None:
        raise McpError(INVALID_PARAMS, f"Invalid params: {key!r} is required")
    if (not isinstance(value, str) or not value or len(value) > limit
            or any(ord(char) < 0x20 or ord(char) == 0x7f for char in value)):
        raise McpError(INVALID_PARAMS, f"Invalid params: {key!r} must be a non-empty string of at most {limit} characters")
    return value


def _mapping(params: dict[str, Any], key: str) -> dict[str, Any]:
    value = params.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise McpError(INVALID_PARAMS, f"Invalid params: {key!r} must be an object")
    return value


def _list_params(params: dict[str, Any]) -> dict[str, Any]:
    cursor = params.get("cursor")
    if cursor is not None and (not isinstance(cursor, str) or len(cursor) > _MAX_CURSOR):
        raise McpError(INVALID_PARAMS, 'Invalid params: "cursor" must be a string')
    return {"cursor": cursor}


def _call_params(params: dict[str, Any]) -> dict[str, Any]:
    return {"name": _text(params, "name"), "arguments": _mapping(params, "arguments")}


def _read_params(params: dict[str, Any]) -> dict[str, Any]:
    return {"uri": _text(params, "uri", _MAX_URI)}


def _prompt_params(params: dict[str, Any]) -> dict[str, Any]:
    arguments = _mapping(params, "arguments")
    for key, value in arguments.items():
        if not isinstance(value, str):
            raise McpError(INVALID_PARAMS, f"Invalid params: prompt argument {key!r} must be a string")
    return {"name": _text(params, "name"), "arguments": arguments}


def _initialize_params(params: dict[str, Any]) -> dict[str, Any]:
    version = params.get("protocolVersion")
    if not isinstance(version, str) or not version or len(version) > 32:
        raise McpError(INVALID_PARAMS, 'Invalid params: "protocolVersion" must be a non-empty string')
    if not isinstance(params.get("capabilities"), dict):
        raise McpError(INVALID_PARAMS, 'Invalid params: "capabilities" must be an object')
    info = params.get("clientInfo")
    if not (isinstance(info, dict) and isinstance(info.get("name"), str) and isinstance(info.get("version"), str)):
        raise McpError(INVALID_PARAMS, 'Invalid params: "clientInfo" must be an object with a string name and version')
    return {"requested": version}


# --- results ----------------------------------------------------------------


def _shape(result: dict[str, Any], negotiated: Negotiated, *, cache: str | None = None, ttl: int = 0) -> dict[str, Any]:
    """Apply the negotiated revision to a registry result."""
    shaped = dict(result)
    if not negotiated.structured_content:
        shaped.pop("structuredContent", None)
    if negotiated.modern:
        shaped["resultType"] = "complete"
        if cache is not None:
            shaped["ttlMs"] = ttl
            shaped["cacheScope"] = cache
        meta = result.get("_meta")
        shaped["_meta"] = {**(meta if isinstance(meta, dict) else {}), SERVER_INFO_META: server_info()}
    return shaped


def _failure(code: int, message: str, details: Any = None) -> dict[str, Any]:
    """A tool execution error, in the same shape the registry reports its own
    so that a model sees one error format for every failed call."""
    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error["fields"] = details
    return {"isError": True, "content": [{"type": "text", "text": json.dumps(error, separators=(",", ":"))}]}


def _unavailable(exc: Any, negotiated: Negotiated, kind: str, reference: dict[str, Any], resource: bool) -> McpError:
    """A registry lookup that refused.

    A resource that does not exist keeps the not-found code of the client's
    revision (-32002 before 2026-07-28, -32602 since). A prompt is Invalid
    Params in every revision, as is any other refusal: the target exists but
    is not one this caller may use.
    """
    message = str(exc) or f"{kind} not found"
    if exc.code == 404:
        code = (INVALID_PARAMS if negotiated.modern else LEGACY_RESOURCE_NOT_FOUND) if resource else INVALID_PARAMS
        return McpError(code, message, {**reference, "reason": "not_found"})
    reason = {403: "forbidden", 422: "invalid"}.get(exc.code, "failed")
    return McpError(INVALID_PARAMS, message, {**reference, "reason": reason, "domain_code": exc.code})


def _is_tool_error(call: Call, exc: BaseException) -> bool:
    """Whether ``exc`` is the registry's own ``ToolError``.

    The class is taken from the registry object that was injected rather than
    imported, so the transport's error mapping never depends on a module
    import succeeding.
    """
    tool_error = getattr(call.registry, "ToolError", None)
    return isinstance(tool_error, type) and isinstance(exc, tool_error)


def _definitions(items: Any, key: str, required: dict[str, type]) -> list[dict[str, Any]]:
    """Accept a registry list and make sure each entry is publishable.

    A list that is not a list, or an entry missing what its definition needs,
    is a server fault: it is reported as one rather than sent to a client.
    """
    if isinstance(items, dict):
        items = items.get(key)
    if not isinstance(items, list):
        raise McpError(INTERNAL_ERROR, f"Internal error: the registry returned an invalid {key} list")
    identity: set[Any] = set()
    for item in items:
        if not isinstance(item, dict) or any(
            not isinstance(item.get(field), kind) or item.get(field) == "" for field, kind in required.items()
        ):
            raise McpError(INTERNAL_ERROR, f"Internal error: the registry returned an invalid {key} entry")
        name = item.get("name") or item.get("uri") or item.get("uriTemplate")
        if name in identity:
            raise McpError(INTERNAL_ERROR, f"Internal error: the registry returned a duplicate {key} entry")
        identity.add(name)
    return items


def _encode_cursor(offset: int, digest: str) -> str:
    token = compact({"o": offset, "d": digest})
    return base64.urlsafe_b64encode(token).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str, digest: str) -> int:
    """The offset a cursor names, provided it was issued for this very list
    and this very caller; anything else is invalid."""
    try:
        data = json.loads(base64.urlsafe_b64decode((cursor + "=" * (-len(cursor) % 4)).encode("ascii")))
        offset = data["o"]
        valid = (
            set(data) == {"o", "d"} and isinstance(offset, int) and not isinstance(offset, bool)
            and offset >= 0 and data["d"] == digest
        )
    except (ValueError, KeyError, TypeError, UnicodeEncodeError):
        valid = False
    if not valid:
        raise McpError(INVALID_PARAMS, "Invalid cursor")
    return offset


def _page(call: Call, key: str, items: list[dict[str, Any]], cursor: str | None) -> dict[str, Any]:
    """One page of a list under an opaque cursor.

    The cursor is bound to the credential, the method and the exact contents
    of the list. A cursor issued to another credential, or for a list that has
    changed since (a token's grants were edited, a lab was added), no longer
    matches and is refused, which tells the client to start over rather than
    skip or repeat entries.
    """
    blobs = [compact(item) for item in items]
    scope = f"{getattr(call.principal, 'id', '')}|{key}".encode("utf-8")
    digest = hashlib.sha256(scope + b"\x00" + b"".join(blobs)).hexdigest()[:32]
    start = _decode_cursor(cursor, digest) if cursor is not None else 0
    end, size = start, 0
    while end < len(items) and end - start < PAGE_MAX_ITEMS:
        if end > start and size + len(blobs[end]) + 1 > PAGE_MAX_BYTES:
            break
        size += len(blobs[end]) + 1
        end += 1
    page: dict[str, Any] = {key: items[start:end]}
    if end < len(items):
        page["nextCursor"] = _encode_cursor(end, digest)
    return page


# Methods the modern revision removed, with the "Method not found" hint a
# client of that revision gets instead, so that it has something to act on.
_REMOVED = {
    "initialize": "initialize was removed in 2026-07-28; call server/discover and state the version on each request",
    "ping": "ping was removed in 2026-07-28; call server/discover to check that the server answers",
    "logging/setLevel": "logging/setLevel was removed in 2026-07-28, and this server emits no log messages",
    "resources/subscribe": "resources/subscribe was removed in 2026-07-28, use subscriptions/listen for topology changes",
    "resources/unsubscribe": "resources/unsubscribe was removed in 2026-07-28, use subscriptions/listen for topology changes",
}


def _removed(method: str) -> dict[str, Any]:
    return {"supported": list(SUPPORTED_VERSIONS), "requested": MODERN_VERSION, "hint": _REMOVED[method]}


# --- methods -----------------------------------------------------------------


async def _initialize(call: Call, params: dict[str, Any]) -> dict[str, Any]:
    # A legacy handshake names a version. One this server speaks is echoed;
    # any other is answered with the newest legacy revision, as that revision
    # requires, and the client either accepts it or disconnects.
    requested = params["requested"]
    return {
        "protocolVersion": requested if requested in LEGACY_VERSIONS else LATEST_LEGACY_VERSION,
        "capabilities": capabilities(),
        "serverInfo": server_info(),
        "instructions": INSTRUCTIONS,
    }


async def _ping(call: Call, params: dict[str, Any]) -> dict[str, Any]:
    return {}


async def _discover(call: Call, params: dict[str, Any]) -> dict[str, Any]:
    return _shape(
        {"supportedVersions": list(SUPPORTED_VERSIONS), "capabilities": capabilities(subscribe=True), "instructions": INSTRUCTIONS},
        call.negotiated, cache="public", ttl=DISCOVER_TTL_MS,
    )


async def _tools_list(call: Call, params: dict[str, Any]) -> dict[str, Any]:
    tools = _definitions(call.registry.list_tools(call.principal), "tools", {"name": str, "inputSchema": dict})
    if not call.negotiated.structured_content:
        tools = [{key: value for key, value in tool.items() if key != "outputSchema"} for tool in tools]
    return _shape(_page(call, "tools", tools, params["cursor"]), call.negotiated, cache="private")


async def _tools_call(call: Call, params: dict[str, Any]) -> dict[str, Any]:
    try:
        result = await call.registry.call_tool(
            call.request, call.principal, call.raw_token, params["name"], params["arguments"]
        )
    except LabLockTimeout as exc:
        result = _failure(503, str(exc) or "Lab is busy; retry in 2s")
    except Exception as exc:
        if not _is_tool_error(call, exc):
            raise
        # The registry reports failures as results itself; a raised error gets
        # the same shape so that no path turns a lab failure into a protocol error.
        result = _failure(exc.code, str(exc), exc.details)
    if not isinstance(result, dict) or not isinstance(result.get("content"), list):
        raise McpError(INTERNAL_ERROR, "Internal error: the tool returned an invalid result")
    return _shape(result, call.negotiated)


async def _resources_list(call: Call, params: dict[str, Any]) -> dict[str, Any]:
    items = _definitions(call.registry.list_resources(call.principal), "resources", {"uri": str, "name": str})
    return _shape(_page(call, "resources", items, params["cursor"]), call.negotiated, cache="private")


async def _templates_list(call: Call, params: dict[str, Any]) -> dict[str, Any]:
    items = _definitions(
        call.registry.list_resource_templates(call.principal), "resourceTemplates", {"uriTemplate": str, "name": str}
    )
    return _shape(_page(call, "resourceTemplates", items, params["cursor"]), call.negotiated, cache="private")


async def _resources_read(call: Call, params: dict[str, Any]) -> dict[str, Any]:
    uri = params["uri"]
    try:
        result = await call.registry.read_resource(call.request, call.principal, call.raw_token, uri)
    except Exception as exc:
        if not _is_tool_error(call, exc):
            raise
        raise _unavailable(exc, call.negotiated, "Resource", {"uri": uri}, resource=True) from None
    contents = result.get("contents") if isinstance(result, dict) else None
    if not isinstance(contents, list) or not contents or not all(isinstance(item, dict) for item in contents):
        # An empty list would leave "no such resource" indistinguishable
        # from "empty resource".
        raise McpError(INTERNAL_ERROR, "Internal error: the resource returned no readable contents")
    return _shape(result, call.negotiated, cache="private")


async def _prompts_list(call: Call, params: dict[str, Any]) -> dict[str, Any]:
    items = _definitions(call.registry.list_prompts(call.principal), "prompts", {"name": str})
    return _shape(_page(call, "prompts", items, params["cursor"]), call.negotiated, cache="private")


async def _prompts_get(call: Call, params: dict[str, Any]) -> dict[str, Any]:
    name = params["name"]
    try:
        result = await call.registry.get_prompt(call.principal, name, params["arguments"])
    except Exception as exc:
        if not _is_tool_error(call, exc):
            raise
        raise _unavailable(exc, call.negotiated, "Prompt", {"name": name}, resource=False) from None
    if not isinstance(result, dict) or not isinstance(result.get("messages"), list):
        raise McpError(INTERNAL_ERROR, "Internal error: the prompt returned no messages")
    return _shape(result, call.negotiated)


METHODS: dict[str, Method] = {
    "initialize": Method(frozenset((LEGACY,)), _initialize_params, _initialize),
    "ping": Method(frozenset((LEGACY,)), _no_params, _ping),
    "server/discover": Method(frozenset((MODERN,)), _no_params, _discover),
    "tools/list": Method(BOTH, _list_params, _tools_list),
    "tools/call": Method(BOTH, _call_params, _tools_call),
    "resources/list": Method(BOTH, _list_params, _resources_list),
    "resources/templates/list": Method(BOTH, _list_params, _templates_list),
    "resources/read": Method(BOTH, _read_params, _resources_read),
    "prompts/list": Method(BOTH, _list_params, _prompts_list),
    "prompts/get": Method(BOTH, _prompt_params, _prompts_get),
}

async def dispatch(message: Message, call: Call) -> dict[str, Any] | None:
    """Run one request and return its JSON-RPC *result* object.

    ``None`` means the message was a notification: accepted, and with no
    state between requests there is nothing to do about it. Anything the
    server refuses raises ``McpError``; an unexpected failure becomes
    ``INTERNAL_ERROR`` with the original exception attached as its cause, so
    the transport can log it without sending it to the client.
    """
    if message.is_notification:
        return None
    era = MODERN if call.negotiated.modern else LEGACY
    spec = METHODS.get(message.method)
    if spec is None or era not in spec.eras:
        data = _removed(message.method) if era == MODERN and message.method in _REMOVED else None
        raise McpError(METHOD_NOT_FOUND, f"Method not found: {message.method}", data, negotiated=call.negotiated)
    try:
        return await spec.run(call, spec.validate(message.params))
    except McpError as error:
        error.negotiated = error.negotiated or call.negotiated
        raise
    except Exception as exc:
        raise McpError(INTERNAL_ERROR, "Internal error") from exc


def encode(message: Message, call: Call, result: dict[str, Any], limit: int) -> bytes:
    """Encode a result for the wire, enforcing the response size limit.

    A tool result over the limit becomes an execution error the model can act
    on (ask for less). Any other result over the limit is a server fault: the
    page and read budgets are far below it. Only sizes are logged, never
    content.
    """
    body = dump(result_body(message.id, result))
    if len(body) <= limit:
        return body
    logger.warning("mcp: %s result of %d bytes exceeds the %d-byte limit", message.method, len(body), limit)
    if message.method == "tools/call":
        error = _failure(413, f"Result is too large ({len(body)} bytes; the limit is {limit}). Request a smaller page or less detail.")
        return dump(result_body(message.id, _shape(error, call.negotiated)))
    raise McpError(INTERNAL_ERROR, "Internal error: the result exceeds the size limit", {"reason": "result_too_large", "limit_bytes": limit})
