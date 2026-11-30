"""Bounded topology resource subscriptions for Streamable HTTP (#438)."""

import asyncio
from collections import Counter
from urllib.parse import unquote

from fastapi.responses import StreamingResponse

from app.database import async_session_maker
from app.services.api_tokens import lookup_pat
from app.services.mcp import server
from app.services.mcp.jsonrpc import INVALID_PARAMS, McpError, dump
from app.services.mcp.negotiation import SERVER_INFO_META
from app.services.mcp_tools import ToolError, _filename, _snapshot
from app.services.ws_hub import ws_hub

RESOURCE_BASE = "nova-ve://labs/"
SUBSCRIPTION_ID = "io.modelcontextprotocol/subscriptionId"
_MAX_STREAMS = 32
_STREAMS_PER_CREDENTIAL = 2
_MAX_RESOURCES = 12
_RECHECK_SECONDS = 5
_MAX_STREAM_SECONDS = 300
_streams: Counter = Counter()


def active_count() -> int:
    return sum(_streams.values())


class _Notice:
    def __init__(self, wake: asyncio.Event):
        self.wake = wake
        self.changed = False

    async def send_json(self, event):
        if "seq" in event:
            self.changed = True
            self.wake.set()


def _event(message):
    return b"data: " + dump(message) + b"\n\n"


def _notification(method, params, request_id):
    return _event({
        "jsonrpc": "2.0", "method": method,
        "params": {**params, "_meta": {SUBSCRIPTION_ID: request_id, SERVER_INFO_META: server.server_info()}},
    })


async def _current_targets(token_id, targets):
    async with async_session_maker() as db:
        principal = await lookup_pat(db, token_id)
    if principal is None or "labs:read" not in principal.scopes:
        return False
    try:
        for filename, identity, notice in targets.values():
            if _filename(principal, filename) != filename:
                return False
            data = await asyncio.to_thread(_snapshot, filename)
            if data.get("id") != identity:
                return False
    except ToolError:
        return False
    return True


async def listen(message, principal):
    params = message.params.get("notifications")
    uris = params.get("resourceSubscriptions") if isinstance(params, dict) else None
    if not isinstance(uris, list) or not 0 < len(uris) <= _MAX_RESOURCES or any(
        not isinstance(uri, str) or len(uri) > 1024 or not uri.startswith(RESOURCE_BASE) for uri in uris
    ):
        raise McpError(INVALID_PARAMS, "Request between one and twelve lab topology resource URIs.")
    if "labs:read" not in principal.scopes:
        raise McpError(INVALID_PARAMS, "Lab resource subscription is unavailable to this token.")
    wake = asyncio.Event()
    targets = {}
    try:
        for uri in dict.fromkeys(uris):
            filename = _filename(principal, unquote(uri.removeprefix(RESOURCE_BASE)))
            data = await asyncio.to_thread(_snapshot, filename)
            if not data.get("id"):
                raise ToolError(404, "Lab not found.")
            targets[uri] = (filename, data["id"], _Notice(wake))
    except ToolError:
        raise McpError(INVALID_PARAMS, "A requested lab resource is unavailable.") from None

    async def stream():
        token_id = principal.id
        if _streams[token_id] >= _STREAMS_PER_CREDENTIAL or sum(_streams.values()) >= _MAX_STREAMS:
            yield _event({"jsonrpc": "2.0", "id": message.id, "error": {
                "code": -32000, "message": "Subscription capacity reached. Retry later.",
            }})
            return

        _streams[token_id] += 1
        try:
            for filename, identity, notice in targets.values():
                await ws_hub.subscribe(filename, notice, identity=identity)
            if not await _current_targets(token_id, targets):
                yield _event({"jsonrpc": "2.0", "id": message.id, "error": {
                    "code": -32602, "message": "Lab resource subscription is unavailable.",
                }})
                return
            yield _notification("notifications/subscriptions/acknowledged", {
                "notifications": {"resourceSubscriptions": list(targets)},
            }, message.id)

            loop = asyncio.get_running_loop()
            expires = loop.time() + _MAX_STREAM_SECONDS
            while loop.time() < expires:
                try:
                    await asyncio.wait_for(wake.wait(), _RECHECK_SECONDS)
                except TimeoutError:
                    pass
                if not await _current_targets(token_id, targets):
                    break
                wake.clear()
                changed = []
                for uri, (_, _, notice) in targets.items():
                    if notice.changed:
                        changed.append(uri)
                        notice.changed = False
                for uri in changed:
                    yield _notification("notifications/resources/updated", {"uri": uri}, message.id)
                if not changed:
                    yield b": keep-alive\n\n"
            yield _notification("notifications/cancelled", {"requestId": message.id}, message.id)
            yield _event({"jsonrpc": "2.0", "id": message.id, "result": {
                "resultType": "complete",
                "_meta": {SUBSCRIPTION_ID: message.id, SERVER_INFO_META: server.server_info()},
            }})
        finally:
            for filename, _, notice in targets.values():
                await ws_hub.unsubscribe(filename, notice)
            _streams[token_id] -= 1
            if not _streams[token_id]:
                del _streams[token_id]

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})
