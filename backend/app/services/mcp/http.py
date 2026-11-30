# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""HTTP policies of the MCP endpoint (#438). Nothing here knows about MCP.

These are the rules any credentialed HTTP endpoint should apply before it
looks at a body: who is calling (a bearer credential, never a cookie), where
the call comes from (the ``Origin`` allow-list that defends against DNS
rebinding), and how much it is allowed to send.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

# credentials = auth-scheme [ 1*SP ( token68 / #auth-param ) ]. The scheme is
# case-insensitive; the credential itself is any run of visible characters.
_BEARER = re.compile(r"[Bb][Ee][Aa][Rr][Ee][Rr] +([\x21-\x7e]+)")
_DEFAULT_PORTS = {"http": 80, "https": 443}


class BodyTooLarge(Exception):
    """The request body exceeded the configured limit."""


class InvalidContentLength(Exception):
    """``Content-Length`` is not a non-negative integer."""


def parse_bearer(values: list[str]) -> str | None:
    """The bearer credential when the request carries exactly one well-formed
    one; ``None`` for anything else.

    No header, two headers, another scheme or an empty credential all mean no
    credential. Session cookies are never consulted: on this endpoint a
    browser session is not an identity and cannot widen a token's grant.
    """
    if len(values) != 1:
        return None
    match = _BEARER.fullmatch(values[0])
    return match.group(1) if match else None


def normalize_origin(value: str) -> tuple[str, str, str] | None:
    """Canonical ``(scheme, host, port)`` of an origin, or ``None`` if the
    value is not one.

    Scheme and host are lower-cased and a default port is dropped, so
    ``HTTPS://Example.com:443/`` and ``https://example.com`` compare equal. A
    path is ignored because an origin has none. Userinfo, a query or a
    fragment make the value an address rather than an origin. ``"null"`` (an
    opaque origin) is not an origin and can never be allow-listed.
    """
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
        if (not parsed.scheme or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            return None
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if port is None or port == _DEFAULT_PORTS.get(scheme):
        port = ""
    return scheme, parsed.hostname.lower(), "" if port == "" else str(port)


def origin_allowed(headers: list[str], allowed: list[str]) -> bool:
    """No ``Origin`` means a non-browser client (a CLI or an agent) and is
    allowed. A present ``Origin`` must equal one of ``allowed``.

    ``headers`` is every ``Origin`` header the request carried; more than one
    is refused. An empty ``allowed`` refuses every browser origin, and no
    wildcard exists: ``*`` is a literal that never matches.
    """
    if not headers:
        return True
    if len(headers) != 1:
        return False
    presented = normalize_origin(headers[0])
    return presented is not None and any(normalize_origin(entry) == presented for entry in allowed)


async def read_bounded_body(request: Any, limit: int) -> bytes:
    """Read the body, refusing it as soon as it passes ``limit`` bytes.

    A declared ``Content-Length`` over the limit is refused before any byte is
    read; a chunked body is cut off while streaming.
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            length = int(declared)
        except ValueError:
            raise InvalidContentLength("Content-Length is not an integer") from None
        if length < 0:
            raise InvalidContentLength("Content-Length is negative")
        if length > limit:
            raise BodyTooLarge(f"body of {length} bytes exceeds the {limit}-byte limit")
    received = 0
    chunks: list[bytes] = []
    async for chunk in request.stream():
        received += len(chunk)
        if received > limit:
            raise BodyTooLarge(f"body exceeds the {limit}-byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


def media_type(value: str | None) -> str:
    """The media type of a ``Content-Type``/``Accept`` item, without parameters."""
    return (value or "").split(";", 1)[0].strip().lower()


def accepts_json_and_sse(value: str | None) -> bool:
    """Whether an ``Accept`` header lists both content types a Streamable
    HTTP client must be prepared to receive."""
    types = {media_type(item) for item in (value or "").split(",")}
    return "application/json" in types and "text/event-stream" in types


def redact(text: str, *secrets: str) -> str:
    """Remove every occurrence of each secret from ``text``.

    Used on anything this endpoint writes to its log, so that a credential
    echoed inside an exception message can never reach the log either.
    """
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text
