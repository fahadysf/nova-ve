# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for WebSocket hub: seq counter, 200-event ring buffer, and replay."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDisconnect

from app.main import app
from app.services import ws_hub as ws_hub_module
from app.services.ws_hub import WsHub


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fresh_hub() -> WsHub:
    """Return a brand-new WsHub and patch the singleton used by the router."""
    hub = WsHub(ring_size=200)
    ws_hub_module.ws_hub = hub
    # Also patch the reference already imported inside app.routers.ws
    import app.routers.ws as ws_router_mod
    ws_router_mod.ws_hub = hub
    return hub


def _make_fake_user():
    return SimpleNamespace(
        id=1,
        username="testuser",
        role="user",
        email="test@example.com",
        name="Test User",
        html5=True,
        folder="/",
    )


def _patch_auth_ok(monkeypatch, user=None):
    """Make the WebSocket auth path succeed without a real DB."""
    fake_user_obj = user or _make_fake_user()

    async def fake_validate_session(self, token, username):
        return fake_user_obj

    monkeypatch.setattr(
        "app.services.auth_service.AuthService.validate_session",
        fake_validate_session,
    )
    # Patch UserRead.model_validate to return the SimpleNamespace directly
    import app.routers.ws as ws_router_mod
    monkeypatch.setattr(
        "app.schemas.user.UserRead.model_validate",
        lambda obj: obj,
    )


def _cookies_with_session():
    return {"nova_session": "fake-token", "nova_user": "testuser"}


def _scoped_user(folder="/lanes/alpha"):
    user = _make_fake_user()
    user.folder = folder
    return user


@pytest.fixture()
def lab_files(monkeypatch, tmp_path):
    monkeypatch.setattr("app.services.lab_service.get_settings", lambda: SimpleNamespace(LABS_DIR=tmp_path))

    owners = {}

    async def find_lab(self, filename):
        return SimpleNamespace(owner=owners[filename], id=filename) if filename in owners else None

    monkeypatch.setattr("app.services.lab_service.LabService.get_lab_by_filename", find_lab)

    def write_lab(relative_path, owner="testuser"):
        owners[relative_path] = owner
        path = tmp_path / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema": 2, "id": relative_path, "nodes": {}, "networks": {}, "links": []}))
        return path

    return write_lab


def _publish(hub, lab, event_type, payload, *, socket=None, tagged=True):
    async def publish():
        await hub.publish(lab, event_type, payload, identity=lab if tagged else None)

    if socket is not None:
        socket.portal.call(publish)
        return
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(publish())
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_unauth_close_1008():
    """Connecting without a session cookie must result in close code 1008."""
    _fresh_hub()
    client = TestClient(app, raise_server_exceptions=False)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/labs/testlab"):
            pass
    assert exc_info.value.code == 1008


def test_seq_replay_buffer(monkeypatch, lab_files):
    """Publish 3 events then connect with last_seq=0; receive hello + 3 replayed events."""
    hub = _fresh_hub()
    _patch_auth_ok(monkeypatch)
    lab_files("X")

    # Publish 3 events synchronously using asyncio.run on a fresh loop
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(hub.publish("X", "link_created", {"a": 1}, identity="X"))
        loop.run_until_complete(hub.publish("X", "link_created", {"a": 2}, identity="X"))
        loop.run_until_complete(hub.publish("X", "link_created", {"a": 3}, identity="X"))
    finally:
        loop.close()

    client = TestClient(app, raise_server_exceptions=True)
    with client.websocket_connect(
        "/ws/labs/X?last_seq=0", cookies=_cookies_with_session()
    ) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello"
        assert hello["seq"] == 3  # head_seq after 3 publishes

        # Receive the 3 replayed events
        ev1 = ws.receive_json()
        ev2 = ws.receive_json()
        ev3 = ws.receive_json()
        assert ev1["seq"] == 1
        assert ev2["seq"] == 2
        assert ev3["seq"] == 3

        # Publish a 4th event; the subscriber (our WS) should receive it
        _publish(hub, "X", "link_created", {"a": 4}, socket=ws)

        ev4 = ws.receive_json()
        assert ev4["seq"] == 4


def test_force_resnapshot_when_seq_too_old(monkeypatch, lab_files):
    """Overflow ring (250 events), connect with last_seq=10; expect force_resnapshot + lab_topology."""
    hub = _fresh_hub()
    _patch_auth_ok(monkeypatch)
    lab_files("X")

    loop = asyncio.new_event_loop()
    try:
        for i in range(250):
            loop.run_until_complete(hub.publish("X", "node_updated", {"i": i}))
    finally:
        loop.close()

    # Ring has 200 events; oldest seq should be 51
    state = hub._labs["X"]
    ring_events = list(state.events)
    assert len(ring_events) == 200
    assert ring_events[0].seq == 51

    client = TestClient(app, raise_server_exceptions=True)
    with client.websocket_connect(
        "/ws/labs/X?last_seq=10", cookies=_cookies_with_session()
    ) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello"

        resnap = ws.receive_json()
        assert resnap["type"] == "force_resnapshot"

        topo = ws.receive_json()
        assert topo["type"] == "lab_topology"
        assert "payload" in topo


def test_seq_monotonic_per_lab():
    """Events for labs A and B each start at seq=1 and count up independently."""
    hub = _fresh_hub()

    loop = asyncio.new_event_loop()
    try:
        ev_a1 = loop.run_until_complete(hub.publish("A", "node_created", {"x": 1}))
        ev_b1 = loop.run_until_complete(hub.publish("B", "node_created", {"x": 1}))
        ev_a2 = loop.run_until_complete(hub.publish("A", "node_created", {"x": 2}))
        ev_b2 = loop.run_until_complete(hub.publish("B", "node_created", {"x": 2}))
    finally:
        loop.close()

    assert ev_a1.seq == 1
    assert ev_a2.seq == 2
    assert ev_b1.seq == 1
    assert ev_b2.seq == 2
    assert hub.head_seq("A") == 2
    assert hub.head_seq("B") == 2


def test_nested_folder_lab_connects_and_replays(monkeypatch, lab_files):
    """#330: a lab inside a folder must connect and replay its events.

    Publishers key the hub by the normalized lab path, so the socket for
    ``team/project/lab.json`` must subscribe under that same key.
    """
    hub = _fresh_hub()
    _patch_auth_ok(monkeypatch)
    lab = "team/project/lab.json"
    lab_files(lab)
    _publish(hub, lab, "node_created", {"x": 1})

    client = TestClient(app, raise_server_exceptions=True)
    client.cookies.update(_cookies_with_session())
    with client.websocket_connect(f"/ws/labs/{lab}?last_seq=0") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello"
        assert hello["seq"] == 1
        ev = ws.receive_json()
        assert ev["type"] == "node_created"

        _publish(hub, lab, "node_created", {"x": 2}, socket=ws)
        assert ws.receive_json()["seq"] == 2


@pytest.mark.parametrize("folder", ["/", "/teamB"])
def test_foreign_lab_closes_1008(monkeypatch, lab_files, folder):
    _fresh_hub()
    _patch_auth_ok(monkeypatch, _scoped_user(folder))
    lab_files("teamB/lab.json", owner="other")
    client = TestClient(app, raise_server_exceptions=False)
    client.cookies.update(_cookies_with_session())
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/labs/teamB/lab.json"):
            pass
    assert exc_info.value.code == 1008


def test_nested_lab_dotdot_closes_1008(monkeypatch):
    """#330/#327: ``..`` segments in a nested lab path stay refused."""
    _fresh_hub()
    _patch_auth_ok(monkeypatch)
    client = TestClient(app, raise_server_exceptions=False)
    client.cookies.update(_cookies_with_session())
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/labs/team%2F..%2Fsecret%2Flab.json"):
            pass
    assert exc_info.value.code == 1008


def test_scoped_user_connects_to_own_lab_outside_home(monkeypatch, lab_files):
    hub = _fresh_hub()
    _patch_auth_ok(monkeypatch, _scoped_user("/other"))
    lab_files("lanes/alpha/lab.json")
    _publish(hub, "lanes/alpha/lab.json", "link_created", {"a": 1})

    client = TestClient(app, raise_server_exceptions=True)
    client.cookies.update(_cookies_with_session())
    with client.websocket_connect("/ws/labs/lanes%2Falpha%2Flab.json?last_seq=0") as ws:
        assert ws.receive_json() == {"type": "hello", "seq": 1}
        assert ws.receive_json()["payload"] == {"a": 1}
        _publish(hub, "lanes/alpha/lab.json", "link_deleted", {"a": 2}, socket=ws)
        assert ws.receive_json()["payload"] == {"a": 2}


def test_browser_event_drops_access_after_owner_changes(monkeypatch, lab_files):
    hub = _fresh_hub()
    _patch_auth_ok(monkeypatch)
    path = "private/lab.json"
    lab_files(path)
    client = TestClient(app)
    client.cookies.update(_cookies_with_session())
    with client.websocket_connect(f"/ws/labs/{path}") as ws:
        assert ws.receive_json()["type"] == "hello"
        lab_files(path, owner="other")
        _publish(hub, path, "lab_topology", {"private": True}, socket=ws)
        with pytest.raises(WebSocketDisconnect) as failure:
            ws.receive_json()
        assert failure.value.code == 1008


def test_scoped_user_connects_to_shared_lab(monkeypatch, lab_files):
    """#330: /Shared is resolved at the labs root for a folder-scoped user."""
    hub = _fresh_hub()
    _patch_auth_ok(monkeypatch, _scoped_user())
    lab_files("Shared/x.json")
    client = TestClient(app, raise_server_exceptions=True)
    client.cookies.update(_cookies_with_session())
    with client.websocket_connect("/ws/labs/Shared%2Fx.json") as ws:
        assert ws.receive_json() == {"type": "hello", "seq": 0}
        _publish(hub, "Shared/x.json", "link_created", {"a": 1}, socket=ws)
        assert ws.receive_json()["payload"] == {"a": 1}


def test_socket_subscribes_under_the_publishers_key(monkeypatch, lab_files):
    """#330: publishers key events by the normalized lab path.

    ``{lab:path}`` also accepts a leading or doubled slash, so subscribing
    under the string from the URL would miss every event for that lab.
    """
    hub = _fresh_hub()
    _patch_auth_ok(monkeypatch)
    lab_files("team/project/lab.json")
    client = TestClient(app, raise_server_exceptions=True)
    client.cookies.update(_cookies_with_session())
    with client.websocket_connect("/ws/labs/%2Fteam%2F%2Fproject%2Flab.json") as ws:
        assert ws.receive_json()["type"] == "hello"
        subscribed = []
        for _attempt in range(100):  # the handler subscribes right after hello
            subscribed = [key for key, state in hub._labs.items() if state.subscribers]
            if subscribed:
                break
            time.sleep(0.01)
        assert subscribed == ["team/project/lab.json"]
        _publish(hub, "team/project/lab.json", "link_created", {"a": 1}, socket=ws)
        assert ws.receive_json()["payload"] == {"a": 1}


@pytest.mark.parametrize("scoped", [False, True], ids=["unrestricted", "scoped"])
@pytest.mark.parametrize("path", ["", "/", "%5C", "%20"], ids=["empty", "slash", "backslash", "blank"])
def test_no_lab_path_closes_1008(monkeypatch, scoped, path):
    """#330: ``{lab:path}`` also matches a path without a lab in it.

    For a folder-scoped user it would otherwise resolve to the folder
    itself and subscribe to it.
    """
    _fresh_hub()
    _patch_auth_ok(monkeypatch, _scoped_user() if scoped else None)
    client = TestClient(app, raise_server_exceptions=False)
    client.cookies.update(_cookies_with_session())
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/ws/labs/{path}"):
            pass
    assert exc_info.value.code == 1008


@pytest.mark.parametrize("path", ["team/missing.json", "team"])
def test_subscription_requires_a_lab_file(monkeypatch, lab_files, path):
    hub = _fresh_hub()
    _patch_auth_ok(monkeypatch, _scoped_user("/team"))
    lab_files("team/existing.json")
    client = TestClient(app)
    client.cookies.update(_cookies_with_session())

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/ws/labs/{path}"):
            pass

    assert exc_info.value.code == 1008
    assert path not in hub._labs


def test_reconnect_with_cursor_from_restarted_hub_resnapshots(monkeypatch, lab_files):
    _fresh_hub()
    _patch_auth_ok(monkeypatch)
    lab = "team/restart.json"
    lab_files(lab)
    client = TestClient(app)
    client.cookies.update(_cookies_with_session())
    with client.websocket_connect(f"/ws/labs/{lab}?last_seq=99") as ws:
        assert ws.receive_json() == {"type": "hello", "seq": 0}
        assert ws.receive_json() == {"type": "force_resnapshot"}
        snapshot = ws.receive_json()
        assert snapshot["type"] == "lab_topology"
        assert snapshot["seq"] == 0
        assert snapshot["payload"]["id"] == lab


def test_subscription_catches_event_published_during_replay(monkeypatch, lab_files):
    hub = _fresh_hub()
    _patch_auth_ok(monkeypatch)
    lab = "team/replay.json"
    lab_files(lab)
    _publish(hub, lab, "node_created", {"node_id": 1})
    subscribe = hub.subscribe
    attempts = 0

    async def subscribe_after_publish(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await hub.publish(lab, "network_created", {"network": {"id": 1}}, identity=lab)
        return await subscribe(*args, **kwargs)

    monkeypatch.setattr(hub, "subscribe", subscribe_after_publish)
    client = TestClient(app)
    client.cookies.update(_cookies_with_session())
    with client.websocket_connect(f"/ws/labs/{lab}") as ws:
        assert ws.receive_json() == {"type": "hello", "seq": 1}
        assert ws.receive_json()["type"] == "node_created"
        assert ws.receive_json()["type"] == "network_created"


def test_replacement_lab_does_not_replay_previous_runtime_events(monkeypatch, lab_files):
    hub = _fresh_hub()
    _patch_auth_ok(monkeypatch)
    lab = "team/replaced.json"
    lab_files(lab)

    async def publish_runtime_events():
        await hub.publish(lab, "node_warning", {"node_id": 1}, identity="previous-lab")
        await hub.publish(lab, "node_warning", {"node_id": 2}, identity=lab)

    asyncio.run(publish_runtime_events())
    client = TestClient(app)
    client.cookies.update(_cookies_with_session())
    with client.websocket_connect(f"/ws/labs/{lab}") as ws:
        assert ws.receive_json() == {"type": "hello", "seq": 2}
        event = ws.receive_json()
        assert event["payload"] == {"node_id": 2}
        assert event["seq"] == 2


def test_browser_cannot_subscribe_after_file_identity_changes(monkeypatch, lab_files):
    _fresh_hub()
    _patch_auth_ok(monkeypatch)
    path = "private/lab.json"
    lab_file = lab_files(path)
    replacement = json.loads(lab_file.read_text())
    replacement["id"] = "replacement-lab"
    lab_file.write_text(json.dumps(replacement))
    client = TestClient(app)
    client.cookies.update(_cookies_with_session())

    with pytest.raises(WebSocketDisconnect) as failure:
        with client.websocket_connect(f"/ws/labs/{path}"):
            pass
    assert failure.value.code == 1008


def test_untagged_events_supply_only_a_fresh_snapshot(monkeypatch, lab_files):
    hub = _fresh_hub()
    _patch_auth_ok(monkeypatch)
    path = "team/replaced.json"
    _publish(hub, path, "node_warning", {"private": "previous lab"}, tagged=False)
    lab_files(path)
    client = TestClient(app)
    client.cookies.update(_cookies_with_session())

    with client.websocket_connect(f"/ws/labs/{path}") as ws:
        assert ws.receive_json() == {"type": "hello", "seq": 1}
        for seq in (1, 2):
            if seq == 2:
                _publish(hub, path, "node_warning", {"private": "old lab"}, socket=ws, tagged=False)
            assert ws.receive_json() == {"type": "force_resnapshot"}
            snapshot = ws.receive_json()
            assert snapshot["type"] == "lab_topology"
            assert snapshot["seq"] == seq
            assert snapshot["payload"]["nodes"] == {}


@pytest.mark.asyncio
async def test_console_lease_event_is_bound_to_its_lab(monkeypatch, lab_files):
    from app.services import console_snippets

    hub = WsHub()
    monkeypatch.setattr(ws_hub_module, "ws_hub", hub)
    path = "team/leased.json"
    lab_file = lab_files(path)
    monkeypatch.setattr(console_snippets, "get_settings", lambda: SimpleNamespace(LABS_DIR=lab_file.parents[1]))
    console_snippets.publish_console_lease(lab_file, 1, "primary", "snippet", True, lab_id="lease-identity")
    await asyncio.sleep(0)

    events, resnap = hub.replay_since(path, 0, identity="lease-identity", require_identity=True)
    assert not resnap
    assert [(event.type, event.payload["active"]) for event in events] == [("console_lease", True)]
    assert hub.replay_since(path, 0, identity="replacement", require_identity=True) == ([], False)


def test_ring_evicts_oldest():
    """Publishing 250 events to a 200-ring leaves exactly 200 events (seq 51..250)."""
    hub = _fresh_hub()

    loop = asyncio.new_event_loop()
    try:
        for i in range(250):
            loop.run_until_complete(hub.publish("lab1", "tick", {"i": i}))
    finally:
        loop.close()

    state = hub._labs["lab1"]
    ring_events = list(state.events)
    assert len(ring_events) == 200
    assert ring_events[0].seq == 51
    assert ring_events[-1].seq == 250


@pytest.mark.asyncio
async def test_catalog_fanout_bounds_a_stalled_socket(monkeypatch):
    hub = WsHub()
    delivered = []

    class StalledSocket:
        async def send_json(self, _message):
            await asyncio.Event().wait()

    class ListeningSocket:
        async def send_json(self, message):
            delivered.append(message)

    monkeypatch.setattr(ws_hub_module, "_CATALOG_SEND_TIMEOUT_S", 0.01, raising=False)
    await hub.subscribe("one.json", StalledSocket())
    await hub.subscribe("two.json", ListeningSocket())

    await asyncio.wait_for(
        hub.notify_catalog_updated(4), 0.35,
    )

    assert delivered == [
        {"type": "node_catalog_updated", "payload": {"generation": 4}}
    ]
    replay, needs_resnapshot = hub.replay_since("one.json", 0)
    assert not needs_resnapshot
    assert replay == []
    assert hub.head_seq("one.json") == 0


@pytest.mark.asyncio
async def test_concurrent_catalog_hint_does_not_consume_topology_sequence():
    hub = WsHub()
    topology_started = asyncio.Event()
    release_topology = asyncio.Event()
    messages = []

    class Socket:
        async def send_json(self, message):
            if message["type"] == "node_updated":
                topology_started.set()
                await release_topology.wait()
            messages.append(message)

    await hub.subscribe("one.json", Socket())
    topology_task = asyncio.create_task(hub.publish("one.json", "node_updated", {"id": 1}))
    await asyncio.wait_for(topology_started.wait(), 0.1)
    try:
        await hub.notify_catalog_updated(4)
        assert messages == [
            {"type": "node_catalog_updated", "payload": {"generation": 4}}
        ]
    finally:
        release_topology.set()
        topology = await topology_task

    assert topology.seq == 1
    assert hub.head_seq("one.json") == 1
    replay, needs_resnapshot = hub.replay_since("one.json", 0)
    assert not needs_resnapshot
    assert [event.type for event in replay] == ["node_updated"]


@pytest.mark.asyncio
async def test_catalog_fanout_sends_to_subscribers_concurrently():
    hub = WsHub()
    release = asyncio.Event()

    class Socket:
        def __init__(self):
            self.started = asyncio.Event()

        async def send_json(self, _message):
            self.started.set()
            await release.wait()

    first = Socket()
    second = Socket()
    await hub.subscribe("one.json", first)
    await hub.subscribe("one.json", second)
    publish_task = asyncio.create_task(
        hub.notify_catalog_updated(4)
    )
    await asyncio.wait_for(first.started.wait(), 0.1)
    await asyncio.sleep(0)
    try:
        assert second.started.is_set()
    finally:
        release.set()
        await publish_task


def _event_credential(monkeypatch, *, prefix="lanes/alpha", scopes=("labs:read",)):
    from app.routers import ws as router

    def grant(path):
        return path == prefix or path.startswith(prefix + "/")

    async def authenticate(token):
        if token != "valid-event-token":
            return None
        return SimpleNamespace(id=token, user=_scoped_user(), scopes=scopes, permits_lab=grant)

    monkeypatch.setattr(router, "_lab_event_principal", authenticate)
    monkeypatch.setattr(router, "_lookup_event_principal", authenticate)


def test_token_event_stream_uses_bearer_and_sends_only_cursor(monkeypatch, lab_files):
    hub = _fresh_hub()
    _event_credential(monkeypatch)
    path = "lanes/alpha/lab.json"
    lab_files(path)
    _publish(hub, path, "topology_updated", {"startup_config": "private"})
    client = TestClient(app)
    with client.websocket_connect(
        f"/ws/labs/{path}", headers={"Authorization": "Bearer valid-event-token"}
    ) as ws:
        assert ws.receive_json() == {"type": "hello", "seq": 1}
        assert ws.receive_json() == {"type": "topology_updated", "seq": 1}


@pytest.mark.parametrize("credential,path", [
    ("bad-token", "lanes/alpha/lab.json"),
    ("valid-event-token", "Shared/lab.json"),
])
def test_invalid_or_restricted_bearer_cannot_borrow_cookie(monkeypatch, lab_files, credential, path):
    _fresh_hub()
    _patch_auth_ok(monkeypatch)
    _event_credential(monkeypatch)
    lab_files(path)
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as failure:
        with client.websocket_connect(
            f"/ws/labs/{path}", headers={"Authorization": f"Bearer {credential}"}, cookies=_cookies_with_session()
        ):
            pass
    assert failure.value.code == 1008


def test_revoked_token_closes_during_replay(monkeypatch, lab_files):
    from app.routers import ws as router

    hub = _fresh_hub()
    path = "lanes/alpha/lab.json"
    lab_files(path)
    _publish(hub, path, "topology_updated", {})
    calls = 0

    async def authenticate(_token):
        nonlocal calls
        calls += 1
        if calls < 3:
            return SimpleNamespace(
                id="test-token", user=_scoped_user(), scopes=("labs:read",), permits_lab=lambda path: True,
            )
        return None

    monkeypatch.setattr(router, "_lab_event_principal", authenticate)
    monkeypatch.setattr(router, "_lookup_event_principal", authenticate)
    with TestClient(app).websocket_connect(
        f"/ws/labs/{path}", headers={"Authorization": "Bearer revoked-during-replay"}
    ) as ws:
        assert ws.receive_json()["type"] == "hello"
        with pytest.raises(WebSocketDisconnect) as failure:
            ws.receive_json()
        assert failure.value.code == 1008
