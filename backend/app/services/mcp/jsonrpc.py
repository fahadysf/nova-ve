# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""JSON-RPC 2.0 codec for the MCP endpoint (#438).

An MCP message is one JSON-RPC object: a *request*, which carries an ``id``
and is answered, or a *notification*, which must not carry one and is never
answered. This module decides only whether the bytes are one well-formed
message and shapes what goes back. Methods, protocol revisions and HTTP are
handled by :mod:`app.services.mcp.negotiation` and
:mod:`app.services.mcp.server`.

The rules are deliberately strict. The endpoint is reachable over the network
and an ambiguous message is where two parsers can disagree about what a
request means, so everything the specifications leave optional is refused
rather than guessed at: batch arrays, client-sent responses, ``null`` ids,
fractional ids, duplicate keys, non-finite numbers, unpaired surrogates and
nesting deep enough to be a denial of service.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

# JSON-RPC 2.0 reserved error codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

# Allocated to the MCP specification itself by the 2026-07-28 revision
# (-32020..-32099); this server may only emit them with these meanings.
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022

# Resource-not-found in 2025-11-25 and earlier. The current revision moved it
# to INVALID_PARAMS and forbids servers from emitting the old one, so it is
# used only when answering a client that negotiated a legacy revision.
LEGACY_RESOURCE_NOT_FOUND = -32002

# JSON ids are strings or integers. Integers are capped to the range every
# JSON implementation can represent exactly (a JavaScript safe integer).
_MAX_INTEGER_ID = 2**53 - 1
_MAX_STRING_ID = 256
_MAX_METHOD = 128
MAX_DEPTH = 64

JSONRPC_VERSION = "2.0"

# A lone surrogate can only arrive as a "\udXXX" escape (raw UTF-8 cannot
# carry one). Left in, it would make encoding the *response* fail.
_SURROGATE = re.compile("[\ud800-\udfff]")


# Standing for "no id": the member is left out of a response entirely.
NO_ID = object()


class McpError(Exception):
    """A message the server refuses, answered as a JSON-RPC error object.

    ``code`` is a JSON-RPC/MCP code when the protocol itself rejected the
    request and a positive HTTP status when the transport did (which status
    is decided by ``negotiation.error_status``). ``data`` is optional
    structured detail; it must never contain a credential.

    Two optional attributes let a refusal be answered correctly even when it
    happens before much is known: ``request_id`` is the id to echo once the
    message's own id has been read, and ``negotiated`` is the revision the
    client declared, which decides the HTTP status.
    """

    def __init__(self, code: int, message: str, data: Any = None, *, negotiated: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
        self.request_id: Any = NO_ID
        self.negotiated: Any = negotiated


@dataclass(frozen=True)
class Message:
    """One message from the client.

    ``id`` is ``None`` and ``is_notification`` true for a notification;
    otherwise ``id`` is a ``str`` or ``int`` to echo back.
    """

    method: str
    params: dict[str, Any]
    id: str | int | None = None
    is_notification: bool = True

    @property
    def meta(self) -> Any:
        """The request's ``_meta`` member, whatever its type."""
        return self.params.get("_meta")


class _DuplicateKey(Exception):
    pass


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def _object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise _DuplicateKey(key)
        value[key] = item
    return value


def _check_text(value: str) -> None:
    if _SURROGATE.search(value):
        raise McpError(INVALID_REQUEST, "Invalid Request: text contains an unpaired surrogate")


def _check_depth(value: Any) -> None:
    """Refuse nesting beyond ``MAX_DEPTH`` without recursing to find it."""
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > MAX_DEPTH:
            raise McpError(INVALID_REQUEST, f"Invalid Request: nesting deeper than {MAX_DEPTH} levels")
        if isinstance(item, dict):
            for key, child in item.items():
                _check_text(key)
                stack.append((child, depth + 1))
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
        elif isinstance(item, str):
            _check_text(item)


def _valid_id(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return -_MAX_INTEGER_ID <= value <= _MAX_INTEGER_ID
    return isinstance(value, str) and len(value) <= _MAX_STRING_ID


def _validate(value: Any) -> Message:
    if not isinstance(value, dict):
        # Covers batch arrays, which MCP does not support, and bare scalars.
        raise McpError(INVALID_REQUEST, "Invalid Request: a single JSON-RPC object is required")
    _check_depth(value)
    has_id = "id" in value
    request_id = value.get("id")
    if has_id and not _valid_id(request_id):
        raise McpError(INVALID_REQUEST, 'Invalid Request: "id" must be a string or an integer')
    try:
        return _validate_rest(value, has_id, request_id)
    except McpError as error:
        if has_id:
            # The id was read, so the client can correlate the refusal.
            error.request_id = request_id
        raise


def _validate_rest(value: dict[str, Any], has_id: bool, request_id: Any) -> Message:
    if "result" in value or "error" in value:
        raise McpError(INVALID_REQUEST, "Invalid Request: clients must not send responses")
    if value.get("jsonrpc") != JSONRPC_VERSION:
        raise McpError(INVALID_REQUEST, 'Invalid Request: "jsonrpc" must be "2.0"')
    method = value.get("method")
    if not isinstance(method, str) or not method or len(method) > _MAX_METHOD:
        raise McpError(INVALID_REQUEST, 'Invalid Request: "method" must be a non-empty string')
    if has_id and method.startswith("notifications/"):
        raise McpError(INVALID_REQUEST, "Invalid Request: a notification must not carry an id")
    if "params" in value:
        # By-name parameters only: an array is not accepted, and neither is
        # an explicit null — the member is either an object or absent.
        if not isinstance(value["params"], dict):
            raise McpError(INVALID_PARAMS, 'Invalid params: "params" must be an object')
        params = value["params"]
    else:
        params = {}
    _check_text(method)
    if isinstance(request_id, str):
        _check_text(request_id)
    return Message(method=method, params=params, id=request_id, is_notification=not has_id)


def parse_message(raw: bytes) -> Message:
    """Decode one JSON-RPC message, or raise ``McpError`` saying why not."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise McpError(PARSE_ERROR, "Parse error: body is not UTF-8") from None
    try:
        value = json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_object_without_duplicates)
    except _DuplicateKey:
        raise McpError(INVALID_REQUEST, "Invalid Request: duplicate object keys") from None
    except RecursionError:
        raise McpError(PARSE_ERROR, "Parse error: nesting too deep") from None
    except ValueError:
        raise McpError(PARSE_ERROR, "Parse error: invalid JSON") from None
    return _validate(value)


def error_body(code: int, message: str, data: Any = None, request_id: Any = NO_ID) -> dict[str, Any]:
    """A JSON-RPC error response.

    ``id`` is echoed only when the request's own id was readable; MCP forbids
    answering with ``id: null``, so otherwise the member is left out.
    """
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    body: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "error": error}
    if request_id is not NO_ID:
        body["id"] = request_id
    return body


def result_body(request_id: str | int, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def compact(value: Any) -> bytes:
    """Compact UTF-8 JSON. Raises ``ValueError``/``TypeError`` on anything JSON
    cannot carry, such as NaN, Infinity or non-JSON objects."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def dump(body: dict[str, Any]) -> bytes:
    """Encode a response body.

    Strings read from the filesystem may hold an unpaired surrogate; those are
    escaped rather than allowed to fail the whole response.
    """
    text = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(body, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
