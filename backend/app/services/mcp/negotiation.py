# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Protocol revision negotiation for the MCP endpoint (#438).

Two families of MCP revisions share the Streamable HTTP transport:

* *modern* (2026-07-28 and later) has no handshake. Every request states its
  protocol version in ``params._meta`` and again in the ``MCP-Protocol-Version``
  header, mirrors ``method`` and the target ``name``/``uri`` into headers, and
  the server accepts or refuses each request on its own.
* *legacy* (2025-11-25 and earlier) begins with an ``initialize`` handshake
  that fixes a version, which later requests repeat in the header.

This server speaks both. It keeps no state between requests, so it never
relies on what a client negotiated earlier: each request is classified from
how it is written. A request that declares the modern revision gets the
modern rules in full; anything else is served as a legacy revision, the one
it names in the header or, when it names none, the first revision that used
this transport.

Only versions this server implements are accepted; an unknown or retired
version is refused with the list it does support so the client can retry.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import Any, Mapping

from app.services.mcp.jsonrpc import (
    HEADER_MISMATCH,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    UNSUPPORTED_PROTOCOL_VERSION,
    McpError,
    Message,
)

MODERN_VERSION = "2026-07-28"
# Newest first: the first entry is what an `initialize` for an unsupported
# version is answered with.
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
SUPPORTED_VERSIONS = (MODERN_VERSION, *LEGACY_VERSIONS)
LATEST_LEGACY_VERSION = LEGACY_VERSIONS[0]
# The first Streamable HTTP revision defined neither the version header nor
# the modern `_meta` fields; a request with neither is assumed to speak it.
UNVERSIONED_VERSION = LEGACY_VERSIONS[-1]

LEGACY = "legacy"
MODERN = "modern"
BOTH = frozenset((LEGACY, MODERN))

VERSION_HEADER = "mcp-protocol-version"
METHOD_HEADER = "mcp-method"
NAME_HEADER = "mcp-name"
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_LOG_LEVEL = "io.modelcontextprotocol/logLevel"
SERVER_INFO_META = "io.modelcontextprotocol/serverInfo"

# The header mirrored from a parameter, per method, in the modern revision.
MIRRORED = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}

_LOG_LEVELS = frozenset(("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"))
# Client capabilities whose value, when present, must be an object.
_CAPABILITY_OBJECTS = ("roots", "sampling", "elicitation", "experimental", "extensions")

# RFC 9110 field values: visible characters, space and horizontal tab only.
_FIELD_VALUE = re.compile(r"^[\x09\x20-\x7e]+$")
# The Base64 sentinel a client must use when a value is not field-safe.
_SENTINEL = re.compile(r"^=\?base64\?([A-Za-z0-9+/]*={0,2})\?=$")

# Statuses the modern revision fixes for its own error codes.
_FIXED_STATUS = {UNSUPPORTED_PROTOCOL_VERSION: 400, HEADER_MISMATCH: 400}


@dataclass(frozen=True)
class Negotiated:
    """The revision one request speaks."""

    version: str

    @property
    def modern(self) -> bool:
        return self.version == MODERN_VERSION

    @property
    def structured_content(self) -> bool:
        """Whether the revision has ``structuredContent`` and ``outputSchema``."""
        return self.version != UNVERSIONED_VERSION


def _show(value: Any) -> str:
    """A short, quoted rendering of an untrusted value for an error message."""
    return repr(value)[:80]


def unsupported_version(requested: str) -> McpError:
    """Refusal for a version this server does not implement (HTTP 400)."""
    return McpError(
        UNSUPPORTED_PROTOCOL_VERSION,
        "Unsupported protocol version",
        {"supported": list(SUPPORTED_VERSIONS), "requested": requested[:64]},
    )


def header_mismatch(detail: str) -> McpError:
    """Refusal for a mirrored header that is missing, malformed or disagrees
    with the body (HTTP 400)."""
    return McpError(HEADER_MISMATCH, f"Header mismatch: {detail}", {"reason": "header_mismatch"})


def error_status(error: McpError, negotiated: Negotiated | None = None, headers: Mapping[str, str] | None = None) -> int:
    """The HTTP status for a refusal.

    A legacy revision answers every protocol error with 200 and puts the error
    in the body. The modern revision answers a malformed or unsupported
    request with 400, an unknown method with 404, and anything else with 200.
    A positive code is a transport-level refusal and is its own status.

    The revision is the one the client declared: carried by the refusal when
    it was established before the request was refused, else ``negotiated``.
    When nothing could be decoded at all, ``headers`` decide as in
    ``unparseable_status``.
    """
    if error.code > 0:
        return error.code
    if error.code in _FIXED_STATUS:
        return _FIXED_STATUS[error.code]
    revision = error.negotiated or negotiated
    if revision is None and headers is not None:
        return unparseable_status(headers)
    if revision is not None and revision.modern:
        if error.code in (PARSE_ERROR, INVALID_REQUEST, INVALID_PARAMS):
            return 400
        if error.code == METHOD_NOT_FOUND:
            return 404
    return 200


def unparseable_status(headers: Mapping[str, str]) -> int:
    """The status for a body that could not be decoded, so that no revision
    was negotiated: 400 only when the client declared the modern revision."""
    return 400 if headers.get(VERSION_HEADER, "").strip() == MODERN_VERSION else 200


def decode_header_value(raw: str | None, name: str) -> str | None:
    """A mirrored header: ``None`` when absent, else its value.

    The value is taken as it arrived — nothing is trimmed, so a control
    character cannot be cleaned into a value that passes. A value that cannot
    be written as a plain field value arrives in the Base64 sentinel form and
    is decoded here; anything outside field-value characters is refused.
    """
    if raw is None:
        return None
    if not _FIELD_VALUE.fullmatch(raw):
        raise header_mismatch(f"{name} header contains invalid characters")
    sentinel = _SENTINEL.fullmatch(raw)
    if not sentinel:
        return raw
    try:
        value = base64.b64decode(sentinel.group(1), validate=True).decode("utf-8")
    except ValueError:
        raise header_mismatch(f"{name} header is not valid Base64") from None
    if not value:
        raise header_mismatch(f"{name} header is empty")
    return value


def negotiate(message: Message, headers: Mapping[str, str]) -> Negotiated:
    """Classify one message, or raise ``McpError`` if it may not be served.

    ``headers`` holds the request's headers with lower-cased names. The order
    of checks follows the modern revision's "server validation": the declared
    version first, then the request's required metadata, then the headers that
    mirror the body, so that a request is never acted on while two components
    in the path could disagree about what it says.
    """
    meta = message.meta
    meta = meta if isinstance(meta, dict) else {}
    meta_version = meta.get(META_VERSION)
    header_version = headers.get(VERSION_HEADER, "").strip()

    if message.method == "initialize":
        return _negotiate_initialize(message, header_version, meta_version)

    if header_version:
        if header_version not in SUPPORTED_VERSIONS:
            raise unsupported_version(header_version)
        if meta_version is not None and meta_version != header_version:
            raise header_mismatch(
                f"{VERSION_HEADER} header {header_version!r} does not match body value {_show(meta_version)}"
            )
        negotiated = Negotiated(header_version)
    elif meta_version is not None:
        # Modern requests are recognisable without the header, but the header
        # is required: an intermediary must be able to see the version too.
        raise header_mismatch(f"{META_VERSION} is present but the {VERSION_HEADER} header is missing")
    else:
        negotiated = Negotiated(UNVERSIONED_VERSION)

    try:
        if negotiated.modern:
            _validate_modern(message, headers)
        else:
            _validate_legacy(message, headers)
    except McpError as error:
        error.negotiated = negotiated  # the status depends on the revision, even for a refusal
        raise
    return negotiated


def _negotiate_initialize(message: Message, header_version: str, meta_version: Any) -> Negotiated:
    """``initialize`` is the legacy handshake. The version it negotiates is
    decided when it is answered; here it is only refused when the client
    declares a revision under which the method does not exist."""
    if header_version and meta_version is not None and header_version != meta_version:
        raise header_mismatch(
            f"{VERSION_HEADER} header {header_version!r} does not match body value {_show(meta_version)}"
        )
    declared = header_version or (meta_version if isinstance(meta_version, str) else "")
    if declared:
        if declared not in SUPPORTED_VERSIONS:
            raise unsupported_version(declared)
        if declared == MODERN_VERSION:
            raise McpError(
                METHOD_NOT_FOUND,
                "Method not found: initialize",
                {
                    "supported": list(SUPPORTED_VERSIONS),
                    "requested": declared,
                    "hint": "initialize was removed in 2026-07-28; call server/discover and state the version on each request",
                },
                negotiated=Negotiated(MODERN_VERSION),
            )
    meta = message.params.get("_meta")
    if meta is not None and not isinstance(meta, dict):
        raise McpError(INVALID_PARAMS, 'Invalid params: "_meta" must be an object')
    return Negotiated(declared or UNVERSIONED_VERSION)


def _validate_modern(message: Message, headers: Mapping[str, str]) -> None:
    """The modern revision's required per-request metadata and mirrored headers."""
    params = message.params
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        raise McpError(INVALID_PARAMS, f"Invalid params: {message.method} requires params._meta")
    if META_VERSION not in meta:
        raise McpError(INVALID_PARAMS, f"Invalid params: _meta.{META_VERSION} is required")
    if message.is_notification:
        # The revision defines no client-to-server notifications over this
        # transport; beyond a consistent version there is nothing to check.
        return
    capabilities = meta.get(META_CLIENT_CAPABILITIES)
    if not isinstance(capabilities, dict):
        raise McpError(INVALID_PARAMS, f"Invalid params: _meta.{META_CLIENT_CAPABILITIES} is required")
    for name in _CAPABILITY_OBJECTS:
        value = capabilities.get(name)
        if value is not None and not isinstance(value, dict):
            raise McpError(INVALID_PARAMS, f"Invalid params: client capability {name!r} must be an object")
    info = meta.get(META_CLIENT_INFO)
    if info is not None and not (
        isinstance(info, dict) and isinstance(info.get("name"), str) and isinstance(info.get("version"), str)
    ):
        raise McpError(INVALID_PARAMS, f"Invalid params: _meta.{META_CLIENT_INFO} needs a string name and version")
    level = meta.get(META_LOG_LEVEL)
    if level is not None and level not in _LOG_LEVELS:
        raise McpError(INVALID_PARAMS, f"Invalid params: _meta.{META_LOG_LEVEL} is not a log level")
    token = meta.get("progressToken")
    if token is not None and (isinstance(token, bool) or not isinstance(token, (str, int))):
        raise McpError(INVALID_PARAMS, 'Invalid params: "_meta.progressToken" must be a string or a number')
    if "inputResponses" in params or "requestState" in params:
        # This server never returns "input_required", so a retry carrying
        # answers would silently drop input the user believes was applied.
        raise McpError(INVALID_PARAMS, f"Invalid params: {message.method} accepts no inputResponses or requestState")

    method_header = decode_header_value(headers.get(METHOD_HEADER), METHOD_HEADER)
    if method_header is None:
        raise header_mismatch(f"{METHOD_HEADER} header is required")
    if method_header != message.method:
        raise header_mismatch(
            f"{METHOD_HEADER} header value {method_header!r} does not match body value {message.method!r}"
        )
    mirrored = MIRRORED.get(message.method)
    if mirrored is not None:
        name_header = decode_header_value(headers.get(NAME_HEADER), NAME_HEADER)
        if name_header is None:
            raise header_mismatch(f"{NAME_HEADER} header is required for {message.method}")
        body_value = params.get(mirrored)
        # A body value that is not a string is left for parameter validation
        # to refuse, with a message that names the parameter.
        if isinstance(body_value, str) and name_header != body_value:
            raise header_mismatch(
                f"{NAME_HEADER} header value {name_header!r} does not match body value {body_value!r}"
            )


def _validate_legacy(message: Message, headers: Mapping[str, str]) -> None:
    """A legacy request has no required metadata. The mirrored headers are not
    part of legacy revisions, but a client that sends one must send one that
    agrees with the body."""
    meta = message.params.get("_meta")
    if meta is not None and not isinstance(meta, dict):
        raise McpError(INVALID_PARAMS, 'Invalid params: "_meta" must be an object')
    method_header = decode_header_value(headers.get(METHOD_HEADER), METHOD_HEADER)
    if method_header is not None and method_header != message.method:
        raise header_mismatch(
            f"{METHOD_HEADER} header value {method_header!r} does not match body value {message.method!r}"
        )
    mirrored = MIRRORED.get(message.method)
    if mirrored is not None:
        name_header = decode_header_value(headers.get(NAME_HEADER), NAME_HEADER)
        body_value = message.params.get(mirrored)
        if name_header is not None and isinstance(body_value, str) and name_header != body_value:
            raise header_mismatch(
                f"{NAME_HEADER} header value {name_header!r} does not match body value {body_value!r}"
            )
