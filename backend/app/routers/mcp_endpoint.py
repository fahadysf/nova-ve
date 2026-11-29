# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""The MCP endpoint: one Streamable HTTP route at ``/mcp`` (#438).

The layers under ``app.services.mcp`` decide what a message means; this module
is the door. It settles, in this order, what must be settled before any body
is read:

1. Is the endpoint switched on? Off answers ``404``, which keeps an
   unavailable endpoint distinguishable from a refused credential.
2. Is it a ``POST`` with the content types Streamable HTTP requires?
3. If a browser sent it, is that browser's origin allow-listed?
4. Who is calling? Only a bearer personal access token, checked against the
   database on every request. A browser session cookie is never an identity
   here and cannot widen a token's grant.
5. How large may the request be?

Only then is the message decoded, its protocol revision negotiated and the
method run. Nothing is remembered between requests. No session is minted, so
none can outlive a revocation or be shared between identities, and an
``Mcp-Session-Id`` a client sends is ignored.

Every failure, transport or protocol, is one JSON object: never HTML, never a
stack trace, never the credential.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
import time
import logging
import traceback
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from app.config import get_settings
from app.database import get_db
from app.request_context import client_ip
from app.services.mcp import http, server
from app.services.mcp.jsonrpc import INTERNAL_ERROR, NO_ID, McpError, dump, error_body, parse_message
from app.services.mcp.negotiation import Negotiated, error_status, negotiate

logger = logging.getLogger(__name__)

router = APIRouter(include_in_schema=False)

# Defaults for limits an operator may override with settings of the same name.
DEFAULT_MAX_BODY_BYTES = 1024 * 1024 + 16 * 1024  # Build design plus protocol fields.
DEFAULT_MAX_RESPONSE_BYTES = 1024 * 1024
DEFAULT_MAX_INFLIGHT_PER_TOKEN = 8
DEFAULT_MAX_INFLIGHT_GLOBAL = 64
DEFAULT_REQUEST_TIMEOUT_SECONDS = 120.0

_BASE_HEADERS = {"Cache-Control": "no-store"}
_CHALLENGE = 'Bearer realm="nova-ve"'


def get_mcp_authenticator():
    """``authenticate_pat(db, raw_token) -> principal | None``.

    Resolved per request through this function, so that tests can substitute
    it and a disabled endpoint never depends on the module importing.
    """
    from app.services.api_tokens import authenticate_pat

    return authenticate_pat


def get_mcp_registry():
    """The operation registry (``app.services.mcp_tools``). See above."""
    from app.services import mcp_tools

    return mcp_tools


class Inflight:
    """How many requests are running, in total and per credential.

    One bound keeps a single token from holding every worker slot; the other
    caps the endpoint's total. Counters live in memory, so they are per
    process, and they are only touched between awaits on the event loop, so
    they need no lock. A slot is always released, including when a request
    times out, so a hung call cannot lock a token out.
    """

    def __init__(self) -> None:
        self._total = 0
        self._per_credential: dict[Any, int] = {}

    def acquire(self, credential: Any, *, per_credential: int, total: int) -> int | None:
        """Reserve a slot: ``None`` when taken, otherwise the status to answer."""
        held = self._per_credential.get(credential, 0)
        if held >= per_credential:
            return 429
        if self._total >= total:
            return 503
        self._total += 1
        self._per_credential[credential] = held + 1
        return None

    def release(self, credential: Any) -> None:
        self._total -= 1
        held = self._per_credential[credential] - 1
        if held:
            self._per_credential[credential] = held
        else:
            del self._per_credential[credential]


_inflight = Inflight()

# Limit invalid credentials before they can consume DB and audit connections.
_AUTH_WINDOW_SECONDS = 60
_AUTH_FAILURE_LIMIT = 30
_auth_failures: OrderedDict[str, deque[float]] = OrderedDict()


def _auth_retry_after(peer: str, *, record: bool = False) -> int:
    now = time.monotonic()
    failures = _auth_failures.get(peer)
    if failures is not None:
        while failures and now - failures[0] >= _AUTH_WINDOW_SECONDS:
            failures.popleft()
        if not failures:
            del _auth_failures[peer]
            failures = None
    if record:
        if failures is None:
            if len(_auth_failures) >= 4096:
                _auth_failures.popitem(last=False)
            failures = _auth_failures.setdefault(peer, deque(maxlen=_AUTH_FAILURE_LIMIT))
        failures.append(now)
        _auth_failures.move_to_end(peer)
    if failures and len(failures) >= _AUTH_FAILURE_LIMIT:
        return max(1, int(_AUTH_WINDOW_SECONDS - (now - failures[0])) + 1)
    return 0


def _limits(settings: Any) -> dict[str, Any]:
    def whole(name: str, default: int) -> int:
        return max(1, int(getattr(settings, name, default)))

    return {
        "body": whole("MCP_MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES),
        "response": whole("MCP_MAX_RESPONSE_BYTES", DEFAULT_MAX_RESPONSE_BYTES),
        "per_token": whole("MCP_MAX_INFLIGHT_PER_TOKEN", DEFAULT_MAX_INFLIGHT_PER_TOKEN),
        "global": whole("MCP_MAX_INFLIGHT_GLOBAL", DEFAULT_MAX_INFLIGHT_GLOBAL),
        "timeout": max(0.001, float(getattr(settings, "MCP_REQUEST_TIMEOUT_SECONDS", DEFAULT_REQUEST_TIMEOUT_SECONDS))),
    }


def _json(status: int, body: dict[str, Any], **headers: str) -> Response:
    return Response(dump(body), status_code=status, media_type="application/json", headers={**_BASE_HEADERS, **headers})


def _refused(status: int, reason: str, message: str, **data: Any) -> Response:
    """A transport-level refusal. No method ran, so there is no id to echo.

    The code is the HTTP status itself: outside the range JSON-RPC reserves,
    and unmistakably not one of the protocol's error codes.
    """
    retry = data.pop("retry_after", None)
    headers = {"Retry-After": str(retry)} if retry is not None else {}
    return _json(status, error_body(status, message, {"reason": reason, **data}), **headers)


def _log_failure(what: str, exc: BaseException, *secrets: str) -> None:
    """Log an unexpected failure with its traceback, minus the credential.

    A credential can surface inside an exception message raised further down
    the request; scrubbing the whole formatted traceback is what guarantees it
    does not reach the log from here.
    """
    detail = http.redact("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)), *secrets)
    logger.error("mcp: %s\n%s", what, detail)


_running_requests: dict[tuple[Any, int | str], set[asyncio.Task]] = {}


class _RequestCancelled(Exception):
    pass


async def _wait_for_disconnect(request: Request):
    while True:
        if (await request.receive()).get("type") == "http.disconnect":
            return


async def _run_request(message, call, deadline: float):
    key = (call.principal.id, message.id)
    dispatch = asyncio.create_task(server.dispatch(message, call))
    disconnect = asyncio.create_task(_wait_for_disconnect(call.request))
    operations = _running_requests.setdefault(key, set())
    operations.add(dispatch)
    try:
        done, _ = await asyncio.wait((dispatch, disconnect), timeout=deadline, return_when=asyncio.FIRST_COMPLETED)
        if dispatch in done:
            if dispatch.cancelled():
                raise _RequestCancelled
            return dispatch.result()
        if disconnect in done:
            raise _RequestCancelled
        raise TimeoutError
    finally:
        operations.discard(dispatch)
        if not operations:
            _running_requests.pop(key, None)
        disconnect.cancel()
        dispatch.cancel()
        await asyncio.gather(disconnect, dispatch, return_exceptions=True)


@router.api_route("/mcp", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], include_in_schema=False)
async def mcp_endpoint(request: Request, db: AsyncSession = Depends(get_db)) -> Response:
    settings = get_settings()
    if not settings.MCP_ENABLED:
        return _refused(404, "mcp_disabled", "Not Found: the MCP endpoint is not enabled.")

    if request.method != "POST":
        # 2026-07-28 removed the GET stream and session termination; a legacy
        # client's GET or DELETE gets the 405 its revision prescribes instead.
        if request.method == "HEAD":
            return Response(None, status_code=405, headers={**_BASE_HEADERS, "Allow": "POST"})
        return _json(
            405,
            error_body(405, "Method Not Allowed: the MCP endpoint accepts POST only.", {"reason": "method_not_allowed"}),
            Allow="POST",
        )

    if http.media_type(request.headers.get("content-type")) != "application/json":
        return _refused(415, "unsupported_media_type", "Unsupported Media Type: send the message as application/json.")
    if not http.accepts_json_and_sse(request.headers.get("accept")):
        return _refused(406, "not_acceptable", "Not Acceptable: list both application/json and text/event-stream in Accept.")

    allowed = getattr(settings, "MCP_ALLOWED_ORIGINS", None) or []
    if isinstance(allowed, str):
        allowed = [allowed]
    if not http.origin_allowed(request.headers.getlist("origin"), allowed):
        # The header is chosen by the caller: repr keeps control characters
        # from forging log lines. It is not echoed back.
        logger.warning("mcp: refused Origin %s from %s", repr(request.headers.get("origin"))[:200], client_ip())
        return _refused(403, "origin_not_allowed", "Forbidden: this Origin is not allowed to call the MCP endpoint.")

    peer = client_ip() or "unknown"
    retry = _auth_retry_after(peer)
    if retry:
        return _refused(429, "authentication_throttled", "Too many invalid credentials. Retry later.", retry_after=retry)
    raw_token = http.parse_bearer(request.headers.getlist("authorization"))
    if raw_token is None:
        return _json(
            401,
            error_body(401, "Unauthorized: a bearer personal access token is required.", {"reason": "unauthorized"}),
            **{"WWW-Authenticate": _CHALLENGE},
        )

    # Checked against the database on every request: a token that was revoked
    # or has expired is refused from its next call on.
    try:
        principal = await get_mcp_authenticator()(db, raw_token)
        if isinstance(db, AsyncSession) and db.in_transaction():
            # The operation may call a REST handler in-process and obtain a
            # separate DB connection. Release the authentication read first.
            await db.rollback()
    except Exception as exc:
        _log_failure("token authentication failed", exc, raw_token)
        return _refused(500, "internal_error", "Internal Server Error.")
    if principal is None:
        _auth_retry_after(peer, record=True)
        logger.warning("mcp: refused bearer credential from %s", peer)
        return _json(
            401,
            error_body(401, "Unauthorized: the token is unknown, expired or revoked.", {"reason": "unauthorized"}),
            **{"WWW-Authenticate": _CHALLENGE + ', error="invalid_token"'},
        )

    # Name the credential the way the REST dependency does, so that an audit
    # row written for an operation reached directly (not through the REST
    # loopback) records the same credential identifier as its REST twin.
    from app.services.api_tokens import CREDENTIAL_SCOPE_KEY

    allowed_roles = getattr(settings, "MCP_ALLOWED_ROLES", None)
    if allowed_roles is not None and principal.user.role not in allowed_roles:
        return _refused(403, "role_not_allowed", "This account's role cannot access the MCP endpoint.")

    request.state.api_token = principal
    request.scope[CREDENTIAL_SCOPE_KEY] = getattr(principal, "credential_id", None)

    limits = _limits(settings)
    try:
        raw = await http.read_bounded_body(request, limits["body"])
    except ClientDisconnect:
        return Response(status_code=202, headers=_BASE_HEADERS)
    except http.BodyTooLarge as exc:
        return _refused(413, "payload_too_large", f"Payload Too Large: {exc}.", limit_bytes=limits["body"])
    except http.InvalidContentLength:
        return _refused(400, "invalid_content_length", "Bad Request: Content-Length is not a valid length.")

    message = None
    negotiated: Negotiated | None = None
    request_id: Any = NO_ID
    try:
        message = parse_message(raw)
        request_id = NO_ID if message.is_notification else message.id
        negotiated = negotiate(message, request.headers)
        if message.is_notification:
            if message.method == "notifications/cancelled":
                related = message.params.get("requestId")
                if type(related) in (str, int):
                    pending = _running_requests.get((principal.id, related), ())
                    if len(pending) == 1:
                        next(iter(pending)).cancel()
            return Response(status_code=202, headers=_BASE_HEADERS)

        if message.method == "subscriptions/listen" and negotiated.modern:
            # A request-scoped event stream, owned by app.services.mcp.subscriptions:
            # no session, bounded in time, and re-checked against its credential
            # while it stays open.
            from app.services.mcp.subscriptions import listen

            stream = await listen(message, principal)
            # The revision asks for this so that a reverse proxy delivers events
            # as they are written instead of buffering them.
            stream.headers["X-Accel-Buffering"] = "no"
            return stream

        credential = principal.id
        refused = _inflight.acquire(credential, per_credential=limits["per_token"], total=limits["global"])
        if refused is not None:
            logger.warning(
                "mcp: %s in-flight limit reached (credential %r, client %s)",
                "per-credential" if refused == 429 else "global", credential, client_ip(),
            )
            return _refused(
                refused,
                "too_many_requests" if refused == 429 else "overloaded",
                "Too Many Requests: this credential has too many requests in flight. Retry later."
                if refused == 429 else "Service Unavailable: the MCP endpoint is at capacity. Retry later.",
                retry_after=1,
            )

        call = server.Call(request, principal, raw_token, get_mcp_registry(), negotiated)
        try:
            result = await _run_request(message, call, limits["timeout"])
            if result is None:
                raise McpError(INTERNAL_ERROR, "Internal error: the method returned no result")
            body = server.encode(message, call, result, limits["response"])
        finally:
            _inflight.release(credential)
        return Response(body, media_type="application/json", headers=_BASE_HEADERS)
    except _RequestCancelled:
        return Response(status_code=202, headers=_BASE_HEADERS)
    except McpError as error:
        if error.code == INTERNAL_ERROR and error.__cause__ is not None:
            # A method failed unexpectedly; the cause stays in the log only.
            _log_failure(f"handling {getattr(message, 'method', 'a request')} failed", error.__cause__, raw_token)
        # A refusal raised while the message was still being decoded carries
        # the id it managed to read; otherwise the request's own id is echoed.
        echo = error.request_id if error.request_id is not NO_ID else request_id
        status = error_status(error, negotiated, request.headers)
        return _json(status, error_body(error.code, error.message, error.data, echo))
    except TimeoutError:
        # Only the request deadline lands here; a timeout inside a method has
        # already been turned into an internal error with its cause attached.
        error = McpError(INTERNAL_ERROR, "Internal error: the request timed out",
                         {"reason": "timeout", "timeout_seconds": limits["timeout"]})
        return _json(error_status(error, negotiated), error_body(error.code, error.message, error.data, request_id))
    except Exception as exc:
        _log_failure(f"handling {getattr(message, 'method', 'a request')} failed", exc, raw_token)
        return _refused(500, "internal_error", "Internal Server Error.")
