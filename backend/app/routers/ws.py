# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.database import get_db
from app.routers.labs import _mask_node_credentials, _scoped_lab_path
from app.services.auth_throttle import AuthThrottled, auth_throttle
from app.services.ws_hub import ws_hub
from app.services.lab_paths import lab_identity, read_canonical_lab
from app.services.lab_service import LabService, _labs_dir, _normalize_relative_lab_path
from app.services.node_runtime_service import NodeRuntimeService

# WebSocket routes don't carry HTTP response codes the way REST routes do
# (the WebSocket protocol uses close codes, not response codes), so the
# COMMON_RESPONSES spread is intentionally omitted here.
router = APIRouter(prefix="/ws", tags=["websocket"])


async def _lab_event_principal(token):
    from app.services.api_tokens import authenticate_pat

    async for db in get_db():
        return await auth_throttle.guard(token, lambda: authenticate_pat(db, token))


async def _lookup_event_principal(token_id):
    from app.services.api_tokens import lookup_pat

    async for db in get_db():
        return await lookup_pat(db, token_id)


def _event_access(principal, lab):
    if principal is None or "labs:read" not in principal.scopes or not principal.permits_lab(lab):
        return False
    try:
        return _normalize_relative_lab_path(
            _scoped_lab_path(principal.user, lab, treat_as_absolute=True)
        ) == lab
    except (PermissionError, ValueError):
        return False


class _TokenSubscriber:
    """Expose event cursors to automation without streaming console/config data."""

    def __init__(self, socket, token_id, lab, identity):
        self.socket = socket
        self.token_id = token_id
        self.lab = lab
        self.identity = identity
        self.closed = asyncio.Event()
        self.lock = asyncio.Lock()
        self.pending = asyncio.Queue(maxsize=200)
        self.overflow = asyncio.Event()

    async def check(self):
        if self.closed.is_set():
            return False
        try:
            allowed = _event_access(await _lookup_event_principal(self.token_id), self.lab)
            if allowed:
                root = _labs_dir()
                data = await asyncio.to_thread(read_canonical_lab, root, root / self.lab)
                allowed = lab_identity(data) == self.identity
        except Exception:
            allowed = False
        if not allowed and not self.closed.is_set():
            self.closed.set()
            await self.socket.close(code=1008)
        return allowed

    async def send_json(self, event):
        # The hub publishes on mutation paths. A slow automation client may
        # reconnect and replay, but must never stall an authored lab save.
        try:
            self.pending.put_nowait(event)
        except asyncio.QueueFull:
            self.overflow.set()

    async def write_event(self, event):
        async with self.lock:
            if not await self.check():
                raise WebSocketDisconnect(code=1008)
            cursor = {key: event[key] for key in ("type", "seq") if key in event}
            revision = (event.get("payload") or {}).get("revision")
            if type(revision) is int and revision >= 0:
                cursor["revision"] = revision
            async with asyncio.timeout(5):
                await self.socket.send_json(cursor)

    async def wait(self):
        async def read():
            while True:
                await self.socket.receive_text()

        async def review():
            while not self.closed.is_set():
                await asyncio.sleep(5)
                async with self.lock:
                    if not await self.check():
                        break

        async def send():
            while True:
                await self.write_event(await self.pending.get())

        tasks = [asyncio.create_task(worker()) for worker in
                 (read, review, send, self.closed.wait, self.overflow.wait)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if self.overflow.is_set() and not self.closed.is_set():
                await self.socket.close(code=1013)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


@router.websocket("/labs/{lab:path}")
async def lab_ws(websocket: WebSocket, lab: str, last_seq: int = 0):
    # Browser sessions use cookies. Non-browser clients use a scoped bearer token.
    user = None
    scheme, _, candidate = websocket.headers.get("authorization", "").partition(" ")
    token = None
    principal = None
    try:
        if scheme.lower() == "bearer":
            if candidate:
                token = candidate
                principal = await _lab_event_principal(token)
                if principal is not None:
                    user = principal.user
        else:
            async for db in get_db():
                from app.services.auth_service import AuthService
                session_cookie = websocket.cookies.get("nova_session")
                user_cookie = websocket.cookies.get("nova_user")
                if session_cookie and user_cookie:
                    auth_service = AuthService(db)
                    db_user = await auth_service.validate_session(session_cookie, user_cookie)
                    if db_user:
                        from app.schemas.user import UserRead
                        user = UserRead.model_validate(db_user)
                break
    except AuthThrottled:
        # "Try again later": the credential was not checked.
        await websocket.close(code=1013)
        return
    except Exception:
        pass

    if user is None:
        await websocket.close(code=1008)
        return

    # #327: the event stream and resnapshot carry the lab's topology, so the
    # caller must be able to open the lab, as on the HTTP lab routes.
    # #330: subscribe, replay and resnapshot under the same normalized key
    # publishers use, not the raw route value.
    try:
        # ``{lab:path}`` also matches an empty path. A folder-scoped user
        # would otherwise be subscribed to their folder itself.
        if not lab.strip().replace("\\", "/").strip("/"):
            raise ValueError("empty lab path")
        scoped = _scoped_lab_path(user, lab, treat_as_absolute=True)
        lab = _normalize_relative_lab_path(scoped)
        if token is not None and not _event_access(principal, lab):
            raise PermissionError("Lab event access denied")
        if not await asyncio.to_thread(LabService.file_exists, lab):
            raise FileNotFoundError(lab)
        labs_dir = _labs_dir()
        identity = lab_identity(await asyncio.to_thread(read_canonical_lab, labs_dir, labs_dir / lab))
        if token is not None and identity is None:
            raise FileNotFoundError(lab)
    except (OSError, ValueError):
        await websocket.close(code=1008)
        return

    subscriber = _TokenSubscriber(websocket, principal.id, lab, identity) if principal is not None else websocket
    await websocket.accept()
    send_event = subscriber.write_event if token is not None else websocket.send_json
    try:
        await send_event({"type": "hello", "seq": ws_hub.head_seq(lab)})
        while True:
            head = ws_hub.head_seq(lab)
            events, needs_resnap = ws_hub.replay_since(lab, last_seq, identity=identity)
            if needs_resnap:
                await send_event({"type": "force_resnapshot"})
                if token is not None:
                    await send_event({"type": "snapshot_required", "seq": head})
                    if await ws_hub.subscribe(lab, subscriber, after_seq=head, identity=identity):
                        break
                    last_seq = head
                    continue
                try:
                    data = await asyncio.to_thread(LabService.read_lab_json_static, lab)
                except (OSError, ValueError):
                    await websocket.close(code=1008)
                    return
                if lab_identity(data) != identity:
                    await websocket.close(code=1008)
                    return
                masked_data = dict(data)
                if isinstance(data.get("nodes"), dict):
                    masked_data["nodes"] = {
                        node_id: _mask_node_credentials(node) if isinstance(node, dict) else node
                        for node_id, node in data["nodes"].items()
                    }
                await websocket.send_json({
                    "seq": head,
                    "type": "lab_topology",
                    "rev": str(masked_data.get("id", "")),
                    "generation": NodeRuntimeService.get_discovery_generation(str(masked_data.get("id", ""))),
                    "payload": masked_data,
                })
            else:
                for ev in events:
                    await send_event(
                        {"seq": ev.seq, "type": ev.type, "rev": ev.rev, "payload": ev.payload}
                    )

            # An event can land while sending the handshake or replay. Catch it
            # before handing the connection over to live publication.
            if await ws_hub.subscribe(lab, subscriber, after_seq=head, identity=identity):
                break
            last_seq = head

        if token is not None:
            await subscriber.wait()
        else:
            while True:
                await websocket.receive_text()
    except (WebSocketDisconnect, TimeoutError):
        pass
    finally:
        await ws_hub.unsubscribe(lab, subscriber)
