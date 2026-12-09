# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.database import get_db
from app.routers.labs import LabAccessDenied, _authorize_lab, _existing_lab_path
from app.schemas.user import UserRead
from app.services.auth_service import AuthService
from app.services.auth_throttle import AuthThrottled, auth_throttle
from app.services.lab_paths import lab_identity, read_canonical_lab
from app.services.lab_service import LabService, _labs_dir
from app.services.node_runtime_service import NodeRuntimeService
from app.services.ws_hub import ws_hub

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
    return principal is not None and "labs:read" in principal.scopes and principal.permits_lab(lab)


async def _session_event_user(socket):
    session = socket.cookies.get("nova_session")
    username = socket.cookies.get("nova_user")
    if session and username:
        async for db in get_db():
            user = await AuthService(db).validate_session(session, username)
            return UserRead.model_validate(user) if user else None
    return None


async def _event_lab(user, lab):
    async for db in get_db():
        path, expected_id = await _authorize_lab(user, lab, db)
        root = _labs_dir()
        data = await asyncio.to_thread(read_canonical_lab, root, root / path)
        identity = lab_identity(data)
        if not identity or (expected_id is not None and identity != expected_id):
            raise LabAccessDenied("Access denied.")
        return path, identity
    raise LabAccessDenied("Access denied.")


class _Subscriber:
    """Recheck access and lab identity before emitting queued events."""

    def __init__(self, socket, token_id, lab, identity):
        self.socket = socket
        self.token_id = token_id
        self.lab = lab
        self.identity = identity
        self.closed = asyncio.Event()
        self.lock = asyncio.Lock()
        self.pending = asyncio.Queue(maxsize=200)
        self.overflow = asyncio.Event()
        self.snapshot_seq = -1

    async def check(self):
        if self.closed.is_set():
            return False
        try:
            if self.token_id is None:
                user = await _session_event_user(self.socket)
            else:
                principal = await _lookup_event_principal(self.token_id)
                user = principal.user if _event_access(principal, self.lab) else None
            allowed = False
            if user is not None:
                _, identity = await _event_lab(user, self.lab)
                allowed = identity == self.identity
        except Exception:
            allowed = False
        if not allowed and not self.closed.is_set():
            self.closed.set()
            await self.socket.close(code=1008)
        return allowed

    async def send_json(self, event):
        # The hub publishes on mutation paths. A slow client may
        # reconnect and replay, but must never stall an authored lab save.
        try:
            self.pending.put_nowait(event)
        except asyncio.QueueFull:
            self.overflow.set()

    async def send_lab_event(self, event):
        if event.identity is None:
            await self.send_json({"type": "snapshot_required", "seq": event.seq})
        else:
            await self.send_json({
                "seq": event.seq, "type": event.type, "rev": event.rev, "payload": event.payload,
            })

    async def write_event(self, event):
        async with self.lock:
            if type(event.get("seq")) is int and event["seq"] <= self.snapshot_seq:
                return
            if not await self.check():
                raise WebSocketDisconnect(code=1008)
            async with asyncio.timeout(5):
                if self.token_id is None and event["type"] == "snapshot_required":
                    head = ws_hub.head_seq(self.lab)
                    try:
                        data = await asyncio.to_thread(LabService.read_lab_json_static, self.lab)
                    except (OSError, ValueError):
                        data = None
                    if lab_identity(data) != self.identity:
                        await self.socket.close(code=1008)
                        raise WebSocketDisconnect(code=1008)
                    await self.socket.send_json({"type": "force_resnapshot"})
                    self.snapshot_seq = head
                    event = {
                        "seq": head, "type": "lab_topology", "rev": self.identity,
                        "generation": NodeRuntimeService.get_discovery_generation(self.identity),
                        "payload": data,
                    }
                elif self.token_id is not None:
                    if event["type"] == "snapshot_required":
                        await self.socket.send_json({"type": "force_resnapshot"})
                    cursor = {key: event[key] for key in ("type", "seq") if key in event}
                    revision = (event.get("payload") or {}).get("revision")
                    if type(revision) is int and revision >= 0:
                        cursor["revision"] = revision
                    event = cursor
                await self.socket.send_json(event)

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
            user = await _session_event_user(websocket)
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
        if token is not None:
            lab = await asyncio.to_thread(_existing_lab_path, lab)
            if not _event_access(principal, lab):
                raise LabAccessDenied("Access denied.")
        lab, identity = await _event_lab(user, lab)
    except (LabAccessDenied, OSError, ValueError):
        await websocket.close(code=1008)
        return

    subscriber = _Subscriber(websocket, principal.id if principal is not None else None, lab, identity)
    await websocket.accept()
    send_event = subscriber.write_event
    try:
        await send_event({"type": "hello", "seq": ws_hub.head_seq(lab)})
        while True:
            head = ws_hub.head_seq(lab)
            events, needs_resnap = ws_hub.replay_since(lab, last_seq, identity=identity, require_identity=True)
            if needs_resnap:
                await send_event({"type": "snapshot_required", "seq": head})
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

        await subscriber.wait()
    except (WebSocketDisconnect, TimeoutError):
        pass
    finally:
        await ws_hub.unsubscribe(lab, subscriber)
